"""Tests for the shared availability helpers (services/base/availability.py)."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from services.base import ai_router as availability
from services.base.ai_router import AvailabilityChecker, probe_command, utcnow


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set a private attribute by name (tests only)."""
    setattr(obj, name, value)


def _proc(returncode=0, hang=False):
    """Subprocess stand-in whose communicate() finishes immediately, or never."""

    async def communicate():
        if hang:
            await asyncio.sleep(10)
        return b"", b""

    return SimpleNamespace(returncode=returncode, communicate=communicate)


def _patch_exec(monkeypatch, result):
    async def fake_exec(*_cmd, **_kwargs):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(availability.asyncio, "create_subprocess_exec", fake_exec)


def test_utcnow_is_timezone_aware():
    """The clock returns UTC-aware datetimes."""
    assert utcnow().utcoffset() == timedelta(0)


async def test_probe_command_reports_success_failure_timeout_and_errors(monkeypatch):
    """Only exit status 0 counts as available; timeouts and spawn errors mean unavailable."""
    _patch_exec(monkeypatch, _proc(0))
    assert await probe_command("x", ["x", "--version"], timeout=1) == ("x", True)
    _patch_exec(monkeypatch, _proc(2))
    assert await probe_command("x", ["x"], timeout=1) == ("x", False)
    _patch_exec(monkeypatch, _proc(hang=True))
    assert await probe_command("x", ["x"], timeout=0.01) == ("x", False)
    _patch_exec(monkeypatch, FileNotFoundError("nope"))
    assert await probe_command("x", ["x"], timeout=1) == ("x", False)


class _Checker(AvailabilityChecker):
    """Checker whose names are 'up' (available) and 'down'."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def names_to_check(self):
        """Return the two names."""
        return ["up", "down"]

    async def check_one(self, name):
        """Count the call and report availability."""
        self.calls += 1
        return name, name == "up"


async def test_check_availability_caches_until_expiry_or_refresh():
    """Results are cached for the TTL; a forced refresh or an expired cache re-runs the checks."""
    checker = _Checker()
    assert await checker.check_availability() == {"up": True, "down": False}
    assert await checker.check_availability() == {"up": True, "down": False}
    assert checker.calls == 2
    await checker.check_availability(force_refresh=True)
    assert checker.calls == 4
    _set_private(checker, "_cache_time", _private(checker, "_cache_time") - timedelta(seconds=301))
    await checker.check_availability()
    assert checker.calls == 6


async def test_the_base_class_requires_subclasses_to_implement_the_checks():
    """The base class defines no names or checks of its own."""
    base = AvailabilityChecker()
    with pytest.raises(NotImplementedError):
        await base.check_availability()
    with pytest.raises(NotImplementedError):
        await base.check_one("x")
