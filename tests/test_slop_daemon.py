"""Tests for the Slop Bot daemon (services/slop/daemon.py)."""

import asyncio
import inspect
import json
import sqlite3
from types import SimpleNamespace
from unittest import mock

import pytest

from services.slop.daemon import SlopDaemon, SlopOptionsDict


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set a private attribute by name (tests only)."""
    setattr(obj, name, value)


def _fake_orchestrator(**overrides):
    """An orchestrator stand-in whose scans finish immediately."""
    results = {"complexity": SimpleNamespace(findings_count=2), "dead_code": SimpleNamespace(findings_count=3)}
    orch = mock.MagicMock()
    orch.get_status.return_value = {"loops": {}}
    orch.run_all = mock.AsyncMock(return_value=results)
    orch.get_stats = mock.AsyncMock(return_value={"total": 5})
    for name, value in overrides.items():
        setattr(orch, name, value)
    return orch


@pytest.fixture(name="daemon")
def daemon_fixture():
    """A SlopDaemon with a fake orchestrator and a recording D-Bus emitter."""
    d = SlopDaemon(codebase_path="/code")
    _set_private(d, "_orchestrator", _fake_orchestrator())
    d.emit_event = mock.MagicMock()
    d.emit_status_changed = mock.MagicMock()
    return d


def test_constructor_keeps_keyword_options():
    """Keyword options reach the daemon; the codebase defaults to the working directory."""
    d = SlopDaemon(verbose=True, enable_dbus=True, max_parallel=5, db_path="/db", preferred_backend="claude")
    options = _private(d, "_options")
    assert (options.max_parallel, options.db_path, options.preferred_backend) == (5, "/db", "claude")
    assert options.codebase_path
    assert d.verbose is True
    assert d.enable_dbus is True
    with pytest.raises(TypeError):
        SlopDaemon(bogus=True)


def test_constructor_takes_the_analysis_settings_by_keyword():
    """max_parallel, codebase_path, db_path and preferred_backend are keyword-only; positional extras are rejected."""
    d = SlopDaemon(
        verbose=True,
        enable_dbus=False,
        max_parallel=7,
        codebase_path="/code",
        db_path="/db",
        preferred_backend="gemini",
    )
    options = _private(d, "_options")
    assert (options.max_parallel, options.codebase_path, options.db_path, options.preferred_backend) == (
        7,
        "/code",
        "/db",
        "gemini",
    )
    assert d.verbose is True
    parameters = inspect.signature(SlopDaemon).parameters
    assert [name for name, p in parameters.items() if p.kind is p.VAR_KEYWORD] == ["options"]
    assert list(SlopOptionsDict.__annotations__) == ["max_parallel", "codebase_path", "db_path", "preferred_backend"]
    assert [name for name, p in parameters.items() if p.kind is p.POSITIONAL_OR_KEYWORD] == [
        "verbose",
        "enable_dbus",
    ]
    with pytest.raises(TypeError):
        SlopDaemon(verbose=False, enable_dbus=False, max_parallell=4)


async def test_stats_and_status_report_scan_progress(daemon):
    """Service stats and status expose the scan counters and the orchestrator state."""
    stats = await daemon.get_service_stats()
    assert (stats["scan_count"], stats["last_scan_time"], stats["max_parallel"]) == (0, None, 3)
    assert stats["codebase_path"] == "/code"
    assert stats["findings"] == {"total": 5}
    await _private(daemon, "_run_analysis")()
    status = await daemon.get_service_status()
    assert status["scan_count"] == 1
    assert status["scan_in_progress"] is False
    assert status["last_scan_time"].endswith("+00:00")
    assert status["loops"] == {"loops": {}}


async def test_health_check_reports_database_failures(daemon):
    """A failing statistics query marks the database as inaccessible without raising."""
    daemon.is_running = True
    assert (await daemon.health_check())["healthy"] is True
    _private(daemon, "_orchestrator").get_stats.side_effect = sqlite3.OperationalError("locked")
    health = await daemon.health_check()
    assert health["healthy"] is False
    assert health["checks"]["database_accessible"] is False
    _set_private(daemon, "_orchestrator", None)
    assert (await daemon.health_check())["checks"]["orchestrator_initialized"] is False


async def test_run_analysis_emits_scan_complete(daemon):
    """A finished scan emits the totals and returns the daemon to idle."""
    await _private(daemon, "_run_analysis")()
    event, payload = daemon.emit_event.call_args.args
    assert event == "scan_complete"
    assert json.loads(payload) == {"scan_count": 1, "total_findings": 5, "loops_run": ["complexity", "dead_code"]}
    assert [c.args[0] for c in daemon.emit_status_changed.call_args_list] == ["scanning", "idle"]


async def test_run_analysis_survives_scan_errors(daemon):
    """A recoverable scan failure is reported as scan_error and the in-progress flag is cleared."""
    _private(daemon, "_orchestrator").run_all.side_effect = RuntimeError("backend down")
    await _private(daemon, "_run_analysis")()
    event, payload = daemon.emit_event.call_args.args
    assert event == "scan_error"
    assert json.loads(payload) == {"error": "backend down"}
    assert _private(daemon, "_scan").in_progress is False


async def test_run_analysis_skips_when_scan_running(daemon):
    """A second scan request while one is running does nothing."""
    _private(daemon, "_scan").in_progress = True
    await _private(daemon, "_run_analysis")()
    _private(daemon, "_orchestrator").run_all.assert_not_called()


async def test_scan_now_keeps_the_background_scan_referenced(daemon):
    """The fire-and-forget scan is held until it finishes, then released."""
    release = asyncio.Event()

    async def slow_scan(parallel):
        del parallel
        await release.wait()
        return {}

    _private(daemon, "_orchestrator").run_all = slow_scan
    reply = await _private(daemon, "_handle_scan_now")()
    assert reply["status"] == "started"
    tasks = _private(daemon, "_scan").tasks
    assert len(tasks) == 1
    (task,) = tasks
    await asyncio.sleep(0)
    assert _private(daemon, "_scan").in_progress is True
    again = await _private(daemon, "_handle_scan_now")()
    assert again["status"] == "already_running"
    release.set()
    await task
    assert not tasks


async def test_system_wake_starts_a_referenced_scan(daemon):
    """Waking from sleep starts a scan that stays referenced until it is done."""
    await daemon.on_system_wake()
    tasks = _private(daemon, "_scan").tasks
    assert len(tasks) == 1
    await asyncio.gather(*tasks)
    assert not tasks
    assert _private(daemon, "_scan").count == 1


async def test_system_wake_without_orchestrator_does_nothing(daemon):
    """Without an orchestrator there is nothing to scan."""
    _set_private(daemon, "_orchestrator", None)
    await daemon.on_system_wake()
    assert not _private(daemon, "_scan").tasks


async def test_handlers_require_an_orchestrator_and_arguments(daemon):
    """Handlers reject missing arguments and a missing orchestrator."""
    assert "error" in await _private(daemon, "_handle_scan_loops")()
    assert "error" in await _private(daemon, "_handle_stop_loop")()
    assert "error" in await _private(daemon, "_handle_acknowledge")()
    assert "error" in await _private(daemon, "_handle_get_findings_by_loop")()
    _set_private(daemon, "_orchestrator", None)
    for name in ("_handle_stop_all", "_handle_get_loop_status", "_handle_get_findings", "_handle_get_stats"):
        assert await _private(daemon, name)() == {"error": "Orchestrator not initialized"}
    assert await _private(daemon, "_handle_scan_loops")(["a"]) == {"error": "Orchestrator not initialized"}
    assert await _private(daemon, "_handle_mark_fixed")("f1") == {"error": "Orchestrator not initialized"}


async def test_finding_handlers_delegate(daemon):
    """Finding updates and queries go to the orchestrator."""
    orch = _private(daemon, "_orchestrator")
    orch.acknowledge_finding = mock.AsyncMock(return_value=True)
    orch.mark_false_positive = mock.AsyncMock(return_value=False)
    orch.mark_fixed = mock.AsyncMock(return_value=True)
    orch.get_findings = mock.AsyncMock(return_value=[{"id": "f1"}])
    assert await _private(daemon, "_handle_acknowledge")("f1") == {"success": True, "finding_id": "f1"}
    assert await _private(daemon, "_handle_mark_false_positive")("f2") == {"success": False, "finding_id": "f2"}
    assert await _private(daemon, "_handle_mark_fixed")("f3") == {"success": True, "finding_id": "f3"}
    assert await _private(daemon, "_handle_get_findings_by_loop")("complexity") == {
        "findings": [{"id": "f1"}],
        "count": 1,
    }
    orch.get_findings.assert_awaited_with(loop_name="complexity", severity=None, status=None, limit=100)
    status = await _private(daemon, "_handle_get_loop_status")()
    assert (status["scan_in_progress"], status["scan_count"], status["last_scan_time"]) == (False, 0, None)


def test_main_builds_the_daemon_from_arguments():
    """Command-line options become keyword options of the daemon."""
    args = ["--max-parallel", "2", "--codebase", "/src", "--db-path", "/x.db", "--backend", "gemini"]
    with mock.patch.object(SlopDaemon, "run") as run, mock.patch.object(SlopDaemon, "configure_logging"):
        SlopDaemon.main(args)
    run.assert_called_once()


def test_main_status_and_stop_exit_with_the_handler_code():
    """--status and --stop exit with the code of their handlers."""
    with mock.patch.object(SlopDaemon, "handle_status", return_value=3), pytest.raises(SystemExit) as status_exit:
        SlopDaemon.main(["--status"])
    assert status_exit.value.code == 3
    with mock.patch.object(SlopDaemon, "handle_stop", return_value=4), pytest.raises(SystemExit) as stop_exit:
        SlopDaemon.main(["--stop"])
    assert stop_exit.value.code == 4
