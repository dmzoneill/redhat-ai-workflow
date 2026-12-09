"""Tests for tool_modules/aa_workflow/src/poll_engine.py - Event-based polling triggers."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import FastMCPError, ToolError

from tool_modules.aa_workflow.src import poll_engine as poll_module
from tool_modules.aa_workflow.src.poll_engine import (
    PollCondition,
    PollEngine,
    PollSource,
    get_poll_engine,
    init_poll_engine,
    parse_duration,
)
from tool_modules.common.errors import COMMON_ERRORS


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


def _dedup(engine):
    """Return the engine's deduplication state (tests only)."""
    return _private(engine, "_dedup")


def _local_now():
    """Return the current local time as a timezone-aware datetime."""
    return datetime.now().astimezone()


# ==================== parse_duration ====================


class TestParseDuration:
    """Tests for parse_duration."""

    @pytest.mark.parametrize(
        "input_str,expected",
        [
            # Seconds
            ("30s", timedelta(seconds=30)),
            ("10sec", timedelta(seconds=10)),
            ("5second", timedelta(seconds=5)),
            ("1seconds", timedelta(seconds=1)),
            # Minutes
            ("5m", timedelta(minutes=5)),
            ("10min", timedelta(minutes=10)),
            ("1minute", timedelta(minutes=1)),
            ("30minutes", timedelta(minutes=30)),
            # Hours
            ("1h", timedelta(hours=1)),
            ("2hr", timedelta(hours=2)),
            ("3hour", timedelta(hours=3)),
            ("4hours", timedelta(hours=4)),
            # Days
            ("1d", timedelta(days=1)),
            ("3day", timedelta(days=3)),
            ("7days", timedelta(days=7)),
            # Weeks
            ("1w", timedelta(weeks=1)),
            ("2week", timedelta(weeks=2)),
            ("3weeks", timedelta(weeks=3)),
            # Whitespace
            ("  5m  ", timedelta(minutes=5)),
            ("10 h", timedelta(hours=10)),
        ],
    )
    def test_valid_durations(self, input_str, expected):
        """Valid durations."""
        assert parse_duration(input_str) == expected

    @pytest.mark.parametrize(
        "input_str,match",
        [
            ("abc", "Invalid duration"),
            ("5y", "Unknown duration unit"),
            ("", None),
        ],
        ids=["invalid_format", "unknown_unit", "empty_string"],
    )
    def test_invalid_durations(self, input_str, match):
        """Invalid durations."""
        if match:
            with pytest.raises(ValueError, match=match):
                parse_duration(input_str)
        else:
            with pytest.raises(ValueError):
                parse_duration(input_str)


# ==================== PollCondition ====================


class TestPollCondition:
    """Tests for PollCondition."""

    def test_any_condition_default(self):
        """Any condition default."""
        cond = PollCondition("")
        assert cond.condition_type == "any"

    def test_any_condition_explicit(self):
        """Any condition explicit."""
        cond = PollCondition("any")
        assert cond.condition_type == "any"

    def test_any_condition_case_insensitive(self):
        """Any condition case insensitive."""
        cond = PollCondition("ANY")
        assert cond.condition_type == "any"

    def test_count_condition(self):
        """Count condition."""
        cond = PollCondition("count > 5")
        assert cond.condition_type == "count"
        assert cond.operator == ">"
        assert cond.threshold == 5

    def test_count_condition_gte(self):
        """Count condition gte."""
        cond = PollCondition("count >= 10")
        assert cond.condition_type == "count"
        assert cond.operator == ">="
        assert cond.threshold == 10

    def test_age_condition(self):
        """Age condition."""
        cond = PollCondition("age > 3d")
        assert cond.condition_type == "age"
        assert cond.operator == ">"
        assert cond.threshold_duration == timedelta(days=3)

    def test_age_condition_hours(self):
        """Age condition hours."""
        cond = PollCondition("age > 2h")
        assert cond.condition_type == "age"
        assert cond.threshold_duration == timedelta(hours=2)

    # ---- evaluate ----

    def test_evaluate_any_with_items(self):
        """Evaluate any with items."""
        cond = PollCondition("any")
        met, items = cond.evaluate([{"id": 1}])
        assert met is True
        assert len(items) == 1

    def test_evaluate_any_no_items(self):
        """Evaluate any no items."""
        cond = PollCondition("any")
        met, _ = cond.evaluate([])
        assert met is False

    @pytest.mark.parametrize(
        "condition,items,expected_met",
        [
            ("count > 0", [{"id": 1}, {"id": 2}], True),
            ("count > 5", [{"id": 1}], False),
            ("count == 2", [{"id": 1}, {"id": 2}], True),
            ("count = 1", [{"id": 1}], True),
            ("count != 0", [{"id": 1}], True),
            ("count <> 0", [{"id": 1}], True),
            ("count < 3", [{"id": 1}], True),
            ("count <= 2", [{"id": 1}, {"id": 2}], True),
            ("count >= 2", [{"id": 1}, {"id": 2}], True),
        ],
        ids=[
            "gt_met",
            "gt_not_met",
            "eq_double",
            "eq_single",
            "ne",
            "ne_diamond",
            "lt",
            "lte",
            "gte",
        ],
    )
    def test_evaluate_count_operators(self, condition, items, expected_met):
        """Evaluate count operators."""
        cond = PollCondition(condition)
        met, _ = cond.evaluate(items)
        assert met is expected_met


class TestPollConditionAge:
    """Tests for PollCondition age conditions and the comparison helpers."""

    def test_evaluate_age_gt_met(self):
        """Evaluate age gt met."""
        cond = PollCondition("age > 1h")
        old_date = (_local_now() - timedelta(hours=2)).isoformat()
        met, items = cond.evaluate([{"id": 1, "created_at": old_date}])
        assert met is True
        assert len(items) == 1

    def test_evaluate_age_gt_not_met(self):
        """Evaluate age gt not met."""
        cond = PollCondition("age > 1d")
        recent_date = _local_now().isoformat()
        met, items = cond.evaluate([{"id": 1, "created_at": recent_date}])
        assert met is False
        assert len(items) == 0

    def test_evaluate_age_lt(self):
        """Evaluate age lt."""
        cond = PollCondition("age < 1d")
        recent_date = _local_now().isoformat()
        met, _ = cond.evaluate([{"id": 1, "created_at": recent_date}])
        assert met is True

    def test_evaluate_age_gte(self):
        """Evaluate age gte."""
        cond = PollCondition("age >= 1s")
        old_date = (_local_now() - timedelta(seconds=5)).isoformat()
        met, _ = cond.evaluate([{"id": 1, "created_at": old_date}])
        assert met is True

    def test_evaluate_age_lte(self):
        """Evaluate age lte."""
        cond = PollCondition("age <= 1d")
        recent_date = _local_now().isoformat()
        met, _ = cond.evaluate([{"id": 1, "created_at": recent_date}])
        assert met is True

    def test_evaluate_age_uses_updated_at(self):
        """Evaluate age uses updated at."""
        cond = PollCondition("age > 1h")
        old_date = (_local_now() - timedelta(hours=2)).isoformat()
        met, _ = cond.evaluate([{"id": 1, "updated_at": old_date}])
        assert met is True

    def test_evaluate_age_uses_date_field(self):
        """Evaluate age uses date field."""
        cond = PollCondition("age > 1h")
        old_date = (_local_now() - timedelta(hours=2)).isoformat()
        met, _ = cond.evaluate([{"id": 1, "date": old_date}])
        assert met is True

    def test_evaluate_age_no_date_field(self):
        """Evaluate age no date field."""
        cond = PollCondition("age > 1h")
        met, _ = cond.evaluate([{"id": 1}])
        assert met is False

    def test_evaluate_age_with_z_suffix(self):
        """Evaluate age with z suffix."""
        cond = PollCondition("age > 1h")
        old_date = (_local_now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        met, _ = cond.evaluate([{"created_at": old_date}])
        assert met is True

    def test_evaluate_age_with_timezone_offset(self):
        """Evaluate age with timezone offset."""
        cond = PollCondition("age > 1h")
        old_date = (_local_now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        met, _ = cond.evaluate([{"created_at": old_date}])
        assert met is True

    def test_evaluate_age_invalid_date(self):
        """Evaluate age invalid date."""
        cond = PollCondition("age > 1h")
        met, _ = cond.evaluate([{"created_at": "not-a-date"}])
        assert met is False

    def test_evaluate_unknown_type(self):
        """Evaluate unknown type."""
        cond = PollCondition("")
        cond.condition_type = "unknown"
        met, items = cond.evaluate([{"id": 1}])
        assert met is False
        assert not items

    # ---- _compare ----

    def test_compare_operators(self):
        """Compare operators."""
        cond = PollCondition("count > 0")
        assert cond.compare(5, 3) is True
        cond.operator = ">="
        assert cond.compare(3, 3) is True
        cond.operator = "<"
        assert cond.compare(2, 3) is True
        cond.operator = "<="
        assert cond.compare(3, 3) is True
        cond.operator = "=="
        assert cond.compare(3, 3) is True
        cond.operator = "!="
        assert cond.compare(4, 3) is True
        cond.operator = "??"
        assert cond.compare(3, 3) is False

    # ---- _compare_duration ----

    def test_compare_duration_operators(self):
        """Compare duration operators."""
        cond = PollCondition("age > 1h")
        t1 = timedelta(hours=2)
        t2 = timedelta(hours=1)

        cond.operator = ">"
        assert cond.compare_duration(t1, t2) is True
        cond.operator = ">="
        assert cond.compare_duration(t2, t2) is True
        cond.operator = "<"
        assert cond.compare_duration(t2, t1) is True
        cond.operator = "<="
        assert cond.compare_duration(t2, t2) is True
        cond.operator = "??"
        assert cond.compare_duration(t1, t2) is False


# ==================== PollSource ====================


class TestPollSource:
    """Tests for PollSource."""

    def test_init(self):
        """Init."""
        source = PollSource(
            name="test",
            source_type="gitlab_mr_list",
            args={"state": "opened"},
            condition="count > 0",
        )
        assert source.name == "test"
        assert source.source_type == "gitlab_mr_list"
        assert source.last_poll is None
        assert source.last_result == []

    @pytest.mark.asyncio
    async def test_poll_updates_last_poll(self):
        """Poll updates last poll."""
        source = PollSource(
            name="test",
            source_type="gitlab_mr_list",
            args={},
            condition="any",
            server=None,
        )
        await source.poll()
        assert source.last_poll is not None

    @pytest.mark.asyncio
    async def test_poll_gitlab_no_server(self):
        """Poll gitlab no server."""
        source = PollSource(
            name="test",
            source_type="gitlab_mr_list",
            args={},
            condition="any",
            server=None,
        )
        met, items = await source.poll()
        assert met is False
        assert not items

    @pytest.mark.asyncio
    async def test_poll_jira_no_server(self):
        """Poll jira no server."""
        source = PollSource(
            name="test",
            source_type="jira_search",
            args={},
            condition="any",
            server=None,
        )
        met, _ = await source.poll()
        assert met is False

    @pytest.mark.asyncio
    async def test_poll_unknown_type(self):
        """Poll unknown type."""
        source = PollSource(
            name="test",
            source_type="unknown_type",
            args={},
            condition="any",
        )
        met, _ = await source.poll()
        assert met is False

    @pytest.mark.asyncio
    async def test_poll_gitlab_success(self):
        """Poll gitlab success."""
        server = AsyncMock()
        result_text = MagicMock()
        result_text.text = "!42 - Fix bug (author) - 2024-01-01\n!43 - New feature"
        server.call_tool.return_value = [result_text]

        source = PollSource(
            name="mrs",
            source_type="gitlab_mr_list",
            args={"state": "opened"},
            condition="count > 0",
            server=server,
        )
        met, items = await source.poll()
        assert met is True
        assert len(items) == 2
        assert items[0]["id"] == "42"
        assert items[0]["created_at"] == "2024-01-01"

    @pytest.mark.asyncio
    async def test_poll_gitlab_error(self):
        """Poll gitlab error."""
        server = AsyncMock()
        server.call_tool.side_effect = RuntimeError("API error")

        source = PollSource(
            name="mrs",
            source_type="gitlab_mr_list",
            args={},
            condition="any",
            server=server,
        )
        met, _ = await source.poll()
        assert met is False

    @pytest.mark.asyncio
    async def test_poll_jira_success(self):
        """Poll jira success."""
        server = AsyncMock()
        result_text = MagicMock()
        result_text.text = "AAP-100 - Bug in billing\nAAP-200 - Feature request"
        server.call_tool.return_value = [result_text]

        source = PollSource(
            name="issues",
            source_type="jira_search",
            args={"jql": "project=AAP"},
            condition="count > 0",
            server=server,
        )
        met, items = await source.poll()
        assert met is True
        assert len(items) == 2
        assert items[0]["key"] == "AAP-100"

    @pytest.mark.asyncio
    async def test_poll_jira_error(self):
        """Poll jira error."""
        server = AsyncMock()
        server.call_tool.side_effect = RuntimeError("Jira down")

        source = PollSource(
            name="issues",
            source_type="jira_search",
            args={},
            condition="any",
            server=server,
        )
        met, _ = await source.poll()
        assert met is False

    @pytest.mark.asyncio
    async def test_poll_tool_error_in_fetch(self):
        """Poll swallows fastmcp tool errors raised while fetching."""
        source = PollSource(
            name="test",
            source_type="jira_search",
            args={},
            condition="any",
            server=AsyncMock(),
        )
        source.server.call_tool.side_effect = ToolError("boom")
        met, items = await source.poll()
        assert met is False
        assert not items

    @pytest.mark.asyncio
    async def test_poll_unknown_source_type(self):
        """Poll returns nothing for an unknown source type."""
        source = PollSource(name="test", source_type="nope", args={}, condition="any")
        met, items = await source.poll()
        assert met is False
        assert not items

    @pytest.mark.asyncio
    async def test_poll_unexpected_error_propagates(self):
        """Poll does not hide errors outside the expected failure set."""
        source = PollSource(
            name="test",
            source_type="gitlab_mr_list",
            args={},
            condition="any",
            server=AsyncMock(),
        )
        source.server.call_tool.side_effect = KeyError("x")  # LookupError: handled
        await source.poll()
        source.server.call_tool.side_effect = ZeroDivisionError("bug")
        with pytest.raises(ZeroDivisionError):
            await source.poll()

    @pytest.mark.asyncio
    async def test_poll_exception_in_fetch(self):
        """Poll exception in fetch."""
        source = PollSource(
            name="test",
            source_type="gitlab_mr_list",
            args={},
            condition="any",
            server=AsyncMock(),
        )
        source.server.call_tool.side_effect = RuntimeError("Unexpected")
        met, items = await source.poll()
        assert met is False
        assert not items

    # ---- _parse_mr_list ----

    def test_parse_mr_list(self):
        """Parse mr list."""
        source = PollSource("t", "gitlab_mr_list", {}, "any")
        items = source.parse_mr_list("# Open MRs\n!10 - Title A - 2024-06-15\n!20 - Title B\n\n")
        assert len(items) == 2
        assert items[0]["id"] == "10"
        assert items[0]["created_at"] == "2024-06-15"
        assert items[1]["id"] == "20"
        assert items[1]["created_at"] is None

    def test_parse_mr_list_empty(self):
        """Parse mr list empty."""
        source = PollSource("t", "gitlab_mr_list", {}, "any")
        items = source.parse_mr_list("")
        assert not items

    def test_parse_mr_list_no_matches(self):
        """Parse mr list no matches."""
        source = PollSource("t", "gitlab_mr_list", {}, "any")
        items = source.parse_mr_list("No MRs found")
        assert not items

    # ---- _parse_jira_list ----

    def test_parse_jira_list(self):
        """Parse jira list."""
        source = PollSource("t", "jira_search", {}, "any")
        items = source.parse_jira_list("AAP-123 - Bug\nAAP-456 - Feature\n")
        assert len(items) == 2
        assert items[0]["key"] == "AAP-123"

    def test_parse_jira_list_empty(self):
        """Parse jira list empty."""
        source = PollSource("t", "jira_search", {}, "any")
        items = source.parse_jira_list("")
        assert not items


# ==================== PollEngine ====================


class TestPollEngine:
    """Tests for PollEngine."""

    def test_init(self):
        """Init."""
        engine = PollEngine()
        assert _private(engine, "_running") is False
        assert not engine.sources
        assert engine.jobs == []

    def test_configure(self):
        """Configure."""
        engine = PollEngine()
        engine.configure(
            poll_sources={
                "gitlab_mrs": {
                    "type": "gitlab_mr_list",
                    "args": {"state": "opened"},
                    "condition": "count > 0",
                },
            },
            poll_jobs=[
                {"name": "check_mrs", "condition": "gitlab_mrs", "skill": "review_pr"},
            ],
        )
        assert "gitlab_mrs" in engine.sources
        assert len(engine.jobs) == 1

    def test_get_status(self):
        """Get status."""
        engine = PollEngine()
        engine.configure(
            poll_sources={"src1": {"type": "t", "args": {}, "condition": "any"}},
            poll_jobs=[{"name": "j1"}],
        )
        status = engine.get_status()
        assert status["running"] is False
        assert "src1" in status["sources"]
        assert status["jobs"] == 1
        assert status["triggered_items_cached"] == 0

    # ---- _hash_item ----

    def test_hash_item_with_id(self):
        """Hash item with id."""
        engine = PollEngine()
        h = _private(engine, "_hash_item")("job1", {"id": "42"})
        expected = "f4a77cbda1b8d72bb5290138911451d6"
        assert h == expected

    def test_hash_item_with_key(self):
        """Hash item with key."""
        engine = PollEngine()
        h = _private(engine, "_hash_item")("job1", {"key": "AAP-100"})
        expected = "07dab7845d3790771b5e98e2299c91ea"
        assert h == expected

    def test_hash_item_fallback_to_str(self):
        """Hash item fallback to str."""
        engine = PollEngine()
        item = {"title": "something"}
        h = _private(engine, "_hash_item")("job1", item)
        assert h == _private(engine, "_hash_item")("job1", dict(item))
        assert len(h) == 32
        assert h != _private(engine, "_hash_item")("job1", {"title": "other"})

    # ---- _filter_triggered ----

    def test_filter_triggered_new_items(self):
        """Filter triggered new items."""
        engine = PollEngine()
        items = [{"id": "1"}, {"id": "2"}]
        new = _private(engine, "_filter_triggered")("job1", items)
        assert len(new) == 2

    def test_filter_triggered_dedup(self):
        """Filter triggered dedup."""
        engine = PollEngine()
        items = [{"id": "1"}, {"id": "2"}]
        _private(engine, "_filter_triggered")("job1", items)
        # Second call should filter out already-triggered items
        new = _private(engine, "_filter_triggered")("job1", items)
        assert len(new) == 0

    def test_filter_triggered_ttl_expiry(self):
        """Filter triggered ttl expiry."""
        engine = PollEngine()
        items = [{"id": "1"}]
        _private(engine, "_filter_triggered")("job1", items)
        # Manually expire the hash
        for k in _dedup(engine).hashes:
            _dedup(engine).hashes[k] = _local_now() - timedelta(hours=25)
        new = _private(engine, "_filter_triggered")("job1", items)
        assert len(new) == 1

    def test_filter_triggered_max_size(self):
        """Filter triggered max size."""
        engine = PollEngine()
        _dedup(engine).max_entries = 5
        # Add 10 items
        for i in range(10):
            _private(engine, "_filter_triggered")("job1", [{"id": str(i)}])
        # Should be capped after cleanup
        _private(engine, "_filter_triggered")("job1", [{"id": "new"}])
        assert len(_dedup(engine).hashes) <= 6  # 5 + 1 new

    # ---- _trigger_job ----

    @pytest.mark.asyncio
    async def test_trigger_job_no_callback(self):
        """Trigger job no callback."""
        engine = PollEngine(job_callback=None)
        # Test verifies no exception is raised
        await _private(engine, "_trigger_job")(
            {"name": "test", "skill": "deploy", "inputs": {}},
            [{"id": "1"}],
        )
        assert True

    @pytest.mark.asyncio
    async def test_trigger_job_with_callback(self):
        """Trigger job with callback."""
        callback = AsyncMock()
        engine = PollEngine(job_callback=callback)
        job = {
            "name": "test_job",
            "skill": "deploy",
            "inputs": {"env": "stage"},
            "notify": ["slack"],
        }
        items = [{"id": "1"}, {"id": "2"}]
        await _private(engine, "_trigger_job")(job, items)
        callback.assert_awaited_once()
        call_kwargs = callback.call_args[1]
        assert call_kwargs["job_name"] == "test_job"
        assert call_kwargs["skill"] == "deploy"
        assert call_kwargs["inputs"]["_triggered_count"] == 2
        assert call_kwargs["inputs"]["_triggered_items"] == items
        assert call_kwargs["inputs"]["env"] == "stage"
        assert call_kwargs["notify"] == ["slack"]

    @pytest.mark.asyncio
    async def test_trigger_job_callback_error(self):
        """Trigger job callback error."""
        callback = AsyncMock(side_effect=RuntimeError("Callback failed"))
        engine = PollEngine(job_callback=callback)
        # Test verifies no exception is raised
        await _private(engine, "_trigger_job")({"name": "test", "skill": "s", "inputs": {}}, [{"id": "1"}])
        callback.assert_awaited_once()
        assert callback.await_count == 1

    # ---- poll_now ----

    @pytest.mark.asyncio
    async def test_poll_now_source_not_found(self):
        """Poll now source not found."""
        engine = PollEngine()
        result = await engine.poll_now("nonexistent")
        assert result["success"] is False
        assert "not found" in result["error"]

    @pytest.mark.asyncio
    async def test_poll_now_success(self):
        """Poll now success."""
        engine = PollEngine()
        source = PollSource(
            name="test",
            source_type="jira_search",
            args={},
            condition="any",
            server=AsyncMock(),
        )
        result_text = MagicMock()
        result_text.text = "AAP-100 - Bug"
        source.server.call_tool.return_value = [result_text]
        engine.sources["test"] = source

        result = await engine.poll_now("test")
        assert result["success"] is True
        assert result["condition_met"] is True
        assert result["items_count"] == 1

    @pytest.mark.asyncio
    async def test_poll_now_limits_items(self):
        """Poll now limits items."""
        engine = PollEngine()
        source = PollSource(
            name="test",
            source_type="jira_search",
            args={},
            condition="any",
            server=AsyncMock(),
        )
        lines = "\n".join(f"AAP-{i} - Issue {i}" for i in range(20))
        result_text = MagicMock()
        result_text.text = lines
        source.server.call_tool.return_value = [result_text]
        engine.sources["test"] = source

        result = await engine.poll_now("test")
        assert len(result["items"]) <= 10

    # ---- start / stop ----

    @pytest.mark.asyncio
    async def test_start_stop(self):
        """Start stop."""
        engine = PollEngine()
        engine.configure(poll_sources={}, poll_jobs=[])
        await engine.start()
        assert _private(engine, "_running") is True
        assert _private(engine, "_task") is not None
        await engine.stop()
        assert _private(engine, "_running") is False

    @pytest.mark.asyncio
    async def test_start_idempotent(self):
        """Start idempotent."""
        engine = PollEngine()
        engine.configure(poll_sources={}, poll_jobs=[])
        await engine.start()
        task1 = _private(engine, "_task")
        await engine.start()  # Should not create another task
        assert _private(engine, "_task") is task1
        await engine.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_the_poll_task_and_waits_for_it(self):
        """Stop cancels the running poll task and returns once it has finished."""
        engine = PollEngine()
        engine.configure(poll_sources={}, poll_jobs=[])
        await engine.start()
        task = _private(engine, "_task")
        await engine.stop()
        assert task.done()
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_stop_survives_a_poll_task_that_fails_while_being_cancelled(self):
        """A poll task that raises while it is cancelled does not break stop."""

        async def failing_poll():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise RuntimeError("poll broke") from None

        engine = PollEngine()
        task = asyncio.create_task(failing_poll())
        _set_private(engine, "_task", task)
        await asyncio.sleep(0)
        await engine.stop()
        assert isinstance(task.exception(), RuntimeError)


# ==================== Global functions ====================


class TestGlobalFunctions:
    """Tests for module-level convenience functions."""

    def test_init_poll_engine(self):
        """Init poll engine."""
        callback = AsyncMock()
        engine = init_poll_engine(job_callback=callback)
        assert isinstance(engine, PollEngine)
        assert engine.job_callback is callback

    def test_get_poll_engine(self):
        """Get poll engine."""
        init_poll_engine()
        engine = get_poll_engine()
        assert isinstance(engine, PollEngine)

    def test_get_poll_engine_none(self):
        """Get poll engine none."""
        original = _private(poll_module, "_REGISTRY").engine
        _private(poll_module, "_REGISTRY").engine = None
        assert get_poll_engine() is None
        _private(poll_module, "_REGISTRY").engine = original


def test_poll_errors_add_fastmcp_errors_to_the_common_ones():
    """Polling recovers from the common failures plus fastmcp's tool errors."""
    assert set(poll_module.POLL_ERRORS) == {*COMMON_ERRORS, FastMCPError}
