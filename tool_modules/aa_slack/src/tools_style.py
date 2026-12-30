"""Slack Style Export Tools.

Provides MCP tools for exporting Slack messages for style analysis:
- slack_export_my_messages: Export your messages for persona training
- slack_export_status: Check export progress
- slack_export_cancel: Cancel an in-progress export
"""

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastmcp import FastMCP
from fastmcp.tools import Tool, ToolResult
from pydantic import BaseModel, ConfigDict

from server.auto_heal_decorator import auto_heal
from server.tool_registry import ToolRegistry
from server.utils import load_config
from tool_modules.aa_slack.src.slack_client import SlackSession
from tool_modules.common import PROJECT_ROOT
from tool_modules.common.errors import COMMON_ERRORS

__project_root__ = PROJECT_ROOT

logger = logging.getLogger(__name__)

_TOOLS_DIR = Path(__file__).parent.absolute()
TOOL_MODULES_DIR = _TOOLS_DIR.parent.parent
MEMORY_DIR = PROJECT_ROOT / "memory"
STYLE_DIR = MEMORY_DIR / "style"

# Recoverable errors during Slack API pagination and export file I/O.
EXPORT_ERRORS: tuple[type[Exception], ...] = (*COMMON_ERRORS, httpx.HTTPError, asyncio.TimeoutError, yaml.YAMLError)


class SlackExportInput(BaseModel):
    """Input schema for the slack_export_my_messages MCP tool."""

    model_config = ConfigDict(extra="forbid")

    months: int = 6
    include_dms: bool = True
    include_channels: bool = True
    include_groups: bool = True
    include_threads: bool = True
    output_format: str = "jsonl"

    def has_selected_types(self) -> bool:
        """Return True if at least one Slack conversation type is enabled."""
        return self.include_dms or self.include_groups or self.include_channels

    def conversation_types(self) -> list[str]:
        """Return the Slack API conversation type names enabled for this export."""
        conv_types: list[str] = []
        if self.include_dms:
            conv_types.append("im")
        if self.include_groups:
            conv_types.append("mpim")
        if self.include_channels:
            conv_types.extend(["public_channel", "private_channel"])
        return conv_types

    @classmethod
    def to_json_schema(cls) -> dict[str, Any]:
        """Build the FastMCP JSON Schema matching the top-level tool parameters."""
        schema = cls.model_json_schema()
        schema.pop("title", None)
        schema.pop("description", None)
        for prop in schema.get("properties", {}).values():
            if isinstance(prop, dict):
                prop.pop("title", None)
        return schema


def _local_now() -> datetime:
    """Return the current timezone-aware local datetime."""
    return datetime.now().astimezone()


@dataclass
class _ExportState:
    """Mutable state for tracking an active Slack style export."""

    running: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    progress: dict[str, Any] = field(default_factory=dict)
    start_time: str | None = None

    @property
    def cancelled(self) -> bool:
        """Whether cancellation has been requested for the active run."""
        return self.cancel_event.is_set()

    def reset_for_run(self) -> None:
        """Initialize state for a new export run."""
        self.running = True
        self.cancel_event = asyncio.Event()
        self.progress = {
            "channels_done": 0,
            "channels_total": 0,
            "messages": 0,
            "my_messages": 0,
            "errors": [],
            "current_channel": "",
        }
        self.start_time = _local_now().isoformat()


_STATE = _ExportState()


async def _pause_for_rate_limit(seconds: float) -> None:
    """Wait up to seconds between Slack API calls, returning early on cancellation."""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(_STATE.cancel_event.wait(), timeout=seconds)


def _reset_export_files(output_file: Path, context_file: Path) -> None:
    """Create or truncate both export output files synchronously."""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w", encoding="utf-8"):
        pass
    with open(context_file, "w", encoding="utf-8"):
        pass


def _append_text(path: Path, content: str) -> None:
    """Append serialized text to a file synchronously."""
    if not content:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(content)


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    """Write a JSON object to disk synchronously."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _read_json_file(path: Path) -> dict[str, Any]:
    """Read a JSON object from disk synchronously."""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _get_slack_config() -> dict[str, Any]:
    """Get Slack configuration from config.json."""
    config = load_config()
    slack_cfg = config.get("slack", {})
    return slack_cfg if isinstance(slack_cfg, dict) else {}


async def _get_slack_session() -> SlackSession:
    """Get or create a Slack session."""
    auth = _get_slack_config().get("auth", {})
    return SlackSession(
        xoxc_token=auth.get("xoxc_token", ""),
        d_cookie=auth.get("d_cookie", ""),
        workspace_id=auth.get("workspace_id", ""),
        enterprise_id=auth.get("enterprise_id", ""),
    )


def _get_channel_type(conv: dict[str, Any]) -> str:
    """Determine the channel type from a conversation object."""
    if conv.get("is_im"):
        return "dm"
    if conv.get("is_mpim"):
        return "group_dm"
    if conv.get("is_channel"):
        return "channel"
    if conv.get("is_private"):
        return "private_channel"
    return "public_channel"


def _conversations_from_counts(counts: dict[str, Any], cfg: SlackExportInput) -> list[dict[str, Any]]:
    """Build conversation entries from Slack's client.counts payload."""
    conversations: list[dict[str, Any]] = []
    buckets = (
        (cfg.include_dms, "ims", "is_im"),
        (cfg.include_groups, "mpims", "is_mpim"),
        (cfg.include_channels, "channels", "is_channel"),
    )
    for enabled, key, flag in buckets:
        if not enabled:
            continue
        for entry in counts.get(key, []):
            entry_id = entry.get("id") if isinstance(entry, dict) else entry
            conversations.append({"id": entry_id, flag: True})
    return conversations


async def _fetch_conversations(session: SlackSession, cfg: SlackExportInput) -> list[dict[str, Any]]:
    """Fetch conversations via client.counts with fallback to standard and web APIs."""
    conv_types = cfg.conversation_types()

    conversations: list[dict[str, Any]] = []
    try:
        logger.info("Fetching conversations via client.counts API...")
        counts = await session.get_client_counts()
        if counts.get("ok"):
            conversations = _conversations_from_counts(counts, cfg)
            logger.info("Found %d conversations via client.counts", len(conversations))
        else:
            logger.warning("client.counts failed: %s", counts.get("error"))
    except EXPORT_ERRORS as exc:
        logger.warning("client.counts failed: %s", exc)

    if conversations:
        return conversations

    logger.info("Trying standard conversation APIs...")
    types_str = ",".join(conv_types)
    try:
        return list(await session.get_user_conversations(types=types_str, limit=500))
    except EXPORT_ERRORS as exc:
        logger.warning("get_user_conversations failed: %s, trying web API", exc)

    try:
        return list(await session.get_user_conversations_web(types=types_str, limit=500))
    except EXPORT_ERRORS as exc:
        logger.warning("get_user_conversations_web failed: %s", exc)
        return []


async def _fetch_channel_messages(session: SlackSession, channel_id: str, oldest_ts: str) -> list[dict[str, Any]]:
    """Fetch paginated messages for one channel since oldest_ts."""
    channel_messages: list[dict[str, Any]] = []
    while not _STATE.cancelled:
        messages = await session.get_channel_history(channel_id=channel_id, limit=100, oldest=oldest_ts)
        if not messages:
            break
        channel_messages.extend(messages)
        _STATE.progress["messages"] += len(messages)
        if len(messages) < 100:
            break

        oldest_msg_ts = messages[-1].get("ts", "")
        if not oldest_msg_ts:
            break
        older = await session.get_channel_history(
            channel_id=channel_id,
            limit=100,
            latest=oldest_msg_ts,
            oldest=oldest_ts,
            inclusive=False,
        )
        if not older:
            break
        channel_messages.extend(older)
        _STATE.progress["messages"] += len(older)
        await _pause_for_rate_limit(0.5)

    return channel_messages


def _serialize_record(record: dict[str, Any], output_format: str) -> str:
    """Serialize one exported message record as JSONL or YAML document."""
    if output_format == "jsonl":
        return json.dumps(record) + "\n"
    return "---\n" + str(yaml.safe_dump(record, default_flow_style=False))


def _find_parent_context(messages: list[dict[str, Any]], thread_ts: str) -> dict[str, str] | None:
    """Find the parent message summary for a thread reply."""
    for parent in messages:
        if parent.get("ts") == thread_ts:
            return {"user": parent.get("user", ""), "text": parent.get("text", "")[:500]}
    return None


def _build_my_record(
    msg: dict[str, Any],
    messages: list[dict[str, Any]],
    channel_meta: tuple[str, str],
) -> dict[str, Any]:
    """Build an export record for one of the user's own messages."""
    channel_id, channel_type = channel_meta
    msg_ts = msg.get("ts", "")
    thread_ts = msg.get("thread_ts", "")
    is_reply = bool(thread_ts and thread_ts != msg_ts)
    return {
        "text": msg.get("text", ""),
        "ts": msg_ts,
        "channel_type": channel_type,
        "channel_id": channel_id,
        "is_thread_reply": is_reply,
        "reply_to": _find_parent_context(messages, thread_ts) if is_reply else None,
        "reactions": msg.get("reactions", []),
        "has_attachments": bool(msg.get("files") or msg.get("attachments")),
    }


def _build_channel_chunks(
    messages: list[dict[str, Any]],
    my_user_id: str,
    channel_meta: tuple[str, str],
    output_format: str,
) -> tuple[list[str], list[str]]:
    """Split channel messages into serialized output chunks and context JSONL lines."""
    channel_id = channel_meta[0]
    out_chunks: list[str] = []
    ctx_lines: list[str] = []

    for msg in messages:
        msg_text = msg.get("text", "")
        if not msg_text:
            continue
        if msg.get("user", "") == my_user_id:
            out_chunks.append(_serialize_record(_build_my_record(msg, messages, channel_meta), output_format))
        else:
            ctx_record = {
                "user": msg.get("user", ""),
                "text": msg_text[:500],
                "ts": msg.get("ts", ""),
                "channel_id": channel_id,
            }
            ctx_lines.append(json.dumps(ctx_record) + "\n")

    return out_chunks, ctx_lines


async def _fetch_thread_chunks(
    session: SlackSession,
    messages: list[dict[str, Any]],
    my_user_id: str,
    channel_meta: tuple[str, str],
    output_format: str,
) -> list[str]:
    """Fetch and serialize my thread replies for messages with replies."""
    channel_id, channel_type = channel_meta
    chunks: list[str] = []

    for msg in messages:
        if _STATE.cancelled:
            break
        thread_ts = msg.get("thread_ts", msg.get("ts"))
        if not (msg.get("reply_count", 0) > 0 and thread_ts):
            continue
        try:
            replies = await session.get_thread_replies(channel_id=channel_id, thread_ts=thread_ts, limit=100)
            for reply in replies:
                if reply.get("user") != my_user_id or not reply.get("text"):
                    continue
                record = {
                    "text": reply.get("text", ""),
                    "ts": reply.get("ts", ""),
                    "channel_type": channel_type,
                    "channel_id": channel_id,
                    "is_thread_reply": True,
                    "thread_ts": thread_ts,
                    "reply_to": {"user": msg.get("user", ""), "text": msg.get("text", "")[:500]},
                    "reactions": reply.get("reactions", []),
                    "has_attachments": bool(reply.get("files") or reply.get("attachments")),
                }
                chunks.append(_serialize_record(record, output_format))
            await _pause_for_rate_limit(0.3)
        except EXPORT_ERRORS as exc:
            logger.debug("Could not fetch thread %s: %s", thread_ts, exc)

    return chunks


async def _export_single_channel(
    session: SlackSession,
    conv: dict[str, Any],
    context: tuple[str, str, SlackExportInput],
    files: tuple[Path, Path],
) -> None:
    """Export one conversation and append its serialized records via asyncio.to_thread."""
    my_user_id, oldest_ts, cfg = context
    channel_id = conv.get("id", "")
    channel_name = conv.get("name", conv.get("user", channel_id))
    channel_meta = (channel_id, _get_channel_type(conv))
    _STATE.progress["current_channel"] = channel_name

    try:
        messages = await _fetch_channel_messages(session, channel_id, oldest_ts)
        out_chunks, ctx_lines = _build_channel_chunks(messages, my_user_id, channel_meta, cfg.output_format)
        if cfg.include_threads:
            out_chunks.extend(
                await _fetch_thread_chunks(session, messages, my_user_id, channel_meta, cfg.output_format)
            )
        _STATE.progress["my_messages"] += len(out_chunks)
        await asyncio.to_thread(_append_text, files[0], "".join(out_chunks))
        await asyncio.to_thread(_append_text, files[1], "".join(ctx_lines))
    except EXPORT_ERRORS as exc:
        logger.warning("Error processing %s: %s", channel_name, exc)
        _STATE.progress["errors"].append(f"Error processing {channel_name}: {exc}")


async def _export_channels(
    session: SlackSession,
    conversations: list[dict[str, Any]],
    my_user_id: str,
    cfg: SlackExportInput,
    files: tuple[Path, Path],
) -> None:
    """Export all selected conversations, appending output via asyncio.to_thread."""
    oldest_ts = str((_local_now() - timedelta(days=cfg.months * 30)).timestamp())
    context = (my_user_id, oldest_ts, cfg)

    for conv in conversations:
        if _STATE.cancelled:
            break
        await _export_single_channel(session, conv, context, files)
        _STATE.progress["channels_done"] += 1
        await _pause_for_rate_limit(0.5)


def _compute_duration(start_iso: str | None) -> str:
    """Format elapsed duration since start_iso without sub-second precision."""
    now = _local_now()
    start_time = datetime.fromisoformat(start_iso or now.isoformat())
    return str(now - start_time).split(".", maxsplit=1)[0]


def _build_export_metadata(cfg: SlackExportInput, user_id: str, duration_str: str) -> dict[str, Any]:
    """Build export metadata payload for export_metadata.json."""
    return {
        "export_date": _local_now().isoformat(),
        "months_exported": cfg.months,
        "total_messages_scanned": _STATE.progress["messages"],
        "my_messages_exported": _STATE.progress["my_messages"],
        "channels_processed": _STATE.progress["channels_done"],
        "duration": duration_str,
        "user_id": user_id,
        "include_dms": cfg.include_dms,
        "include_channels": cfg.include_channels,
        "include_groups": cfg.include_groups,
        "include_threads": cfg.include_threads,
        "errors": _STATE.progress["errors"],
    }


def _format_export_complete(duration_str: str, paths: tuple[Path, Path, Path]) -> str:
    """Format the completion summary message for slack_export_my_messages."""
    output_file, context_file, metadata_file = paths
    cancelled_note = " (cancelled early)" if _STATE.cancelled else ""
    return (
        f"✅ Export complete{cancelled_note}\n\n"
        "**Results:**\n"
        f"- Your messages: {_STATE.progress['my_messages']:,}\n"
        f"- Total scanned: {_STATE.progress['messages']:,}\n"
        f"- Channels: {_STATE.progress['channels_done']}\n"
        f"- Duration: {duration_str}\n"
        f"- Errors: {len(_STATE.progress['errors'])}\n\n"
        "**Files:**\n"
        f"- Corpus: `{output_file}`\n"
        f"- Context: `{context_file}`\n"
        f"- Metadata: `{metadata_file}`\n\n"
        "Next step: Run `style_analyze` to analyze your writing patterns."
    )


@auto_heal()
async def _run_style_export(cfg: SlackExportInput) -> str:
    """Execute a full Slack style export and write corpus, context, and metadata files."""
    if _STATE.running:
        progress = _STATE.progress
        return (
            "⏳ Export already in progress\n"
            f"Started: {_STATE.start_time}\n"
            f"Channels processed: {progress.get('channels_done', 0)}/{progress.get('channels_total', '?')}\n"
            f"Messages exported: {progress.get('messages', 0)}\n"
            "Use `slack_export_status` for detailed progress or `slack_export_cancel` to stop."
        )

    if not cfg.has_selected_types():
        return "❌ No conversation types selected. Enable at least one of: DMs, channels, groups."

    _STATE.reset_for_run()
    try:
        session = await _get_slack_session()
        await session.validate_session()
        my_user_id = session.user_id
        if not my_user_id:
            _STATE.running = False
            return "❌ Could not determine your Slack user ID. Check authentication."

        conversations = await _fetch_conversations(session, cfg)
        if not conversations:
            _STATE.running = False
            return "❌ Could not fetch conversation list. Check Slack permissions."

        _STATE.progress["channels_total"] = len(conversations)
        output_file = STYLE_DIR / f"slack_corpus.{cfg.output_format}"
        context_file = STYLE_DIR / "slack_corpus_context.jsonl"
        await asyncio.to_thread(_reset_export_files, output_file, context_file)
        await _export_channels(session, conversations, my_user_id, cfg, (output_file, context_file))

        duration_str = _compute_duration(_STATE.start_time)
        metadata_file = STYLE_DIR / "export_metadata.json"
        await asyncio.to_thread(_write_json_file, metadata_file, _build_export_metadata(cfg, my_user_id, duration_str))

        _STATE.running = False
        return _format_export_complete(duration_str, (output_file, context_file, metadata_file))
    except EXPORT_ERRORS as exc:
        _STATE.running = False
        logger.exception("Export failed")
        return f"❌ Export failed: {exc}"


async def _slack_export_status() -> str:
    """Check the status of an in-progress Slack message export."""
    if not _STATE.running:
        metadata_file = STYLE_DIR / "export_metadata.json"
        if metadata_file.exists():
            metadata = await asyncio.to_thread(_read_json_file, metadata_file)
            return (
                "No export in progress.\n\n"
                "**Last export:**\n"
                f"- Date: {metadata.get('export_date', 'unknown')}\n"
                f"- Messages: {metadata.get('my_messages_exported', 0):,}\n"
                f"- Duration: {metadata.get('duration', 'unknown')}\n"
            )
        return "No export in progress and no previous export found."

    progress = _STATE.progress
    now = _local_now()
    start_time = datetime.fromisoformat(_STATE.start_time or now.isoformat())
    elapsed = now - start_time
    elapsed_str = str(elapsed).split(".", maxsplit=1)[0]

    channels_done = progress.get("channels_done", 0)
    channels_total = progress.get("channels_total", 1)
    if channels_done > 0:
        avg_per_channel = elapsed.total_seconds() / channels_done
        est_remaining = timedelta(seconds=avg_per_channel * (channels_total - channels_done))
        est_str = str(est_remaining).split(".", maxsplit=1)[0]
    else:
        est_str = "calculating..."

    return (
        "📊 Export in progress\n\n"
        "**Progress:**\n"
        f"- Channels: {channels_done}/{channels_total}\n"
        f"- Current: {progress.get('current_channel', 'starting...')}\n"
        f"- Messages scanned: {progress.get('messages', 0):,}\n"
        f"- Your messages: {progress.get('my_messages', 0):,}\n"
        f"- Errors: {len(progress.get('errors', []))}\n\n"
        "**Time:**\n"
        f"- Elapsed: {elapsed_str}\n"
        f"- Est. remaining: {est_str}\n"
    )


async def _slack_export_cancel() -> str:
    """Cancel an in-progress Slack message export."""
    if not _STATE.running:
        return "No export in progress to cancel."

    _STATE.cancel_event.set()
    return (
        "🛑 Export cancellation requested.\n"
        "The export will stop after the current channel completes.\n"
        "Partial results will be saved."
    )


class SlackExportTool(Tool):
    """FastMCP Tool for slack_export_my_messages backed by SlackExportInput."""

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Validate top-level MCP arguments and execute the style export."""
        cfg = SlackExportInput.model_validate(arguments)
        return ToolResult(content=await _run_style_export(cfg))

    def enable(self) -> None:
        """Delegate to FastMCPComponent.enable (removed in FastMCP 3.0)."""
        raise NotImplementedError(f"Use server.enable(keys=['{self.key}']) instead.")

    def disable(self) -> None:
        """Delegate to FastMCPComponent.disable (removed in FastMCP 3.0)."""
        raise NotImplementedError(f"Use server.disable(keys=['{self.key}']) instead.")


def register_tools(server: FastMCP) -> int:
    """Register Slack style export tools with the MCP server."""
    registry = ToolRegistry(server)
    mcp = server

    mcp.add_tool(
        SlackExportTool(
            name="slack_export_my_messages",
            description="Export your Slack messages for style analysis and persona training.",
            parameters=SlackExportInput.to_json_schema(),
        )
    )

    @mcp.tool()
    @auto_heal()
    async def slack_export_status() -> str:
        """Check the status of an in-progress Slack message export."""
        return await _slack_export_status()

    @mcp.tool()
    @auto_heal()
    async def slack_export_cancel() -> str:
        """Cancel an in-progress Slack message export."""
        return await _slack_export_cancel()

    return registry.count
