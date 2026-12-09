"""Meeting leave, close, and stale-session cleanup for NotesBot."""

import asyncio
import logging
from datetime import datetime

import aiosqlite

from tool_modules.aa_meet_bot.src.audio_capture import PulseAudioCapture
from tool_modules.aa_meet_bot.src.browser_errors import BROWSER_ERRORS
from tool_modules.aa_meet_bot.src.dynamic_fields import DynamicFields
from tool_modules.aa_meet_bot.src.notes_state import NotesBotState
from tool_modules.aa_workflow.src.notification_emitter import notify_meeting_left

logger = logging.getLogger(__name__)

# Failures a cleanup step logs and survives: browser automation, devices and subprocesses, database writes,
# notifications and malformed data. Anything else is a programming error and stays visible.
CLEANUP_ERRORS: tuple[type[BaseException], ...] = (
    *BROWSER_ERRORS,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    aiosqlite.Error,
)

# Background tasks of a bot, by attribute name without the leading underscore.
_ALL_TASKS = ("flush_task", "screenshot_task", "browser_monitor_task", "wake_word_check_task", "participant_poll_task")
_LEAVE_TASKS = ("flush_task", "screenshot_task", "browser_monitor_task", "participant_poll_task")
_CLOSE_CLEARED_TASKS = ("flush_task", "screenshot_task")


class NotesLifecycleMixin(DynamicFields):
    """Private cleanup paths for NotesBot, plus its public leave, close and stale-meeting entry points."""

    # ------------------------------------------------------------------
    # Steps shared by the leave, close and stale-meeting sequences
    # ------------------------------------------------------------------

    async def _stop_npu_stt(self, prefix: str) -> str | None:
        """Stop the NPU STT pipeline, which kills its parec process; return what went wrong, if anything."""
        if not self._npu_stt_pipeline:
            return None
        logger.info("%s: Stopping NPU STT pipeline...", prefix)
        try:
            await asyncio.wait_for(self._npu_stt_pipeline.stop(), timeout=5.0)
            logger.info("%s: NPU STT pipeline stopped", prefix)
            return None
        except asyncio.TimeoutError:
            logger.warning("%s: Timeout stopping NPU STT pipeline", prefix)
            return "NPU STT timeout"
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Error stopping NPU STT: %s", prefix, e, exc_info=True)
            return f"NPU STT error: {e}"
        finally:
            self.__dict__["_npu_stt_pipeline"] = None

    async def _kill_audio_captures(self, prefix: str) -> str | None:
        """Kill any remaining audio capture processes; return what went wrong, if anything."""
        try:
            killed = await PulseAudioCapture.kill_all_captures()
            if killed > 0:
                logger.info("%s: Killed %s orphaned audio capture processes", prefix, killed)
            return None
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Error killing audio captures: %s", prefix, e, exc_info=True)
            return f"Audio capture kill error: {e}"

    async def _cancel_background_tasks(
        self, prefix: str, names: tuple[str, ...], cleared: tuple[str, ...]
    ) -> list[str]:
        """Cancel the named background tasks, wait for them briefly and clear the given references."""
        errors = []
        for name in names:
            task = getattr(self, f"_{name}", None)
            if not task or task.done():
                continue
            logger.info("%s: Cancelling %s...", prefix, name)
            task.cancel()
            # asyncio.wait neither raises the task's cancellation nor swallows a cancellation of this coroutine
            done, _pending = await asyncio.wait({task}, timeout=2.0)
            if task in done and not task.cancelled() and task.exception():
                logger.warning("%s: %s cancel error: %s", prefix, name, task.exception())
                errors.append(f"{name} cancel error: {task.exception()}")
        for name in cleared:
            self.__dict__[f"_{name}"] = None
        return errors

    async def _stop_video_daemon(self, prefix: str) -> str | None:
        """Stop the video daemon integration; return what went wrong, if anything."""
        if not self._video_daemon_active:
            return None
        logger.info("%s: Stopping video daemon integration...", prefix)
        try:
            await asyncio.wait_for(self._stop_video_integration(), timeout=5.0)
            logger.info("%s: Video daemon stopped", prefix)
            return None
        except asyncio.TimeoutError:
            logger.warning("%s: Timeout stopping video daemon", prefix)
            return "Video daemon timeout"
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Error stopping video integration: %s", prefix, e, exc_info=True)
            return f"Video daemon error: {e}"

    async def _flush_remaining_buffer(self, prefix: str) -> None:
        """Flush what is left of the transcript buffer."""
        try:
            await self._flush_buffer()
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Failed to flush buffer: %s", prefix, e, exc_info=True)

    async def _mark_meeting_completed(self, prefix: str, ended_at: datetime) -> None:
        """Record the meeting as completed in the database."""
        if not (self.db and self.state.meeting_id):
            return
        try:
            await self.db.update_meeting(self.state.meeting_id, status="completed", actual_end=ended_at)
            logger.info("%s: Meeting %s marked as completed", prefix, self.state.meeting_id)
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Failed to update meeting record: %s", prefix, e, exc_info=True)

    async def _close_controller(
        self, prefix: str, restore_browser_audio: bool, force_kill_on_timeout: bool
    ) -> str | None:
        """Close the browser controller, which cleans up its per-instance audio devices.

        ``restore_browser_audio`` is False for a normal exit (the user's Chrome was not affected) and True when
        the meeting died unexpectedly. Returns what went wrong, if anything.
        """
        if not self._controller:
            return None
        logger.info("%s: Closing browser controller...", prefix)
        try:
            await asyncio.wait_for(self._controller.close(restore_browser_audio=restore_browser_audio), timeout=10.0)
            logger.info("%s: Browser controller closed", prefix)
            return None
        except asyncio.TimeoutError:
            logger.warning("%s: Timeout closing controller", prefix)
            if force_kill_on_timeout:
                await self._force_kill_controller()
            return None
        except CLEANUP_ERRORS as e:
            logger.warning("%s: Error closing controller: %s", prefix, e, exc_info=True)
            return f"Controller close error: {e}"
        finally:
            self.__dict__["_controller"] = None

    async def _force_kill_controller(self) -> None:
        """Kill the browser controller's processes, best effort."""
        logger.warning("Force killing the browser controller...")
        try:
            await self._controller.force_kill()
        except CLEANUP_ERRORS:
            logger.debug("Ignored error during best-effort step", exc_info=True)

    # ------------------------------------------------------------------
    # Stale meeting cleanup
    # ------------------------------------------------------------------

    async def _finish_stale_cleanup(self, cleanup_errors) -> None:
        """Continue a cleanup sequence."""
        # 6. Update meeting record as ended
        await self._mark_meeting_completed("CLEANUP", datetime.now().astimezone())

        # 7. Close the browser controller - this cleans up per-instance audio devices
        # restore_browser_audio=True because the meeting died unexpectedly
        error = await self._close_controller("CLEANUP", restore_browser_audio=True, force_kill_on_timeout=True)
        if error:
            cleanup_errors.append(error)

        # 8. FINAL: Clean up ANY remaining orphaned devices system-wide
        # This is the safety net that catches anything we missed
        cleanup_result = await self._run_orphan_cleanup("CLEANUP")
        if cleanup_result.get("errors"):
            cleanup_errors.extend(cleanup_result["errors"])

        # 9. Reset state
        self.state.status = "idle"
        self.state.meeting_id = None
        self.state.meet_url = ""
        self.state.title = ""
        self.state.caption_id_to_index.clear()
        self.state.transcript_buffer.clear()

        # Log summary
        logger.info("=" * 60)
        if cleanup_errors:
            logger.warning("CLEANUP: Completed with %s errors:", len(cleanup_errors))
            for err in cleanup_errors:
                logger.warning("  - %s", err)
        else:
            logger.info("CLEANUP: Completed successfully - all resources released")
        logger.info("CLEANUP: Ready for new meeting")
        logger.info("=" * 60)

    async def cleanup_stale_meeting(self) -> None:
        """Clean up after a meeting whose browser was closed unexpectedly (public entry point).

        Callers outside the bot, such as the meet daemon after a system wake, use this; the bot itself calls
        the underlying cleanup directly.
        """
        await self._cleanup_stale_meeting()

    async def _cleanup_stale_meeting(self) -> None:
        """Clean up state from a meeting where the browser was closed unexpectedly.

        This is called when:
        - Browser window is closed by user
        - Browser crashes
        - Meeting ends unexpectedly
        - Health monitor detects browser is unresponsive

        CRITICAL: This must clean up ALL resources to prevent orphaned:
        - PulseAudio modules (sinks/sources)
        - Named pipes
        - parec processes
        - Video devices
        - Background tasks
        """
        logger.info("=" * 60)
        logger.info("CLEANUP: Starting stale meeting cleanup...")
        logger.info("=" * 60)

        # 1. FIRST: Stop NPU STT pipeline - this kills the parec process
        # This MUST happen before closing the controller to ensure the parec
        # process is killed while we still have the PID reference
        # 2. Kill any remaining audio capture processes from this session
        # 3. Cancel all background tasks and clear their references
        # 4. Stop video daemon integration
        step_errors = [
            await self._stop_npu_stt("CLEANUP"),
            await self._kill_audio_captures("CLEANUP"),
            *await self._cancel_background_tasks("CLEANUP", _ALL_TASKS, _ALL_TASKS),
            await self._stop_video_daemon("CLEANUP"),
        ]
        cleanup_errors = [error for error in step_errors if error]

        # 5. Flush any remaining transcript buffer
        await self._flush_remaining_buffer("CLEANUP")

        await self._finish_stale_cleanup(cleanup_errors)

    # ------------------------------------------------------------------
    # Normal leave
    # ------------------------------------------------------------------

    async def _leave_via_browser(self) -> None:
        """Leave the meeting through browser automation."""
        if not self._controller:
            return
        logger.info("LEAVE: Leaving meeting via browser...")
        try:
            await asyncio.wait_for(self._controller.leave_meeting(), timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning("LEAVE: Timeout leaving meeting")
        except CLEANUP_ERRORS as e:
            logger.warning("LEAVE: Error leaving meeting: %s", e, exc_info=True)

    async def _finish_leave(self) -> dict:
        """Continue a cleanup sequence."""
        # 6. Leave the meeting (browser automation)
        await self._leave_via_browser()

        # 7. Build result before cleanup
        result = {
            "meeting_id": self.state.meeting_id,
            "title": self.state.title,
            "duration_minutes": 0,
            "captions_captured": self.state.captions_captured,
        }

        now = datetime.now().astimezone()
        if self.db and self.state.meeting_id and self.state.joined_at:
            duration = now - self.state.joined_at
            result["duration_minutes"] = round(duration.total_seconds() / 60, 1)

        # Update meeting status
        await self._mark_meeting_completed("LEAVE", now)

        # 8. Close browser controller (this cleans up per-instance devices)
        # restore_browser_audio=False for normal exit (user's Chrome wasn't affected)
        await self._close_controller("LEAVE", restore_browser_audio=False, force_kill_on_timeout=False)

        # 9. Emit toast notification
        try:
            notify_meeting_left(
                result.get("title", "Meeting"),
                result.get("duration_minutes", 0),
                result.get("captions_captured", 0),
            )
        except CLEANUP_ERRORS:
            logger.debug("Ignored error during best-effort step", exc_info=True)

        # 10. FINAL: Clean up any orphaned devices (safety net)
        await self._run_orphan_cleanup("POST-LEAVE")

        # 11. Reset state
        self.__dict__["state"] = NotesBotState()

        logger.info("=" * 60)
        logger.info("LEAVE: Meeting ended. Captured %s captions.", result["captions_captured"])
        logger.info("=" * 60)

        return result

    async def leave_meeting(self, generate_summary: bool = True) -> dict:
        """
        Leave the meeting and finalize notes.

        This is the NORMAL exit path (user requested leave).
        For unexpected exits (browser closed), see _cleanup_stale_meeting().

        Args:
            generate_summary: Whether to generate an AI summary (future feature)

        Returns:
            Meeting summary dict
        """
        del generate_summary  # reserved for a future summary step
        if self.state.status != "capturing":
            return {"error": "Not in a meeting"}

        logger.info("=" * 60)
        logger.info("LEAVE: Starting graceful meeting exit...")
        logger.info("=" * 60)

        self.state.status = "leaving"

        # 1. FIRST: Stop NPU STT pipeline - this kills the parec process
        # Must happen before closing controller to ensure clean shutdown
        await self._stop_npu_stt("LEAVE")

        # 2. Kill any remaining audio capture processes
        await self._kill_audio_captures("LEAVE")

        # 3. Cancel background tasks
        await self._cancel_background_tasks("LEAVE", _LEAVE_TASKS, _LEAVE_TASKS)

        # 4. Stop video daemon integration
        await self._stop_video_daemon("LEAVE")

        # 5. Final buffer flush
        await self._flush_remaining_buffer("LEAVE")

        return await self._finish_leave()

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    async def _close_meeting_and_browser(self) -> None:
        """Continue a cleanup sequence."""
        # 4. Leave meeting if in one (this also flushes buffer)
        if self.state.status == "capturing":
            logger.info("CLOSE: Leaving active meeting...")
            try:
                await asyncio.wait_for(self.leave_meeting(), timeout=15.0)
            except asyncio.TimeoutError:
                logger.warning("CLOSE: Timeout leaving meeting, forcing cleanup...")
                await self._cleanup_stale_meeting()
            except CLEANUP_ERRORS as e:
                logger.warning("CLOSE: Error leaving meeting: %s", e, exc_info=True)
                await self._cleanup_stale_meeting()

        # 5. Close browser controller if still open
        await self._close_controller("CLOSE", restore_browser_audio=True, force_kill_on_timeout=True)

        # 6. FINAL: Clean up any remaining orphaned devices system-wide
        await self._run_orphan_cleanup("SHUTDOWN")

        # Note: Don't close the database here - it may be shared
        # The caller (scheduler/manager) is responsible for database cleanup

        logger.info("=" * 60)
        logger.info("CLOSE: Notes bot shutdown complete")
        logger.info("=" * 60)

    async def close(self) -> None:
        """Clean up all resources.

        This is the final cleanup method called when the bot is being destroyed.
        It ensures ALL resources are released, including:
        - Background tasks
        - NPU STT pipeline (and its parec processes)
        - Browser controller (and its audio devices)
        - Any orphaned devices system-wide
        """
        logger.info("=" * 60)
        logger.info("CLOSE: Shutting down notes bot...")
        logger.info("=" * 60)

        # 1. Stop NPU STT pipeline FIRST (kills parec processes)
        await self._stop_npu_stt("CLOSE")

        # 2. Kill any remaining audio capture processes
        await self._kill_audio_captures("CLOSE")

        # 3. Cancel all background tasks
        await self._cancel_background_tasks("CLOSE", _ALL_TASKS, _CLOSE_CLEARED_TASKS)

        await self._close_meeting_and_browser()
