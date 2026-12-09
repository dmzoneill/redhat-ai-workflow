"""Tests for the notes bot's leave, close and stale-meeting cleanup (notes_lifecycle.py)."""

import asyncio
import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from tool_modules.aa_meet_bot.src import notes_lifecycle as lifecycle
from tool_modules.aa_meet_bot.src.notes_state import NotesBotState

LOG = "tool_modules.aa_meet_bot.src.notes_lifecycle"


def private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)


async def call_private(obj, name, *args, **kwargs):
    """Await a private coroutine method by name (tests only)."""
    return await getattr(obj, name)(*args, **kwargs)


async def time_out(awaitable, timeout):
    """Stand-in for asyncio.wait_for that always times out."""
    del timeout
    awaitable.close()
    raise asyncio.TimeoutError


class FakePipeline:
    """NPU STT pipeline stand-in."""

    def __init__(self, error=None):
        self.error = error
        self.stopped = 0

    async def stop(self):
        """Record the stop, failing when asked to."""
        self.stopped += 1
        if self.error:
            raise self.error

    def was_stopped(self):
        """Whether stop was called."""
        return self.stopped > 0


class FakeController:
    """Browser controller stand-in."""

    def __init__(self, close_error=None, leave_error=None, kill_error=None):
        self.close_error = close_error
        self.leave_error = leave_error
        self.kill_error = kill_error
        self.closed_with = []
        self.left = 0
        self.killed = 0

    async def close(self, restore_browser_audio):
        """Record the close, failing when asked to."""
        self.closed_with.append(restore_browser_audio)
        if self.close_error:
            raise self.close_error

    async def leave_meeting(self):
        """Record the leave, failing when asked to."""
        self.left += 1
        if self.leave_error:
            raise self.leave_error

    async def force_kill(self):
        """Record the kill, failing when asked to."""
        self.killed += 1
        if self.kill_error:
            raise self.kill_error


class FakeDb:
    """Notes database stand-in."""

    def __init__(self, error=None):
        self.error = error
        self.updates = []

    async def update_meeting(self, meeting_id, **updates):
        """Record the update, failing when asked to."""
        self.updates.append((meeting_id, updates))
        if self.error:
            raise self.error

    def completed(self):
        """Whether a meeting was marked completed."""
        return any(update.get("status") == "completed" for _meeting_id, update in self.updates)


class LifecycleBot(lifecycle.NotesLifecycleMixin):
    """The mixin with the pieces NotesBot provides replaced by recorders."""

    def __init__(self, **fields):
        # The fields the mixin reads, in one place.
        self.__dict__.update(
            state=NotesBotState(),
            db=None,
            _controller=None,
            _npu_stt_pipeline=None,
            _video_daemon_active=False,
            _flush_task=None,
            _screenshot_task=None,
            _browser_monitor_task=None,
            _wake_word_check_task=None,
            _participant_poll_task=None,
        )
        self.__dict__.update(fields)
        self.calls = []

    async def _run_orphan_cleanup(self, prefix):
        self.calls.append(("orphans", prefix))
        return {"errors": ["orphan error"] if prefix == "CLEANUP" else []}

    async def _flush_buffer(self):
        self.calls.append("flush")

    async def _stop_video_integration(self):
        self.calls.append("video")


async def forever():
    """Wait until cancelled."""
    await asyncio.Event().wait()


@pytest.fixture(name="bot")
def bot_fixture():
    """A capturing bot with a database, controller and NPU pipeline."""
    instance = LifecycleBot(db=FakeDb(), _controller=FakeController(), _npu_stt_pipeline=FakePipeline())
    instance.state.status = "capturing"
    instance.state.meeting_id = 7
    instance.state.title = "Standup"
    instance.state.joined_at = datetime.now().astimezone() - timedelta(minutes=3)
    return instance


@pytest.fixture(name="no_captures")
def no_captures_fixture():
    """No orphaned audio capture processes."""
    with patch.object(lifecycle.PulseAudioCapture, "kill_all_captures", AsyncMock(return_value=0)) as kill:
        yield kill


# ---------------------------------------------------------------------------
# shared steps
# ---------------------------------------------------------------------------


async def test_stop_npu_stt_without_a_pipeline():
    """Nothing to stop is not an error."""
    assert await call_private(LifecycleBot(), "_stop_npu_stt", "LEAVE") is None


async def test_stop_npu_stt_stops_and_clears_the_pipeline():
    """The pipeline is stopped and the reference dropped."""
    pipeline = FakePipeline()
    bot = LifecycleBot(_npu_stt_pipeline=pipeline)

    assert await call_private(bot, "_stop_npu_stt", "LEAVE") is None
    assert pipeline.stopped == 1
    assert private(bot, "_npu_stt_pipeline") is None


async def test_stop_npu_stt_reports_a_timeout():
    """A hanging stop is reported and the reference still dropped."""
    bot = LifecycleBot(_npu_stt_pipeline=FakePipeline())
    with patch.object(lifecycle.asyncio, "wait_for", time_out):
        assert await call_private(bot, "_stop_npu_stt", "CLEANUP") == "NPU STT timeout"

    assert private(bot, "_npu_stt_pipeline") is None


async def test_stop_npu_stt_reports_an_error():
    """A failing stop is logged and reported."""
    bot = LifecycleBot(_npu_stt_pipeline=FakePipeline(error=OSError("parec gone")))

    assert await call_private(bot, "_stop_npu_stt", "CLEANUP") == "NPU STT error: parec gone"
    assert private(bot, "_npu_stt_pipeline") is None


async def test_stop_npu_stt_lets_programming_errors_through():
    """Only the expected failures are survived."""
    bot = LifecycleBot(_npu_stt_pipeline=FakePipeline(error=ZeroDivisionError("bug")))

    with pytest.raises(ZeroDivisionError):
        await call_private(bot, "_stop_npu_stt", "CLEANUP")
    assert private(bot, "_npu_stt_pipeline") is None


async def test_kill_audio_captures():
    """Killed captures are logged; failures are reported."""
    bot = LifecycleBot()
    with patch.object(lifecycle.PulseAudioCapture, "kill_all_captures", AsyncMock(return_value=2)):
        assert await call_private(bot, "_kill_audio_captures", "LEAVE") is None
    with patch.object(lifecycle.PulseAudioCapture, "kill_all_captures", AsyncMock(side_effect=OSError("no pkill"))):
        assert await call_private(bot, "_kill_audio_captures", "LEAVE") == "Audio capture kill error: no pkill"


async def test_cancel_background_tasks_cancels_and_clears_references():
    """Running tasks are cancelled, finished or missing ones skipped, and the given references cleared."""
    running = asyncio.create_task(forever())
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    bot = LifecycleBot(_flush_task=running, _screenshot_task=finished)

    errors = await call_private(
        bot,
        "_cancel_background_tasks",
        "CLEANUP",
        ("flush_task", "screenshot_task", "browser_monitor_task"),
        ("flush_task",),
    )

    assert errors == []
    assert running.cancelled()
    assert private(bot, "_flush_task") is None
    assert private(bot, "_screenshot_task") is finished  # not in the cleared list


async def test_cancel_background_tasks_reports_a_task_that_fails_while_cancelling():
    """A task that raises on cancellation is reported instead of propagating."""

    async def fails_on_cancel():
        try:
            await forever()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup broke") from None

    task = asyncio.create_task(fails_on_cancel())
    await asyncio.sleep(0)
    bot = LifecycleBot(_flush_task=task)

    errors = await call_private(bot, "_cancel_background_tasks", "CLEANUP", ("flush_task",), ("flush_task",))

    assert errors == ["flush_task cancel error: cleanup broke"]


async def test_cancel_background_tasks_does_not_swallow_a_cancellation_of_its_caller():
    """Cancelling the cleanup itself stays a cancellation, even while it waits for a stubborn task."""
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    bot = LifecycleBot(_flush_task=task)
    cleanup = asyncio.create_task(call_private(bot, "_cancel_background_tasks", "CLOSE", ("flush_task",), ()))
    await asyncio.sleep(0.05)

    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cleanup, timeout=2)

    release.set()
    await task


async def test_stop_video_daemon():
    """The video daemon is only stopped while active; timeouts and errors are reported."""
    idle = LifecycleBot()
    assert await call_private(idle, "_stop_video_daemon", "LEAVE") is None
    assert not idle.calls

    active = LifecycleBot(_video_daemon_active=True)
    assert await call_private(active, "_stop_video_daemon", "LEAVE") is None
    assert active.calls == ["video"]

    with patch.object(lifecycle.asyncio, "wait_for", time_out):
        assert await call_private(active, "_stop_video_daemon", "LEAVE") == "Video daemon timeout"
    with patch.object(active, "_stop_video_integration", AsyncMock(side_effect=RuntimeError("dbus"))):
        assert await call_private(active, "_stop_video_daemon", "LEAVE") == "Video daemon error: dbus"


async def test_flush_remaining_buffer_survives_a_failing_flush(caplog):
    """A failed flush is logged, not raised."""
    bot = LifecycleBot()
    await call_private(bot, "_flush_remaining_buffer", "LEAVE")
    assert bot.calls == ["flush"]

    with (
        patch.object(bot, "_flush_buffer", AsyncMock(side_effect=aiosqlite.Error("locked"))),
        caplog.at_level(logging.WARNING, logger=LOG),
    ):
        await call_private(bot, "_flush_remaining_buffer", "LEAVE")

    assert "Failed to flush buffer" in caplog.text


async def test_mark_meeting_completed(caplog):
    """The meeting record is updated when there is one; a failing update is logged."""
    ended = datetime.now().astimezone()
    without_db = LifecycleBot()
    await call_private(without_db, "_mark_meeting_completed", "LEAVE", ended)

    db = FakeDb()
    bot = LifecycleBot(db=db)
    bot.state.meeting_id = 5
    await call_private(bot, "_mark_meeting_completed", "LEAVE", ended)
    assert db.updates == [(5, {"status": "completed", "actual_end": ended})]

    set_private(bot, "db", FakeDb(error=aiosqlite.Error("disk full")))
    with caplog.at_level(logging.WARNING, logger=LOG):
        await call_private(bot, "_mark_meeting_completed", "LEAVE", ended)
    assert "Failed to update meeting record" in caplog.text


async def test_close_controller_without_a_controller():
    """Nothing to close is not an error."""
    assert await call_private(LifecycleBot(), "_close_controller", "CLOSE", True, True) is None


@pytest.mark.parametrize("restore", [True, False])
async def test_close_controller_passes_the_audio_restore_flag(restore):
    """The controller is closed with the given flag and dropped."""
    controller = FakeController()
    bot = LifecycleBot(_controller=controller)

    assert await call_private(bot, "_close_controller", "CLOSE", restore, True) is None
    assert controller.closed_with == [restore]
    assert private(bot, "_controller") is None


@pytest.mark.parametrize(("force", "kills"), [(True, 1), (False, 0)])
async def test_close_controller_timeout_force_kills_only_when_asked(force, kills):
    """A hanging close is force-killed on request."""
    controller = FakeController()
    bot = LifecycleBot(_controller=controller)
    with patch.object(lifecycle.asyncio, "wait_for", time_out):
        assert await call_private(bot, "_close_controller", "CLOSE", True, force) is None

    assert controller.killed == kills
    assert private(bot, "_controller") is None


async def test_close_controller_survives_a_failing_force_kill():
    """A failing force kill is a best-effort step."""
    bot = LifecycleBot(_controller=FakeController(kill_error=OSError("no such process")))
    with patch.object(lifecycle.asyncio, "wait_for", time_out):
        assert await call_private(bot, "_close_controller", "CLOSE", True, True) is None


async def test_close_controller_reports_an_error():
    """A failing close is reported and the controller still dropped."""
    bot = LifecycleBot(_controller=FakeController(close_error=RuntimeError("page crashed")))

    assert await call_private(bot, "_close_controller", "CLEANUP", True, True) == "Controller close error: page crashed"
    assert private(bot, "_controller") is None


# ---------------------------------------------------------------------------
# stale meeting cleanup
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_captures")
async def test_stale_cleanup_releases_everything_and_resets_the_state(bot, caplog):
    """The stale cleanup stops each resource, records the meeting as completed, resets the state and logs a summary."""
    pipeline = private(bot, "_npu_stt_pipeline")
    controller = private(bot, "_controller")
    db = bot.db
    set_private(bot, "_flush_task", asyncio.create_task(forever()))
    set_private(bot, "_video_daemon_active", True)
    bot.state.title = "Standup"
    bot.state.meet_url = "https://meet.google.com/x"

    with caplog.at_level(logging.INFO, logger=LOG):
        await bot.cleanup_stale_meeting()

    assert pipeline.was_stopped()
    assert controller.closed_with == [True]
    assert db.completed()
    assert db.updates[0][0] == 7
    assert db.updates[0][1]["status"] == "completed"
    assert bot.calls == ["video", "flush", ("orphans", "CLEANUP")]
    assert (bot.state.status, bot.state.meeting_id, bot.state.meet_url, bot.state.title) == ("idle", None, "", "")
    assert private(bot, "_flush_task") is None
    assert private(bot, "_npu_stt_pipeline") is None
    assert private(bot, "_controller") is None
    assert "Completed with 1 errors" in caplog.text  # the orphan cleanup's error
    assert "orphan error" in caplog.text


@pytest.mark.usefixtures("no_captures")
async def test_stale_cleanup_collects_the_errors_of_every_step(bot, caplog):
    """Failures in the steps are all reported in the summary and do not stop the cleanup."""
    set_private(bot, "_npu_stt_pipeline", FakePipeline(error=RuntimeError("stt")))
    set_private(bot, "_controller", FakeController(close_error=RuntimeError("page")))
    set_private(bot, "_video_daemon_active", True)

    with (
        patch.object(bot, "_stop_video_integration", AsyncMock(side_effect=RuntimeError("video"))),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        await call_private(bot, "_cleanup_stale_meeting")

    assert "Completed with 4 errors" in caplog.text
    for message in ("NPU STT error: stt", "Video daemon error: video", "Controller close error: page"):
        assert message in caplog.text
    assert bot.state.status == "idle"


async def test_stale_cleanup_without_errors_logs_success(caplog):
    """A clean cleanup says so."""
    bot = LifecycleBot()
    with (
        patch.object(bot, "_run_orphan_cleanup", AsyncMock(return_value={"errors": []})) as orphans,
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        await call_private(bot, "_finish_stale_cleanup", [])

    assert "Completed with" not in caplog.text
    assert "all resources released" in caplog.text
    orphans.assert_awaited_once_with("CLEANUP")


# ---------------------------------------------------------------------------
# leave
# ---------------------------------------------------------------------------


async def test_leave_meeting_when_not_in_a_meeting():
    """Leaving without a meeting is refused."""
    assert await LifecycleBot().leave_meeting() == {"error": "Not in a meeting"}


@pytest.mark.usefixtures("no_captures")
async def test_leave_meeting_returns_the_summary_and_releases_everything(bot):
    """A normal leave stops the pipeline, leaves through the browser, records the meeting and resets the state."""
    pipeline = private(bot, "_npu_stt_pipeline")
    controller = private(bot, "_controller")
    db = bot.db
    bot.state.captions_captured = 12
    set_private(bot, "_video_daemon_active", True)

    with patch.object(lifecycle, "notify_meeting_left") as notify:
        result = await bot.leave_meeting()

    assert result == {"meeting_id": 7, "title": "Standup", "duration_minutes": 3.0, "captions_captured": 12}
    notify.assert_called_once_with("Standup", 3.0, 12)
    assert pipeline.stopped == 1
    assert controller.left == 1
    assert controller.closed_with == [False]
    assert db.updates[0][1]["status"] == "completed"
    assert bot.calls == ["video", "flush", ("orphans", "POST-LEAVE")]
    assert bot.state.status == "idle"
    assert bot.state.meeting_id is None
    assert private(bot, "_controller") is None


@pytest.mark.usefixtures("no_captures")
async def test_leave_meeting_survives_failing_steps(bot):
    """Every step of a leave is best effort; the summary is still returned."""
    set_private(bot, "_npu_stt_pipeline", FakePipeline(error=OSError("stt")))
    set_private(bot, "_controller", FakeController(leave_error=RuntimeError("no button"), close_error=OSError("gone")))
    set_private(bot, "db", FakeDb(error=aiosqlite.Error("locked")))

    with patch.object(lifecycle, "notify_meeting_left", side_effect=RuntimeError("no dbus")):
        result = await bot.leave_meeting()

    assert result["meeting_id"] == 7
    assert bot.state.status == "idle"


@pytest.mark.usefixtures("no_captures")
async def test_leave_meeting_times_out_slow_browser_steps(bot):
    """A hanging browser does not hang the leave."""
    with (
        patch.object(lifecycle, "notify_meeting_left"),
        patch.object(lifecycle.asyncio, "wait_for", time_out),
    ):
        result = await bot.leave_meeting()

    assert result["meeting_id"] == 7


@pytest.mark.usefixtures("no_captures")
async def test_leave_meeting_without_database_or_join_time_reports_zero_minutes(bot):
    """Without a database there is no duration and no record to update."""
    set_private(bot, "db", None)
    set_private(bot, "_controller", None)

    with patch.object(lifecycle, "notify_meeting_left"):
        result = await bot.leave_meeting()

    assert result["duration_minutes"] == 0


# ---------------------------------------------------------------------------
# close
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_captures")
async def test_close_while_idle_releases_the_resources():
    """Closing an idle bot stops the pipeline, cancels tasks, closes the controller and runs the orphan sweep."""
    pipeline = FakePipeline()
    controller = FakeController()
    task = asyncio.create_task(forever())
    bot = LifecycleBot(_npu_stt_pipeline=pipeline, _controller=controller, _flush_task=task)

    await bot.close()

    assert pipeline.stopped == 1
    assert controller.closed_with == [True]
    assert task.cancelled()
    assert bot.calls == [("orphans", "SHUTDOWN")]
    assert private(bot, "_flush_task") is None


@pytest.mark.usefixtures("no_captures")
async def test_close_keeps_the_references_it_does_not_own():
    """Close only clears the flush and screenshot task references."""
    monitor = asyncio.create_task(forever())
    bot = LifecycleBot(_browser_monitor_task=monitor)

    await bot.close()

    assert monitor.cancelled()
    assert private(bot, "_browser_monitor_task") is monitor


@pytest.mark.usefixtures("no_captures")
async def test_close_leaves_an_active_meeting_first(bot):
    """An active meeting is left before the controller is closed."""
    with patch.object(lifecycle, "notify_meeting_left"):
        await bot.close()

    assert bot.state.status == "idle"
    assert ("orphans", "POST-LEAVE") in bot.calls
    assert bot.calls[-1] == ("orphans", "SHUTDOWN")


@pytest.mark.usefixtures("no_captures")
async def test_close_falls_back_to_the_stale_cleanup_when_leaving_times_out_or_fails(bot):
    """A leave that hangs or fails is followed by the stale-meeting cleanup."""
    cleaned = []

    async def record_cleanup():
        cleaned.append("cleaned")

    with (
        patch.object(bot, "_cleanup_stale_meeting", record_cleanup),
        patch.object(bot, "leave_meeting", AsyncMock(side_effect=RuntimeError("broken"))),
    ):
        await call_private(bot, "_close_meeting_and_browser")
    assert cleaned == ["cleaned"]

    with (
        patch.object(bot, "_cleanup_stale_meeting", record_cleanup),
        patch.object(lifecycle.asyncio, "wait_for", time_out),
    ):
        await call_private(bot, "_close_meeting_and_browser")
    assert cleaned == ["cleaned", "cleaned"]
