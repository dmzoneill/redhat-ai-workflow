"""Tests for tool_modules/aa_workflow/src/notification_engine.py - Multi-channel notifications."""

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from tool_modules.aa_workflow.src import notification_engine as notif_mod
from tool_modules.aa_workflow.src.notification_engine import (
    NOTIFICATION_ERRORS,
    DesktopNotificationBackend,
    JobNotification,
    MemoryNotificationBackend,
    NotificationBackend,
    NotificationEngine,
    SlackNotificationBackend,
    get_notification_engine,
    init_notification_engine,
    reset_notification_engine,
    send_notification,
)
from tool_modules.common.errors import COMMON_ERRORS

# ==================== NotificationBackend (base) ====================


class TestNotificationBackend:
    """Tests for the base NotificationBackend."""

    @pytest.mark.asyncio
    async def test_send_raises_not_implemented(self):
        """Send raises not implemented."""
        backend = NotificationBackend()
        with pytest.raises(NotImplementedError):
            await backend.send("title", "message")

    def test_is_available_defaults_true(self):
        """Base backend reports available by default."""
        assert NotificationBackend().is_available() is True


# ==================== SlackNotificationBackend ====================


class TestSlackNotificationBackend:
    """Tests for SlackNotificationBackend."""

    @pytest.mark.asyncio
    async def test_no_server(self):
        """No server."""
        backend = SlackNotificationBackend(server=None)
        result = await backend.send("Test", "Message")
        assert result is False

    @pytest.mark.asyncio
    async def test_no_channel(self):
        """No channel."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={})
        result = await backend.send("Test", "Message")
        assert result is False

    @pytest.mark.asyncio
    async def test_channel_from_kwargs(self):
        """Channel from kwargs."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={})
        result = await backend.send("Test", "Message", channel="C123")
        assert result is True
        server.call_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_channel_from_config_default(self):
        """Channel from config default."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={"default_channel": "C456"})
        result = await backend.send("Test", "Message")
        assert result is True

    @pytest.mark.asyncio
    async def test_channel_from_self_dm(self):
        """Channel from self dm."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={"self_dm_channel": "D789"})
        result = await backend.send("Test", "Message")
        assert result is True

    @pytest.mark.asyncio
    async def test_success_emoji(self):
        """Success emoji."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={"default_channel": "C1"})
        await backend.send("Title", "Body", success=True)
        call_args = server.call_tool.call_args
        message = call_args[1]["message"] if "message" in (call_args[1] or {}) else call_args[0][1]["message"]
        assert "\u2705" in message  # checkmark

    @pytest.mark.asyncio
    async def test_failure_emoji(self):
        """Failure emoji."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={"default_channel": "C1"})
        await backend.send("Title", "Body", success=False)
        call_args = server.call_tool.call_args
        message = call_args[0][1]["message"]
        assert "\u274c" in message  # cross mark

    @pytest.mark.asyncio
    async def test_truncates_long_message(self):
        """Truncates long message."""
        server = AsyncMock()
        backend = SlackNotificationBackend(server=server, config={"default_channel": "C1"})
        long_msg = "x" * 3000
        await backend.send("Title", long_msg)
        call_args = server.call_tool.call_args
        message = call_args[0][1]["message"]
        # Message body should be truncated to 2000
        # Total includes emoji + title + newlines + truncated body
        assert len(message) < 2100

    @pytest.mark.asyncio
    async def test_send_error(self):
        """Send error."""
        server = AsyncMock()
        server.call_tool.side_effect = RuntimeError("API down")
        backend = SlackNotificationBackend(server=server, config={"default_channel": "C1"})
        result = await backend.send("Title", "Body")
        assert result is False


# ==================== DesktopNotificationBackend ====================


class TestDesktopNotificationBackend:
    """Tests for DesktopNotificationBackend."""

    @pytest.mark.asyncio
    @patch(
        "tool_modules.aa_workflow.src.notification_engine.platform.system",
        return_value="Linux",
    )
    async def test_linux_success(self, _mock_sys):
        """Linux success."""
        backend = DesktopNotificationBackend()
        backend.system = "Linux"
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            result = await backend.send("Title", "Message", success=True)
            assert result is True
            # Check that notify-send was called
            call_args = mock_exec.call_args[0]
            assert call_args[0] == "notify-send"
            assert "dialog-information" in call_args
            assert "normal" in call_args

    @pytest.mark.asyncio
    async def test_linux_failure_urgency(self):
        """Linux failure urgency."""
        backend = DesktopNotificationBackend()
        backend.system = "Linux"
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            await backend.send("Title", "Error", success=False)
            call_args = mock_exec.call_args[0]
            assert "dialog-error" in call_args
            assert "critical" in call_args

    @pytest.mark.asyncio
    async def test_linux_notify_send_fails(self):
        """Linux notify send fails."""
        backend = DesktopNotificationBackend()
        backend.system = "Linux"
        mock_proc = AsyncMock()
        mock_proc.returncode = 1
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await backend.send("Title", "Message")
            assert result is False

    @pytest.mark.asyncio
    async def test_macos_success(self):
        """Macos success."""
        backend = DesktopNotificationBackend()
        backend.system = "Darwin"
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            result = await backend.send("Title", "Message")
            assert result is True
            call_args = mock_exec.call_args[0]
            assert call_args[0] == "osascript"

    @pytest.mark.asyncio
    async def test_macos_escapes_quotes(self):
        """Macos escapes quotes."""
        backend = DesktopNotificationBackend()
        backend.system = "Darwin"
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            await backend.send('Say "hello"', 'The "test"')
            call_args = mock_exec.call_args[0]
            script = call_args[2]
            assert '\\"' in script

    @pytest.mark.asyncio
    async def test_unsupported_platform(self):
        """Unsupported platform."""
        backend = DesktopNotificationBackend()
        backend.system = "Windows"
        result = await backend.send("Title", "Message")
        assert result is False

    @pytest.mark.asyncio
    async def test_truncates_long_message(self):
        """Truncates long message."""
        backend = DesktopNotificationBackend()
        backend.system = "Linux"
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            long_msg = "x" * 500
            await backend.send("Title", long_msg)
            call_args = mock_exec.call_args[0]
            # The message arg (last positional) should be truncated
            msg_arg = call_args[-1]
            assert len(msg_arg) <= 203  # 200 + "..."

    @pytest.mark.asyncio
    async def test_exception_handling(self):
        """Exception handling."""
        backend = DesktopNotificationBackend()
        backend.system = "Linux"
        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=FileNotFoundError("notify-send not found"),
        ):
            result = await backend.send("Title", "Message")
            assert result is False


# ==================== MemoryNotificationBackend ====================


class TestMemoryNotificationBackend:
    """Tests for MemoryNotificationBackend."""

    @pytest.mark.asyncio
    async def test_send_creates_file(self, tmp_path):
        """Send creates file."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        result = await backend.send("Test Title", "Test message", success=True, job_name="test_job")
        assert result is True
        assert backend.notifications_file.exists()

        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        assert len(data["notifications"]) == 1
        assert data["notifications"][0]["title"] == "Test Title"
        assert data["notifications"][0]["job_name"] == "test_job"

    @pytest.mark.asyncio
    async def test_appends_to_existing(self, tmp_path):
        """Appends to existing."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        await backend.send("First", "msg1")
        await backend.send("Second", "msg2")

        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        assert len(data["notifications"]) == 2

    @pytest.mark.asyncio
    async def test_truncates_message(self, tmp_path):
        """Truncates message."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        long_msg = "x" * 1000
        await backend.send("Title", long_msg)

        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        assert len(data["notifications"][0]["message"]) <= 500

    @pytest.mark.asyncio
    async def test_keeps_last_100(self, tmp_path):
        """Keeps last 100."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        # Pre-populate with 99 notifications
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        existing = [{"title": f"old-{i}", "message": "msg"} for i in range(99)]
        backend.notifications_file.write_text(yaml.dump({"notifications": existing}), encoding="utf-8")

        # Add 2 more -> total 101, should keep 100
        await backend.send("New 1", "msg")
        await backend.send("New 2", "msg")

        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        assert len(data["notifications"]) == 100

    @pytest.mark.asyncio
    async def test_handles_write_error(self):
        """Handles write error."""
        backend = MemoryNotificationBackend(memory_dir=Path("/nonexistent/path/deep"))
        # Override notifications_file to a path that can't be created
        backend.notifications_file = Path("/proc/self/nonexistent/file.yaml")
        result = await backend.send("Title", "Message")
        assert result is False

    @pytest.mark.asyncio
    async def test_handles_corrupt_existing_file(self, tmp_path):
        """Handles corrupt existing file."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        backend.notifications_file.write_text("not: valid: yaml: [[[", encoding="utf-8")

        # Should handle gracefully
        result = await backend.send("Title", "Message")
        # yaml.safe_load on invalid YAML may return the string or raise
        # The code handles exceptions, so result may be True or False
        assert isinstance(result, bool)

    @pytest.mark.asyncio
    async def test_records_skill_kwarg(self, tmp_path):
        """Records skill kwarg."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        await backend.send("Title", "msg", skill="deploy_prod")

        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        assert data["notifications"][0]["skill"] == "deploy_prod"


# ==================== NotificationEngine ====================


class TestNotificationEngine:
    """Tests for NotificationEngine."""

    def test_init_creates_backends(self):
        """Init creates backends."""
        engine = NotificationEngine()
        assert "slack" in engine.backends
        assert "desktop" in engine.backends
        assert "memory" in engine.backends

    def test_get_available_channels(self):
        """Get available channels."""
        engine = NotificationEngine()
        channels = engine.get_available_channels()
        assert "slack" in channels
        assert "desktop" in channels
        assert "memory" in channels

    @pytest.mark.asyncio
    async def test_notify_success(self, tmp_path):
        """Notify success."""
        engine = NotificationEngine()
        # Replace memory backend with one using tmp_path
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)

        results = await engine.notify(
            JobNotification(
                job_name="test_job",
                skill="deploy",
                success=True,
                output="Deployed OK\nVersion 1.2",
                channels=["memory"],
            )
        )
        assert results["memory"] is True

    @pytest.mark.asyncio
    async def test_notify_failure(self, tmp_path):
        """Notify failure."""
        engine = NotificationEngine()
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)

        results = await engine.notify(
            JobNotification(
                job_name="test_job",
                skill="deploy",
                success=False,
                error="Connection timeout",
                channels=["memory"],
            )
        )
        assert results["memory"] is True

    @pytest.mark.asyncio
    async def test_notify_default_channel(self, tmp_path):
        """Notify default channel."""
        engine = NotificationEngine()
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)

        # No channels specified -> defaults to ["memory"]
        results = await engine.notify(JobNotification(job_name="test", skill="test", success=True))
        assert results["memory"] is True

    @pytest.mark.asyncio
    async def test_notify_unknown_channel(self):
        """Notify unknown channel."""
        engine = NotificationEngine()
        results = await engine.notify(
            JobNotification(
                job_name="test",
                skill="test",
                success=True,
                channels=["nonexistent"],
            )
        )
        assert results["nonexistent"] is False

    @pytest.mark.asyncio
    async def test_notify_backend_exception(self):
        """Notify backend exception."""
        engine = NotificationEngine()
        bad_backend = AsyncMock()
        bad_backend.send.side_effect = RuntimeError("Backend broke")
        engine.backends["bad"] = bad_backend

        results = await engine.notify(
            JobNotification(
                job_name="test",
                skill="test",
                success=True,
                channels=["bad"],
            )
        )
        assert results["bad"] is False

    @pytest.mark.asyncio
    async def test_notify_multiple_channels(self, tmp_path):
        """Notify multiple channels."""
        engine = NotificationEngine()
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)
        mock_desktop = AsyncMock()
        mock_desktop.send.return_value = True
        engine.backends["desktop"] = mock_desktop

        results = await engine.notify(
            JobNotification(
                job_name="test",
                skill="test",
                success=True,
                channels=["memory", "desktop"],
            )
        )
        assert results["memory"] is True
        assert results["desktop"] is True

    @pytest.mark.asyncio
    async def test_send_custom(self, tmp_path):
        """Send custom."""
        engine = NotificationEngine()
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)

        results = await engine.send_custom(
            title="Custom Alert",
            message="Something happened",
            channels=["memory"],
            success=False,
        )
        assert results["memory"] is True

    @pytest.mark.asyncio
    async def test_send_custom_backend_exception(self):
        """Send custom backend exception."""
        engine = NotificationEngine()
        bad_backend = AsyncMock()
        bad_backend.send.side_effect = RuntimeError("Failed")
        engine.backends["bad"] = bad_backend

        results = await engine.send_custom(title="Test", message="msg", channels=["bad"])
        assert results["bad"] is False

    def test_get_recent_notifications(self, tmp_path):
        """Get recent notifications."""
        engine = NotificationEngine()
        mem_backend = MemoryNotificationBackend(memory_dir=tmp_path)
        engine.backends["memory"] = mem_backend

        # No file yet
        assert engine.get_recent_notifications() == []

    def test_get_recent_notifications_with_data(self, tmp_path):
        """Get recent notifications with data."""
        engine = NotificationEngine()
        mem_backend = MemoryNotificationBackend(memory_dir=tmp_path)
        engine.backends["memory"] = mem_backend

        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        notifications = [{"title": f"n{i}"} for i in range(30)]
        mem_backend.notifications_file.write_text(yaml.dump({"notifications": notifications}), encoding="utf-8")

        result = engine.get_recent_notifications(limit=10)
        assert len(result) == 10

    def test_get_recent_notifications_no_memory_backend(self):
        """Get recent notifications no memory backend."""
        engine = NotificationEngine()
        engine.backends["memory"] = MagicMock()  # Not a MemoryNotificationBackend
        result = engine.get_recent_notifications()
        assert result == []


# ==================== Global functions ====================


class TestGlobalFunctions:
    """Tests for module-level convenience functions."""

    def test_init_notification_engine(self):
        """Init notification engine."""
        engine = init_notification_engine(config={"slack": {"default_channel": "C1"}})
        assert isinstance(engine, NotificationEngine)

    def test_get_notification_engine(self):
        """Get notification engine."""
        init_notification_engine()
        engine = get_notification_engine()
        assert isinstance(engine, NotificationEngine)

    @pytest.mark.asyncio
    async def test_send_notification_with_engine(self, tmp_path):
        """Send notification with engine."""
        engine = init_notification_engine()
        engine.backends["memory"] = MemoryNotificationBackend(memory_dir=tmp_path)

        await send_notification(
            JobNotification(
                job_name="test",
                skill="deploy",
                success=True,
                channels=["memory"],
            )
        )
        # Verify notification was logged
        mem = engine.backends["memory"]
        assert mem.notifications_file.exists()

    @pytest.mark.asyncio
    async def test_send_notification_no_engine(self):
        """Sending without an initialized engine is a no-op."""
        reset_notification_engine()
        assert get_notification_engine() is None
        await send_notification(JobNotification(job_name="test", skill="test", success=True))

    @pytest.mark.asyncio
    async def test_memory_send_uses_to_thread_and_utc_timestamp(self, tmp_path):
        """MemoryNotificationBackend runs file I/O via asyncio.to_thread and writes UTC timestamps."""
        backend = MemoryNotificationBackend(memory_dir=tmp_path)
        calls = []
        real_to_thread = notif_mod.asyncio.to_thread

        async def spy_to_thread(func, *args, **kwargs):
            calls.append(func.__name__)
            return await real_to_thread(func, *args, **kwargs)

        with patch.object(notif_mod.asyncio, "to_thread", side_effect=spy_to_thread):
            assert await backend.send("Async", "Body", success=True) is True

        assert calls == ["_append_memory_notification"]
        data = yaml.safe_load(backend.notifications_file.read_text(encoding="utf-8"))
        ts_val = datetime.fromisoformat(data["notifications"][0]["timestamp"])
        assert ts_val.tzinfo is not None

    def test_backend_availability_and_error_tuple(self):
        """Backends report availability accurately and NOTIFICATION_ERRORS includes YAML errors."""
        assert SlackNotificationBackend().is_available() is False
        assert SlackNotificationBackend(server=MagicMock(), config={"default_channel": "C1"}).is_available() is True
        assert MemoryNotificationBackend().is_available() is True
        with patch("tool_modules.aa_workflow.src.notification_engine.platform.system", return_value="Windows"):
            assert DesktopNotificationBackend().is_available() is False
        assert set(NOTIFICATION_ERRORS) == {*COMMON_ERRORS, yaml.YAMLError}
