"""Tests for tool_modules/aa_slack/src/tools_style.py."""

import json
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import FastMCP
from mcp.types import TextContent
from pydantic import ValidationError

from tool_modules.aa_slack.src import tools_style

EXPECTED_EXPORT_SCHEMA: dict[str, Any] = {
    "additionalProperties": False,
    "properties": {
        "months": {"default": 6, "type": "integer"},
        "include_dms": {"default": True, "type": "boolean"},
        "include_channels": {"default": True, "type": "boolean"},
        "include_groups": {"default": True, "type": "boolean"},
        "include_threads": {"default": True, "type": "boolean"},
        "output_format": {"default": "jsonl", "type": "string"},
    },
    "type": "object",
}


class FakeSlackSession:
    """Minimal async SlackSession double for style export tests."""

    def __init__(self, user_id: str = "U_ME") -> None:
        self.user_id = user_id

    async def validate_session(self) -> None:
        """Pretend session validation succeeded."""

    async def get_client_counts(self) -> dict[str, Any]:
        """Return a minimal client.counts payload."""
        return {"ok": True, "ims": ["D1"], "mpims": [], "channels": []}

    async def get_channel_history(
        self,
        channel_id: str,
        limit: int = 100,
        oldest: str | None = None,
        latest: str | None = None,
        inclusive: bool = True,
    ) -> list[dict[str, Any]]:
        """Return sample messages for the channel."""
        assert channel_id and limit > 0 and isinstance(inclusive, bool)
        assert oldest is None or isinstance(oldest, str)
        assert latest is None or isinstance(latest, str)
        return [
            {"user": "U_ME", "text": "hello world", "ts": "1700000001.000100", "reply_count": 0},
            {"user": "U_OTHER", "text": "context line", "ts": "1700000002.000100", "reply_count": 0},
        ]

    async def get_thread_replies(self, channel_id: str, thread_ts: str, limit: int = 100) -> list[dict[str, Any]]:
        """Return no thread replies by default."""
        assert channel_id and thread_ts and limit > 0
        return []


def _extract_text(result: Any) -> str:
    """Extract concatenated text content from a FastMCP ToolResult."""
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def _patch_style_env(tmp_path: Path, session: FakeSlackSession | None = None) -> tuple[ExitStack, list[str]]:
    """Patch STYLE_DIR, rate-limit pause, SlackSession, and spy on asyncio.to_thread."""
    calls: list[str] = []
    real_to_thread = tools_style.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    stack = ExitStack()
    stack.enter_context(patch.object(tools_style, "STYLE_DIR", tmp_path))
    stack.enter_context(patch.object(tools_style, "_pause_for_rate_limit", new_callable=AsyncMock))
    stack.enter_context(patch.object(tools_style.asyncio, "to_thread", side_effect=spy_to_thread))
    if session is not None:
        stack.enter_context(patch.object(tools_style, "_get_slack_session", AsyncMock(return_value=session)))
    return stack, calls


@pytest.mark.asyncio
async def test_export_my_messages_schema_matches_main() -> None:
    """Published FastMCP schema keeps all 6 top-level parameters, types, and defaults from main."""
    mcp = FastMCP("test-style-schema")
    tools_style.register_tools(mcp)
    tool = await mcp.get_tool("slack_export_my_messages")
    assert tool is not None
    assert tool.parameters == EXPECTED_EXPORT_SCHEMA

    with pytest.raises(ValidationError):
        await tool.run({"unknown_param": True})


@pytest.mark.asyncio
async def test_export_my_messages_and_status_use_to_thread(tmp_path: Path) -> None:
    """Exporting messages and checking status should offload all file I/O via asyncio.to_thread."""
    mcp = FastMCP("test-style-run")
    tools_style.register_tools(mcp)
    export_tool = await mcp.get_tool("slack_export_my_messages")
    status_tool = await mcp.get_tool("slack_export_status")
    assert export_tool is not None and status_tool is not None

    stack, calls = _patch_style_env(tmp_path, FakeSlackSession())
    with stack:
        export_out = _extract_text(
            await export_tool.run({"months": 1, "include_channels": False, "include_threads": False})
        )
        status_out = _extract_text(await status_tool.run({}))

    assert "Export complete" in export_out
    assert "_reset_export_files" in calls
    assert "_append_text" in calls
    assert "_write_json_file" in calls
    assert "_read_json_file" in calls

    corpus = (tmp_path / "slack_corpus.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(corpus) == 1
    assert json.loads(corpus[0])["text"] == "hello world"

    ctx = (tmp_path / "slack_corpus_context.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ctx) == 1
    assert json.loads(ctx[0])["user"] == "U_OTHER"

    assert "Last export:" in status_out
    assert "Messages: 1" in status_out


@pytest.mark.asyncio
async def test_export_yaml_format_and_cancel(tmp_path: Path) -> None:
    """Top-level include_groups and output_format='yaml' work and cancel reports idle when not running."""
    mcp = FastMCP("test-style-yaml")
    tools_style.register_tools(mcp)
    export_tool = await mcp.get_tool("slack_export_my_messages")
    cancel_tool = await mcp.get_tool("slack_export_cancel")
    assert export_tool is not None and cancel_tool is not None

    stack, _calls = _patch_style_env(tmp_path, FakeSlackSession())
    with stack:
        export_out = _extract_text(
            await export_tool.run(
                {
                    "months": 1,
                    "include_channels": False,
                    "include_groups": False,
                    "include_threads": False,
                    "output_format": "yaml",
                }
            )
        )
        cancel_out = _extract_text(await cancel_tool.run({}))

    assert "Export complete" in export_out
    yaml_text = (tmp_path / "slack_corpus.yaml").read_text(encoding="utf-8")
    assert "text: hello world" in yaml_text
    assert "No export in progress" in cancel_out
