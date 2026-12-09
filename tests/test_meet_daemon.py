"""Tests for the meet daemon (services/meet/daemon.py)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.base.daemon import BaseDaemon
from services.meet import daemon as meet
from services.meet.daemon import MeetDaemon
from tool_modules.aa_meet_bot.src.notes_lifecycle import NotesLifecycleMixin


def _private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def _set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


async def _call_private(obj, name, *args, **kwargs):
    """Await a private coroutine method by name (tests only)."""
    return await getattr(obj, name)(*args, **kwargs)


def _future_iso(seconds):
    """ISO timestamp (UTC) the given number of seconds from now."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class FakeController:
    """Browser controller stand-in."""

    def __init__(self, closed=False, fail=False):
        self.closed = closed
        self.fail = fail
        self.muted = False

    def _maybe_fail(self):
        if self.fail:
            raise RuntimeError("controller broke")

    def mute_audio(self):
        """Mute."""
        self._maybe_fail()
        self.muted = True
        return True

    def unmute_audio(self):
        """Unmute."""
        self._maybe_fail()
        self.muted = False
        return True

    def is_audio_muted(self):
        """Report mute state."""
        self._maybe_fail()
        return self.muted

    def is_browser_closed(self):
        """Report whether the browser went away."""
        return self.closed


class FakeBot:
    """NotesBot stand-in exposing the public controller and cleanup API."""

    def __init__(self, controller=None):
        self.controller = controller
        self.cleanups = 0
        self.db = None

    async def cleanup_stale_meeting(self):
        """Record a cleanup."""
        self.cleanups += 1

    def has_controller(self):
        """Report whether a browser controller is attached."""
        return self.controller is not None


class FakeScheduler:
    """MeetingScheduler stand-in."""

    CALENDARS = (SimpleNamespace(calendar_id="cal@x", name="Work", enabled=True),)

    def __init__(self, bot=None, status=None):
        self.notes_bot = bot
        self.status = status if status is not None else {}
        self.polls = 0
        self.joins = []
        self.join_error = None
        self.join_gate = None
        self.status_error = None

    async def poll_calendars(self):
        """Record a poll."""
        self.polls += 1

    async def get_status(self):
        """Return the canned status."""
        if self.status_error:
            raise self.status_error
        return self.status

    async def list_calendars(self):
        """Return the canned calendars."""
        return list(self.CALENDARS)

    async def join_meeting_url(self, meet_url, title, mode, video_enabled=False):
        """Record a join, optionally waiting on a gate or failing."""
        if self.join_gate:
            await self.join_gate.wait()
        if self.join_error:
            raise self.join_error
        self.joins.append((meet_url, title, mode, video_enabled))
        return True

    async def start(self):
        """Start the scheduler."""

    async def stop(self):
        """Stop the scheduler."""


@pytest.fixture(name="daemon")
def daemon_fixture(tmp_path, monkeypatch):
    """A MeetDaemon wired to a fake scheduler and a temp state file."""
    monkeypatch.setattr(meet, "MEET_STATE_FILE", tmp_path / "state" / "meet_state.json")
    instance = MeetDaemon()
    _set_private(instance, "_scheduler", FakeScheduler())
    return instance


def _scheduler(daemon) -> FakeScheduler:
    return _private(daemon, "_scheduler")


# ---------------------------------------------------------------- background join (S7502)


async def test_join_returns_immediately_and_keeps_task_reference(daemon):
    """Join returns immediately and keeps task reference."""
    sched = _scheduler(daemon)
    sched.join_gate = asyncio.Event()

    result = await _call_private(daemon, "_handle_join_meeting", "https://meet.google.com/abc", title="T", mode="notes")
    assert result["status"] == "joining"
    tasks = _private(daemon, "_join_tasks")
    assert len(tasks) == 1  # strong reference held while the join runs

    sched.join_gate.set()
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not tasks  # discarded when done
    assert sched.joins == [("https://meet.google.com/abc", "T", "notes", False)]


async def test_join_failure_is_logged_not_raised(daemon, caplog):
    """Join failure is logged not raised."""
    sched = _scheduler(daemon)
    sched.join_error = RuntimeError("no browser")

    await _call_private(daemon, "_handle_join_meeting", "https://meet.google.com/abc")
    await asyncio.gather(*_private(daemon, "_join_tasks"))

    assert "join_meeting failed - no browser" in caplog.text


async def test_join_without_scheduler(daemon):
    """Join without scheduler."""
    _set_private(daemon, "_scheduler", None)
    result = await _call_private(daemon, "_handle_join_meeting", "https://meet.google.com/abc")
    assert result == {"success": False, "error": "Scheduler not running"}


# ---------------------------------------------------------------- state writer (S7497 / S7493)


async def test_state_writer_loop_propagates_cancellation(daemon):
    """State writer loop propagates cancellation."""
    task = asyncio.create_task(_call_private(daemon, "_state_writer_loop"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_state_writer_loop_survives_write_errors(daemon, monkeypatch):
    """State writer loop survives write errors."""
    calls = []

    async def failing_write():
        calls.append(1)
        raise OSError("disk full")

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        _private(daemon, "_shutdown_event").set()

    monkeypatch.setattr(daemon, "_write_state", failing_write)
    monkeypatch.setattr(meet.asyncio, "sleep", fake_sleep)
    await _call_private(daemon, "_state_writer_loop")
    assert calls == [1]
    assert sleeps == [10]


async def test_write_state_writes_json_atomically(daemon, tmp_path):
    """Write state writes json atomically."""
    _scheduler(daemon).status = {"upcoming_meetings": [], "current_meetings": [], "last_poll": "now"}

    await _call_private(daemon, "_write_state")

    state_dir = tmp_path / "state"
    written = json.loads((state_dir / "meet_state.json").read_text())
    assert written["monitoredCalendars"] == [{"id": "cal@x", "name": "Work", "enabled": True}]
    assert written["lastPoll"] == "now"
    assert "updated_at" in written
    assert [p.name for p in state_dir.iterdir()] == ["meet_state.json"]  # temp file gone


async def test_write_state_runs_file_io_in_a_thread(daemon, monkeypatch):
    """Write state runs file io in a thread."""
    seen = []

    async def fake_to_thread(func, *args):
        seen.append(func)
        return func(*args)

    monkeypatch.setattr(meet.asyncio, "to_thread", fake_to_thread)
    await _call_private(daemon, "_write_state")
    assert seen == [_private(daemon, "_write_state_file")]


def test_write_state_file_cleans_up_on_failure(tmp_path, monkeypatch):
    """Write state file cleans up on failure."""
    monkeypatch.setattr(meet, "MEET_STATE_FILE", tmp_path / "meet_state.json")

    def boom(*_args, **_kwargs):
        raise ValueError("circular")

    monkeypatch.setattr(meet.json, "dump", boom)
    with pytest.raises(ValueError, match="circular"):
        _private(MeetDaemon, "_write_state_file")({"a": 1})
    assert not list(tmp_path.iterdir())


async def test_write_state_swallows_scheduler_errors(daemon, tmp_path):
    """Write state swallows scheduler errors."""
    _scheduler(daemon).status_error = RuntimeError("scheduler down")
    await _call_private(daemon, "_write_state")
    assert not (tmp_path / "state").exists()


async def test_write_state_without_scheduler_is_noop(daemon, tmp_path):
    """Write state without scheduler is noop."""
    _set_private(daemon, "_scheduler", None)
    await _call_private(daemon, "_write_state")
    assert not (tmp_path / "state").exists()


# ---------------------------------------------------------------- shutdown (S7497)


@pytest.fixture(name="quiet_shutdown")
def quiet_shutdown_fixture(daemon, monkeypatch):
    """Shutdown with the base-class teardown stubbed out."""

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(BaseDaemon, "shutdown", noop)
    monkeypatch.setattr(daemon, "stop_sleep_monitor", noop)
    return daemon


async def test_shutdown_cancels_state_writer_and_stops_scheduler(quiet_shutdown):
    """Shutdown cancels state writer and stops scheduler."""
    daemon = quiet_shutdown
    writer = asyncio.create_task(asyncio.sleep(60))
    _set_private(daemon, "_state_writer_task", writer)
    daemon.is_running = True

    await daemon.shutdown()

    assert writer.cancelled()
    assert daemon.is_running is False


async def test_shutdown_does_not_swallow_cancellation_of_the_caller(quiet_shutdown):
    """Shutdown does not swallow cancellation of the caller."""
    daemon = quiet_shutdown

    async def stubborn():
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)
                return

    writer = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    _set_private(daemon, "_state_writer_task", writer)

    shutting_down = asyncio.create_task(daemon.shutdown())
    await asyncio.sleep(0.05)
    shutting_down.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shutting_down


# ---------------------------------------------------------------- audio handlers (public controller API)


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        ("_handle_mute_audio", {"success": False, "error": "No active meeting"}),
        ("_handle_unmute_audio", {"success": False, "error": "No active meeting"}),
        ("_handle_get_audio_state", {"muted": True, "has_meeting": False}),
    ],
)
async def test_audio_handlers_without_meeting(daemon, handler, expected):
    """Audio handlers without meeting."""
    assert await _call_private(daemon, handler, "s1") == expected


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        ("_handle_mute_audio", {"success": False, "error": "No browser controller"}),
        ("_handle_unmute_audio", {"success": False, "error": "No browser controller"}),
        ("_handle_get_audio_state", {"muted": True, "has_meeting": False}),
    ],
)
async def test_audio_handlers_without_controller(daemon, handler, expected):
    """Audio handlers without controller."""
    _scheduler(daemon).notes_bot = FakeBot(controller=None)
    assert await _call_private(daemon, handler) == expected


async def test_audio_mute_unmute_and_state(daemon):
    """Audio mute unmute and state."""
    controller = FakeController()
    _scheduler(daemon).notes_bot = FakeBot(controller)

    assert await _call_private(daemon, "_handle_mute_audio") == {"success": True, "muted": True}
    assert await _call_private(daemon, "_handle_get_audio_state") == {"muted": True, "has_meeting": True}
    assert await _call_private(daemon, "_handle_unmute_audio") == {"success": True, "muted": False}
    assert await _call_private(daemon, "_handle_get_audio_state") == {"muted": False, "has_meeting": True}


async def test_audio_handlers_report_controller_errors(daemon):
    """Audio handlers report controller errors."""
    _scheduler(daemon).notes_bot = FakeBot(FakeController(fail=True))

    assert (await _call_private(daemon, "_handle_mute_audio"))["error"] == "controller broke"
    assert (await _call_private(daemon, "_handle_unmute_audio"))["error"] == "controller broke"
    state = await _call_private(daemon, "_handle_get_audio_state")
    assert state == {"muted": True, "has_meeting": True, "error": "controller broke"}


# ---------------------------------------------------------------- wake handling (public scheduler / bot API)


async def test_wake_repolls_and_cleans_up_stale_meeting(daemon):
    """Wake repolls and cleans up stale meeting."""
    bot = FakeBot(FakeController(closed=True))
    sched = _scheduler(daemon)
    sched.notes_bot = bot
    sched.status = {"upcoming_count": 2}

    await daemon.on_system_wake()

    assert sched.polls == 1
    assert bot.cleanups == 1


async def test_wake_keeps_live_meeting(daemon):
    """Wake keeps live meeting."""
    bot = FakeBot(FakeController(closed=False))
    _scheduler(daemon).notes_bot = bot

    await daemon.on_system_wake()

    assert bot.cleanups == 0


async def test_wake_survives_scheduler_errors(daemon):
    """Wake survives scheduler errors."""
    _scheduler(daemon).status_error = RuntimeError("api down")
    await daemon.on_system_wake()  # must not raise


# ---------------------------------------------------------------- state building / health


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(-5, "Starting now"), (30, "30s"), (600, "10m"), (7260, "2h 1m"), (90000, "1d 1h")],
)
def test_countdown_formats(daemon, seconds, expected):
    """Countdown formats."""
    state = {"upcomingMeetings": [{"status": "scheduled", "startTime": _future_iso(seconds + 1)}]}
    _private(daemon, "_add_countdown")(state)
    assert state["countdown"] == expected
    assert state["countdownSeconds"] >= 0
    assert state["nextMeeting"] is state["upcomingMeetings"][0]


def test_countdown_with_naive_start_time(daemon):
    """Countdown with naive start time."""
    start = (_private(meet, "_local_now")() + timedelta(minutes=5, seconds=2)).isoformat()
    state = {"upcomingMeetings": [{"status": "approved", "startTime": start}]}
    _private(daemon, "_add_countdown")(state)
    assert state["countdown"] == "5m"


def test_countdown_ignores_bad_or_missing_times(daemon):
    """Countdown ignores bad or missing times."""
    bad = {"upcomingMeetings": [{"status": "scheduled", "startTime": "not-a-date"}]}
    _private(daemon, "_add_countdown")(bad)
    assert "countdown" not in bad

    missing = {"upcomingMeetings": [{"status": "scheduled"}]}
    _private(daemon, "_add_countdown")(missing)
    assert "countdown" not in missing

    skipped = {"upcomingMeetings": [{"status": "skipped", "startTime": _future_iso(60)}]}
    _private(daemon, "_add_countdown")(skipped)
    assert "nextMeeting" not in skipped


def test_local_now_is_naive_local_time():
    """Local now is naive local time."""
    now = _private(meet, "_local_now")()
    assert now.tzinfo is None
    assert abs((now - datetime.now().astimezone().replace(tzinfo=None)).total_seconds()) < 5


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2030-01-01T10:00:00Z", "2030-01-01T10:45:00Z", 45.0),
        (None, "2030-01-01T10:45:00Z", 0.0),
        ("2030-01-01T10:00:00Z", "", 0.0),
        ("garbage", "2030-01-01T10:45:00Z", 0.0),
    ],
)
def test_calculate_duration(daemon, start, end, expected):
    """Calculate duration."""
    assert _private(daemon, "_calculate_duration")(start, end) == expected


async def test_get_state_handler(daemon):
    """Get state handler."""
    daemon.is_running = True
    result = await _call_private(daemon, "_handle_get_state", extra="ignored")
    assert result["success"] is True
    assert result["state"]["monitoredCalendars"][0]["id"] == "cal@x"

    _scheduler(daemon).status_error = RuntimeError("down")
    failed = await _call_private(daemon, "_handle_get_state")
    assert failed == {"success": False, "error": "down"}

    _set_private(daemon, "_scheduler", None)
    assert (await _call_private(daemon, "_handle_get_state"))["success"] is False


async def test_health_check_variants(daemon):
    """Health check variants."""
    sched = _scheduler(daemon)
    daemon.is_running = True

    sched.status = {"last_poll": _future_iso(-10), "errors": []}
    healthy = await daemon.health_check()
    assert healthy["healthy"] is True
    assert healthy["checks"]["recent_poll"] is True

    sched.status = {"last_poll": _future_iso(-3600), "errors": ["e"] * 10}
    stale = await daemon.health_check()
    assert stale["checks"]["recent_poll"] is False
    assert stale["checks"]["no_excessive_errors"] is False

    sched.status = {"last_poll": "garbage"}
    assert (await daemon.health_check())["checks"]["recent_poll"] is False

    sched.status = {"last_poll": (_private(meet, "_local_now")() - timedelta(seconds=5)).isoformat()}
    assert (await daemon.health_check())["checks"]["recent_poll"] is True

    sched.status_error = OSError("net")
    errored = await daemon.health_check()
    assert errored["checks"]["scheduler_polling"] is False
    assert errored["healthy"] is True

    _set_private(daemon, "_scheduler", None)
    none = await daemon.health_check()
    assert none["healthy"] is False
    assert "scheduler_initialized" in none["message"]


async def test_stats_and_status(daemon):
    """Stats and status."""
    sched = _scheduler(daemon)
    sched.status = {"upcoming_count": 3, "current_meeting": "m", "upcoming_meetings": [1], "errors": ["e"]}

    stats = await daemon.get_service_stats()
    assert stats["upcoming_count"] == 3
    assert stats["current_meeting"] == "m"
    assert stats["meetings_joined"] == 0

    status = await daemon.get_service_status()
    assert status["upcoming_meetings"] == [1]
    assert status["errors"] == ["e"]


# ---------------------------------------------------------------- startup and CLI listing


async def test_startup_initialises_scheduler(daemon, monkeypatch, capsys):
    """Startup initialises scheduler."""
    fake = FakeScheduler(status={"upcoming_count": 0})

    async def fake_init():
        return fake

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(BaseDaemon, "startup", noop)
    monkeypatch.setattr(meet, "init_scheduler", fake_init)
    monkeypatch.setattr(daemon, "start_sleep_monitor", noop, raising=False)
    monkeypatch.setattr(daemon, "start_state_writer", noop, raising=False)
    _set_private(daemon, "_scheduler", None)

    try:
        await daemon.startup()
    finally:
        task = _private(daemon, "_state_writer_task")
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert _scheduler(daemon) is fake
    assert "Meeting scheduler initialized" in capsys.readouterr().out


async def test_startup_reraises_initialisation_failure(daemon, monkeypatch):
    """Startup reraises initialisation failure."""

    async def failing_init():
        raise RuntimeError("no google")

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(BaseDaemon, "startup", noop)
    monkeypatch.setattr(meet, "init_scheduler", failing_init)
    with pytest.raises(RuntimeError, match="no google"):
        await daemon.startup()


async def test_list_meetings_prints_upcoming(monkeypatch, capsys):
    """List meetings prints upcoming."""
    sched = FakeScheduler(
        status={
            "upcoming_meetings": [
                {"title": "Standup", "start": "9", "end": "10", "status": "scheduled", "bot_mode": "notes"}
            ]
        }
    )

    async def fake_init():
        return sched

    monkeypatch.setattr(meet, "init_scheduler", fake_init)
    await meet.list_meetings()

    out = capsys.readouterr().out
    assert "Standup" in out
    assert sched.polls == 1


async def test_list_meetings_reports_errors(monkeypatch, capsys):
    """List meetings reports errors."""

    async def failing_init():
        raise OSError("offline")

    monkeypatch.setattr(meet, "init_scheduler", failing_init)
    await meet.list_meetings()
    assert "Error: offline" in capsys.readouterr().out


async def test_notes_lifecycle_public_cleanup_delegates():
    """The public cleanup entry point runs the bot's stale-meeting cleanup."""
    calls = []

    class Probe(NotesLifecycleMixin):
        """Mixin with the underlying cleanup replaced."""

        async def _cleanup_stale_meeting(self):
            calls.append("cleaned")

    await Probe().cleanup_stale_meeting()
    assert calls == ["cleaned"]
