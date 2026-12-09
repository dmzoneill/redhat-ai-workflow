"""Tests for the AI model router (services/base/ai_router.py)."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from services.base import ai_router
from services.base.ai_router import (
    AIModelRouter,
    LLMAnalysisError,
    LLMResponse,
    LLMUnavailableError,
    get_ai_router,
)
from services.base.availability import utcnow


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set a private attribute by name (tests only)."""
    setattr(obj, name, value)


class FakeProc:
    """A subprocess stand-in with scripted output."""

    def __init__(self, stdout=b"", stderr=b"", returncode=0, timeout=False):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.timeout = timeout
        self.killed = False
        self.stdin_data = None

    async def communicate(self, data=None):
        """Return the scripted output, or time out when asked to."""
        self.stdin_data = data
        if self.timeout:
            raise asyncio.TimeoutError
        return self.stdout, self.stderr

    def kill(self):
        """Record the kill."""
        self.killed = True

    async def wait(self):
        """Return immediately."""
        return self.returncode


@pytest.fixture(name="spawn")
def spawn_fixture(monkeypatch):
    """Patch shutil.which and subprocess creation; ``spawn.procs`` maps command name to a FakeProc."""
    state = SimpleNamespace(procs={}, calls=[], error=None, missing=set())

    async def fake_exec(*cmd, **kwargs):
        state.calls.append((cmd, kwargs))
        if state.error:
            raise state.error
        return state.procs.get(cmd[0], FakeProc())

    monkeypatch.setattr(ai_router.shutil, "which", lambda name: None if name in state.missing else f"/usr/bin/{name}")
    monkeypatch.setattr(ai_router.asyncio, "create_subprocess_exec", fake_exec)
    return state


def _router_with(**availability):
    """A router whose availability cache is pre-filled, so analyze() doesn't probe the CLIs."""
    router = AIModelRouter()
    _set_private(router, "_availability_cache", dict(availability))
    _set_private(router, "_cache_time", utcnow())
    return router


def test_response_keeps_field_order_and_serialises():
    """Positional construction order and the dict form are unchanged."""
    response = LLMResponse("t", [1], True, "claude", 5, False, "boom")
    data = response.to_dict()
    keys = ("text", "findings", "done", "backend", "latency_ms", "success", "error")
    assert [data[k] for k in keys] == ["t", [1], True, "claude", 5, False, "boom"]
    assert data["timestamp"].endswith("+00:00")
    defaults = LLMResponse(text="x")
    assert (defaults.findings, defaults.done, defaults.backend) == ([], False, "")
    assert (defaults.success, defaults.error, defaults.latency_ms) == (True, None, 0)


async def test_check_availability_reports_each_backend(spawn):
    """Missing commands, failing checks, timeouts and spawn errors all just mean unavailable."""
    spawn.procs = {"claude": FakeProc(returncode=0), "gemini": FakeProc(returncode=1), "codex": FakeProc(timeout=True)}
    spawn.missing = {"opencode"}
    availability = await AIModelRouter().check_availability()
    assert availability == {"claude": True, "gemini": False, "codex": False, "opencode": False}
    spawn.error = OSError("exec format error")
    assert not any((await AIModelRouter().check_availability()).values())


async def test_check_availability_is_cached_until_refreshed(spawn):
    """A second call within the TTL reuses the result; force_refresh or an old cache probes again."""
    router = AIModelRouter()
    await router.check_availability()
    probes = len(spawn.calls)
    assert probes == 4
    await router.check_availability()
    assert len(spawn.calls) == probes
    await router.check_availability(force_refresh=True)
    assert len(spawn.calls) == 2 * probes
    _set_private(router, "_cache_time", _private(router, "_cache_time") - timedelta(seconds=301))
    await router.check_availability()
    assert len(spawn.calls) == 3 * probes


async def test_get_best_backend_prefers_the_requested_one_then_priority():
    """The preferred backend wins when available, otherwise the priority order decides."""
    assert await _router_with(claude=True, gemini=True, codex=False, opencode=False).get_best_backend() == "claude"
    preferred = _router_with(claude=True, gemini=True, codex=False, opencode=False)
    preferred.preferred_backend = "gemini"
    assert await preferred.get_best_backend() == "gemini"
    preferred.preferred_backend = "codex"
    assert await preferred.get_best_backend() == "claude"
    with pytest.raises(LLMUnavailableError):
        await _router_with(claude=False, gemini=False, codex=False, opencode=False).get_best_backend()


async def test_analyze_parses_json_findings(spawn):
    """A JSON reply yields findings and the done flag; the JSON instruction is appended to the prompt."""
    reply = {"findings": [{"file": "a.py"}], "done": True}
    spawn.procs["claude"] = FakeProc(stdout=json.dumps(reply).encode())
    response = await _router_with(claude=True).analyze("Find things", task="demo")
    assert (response.success, response.backend, response.done) == (True, "claude", True)
    assert response.findings == [{"file": "a.py"}]
    cmd, kwargs = spawn.calls[-1]
    assert cmd == ("claude", "--print", "--dangerously-skip-permissions")
    sent = spawn.procs["claude"].stdin_data.decode()
    assert sent.startswith("Find things\n\nIMPORTANT: Return your response as valid JSON")
    assert sent.endswith('If no issues found, return: {"findings": [], "done": true}\n')
    assert kwargs["env"]["PATH"] == ai_router.os.environ["PATH"]


@pytest.mark.parametrize("fence", ["```json\n{body}\n```", "```\n{body}\n```"])
async def test_analyze_reads_json_inside_code_fences(spawn, fence):
    """JSON wrapped in a markdown code block is still found."""
    body = json.dumps({"findings": [1, 2], "done": False})
    spawn.procs["claude"] = FakeProc(stdout=("Here you go:\n" + fence.format(body=body)).encode())
    response = await _router_with(claude=True).analyze("p")
    assert (response.findings, response.done) == ([1, 2], False)


async def test_analyze_keeps_raw_text_when_reply_is_not_json(spawn):
    """A reply that isn't JSON is a successful response with no findings."""
    spawn.procs["claude"] = FakeProc(stdout=b"plain words")
    response = await _router_with(claude=True).analyze("p")
    assert (response.success, response.text, response.findings, response.done) == (True, "plain words", [], False)


async def test_analyze_reports_command_failure(spawn):
    """A non-zero exit becomes a failed response carrying stderr."""
    spawn.procs["claude"] = FakeProc(stderr=b" quota exceeded ", returncode=2)
    response = await _router_with(claude=True).analyze("p")
    assert (response.success, response.error, response.text) == (False, "quota exceeded", "")
    spawn.procs["claude"] = FakeProc(returncode=1)
    assert (await _router_with(claude=True).analyze("p")).error == "Unknown error"


async def test_analyze_kills_the_process_on_timeout(spawn):
    """A timeout kills the subprocess and is reported with the timeout used."""
    spawn.procs["claude"] = FakeProc(timeout=True)
    response = await _router_with(claude=True).analyze("p", timeout=7)
    assert (response.success, response.error) == (False, "Timeout after 7s")
    assert spawn.procs["claude"].killed is True
    spawn.procs["claude"] = FakeProc(timeout=True)
    assert (await _router_with(claude=True).analyze("p")).error == "Timeout after 120s"


async def test_analyze_survives_spawn_and_parse_errors(spawn):
    """Recoverable failures become a failed response instead of raising."""
    spawn.error = FileNotFoundError("claude")
    response = await _router_with(claude=True).analyze("p")
    assert (response.success, response.error) == (False, "claude")
    spawn.error = None
    spawn.procs["claude"] = FakeProc(stdout=b'["not", "a", "dict"]')
    response = await _router_with(claude=True).analyze("p")
    assert response.success is False
    assert "has no attribute 'get'" in response.error


async def test_analyze_rejects_unavailable_backends(spawn):
    """An explicitly requested backend that isn't available raises."""
    del spawn
    with pytest.raises(LLMUnavailableError):
        await _router_with(claude=True, gemini=False).analyze("p", backend="gemini")


async def test_analyze_uses_the_requested_backend(spawn):
    """An explicit backend is used instead of auto-selection."""
    spawn.procs["gemini"] = FakeProc(stdout=b"{}")
    response = await _router_with(claude=True, gemini=True).analyze("p", backend="gemini")
    assert response.backend == "gemini"


async def test_analyze_with_retry_tries_backends_in_order(spawn):
    """The first successful backend wins; failures are collected when none succeeds."""
    spawn.procs["claude"] = FakeProc(returncode=1, stderr=b"nope")
    spawn.procs["gemini"] = FakeProc(stdout=b"{}")
    response = await _router_with(claude=True, gemini=True).analyze_with_retry("p")
    assert response.backend == "gemini"
    spawn.procs["gemini"] = FakeProc(returncode=1, stderr=b"bad")
    with pytest.raises(LLMAnalysisError, match="claude: nope; gemini: bad"):
        await _router_with(claude=True, gemini=True, codex=True).analyze_with_retry("p")
    with pytest.raises(LLMUnavailableError):
        await _router_with(claude=False).analyze_with_retry("p")


def test_get_ai_router_returns_one_shared_instance():
    """The first call creates the router; later calls return it, ignoring the argument."""
    with mock.patch.dict(_private(ai_router, "_ROUTERS"), clear=True):
        first = get_ai_router("gemini")
        assert first.preferred_backend == "gemini"
        assert get_ai_router("claude") is first
