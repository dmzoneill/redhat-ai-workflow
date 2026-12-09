"""Tests for CronScheduler job queries and job execution."""

import asyncio
from asyncio.subprocess import Process
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest
from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from tests.scheduler_support import (
    CronScheduler,
    JobExecutionLog,
    RetryConfig,
    cron_config,
    make_scheduler,
    managers,
    private,
    set_private,
)


class TestJobQueries:
    """Tests for job queries."""

    # ---------- run_job_now ----------

    @pytest.mark.asyncio
    async def test_run_job_now_not_found(self):
        """Run job now not found."""
        sched = make_scheduler()
        result = await sched.run_job_now("nonexistent")
        assert result["success"] is False
        assert "not found" in result["error"]

    @pytest.mark.asyncio
    async def test_run_job_now_success(self):
        """Run job now success."""
        with managers(
            config=cron_config([{"name": "job1", "skill": "s1", "cron": "0 * * * *"}]),
        ):
            sched = CronScheduler()
            set_private(sched, "_execute_job", AsyncMock())
            result = await sched.run_job_now("job1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_run_job_now_error(self):
        """Run job now error."""
        with managers(
            config=cron_config([{"name": "job1", "skill": "s1", "cron": "0 * * * *"}]),
        ):
            sched = CronScheduler()
            set_private(sched, "_execute_job", AsyncMock(side_effect=RuntimeError("boom")))
            result = await sched.run_job_now("job1")
            assert result["success"] is False

    # ---------- get_job_info ----------

    def test_get_job_info_no_scheduler(self):
        """Get job info no scheduler."""
        sched = make_scheduler()
        assert sched.get_job_info("j1") is None

    def test_get_job_info_not_found(self):
        """Get job info not found."""
        with managers(enabled=True, job_enabled=True, config={"schedules": {"enabled": True, "jobs": []}}):
            sched = CronScheduler()
            sched.scheduler = MagicMock(spec=AsyncIOScheduler)
            sched.scheduler.get_job.return_value = None
            assert sched.get_job_info("j1") is None

    def test_get_job_info_found(self):
        """Get job info found."""
        with managers(
            config=cron_config(
                [
                    {
                        "name": "j1",
                        "skill": "s1",
                        "cron": "0 * * * *",
                        "notify": ["slack"],
                    }
                ]
            ),
        ):
            sched = CronScheduler()
            sched.scheduler = MagicMock(spec=AsyncIOScheduler)
            mock_job = MagicMock(spec=Job)
            mock_job.next_run_time = datetime(2025, 1, 1, 8, 0, tzinfo=timezone.utc)
            sched.scheduler.get_job.return_value = mock_job

            info = sched.get_job_info("j1")
            assert info is not None
            assert info["name"] == "j1"
            assert info["skill"] == "s1"
            assert info["next_run"] is not None
            assert info["notify"] == ["slack"]
            assert "retry" in info

    def test_get_job_info_no_config_match(self):
        """Get job info no config match."""
        with managers(enabled=True, config={"schedules": {"enabled": True, "jobs": []}}):
            sched = CronScheduler()
            sched.scheduler = MagicMock(spec=AsyncIOScheduler)
            mock_job = MagicMock(spec=Job)
            mock_job.next_run_time = None
            sched.scheduler.get_job.return_value = mock_job

            info = sched.get_job_info("j1")
            assert info is not None
            assert info["skill"] == "unknown"
            assert info["next_run"] is None

    # ---------- get_all_jobs ----------

    def test_get_all_jobs(self):
        """Get all jobs."""
        with managers(
            config=cron_config(
                [
                    {"name": "cron1", "cron": "0 8 * * *", "skill": "s1"},
                    {
                        "name": "poll1",
                        "trigger": "poll",
                        "skill": "s2",
                        "poll_interval": "2h",
                        "condition": "new_issue",
                    },
                ]
            ),
        ):
            sched = CronScheduler()
            jobs = sched.get_all_jobs()
            assert len(jobs) == 2
            assert jobs[0]["type"] == "cron"
            assert jobs[0]["next_run"] is not None
            assert jobs[1]["type"] == "poll"
            assert jobs[1]["poll_interval"] == "2h"

    def test_get_all_jobs_bad_cron(self):
        """Get all jobs bad cron."""
        with managers(
            enabled=True,
            config=cron_config([{"name": "bad", "cron": "invalid", "skill": "s"}]),
        ):
            sched = CronScheduler()
            jobs = sched.get_all_jobs()
            assert jobs[0]["next_run"] is None

    # ---------- get_status ----------

    def test_get_status(self):
        """Get status."""
        with managers(
            config=cron_config(
                [
                    {"name": "c1", "cron": "0 * * * *", "skill": "s1"},
                    {"name": "p1", "trigger": "poll", "skill": "s2"},
                ]
            ),
        ):
            sched = CronScheduler()
            set_private(sched, "_running", True)
            status = sched.get_status()
            assert status["enabled"] is True
            assert status["running"] is True
            assert status["total_jobs"] == 2
            assert status["cron_jobs"] == 1
            assert status["poll_jobs"] == 1

    # ---------- is_running ----------

    def test_is_running(self):
        """Is running."""
        sched = make_scheduler()
        assert sched.is_running is False
        set_private(sched, "_running", True)
        assert sched.is_running is True


class TestJobExecution:
    """Tests for job execution."""

    # ---------- _execute_job ----------

    @pytest.mark.asyncio
    async def test_execute_job_direct_success(self):
        """Execute job direct success."""
        with managers(enabled=True, config={"schedules": {"enabled": True, "execution_mode": "direct"}}):
            sched = CronScheduler()
            run_skill = AsyncMock(return_value="done")
            set_private(sched, "_run_skill", run_skill)
            sched.execution_log = MagicMock(spec=JobExecutionLog)

            with (
                patch(
                    "tool_modules.aa_workflow.src.scheduler.notify_cron_job_started",
                    create=True,
                ),
                patch(
                    "tool_modules.aa_workflow.src.scheduler.notify_cron_job_completed",
                    create=True,
                ),
            ):
                await private(sched, "_execute_job")("j1", "s1", {}, [])

            run_skill.assert_called_once()
            assert True

    @pytest.mark.asyncio
    async def test_execute_job_direct_failure_no_retry(self):
        """Execute job direct failure no retry."""
        with managers(enabled=True, config={"schedules": {"enabled": True, "execution_mode": "direct"}}):
            sched = CronScheduler()
            set_private(sched, "_run_skill", AsyncMock(side_effect=RuntimeError("broken")))
            sched.execution_log = MagicMock(spec=JobExecutionLog)

            rc = RetryConfig(enabled=False)
            await private(sched, "_execute_job")("j1", "s1", {}, [], retry_config=rc)

            sched.execution_log.log_execution.assert_called_once()
            call_kwargs = sched.execution_log.log_execution.call_args[1]
            assert call_kwargs["success"] is False

    @pytest.mark.asyncio
    async def test_execute_job_with_notifications(self):
        """Execute job with notifications."""
        with managers(enabled=True, config={"schedules": {"enabled": True, "execution_mode": "direct"}}):
            callback = AsyncMock()
            sched = CronScheduler(notification_callback=callback)
            run_skill = AsyncMock(return_value="done")
            set_private(sched, "_run_skill", run_skill)
            sched.execution_log = MagicMock(spec=JobExecutionLog)

            await private(sched, "_execute_job")("j1", "s1", {}, ["slack"])

            callback.assert_called_once()
            assert True

    # ---------- _send_notifications ----------

    @pytest.mark.asyncio
    async def test_send_notifications_no_callback(self):
        """Send notifications no callback."""
        sched = make_scheduler()
        sched.notification_callback = None
        await private(sched, "_send_notifications")(
            "j", "s", {"success": True, "output": "out", "error": None, "retry": {}}, ["slack"]
        )
        assert sched.notification_callback is None

    @pytest.mark.asyncio
    async def test_send_notifications_callback_error(self):
        """Send notifications callback error."""
        sched = make_scheduler()
        sched.notification_callback = AsyncMock(side_effect=RuntimeError("fail"))
        await private(sched, "_send_notifications")(
            "j", "s", {"success": True, "output": "out", "error": None, "retry": {}}, ["slack"]
        )
        sched.notification_callback.assert_awaited_once()
        assert sched.notification_callback.await_count == 1

    # ---------- _run_kube_login ----------

    @pytest.mark.asyncio
    async def test_run_kube_login_success(self):
        """Run kube login success."""
        sched = make_scheduler()
        mock_proc = MagicMock(spec=Process)
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"Logged in", b""))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch("asyncio.wait_for", return_value=(b"Logged in", b"")),
        ):
            mock_proc.communicate = AsyncMock(return_value=(b"Logged in", b""))
            result = await private(sched, "_run_kube_login")("stage")

        assert result is True

    @pytest.mark.asyncio
    async def test_run_kube_login_not_found(self):
        """Run kube login not found."""
        sched = make_scheduler()
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError):
            result = await private(sched, "_run_kube_login")()
        assert result is False

    @pytest.mark.asyncio
    async def test_run_kube_login_generic_error(self):
        """Run kube login generic error."""
        sched = make_scheduler()
        with patch("asyncio.create_subprocess_exec", side_effect=RuntimeError("fail")):
            result = await private(sched, "_run_kube_login")()
        assert result is False

    # ---------- _run_vpn_connect ----------

    @pytest.mark.asyncio
    async def test_run_vpn_connect_no_script(self):
        """Run vpn connect no script."""
        sched = make_scheduler()
        with patch("os.path.exists", return_value=False):
            result = await private(sched, "_run_vpn_connect")()
        assert result is False

    @pytest.mark.asyncio
    async def test_run_vpn_connect_not_found(self):
        """Run vpn connect not found."""
        sched = make_scheduler()
        with (
            patch("os.path.exists", return_value=True),
            patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError),
        ):
            result = await private(sched, "_run_vpn_connect")()
        assert result is False

    @pytest.mark.asyncio
    async def test_run_vpn_connect_generic_error(self):
        """Run vpn connect generic error."""
        sched = make_scheduler()
        with (
            patch("os.path.exists", return_value=True),
            patch("asyncio.create_subprocess_exec", side_effect=RuntimeError("fail")),
        ):
            result = await private(sched, "_run_vpn_connect")()
        assert result is False

    # ---------- _run_with_claude_cli ----------

    @pytest.mark.asyncio
    async def test_run_with_claude_cli_success(self):
        """Run with claude cli success."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())

        mock_proc = MagicMock(spec=Process)
        mock_proc.returncode = 0

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch("asyncio.wait_for", return_value=(b"output text", b"")),
            patch("pathlib.Path.mkdir"),
            patch("builtins.open", mock_open()),
        ):
            success, _output, error = await private(sched, "_run_with_claude_cli")("j1", "s1", {}, "session1")
        assert success is True
        assert error is None

    @pytest.mark.asyncio
    async def test_run_with_claude_cli_timeout(self):
        """Run with claude cli timeout."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())
        set_private(sched, "_cleanup_skill_execution_state", MagicMock())

        mock_proc = MagicMock(spec=Process)
        mock_proc.kill = MagicMock()
        mock_proc.wait = AsyncMock()

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch("asyncio.wait_for", side_effect=asyncio.TimeoutError),
        ):
            success, _output, error = await private(sched, "_run_with_claude_cli")(
                "j1", "s1", {}, "session1", timeout_seconds=10
            )

        assert success is False
        assert error is not None
        assert "timed out" in error

    @pytest.mark.asyncio
    async def test_run_with_claude_cli_not_found(self):
        """Run with claude cli not found."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())
        set_private(sched, "_cleanup_skill_execution_state", MagicMock())

        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError):
            success, _output, error = await private(sched, "_run_with_claude_cli")("j1", "s1", {}, "session1")

        assert success is False
        assert error is not None
        assert "not found" in error.lower()

    @pytest.mark.asyncio
    async def test_run_with_claude_cli_nonzero_exit(self):
        """Run with claude cli nonzero exit."""
        sched = make_scheduler()
        set_private(sched, "_log_to_file", MagicMock())

        mock_proc = MagicMock(spec=Process)
        mock_proc.returncode = 1

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            patch("asyncio.wait_for", return_value=(b"", b"error output")),
            patch("pathlib.Path.mkdir"),
            patch("builtins.open", mock_open()),
        ):
            success, _output, error = await private(sched, "_run_with_claude_cli")("j1", "s1", {}, "session1")

        assert success is False
        assert error is not None
        assert "error output" in error
