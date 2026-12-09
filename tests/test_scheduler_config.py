"""Tests for the cron scheduler's configuration classes and module-level helpers."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.scheduler_support import (
    DEFAULT_RETRY_CONFIG,
    CronScheduler,
    JobExecutionLog,
    RetryConfig,
    SchedulerConfig,
    get_scheduler,
    init_scheduler,
    private,
    set_private,
    smod,
    start_scheduler,
    stop_scheduler,
)

# ==================== RetryConfig ====================


class TestRetryConfig:
    """Tests for retry config."""

    def test_defaults(self):
        """Defaults."""
        rc = RetryConfig()
        assert rc.enabled is True
        assert rc.max_attempts == 2
        assert rc.backoff == "exponential"
        assert rc.initial_delay_seconds == 30
        assert rc.max_delay_seconds == 300
        assert "auth" in rc.retry_on

    def test_from_config_disabled(self):
        """From config disabled."""
        rc = RetryConfig.from_config({"retry": False})
        assert rc.enabled is False

    def test_from_config_default(self):
        """From config default."""
        rc = RetryConfig.from_config({})
        assert rc.enabled is True
        assert rc.max_attempts == 2

    def test_from_config_custom_dict(self):
        """From config custom dict."""
        rc = RetryConfig.from_config(
            {"retry": {"max_attempts": 5, "backoff": "linear"}},
            DEFAULT_RETRY_CONFIG,
        )
        assert rc.max_attempts == 5
        assert rc.backoff == "linear"

    def test_from_config_with_default_config(self):
        """From config with default config."""
        defaults = {
            "max_attempts": 3,
            "backoff": "linear",
            "initial_delay_seconds": 10,
            "max_delay_seconds": 60,
            "retry_on": ["timeout"],
        }
        rc = RetryConfig.from_config({}, defaults)
        assert rc.max_attempts == 3
        assert rc.backoff == "linear"
        assert rc.retry_on == ["timeout"]

    def test_calculate_delay_exponential(self):
        """Calculate delay exponential."""
        rc = RetryConfig(backoff="exponential", initial_delay_seconds=10, max_delay_seconds=300)
        assert rc.calculate_delay(0) == 10  # 10 * 2^0
        assert rc.calculate_delay(1) == 20  # 10 * 2^1
        assert rc.calculate_delay(2) == 40  # 10 * 2^2
        assert rc.calculate_delay(3) == 80  # 10 * 2^3

    def test_calculate_delay_linear(self):
        """Calculate delay linear."""
        rc = RetryConfig(backoff="linear", initial_delay_seconds=10, max_delay_seconds=300)
        assert rc.calculate_delay(0) == 10  # 10 * 1
        assert rc.calculate_delay(1) == 20  # 10 * 2
        assert rc.calculate_delay(2) == 30  # 10 * 3

    def test_calculate_delay_capped(self):
        """Calculate delay capped."""
        rc = RetryConfig(backoff="exponential", initial_delay_seconds=100, max_delay_seconds=200)
        assert rc.calculate_delay(5) == 200  # Would be 3200, capped at 200

    def test_should_retry_enabled(self):
        """Should retry enabled."""
        rc = RetryConfig(enabled=True, max_attempts=3, retry_on=["auth", "network"])
        assert rc.should_retry("auth", 0) is True
        assert rc.should_retry("auth", 2) is True
        assert rc.should_retry("auth", 3) is False  # exceeded max
        assert rc.should_retry("timeout", 0) is False  # not in retry_on

    def test_should_retry_disabled(self):
        """Should retry disabled."""
        rc = RetryConfig(enabled=False)
        assert rc.should_retry("auth", 0) is False


# ==================== SchedulerConfig ====================


class TestSchedulerConfig:
    """Tests for scheduler config."""

    def test_init_from_data(self):
        """Init from data."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):
            mock_sm.is_service_enabled.return_value = True
            mock_sm.is_job_enabled.return_value = True

            config_data = {
                "schedules": {
                    "enabled": True,
                    "timezone": "US/Eastern",
                    "jobs": [
                        {"name": "job1", "cron": "0 8 * * *", "skill": "s1"},
                        {"name": "job2", "trigger": "poll", "skill": "s2"},
                    ],
                    "poll_sources": {"gitlab": {}},
                    "execution_mode": "direct",
                    "default_retry": {"max_attempts": 5},
                }
            }
            sc = SchedulerConfig(config_data)
            assert sc.timezone == "US/Eastern"
            assert len(sc.jobs) == 2
            assert sc.execution_mode == "direct"
            assert sc.default_retry["max_attempts"] == 5

    def test_get_cron_jobs(self):
        """Get cron jobs."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):
            mock_sm.is_service_enabled.return_value = True
            mock_sm.is_job_enabled.return_value = True

            config_data = {
                "schedules": {
                    "enabled": True,
                    "jobs": [
                        {"name": "cron1", "cron": "0 * * * *", "skill": "s1"},
                        {"name": "poll1", "trigger": "poll", "skill": "s2"},
                        {"name": "cron2", "cron": "30 8 * * 1-5", "skill": "s3"},
                    ],
                }
            }
            sc = SchedulerConfig(config_data)
            cron_jobs = sc.get_cron_jobs()
            assert len(cron_jobs) == 2
            assert cron_jobs[0]["name"] == "cron1"

    def test_get_poll_jobs(self):
        """Get poll jobs."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):
            mock_sm.is_service_enabled.return_value = True
            mock_sm.is_job_enabled.return_value = True

            config_data = {
                "schedules": {
                    "enabled": True,
                    "jobs": [
                        {"name": "cron1", "cron": "0 * * * *", "skill": "s1"},
                        {"name": "poll1", "trigger": "poll", "skill": "s2"},
                    ],
                }
            }
            sc = SchedulerConfig(config_data)
            poll_jobs = sc.get_poll_jobs()
            assert len(poll_jobs) == 1
            assert poll_jobs[0]["name"] == "poll1"

    def test_get_retry_config(self):
        """Get retry config."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):
            mock_sm.is_service_enabled.return_value = True
            config_data = {"schedules": {"default_retry": {"max_attempts": 4}}}
            sc = SchedulerConfig(config_data)
            rc = sc.get_retry_config({"retry": {"max_attempts": 1}})
            assert rc.max_attempts == 1

    def test_init_defaults(self):
        """Init defaults."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager") as mock_cm,
        ):
            mock_sm.is_service_enabled.return_value = False
            mock_cm.get_all.return_value = {}
            sc = SchedulerConfig()
            assert sc.timezone == "UTC"
            assert sc.jobs == []
            assert sc.execution_mode == "claude_cli"

    def test_disabled_job_filtered(self):
        """Test that disabled jobs are filtered out.

        Enabled resolution: config.json per-job 'enabled' field first,
        then state.json runtime override if present. Here we simulate
        a state.json override that disables 'disabled_job'.
        """
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):

            def mock_get(section, key, default=None):
                """Mock get."""
                if section == "services" and key == "scheduler":
                    return {"enabled": True}
                if section == "jobs" and key == "disabled_job":
                    return {"enabled": False}  # runtime override disables this job
                if section == "jobs":
                    return {}  # no override for other jobs
                return default

            mock_sm.get.side_effect = mock_get

            config_data = {
                "schedules": {
                    "jobs": [
                        {"name": "enabled_job", "cron": "0 * * * *", "skill": "s1"},
                        {
                            "name": "disabled_job",
                            "cron": "0 * * * *",
                            "skill": "s2",
                        },
                    ]
                }
            }
            sc = SchedulerConfig(config_data)
            cron_jobs = sc.get_cron_jobs()
            assert len(cron_jobs) == 1
            assert cron_jobs[0]["name"] == "enabled_job"


# ==================== JobExecutionLog ====================


class TestJobExecutionLog:
    """Tests for job execution log."""

    def test_init_no_file(self, tmp_path):
        """Init no file."""
        with patch.object(JobExecutionLog, "HISTORY_FILE", tmp_path / "history.json"):
            log = JobExecutionLog()
            assert log.entries == []

    def test_load_from_file(self, tmp_path):
        """Load from file."""
        history_file = tmp_path / "history.json"
        history_file.write_text(
            json.dumps(
                {
                    "executions": [
                        {"job_name": "j1", "success": True},
                        {"job_name": "j2", "success": False},
                    ]
                }
            )
        )
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            assert len(log.entries) == 2

    def test_load_bad_file(self, tmp_path):
        """Load bad file."""
        history_file = tmp_path / "history.json"
        history_file.write_text("bad json")
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            assert log.entries == []

    def test_log_execution(self, tmp_path):
        """Log execution."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            log.log_execution(
                job_name="test_job",
                skill="test_skill",
                success=True,
                duration_ms=500,
                output_preview="output here",
                session_name="session1",
            )
            assert len(log.entries) == 1
            assert log.entries[0]["job_name"] == "test_job"
            assert log.entries[0]["success"] is True
            assert history_file.exists()

    def test_log_execution_with_retry_info(self, tmp_path):
        """Log execution with retry info."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            log.log_execution(
                job_name="j1",
                skill="s1",
                success=False,
                duration_ms=1000,
                error="timeout",
                retry_info={
                    "attempts": 3,
                    "retried": True,
                    "failure_type": "network",
                    "remediation_applied": "vpn_connect",
                    "remediation_success": True,
                },
            )
            entry = log.entries[0]
            assert entry["retry"]["attempts"] == 3
            assert entry["retry"]["retried"] is True
            assert entry["retry"]["failure_type"] == "network"

    def test_log_execution_truncates_output(self, tmp_path):
        """Log execution truncates output."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            long_output = "x" * 1000
            log.log_execution("j", "s", True, 100, output_preview=long_output)
            assert len(log.entries[0]["output_preview"]) == 500

    def test_max_entries_trimming(self, tmp_path):
        """Max entries trimming."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog(max_entries=5)
            for i in range(10):
                log.log_execution(f"job{i}", "s", True, 100)
            assert len(log.entries) == 5
            assert log.entries[0]["job_name"] == "job5"

    def test_get_recent(self, tmp_path):
        """Get recent."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            for i in range(5):
                log.log_execution(f"job{i}", "s", True, 100)
            recent = log.get_recent(3)
            assert len(recent) == 3
            assert recent[-1]["job_name"] == "job4"

    def test_get_for_job(self, tmp_path):
        """Get for job."""
        history_file = tmp_path / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            log.log_execution("job_a", "s", True, 100)
            log.log_execution("job_b", "s", True, 100)
            log.log_execution("job_a", "s", False, 200)
            results = log.get_for_job("job_a")
            assert len(results) == 2
            assert all(e["job_name"] == "job_a" for e in results)

    def test_save_file_error(self, tmp_path):
        """Save errors should be caught, not raised."""
        history_file = tmp_path / "readonly" / "history.json"
        with patch.object(JobExecutionLog, "HISTORY_FILE", history_file):
            log = JobExecutionLog()
            # Make parent read-only to force write error
            with patch("builtins.open", side_effect=PermissionError("denied")):
                log.log_execution("j", "s", True, 100)
            # Should not raise
            assert len(log.entries) == 1


# ==================== Module-level functions ====================


class TestModuleFunctions:
    """Tests for module functions."""

    def test_get_scheduler_none(self):
        """Get scheduler none."""
        with patch("tool_modules.aa_workflow.src.scheduler._scheduler", None):
            assert get_scheduler() is None

    def test_get_scheduler_exists(self):
        """Get scheduler exists."""
        mock_sched_instance = MagicMock(spec=CronScheduler)
        with patch("tool_modules.aa_workflow.src.scheduler._scheduler", mock_sched_instance):
            assert get_scheduler() is mock_sched_instance

    def test_init_scheduler_new(self):
        """Init scheduler new."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager") as mock_sm,
            patch("tool_modules.aa_workflow.src.scheduler.config_manager") as mock_cm,
            patch("tool_modules.aa_workflow.src.scheduler._scheduler", None),
        ):
            mock_sm.is_service_enabled.return_value = False
            mock_cm.get_all.return_value = {"schedules": {}}

            set_private(smod, "_scheduler", None)

            sched = init_scheduler()
            assert sched is not None
            set_private(smod, "_scheduler", None)  # cleanup

    def test_init_scheduler_already_exists(self):
        """Init scheduler already exists."""
        with (
            patch("tool_modules.aa_workflow.src.scheduler.state_manager"),
            patch("tool_modules.aa_workflow.src.scheduler.config_manager"),
        ):
            existing = MagicMock(spec=CronScheduler)
            set_private(smod, "_scheduler", existing)

            result = init_scheduler()
            assert result is existing
            set_private(smod, "_scheduler", None)  # cleanup

    @pytest.mark.asyncio
    async def test_start_scheduler_no_instance(self):
        """Start scheduler no instance."""

        set_private(smod, "_scheduler", None)
        await start_scheduler()  # Test verifies no exception is raised
        assert private(smod, "_scheduler") is None

    @pytest.mark.asyncio
    async def test_start_scheduler_with_instance(self):
        """Start scheduler with instance."""

        mock_sched = MagicMock(spec=CronScheduler)
        mock_sched.start = AsyncMock()
        set_private(smod, "_scheduler", mock_sched)
        await start_scheduler(add_cron_jobs=False)
        mock_sched.start.assert_called_once_with(add_cron_jobs=False)
        assert mock_sched.start.await_count == 1
        set_private(smod, "_scheduler", None)

    @pytest.mark.asyncio
    async def test_stop_scheduler_no_instance(self):
        """Stop scheduler no instance."""

        set_private(smod, "_scheduler", None)
        await stop_scheduler()  # Test verifies no exception is raised
        assert private(smod, "_scheduler") is None

    @pytest.mark.asyncio
    async def test_stop_scheduler_with_instance(self):
        """Stop scheduler with instance."""

        mock_sched = MagicMock(spec=CronScheduler)
        mock_sched.stop = AsyncMock()
        set_private(smod, "_scheduler", mock_sched)
        await stop_scheduler()
        mock_sched.stop.assert_called_once()
        assert mock_sched.stop.await_count == 1
        set_private(smod, "_scheduler", None)
