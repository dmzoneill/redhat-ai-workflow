"""Tests for the video daemon (services/video/daemon.py)."""

import asyncio
import json
import os
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.video_support import (
    FakeRenderer,
    RenderState,
    StartVideoRequest,
    StreamState,
    private,
    real_sleep,
    renderer_module,
    set_private,
    video,
)

VideoDaemon = video.VideoDaemon


def _daemon(**options):
    return VideoDaemon(enable_dbus=False, **options)


async def _forever():
    await asyncio.Event().wait()


def _rendering(daemon, mode="full", renderer=None, device="/dev/video10"):
    """Put the daemon into the rendering state without starting a render loop."""
    job = private(daemon, "_state").job
    job.status = "rendering"
    job.video_mode = mode
    job.device = device
    job.renderer = renderer
    return job


@pytest.fixture(autouse=True)
def clean_flip_env():
    """Clean flip env."""
    saved = os.environ.pop("FLIP", None)
    yield
    os.environ.pop("FLIP", None)
    if saved is not None:
        os.environ["FLIP"] = saved


@pytest.fixture(name="daemon")
def daemon_fixture():
    """Daemon fixture."""
    return _daemon()


@pytest.fixture(name="render_loop_stub")
def render_loop_stub_fixture(daemon):
    """Replace the render loop with one that just waits, and cancel it afterwards."""
    with patch.object(daemon, "_render_loop", new=_forever):
        yield
    task = private(daemon, "_state").job.task
    if task:
        task.cancel()


# ---------------------------------------------------------------------------
# construction and wiring
# ---------------------------------------------------------------------------


def test_options_default_and_override():
    """Options default and override."""
    default = _daemon()
    assert (default.create_device, default.default_flip, default.test_mode) == (False, False, False)
    assert private(default, "_state").format.flip is False

    custom = _daemon(create_device=True, default_flip=True, test_mode=True)
    assert (custom.create_device, custom.default_flip, custom.test_mode) == (True, True, True)
    assert private(custom, "_state").format.flip is True


def test_state_types_have_independent_defaults():
    """State types have independent defaults."""
    first, second = RenderState(), RenderState()
    first.attendees.append({"name": "x"})
    assert second.attendees == []
    assert StreamState().port == 8765
    request = StartVideoRequest("/dev/video10")
    assert (request.audio_input, request.audio_output, request.width, request.height) == ("", "", 1920, 1080)
    assert (request.flip, request.sink_input_index) == (False, -1)


async def test_wire_handler_builds_the_request_from_positional_and_keyword_arguments():
    """Wire handler builds the request from positional and keyword arguments."""
    seen = []

    async def handler(request):
        seen.append(request)
        return {"ok": True}

    wired = video.wire_handler(StartVideoRequest, handler)

    assert await wired("/dev/video10", "in", "out", 1280, 720, True) == {"ok": True}
    assert await wired(device="/dev/video11", flip=True) == {"ok": True}
    assert seen[0] == StartVideoRequest("/dev/video10", "in", "out", 1280, 720, True)
    assert seen[1] == StartVideoRequest("/dev/video11", flip=True)


async def test_every_dbus_method_is_registered(daemon):
    """Every dbus method is registered."""
    names = {
        "start_video",
        "start_black_screen",
        "switch_to_full_video",
        "toggle_video",
        "update_audio_source",
        "stop_video",
        "update_attendees",
        "get_attendees",
        "set_flip",
        "get_render_stats",
        "start_streaming",
        "stop_streaming",
    }
    assert names <= set(private(daemon, "_custom_handlers"))
    assert await daemon.call_handler("get_attendees") == {"success": True, "count": 0, "attendees": []}


# ---------------------------------------------------------------------------
# start / black screen / full video
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("render_loop_stub")
async def test_start_video_over_the_positional_dbus_call(daemon):
    """Start video over the positional dbus call."""
    result = await daemon.call_handler("start_video", "/dev/video10", "mon", "mic", 1280, 720, True, 7)

    state = private(daemon, "_state")
    assert result == {"success": True, "device": "/dev/video10", "audio_input": "mon", "audio_output": "mic"}
    assert state.job.status == "rendering"
    assert (state.format.width, state.format.height, state.format.flip) == (1280, 720, True)
    assert state.audio.sink_input_index == 7
    assert os.environ["FLIP"] == "1"


@pytest.mark.usefixtures("render_loop_stub")
async def test_start_video_while_rendering_is_refused(daemon):
    """Start video while rendering is refused."""
    await daemon.call_handler("start_video", "/dev/video10")

    assert await daemon.call_handler("start_video", "/dev/video10") == {"success": False, "error": "Already rendering"}


async def test_start_video_failure_sets_the_error_status(daemon):
    """Start video failure sets the error status."""
    with patch.object(daemon, "_route_audio", side_effect=RuntimeError("no audio")):
        result = await daemon.call_handler("start_video", "/dev/video10")

    assert result == {"success": False, "error": "no audio"}
    assert private(daemon, "_state").job.status == "error"


@pytest.mark.parametrize(
    ("audio_input", "audio_output", "test_mode", "expected"),
    [
        ("default", "default", False, ("mic0", None, None)),
        ("", "", True, ("mic0", None, None)),
        ("monitor", "bot_mic", False, ("monitor", "bot_mic", 4)),
        ("", "", False, (None, None, 4)),
    ],
)
def test_route_audio(audio_input, audio_output, test_mode, expected):
    """Route audio."""
    daemon = _daemon(test_mode=test_mode)
    with patch.object(daemon, "_get_default_audio_source", return_value="mic0"):
        private(daemon, "_route_audio")(audio_input, audio_output, 4)

    audio = private(daemon, "_state").audio
    assert (audio.input, audio.output, audio.sink_input_index) == expected


def test_route_audio_negative_sink_input_means_none(daemon):
    """Route audio negative sink input means none."""
    private(daemon, "_route_audio")("monitor", "", -1)

    assert private(daemon, "_state").audio.sink_input_index is None


@pytest.mark.usefixtures("render_loop_stub")
async def test_start_black_screen_starts_the_loop_in_black_mode(daemon):
    """Start black screen starts the loop in black mode."""
    result = await daemon.call_handler("start_black_screen", "/dev/video10", 1280, 720)

    job = private(daemon, "_state").job
    assert result == {"success": True, "device": "/dev/video10", "mode": "black", "width": 1280, "height": 720}
    assert (job.status, job.video_mode, job.device) == ("rendering", "black", "/dev/video10")


async def test_start_black_screen_when_already_black_is_a_no_op(daemon):
    """Start black screen when already black is a no op."""
    _rendering(daemon, mode="black")

    result = await daemon.call_handler("start_black_screen", "/dev/video10")

    assert result["message"] == "Already rendering black screen"


@pytest.mark.usefixtures("render_loop_stub")
async def test_start_black_screen_while_in_full_mode_stops_the_current_render_first(daemon):
    """Start black screen while in full mode stops the current render first."""
    _rendering(daemon, mode="full")

    result = await daemon.call_handler("start_black_screen", "/dev/video10")

    assert result["success"] is True
    assert private(daemon, "_state").job.video_mode == "black"


async def test_start_black_screen_failure_sets_the_error_status(daemon):
    """Start black screen failure sets the error status."""

    def refuse(coroutine):
        coroutine.close()
        raise RuntimeError("no loop")

    with patch.object(video.asyncio, "create_task", side_effect=refuse):
        result = await daemon.call_handler("start_black_screen", "/dev/video10")

    assert result == {"success": False, "error": "no loop"}
    assert private(daemon, "_state").job.status == "error"


async def test_switch_to_full_video_requires_a_render(daemon):
    """Switch to full video requires a render."""
    result = await daemon.call_handler("switch_to_full_video")

    assert result["success"] is False
    assert "start_black_screen" in result["error"]


async def test_switch_to_full_video_changes_the_mode_without_restarting(daemon):
    """Switch to full video changes the mode without restarting."""
    renderer = FakeRenderer()
    job = _rendering(daemon, mode="black", renderer=renderer)

    result = await daemon.call_handler("switch_to_full_video", "monitor", "mic", True, 9)

    assert result == {"success": True, "device": "/dev/video10", "mode": "full", "audio_input": "monitor"}
    assert job.video_mode == "full"
    assert renderer.modes == ["full"]
    assert private(daemon, "_state").format.flip is True
    assert private(daemon, "_state").audio.sink_input_index == 9


async def test_switch_to_full_video_when_already_full_only_updates_the_audio_source(daemon):
    """Switch to full video when already full only updates the audio source."""
    _rendering(daemon, mode="full")

    result = await daemon.call_handler("switch_to_full_video", "", "", False, 3)

    assert result == {"success": True, "sink_input_index": 3}


async def test_switch_to_full_video_failure_sets_the_error_status(daemon):
    """Switch to full video failure sets the error status."""
    job = _rendering(daemon, mode="black")
    with patch.object(daemon, "_route_audio", side_effect=OSError("pulse gone")):
        result = await daemon.call_handler("switch_to_full_video")

    assert result == {"success": False, "error": "pulse gone"}
    assert job.status == "error"


# ---------------------------------------------------------------------------
# toggle / audio source
# ---------------------------------------------------------------------------


async def test_toggle_video(daemon):
    """Toggle video."""
    assert await daemon.call_handler("toggle_video", True) == {"success": False, "error": "Not currently rendering"}
    renderer = FakeRenderer()
    _rendering(daemon, mode="black", renderer=renderer)

    assert await daemon.call_handler("toggle_video", True) == {
        "success": True,
        "device": "/dev/video10",
        "mode": "full",
        "enabled": True,
    }
    assert (await daemon.call_handler("toggle_video", True))["message"] == "Already in full mode"
    assert (await daemon.call_handler("toggle_video", False))["mode"] == "black"
    assert renderer.modes == ["full", "black"]


async def test_toggle_video_survives_a_failing_renderer(daemon):
    """Toggle video survives a failing renderer."""
    renderer = MagicMock()
    renderer.set_video_mode.side_effect = RuntimeError("gl lost")
    _rendering(daemon, mode="black", renderer=renderer)

    assert await daemon.call_handler("toggle_video", True) == {"success": False, "error": "gl lost"}


async def test_update_audio_source_guards(daemon):
    """Update audio source guards."""
    assert (await daemon.call_handler("update_audio_source", 2))["error"] == "Not currently rendering"
    _rendering(daemon, mode="black")
    assert (await daemon.call_handler("update_audio_source", 2))["error"] == "Not in full video mode"


async def test_update_audio_source_restarts_the_capture_on_the_new_sink_input(daemon):
    """Update audio source restarts the capture on the new sink input."""
    renderer = MagicMock()
    renderer.restart_audio_capture = AsyncMock()
    _rendering(daemon, mode="full", renderer=renderer)

    assert await daemon.call_handler("update_audio_source", 5) == {"success": True, "sink_input_index": 5}
    assert (await daemon.call_handler("update_audio_source", 5))["message"] == "Audio source unchanged"
    assert await daemon.call_handler("update_audio_source", -1) == {"success": True, "sink_input_index": None}

    assert [call.args for call in renderer.restart_audio_capture.await_args_list] == [(5,), (None,)]


async def test_update_audio_source_failure_is_reported(daemon):
    """Update audio source failure is reported."""
    renderer = MagicMock()
    renderer.restart_audio_capture = AsyncMock(side_effect=OSError("parec died"))
    _rendering(daemon, mode="full", renderer=renderer)

    assert await daemon.call_handler("update_audio_source", 5) == {"success": False, "error": "parec died"}


def test_default_audio_source(daemon):
    """Default audio source."""
    ok = SimpleNamespace(returncode=0, stdout="alsa_input.mic\n")
    with patch.object(video.subprocess, "run", return_value=ok) as run:
        assert private(daemon, "_get_default_audio_source")() == "alsa_input.mic"
    assert run.call_args.args[0] == ["pactl", "get-default-source"]
    assert run.call_args.kwargs["check"] is False

    with patch.object(video.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="")):
        assert private(daemon, "_get_default_audio_source")() is None
    for error in (FileNotFoundError("pactl"), subprocess.TimeoutExpired("pactl", 5)):
        with patch.object(video.subprocess, "run", side_effect=error):
            assert private(daemon, "_get_default_audio_source")() is None


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


async def test_stop_video_when_idle(daemon):
    """Stop video when idle."""
    assert await daemon.call_handler("stop_video") == {"success": True, "message": "Not rendering"}


async def test_stop_video_cancels_the_render_task_and_releases_everything(daemon):
    """Stop video cancels the render task and releases everything."""
    renderer = FakeRenderer()
    job = _rendering(daemon, renderer=renderer)
    job.task = asyncio.create_task(_forever())
    private(daemon, "_state").attendees = [{"name": "x"}]

    assert await daemon.call_handler("stop_video") == {"success": True}

    assert job.task is None
    assert job.renderer is None
    assert renderer.stopped == 1
    assert (job.status, job.video_mode, job.device) == ("idle", "black", None)
    assert private(daemon, "_state").attendees == []


async def test_stop_video_survives_a_renderer_that_fails_to_stop(daemon):
    """Stop video survives a renderer that fails to stop."""
    renderer = FakeRenderer()
    renderer.stop_error = RuntimeError("busy")
    job = _rendering(daemon, renderer=renderer)

    assert await daemon.call_handler("stop_video") == {"success": True}
    assert job.renderer is None


async def test_stop_video_does_not_swallow_a_cancellation_of_its_caller(daemon):
    """Stop video does not swallow a cancellation of its caller."""
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue  # ignores the cancel, like a render loop stuck in a driver call

    job = _rendering(daemon)
    job.task = asyncio.create_task(stubborn())
    await real_sleep(0)
    stopping = asyncio.create_task(daemon.call_handler("stop_video"))
    await real_sleep(0.05)

    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stopping, timeout=2)

    release.set()
    await job.task


# ---------------------------------------------------------------------------
# attendees / flip
# ---------------------------------------------------------------------------


async def test_update_attendees_enriches_and_pushes_to_the_renderer(daemon):
    """Update attendees enriches and pushes to the renderer."""
    renderer = FakeRenderer()
    _rendering(daemon, renderer=renderer)
    enriched = [{"name": "Jane", "photo_path": "/p.png"}, {"name": "Bob"}]
    with patch.object(private(daemon, "_slack"), "enrich", AsyncMock(return_value=enriched)):
        result = await daemon.call_handler("update_attendees", json.dumps([{"name": "Jane"}, {"name": "Bob"}]))

    assert result == {"success": True, "count": 2, "photos_found": 1}
    assert private(daemon, "_state").attendees == enriched
    assert renderer.attendees == enriched
    assert await daemon.call_handler("get_attendees") == {"success": True, "count": 2, "attendees": enriched}


async def test_update_attendees_rejects_bad_input(daemon):
    """Update attendees rejects bad input."""
    invalid = await daemon.call_handler("update_attendees", "{not json")
    assert invalid["success"] is False
    assert invalid["error"].startswith("Invalid JSON")
    assert await daemon.call_handler("update_attendees", '{"name": "x"}') == {
        "success": False,
        "error": "Expected JSON array",
    }


async def test_update_attendees_reports_a_failing_lookup(daemon):
    """Update attendees reports a failing lookup."""
    with patch.object(private(daemon, "_slack"), "enrich", AsyncMock(side_effect=RuntimeError("slack down"))):
        result = await daemon.call_handler("update_attendees", "[]")

    assert result == {"success": False, "error": "slack down"}


async def test_set_flip_updates_the_state_and_the_environment(daemon):
    """Set flip updates the state and the environment."""
    assert (await daemon.call_handler("set_flip", True))["flip"] is True
    assert os.environ["FLIP"] == "1"
    assert private(daemon, "_state").format.flip is True

    await daemon.call_handler("set_flip", False)
    assert "FLIP" not in os.environ


# ---------------------------------------------------------------------------
# stats / streaming
# ---------------------------------------------------------------------------


async def test_render_stats_without_streaming(daemon):
    """Render stats without streaming."""
    state = private(daemon, "_state")
    state.stats.start_time = time.time() - 10
    state.stats.frames_rendered = 100

    stats = await daemon.call_handler("get_render_stats")

    assert stats["status"] == "idle"
    assert stats["resolution"] == "1920x1080"
    assert stats["frames_rendered"] == 100
    assert stats["render_duration"] >= 10
    assert stats["streaming_port"] is None
    assert "streaming" not in stats
    assert (await daemon.get_service_status()).keys() == stats.keys()


async def test_render_stats_include_the_webrtc_pipeline_stats(daemon):
    """Render stats include the webrtc pipeline stats."""
    pipeline = MagicMock(spec=video.IntelStreamingPipeline)
    pipeline.get_stats.return_value = {"fps": 30}
    stream = private(daemon, "_stream")
    stream.pipeline, stream.mode = pipeline, "webrtc"

    stats = await daemon.call_handler("get_render_stats")

    assert stats["streaming"] == {"fps": 30}
    assert (stats["streaming_mode"], stats["streaming_port"]) == ("webrtc", 8765)


async def test_render_stats_skip_the_mjpeg_server_and_survive_a_failing_pipeline(daemon):
    """Render stats skip the mjpeg server and survive a failing pipeline."""
    stream = private(daemon, "_stream")
    stream.pipeline, stream.mode = MagicMock(spec=video.MJPEGStreamServer), "mjpeg"
    assert "streaming" not in await daemon.call_handler("get_render_stats")

    failing = MagicMock(spec=video.IntelStreamingPipeline)
    failing.get_stats.side_effect = RuntimeError("gst")
    stream.pipeline = failing
    assert "streaming" not in await daemon.call_handler("get_render_stats")


async def test_service_stats(daemon):
    """Service stats."""
    stats = await daemon.get_service_stats()

    assert stats["status"] == "idle"
    assert stats["test_mode"] is False
    assert stats["attendees_count"] == 0


async def test_start_and_stop_webrtc_streaming(daemon):
    """Start and stop webrtc streaming."""
    pipeline = MagicMock()
    with (
        patch.object(video, "IntelStreamingPipeline", return_value=pipeline),
        patch.object(video, "StreamConfig") as config,
    ):
        started = await daemon.call_handler("start_streaming", "/dev/video11", "webrtc", 9000)
        again = await daemon.call_handler("start_streaming")

    assert started == {"success": True, "mode": "webrtc", "port": 9000}
    assert again == {"success": False, "error": "Streaming already active"}
    pipeline.start.assert_called_once_with(mode="webrtc")
    assert config.call_args.kwargs["v4l2_device"] == "/dev/video11"
    assert config.call_args.kwargs["signaling_port"] == 9000

    assert await daemon.call_handler("stop_streaming") == {"success": True}
    pipeline.stop.assert_called_once_with()
    assert private(daemon, "_stream").pipeline is None
    assert await daemon.call_handler("stop_streaming") == {"success": True, "message": "Not streaming"}


async def test_start_mjpeg_streaming(daemon):
    """Start mjpeg streaming."""
    server = MagicMock()
    server.start = AsyncMock()
    with patch.object(video, "MJPEGStreamServer", return_value=server) as factory:
        result = await daemon.call_handler("start_streaming", "", "mjpeg", 9001)

    assert result == {"success": True, "mode": "mjpeg", "port": 9001}
    factory.assert_called_once_with(port=9001, width=640, height=360)
    server.start.assert_awaited_once()


async def test_start_streaming_failure_clears_the_mode(daemon):
    """Start streaming failure clears the mode."""
    with patch.object(video, "IntelStreamingPipeline", side_effect=RuntimeError("no gst")):
        result = await daemon.call_handler("start_streaming")

    assert result == {"success": False, "error": "no gst"}
    assert private(daemon, "_stream").mode is None


async def test_stop_streaming_failure_is_reported(daemon):
    """Stop streaming failure is reported."""
    pipeline = MagicMock()
    pipeline.stop.side_effect = RuntimeError("stuck")
    private(daemon, "_stream").pipeline = pipeline

    assert await daemon.call_handler("stop_streaming") == {"success": False, "error": "stuck"}


# ---------------------------------------------------------------------------
# render loop
# ---------------------------------------------------------------------------


async def test_render_loop_streams_with_the_waiting_placeholder_and_cleans_up(daemon):
    """Render loop streams with the waiting placeholder and cleans up."""
    state = private(daemon, "_state")
    job = _rendering(daemon, mode="black")
    state.audio.input = "monitor"
    state.audio.sink_input_index = 3

    await private(daemon, "_render_loop")()

    assert job.renderer is None  # released in the finally block
    assert job.status == "rendering"


async def test_render_loop_configures_the_renderer(daemon):
    """Render loop configures the renderer."""
    captured = []
    real_stop = FakeRenderer.stop_async

    async def capture_stop(renderer):
        captured.append(renderer)
        await real_stop(renderer)

    state = private(daemon, "_state")
    _rendering(daemon, mode="black")
    state.format.width, state.format.height = 1280, 720
    state.audio.input, state.audio.sink_input_index = "monitor", 3
    state.attendees = [{"name": "Jane"}, {}]
    with patch.object(FakeRenderer, "stop_async", capture_stop):
        await private(daemon, "_render_loop")()

    assert len(captured) == 1
    renderer = captured[0]
    assert renderer.init["config"].name == "720p"
    assert (renderer.init["audio_source"], renderer.init["sink_input_index"]) == ("monitor", 3)
    assert renderer.modes == ["black"]
    call = renderer.stream_calls[0]
    assert [a.name for a in call["attendees"]] == ["Jane", "Unknown"]
    assert (call["video_device"], call["loop"]) == ("/dev/video10", True)


async def test_render_loop_uses_a_placeholder_attendee_and_the_default_config(daemon):
    """Render loop uses a placeholder attendee and the default config."""
    captured = []
    real_stream = FakeRenderer.stream_realtime

    async def capture_stream(renderer, **kwargs):
        captured.append(renderer)
        await real_stream(renderer, **kwargs)

    _rendering(daemon, mode="full")
    with patch.object(FakeRenderer, "stream_realtime", capture_stream):
        await private(daemon, "_render_loop")()

    assert len(captured) == 1
    renderer = captured[0]
    assert renderer.init["config"].name == "1080p"
    assert [a.name for a in renderer.stream_calls[0]["attendees"]] == ["Waiting for participants..."]


async def test_render_loop_error_sets_the_error_status(daemon):
    """Render loop error sets the error status."""
    job = _rendering(daemon)
    with patch.object(FakeRenderer, "stream_error", RuntimeError("v4l2 gone")):
        await private(daemon, "_render_loop")()

    assert job.status == "error"
    assert job.renderer is None


async def test_render_loop_cancellation_propagates_and_releases_the_renderer(daemon):
    """Render loop cancellation propagates and releases the renderer."""
    job = _rendering(daemon)
    with (
        patch.object(FakeRenderer, "stream_error", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        await private(daemon, "_render_loop")()

    assert job.renderer is None


async def test_render_loop_survives_a_renderer_that_fails_to_stop(daemon):
    """Render loop survives a renderer that fails to stop."""
    job = _rendering(daemon)
    with patch.object(FakeRenderer, "stop_async", AsyncMock(side_effect=RuntimeError("busy"))):
        await private(daemon, "_render_loop")()

    assert job.renderer is None


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------


async def test_health_check(daemon):
    """Health check."""
    unhealthy = await daemon.health_check()
    assert unhealthy["healthy"] is False
    assert unhealthy["message"] == "Video daemon idle"

    daemon.is_running = True
    set_private(daemon, "_bus", object())
    _rendering(daemon, device="/nonexistent/video99")
    health = await daemon.health_check()
    assert health["healthy"] is True
    assert health["checks"]["rendering"] is True
    assert health["checks"]["device_exists"] is False


async def test_system_wake_stops_a_render_in_progress(daemon):
    """System wake stops a render in progress."""
    job = _rendering(daemon)

    await daemon.on_system_wake()

    assert job.status == "idle"


async def test_startup_creates_the_device_when_asked():
    """Startup creates the device when asked."""
    daemon = _daemon(create_device=True)
    with patch.object(video, "setup_v4l2_device", return_value="/dev/video42") as setup:
        await daemon.startup()

    setup.assert_called_once_with(1920, 1080)
    assert private(daemon, "_state").job.device == "/dev/video42"
    assert daemon.is_running is True


async def test_startup_survives_device_and_dbus_failures():
    """Startup survives device and dbus failures."""
    daemon = VideoDaemon(enable_dbus=True, create_device=True)
    with (
        patch.object(video, "setup_v4l2_device", side_effect=OSError("modprobe failed")),
        patch.object(daemon, "start_dbus", AsyncMock(return_value=False)),
    ):
        await daemon.startup()

    assert daemon.is_running is True
    assert private(daemon, "_state").job.device is None


async def test_run_daemon_updates_the_frame_rate_until_shutdown(daemon):
    """Run daemon updates the frame rate until shutdown."""
    state = private(daemon, "_state")
    _rendering(daemon)
    state.stats.start_time = time.time() - 10
    state.stats.frames_rendered = 300

    async def quick_sleep(_seconds):
        await real_sleep(0)
        set_private(daemon, "_shutdown_requested", True)

    with patch.object(video.asyncio, "sleep", quick_sleep):
        await daemon.run_daemon()

    assert 25 < state.stats.frame_rate < 31


async def test_run_daemon_lets_cancellation_through():
    """Run daemon lets cancellation through."""
    daemon = _daemon()
    running = asyncio.create_task(daemon.run_daemon())
    await real_sleep(0.05)

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, timeout=2)
    assert running.cancelled()


async def test_shutdown_stops_the_render_and_releases_the_device():
    """Shutdown stops the render and releases the device."""
    daemon = VideoDaemon(enable_dbus=True)
    daemon.is_running = True
    job = _rendering(daemon)
    with (
        patch.object(daemon, "stop_dbus", AsyncMock()) as stop_dbus,
        patch.object(video, "cleanup_device") as cleanup,
    ):
        await daemon.shutdown()

    assert job.status == "idle"
    assert daemon.is_running is False
    assert stop_dbus.await_count >= 1
    cleanup.assert_called_once_with()


async def test_cancelling_the_daemon_runs_shutdown():
    """Cancelling the daemon runs shutdown."""
    daemon = _daemon()
    with patch.object(video, "cleanup_device") as cleanup:
        running = asyncio.create_task(private(daemon, "_run")())
        await real_sleep(0.1)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=5)

    cleanup.assert_called_once_with()
    assert daemon.is_running is False


# ---------------------------------------------------------------------------
# renderer
# ---------------------------------------------------------------------------


async def test_restart_audio_capture_stops_the_old_capture_and_starts_a_new_one():
    """Restart audio capture stops the old capture and starts a new one."""
    renderer = renderer_module.DaemonRenderer(sink_input_index=1)
    capture = MagicMock()
    capture.stop = AsyncMock()
    renderer.__dict__["_audio_capture"] = capture

    await renderer.restart_audio_capture(8)

    capture.stop.assert_awaited_once()
    assert private(renderer, "_sink_input_index") == 8
    assert renderer.audio_capture_starts == 1


async def test_restart_audio_capture_without_a_running_capture_just_starts_one():
    """Restart audio capture without a running capture just starts one."""
    renderer = renderer_module.DaemonRenderer()

    await renderer.restart_audio_capture(None)

    assert private(renderer, "_sink_input_index") is None
    assert renderer.audio_capture_starts == 1


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def _client(connected=True):
    client = MagicMock()
    client.connect = AsyncMock(return_value=connected)
    client.disconnect = AsyncMock()
    client.get_status = AsyncMock(return_value={"status": "idle"})
    client.shutdown = AsyncMock(return_value={"success": True})
    client.call_method = AsyncMock(return_value={"success": True})
    return client


async def test_check_status_prints_the_daemon_status(capsys):
    """Check status prints the daemon status."""
    client = _client()
    with patch.object(video, "get_client", return_value=client) as factory:
        assert await video.check_status() is True

    factory.assert_called_once_with("video")
    assert json.loads(capsys.readouterr().out) == {"status": "idle"}
    client.disconnect.assert_awaited_once()


async def test_stop_daemon_calls_shutdown(capsys):
    """Stop daemon calls shutdown."""
    client = _client()
    with patch.object(video, "get_client", return_value=client):
        assert await video.stop_daemon() is True

    client.shutdown.assert_awaited_once()
    assert json.loads(capsys.readouterr().out) == {"success": True}


async def test_start_and_stop_video_cli_send_the_positional_dbus_arguments():
    """Start and stop video cli send the positional dbus arguments."""
    client = _client()
    with patch.object(video, "get_client", return_value=client):
        assert await video.start_video_cli("/dev/video10", "", "mic", True) is True
        assert await video.stop_video_cli() is True

    assert [call.args for call in client.call_method.await_args_list] == [
        ("start_video", ["/dev/video10", "", "mic", 1920, 1080, True]),
        ("stop_video", []),
    ]


async def test_cli_reports_a_daemon_that_is_not_running(capsys):
    """Cli reports a daemon that is not running."""
    with patch.object(video, "get_client", return_value=_client(connected=False)):
        assert await video.check_status() is False
    assert "Video daemon is not running" in capsys.readouterr().out


async def test_cli_reports_a_failing_call(capsys):
    """Cli reports a failing call."""
    client = _client()
    client.get_status = AsyncMock(side_effect=RuntimeError("bus error"))
    with patch.object(video, "get_client", return_value=client):
        assert await video.check_status() is False

    out = capsys.readouterr().out
    assert "Error: bus error" in out
    assert "Video daemon is not running" in out
