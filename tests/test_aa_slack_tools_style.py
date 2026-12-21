"""Tests for tool_modules/aa_slack/src/tools_style.py."""

import json
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tool_modules.aa_slack.src import tools_style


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


def _register_style_tools() -> dict[str, Any]:
    """Register tools_style tools against a mock server and return name -> fn map."""
    registered: dict[str, Any] = {}

    def register_tool():
        def decorator(fn: Any) -> Any:
            registered[fn.__name__] = fn
            return fn

        return decorator

    fake_server = MagicMock()
    fake_server.tool.side_effect = register_tool
    tools_style.register_tools(fake_server)
    return registered


def _patch_style_env(tmp_path: Path, session: FakeSlackSession | None = None) -> tuple[ExitStack, list[str]]:
    """Patch STYLE_DIR, sleep, SlackSession, and spy on asyncio.to_thread."""
    calls: list[str] = []
    real_to_thread = tools_style.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    stack = ExitStack()
    stack.enter_context(patch.object(tools_style, "STYLE_DIR", tmp_path))
    stack.enter_context(patch.object(tools_style.asyncio, "sleep", new_callable=AsyncMock))
    stack.enter_context(patch.object(tools_style.asyncio, "to_thread", side_effect=spy_to_thread))
    if session is not None:
        stack.enter_context(patch.object(tools_style, "_get_slack_session", AsyncMock(return_value=session)))
    return stack, calls


@pytest.mark.asyncio
async def test_export_my_messages_and_status_use_to_thread(tmp_path: Path) -> None:
    """Exporting messages and checking status should offload all file I/O via asyncio.to_thread."""
    tools = _register_style_tools()
    stack, calls = _patch_style_env(tmp_path, FakeSlackSession())
    with stack:
        export_out = await tools["slack_export_my_messages"](months=1, include_channels=False, include_threads=False)
        status_out = await tools["slack_export_status"]()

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
    """ExportOptions(output_format='yaml') writes YAML docs and cancel reports idle when not running."""
    tools = _register_style_tools()
    stack, _calls = _patch_style_env(tmp_path, FakeSlackSession())
    with stack:
        export_out = await tools["slack_export_my_messages"](
            months=1,
            include_channels=False,
            include_threads=False,
            options=tools_style.ExportOptions(include_groups=False, output_format="yaml"),
        )
        cancel_out = await tools["slack_export_cancel"]()

    assert "Export complete" in export_out
    yaml_text = (tmp_path / "slack_corpus.yaml").read_text(encoding="utf-8")
    assert "text: hello world" in yaml_text
    assert "No export in progress" in cancel_out
