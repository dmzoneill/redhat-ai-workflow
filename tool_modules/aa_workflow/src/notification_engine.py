"""Notification Engine - Multi-channel notifications for scheduled jobs.

Provides:
- NotificationEngine: Dispatches notifications to multiple backends
- Supports: Slack, desktop (notify-send/osascript), memory log
- Configurable per-job notification channels
"""

import asyncio
import logging
import platform
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, Unpack

import yaml

from tool_modules.common.errors import COMMON_ERRORS

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

# Project paths
PROJECT_DIR = Path(__file__).parent.parent.parent.parent
MEMORY_DIR = PROJECT_DIR / "memory"

# Recoverable failures across notification backends (I/O, subprocess, YAML, runtime/data errors).
NOTIFICATION_ERRORS: tuple[type[Exception], ...] = (*COMMON_ERRORS, yaml.YAMLError)


class NotifyOptions(TypedDict, total=False):
    """Optional fields for job-completion notifications."""

    output: str | None
    error: str | None
    channels: list[str] | None


def _read_memory_notifications(notifications_file: Path) -> list[dict[str, Any]]:
    """Load stored notifications synchronously from YAML."""
    if not notifications_file.exists():
        return []
    with open(notifications_file, encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return list(data.get("notifications", []))


def _append_memory_notification(notifications_file: Path, entry: dict[str, Any]) -> None:
    """Append one notification entry to the YAML log synchronously (keep last 100)."""
    notifications = _read_memory_notifications(notifications_file)
    notifications.append(entry)
    notifications = notifications[-100:]
    notifications_file.parent.mkdir(parents=True, exist_ok=True)
    with open(notifications_file, "w", encoding="utf-8") as handle:
        yaml.dump(
            {"notifications": notifications},
            handle,
            default_flow_style=False,
        )


def _format_job_message(skill: str, success: bool, output: str | None, error: str | None) -> str:
    """Format the notification body for a completed scheduled job."""
    if success:
        message = f"✅ Skill `{skill}` completed successfully.\n\n"
        if output:
            return message + "\n".join(output.split("\n")[:10])
        return message
    message = f"❌ Skill `{skill}` failed.\n\n"
    if error:
        return message + f"Error: {error}"
    return message


class NotificationBackend:
    """Base class for notification backends."""

    async def send(
        self,
        title: str,
        message: str,
        success: bool = True,
        **kwargs,
    ) -> bool:
        """Send a notification.

        Args:
            title: Notification title
            message: Notification body
            success: Whether this is a success or failure notification
            **kwargs: Additional backend-specific options

        Returns:
            True if notification was sent successfully
        """
        raise NotImplementedError

    def is_available(self) -> bool:
        """Return whether this backend is configured and supported on the current host."""
        return True


class SlackNotificationBackend(NotificationBackend):
    """Send notifications via Slack."""

    def __init__(self, server: "FastMCP | None" = None, config: dict | None = None):
        self.server = server
        self.config = config or {}

    def is_available(self) -> bool:
        """Return True when a FastMCP server and default Slack channel are configured."""
        return bool(self.server and (self.config.get("default_channel") or self.config.get("self_dm_channel")))

    async def send(
        self,
        title: str,
        message: str,
        success: bool = True,
        **kwargs,
    ) -> bool:
        """Send notification to Slack."""
        if not self.server:
            logger.warning("No server configured for Slack notifications")
            return False

        # Get channel from config or kwargs
        channel = kwargs.get("channel") or self.config.get("default_channel")
        if not channel:
            # Try to get self DM channel from config
            channel = self.config.get("self_dm_channel")

        if not channel:
            logger.warning("No Slack channel configured")
            return False

        # Format message
        emoji = "✅" if success else "❌"
        formatted_message = f"{emoji} *{title}*\n\n{message[:2000]}"

        try:
            # Call slack_send_message tool
            await self.server.call_tool(
                "slack_send_message",
                {
                    "channel": channel,
                    "message": formatted_message,
                },
            )
            logger.info("Slack notification sent to %s", channel)
            return True
        except NOTIFICATION_ERRORS as e:
            logger.error("Failed to send Slack notification: %s", e)
            return False


class DesktopNotificationBackend(NotificationBackend):
    """Send desktop notifications using notify-send (Linux) or osascript (macOS)."""

    def __init__(self):
        self.system = platform.system()

    def is_available(self) -> bool:
        """Return True on supported desktop operating systems (Linux and macOS)."""
        return self.system in ("Linux", "Darwin")

    async def send(
        self,
        title: str,
        message: str,
        success: bool = True,
        **kwargs,
    ) -> bool:
        """Send desktop notification."""
        # Truncate message for desktop notification
        short_message = message[:200] + "..." if len(message) > 200 else message

        try:
            if self.system == "Linux":
                return await self._send_linux(title, short_message, success)
            if self.system == "Darwin":
                return await self._send_macos(title, short_message)
            logger.warning("Desktop notifications not supported on %s", self.system)
            return False
        except NOTIFICATION_ERRORS as e:
            logger.error("Failed to send desktop notification: %s", e)
            return False

    async def _send_linux(self, title: str, message: str, success: bool) -> bool:
        """Send notification on Linux using notify-send."""
        icon = "dialog-information" if success else "dialog-error"
        urgency = "normal" if success else "critical"

        proc = await asyncio.create_subprocess_exec(
            "notify-send",
            "--icon",
            icon,
            "--urgency",
            urgency,
            "--app-name",
            "AA Workflow",
            title,
            message,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        return proc.returncode == 0

    async def _send_macos(self, title: str, message: str) -> bool:
        """Send notification on macOS using osascript."""
        # Escape quotes in message
        escaped_title = title.replace('"', '\\"')
        escaped_message = message.replace('"', '\\"')

        script = f'display notification "{escaped_message}" with title "{escaped_title}"'

        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        return proc.returncode == 0


class MemoryNotificationBackend(NotificationBackend):
    """Log notifications to memory for later review."""

    def __init__(self, memory_dir: Path | None = None):
        self.memory_dir = memory_dir or MEMORY_DIR
        self.notifications_file = self.memory_dir / "state" / "notifications.yaml"

    def is_available(self) -> bool:
        """Memory logging is always available."""
        return True

    async def send(
        self,
        title: str,
        message: str,
        success: bool = True,
        **kwargs,
    ) -> bool:
        """Log notification to memory."""
        try:
            entry = {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "title": title,
                "message": message[:500],  # Truncate for storage
                "success": success,
                "job_name": kwargs.get("job_name", ""),
                "skill": kwargs.get("skill", ""),
            }
            await asyncio.to_thread(_append_memory_notification, self.notifications_file, entry)
            logger.debug("Notification logged to memory: %s", title)
            return True

        except NOTIFICATION_ERRORS as e:
            logger.error("Failed to log notification to memory: %s", e)
            return False


class NotificationEngine:
    """Multi-channel notification dispatcher."""

    def __init__(
        self,
        server: "FastMCP | None" = None,
        config: dict | None = None,
    ):
        """Initialize notification engine.

        Args:
            server: FastMCP server for Slack tool calls
            config: Configuration dict (from config.json)
        """
        self.server = server
        self.config = config or {}

        # Initialize backends
        self.backends: dict[str, NotificationBackend] = {
            "slack": SlackNotificationBackend(
                server=server,
                config=self.config.get("slack", {}),
            ),
            "desktop": DesktopNotificationBackend(),
            "memory": MemoryNotificationBackend(),
        }

    async def notify(
        self,
        job_name: str,
        skill: str,
        success: bool,
        **options: Unpack[NotifyOptions],
    ) -> dict[str, bool]:
        """Send notifications for a job completion.

        Args:
            job_name: Name of the completed job
            skill: Skill that was executed
            success: Whether the job succeeded
            **options: Optional keyword arguments:
                output: Job output (for success)
                error: Error message (for failure)
                channels: List of notification channels to use
        """
        channels = options.get("channels") or ["memory"]  # Always log to memory by default
        title = f"Scheduled Job: {job_name}"
        message = _format_job_message(skill, success, options.get("output"), options.get("error"))

        # Send to each channel
        results: dict[str, bool] = {}
        for channel in channels:
            backend = self.backends.get(channel)
            if backend:
                try:
                    result = await backend.send(
                        title=title,
                        message=message,
                        success=success,
                        job_name=job_name,
                        skill=skill,
                    )
                    results[channel] = result
                except NOTIFICATION_ERRORS as e:
                    logger.error("Notification to %s failed: %s", channel, e)
                    results[channel] = False
            else:
                logger.warning("Unknown notification channel: %s", channel)
                results[channel] = False

        return results

    async def send_custom(
        self,
        title: str,
        message: str,
        channels: list[str],
        success: bool = True,
        **kwargs,
    ) -> dict[str, bool]:
        """Send a custom notification.

        Args:
            title: Notification title
            message: Notification body
            channels: List of channels to send to
            success: Whether this is a success notification
            **kwargs: Additional options passed to backends
        """
        results: dict[str, bool] = {}
        for channel in channels:
            backend = self.backends.get(channel)
            if backend:
                try:
                    result = await backend.send(
                        title=title,
                        message=message,
                        success=success,
                        **kwargs,
                    )
                    results[channel] = result
                except NOTIFICATION_ERRORS as e:
                    logger.error("Notification to %s failed: %s", channel, e)
                    results[channel] = False

        return results

    def get_recent_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        """Get recent notifications from memory log.

        Args:
            limit: Maximum number of notifications to return

        Returns:
            List of recent notification entries
        """
        memory_backend = self.backends.get("memory")
        if not isinstance(memory_backend, MemoryNotificationBackend):
            return []

        try:
            notifications = _read_memory_notifications(memory_backend.notifications_file)
            return notifications[-limit:]
        except NOTIFICATION_ERRORS as e:
            logger.error("Failed to read notifications: %s", e)

        return []

    def get_available_channels(self) -> list[str]:
        """Get list of available notification channels."""
        return list(self.backends.keys())


@dataclass
class _Registry:
    """Holds the global notification engine instance."""

    engine: NotificationEngine | None = None


# Global notification engine instance
_REGISTRY = _Registry()


def get_notification_engine() -> NotificationEngine | None:
    """Get the global notification engine instance."""
    return _REGISTRY.engine


def init_notification_engine(
    server: "FastMCP | None" = None,
    config: dict | None = None,
) -> NotificationEngine:
    """Initialize the global notification engine instance."""
    _REGISTRY.engine = NotificationEngine(server=server, config=config)
    return _REGISTRY.engine


def reset_notification_engine() -> None:
    """Clear the global notification engine instance."""
    _REGISTRY.engine = None


async def send_notification(
    job_name: str,
    skill: str,
    success: bool,
    **options: Unpack[NotifyOptions],
) -> None:
    """Convenience function to send notifications via global engine."""
    if _REGISTRY.engine:
        await _REGISTRY.engine.notify(
            job_name=job_name,
            skill=skill,
            success=success,
            **options,
        )
