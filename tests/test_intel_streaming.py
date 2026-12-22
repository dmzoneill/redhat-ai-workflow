"""Unit tests for Intel Zero-Copy Streaming modules."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from tool_modules.aa_meet_bot.src import intel_streaming, intel_streaming_mjpeg
from tool_modules.aa_meet_bot.src.intel_streaming import (
    IntelStreamingPipeline,
    MJPEGStreamServer,
    StreamConfig,
    create_intel_pipeline,
)
from tool_modules.aa_meet_bot.src.intel_streaming_config import (
    build_pipeline_string,
    get_encoder_element,
    get_rtp_payloader,
)


def test_encoder_and_payloader_selection() -> None:
    """Verify encoder and RTP payloader selection with fallback for unknown combos."""
    assert get_encoder_element(StreamConfig(codec="h264", encoder="va")) == "vah264enc"
    assert get_encoder_element(StreamConfig(codec="h265", encoder="qsv")) == "qsvh265enc"
    assert get_encoder_element(StreamConfig(codec="av1", encoder="va")) == "vaav1enc"
    assert get_encoder_element(StreamConfig(codec="vp9", encoder="unknown")) == "vah264enc"

    assert get_rtp_payloader(StreamConfig(codec="h264")) == "rtph264pay"
    assert get_rtp_payloader(StreamConfig(codec="h265")) == "rtph265pay"
    assert get_rtp_payloader(StreamConfig(codec="av1")) == "rtpav1pay"
    assert get_rtp_payloader(StreamConfig(codec="other")) == "rtph264pay"


def test_build_pipeline_string_modes_and_inputs() -> None:
    """Verify GStreamer pipeline strings for webrtc, rtp, both, yuyv, flip, and v4l2."""
    webrtc_cfg = StreamConfig(width=1280, height=720, framerate=30, flip=True, input_format="yuyv")
    webrtc_str = build_pipeline_string(webrtc_cfg, mode="webrtc")
    assert "format=YUY2,width=1280,height=720,framerate=30/1" in webrtc_str
    assert "videoflip method=horizontal-flip" in webrtc_str
    assert "vapostproc ! video/x-raw(memory:VAMemory),format=NV12" in webrtc_str
    assert "webrtcbin name=webrtc" in webrtc_str
    assert "tee name=t" not in webrtc_str

    both_cfg = StreamConfig(encoder="qsv", codec="h265", rtp_host="127.0.0.1", rtp_port=5004, v4l2_device="/dev/video9")
    both_str = build_pipeline_string(both_cfg, mode="both")
    assert "v4l2src device=/dev/video9" in both_str
    assert "qsvh265enc bitrate=4000 rate-control=cbr low-latency=true" in both_str
    assert "tee name=t" in both_str
    assert "udpsink host=127.0.0.1 port=5004" in both_str
    assert "webrtcbin name=webrtc" in both_str


@pytest.mark.asyncio
async def test_pipeline_start_retains_signaling_task_and_cancels_on_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify start() retains the signaling task reference (S7502) and stop() cancels it."""
    fake_appsrc = MagicMock()
    fake_webrtc = MagicMock()
    fake_bus = MagicMock()
    fake_pipeline = MagicMock()
    fake_pipeline.get_by_name.side_effect = lambda name: fake_appsrc if name == "src" else fake_webrtc
    fake_pipeline.get_bus.return_value = fake_bus
    fake_pipeline.set_state.return_value = "OK"

    fake_gst = SimpleNamespace(
        Format=SimpleNamespace(TIME="TIME"),
        State=SimpleNamespace(PLAYING="PLAYING", NULL="NULL"),
        StateChangeReturn=SimpleNamespace(FAILURE="FAILURE"),
        FlowReturn=SimpleNamespace(OK="OK"),
        SECOND=1_000_000_000,
        parse_launch=MagicMock(return_value=fake_pipeline),
        Buffer=SimpleNamespace(
            new_allocate=MagicMock(return_value=MagicMock()),
            new_wrapped=MagicMock(return_value=MagicMock()),
        ),
    )
    fake_loop = MagicMock()
    fake_glib = SimpleNamespace(
        Error=RuntimeError,
        MainLoop=MagicMock(return_value=fake_loop),
        get_monotonic_time=MagicMock(return_value=1_000_000),
    )

    monkeypatch.setattr(intel_streaming, "_GST_AVAILABLE", True)
    monkeypatch.setattr(intel_streaming, "_WS_AVAILABLE", True)
    monkeypatch.setattr(intel_streaming, "_GST_MODULES", {"Gst": fake_gst, "GLib": fake_glib})

    started = asyncio.Event()

    async def _fake_signaling(self: IntelStreamingPipeline) -> None:
        del self
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(IntelStreamingPipeline, "_start_signaling_server", _fake_signaling)

    pipeline = create_intel_pipeline(width=640, height=360, framerate=30)
    pipeline.start(mode="webrtc")
    await asyncio.wait_for(started.wait(), timeout=2)

    signaling_task = pipeline.signaling_task
    assert isinstance(signaling_task, asyncio.Task)
    assert not signaling_task.done()
    assert pipeline.is_running is True

    fake_appsrc.emit.return_value = "OK"
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    assert pipeline.push_frame_bgr(frame) is True
    assert pipeline.get_stats()["frames"] == 1

    pipeline.stop()
    await asyncio.sleep(0)
    assert signaling_task.cancelled()
    assert pipeline.is_running is False


def test_mjpeg_server_push_frame_and_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MJPEGStreamServer encodes frames via cv2 and stops cleanly."""
    fake_cv2 = SimpleNamespace(
        IMWRITE_JPEG_QUALITY=1,
        resize=lambda img, size: np.zeros((size[1], size[0], 3), dtype=np.uint8),
        imencode=lambda _ext, _img, _params: (True, np.frombuffer(b"fakejpeg", dtype=np.uint8)),
    )
    monkeypatch.setattr(intel_streaming_mjpeg, "_MJPEG_DEPS", {"cv2": fake_cv2})

    server = MJPEGStreamServer(port=8766, width=320, height=180)
    server.push_frame(np.zeros((360, 640, 3), dtype=np.uint8))
    assert server.latest_frame == b"fakejpeg"
    server.stop()
    assert server.is_running is False
