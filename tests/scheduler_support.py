"""Shared setup for the cron scheduler tests.

The scheduler module reads the config and state managers when it is imported, so it is imported here with both
patched. The tests import everything from this module.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

with (
    patch("server.config_manager.config") as _mock_cm,
    patch("server.state_manager.state") as _mock_sm,
):
    _mock_cm.get_all.return_value = {"schedules": {}}
    _mock_sm.is_service_enabled.return_value = False
    _mock_sm.is_job_enabled.return_value = True

    import tool_modules.aa_workflow.src.scheduler as smod
    from tool_modules.aa_workflow.src.scheduler import (
        DEFAULT_RETRY_CONFIG,
        CronScheduler,
        JobExecutionLog,
        RetryConfig,
        SchedulerConfig,
        get_scheduler,
        init_scheduler,
        start_scheduler,
        stop_scheduler,
    )

__all__ = [
    "DEFAULT_RETRY_CONFIG",
    "CronScheduler",
    "JobExecutionLog",
    "RetryConfig",
    "SchedulerConfig",
    "cron_config",
    "get_scheduler",
    "init_scheduler",
    "make_scheduler",
    "managers",
    "private",
    "set_private",
    "smod",
    "start_scheduler",
    "stop_scheduler",
]


def private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


def cron_config(jobs, enabled=True):
    """Build the config manager payload for a scheduler with the given jobs."""
    return {"schedules": {"enabled": enabled, "jobs": jobs}}


@contextmanager
def managers(enabled=True, job_enabled=True, config=None) -> Iterator[tuple]:
    """Patch the scheduler's state and config managers, yielding the two mocks."""
    with (
        patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
        patch("tool_modules.aa_workflow.src.scheduler.config_manager") as mock_cm,
    ):
        mock_sm.is_service_enabled.return_value = enabled
        mock_sm.is_job_enabled.return_value = job_enabled
        if config is not None:
            mock_cm.get_all.return_value = config
        yield mock_sm, mock_cm


def make_scheduler(enabled=False, jobs=None):
    """Build a CronScheduler with the config and state managers patched."""
    with (
        patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
        patch("tool_modules.aa_workflow.src.scheduler.config_manager") as mock_cm,
    ):
        mock_sm.is_service_enabled.return_value = enabled
        mock_sm.is_job_enabled.return_value = True
        mock_cm.get_all.return_value = {"schedules": {"enabled": enabled, "jobs": jobs or [], "timezone": "UTC"}}
        return CronScheduler()
