"""Tests for scripts/run_slack_export.py."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from scripts import run_slack_export


class FakeSlackSession:
    """Minimal async SlackSession double for export tests."""

    def __init__(
        self,
        user_id: str = "U123",
        conversations: list[dict[str, Any]] | None = None,
        history: dict[str, list[dict[str, Any]]] | None = None,
        counts: dict[str, Any] | None = None,
        raise_enterprise: bool = False,
    ) -> None:
        self.user_id = user_id
        self._conversations = conversations or []
        self._history = history or {}
        self._counts = counts or {"ok": False, "error": "no_counts"}
        self._raise_enterprise = raise_enterprise

    async def validate_session(self) -> None:
        """Pretend session validation succeeded."""

    async def get_user_conversations(self, types: str, limit: int) -> list[dict[str, Any]]:
        """Return configured conversations or raise enterprise restriction."""
        assert types
        assert limit > 0
        if self._raise_enterprise:
            raise RuntimeError("enterprise_is_restricted")
        return self._conversations

    async def get_client_counts(self) -> dict[str, Any]:
        """Return configured client.counts payload."""
        return self._counts

    async def get_channel_history(
        self, channel_id: str, limit: int = 100, latest: str | None = None
    ) -> list[dict[str, Any]]:
        """Return configured messages for channel_id."""
        assert limit > 0
        assert latest is None or isinstance(latest, str)
        return self._history.get(channel_id, [])


@pytest.mark.asyncio
async def test_run_export_writes_corpus_context_and_metadata_via_threads(tmp_path: Path) -> None:
    """run_export should write JSONL outputs and metadata via asyncio.to_thread."""
    fake_session = FakeSlackSession(
        user_id="U_ME",
        conversations=[{"id": "C1", "name": "general", "is_im": False, "is_mpim": False, "is_private": False}],
        history={
            "C1": [
                {
                    "user": "U_ME",
                    "text": "hello team",
                    "ts": "1700000001.000100",
                    "thread_ts": "1700000000.000100",
                    "reactions": [{"name": "thumbsup"}],
                    "files": [{"id": "F1"}],
                },
                {"user": "U_OTHER", "text": "hi back", "ts": "1700000002.000100"},
            ]
        },
    )

    to_thread_calls: list[str] = []
    real_to_thread = run_slack_export.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        to_thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    with (
        patch.object(run_slack_export, "STYLE_DIR", tmp_path),
        patch.object(run_slack_export, "load_config", return_value={"slack": {"auth": {"xoxc_token": "tok"}}}),
        patch.object(run_slack_export, "SlackSession", return_value=fake_session),
        patch.object(run_slack_export.asyncio, "sleep", new_callable=AsyncMock),
        patch.object(run_slack_export.asyncio, "to_thread", side_effect=spy_to_thread),
    ):
        await run_slack_export.run_export(months=2)

    assert "_reset_output_files" in to_thread_calls
    assert "_append_jsonl_lines" in to_thread_calls
    assert "_write_json_file" in to_thread_calls

    mine_lines = (tmp_path / "slack_corpus.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(mine_lines) == 1
    mine = json.loads(mine_lines[0])
    assert mine["text"] == "hello team"
    assert mine["is_thread_reply"] is True
    assert mine["has_attachments"] is True
    assert mine["channel_type"] == "public_channel"

    ctx_lines = (tmp_path / "slack_corpus_context.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ctx_lines) == 1
    assert json.loads(ctx_lines[0])["user"] == "U_OTHER"

    metadata = json.loads((tmp_path / "export_metadata.json").read_text(encoding="utf-8"))
    assert metadata["months_exported"] == 2
    assert metadata["total_messages_scanned"] == 2
    assert metadata["my_messages_exported"] == 1
    assert metadata["channels_processed"] == 1
    assert metadata["user_id"] == "U_ME"


@pytest.mark.asyncio
async def test_run_export_enterprise_fallback(tmp_path: Path) -> None:
    """Enterprise restriction should fall back to client.counts and export those channels."""
    fake_session = FakeSlackSession(
        user_id="U_ME",
        raise_enterprise=True,
        counts={"ok": True, "ims": ["D1"], "mpims": [{"id": "G1"}], "channels": [{"id": "C9"}]},
        history={"D1": [{"user": "U_ME", "text": "dm msg", "ts": "1700000003.000100"}]},
    )
    with (
        patch.object(run_slack_export, "STYLE_DIR", tmp_path),
        patch.object(run_slack_export, "load_config", return_value={"slack": {"auth": {"xoxc_token": "tok"}}}),
        patch.object(run_slack_export, "SlackSession", return_value=fake_session),
        patch.object(run_slack_export.asyncio, "sleep", new_callable=AsyncMock),
    ):
        await run_slack_export.run_export(months=1)

    metadata = json.loads((tmp_path / "export_metadata.json").read_text(encoding="utf-8"))
    assert metadata["channels_processed"] == 3
    assert metadata["my_messages_exported"] == 1


@pytest.mark.asyncio
async def test_run_export_exits_cleanly_without_token(tmp_path: Path) -> None:
    """Missing xoxc_token should return without creating files."""
    with (
        patch.object(run_slack_export, "STYLE_DIR", tmp_path),
        patch.object(run_slack_export, "load_config", return_value={}),
    ):
        await run_slack_export.run_export(months=1)

    assert not (tmp_path / "slack_corpus.jsonl").exists()
