"""Tests for the YAML memory adapter (tool_modules/aa_memory_yaml/src/adapter.py)."""

from datetime import datetime
from unittest.mock import patch

import yaml

from services.memory_abstraction.models import SourceFilter
from tool_modules.aa_memory_yaml.src import adapter as yaml_adapter
from tool_modules.aa_memory_yaml.src.adapter import YamlMemoryAdapter
from tool_modules.common.errors import COMMON_ERRORS


async def test_store_and_merge_dict_uses_to_thread(tmp_path, monkeypatch):
    """Store creates directories, merges dict payloads, and runs file I/O off the event loop."""
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    adapter = YamlMemoryAdapter()
    thread_calls = []
    real_to_thread = yaml_adapter.asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    with patch.object(yaml_adapter.asyncio, "to_thread", side_effect=spy_to_thread):
        first = await adapter.store("state/current_work", {"current_branch": "main", "notes": "hello"})
        second = await adapter.store("state/current_work", {"notes": "updated"})
        scalar = await adapter.store("state/note.yaml", "plain text")

    assert first.found is True
    assert second.found is True
    assert scalar.found is True
    assert thread_calls == ["_store_yaml_file", "_store_yaml_file", "_store_yaml_file"]

    stored = yaml.safe_load((tmp_path / "state" / "current_work.yaml").read_text(encoding="utf-8"))
    assert stored == {"current_branch": "main", "notes": "updated"}
    assert yaml.safe_load((tmp_path / "state" / "note.yaml").read_text(encoding="utf-8")) == "plain text"


async def test_store_returns_error_result_on_io_failure(tmp_path, monkeypatch):
    """Recoverable I/O errors during store return an error AdapterResult."""
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    adapter = YamlMemoryAdapter()

    with patch.object(yaml_adapter, "_store_yaml_file", side_effect=OSError("disk full")):
        result = await adapter.store("state/current_work", {"a": 1})

    assert result.found is False
    assert result.error == "disk full"


async def test_query_with_filter_key_and_utc_timestamp(tmp_path, monkeypatch):
    """Querying a specific key reads via to_thread and records a timezone-aware UTC modified timestamp."""
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    adapter = YamlMemoryAdapter()
    await adapter.store(
        "state/current_work",
        {
            "active_issues": [{"key": "AAP-1", "status": "In Progress", "branch": "feat/x"}],
            "current_branch": "feat/x",
            "notes": "working on fix",
        },
    )

    result = await adapter.query("what branch", SourceFilter(name="yaml", key="state/current_work"))

    assert result.found is True
    assert len(result.items) == 1
    item = result.items[0]
    assert item.summary == "Current work: 1 active issue(s)"
    assert "AAP-1: In Progress (branch: feat/x)" in item.content
    assert "Current Branch:** feat/x" in item.content
    modified = datetime.fromisoformat(item.metadata["modified"])
    assert modified.tzinfo is not None


async def test_query_and_search_format_patterns_environments_and_generic(tmp_path, monkeypatch):
    """Keyword matching selects relevant sections and formats patterns, environments, and generic YAML."""
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    adapter = YamlMemoryAdapter()
    await adapter.store(
        "learned/patterns",
        {"error_patterns": [{"pattern": "OOM", "fix": "increase limit"}]},
    )
    await adapter.store(
        "state/environments",
        {"stage": {"status": "healthy"}, "prod": {"status": "degraded"}},
    )
    await adapter.store("state/shared_context", {"team": "platform"})

    patterns_res = await adapter.search("known error pattern")
    assert patterns_res.found is True
    assert patterns_res.items[0].summary == "Learned patterns: 1 entries"
    assert "- OOM: increase limit" in patterns_res.items[0].content

    env_res = await adapter.query("stage environment health")
    assert env_res.found is True
    assert "stage" in env_res.items[0].summary
    assert "**prod:** degraded" in env_res.items[0].content

    ctx_res = await adapter.query("team preferences")
    assert ctx_res.found is True
    assert ctx_res.items[0].summary == "Memory: state/shared_context"
    assert "team: platform" in ctx_res.items[0].content


async def test_query_handles_missing_empty_and_corrupt_yaml(tmp_path, monkeypatch):
    """Missing, empty, or invalid YAML files are skipped cleanly instead of raising."""
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    adapter = YamlMemoryAdapter()

    missing = await adapter.query("unmatched question")
    assert missing.found is False

    empty_file = tmp_path / "state" / "current_work.yaml"
    empty_file.parent.mkdir(parents=True, exist_ok=True)
    empty_file.write_text("", encoding="utf-8")
    assert (await adapter.query("working on")).found is False

    empty_file.write_text(":\n  - [\ninvalid", encoding="utf-8")
    assert (await adapter.query("working on")).found is False


async def test_health_check_reports_healthy_missing_and_error(tmp_path, monkeypatch):
    """Health check reports directory status, file count, missing directory, and I/O failures."""
    adapter = YamlMemoryAdapter()
    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path / "does_not_exist")
    missing = await adapter.health_check()
    assert missing.healthy is False
    assert "not found" in (missing.error or "")

    monkeypatch.setattr(yaml_adapter, "MEMORY_DIR", tmp_path)
    await adapter.store("state/current_work", {"notes": "ok"})
    healthy = await adapter.health_check()
    assert healthy.healthy is True
    assert healthy.details["file_count"] == 1

    with patch.object(yaml_adapter.Path, "rglob", side_effect=OSError("permission denied")):
        failed = await adapter.health_check()
    assert failed.healthy is False
    assert failed.error == "permission denied"


def test_yaml_adapter_errors_include_common_and_yaml_errors():
    """Recoverable error tuple combines COMMON_ERRORS with yaml.YAMLError."""
    assert set(yaml_adapter.YAML_ADAPTER_ERRORS) == {*COMMON_ERRORS, yaml.YAMLError}
