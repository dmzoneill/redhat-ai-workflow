"""Tests for tool_modules/aa_performance/src/tools_basic.py."""

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tool_modules.aa_performance.src import tools_basic


def _make_fake_engine(tmp_path: Path) -> MagicMock:
    """Create a fake ScoringEngine backed by tmp_path."""
    daily_dir = tmp_path / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    engine = MagicMock()
    engine.daily_dir = daily_dir
    engine.perf_dir = tmp_path
    engine.calculate_summary.return_value = {
        "day_of_quarter": 15,
        "overall_percentage": 60,
        "quarter_start": "2026-10-01",
        "quarter_end": "2026-12-31",
        "total_events": 4,
        "cumulative_percentage": {"mentorship": 80, "leadership": 40},
        "cumulative_points": {"mentorship": 16, "leadership": 8},
        "highlights": ["Shipped feature"],
        "gaps": ["leadership"],
    }
    return engine


def _make_fake_question_mgr() -> MagicMock:
    """Create a fake QuestionManager."""
    mgr = MagicMock()
    mgr.tag_event_to_questions.return_value = ["accomplishments"]
    mgr.get_questions.return_value = [
        {
            "id": "accomplishments",
            "text": "Key accomplishments?",
            "subtext": "Focus on impact",
            "llm_summary": "Delivered major milestones",
            "manual_notes": [{"text": "Presented at town hall"}],
        }
    ]
    mgr.get_questions_summary.return_value = [{"id": "accomplishments"}]
    return mgr


def _get_registered_tools() -> dict[str, Any]:
    """Register performance tools against a mock FastMCP and return name -> fn map."""
    registered: dict[str, Any] = {}

    def register_tool(name: str | None = None):
        def decorator(fn: Any) -> Any:
            registered[name or fn.__name__] = fn
            return fn

        return decorator

    fake_server = MagicMock()
    fake_server.tool.side_effect = register_tool
    count = tools_basic.register_performance_tools(fake_server)
    assert count == len(registered)
    return registered


@pytest.mark.asyncio
async def test_log_activity_uses_to_thread_for_read_and_write(tmp_path: Path) -> None:
    """performance_log_activity should read and write daily JSON via asyncio.to_thread."""
    engine = _make_fake_engine(tmp_path)
    today = datetime.now(tz=timezone.utc).date()
    daily_file = engine.daily_dir / f"{today.isoformat()}.json"
    daily_file.write_text(
        json.dumps(
            {
                "date": today.isoformat(),
                "day_of_quarter": 15,
                "events": [],
                "daily_points": {"mentorship": 2},
                "daily_total": 2,
            }
        ),
        encoding="utf-8",
    )

    calls: list[str] = []
    real_to_thread = tools_basic.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    tools = _get_registered_tools()
    with (
        patch.object(
            tools_basic, "get_quarter_info", return_value=(2026, 4, date(2026, 10, 1), date(2026, 12, 31), 15)
        ),
        patch.object(tools_basic, "ScoringEngine", return_value=engine),
        patch.object(tools_basic, "QuestionManager", return_value=_make_fake_question_mgr()),
        patch.object(tools_basic.asyncio, "to_thread", side_effect=spy_to_thread),
    ):
        result = await tools["performance_log_activity"]("mentorship", "Paired with new hire", points=5)

    assert "_read_json_file" in calls
    assert "_write_json_file" in calls
    assert "Logged manual activity" in result[0].text
    saved = json.loads(daily_file.read_text(encoding="utf-8"))
    assert saved["daily_points"]["mentorship"] == 7
    assert saved["daily_total"] == 7


@pytest.mark.asyncio
async def test_history_and_highlights_use_to_thread(tmp_path: Path) -> None:
    """performance_history and performance_highlights should read daily files via asyncio.to_thread."""
    engine = _make_fake_engine(tmp_path)
    today = datetime.now(tz=timezone.utc).date()
    (engine.daily_dir / f"{today.isoformat()}.json").write_text(
        json.dumps(
            {
                "date": today.isoformat(),
                "daily_total": 6,
                "events": [{"title": "Big PR", "source": "github", "points": {"technical_contribution": 6}}],
            }
        ),
        encoding="utf-8",
    )
    (engine.daily_dir / "2026-10-01.json").write_text("{broken json", encoding="utf-8")

    calls: list[str] = []
    real_to_thread = tools_basic.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    tools = _get_registered_tools()
    with (
        patch.object(
            tools_basic, "get_quarter_info", return_value=(2026, 4, date(2026, 10, 1), date(2026, 12, 31), 15)
        ),
        patch.object(tools_basic, "ScoringEngine", return_value=engine),
        patch.object(tools_basic.asyncio, "to_thread", side_effect=spy_to_thread),
    ):
        history = await tools["performance_history"](days=5)
        highlights = await tools["performance_highlights"](period="week")

    assert calls.count("_read_json_file") >= 2
    assert "6 pts (1 events)" in history[0].text
    assert "Error loading" in history[0].text
    assert "Big PR" in highlights[0].text


@pytest.mark.asyncio
async def test_export_writes_markdown_via_to_thread_and_supports_json(tmp_path: Path) -> None:
    """performance_export should write markdown report via asyncio.to_thread and support json output."""
    engine = _make_fake_engine(tmp_path)
    calls: list[str] = []
    real_to_thread = tools_basic.asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    tools = _get_registered_tools()
    with (
        patch.object(
            tools_basic, "get_quarter_info", return_value=(2026, 4, date(2026, 10, 1), date(2026, 12, 31), 15)
        ),
        patch.object(tools_basic, "ScoringEngine", return_value=engine),
        patch.object(tools_basic, "get_performance_dir", return_value=tmp_path),
        patch.object(tools_basic, "QuestionManager", return_value=_make_fake_question_mgr()),
        patch.object(tools_basic.asyncio, "to_thread", side_effect=spy_to_thread),
    ):
        md_res = await tools["performance_export"](output_format="markdown")
        json_res = await tools["performance_export"](output_format="json")

    assert "_write_text_file" in calls
    report_file = tmp_path / "report_q4_2026.md"
    assert report_file.exists()
    assert "Delivered major milestones" in report_file.read_text(encoding="utf-8")
    assert "Report exported to:" in md_res[0].text
    parsed = json.loads(json_res[0].text)
    assert parsed["overall_percentage"] == 60
    assert parsed["questions"] == [{"id": "accomplishments"}]
