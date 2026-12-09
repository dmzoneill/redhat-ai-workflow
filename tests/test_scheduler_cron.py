"""Tests for CronScheduler parsing, failure handling, lifecycle and config reload."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from tests.scheduler_support import (
    CronScheduler,
    cron_config,
    make_scheduler,
    managers,
    private,
    set_private,
)


class TestCronParsing:
    """Tests for cron parsing."""

    def test_init(self):
        """Init."""
        sched = make_scheduler()
        assert private(sched, "_running") is False
        assert sched.scheduler is None

    def test_parse_cron_valid(self):
        """Parse cron valid."""
        sched = make_scheduler()
        trigger = private(sched, "_parse_cron_to_trigger")("0 8 * * 1-5")
        assert trigger is not None

    def test_parse_cron_invalid(self):
        """Parse cron invalid."""
        sched = make_scheduler()
        with pytest.raises(ValueError, match="Invalid cron expression"):
            private(sched, "_parse_cron_to_trigger")("bad cron")

    def test_parse_cron_too_few_fields(self):
        """Parse cron too few fields."""
        sched = make_scheduler()
        with pytest.raises(ValueError):
            private(sched, "_parse_cron_to_trigger")("0 8 *")


class TestFailureHandling:
    """Tests for failure handling."""

    # ---------- _detect_failure_type ----------

    def test_detect_failure_type_empty(self):
        """Detect failure type empty."""
        sched = make_scheduler()
        assert private(sched, "_detect_failure_type")("") == "unknown"

    def test_detect_failure_type_auth(self):
        """Detect failure type auth."""
        sched = make_scheduler()
        assert private(sched, "_detect_failure_type")("Error: Unauthorized 401") == "auth"
        assert private(sched, "_detect_failure_type")("token expired") == "auth"
        assert private(sched, "_detect_failure_type")("403 Forbidden") == "auth"
        assert private(sched, "_detect_failure_type")("authentication required") == "auth"
        assert private(sched, "_detect_failure_type")("Permission denied") == "auth"
        assert private(sched, "_detect_failure_type")("credentials invalid") == "auth"

    def test_detect_failure_type_network(self):
        """Detect failure type network."""
        sched = make_scheduler()
        assert private(sched, "_detect_failure_type")("no route to host") == "network"
        assert private(sched, "_detect_failure_type")("connection refused") == "network"
        assert private(sched, "_detect_failure_type")("timeout error") == "network"
        assert private(sched, "_detect_failure_type")("dial tcp failed") == "network"
        assert private(sched, "_detect_failure_type")("connection reset by peer") == "network"
        assert private(sched, "_detect_failure_type")("cannot connect") == "network"
        assert private(sched, "_detect_failure_type")("HTTPSConnectionPool") == "network"

    def test_detect_failure_type_timeout(self):
        """Detect failure type timeout."""
        sched = make_scheduler()
        assert private(sched, "_detect_failure_type")("request timed out") == "timeout"
        assert private(sched, "_detect_failure_type")("deadline exceeded") == "timeout"
        assert private(sched, "_detect_failure_type")("context deadline exceeded") == "timeout"

    def test_detect_failure_type_unknown(self):
        """Detect failure type unknown."""
        sched = make_scheduler()
        assert private(sched, "_detect_failure_type")("some random error") == "unknown"

    # ---------- _apply_remediation ----------

    @pytest.mark.asyncio
    async def test_apply_remediation_auth(self):
        """Apply remediation auth."""
        sched = make_scheduler()
        set_private(sched, "_run_kube_login", AsyncMock(return_value=True))
        remedy, success = await private(sched, "_apply_remediation")("auth", "job1")
        assert remedy == "kube_login"
        assert success is True

    @pytest.mark.asyncio
    async def test_apply_remediation_network(self):
        """Apply remediation network."""
        sched = make_scheduler()
        set_private(sched, "_run_vpn_connect", AsyncMock(return_value=True))
        remedy, success = await private(sched, "_apply_remediation")("network", "job1")
        assert remedy == "vpn_connect"
        assert success is True

    @pytest.mark.asyncio
    async def test_apply_remediation_timeout(self):
        """Apply remediation timeout."""
        sched = make_scheduler()
        remedy, success = await private(sched, "_apply_remediation")("timeout", "job1")
        assert remedy is None
        assert success is True

    @pytest.mark.asyncio
    async def test_apply_remediation_unknown(self):
        """Apply remediation unknown."""
        sched = make_scheduler()
        remedy, success = await private(sched, "_apply_remediation")("unknown", "job1")
        assert remedy is None
        assert success is False

    # ---------- _log_to_file ----------

    def test_log_to_file(self, tmp_path):
        """Log to file."""
        sched = make_scheduler()
        with patch("pathlib.Path.home", return_value=tmp_path):
            private(sched, "_log_to_file")("test message")
        # Verify log file was created
        actual_log = tmp_path / ".config" / "aa-workflow" / "scheduler.log"
        assert actual_log.exists()
        assert "test message" in actual_log.read_text()

    def test_log_to_file_error_silent(self):
        """Log to file error silent."""
        sched = make_scheduler()
        with patch("builtins.open", side_effect=PermissionError):
            private(sched, "_log_to_file")("test")  # Test verifies no exception is raised
        assert True

    # ---------- _cleanup_skill_execution_state ----------

    def test_cleanup_skill_state(self, tmp_path):
        """Cleanup skill state."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())

        exec_file = tmp_path / "skill_execution.json"
        state = {
            "skillName": "my_skill",
            "status": "running",
            "workspaceUri": "default",
            "currentStepIndex": 1,
        }
        exec_file.write_text(json.dumps(state))

        with patch("pathlib.Path.home", return_value=tmp_path):
            # Adjust the path to match what the code expects
            config_dir = tmp_path / ".config" / "aa-workflow"
            config_dir.mkdir(parents=True)
            actual_file = config_dir / "skill_execution.json"
            actual_file.write_text(json.dumps(state))

            private(sched, "_cleanup_skill_execution_state")("my_skill", "Timed out")

            updated = json.loads(actual_file.read_text())
            assert updated["status"] == "failed"
            assert "endTime" in updated

    def test_cleanup_skill_state_different_skill(self, tmp_path):
        """Cleanup skill state different skill."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())

        config_dir = tmp_path / ".config" / "aa-workflow"
        config_dir.mkdir(parents=True)
        exec_file = config_dir / "skill_execution.json"
        state = {"skillName": "other_skill", "status": "running"}
        exec_file.write_text(json.dumps(state))

        with patch("pathlib.Path.home", return_value=tmp_path):
            private(sched, "_cleanup_skill_execution_state")("my_skill", "err")

        # Should not modify since different skill
        assert json.loads(exec_file.read_text())["status"] == "running"

    def test_cleanup_skill_state_already_failed(self, tmp_path):
        """Cleanup skill state already failed."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())

        config_dir = tmp_path / ".config" / "aa-workflow"
        config_dir.mkdir(parents=True)
        exec_file = config_dir / "skill_execution.json"
        state = {"skillName": "my_skill", "status": "completed"}
        exec_file.write_text(json.dumps(state))

        with patch("pathlib.Path.home", return_value=tmp_path):
            private(sched, "_cleanup_skill_execution_state")("my_skill", "err")

        assert json.loads(exec_file.read_text())["status"] == "completed"

    def test_cleanup_skill_state_no_file(self, tmp_path):
        """Cleanup skill state no file."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())
        with patch("pathlib.Path.home", return_value=tmp_path):
            private(sched, "_cleanup_skill_execution_state")("my_skill", "err")  # Test verifies no exception is raised
        assert True


class TestSchedulerLifecycle:
    """Tests for scheduler lifecycle."""

    # ---------- start / stop ----------

    @pytest.mark.asyncio
    async def test_start_disabled(self):
        """Start disabled."""
        sched = make_scheduler(enabled=False)
        with patch.object(sched, "_create_scheduler") as mock_create:
            mock_ap = MagicMock(spec=AsyncIOScheduler)
            mock_create.return_value = mock_ap
            with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
                mock_cf.exists.return_value = False
                await sched.start()
        assert private(sched, "_running") is True
        mock_ap.start.assert_called_once()

    @pytest.mark.asyncio
    async def test_start_enabled_with_jobs(self):
        """Start enabled with jobs."""
        sched = make_scheduler(
            enabled=True,
            jobs=[{"name": "j1", "cron": "0 * * * *", "skill": "s1"}],
        )
        with patch.object(sched, "_create_scheduler") as mock_create:
            mock_ap = MagicMock(spec=AsyncIOScheduler)
            mock_create.return_value = mock_ap
            with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
                mock_cf.exists.return_value = False
                await sched.start()
        assert private(sched, "_running") is True

    @pytest.mark.asyncio
    async def test_start_already_running(self):
        """Start already running."""
        sched = make_scheduler()
        set_private(sched, "_running", True)
        await sched.start()
        # Should return without creating scheduler
        assert sched.scheduler is None

    @pytest.mark.asyncio
    async def test_start_no_cron_jobs(self):
        """Start no cron jobs."""
        sched = make_scheduler(enabled=True)
        with patch.object(sched, "_create_scheduler") as mock_create:
            mock_ap = MagicMock(spec=AsyncIOScheduler)
            mock_create.return_value = mock_ap
            with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
                mock_cf.exists.return_value = False
                await sched.start(add_cron_jobs=False)
        assert private(sched, "_running") is True

    @pytest.mark.asyncio
    async def test_stop(self):
        """Stop."""
        sched = make_scheduler()
        set_private(sched, "_running", True)
        sched.scheduler = MagicMock(spec=AsyncIOScheduler)
        await sched.stop()
        assert private(sched, "_running") is False
        sched.scheduler.shutdown.assert_called_once_with(wait=True)

    @pytest.mark.asyncio
    async def test_stop_not_running(self):
        """Stop not running."""
        sched = make_scheduler()
        await sched.stop()  # Test verifies no exception is raised
        assert private(sched, "_running") is False

    # ---------- _add_cron_job ----------

    def test_add_cron_job_no_scheduler(self):
        """Add cron job no scheduler."""
        sched = make_scheduler()
        sched.scheduler = None
        private(sched, "_add_cron_job")({"name": "j", "skill": "s", "cron": "0 * * * *"})
        assert sched.scheduler is None  # Still None, job not added

    def test_add_cron_job_missing_skill(self):
        """Add cron job missing skill."""
        sched = make_scheduler()
        sched.scheduler = MagicMock(spec=AsyncIOScheduler)
        private(sched, "_add_cron_job")({"name": "j", "cron": "0 * * * *"})
        sched.scheduler.add_job.assert_not_called()
        assert True

    def test_add_cron_job_missing_cron(self):
        """Add cron job missing cron."""
        sched = make_scheduler()
        sched.scheduler = MagicMock(spec=AsyncIOScheduler)
        private(sched, "_add_cron_job")({"name": "j", "skill": "s"})
        sched.scheduler.add_job.assert_not_called()
        assert True

    def test_add_cron_job_success(self):
        """Add cron job success."""
        sched = make_scheduler()
        sched.scheduler = MagicMock(spec=AsyncIOScheduler)
        private(sched, "_add_cron_job")(
            {
                "name": "morning",
                "skill": "check_health",
                "cron": "0 8 * * *",
                "inputs": {"target": "stage"},
                "notify": ["slack"],
                "persona": "devops",
                "timeout_seconds": 1200,
            }
        )
        sched.scheduler.add_job.assert_called_once()
        assert sched.scheduler.add_job.call_count == 1

    def test_add_cron_job_bad_cron(self):
        """Add cron job bad cron."""
        sched = make_scheduler()
        sched.scheduler = MagicMock(spec=AsyncIOScheduler)
        private(sched, "_add_cron_job")({"name": "bad", "skill": "s", "cron": "not valid"})
        # Test verifies no exception is raised (bad cron logged)
        assert True


class TestReloadConfig:
    """Tests for reload config."""

    # ---------- reload_config ----------

    def test_reload_config(self):
        """Reload config."""
        with managers(
            config=cron_config([{"name": "new_job", "cron": "0 * * * *", "skill": "s"}]),
        ):

            sched = CronScheduler()
            mock_job1 = MagicMock(spec=Job)
            mock_job1.id = "old_job"
            mock_job2 = MagicMock(spec=Job)
            mock_job2.id = "_config_watcher"
            sched.scheduler = MagicMock(spec=AsyncIOScheduler)
            sched.scheduler.get_jobs.return_value = [mock_job1, mock_job2]

            sched.reload_config()

            sched.scheduler.remove_job.assert_called_once_with("old_job")
            assert True

    def test_reload_config_no_scheduler(self):
        """Reload config no scheduler."""
        sched = make_scheduler()
        sched.scheduler = None
        sched.reload_config()  # Test verifies no exception is raised
        assert sched.scheduler is None

    # ---------- check_config_changed ----------

    def test_check_config_changed_no_file(self):
        """Check config changed no file."""
        sched = make_scheduler()
        with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
            mock_cf.exists.return_value = False
            assert sched.check_config_changed() is False

    def test_check_config_changed_first_call(self):
        """Check config changed first call."""
        sched = make_scheduler()
        set_private(sched, "_config_mtime", None)
        with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
            mock_cf.exists.return_value = True
            mock_cf.stat.return_value = MagicMock(st_mtime=100.0)
            assert sched.check_config_changed() is False
            assert private(sched, "_config_mtime") == 100.0

    def test_check_config_changed_modified(self):
        """Check config changed modified."""
        sched = make_scheduler()
        set_private(sched, "_config_mtime", 100.0)
        with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
            mock_cf.exists.return_value = True
            mock_cf.stat.return_value = MagicMock(st_mtime=200.0)
            assert sched.check_config_changed() is True

    def test_check_config_changed_not_modified(self):
        """Check config changed not modified."""
        sched = make_scheduler()
        set_private(sched, "_config_mtime", 100.0)
        with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
            mock_cf.exists.return_value = True
            mock_cf.stat.return_value = MagicMock(st_mtime=100.0)
            assert sched.check_config_changed() is False

    # ---------- _check_config_and_reload ----------

    @pytest.mark.asyncio
    async def test_check_config_no_change(self):
        """Check config no change."""
        sched = make_scheduler()
        sched.check_config_changed = MagicMock(return_value=False)
        await private(sched, "_check_config_and_reload")()
        sched.check_config_changed.assert_called_once()
        assert sched.check_config_changed.call_count == 1

    @pytest.mark.asyncio
    async def test_check_config_disabled(self):
        """Check config disabled."""
        with managers(enabled=False, config={"schedules": {}}):

            sched = CronScheduler()
            set_private(sched, "_running", True)
            sched.check_config_changed = MagicMock(return_value=True)
            sched.config.enabled = True  # was enabled
            sched.scheduler = MagicMock(spec=AsyncIOScheduler)

            mock_job = MagicMock(spec=Job)
            mock_job.id = "some_job"
            sched.scheduler.get_jobs.return_value = [mock_job]

            with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
                mock_cf.exists.return_value = True
                mock_cf.stat.return_value = MagicMock(st_mtime=999.0)
                await private(sched, "_check_config_and_reload")()
            assert True  # Reached without exception

    @pytest.mark.asyncio
    async def test_check_config_enabled(self):
        """Check config enabled."""
        with managers(enabled=True, job_enabled=True, config={"schedules": {"enabled": True, "jobs": []}}):

            sched = CronScheduler()
            sched.check_config_changed = MagicMock(return_value=True)
            sched.config.enabled = False  # was disabled

            sched.scheduler = MagicMock(spec=AsyncIOScheduler)
            sched.scheduler.get_jobs.return_value = []

            with patch("tool_modules.aa_workflow.src.scheduler.CONFIG_FILE") as mock_cf:
                mock_cf.exists.return_value = True
                mock_cf.stat.return_value = MagicMock(st_mtime=999.0)
                await private(sched, "_check_config_and_reload")()
            assert True  # Reached without exception
