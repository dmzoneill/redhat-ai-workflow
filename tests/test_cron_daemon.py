"""Tests for the cron scheduler daemon (services/cron/daemon.py)."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.cron import daemon as cron
from services.cron.daemon import CronDaemon
from tool_modules.common.errors import COMMON_ERRORS


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


NEXT_RUN = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class FakeScheduler:
    """CronScheduler stand-in with two user jobs and the config watcher."""

    def __init__(self, enabled=True):
        self.config = SimpleNamespace(
            enabled=enabled,
            timezone="Europe/Dublin",
            execution_mode="claude_cli",
            jobs=[
                {"name": "daily", "skill": "report", "cron": "0 9 * * *", "persona": "dev", "notify": ["slack"]},
                {"name": "off", "enabled": False, "skill": "x"},
                {"name": "unscheduled"},
            ],
            get_cron_jobs=lambda: [
                {"name": "daily", "skill": "report", "persona": "dev", "notify": ["slack"]},
                {"name": "plain", "skill": "notes"},
                {"name": "broken"},
            ],
            job_is_enabled=lambda job: job.get("name") != "off",
        )
        self.scheduler = SimpleNamespace(
            running=True,
            get_jobs=lambda: [
                SimpleNamespace(id="daily", next_run_time=NEXT_RUN),
                SimpleNamespace(id="off", next_run_time=None),
                SimpleNamespace(id="_config_watcher", next_run_time=NEXT_RUN),
            ],
        )
        self.execution_log = SimpleNamespace(get_recent=lambda limit=10: [{"job": "daily", "limit": limit}])
        self.ran = []
        self.executed = []
        self.reloaded = 0

    async def execute_job(self, job_name, skill, inputs, notify):
        """Record how the daemon asked for a job to be executed."""
        self.executed.append((job_name, skill, inputs, notify))
        if job_name == "broken":
            raise RuntimeError("exploded")

    async def run_job_now(self, job_name):
        """Pretend to run a job."""
        self.ran.append(job_name)
        if job_name == "broken":
            raise RuntimeError("exploded")
        if job_name == "failing":
            return {"success": False, "error": "skill failed"}
        return {"success": True}

    def reload_config(self):
        """Count reloads."""
        self.reloaded += 1


class FakeState:
    """state_manager stand-in."""

    def __init__(self):
        self.jobs = {"off": {"enabled": True}, "daily": "not-a-dict"}
        self.calls = []
        self.fail = False

    def get(self, section, name, default=None):
        """Return runtime state for a job."""
        return self.jobs.get(name, default) if section == "jobs" else default

    def set_service_enabled(self, name, enabled, flush):
        """Record the call, or fail."""
        if self.fail:
            raise OSError("disk full")
        self.calls.append(("service", name, enabled, flush))

    def set_job_enabled(self, name, enabled, flush):
        """Record the call, or fail."""
        if self.fail:
            raise OSError("disk full")
        self.calls.append(("job", name, enabled, flush))


class FakeConfig:
    """config_manager stand-in holding sections."""

    def __init__(self):
        self.sections = {"schedules": {"enabled": True, "nested": {"a": 1}}, "text": "plain"}
        self.updates = []

    def get(self, section, default=None):
        """Return a section."""
        return self.sections.get(section, default)

    def update_section(self, section, data, merge, flush):
        """Record an update."""
        self.updates.append((section, data, merge, flush))


@pytest.fixture(name="env")
def env_fixture(monkeypatch, tmp_path):
    """A daemon with a fake scheduler, state/config managers and a temporary state file."""
    state = FakeState()
    config = FakeConfig()
    monkeypatch.setattr(cron, "state_manager", state)
    monkeypatch.setattr(cron, "config_manager", config)
    monkeypatch.setattr(cron, "CRON_STATE_FILE", tmp_path / "out" / "cron_state.json")
    daemon = CronDaemon()
    scheduler = FakeScheduler()
    _set_private(daemon, "_scheduler", scheduler)
    return SimpleNamespace(
        daemon=daemon, scheduler=scheduler, state=state, config=config, file=tmp_path / "out" / "cron_state.json"
    )


async def test_service_stats_with_and_without_a_scheduler(env):
    """Stats list the user jobs only; without a scheduler they report defaults."""
    stats = await env.daemon.get_service_stats()
    assert stats["enabled"] is True
    assert stats["timezone"] == "Europe/Dublin"
    assert stats["execution_mode"] == "claude_cli"
    assert stats["job_count"] == 2
    assert stats["jobs"] == [{"name": "daily", "next_run": str(NEXT_RUN)}, {"name": "off", "next_run": None}]
    _set_private(env.daemon, "_scheduler", None)
    bare = await env.daemon.get_service_stats()
    assert bare == {
        "jobs_executed": 0,
        "jobs_failed": 0,
        "enabled": False,
        "execution_mode": "unknown",
        "timezone": "unknown",
    }


async def test_service_status_adds_recent_executions(env):
    """The detailed status merges base stats, service stats and recent history."""
    status = await env.daemon.get_service_status()
    assert status["recent_executions"] == [{"job": "daily", "limit": 10}]
    assert status["job_count"] == 2


async def test_health_check_reports_each_condition(env):
    """Health requires running, an initialised scheduler and a running APScheduler; failure rate is informational."""
    result = await env.daemon.health_check()
    assert result["healthy"] is False  # the daemon itself isn't running yet
    env.daemon.is_running = True
    result = await env.daemon.health_check()
    assert result["healthy"] is True
    assert result["checks"]["jobs_scheduled"] is True
    assert result["checks"]["acceptable_failure_rate"] is True
    assert result["checks"]["uptime_ok"] is False
    _set_private(env.daemon, "_jobs_executed", 1)
    _set_private(env.daemon, "_jobs_failed", 3)
    assert (await env.daemon.health_check())["checks"]["acceptable_failure_rate"] is False
    env.scheduler.scheduler.running = False
    unhealthy = await env.daemon.health_check()
    assert unhealthy["healthy"] is False
    assert unhealthy["message"] == "Unhealthy: scheduler_running, acceptable_failure_rate, uptime_ok"
    _set_private(env.daemon, "_scheduler", None)
    none = await env.daemon.health_check()
    assert none["checks"]["scheduler_initialized"] is False
    assert none["checks"]["jobs_scheduled"] is False


async def test_run_job_handler(env):
    """Only enabled cron jobs run; failures and errors come back as error dicts."""
    run = _private(env.daemon, "_handle_run_job")
    assert await run("daily") == {"success": True, "job": "daily"}
    assert await run("broken") == {"success": False, "error": "exploded"}
    assert await run("missing") == {"success": False, "error": "Job not found: missing"}
    assert env.scheduler.executed == [
        ("daily", "report", {}, ["slack"]),
        ("broken", None, {}, ["memory"]),
    ]
    assert env.scheduler.ran == []
    _set_private(env.daemon, "_scheduler", None)
    assert await run("daily") == {"success": False, "error": "Scheduler not running"}


async def test_run_job_handler_notifies_memory_by_default(env):
    """A manual run of a job with no notify list notifies memory, as before, and passes no persona or retry."""
    run = _private(env.daemon, "_handle_run_job")
    assert await run("plain") == {"success": True, "job": "plain"}
    assert env.scheduler.executed == [("plain", "notes", {}, ["memory"])]
    assert env.scheduler.ran == []


async def test_list_jobs_and_history_handlers(env):
    """Listing and history answer from the scheduler, with a clear answer when it's missing."""
    assert [j["name"] for j in (await _private(env.daemon, "_handle_list_jobs")())["jobs"]] == ["daily", "off"]
    history = await _private(env.daemon, "_handle_get_history")(limit=3, ignored=True)
    assert history == {"success": True, "history": [{"job": "daily", "limit": 3}]}
    _set_private(env.daemon, "_scheduler", None)
    assert await _private(env.daemon, "_handle_list_jobs")() == {"jobs": []}
    assert (await _private(env.daemon, "_handle_get_history")())["error"] == "Scheduler not initialized"


async def test_toggle_handlers_update_state_and_reload(env):
    """Toggling writes the runtime override, reloads the scheduler config and reports failures."""
    scheduler = await _private(env.daemon, "_handle_toggle_scheduler")(False)
    assert scheduler == {"success": True, "enabled": False, "message": "Scheduler disabled"}
    job = await _private(env.daemon, "_handle_toggle_job")("daily", True)
    assert job["message"] == "Job 'daily' enabled"
    assert env.state.calls == [("service", "scheduler", False, True), ("job", "daily", True, True)]
    assert env.scheduler.reloaded == 2
    env.state.fail = True
    assert await _private(env.daemon, "_handle_toggle_scheduler")(True) == {"success": False, "error": "disk full"}
    assert (await _private(env.daemon, "_handle_toggle_job")("daily", True))["success"] is False
    env.state.fail = False
    _set_private(env.daemon, "_scheduler", None)
    assert (await _private(env.daemon, "_handle_toggle_job")("daily", True))["success"] is True


async def test_update_config_handler(env):
    """Dotted keys create nested sections; an empty key replaces the section; bad sections start empty."""
    update = _private(env.daemon, "_handle_update_config")
    result = await update("schedules", "nested.b.c", 5)
    assert result["message"] == "Updated config: schedules.nested.b.c"
    assert env.config.updates[0] == (
        "schedules",
        {"enabled": True, "nested": {"a": 1, "b": {"c": 5}}},
        True,
        True,
    )
    result = await update("schedules", "", {"enabled": False})
    assert result["message"] == "Updated config: schedules"
    assert env.config.updates[1][1] == {"enabled": False}
    await update("text", "k", "v")
    assert env.config.updates[2][1] == {"k": "v"}
    env.config.update_section = None  # calling it raises TypeError
    assert (await update("schedules", "k", 1))["success"] is False


async def test_get_config_handler(env):
    """Values are looked up by dotted key; missing keys give None; no key gives the section."""
    get = _private(env.daemon, "_handle_get_config")
    assert await get("schedules", "nested.a") == {"success": True, "value": 1}
    assert await get("schedules", "nested.zzz") == {"success": True, "value": None}
    assert (await get("schedules"))["value"]["enabled"] is True
    env.config.get = None
    assert (await get("schedules"))["success"] is False


async def test_state_is_built_from_config_runtime_state_and_schedule(env):
    """Each job gets its runtime enabled override and next run; the state carries history and a UTC offset."""
    result = await _private(env.daemon, "_handle_get_state")()
    state = result["state"]
    jobs = {j["name"]: j for j in state["jobs"]}
    assert jobs["daily"]["enabled"] is True and jobs["daily"]["next_run"] == NEXT_RUN.isoformat()
    assert jobs["daily"]["cron"] == "0 9 * * *" and jobs["daily"]["persona"] == "dev"
    assert jobs["daily"]["notify"] == ["slack"] and jobs["daily"]["trigger"] == "cron"
    assert jobs["off"]["enabled"] is True  # the runtime override wins over the config's False
    assert jobs["off"]["next_run"] is None
    assert jobs["unscheduled"] == {
        "name": "unscheduled",
        "description": "",
        "skill": "",
        "cron": "",
        "trigger": "cron",
        "persona": "",
        "enabled": True,
        "notify": [],
        "next_run": None,
    }
    assert (state["enabled"], state["timezone"], state["execution_mode"]) == (True, "Europe/Dublin", "claude_cli")
    assert state["total_history"] == 1
    assert datetime.fromisoformat(state["updated_at"]).tzinfo is None  # naive local time, as before
    _set_private(env.daemon, "_scheduler", None)
    assert await _private(env.daemon, "_handle_get_state")() == {"success": False, "error": "Scheduler not initialized"}


async def test_write_state_writes_json_atomically(env):
    """The state handler writes valid JSON to the state file and leaves no temp files."""
    assert await _private(env.daemon, "_handle_write_state")() == {"success": True, "file": str(env.file)}
    data = json.loads(env.file.read_text())
    assert [j["name"] for j in data["jobs"]] == ["daily", "off", "unscheduled"]
    assert [p.name for p in env.file.parent.iterdir()] == ["cron_state.json"]


async def test_write_state_failures_are_logged_not_raised(env, monkeypatch):
    """A failed write leaves no temp file behind and doesn't escape; no scheduler means nothing is written."""

    def explode(*_args, **_kwargs):
        raise TypeError("not serialisable")

    monkeypatch.setattr(cron.json, "dump", explode)
    await _private(env.daemon, "_write_state")()
    assert not env.file.exists()
    assert not list(env.file.parent.iterdir())
    _set_private(env.daemon, "_scheduler", None)
    await _private(env.daemon, "_write_state")()


async def test_state_writer_loop_writes_until_shutdown(env, monkeypatch):
    """The writer loop writes state, survives an error and stops when the shutdown event is set."""
    real_sleep = asyncio.sleep
    writes = []

    async def fake_sleep(_delay):
        await real_sleep(0)

    async def fake_write():
        writes.append(True)
        if len(writes) == 1:
            raise OSError("boom")
        if len(writes) == 3:
            _private(env.daemon, "_shutdown_event").set()

    monkeypatch.setattr(cron.asyncio, "sleep", fake_sleep)
    _set_private(env.daemon, "_write_state", fake_write)
    await _private(env.daemon, "_state_writer_loop")()
    assert len(writes) == 3


async def test_state_writer_loop_lets_cancellation_through(env):
    """A cancelled writer ends as a cancelled task instead of returning normally."""

    async def cancelled_write():
        raise asyncio.CancelledError

    _set_private(env.daemon, "_write_state", cancelled_write)
    with pytest.raises(asyncio.CancelledError):
        await _private(env.daemon, "_state_writer_loop")()


async def test_shutdown_survives_a_writer_that_fails_while_being_cancelled(env, monkeypatch):
    """Shutdown cancels the writer, ignores how it ends and still stops the rest."""
    stopped = []

    async def stop_scheduler():
        stopped.append("scheduler")

    async def noop():
        return None

    async def failing_writer():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("writer broke") from None

    monkeypatch.setattr(cron, "stop_scheduler", stop_scheduler)
    _set_private(env.daemon, "stop_sleep_monitor", noop)
    _set_private(env.daemon, "stop_dbus", noop)
    env.daemon.is_running = True
    writer = asyncio.create_task(failing_writer())
    _set_private(env.daemon, "_state_writer_task", writer)
    await asyncio.sleep(0)
    await env.daemon.shutdown()
    assert stopped == ["scheduler"]
    assert isinstance(writer.exception(), RuntimeError)


async def test_wake_handler_reports_jobs_and_survives_errors(env, capsys):
    """Waking prints the active jobs; an error is reported rather than raised."""
    await env.daemon.on_system_wake()
    out = capsys.readouterr().out
    assert "Active jobs: 2" in out and "- daily: next at" in out
    env.scheduler.scheduler.get_jobs = None
    await env.daemon.on_system_wake()
    assert "Wake handling error" in capsys.readouterr().out


async def test_shutdown_stops_tasks_scheduler_and_dbus(env, monkeypatch):
    """Shutdown cancels the writer, stops the monitor, scheduler and D-Bus, and is a no-op when not running."""
    stopped = []

    async def stop_scheduler():
        stopped.append("scheduler")

    async def stop_monitor():
        stopped.append("monitor")

    async def stop_dbus():
        stopped.append("dbus")

    monkeypatch.setattr(cron, "stop_scheduler", stop_scheduler)
    _set_private(env.daemon, "stop_sleep_monitor", stop_monitor)
    _set_private(env.daemon, "stop_dbus", stop_dbus)
    await env.daemon.shutdown()
    assert not stopped
    env.daemon.is_running = True
    _set_private(env.daemon, "_state_writer_task", asyncio.create_task(asyncio.sleep(60)))
    await env.daemon.shutdown()
    assert stopped == ["monitor", "scheduler", "dbus"]
    assert env.daemon.is_running is False
    assert _private(env.daemon, "_state_writer_task").cancelled()


async def test_startup_refuses_a_disabled_scheduler(env, monkeypatch):
    """Startup raises if the scheduler is disabled in config."""
    disabled = FakeScheduler(enabled=False)
    monkeypatch.setattr(cron, "init_scheduler", lambda server, notification_callback: disabled)
    with pytest.raises(RuntimeError, match="disabled"):
        await env.daemon.startup()


async def test_startup_starts_the_scheduler_monitor_and_writer(env, monkeypatch, capsys):
    """A successful startup starts the scheduler, the sleep monitor and the state writer."""
    running = FakeScheduler()
    started = []

    async def start_scheduler():
        started.append("scheduler")

    async def start_monitor():
        started.append("monitor")

    async def fake_loop():
        started.append("writer")

    config = running.config
    config.get_cron_jobs = lambda: [{"name": "daily", "cron": "0 9 * * *", "skill": "report"}]
    monkeypatch.setattr(cron, "init_scheduler", lambda server, notification_callback: running)
    monkeypatch.setattr(cron, "get_scheduler", lambda: running)
    monkeypatch.setattr(cron, "start_scheduler", start_scheduler)
    _set_private(env.daemon, "start_sleep_monitor", start_monitor)
    _set_private(env.daemon, "_state_writer_loop", fake_loop)
    _set_private(env.daemon, "_scheduler", None)
    await env.daemon.startup()
    await asyncio.sleep(0)
    assert started[:2] == ["scheduler", "monitor"] and "writer" in started
    assert env.daemon.is_running is True
    assert _private(env.daemon, "_scheduler") is running
    assert "daily: 0 9 * * * -> report" in capsys.readouterr().out


def test_argument_parser_adds_list_jobs():
    """The parser keeps the standard daemon options and adds --list-jobs."""
    args = CronDaemon.create_argument_parser().parse_args(["--list-jobs", "--verbose"])
    assert args.list_jobs is True
    assert args.verbose is True


def test_list_jobs_prints_enabled_state(monkeypatch, capsys):
    """list_jobs shows each cron job with its resolved enabled flag."""
    config = SimpleNamespace(
        enabled=True,
        timezone="UTC",
        execution_mode="claude_cli",
        get_cron_jobs=lambda: [
            {"name": "a", "cron": "* * * * *", "skill": "s", "persona": "dev", "notify": ["x", "y"]},
            {"name": "b", "cron": "0 0 * * *", "skill": "t"},
        ],
        job_is_enabled=lambda job: job["name"] == "a",
    )
    monkeypatch.setattr(cron, "SchedulerConfig", lambda: config)
    cron.list_jobs()
    out = capsys.readouterr().out
    assert "[enabled] a" in out and "[disabled] b" in out
    assert "Persona: dev" in out and "Notify: x, y" in out
    config.get_cron_jobs = list
    cron.list_jobs()
    assert "No enabled cron jobs configured." in capsys.readouterr().out


def test_main_handles_list_jobs_before_the_daemon(monkeypatch):
    """--list-jobs prints and returns; anything else starts the daemon."""
    calls = []
    monkeypatch.setattr(cron, "list_jobs", lambda: calls.append("list"))
    monkeypatch.setattr(CronDaemon, "main", classmethod(lambda cls, args=None: calls.append("daemon")))
    monkeypatch.setattr(cron.sys, "argv", ["cron", "--list-jobs"])
    cron.main()
    monkeypatch.setattr(cron.sys, "argv", ["cron"])
    cron.main()
    assert calls == ["list", "daemon"]


def test_cron_errors_are_the_common_errors():
    """The cron daemon recovers from exactly the common I/O, data and runtime failures."""
    assert cron.CRON_ERRORS == COMMON_ERRORS
    assert set(COMMON_ERRORS) == {OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError}
