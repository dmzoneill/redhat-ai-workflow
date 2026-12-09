"""Tests for the public JobRunner.execute_job entry point."""

from unittest.mock import AsyncMock

import pytest

from tool_modules.aa_workflow.src.scheduler import CronScheduler


@pytest.fixture(name="private")
def private_fixture(monkeypatch):
    """Replace the scheduler's private _execute_job with a mock and return it."""
    mock = AsyncMock()
    monkeypatch.setattr(CronScheduler, "_execute_job", mock)
    return mock


async def test_execute_job_forwards_to_the_private_method_with_defaults(private):
    """execute_job passes its four arguments through and leaves persona, retry and timeout at their defaults."""
    scheduler = CronScheduler()

    await scheduler.execute_job("daily", "report", {"k": "v"}, ["memory"])

    private.assert_awaited_once_with("daily", "report", {"k": "v"}, ["memory"])


async def test_execute_job_accepts_a_missing_skill(private):
    """A job config without a skill passes None through, as the cron daemon did before."""
    scheduler = CronScheduler()

    await scheduler.execute_job("daily", None, {}, ["memory"])

    private.assert_awaited_once_with("daily", None, {}, ["memory"])
