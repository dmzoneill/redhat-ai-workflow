"""
Video Generator Daemon

A systemd service that renders the AI research video overlay to a v4l2loopback
virtual camera. Controlled via D-Bus by the meet_daemon.

Architecture:
    PRODUCTION MODE (meet_daemon orchestrates):
    - meet_daemon creates PipeWire/PulseAudio devices:
        - meet_bot_<id> sink (captures meeting audio → transcription)
        - meet_bot_<id>_mic source (bot TTS → meeting microphone)
        - v4l2loopback device (/dev/videoN)
    - meet_daemon joins Google Meet with these virtual devices
    - meet_daemon calls StartVideo() via D-Bus with device paths
    - video_daemon renders to video device, reads from audio sink monitor

    TEST MODE (video_daemon self-contained):
    - video_daemon creates v4l2loopback device itself (--create-device)
    - Uses default microphone for waveform visualization (--test)
    - Uses default speakers for audio output
    - Useful for development without running meet_daemon

Usage:
    # Production (wait for meet_daemon to call StartVideo)
    python -m services.video

    # Test mode (self-contained)
    python -m services.video --test --create-device --flip

    # Control running daemon
    python -m services.video --status
    python -m services.video --stop

Systemd:
    systemctl --user start bot-video
    systemctl --user status bot-video
    systemctl --user stop bot-video

D-Bus Interface (com.aiworkflow.BotVideo):
    Methods:
        StartVideo(device, audio_input, audio_output, width, height, flip) -> success
        StopVideo() -> success
        UpdateAttendees(attendees_json) -> success
        SetFlip(flip) -> success
        StartStreaming(device, mode, port) -> success  # WebRTC/MJPEG preview
        StopStreaming() -> success
        GetRenderStats() -> dict

    Properties:
        Status: "idle" | "rendering" | "error"
        CurrentDevice: str
        AudioInput: str (sink monitor for waveform)
        AudioOutput: str (source for TTS)
        Flip: bool
        FrameRate: float
        StreamingMode: str

    Signals:
        RenderingStarted(device)
        RenderingStopped()
        VideoReady(device)  # Emitted when video stream is active and device is ready
        StreamingStarted(mode, port)
        StreamingStopped()
        Error(message)
"""

import asyncio
import json
import logging
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar, Unpack

from scripts.common.video_device import cleanup_device, setup_v4l2_device
from services.base.daemon import BaseDaemon
from services.base.dbus import DaemonDBusBase, get_client
from services.base.sleep_wake import CALLBACK_ERRORS, SleepWakeAwareDaemon
from services.video.renderer import DaemonRenderer
from services.video.slack_lookup import SlackAttendeeResolver
from services.video.state import RenderState, StartVideoRequest, StreamState, VideoFormat, VideoOptions
from tool_modules.aa_meet_bot.src.intel_streaming import IntelStreamingPipeline, MJPEGStreamServer, StreamConfig
from tool_modules.aa_meet_bot.src.video_generator import Attendee, VideoConfig

logger = logging.getLogger(__name__)

# Failures the daemon logs and survives: I/O, bad data, runtime state errors, timeouts and D-Bus errors.
VIDEO_ERRORS = CALLBACK_ERRORS

RequestT = TypeVar("RequestT")


def wire_handler(
    request_type: Callable[..., RequestT], handler: Callable[[RequestT], Awaitable[dict]]
) -> Callable[..., Awaitable[dict]]:
    """Adapt a D-Bus call (a positional list or a keyword dict) to a handler that takes one typed request."""

    async def call(*args, **kwargs) -> dict:
        return await handler(request_type(*args, **kwargs))

    return call


def _set_flip_env(flip: bool) -> None:
    """Tell the renderer about horizontal flip through the environment."""
    if flip:
        os.environ["FLIP"] = "1"
    else:
        os.environ.pop("FLIP", None)


class VideoDaemon(SleepWakeAwareDaemon, DaemonDBusBase, BaseDaemon):
    """Video generator daemon with D-Bus support."""

    # BaseDaemon configuration
    name = "video"
    description = "Video Generator Daemon"

    # D-Bus configuration
    service_name = "com.aiworkflow.BotVideo"
    object_path = "/com/aiworkflow/BotVideo"
    interface_name = "com.aiworkflow.BotVideo"

    def __init__(self, verbose: bool = False, enable_dbus: bool = True, **options: Unpack[VideoOptions]):
        BaseDaemon.__init__(self, verbose=verbose, enable_dbus=enable_dbus)
        DaemonDBusBase.__init__(self)
        SleepWakeAwareDaemon.__init__(self)
        self.is_running = False  # Set to True in startup()
        self.create_device = options.get("create_device", False)  # If True, daemon creates v4l2 device
        self.default_flip = options.get("default_flip", False)
        self.test_mode = options.get("test_mode", False)  # If True, use default mic/speakers

        self._state = RenderState(format=VideoFormat(flip=self.default_flip))
        self._stream = StreamState()  # WebRTC/MJPEG preview
        self._slack = SlackAttendeeResolver()  # Slack D-Bus photo lookups

        # Register D-Bus method handlers
        self.register_handler("start_video", wire_handler(StartVideoRequest, self._handle_start_video))
        self.register_handler("start_black_screen", self._handle_start_black_screen)
        self.register_handler("switch_to_full_video", self._handle_switch_to_full_video)
        self.register_handler("toggle_video", self._handle_toggle_video)
        self.register_handler("update_audio_source", self._handle_update_audio_source)
        self.register_handler("stop_video", self._handle_stop_video)
        self.register_handler("update_attendees", self._handle_update_attendees)
        self.register_handler("get_attendees", self._handle_get_attendees)
        self.register_handler("set_flip", self._handle_set_flip)
        self.register_handler("get_render_stats", self._handle_get_render_stats)
        self.register_handler("start_streaming", self._handle_start_streaming)
        self.register_handler("stop_streaming", self._handle_stop_streaming)

    # =========================================================================
    # D-Bus Method Handlers
    # =========================================================================

    def _route_audio(self, audio_input: str, audio_output: str, sink_input_index: int) -> None:
        """Choose the audio source for the waveform and the source for TTS output."""
        state = self._state
        # Store sink_input_index for monitor-stream capture
        state.audio.sink_input_index = sink_input_index if sink_input_index >= 0 else None

        # Handle audio input (for waveform visualization)
        if audio_input == "default" or (self.test_mode and not audio_input):
            # Test mode: use default microphone (direct source capture)
            state.audio.input = self._get_default_audio_source()
            state.audio.sink_input_index = None  # Don't use monitor-stream in test mode
            logger.info("Using default audio input: %s", state.audio.input)
        elif audio_input:
            # Production mode: audio_input is for logging, actual capture via sink_input_index
            state.audio.input = audio_input
        else:
            state.audio.input = None

        # Handle audio output (for TTS)
        if audio_output == "default" or (self.test_mode and not audio_output):
            # Test mode: use default speakers (no special routing)
            state.audio.output = None
            logger.info("Using default audio output (speakers)")
        elif audio_output:
            # Production mode: use source from meet_daemon
            state.audio.output = audio_output
        else:
            state.audio.output = None

    async def _handle_start_video(self, request: StartVideoRequest) -> dict:
        """
        Start video rendering to the specified device.

        Called by meet_daemon when a meeting starts, or directly for testing.

        Args:
            request: The ``start_video`` arguments:
                device: v4l2loopback device path (e.g., /dev/video10)
                audio_input: PulseAudio source for waveform visualization.
                    For test mode "default" uses the physical mic; in production with
                    sink_input_index it is just for logging.
                audio_output: PulseAudio source for TTS audio output
                    (e.g., "meet_bot_abc123_mic" or "" for test mode)
                width, height: Video size (default 1920x1080)
                flip: Enable horizontal flip for Google Meet mirror compensation
                sink_input_index: If >= 0, use parec --monitor-stream to capture directly from this
                    sink-input. This bypasses broken null-sink monitors in PipeWire. Use -1 to disable.
        """
        state = self._state
        if state.job.status == "rendering":
            return {"success": False, "error": "Already rendering"}

        try:
            state.job.device = request.device
            state.format.width = request.width
            state.format.height = request.height
            state.format.flip = request.flip
            state.stats.frames_rendered = 0
            state.stats.start_time = time.time()

            self._route_audio(request.audio_input, request.audio_output, request.sink_input_index)
            _set_flip_env(request.flip)

            # Start rendering in background task
            state.job.task = asyncio.create_task(self._render_loop())
            state.job.status = "rendering"

            # Emit signal
            self.emit_event("RenderingStarted", request.device)

            logger.info(
                "Started video rendering to %s (%sx%s, flip=%s, audio_in=%s, audio_out=%s)",
                request.device,
                request.width,
                request.height,
                request.flip,
                state.audio.input,
                state.audio.output,
            )
            return {
                "success": True,
                "device": request.device,
                "audio_input": state.audio.input,
                "audio_output": state.audio.output,
            }

        except VIDEO_ERRORS as e:
            state.job.status = "error"
            logger.error("Failed to start video: %s", e)
            return {"success": False, "error": str(e)}

    async def _handle_start_black_screen(
        self,
        device: str,
        width: int = 1920,
        height: int = 1080,
    ) -> dict:
        """
        Start rendering a black screen to the video device.

        This is a lightweight mode used when:
        - Video is disabled for the meeting but we need the device active
        - Waiting for the user to enable video
        - Initial state before switching to full video

        The black screen uses minimal CPU/GPU - just writes black YUYV frames.
        Chrome will see the device as an active camera.

        Args:
            device: v4l2loopback device path (e.g., /dev/video10)
            width: Video width (default 1920)
            height: Video height (default 1080)

        Returns:
            dict with success status and device info
        """
        state = self._state
        if state.job.status == "rendering":
            # If already rendering, check if we need to switch modes
            if state.job.video_mode == "black":
                return {
                    "success": True,
                    "message": "Already rendering black screen",
                    "device": device,
                }
            # Stop current rendering first
            await self._handle_stop_video()

        try:
            state.job.device = device
            state.format.width = width
            state.format.height = height
            state.job.video_mode = "black"
            state.stats.frames_rendered = 0
            state.stats.start_time = time.time()

            # Start the unified render loop (the renderer renders black frames while the video mode is "black")
            state.job.task = asyncio.create_task(self._render_loop())
            state.job.status = "rendering"

            # Emit signals
            self.emit_event("RenderingStarted", device)

            logger.info("Started rendering to %s (%sx%s) in black mode", device, width, height)
            return {
                "success": True,
                "device": device,
                "mode": "black",
                "width": width,
                "height": height,
            }

        except VIDEO_ERRORS as e:
            state.job.status = "error"
            logger.error("Failed to start black screen: %s", e)
            return {"success": False, "error": str(e)}

    async def _handle_switch_to_full_video(
        self,
        audio_input: str = "",
        audio_output: str = "",
        flip: bool = False,
        sink_input_index: int = -1,
    ) -> dict:
        """
        Switch from black screen mode to full AI video overlay.

        Called when user enables video during a meeting.
        The unified render loop keeps running - we just change the mode flag.
        This prevents Chrome from losing the camera connection.

        Args:
            audio_input: PulseAudio source for waveform visualization
                        For test mode: "default" uses physical mic
                        For production with sink_input_index: just for logging
            audio_output: PulseAudio source for TTS audio output
            flip: Enable horizontal flip for Google Meet mirror compensation
            sink_input_index: If >= 0, use parec --monitor-stream to capture
                             directly from this sink-input. Use -1 to disable.

        Returns:
            dict with success status
        """
        state = self._state
        if state.job.status != "rendering":
            return {
                "success": False,
                "error": "Not currently rendering. Call start_black_screen first.",
            }

        if state.job.video_mode == "full":
            # Already in full mode - just update audio source if needed
            return await self._handle_update_audio_source(sink_input_index)

        try:
            device = state.job.device

            # Update audio settings
            state.format.flip = flip
            self._route_audio(audio_input, audio_output, sink_input_index)
            _set_flip_env(flip)

            # Just change the mode flag - the render loop will pick it up (no need to cancel/restart the loop)
            old_mode = state.job.video_mode
            state.job.video_mode = "full"

            # Also update the renderer's mode if it exists
            if state.job.renderer:
                state.job.renderer.set_video_mode("full")

            logger.info("Switched video mode: %s -> full (no loop restart)", old_mode)

            logger.info("Switched to full video mode on %s", device)
            return {
                "success": True,
                "device": device,
                "mode": "full",
                "audio_input": state.audio.input,
            }

        except VIDEO_ERRORS as e:
            state.job.status = "error"
            logger.error("Failed to switch to full video: %s", e)
            return {"success": False, "error": str(e)}

    async def _handle_toggle_video(self, enabled: bool = True) -> dict:
        """
        Toggle video on (full) or off (black).

        Args:
            enabled: True = show full video, False = show black screen

        The render loop keeps running - we just change the mode flag.
        This prevents Chrome from losing the camera connection.

        Returns:
            dict with success status and current mode
        """
        state = self._state
        if state.job.status != "rendering":
            return {"success": False, "error": "Not currently rendering"}

        new_mode = "full" if enabled else "black"

        if state.job.video_mode == new_mode:
            return {
                "success": True,
                "mode": new_mode,
                "message": f"Already in {new_mode} mode",
            }

        try:
            old_mode = state.job.video_mode
            state.job.video_mode = new_mode

            # Update the renderer's mode
            if state.job.renderer:
                state.job.renderer.set_video_mode(new_mode)

            logger.info("Toggled video: %s -> %s", old_mode, new_mode)
            return {
                "success": True,
                "device": state.job.device,
                "mode": new_mode,
                "enabled": enabled,
            }

        except VIDEO_ERRORS as e:
            logger.error("Failed to toggle video: %s", e)
            return {"success": False, "error": str(e)}

    async def _handle_update_audio_source(
        self,
        sink_input_index: int = -1,
    ) -> dict:
        """
        Update the audio source for waveform visualization without restarting render loop.

        This is called after joining a meeting to provide the Chromium sink-input index
        for monitor-stream capture. Unlike switch_to_full_video, this does NOT restart
        the render loop - it just updates the audio capture.

        Args:
            sink_input_index: Chromium's sink-input index for parec --monitor-stream

        Returns:
            dict with success status
        """
        state = self._state
        if state.job.status != "rendering":
            return {"success": False, "error": "Not currently rendering"}

        if state.job.video_mode != "full":
            return {"success": False, "error": "Not in full video mode"}

        new_sink_input_index = sink_input_index if sink_input_index >= 0 else None

        if new_sink_input_index == state.audio.sink_input_index:
            return {"success": True, "message": "Audio source unchanged"}

        try:
            logger.info(
                "Updating audio source: sink_input_index %s -> %s", state.audio.sink_input_index, new_sink_input_index
            )
            state.audio.sink_input_index = new_sink_input_index

            # If we have a renderer, restart its audio capture on the new sink-input
            if state.job.renderer:
                await state.job.renderer.restart_audio_capture(new_sink_input_index)
                logger.info("Audio capture restarted with sink_input_index=%s", new_sink_input_index)

            return {
                "success": True,
                "sink_input_index": new_sink_input_index,
            }

        except VIDEO_ERRORS as e:
            logger.error("Failed to update audio source: %s", e)
            return {"success": False, "error": str(e)}

    def _get_default_audio_source(self) -> str | None:
        """Get the default PulseAudio source (microphone) for test mode."""
        try:
            result = subprocess.run(
                ["pactl", "get-default-source"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("Failed to get default audio source: %s", e)
        return None

    async def _handle_stop_video(self) -> dict:
        """Stop video rendering and release all resources."""
        state = self._state
        if state.job.status != "rendering":
            return {"success": True, "message": "Not rendering"}

        try:
            logger.info("Stopping video rendering...")

            # Cancel render task first
            if state.job.task:
                state.job.task.cancel()
                # Wait for the cancelled task without swallowing a cancellation of this handler
                await asyncio.wait({state.job.task}, timeout=5.0)
                state.job.task = None

            # Clean up renderer
            if state.job.renderer:
                try:
                    await state.job.renderer.stop_async()
                    logger.info("Renderer stopped (async)")
                except VIDEO_ERRORS as e:
                    logger.warning("Error stopping renderer: %s", e)
                state.job.renderer = None

            # Reset video mode
            state.job.video_mode = "black"
            state.job.status = "idle"
            state.job.device = None
            state.attendees = []

            # Emit signal
            self.emit_event("RenderingStopped", "")

            logger.info("Video rendering stopped - resources released")
            return {"success": True}

        except VIDEO_ERRORS as e:
            logger.error("Error stopping video: %s", e)
            return {"success": False, "error": str(e)}

    async def _handle_update_attendees(self, attendees_json: str) -> dict:
        """
        Update the list of meeting attendees.

        Enriches attendees with Slack data (photo paths) via D-Bus lookup.

        Args:
            attendees_json: JSON array of attendee objects
                           [{"name": "John Doe", "avatar_url": "..."}, ...]
        """
        state = self._state
        try:
            attendees = json.loads(attendees_json)
            if not isinstance(attendees, list):
                return {"success": False, "error": "Expected JSON array"}

            # Enrich with Slack data (photo paths)
            enriched_attendees = await self._slack.enrich(attendees)
            state.attendees = enriched_attendees

            photos_found = sum(1 for a in enriched_attendees if a.get("photo_path"))
            logger.info("Updated attendees: %s participants, %s with photos", len(enriched_attendees), photos_found)

            # If renderer is running, update it
            if state.job.renderer:
                state.job.renderer.update_attendees(enriched_attendees)

            return {
                "success": True,
                "count": len(enriched_attendees),
                "photos_found": photos_found,
            }

        except json.JSONDecodeError as e:
            return {"success": False, "error": f"Invalid JSON: {e}"}
        except VIDEO_ERRORS as e:
            return {"success": False, "error": str(e)}

    async def _handle_get_attendees(self) -> dict:
        """Get the current list of attendees."""
        return {
            "success": True,
            "count": len(self._state.attendees),
            "attendees": self._state.attendees,
        }

    async def _handle_set_flip(self, flip: bool) -> dict:
        """Set horizontal flip mode."""
        self._state.format.flip = flip
        _set_flip_env(flip)

        logger.info("Set flip mode: %s", flip)

        # Note: If currently rendering, the flip change will take effect
        # on the next renderer initialization (requires restart)
        return {"success": True, "flip": flip, "note": "Restart rendering to apply"}

    async def _handle_get_render_stats(self) -> dict:
        """Get detailed rendering statistics."""
        state = self._state
        stats: dict[str, Any] = {
            "status": state.job.status,
            "device": state.job.device,
            "audio_input": state.audio.input,
            "audio_output": state.audio.output,
            "resolution": f"{state.format.width}x{state.format.height}",
            "flip": state.format.flip,
            "frames_rendered": state.stats.frames_rendered,
            "frame_rate": state.stats.frame_rate,
            "attendees_count": len(state.attendees),
            "streaming_mode": self._stream.mode,
            "streaming_port": self._stream.port if self._stream.mode else None,
            "test_mode": self.test_mode,
        }

        if state.stats.start_time:
            stats["render_duration"] = time.time() - state.stats.start_time

        # Add streaming stats if active
        pipeline = self._stream.pipeline
        if isinstance(pipeline, IntelStreamingPipeline):  # the MJPEG server has no stats
            try:
                stats["streaming"] = pipeline.get_stats()
            except VIDEO_ERRORS as exc:
                logger.debug("Suppressed error: %s", exc)

        return stats

    async def _handle_start_streaming(
        self,
        device: str = "",
        mode: str = "webrtc",
        port: int = 8765,
    ) -> dict:
        """
        Start WebRTC or MJPEG streaming for preview.

        Args:
            device: Video device to stream from (uses current if empty)
            mode: 'webrtc' or 'mjpeg'
            port: Signaling port (WebRTC) or HTTP port (MJPEG)
        """
        stream = self._stream
        if stream.pipeline:
            return {"success": False, "error": "Streaming already active"}

        try:
            stream.mode = mode
            stream.port = port

            if mode == "webrtc":
                config = StreamConfig(
                    width=self._state.format.width,
                    height=self._state.format.height,
                    framerate=30,
                    bitrate=4000,
                    encoder="va",
                    codec="h264",
                    signaling_port=port,
                    flip=self._state.format.flip,
                    v4l2_device=device or self._state.job.device,
                )
                webrtc = IntelStreamingPipeline(config)
                stream.pipeline = webrtc
                webrtc.start(mode="webrtc")
                logger.info("Started WebRTC streaming on port %s", port)

            elif mode == "mjpeg":
                mjpeg = MJPEGStreamServer(port=port, width=640, height=360)
                stream.pipeline = mjpeg
                await mjpeg.start()
                logger.info("Started MJPEG streaming on port %s", port)

            self.emit_event("StreamingStarted", f"{mode}:{port}")
            return {"success": True, "mode": mode, "port": port}

        except VIDEO_ERRORS as e:
            logger.error("Failed to start streaming: %s", e)
            stream.mode = None
            return {"success": False, "error": str(e)}

    async def _handle_stop_streaming(self) -> dict:
        """Stop WebRTC or MJPEG streaming."""
        stream = self._stream
        if not stream.pipeline:
            return {"success": True, "message": "Not streaming"}

        try:
            stream.pipeline.stop()
            stream.pipeline = None
            stream.mode = None

            self.emit_event("StreamingStopped", "")
            logger.info("Stopped streaming")
            return {"success": True}

        except VIDEO_ERRORS as e:
            logger.error("Failed to stop streaming: %s", e)
            return {"success": False, "error": str(e)}

    # =========================================================================
    # Rendering
    # =========================================================================

    async def _render_loop(self):
        """
        Main rendering loop - delegates to RealtimeVideoRenderer.

        The renderer handles everything:
        - Opens and manages the v4l2 device
        - Checks _video_mode to render black or full content
        - Mode can be changed at runtime without restarting
        """
        state = self._state
        try:
            # Create config
            if state.format.width == 1280 and state.format.height == 720:
                config = VideoConfig.hd_720p()
            else:
                config = VideoConfig()  # Default 1080p

            # Create renderer with audio source for waveform
            renderer = DaemonRenderer(
                config=config,
                audio_source=state.audio.input,
                sink_input_index=state.audio.sink_input_index,
            )
            state.job.renderer = renderer

            # Set initial video mode
            if state.job.video_mode:
                renderer.set_video_mode(state.job.video_mode)

            logger.info(
                "Starting render loop to %s (mode=%s, audio_input=%s, sink_input_index=%s)",
                state.job.device,
                state.job.video_mode,
                state.audio.input,
                state.audio.sink_input_index,
            )

            # Get initial attendees
            attendee_objs = [Attendee(name=a.get("name", "Unknown")) for a in state.attendees]
            if not attendee_objs:
                attendee_objs = [Attendee(name="Waiting for participants...")]

            # Signal that video is ready
            self.emit_event("VideoReady", state.job.device)
            logger.info("Video ready on %s", state.job.device)

            # Run the renderer's main loop - it handles v4l2, mode switching, everything
            await renderer.stream_realtime(
                attendees=attendee_objs,
                video_device=state.job.device,
                loop=True,
            )

        except asyncio.CancelledError:
            logger.info("Render loop cancelled")
            raise
        except VIDEO_ERRORS as e:
            logger.error("Render loop error: %s", e)
            state.job.status = "error"
            self.emit_event("Error", str(e))
        finally:
            if state.job.renderer:
                try:
                    await state.job.renderer.stop_async()
                except VIDEO_ERRORS as exc:
                    logger.debug("Suppressed error: %s", exc)
                state.job.renderer = None

    # =========================================================================
    # DaemonDBusBase Implementation
    # =========================================================================

    async def get_service_stats(self) -> dict:
        """Return service-specific statistics."""
        state = self._state
        return {
            "status": state.job.status,
            "device": state.job.device,
            "audio_input": state.audio.input,
            "audio_output": state.audio.output,
            "flip": state.format.flip,
            "frame_rate": state.stats.frame_rate,
            "frames_rendered": state.stats.frames_rendered,
            "attendees_count": len(state.attendees),
            "streaming_mode": self._stream.mode,
            "test_mode": self.test_mode,
        }

    async def get_service_status(self) -> dict:
        """Return detailed service status."""
        return await self._handle_get_render_stats()

    async def health_check(self) -> dict:
        """Perform health check."""
        state = self._state
        checks = {
            "running": self.is_running,
            "dbus_connected": self._bus is not None,
        }

        if state.job.status == "rendering":
            checks["rendering"] = True
            checks["device_exists"] = bool(state.job.device and Path(state.job.device).exists())

        healthy = checks.get("running", False) and checks.get("dbus_connected", False)

        return {
            "healthy": healthy,
            "checks": checks,
            "message": f"Video daemon {state.job.status}",
            "timestamp": time.time(),
        }

    async def on_system_wake(self) -> None:
        """Handle system wake from sleep.

        Video daemon doesn't need special handling on wake - it just
        continues waiting for D-Bus commands. If it was rendering before
        sleep, the v4l2 device may need to be re-initialized.
        """
        logger.info("System wake detected")
        # If we were rendering, the device may be stale - stop and let caller restart
        if self._state.job.status == "rendering":
            logger.warning("Was rendering before sleep - stopping render")
            await self._handle_stop_video()

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def startup(self):
        """Initialize daemon resources."""
        await super().startup()

        # Start D-Bus if enabled
        if self.enable_dbus and not await self.start_dbus():
            logger.error("Failed to start D-Bus, continuing without it")

        # If --create-device was specified, create the device now
        if self.create_device:
            try:
                device_path = setup_v4l2_device(self._state.format.width, self._state.format.height)
                self._state.job.device = device_path
                logger.info("Created video device: %s", device_path)
            except VIDEO_ERRORS as e:
                logger.error("Failed to create video device: %s", e)

        self.is_running = True
        logger.info("Video daemon ready (flip=%s, create_device=%s)", self._state.format.flip, self.create_device)
        logger.info("Waiting for D-Bus commands...")

    async def run_daemon(self):
        """Main daemon loop - wait for shutdown."""
        state = self._state
        while not self._shutdown_requested:
            await asyncio.sleep(1.0)

            # Update frame rate if rendering
            if state.job.status == "rendering" and state.stats.start_time:
                elapsed = time.time() - state.stats.start_time
                if elapsed > 0:
                    state.stats.frame_rate = state.stats.frames_rendered / elapsed

    async def shutdown(self):
        """Clean up daemon resources."""
        logger.info("Video daemon shutting down...")

        # Stop rendering
        await self._handle_stop_video()

        # Stop D-Bus
        if self.enable_dbus:
            await self.stop_dbus()

        # Clean up device
        cleanup_device()

        self.is_running = False
        await super().shutdown()
        logger.info("Video daemon stopped")


# =============================================================================
# CLI
# =============================================================================


async def _call_daemon(action: Callable[..., Awaitable]) -> bool:
    """Run an action against the running daemon over D-Bus and print its JSON result."""
    client = get_client("video")
    try:
        if await client.connect():
            result = await action(client)
            await client.disconnect()
            print(json.dumps(result, indent=2))
            return True
    except VIDEO_ERRORS as e:
        print(f"Error: {e}")
    print("Video daemon is not running")
    return False


async def check_status():
    """Check if daemon is running and get status."""
    return await _call_daemon(lambda client: client.get_status())


async def stop_daemon():
    """Stop the running daemon."""
    return await _call_daemon(lambda client: client.shutdown())


async def start_video_cli(device: str, audio_input: str, audio_output: str, flip: bool):
    """Start video rendering via D-Bus."""
    args = [device, audio_input or "", audio_output or "", 1920, 1080, flip]
    return await _call_daemon(lambda client: client.call_method("start_video", args))


async def stop_video_cli():
    """Stop video rendering via D-Bus."""
    return await _call_daemon(lambda client: client.call_method("stop_video", []))


if __name__ == "__main__":
    VideoDaemon.main()
