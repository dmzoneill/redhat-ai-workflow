"""Tests for the scheduler job runner: failure markers, error handling, options and notifications."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from fastmcp.exceptions import ToolError

from tool_modules.aa_workflow.src import scheduler_job_runner as runner_module
from tool_modules.aa_workflow.src import skill_engine
from tool_modules.aa_workflow.src.notification_engine import JobNotification
from tool_modules.aa_workflow.src.scheduler import CronScheduler
from tool_modules.aa_workflow.src.scheduler_config import RetryConfig
from tool_modules.aa_workflow.src.scheduler_failures import (
    AUTH_MARKERS,
    NETWORK_MARKERS,
    TIMEOUT_MARKERS,
    classify_failure,
)
from tool_modules.aa_workflow.src.scheduler_job_runner import JobOutcome


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _outcome(success: bool, output: str | None, error: str | None) -> JobOutcome:
    """Build a job outcome the way the runner does."""
    return {"success": success, "output": output, "error": error, "retry": {}}


@pytest.fixture(name="scheduler")
def scheduler_fixture(monkeypatch, tmp_path):
    """A scheduler whose log and state files go to a temporary home directory."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return CronScheduler()


def test_failure_markers_keep_the_scheduler_specific_sets():
    """The markers derived from the canonical lists equal the scheduler's long-standing lists."""
    assert AUTH_MARKERS == (
        "unauthorized",
        "401",
        "forbidden",
        "403",
        "token expired",
        "authentication required",
        "not authorized",
        "permission denied",
        "credentials",
    )
    assert NETWORK_MARKERS == (
        "no route to host",
        "connection refused",
        "network unreachable",
        "timeout",
        "dial tcp",
        "connection reset",
        "eof",
        "cannot connect",
        "httpsconnectionpool",
    )
    assert TIMEOUT_MARKERS == ("timed out", "deadline exceeded", "context deadline")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", "unknown"),
        ("Error: Unauthorized 401", "auth"),
        ("credentials invalid", "auth"),
        ("HTTPSConnectionPool(host='x')", "network"),
        ("connection reset by peer", "network"),
        ("request timed out", "timeout"),
        ("context deadline exceeded", "timeout"),
        ("login required", "unknown"),
        ("some random error", "unknown"),
    ],
)
def test_classify_failure(text, expected):
    """Failure text is classified as before, including wording the scheduler never treated as auth."""
    assert classify_failure(text) == expected


def test_detect_failure_type_uses_the_shared_classifier(scheduler):
    """The runner's method returns the shared classification."""
    assert _private(scheduler, "_detect_failure_type")("token expired") == "auth"


def test_skill_engine_is_imported_at_module_level():
    """The runner imports SkillExecutor at the top of the module, with no import cycle."""
    assert runner_module.SkillExecutor is skill_engine.SkillExecutor


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), yaml.YAMLError("bad yaml"), ToolError("nope"), ImportError("x")]
)
async def test_run_direct_reports_expected_skill_failures(scheduler, monkeypatch, error):
    """Expected skill failures become a failed attempt with the error text."""
    monkeypatch.setattr(CronScheduler, "_run_skill", AsyncMock(side_effect=error))
    ok, output, message = await _private(scheduler, "_run_direct")("skill", {}, "job")
    assert (ok, output, message) == (False, None, str(error))


async def test_run_direct_lets_programming_errors_propagate(scheduler, monkeypatch):
    """An error outside the expected set is not swallowed."""
    monkeypatch.setattr(CronScheduler, "_run_skill", AsyncMock(side_effect=ZeroDivisionError("bug")))
    with pytest.raises(ZeroDivisionError):
        await _private(scheduler, "_run_direct")("skill", {}, "job")


async def test_run_direct_success(scheduler, monkeypatch):
    """A successful skill run is returned as a successful attempt."""
    monkeypatch.setattr(CronScheduler, "_run_skill", AsyncMock(return_value="done"))
    assert await _private(scheduler, "_run_direct")("skill", {}, "job") == (True, "done", None)


async def test_run_skill_is_a_public_entry_point(scheduler, monkeypatch):
    """The public run_skill forwards to the private implementation with the job name."""
    private = AsyncMock(return_value="out")
    monkeypatch.setattr(CronScheduler, "_run_skill", private)
    assert await scheduler.run_skill("skill", {"a": 1}, job_name="job") == "out"
    private.assert_awaited_once_with("skill", {"a": 1}, job_name="job")


@pytest.fixture(name="attempts")
def attempts_fixture(monkeypatch):
    """Replace the attempt loop and result storage so _execute_job can be run in isolation."""
    outcome = {"success": True, "output": "ok", "error": None, "retry": {"attempts": 1, "failure_type": None}}
    run_attempts = AsyncMock(return_value=outcome)
    monkeypatch.setattr(CronScheduler, "_run_attempts", run_attempts)
    monkeypatch.setattr(CronScheduler, "_store_execution", MagicMock())
    return run_attempts


async def test_execute_job_defaults(scheduler, attempts):
    """Called with just the four required arguments, a job uses the default retry plan, persona and timeout."""
    await _private(scheduler, "_execute_job")("job", "skill", {"k": 1}, [])
    plan, request = attempts.await_args.args
    assert plan.max_attempts == RetryConfig().max_attempts
    assert request["persona"] == ""
    assert request["timeout_seconds"] == 600
    assert request["inputs"] == {"k": 1}


async def test_execute_job_keyword_options(scheduler, attempts):
    """Persona, retry config and timeout are still accepted as keyword arguments, as APScheduler passes them."""
    retry = RetryConfig(max_attempts=7)
    await _private(scheduler, "_execute_job")(
        "job", "skill", {}, [], persona="dev", retry_config=retry, timeout_seconds=30
    )
    plan, request = attempts.await_args.args
    assert plan is retry
    assert request["persona"] == "dev"
    assert request["timeout_seconds"] == 30


async def test_execute_job_sends_notifications(scheduler, attempts):
    """A finished job reports its outcome to each notification channel through the callback."""
    callback = AsyncMock()
    scheduler.notification_callback = callback
    await _private(scheduler, "_execute_job")("job", "skill", {}, ["slack"])
    assert attempts.await_count == 1
    callback.assert_awaited_once_with(
        job_name="job", skill="skill", success=True, output="ok", error=None, channels=["slack"]
    )


async def test_send_notifications_passes_the_outcome_fields_to_the_callback(scheduler):
    """The callback is called directly with the outcome's fields as keyword arguments."""
    callback = AsyncMock()
    scheduler.notification_callback = callback
    await _private(scheduler, "_send_notifications")("job", "skill", _outcome(False, None, "boom"), ["slack", "email"])
    callback.assert_awaited_once_with(
        JobNotification(
            job_name="job", skill="skill", success=False, output=None, error="boom", channels=["slack", "email"]
        )
    )


async def test_send_notifications_without_callback_does_nothing(scheduler):
    """No callback means no notification and no error."""
    scheduler.notification_callback = None
    await _private(scheduler, "_send_notifications")("job", "skill", _outcome(True, "out", None), ["slack"])


async def test_send_notifications_swallows_expected_callback_errors(scheduler):
    """A failing callback is logged, not raised."""
    scheduler.notification_callback = AsyncMock(side_effect=RuntimeError("down"))
    await _private(scheduler, "_send_notifications")("job", "skill", _outcome(False, None, "err"), ["slack"])


async def test_send_notifications_lets_programming_errors_propagate(scheduler):
    """An unexpected callback error is not swallowed."""
    scheduler.notification_callback = AsyncMock(side_effect=ZeroDivisionError("bug"))
    with pytest.raises(ZeroDivisionError):
        await _private(scheduler, "_send_notifications")("job", "skill", _outcome(True, "out", None), ["slack"])


async def test_run_with_claude_cli_options(scheduler, monkeypatch):
    """The Claude CLI run takes persona and timeout as keyword options, with a 10 minute default."""
    collect = AsyncMock(return_value=(True, "done", None))
    monkeypatch.setattr(CronScheduler, "_collect_claude", collect)
    run = _private(scheduler, "_run_with_claude_cli")

    assert await run("job", "skill", {}, "session") == (True, "done", None)
    prompt, _log_file, _meta, timeout = collect.await_args.args
    assert timeout == 600
    assert "agent_load" not in prompt

    await run("job", "skill", {}, "session2", persona="dev", timeout_seconds=42)
    prompt, _log_file, _meta, timeout = collect.await_args.args
    assert timeout == 42
    assert 'agent_load("dev")' in prompt
