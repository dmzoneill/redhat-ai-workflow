"""Tests for the reusable daemon mixins (services/base/mixins.py)."""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from services.base import mixins
from services.base.mixins import (
    FileWatcherMixin,
    HealthCheckMixin,
    PeriodicWriterMixin,
    WatchConfig,
    dbus_handler,
)


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


class Handlers:
    """Holder for decorated D-Bus handlers."""

    @dbus_handler(result_key="skills", error_message="Failed to list skills")
    async def listing(self, items):
        """Return the given items under the ``skills`` key."""
        return items

    @dbus_handler(result_key="items")
    async def failing(self, error):
        """Raise the given error."""
        raise error

    @dbus_handler()
    async def merged(self, value):
        """Return a dict that is merged, or a plain value that is wrapped."""
        return value


def _accept_all(change, path):
    """Stand-in for watchfiles.DefaultFilter(): include every change."""
    del change, path
    return True


def fake_watchfiles(batches, error=None):
    """Stand-in for the watchfiles module with scripted change batches."""
    filters = []

    async def awatch(directory, watch_filter=None):
        """Yield the scripted batches, then fail or wait until cancelled."""
        del directory
        filters.append(watch_filter)
        for batch in batches:
            yield batch
        if error:
            raise error
        await asyncio.Event().wait()

    return SimpleNamespace(awatch=awatch, DefaultFilter=lambda: _accept_all, filters=filters)


# ---------------------------------------------------------------- dbus_handler


async def test_dbus_handler_wraps_results():
    """Results are wrapped under the key, merged when a dict, or put under ``result``."""
    handlers = Handlers()
    assert await handlers.listing(["a"]) == {"success": True, "skills": ["a"]}
    assert await handlers.merged({"x": 1}) == {"success": True, "x": 1}
    assert await handlers.merged(5) == {"success": True, "result": 5}


async def test_dbus_handler_reports_recoverable_errors():
    """A recoverable failure becomes an error response with an empty default for the key."""
    handlers = Handlers()
    assert await handlers.failing(ValueError("bad")) == {"success": False, "error": "bad", "items": []}
    assert (await handlers.failing(sqlite3.OperationalError("locked")))["success"] is False


async def test_dbus_handler_does_not_swallow_cancellation():
    """Cancelling a handler is not turned into an error response."""
    with pytest.raises(asyncio.CancelledError):
        await Handlers().failing(asyncio.CancelledError())


# ---------------------------------------------------------------- filter


def test_strict_filter_excludes_noise(monkeypatch):
    """Noise directories, compiled/swap files and editor backups are excluded; others pass."""
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: None)
    strict = _private(mixins, "_StrictPythonFilter")()
    assert strict("modified", "/repo/pkg/mod.py") is True
    for path in ("/repo/__pycache__/mod.py", "/repo/mod.pyc", "/repo/.mod.swp", "/repo/notes.txt~", "/r/.git/HEAD"):
        assert strict("modified", path) is False
        assert strict.is_noise(path) is True


def test_strict_filter_delegates_to_default_filter(monkeypatch):
    """With watchfiles installed the default filter has the last word on non-noise paths."""
    inner = mock.MagicMock(return_value=False)
    monkeypatch.setattr(
        mixins, "_load_watchfiles", lambda: SimpleNamespace(DefaultFilter=mock.MagicMock(return_value=inner))
    )
    strict = _private(mixins, "_StrictPythonFilter")()
    assert strict("added", "/repo/a.py") is False
    inner.assert_called_once_with("added", "/repo/a.py")


# ---------------------------------------------------------------- FileWatcherMixin


class Watcher(FileWatcherMixin):
    """Minimal host for FileWatcherMixin."""


def test_load_watchfiles_returns_none_when_missing(monkeypatch):
    """A missing watchfiles package is reported as None."""
    monkeypatch.setattr(mixins.importlib, "import_module", mock.MagicMock(side_effect=ImportError("nope")))
    assert _private(mixins, "_load_watchfiles")() is None


async def test_watcher_debounces_and_flushes(monkeypatch):
    """A batch of changes fires the callback once after the quiet period."""
    fake = fake_watchfiles([{("added", "a.py")}, {("modified", "b.py")}])
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake)
    got = []
    watcher = Watcher()
    watcher.add_watch(Path("."), got.append, debounce_seconds=0.05)
    await watcher.start_watchers()
    await asyncio.sleep(0.3)
    assert got == [{("added", "a.py"), ("modified", "b.py")}]
    assert type(fake.filters[0]).__name__ == "_StrictPythonFilter"
    await watcher.stop_watchers()
    assert not _private(watcher, "_file_watchers")


async def test_watcher_supports_async_callbacks_and_custom_filters(monkeypatch):
    """Async callbacks are awaited and an explicit filter replaces the default one."""
    fake = fake_watchfiles([{("added", "a.py")}])
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake)
    got = []

    async def callback(changes):
        got.append(changes)

    custom = object()
    watcher = Watcher()
    watcher.add_watch(Path("."), callback, debounce_seconds=0.01, watch_filter=custom)
    await watcher.start_watchers()
    await asyncio.sleep(0.2)
    assert got == [{("added", "a.py")}]
    assert fake.filters == [custom]
    await watcher.stop_watchers()


async def test_watcher_flushes_when_pending_cap_is_reached(monkeypatch):
    """Too many pending changes flush immediately, without waiting for the quiet period."""
    fake = fake_watchfiles([{("added", "a"), ("added", "b")}])
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake)
    got = []
    config = WatchConfig(Path("."), got.append, debounce_seconds=60, max_pending=2)
    task = asyncio.create_task(_private(FileWatcherMixin, "_watch_directory")(config))
    await asyncio.sleep(0.1)
    assert len(got) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_watcher_flushes_when_debounce_is_starved(monkeypatch):
    """Changes that keep arriving are flushed once the maximum debounce time has passed."""
    fake = fake_watchfiles([{("added", "a")}, {("added", "b")}])
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake)
    times = iter([100.0, 200.0])
    monkeypatch.setattr(mixins, "time", SimpleNamespace(monotonic=lambda: next(times)))
    got = []
    config = WatchConfig(Path("."), got.append, debounce_seconds=60, max_debounce_seconds=30)
    task = asyncio.create_task(_private(FileWatcherMixin, "_watch_directory")(config))
    await asyncio.sleep(0.1)
    assert got == [{("added", "a"), ("added", "b")}]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_watcher_survives_callback_and_watch_errors(monkeypatch):
    """A failing callback or watch stream is logged, not raised."""
    fake = fake_watchfiles([{("added", "a")}], error=OSError("inotify"))
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake)
    config = WatchConfig(Path("."), mock.MagicMock(side_effect=RuntimeError("cb")), debounce_seconds=0.01)
    await _private(FileWatcherMixin, "_watch_directory")(config)


async def test_watcher_without_watchfiles_does_nothing(monkeypatch):
    """Without watchfiles the watcher returns immediately."""
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: None)
    await _private(FileWatcherMixin, "_watch_directory")(WatchConfig(Path("."), print))


async def test_start_watchers_skips_missing_directories(monkeypatch, tmp_path):
    """Only directories that exist get a watcher task."""
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake_watchfiles([]))
    watcher = Watcher()
    watcher.add_watch(tmp_path / "missing", print)
    watcher.add_watch(tmp_path, print)
    await watcher.start_watchers()
    assert len(_private(watcher, "_file_watchers")) == 1
    await watcher.stop_watchers()


async def test_stop_watchers_propagates_cancellation_of_the_caller(monkeypatch):
    """Cancelling the task that stops the watchers cancels it instead of being swallowed."""
    monkeypatch.setattr(mixins, "_load_watchfiles", lambda: fake_watchfiles([]))
    watcher = Watcher()
    stubborn = asyncio.create_task(asyncio.sleep(10))
    _private(watcher, "_file_watchers").append(stubborn)
    stopper = asyncio.create_task(watcher.stop_watchers())
    await asyncio.sleep(0)
    stopper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopper


# ---------------------------------------------------------------- PeriodicWriterMixin


class Writer(PeriodicWriterMixin):
    """Host that records writes."""

    state_write_interval = 0.02

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.writes = 0
        self.fail = False

    def write_state(self):
        """Count a write, or fail when asked to."""
        self.writes += 1
        if self.fail:
            raise OSError("disk full")


def test_periodic_writer_requires_write_state():
    """The base write_state must be overridden."""
    with pytest.raises(NotImplementedError):
        PeriodicWriterMixin().write_state()


async def test_state_writer_writes_periodically_and_finally():
    """The writer writes on every interval and once more when stopped."""
    writer = Writer()
    await writer.start_state_writer()
    await asyncio.sleep(0.1)
    before_stop = writer.writes
    assert before_stop >= 2
    await writer.stop_state_writer()
    assert writer.writes == before_stop + 1
    assert _private(writer, "_state_writer_task") is None


async def test_state_writer_survives_write_errors_and_final_write_errors():
    """Write failures are logged; the loop keeps going and stop still returns."""
    writer = Writer()
    writer.fail = True
    await writer.start_state_writer()
    await asyncio.sleep(0.1)
    assert writer.writes >= 2
    await writer.stop_state_writer()


async def test_state_writer_stops_on_shutdown_event():
    """A set shutdown event ends the loop without another write."""
    writer = Writer()
    shutdown = asyncio.Event()
    writer.__dict__["_shutdown_event"] = shutdown
    task = asyncio.create_task(_private(writer, "_state_writer_loop")())
    await asyncio.sleep(0.01)
    shutdown.set()
    await asyncio.wait_for(task, timeout=1)
    assert writer.writes == 0


async def test_state_writer_loop_propagates_cancellation():
    """Cancelling the loop cancels the task rather than ending it quietly."""
    writer = Writer()
    task = asyncio.create_task(_private(writer, "_state_writer_loop")())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


# ---------------------------------------------------------------- HealthCheckMixin


class Healthy(HealthCheckMixin):
    """Host with a running flag and one extra check."""

    name = "demo"
    is_running = True

    def get_health_checks(self):
        """Report one passing and one failing check."""
        return {"cache": True, "db": self.fail}

    fail = True


async def test_health_check_envelope():
    """The envelope combines the running flag with the service checks."""
    health = Healthy()
    result = await health.health_check()
    assert result["healthy"] is True
    assert result["message"] == "Demo daemon is healthy"
    assert result["checks"] == {"running": True, "cache": True, "db": True}
    health.fail = False
    assert (await health.health_check())["message"] == "Demo daemon has issues"
    assert _private(health, "_last_health_check") > 0
    assert not HealthCheckMixin().get_health_checks()
