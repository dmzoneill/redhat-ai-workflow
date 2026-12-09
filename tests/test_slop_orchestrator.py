"""Tests for the slop analysis loop orchestrator (services/slop/orchestrator.py)."""

import asyncio
from typing import ClassVar

import pytest

from services.slop import orchestrator as orch
from services.slop.loops import LoopResult


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


class FakeDb:
    """Records calls made by the orchestrator."""

    def __init__(self, path=None):
        self.path = path
        self.initialized = 0
        self.calls = []

    async def initialize(self):
        """Count initialisations."""
        self.initialized += 1

    async def get_findings(self, filters=None, limit=100):
        """Record the query."""
        self.calls.append(("findings", filters, limit))
        return [{"id": "f1"}]

    async def get_stats(self):
        """Return fixed stats."""
        return {"total": 1}

    async def update_status(self, finding_id, status):
        """Record the status change."""
        self.calls.append(("status", finding_id, status))
        return finding_id == "known"


class FakeRouter:
    """Router with scripted backend availability."""

    def __init__(self, available=None):
        self.available = {"claude": True} if available is None else available

    async def check_availability(self):
        """Return the scripted availability."""
        return self.available

    def backends(self):
        """Names of the available backends."""
        return [name for name, ok in self.available.items() if ok]


class FakeTools:
    """External tools stand-in."""

    async def check_availability(self):
        """Report one tool available."""
        return {"ruff": True, "radon": False}

    def tools(self):
        """Names of the available tools."""
        return ["ruff"]


class FakeLoop:
    """Analysis loop that returns, fails or blocks according to ``behaviour``."""

    behaviour: ClassVar[dict[str, BaseException]] = {}
    active = 0
    peak = 0

    def __init__(self, name, config, db, ai_router, external_tools):
        self.name = name
        self.config = config
        self.max_iterations = config["max_iterations"]
        self.stopped = False
        self.deps = (db, ai_router, external_tools)

    async def run(self, codebase_path="."):
        """Run according to the scripted behaviour while tracking concurrency."""
        cls = type(self)
        cls.active += 1
        cls.peak = max(cls.peak, cls.active)
        try:
            await asyncio.sleep(0.01)
            action = cls.behaviour.get(self.name)
            if isinstance(action, BaseException):
                raise action
            return LoopResult(self.name, "done", 1, self.max_iterations, 2, 5, error=codebase_path)
        finally:
            cls.active -= 1

    async def stop(self):
        """Record the stop request."""
        self.stopped = True

    def get_status_dict(self):
        """Return a status dict."""
        return {"name": self.name, "status": "idle"}


@pytest.fixture(name="orchestrator")
def orchestrator_fixture(monkeypatch):
    """An orchestrator wired to fakes with three loops."""
    FakeLoop.behaviour = {}
    FakeLoop.active = 0
    FakeLoop.peak = 0
    monkeypatch.setattr(orch, "SlopDatabase", FakeDb)
    monkeypatch.setattr(orch, "get_ai_router", lambda backend: FakeRouter())
    monkeypatch.setattr(orch, "ExternalTools", FakeTools)
    monkeypatch.setattr(orch, "AnalysisLoop", FakeLoop)
    monkeypatch.setattr(
        orch, "LOOP_CONFIGS", {"a": {"max_iterations": 2}, "b": {"max_iterations": 3}, "c": {"max_iterations": 4}}
    )
    monkeypatch.setattr(orch, "PRIORITY_ORDER", ["c", "a", "missing", "b"])
    return orch.SlopOrchestrator(max_parallel=2, db_path="/tmp/x.db", codebase_path="/src")


async def test_initialize_builds_loops_once(orchestrator):
    """Initialisation sets up the database and one loop per config, and is idempotent."""
    assert orchestrator.codebase_path == "/src"
    assert _private(orchestrator, "_services").db.path == "/tmp/x.db"
    await orchestrator.initialize()
    await orchestrator.initialize()
    assert _private(orchestrator, "_services").db.initialized == 1
    assert sorted(_private(orchestrator, "_loops")) == ["a", "b", "c"]
    assert orchestrator.database is _private(orchestrator, "_services").db


async def test_initialize_warns_when_no_backend_is_available(orchestrator, caplog):
    """No available LLM backend is logged as a warning but does not stop initialisation."""
    _private(orchestrator, "_services").ai_router.available = {"claude": False}
    with caplog.at_level("WARNING"):
        await orchestrator.initialize()
    assert "No LLM backends available" in caplog.text
    assert len(_private(orchestrator, "_loops")) == 3


def test_default_codebase_path():
    """The codebase path defaults to the current directory."""
    assert orch.SlopOrchestrator(db_path=":memory:").codebase_path == "."


async def test_run_all_parallel_follows_priority_and_limits_concurrency(orchestrator):
    """Loops absent from the config are skipped; at most max_parallel run at once."""
    results = await orchestrator.run_all(parallel=True)
    assert list(results) == ["c", "a", "b"]
    assert all(r.status == "done" and r.error == "/src" for r in results.values())
    assert FakeLoop.peak == 2
    assert orchestrator.is_running is False


async def test_run_all_records_failed_loops_as_error_results(orchestrator):
    """A loop that raises gets an error result and the others still complete."""
    await orchestrator.initialize()
    FakeLoop.behaviour = {"a": RuntimeError("boom")}
    results = await orchestrator.run_all()
    assert results["a"].status == "error"
    assert results["a"].error == "boom"
    assert (results["a"].iterations, results["a"].max_iterations, results["a"].findings_count) == (0, 2, 0)
    assert results["b"].status == "done"


async def test_run_all_sequential(orchestrator):
    """Sequential mode runs one loop at a time in priority order."""
    results = await orchestrator.run_all(parallel=False)
    assert list(results) == ["c", "a", "b"]
    assert FakeLoop.peak == 1
    assert orchestrator.is_running is False


async def test_run_all_resets_running_flag_when_a_loop_is_cancelled(orchestrator):
    """The running flag is cleared even if the run is cancelled midway."""
    await orchestrator.initialize()
    task = asyncio.create_task(orchestrator.run_all(parallel=False))
    await asyncio.sleep(0.001)
    assert orchestrator.is_running is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert orchestrator.is_running is False


async def test_run_specific_ignores_unknown_names(orchestrator, caplog):
    """Only known loops run; if none are valid nothing runs and nothing is stored."""
    with caplog.at_level("WARNING"):
        assert await orchestrator.run_specific(["nope"]) == {}
    assert "No valid loop names" in caplog.text
    results = await orchestrator.run_specific(["b", "nope", "a"])
    assert list(results) == ["b", "a"]
    assert sorted(orchestrator.get_status()["loops"]) == ["a", "b", "c"]
    assert sorted(_private(orchestrator, "_loop_results")) == ["a", "b"]


async def test_run_specific_turns_failures_and_cancellations_into_error_results(orchestrator):
    """Both ordinary exceptions and a cancelled loop are reported as error results, never stored raw."""
    await orchestrator.initialize()
    FakeLoop.behaviour = {"a": ValueError("bad"), "b": asyncio.CancelledError()}
    results = await orchestrator.run_specific(["a", "b", "c"])
    assert results["a"].status == "error" and results["a"].error == "bad"
    assert results["b"].status == "error"
    assert isinstance(results["b"], LoopResult)
    assert results["c"].status == "done"


async def test_run_specific_sequential(orchestrator):
    """Sequential mode returns each loop's own result."""
    results = await orchestrator.run_specific(["b", "a"], parallel=False)
    assert list(results) == ["b", "a"]
    assert FakeLoop.peak == 1


async def test_stop_controls(orchestrator):
    """Stopping a known loop forwards the request; unknown names return False; stop_all stops every loop."""
    await orchestrator.initialize()
    loops = _private(orchestrator, "_loops")
    assert await orchestrator.stop_loop("a") is True
    assert loops["a"].stopped and not loops["b"].stopped
    assert await orchestrator.stop_loop("nope") is False
    await orchestrator.stop_all()
    assert all(loop.stopped for loop in loops.values())


async def test_status_includes_last_results(orchestrator):
    """Status lists loops, their last result, priority order and the running flag."""
    await orchestrator.run_specific(["a"])
    status = orchestrator.get_status()
    assert status["running"] is False
    assert status["max_parallel"] == 2
    assert status["priority_order"] == ["c", "a", "missing", "b"]
    assert status["loops"]["a"]["last_result"]["status"] == "done"
    assert "last_result" not in status["loops"]["b"]
    assert orchestrator.get_loop_status("a") == {"name": "a", "status": "idle"}
    assert orchestrator.get_loop_status("nope") is None


async def test_findings_and_status_updates_delegate_to_the_database(orchestrator):
    """Filters are only sent when set, and status changes map to the right status strings."""
    db = _private(orchestrator, "_services").db
    assert await orchestrator.get_findings() == [{"id": "f1"}]
    assert await orchestrator.get_findings("leaky", "high", "open", limit=5) == [{"id": "f1"}]
    assert db.calls == [
        ("findings", {}, 100),
        ("findings", {"loop": "leaky", "severity": "high", "status": "open"}, 5),
    ]
    assert await orchestrator.get_stats() == {"total": 1}
    assert await orchestrator.acknowledge_finding("known") is True
    assert await orchestrator.mark_false_positive("other") is False
    assert await orchestrator.mark_fixed("known") is True
    assert [c[2] for c in db.calls[2:]] == ["acknowledged", "false_positive", "fixed"]
