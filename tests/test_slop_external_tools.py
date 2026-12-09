"""Tests for the slop external tool wrappers (services/slop/external_tools.py)."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from services.slop import external_tools
from services.slop.external_tools import ExternalTools, Finding


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set a private attribute by name (tests only)."""
    setattr(obj, name, value)


class FakeProc:
    """A subprocess stand-in with scripted output."""

    def __init__(self, stdout="", returncode=0, timeout=False, fail=None):
        self.stdout = stdout.encode()
        self.returncode = returncode
        self.timeout = timeout
        self.fail = fail
        self.killed = False

    async def communicate(self):
        """Return the scripted output, time out, or fail."""
        if self.timeout:
            raise asyncio.TimeoutError
        if self.fail:
            raise self.fail
        return self.stdout, b""

    def kill(self):
        """Record the kill."""
        self.killed = True
        self.returncode = -9

    async def wait(self):
        """Return immediately."""
        return self.returncode


@pytest.fixture(name="spawn")
def spawn_fixture(monkeypatch):
    """Patch PATH lookup and subprocess creation; ``spawn.procs`` maps program name to a FakeProc."""
    state = SimpleNamespace(procs={}, calls=[], missing=set(), error=None)

    async def fake_exec(*cmd, **_kwargs):
        state.calls.append(cmd)
        if state.error:
            raise state.error
        return state.procs.get(cmd[0], FakeProc())

    monkeypatch.setattr(external_tools.shutil, "which", lambda name: None if name in state.missing else name)
    monkeypatch.setattr(external_tools.asyncio, "create_subprocess_exec", fake_exec)
    return state


def _tools(*available):
    """Tools with the availability cache pre-filled, so run_tool doesn't probe the programs."""
    tools = ExternalTools()
    _set_private(tools, "_availability_cache", {name: True for name in available})
    _set_private(tools, "_cache_time", external_tools.datetime.now(tz=external_tools.timezone.utc))
    return tools


def test_finding_keeps_field_order_and_serialises():
    """Positional construction order and the dict form are unchanged."""
    finding = Finding("id1", "cat", "high", "a.py", 3, "desc", "fix", "radon", {"k": 1})
    data = finding.to_dict()
    assert data["suggestion"] == "fix"
    assert (data["tool"], data["raw_output"], data["line"]) == ("radon", {"k": 1}, 3)
    assert data["detected_at"].endswith("+00:00")
    default = Finding(id="i", category="c", severity="low", file="f", line=1, description="d")
    assert (default.suggestion, default.tool, default.raw_output) == ("", "", {})


def test_tool_selection_by_file_and_category():
    """Tools are picked by file extension (language-agnostic ones always) and by detected category."""
    tools = ExternalTools()
    python_tools = tools.get_tools_for_file("server/main.py")
    assert {"radon", "vulture", "mypy", "bandit", "ruff", "slop-detector", "jscpd"} <= set(python_tools)
    assert "karpeslop" not in python_tools
    assert set(tools.get_tools_for_file("ui/app.TSX")) == {"karpeslop", "jscpd"}
    assert tools.get_tools_for_file("README.md") == ["jscpd"]
    assert tools.get_tools_for_category("dead_code") == ["vulture"]
    assert tools.get_tools_for_category("nothing") == []
    assert _private(tools, "_generate_finding_id")("radon") == "slop-radon-0001"
    assert _private(tools, "_generate_finding_id")("radon") == "slop-radon-0002"


async def test_check_availability_probes_each_tool(spawn):
    """Missing programs, failing checks, timeouts and spawn errors all mean unavailable; npx is never looked up."""
    spawn.missing = {"radon", "vulture", "mypy", "bandit", "ruff", "slop-detector"}
    spawn.procs = {"npx": FakeProc(returncode=0)}
    tools = ExternalTools()
    availability = await tools.check_availability()
    assert availability["jscpd"] is True
    assert availability["karpeslop"] is True
    assert availability["radon"] is False
    spawn.missing = set()
    spawn.procs = {
        "radon": FakeProc(returncode=1),
        "vulture": FakeProc(timeout=True),
        "mypy": FakeProc(fail=OSError("x")),
    }
    availability = await ExternalTools().check_availability()
    assert [availability[k] for k in ("radon", "vulture", "mypy", "ruff")] == [False, False, False, True]
    spawn.error = FileNotFoundError("gone")
    assert not any((await ExternalTools().check_availability()).values())


async def test_check_availability_uses_the_venv_bin_and_the_cache(spawn, tmp_path):
    """A program found only in the venv bin is run from there; results are cached until refreshed."""
    (tmp_path / "radon").write_text("#!/bin/sh\n")
    spawn.missing = {"radon"}
    tools = ExternalTools()
    _set_private(tools, "_venv_bin", tmp_path)
    availability = await tools.check_availability()
    assert availability["radon"] is True
    assert (str(tmp_path / "radon"), "--version") in spawn.calls
    probes = len(spawn.calls)
    await tools.check_availability()
    assert len(spawn.calls) == probes
    await tools.check_availability(force_refresh=True)
    assert len(spawn.calls) > probes
    _set_private(tools, "_cache_time", _private(tools, "_cache_time") - timedelta(seconds=301))
    before = len(spawn.calls)
    await tools.check_availability()
    assert len(spawn.calls) > before


async def test_run_tool_skips_unknown_and_unavailable_tools(spawn):
    """Unknown or unavailable tools produce no findings and run nothing."""
    assert await _tools("radon").run_tool("nonsense", "x") == []
    assert await _tools().run_tool("radon", "x") == []
    assert not spawn.calls


async def test_run_tool_parses_radon_output(spawn):
    """Only complexity grades C and worse are reported, mapped to severities."""
    output = {
        "a.py": [
            {"name": "ok", "rank": "A", "complexity": 1, "lineno": 1},
            {"name": "mid", "rank": "C", "complexity": 12, "lineno": 5},
            {"name": "bad", "rank": "F", "complexity": 60, "lineno": 9},
        ]
    }
    spawn.procs["radon"] = FakeProc(json.dumps(output))
    findings = await _tools("radon").run_tool("radon", "src")
    assert [(f.severity, f.line, f.category) for f in findings] == [
        ("medium", 5, "complexity"),
        ("critical", 9, "complexity"),
    ]
    assert findings[0].description == "Function 'mid' has complexity grade C (CC=12)"
    assert findings[0].id == "slop-radon-0001"
    assert spawn.calls[-1] == ("radon", "cc", "-j", "src")


async def test_run_tool_parses_vulture_and_mypy_text_output(spawn):
    """Line-oriented tools are parsed with a regex and confidence/level mapped to severity."""
    spawn.procs["vulture"] = FakeProc(
        "a.py:10: unused function 'f' (95% confidence)\nb.py:2: unused import 'x' (75% confidence)\n"
        "c.py:3: unused variable 'y' (60% confidence)\n\nnoise\n"
    )
    findings = await _tools("vulture").run_tool("vulture", "src")
    assert [(f.file, f.line, f.severity) for f in findings] == [
        ("a.py", 10, "high"),
        ("b.py", 2, "medium"),
        ("c.py", 3, "low"),
    ]
    assert findings[0].description == "unused function 'f' (95% confidence)"
    spawn.procs["mypy"] = FakeProc("a.py:4:7: error: Bad type [arg-type]\na.py:5:1: note: See docs\nnot a match\n")
    findings = await _tools("mypy").run_tool("mypy", "src")
    assert [(f.line, f.severity, f.description) for f in findings] == [
        (4, "high", "Bad type [arg-type]"),
        (5, "low", "See docs"),
    ]


async def test_run_tool_parses_bandit_ruff_and_jscpd_json(spawn):
    """JSON tools map their severities and locations."""
    bandit = {
        "results": [
            {"issue_severity": "HIGH", "filename": "a.py", "line_number": 3, "issue_text": "eval", "test_id": "B307"}
        ]
    }
    spawn.procs["bandit"] = FakeProc(json.dumps(bandit))
    (finding,) = await _tools("bandit").run_tool("bandit", "src")
    assert (finding.severity, finding.file, finding.line, finding.description) == ("critical", "a.py", 3, "eval [B307]")
    ruff = [
        {"code": "E501", "message": "long", "filename": "a.py", "location": {"row": 7}, "fix": {"message": "wrap"}},
        {"code": "W291", "message": "space", "filename": "b.py", "location": {"row": 1}},
        {"code": "F401", "message": "unused", "filename": "c.py", "location": {"row": 2}},
        {"code": "I001", "message": "sort", "filename": "d.py", "location": {"row": 3}},
    ]
    spawn.procs["ruff"] = FakeProc(json.dumps(ruff))
    findings = await _tools("ruff").run_tool("ruff", "src")
    assert [f.severity for f in findings] == ["high", "medium", "high", "low"]
    assert (findings[0].line, findings[0].suggestion, findings[1].suggestion) == (7, "wrap", "")
    dup = {
        "duplicates": [
            {"lines": 55, "firstFile": {"name": "a.py", "start": 1}, "secondFile": {"name": "b.py", "start": 9}}
        ]
    }
    spawn.procs["npx"] = FakeProc(json.dumps(dup))
    (finding,) = await _tools("jscpd").run_tool("jscpd", "src")
    assert (finding.severity, finding.file, finding.line) == ("critical", "a.py", 1)
    assert finding.description == "Duplicated code block (55 lines) also in b.py:9"


async def test_run_tool_parses_slop_detectors(spawn):
    """The dedicated slop detectors map their issue lists; karpeslop skips text before the JSON."""
    issues = {
        "issues": [{"category": "placeholder", "severity": "high", "file": "a.py", "line": 4, "description": "TODO"}]
    }
    spawn.procs["slop-detector"] = FakeProc(json.dumps(issues))
    (finding,) = await _tools("slop-detector").run_tool("slop-detector", "src")
    assert (finding.category, finding.severity, finding.tool, finding.description) == (
        "placeholder",
        "high",
        "slop-detector",
        "TODO",
    )
    karpe = {"issues": [{"pattern": "any_type", "severity": "low", "file": "a.ts", "line": 2, "message": "any"}]}
    spawn.procs["npx"] = FakeProc("banner\n" + json.dumps(karpe))
    (finding,) = await _tools("karpeslop").run_tool("karpeslop", "src")
    assert (finding.category, finding.tool, finding.description) == ("any_type", "karpeslop", "any")


@pytest.mark.parametrize("tool", ["radon", "bandit", "ruff", "slop-detector", "karpeslop"])
async def test_run_tool_survives_unparseable_output(spawn, tool):
    """Output that isn't valid JSON yields no findings instead of raising."""
    program = "npx" if tool == "karpeslop" else tool
    spawn.procs[program] = FakeProc("{not json" if tool == "karpeslop" else "not json")
    assert await _tools(tool).run_tool(tool, "src") == []


async def test_run_tool_kills_on_timeout_and_on_errors(spawn):
    """A timeout or a parser crash kills a still-running process and returns no findings."""
    proc = FakeProc(timeout=True)
    spawn.procs["radon"] = proc
    assert await _tools("radon").run_tool("radon", "src") == []
    assert proc.killed is True
    proc = FakeProc("[1, 2]")
    spawn.procs["radon"] = proc
    assert await _tools("radon").run_tool("radon", "src") == []
    proc = FakeProc(returncode=None)
    proc.fail = RuntimeError("pipe closed")
    spawn.procs["radon"] = proc
    assert await _tools("radon").run_tool("radon", "src") == []
    assert proc.killed is True
    spawn.error = OSError("exec")
    assert await _tools("radon").run_tool("radon", "src") == []


async def test_run_all_applicable_combines_available_tools(spawn):
    """Every applicable, available tool runs and the findings are concatenated."""
    spawn.procs["vulture"] = FakeProc("a.py:1: unused import 'x' (90% confidence)")
    spawn.procs["mypy"] = FakeProc("a.py:2:1: error: Bad [x]")
    findings = await _tools("vulture", "mypy", "karpeslop").run_all_applicable("pkg/mod.py")
    assert sorted(f.tool for f in findings) == ["mypy", "vulture"]
    assert await _tools().run_all_applicable("pkg/mod.py") == []
