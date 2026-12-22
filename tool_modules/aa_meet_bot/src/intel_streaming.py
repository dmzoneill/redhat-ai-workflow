"""Intel Zero-Copy Streaming Pipeline.

Provides efficient video streaming using Intel iGPU hardware:
- OpenCL rendering (Xe cores)
- VA-API H.264 encoding (Quick Sync)
- WebRTC streaming to browsers/VSCode

Architecture:
    OpenCL Render -> VA Surface (zero-copy) -> VAAPI H.264 -> WebRTC/RTP
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .intel_streaming_config import (
    StreamConfig,
    build_pipeline_string,
    get_encoder_element,
    get_rtp_payloader,
)
from .intel_streaming_mjpeg import MJPEGStreamServer

logger = logging.getLogger(__name__)

_GST_MODULES: dict[str, Any] = {}
try:
    import gi

    gi.require_version("Gst", "1.0")
    gi.require_version("GstApp", "1.0")
    gi.require_version("GstWebRTC", "1.0")
    gi.require_version("GstSdp", "1.0")
    from gi.repository import GLib, Gst, GstApp, GstSdp, GstWebRTC

    Gst.init(None)
    _GST_MODULES.update(
        {
            "GLib": GLib,
            "Gst": Gst,
            "GstApp": GstApp,
            "GstSdp": GstSdp,
            "GstWebRTC": GstWebRTC,
        }
    )
    _GST_AVAILABLE = True
except (ImportError, ValueError) as exc:
    logger.warning("GStreamer not available: %s", exc)
    _GST_AVAILABLE = False

_WS_DEPS: dict[str, Any] = {}
try:
    from websockets import serve as _imported_ws_serve

    _WS_DEPS["serve"] = _imported_ws_serve
    _WS_AVAILABLE = True
except ImportError:
    logger.warning("websockets not available, WebRTC signaling disabled")
    _WS_AVAILABLE = False


@dataclass
class _RuntimeState:
    """Mutable runtime counters and GLib loop handles for IntelStreamingPipeline."""

    running: bool = False
    frame_count: int = 0
    start_time: int = 0
    loop: Any = None
    loop_thread: threading.Thread | None = None
    on_stats: Callable[..., Any] | None = None


@dataclass
class _SignalingState:
    """Mutable WebRTC signaling state for IntelStreamingPipeline."""

    peers: dict[str, Any] = field(default_factory=dict)
    server: Any = None
    task: asyncio.Task[None] | None = None
    local_sdp: str | None = None
    ice_candidates: list[dict[str, Any]] = field(default_factory=list)


class IntelStreamingPipeline:
    """Zero-copy streaming pipeline using Intel iGPU.

    Supports multiple output modes:
    - WebRTC (for browser/VSCode preview)
    - RTP (for network streaming)
    - v4l2 (for Google Meet, optional)
    """

    def __init__(self, config: StreamConfig) -> None:
        if not _GST_AVAILABLE:
            raise RuntimeError("GStreamer not available. Install: dnf install gstreamer1-plugins-bad-free")

        self.config = config
        self.pipeline: Any = None
        self.appsrc: Any = None
        self.webrtcbin: Any = None
        self._runtime = _RuntimeState()
        self._signaling = _SignalingState()

    def _get_encoder_element(self) -> str:
        """Get the appropriate encoder element based on config."""
        return get_encoder_element(self.config)

    def _get_rtp_payloader(self) -> str:
        """Get the RTP payloader for the codec."""
        return get_rtp_payloader(self.config)

    def _build_pipeline(self, mode: str = "webrtc") -> str:
        """Build GStreamer pipeline string for 'webrtc', 'rtp', or 'both'."""
        return build_pipeline_string(self.config, mode)

    def _configure_appsrc(self) -> None:
        """Locate and configure appsrc when not reading from v4l2."""
        gst = _GST_MODULES["Gst"]
        self.appsrc = self.pipeline.get_by_name("src")
        if self.appsrc:
            self.appsrc.set_property("format", gst.Format.TIME)
            self.appsrc.set_property("is-live", True)
            self.appsrc.set_property("block", False)
            frame_size = self.config.width * self.config.height * 2
            self.appsrc.set_property("max-bytes", frame_size * 3)
            self.appsrc.set_property("max-buffers", 3)
            self.appsrc.set_property("leaky-type", 2)
        elif not self.config.v4l2_device:
            raise RuntimeError("Failed to get appsrc element")

    def start(self, mode: str = "webrtc") -> None:
        """Start the streaming pipeline ('webrtc', 'rtp', or 'both')."""
        if self._runtime.running:
            logger.warning("Pipeline already running")
            return

        gst = _GST_MODULES["Gst"]
        glib = _GST_MODULES["GLib"]
        pipeline_str = self._build_pipeline(mode)
        logger.info("Starting pipeline: %s", pipeline_str)

        try:
            self.pipeline = gst.parse_launch(pipeline_str)
        except glib.Error as exc:
            logger.error("Failed to create pipeline: %s", exc)
            raise RuntimeError(f"Pipeline creation failed: {exc}") from exc

        self._configure_appsrc()

        self.webrtcbin = self.pipeline.get_by_name("webrtc")
        if self.webrtcbin:
            self._setup_webrtc()

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        bus.connect("message::eos", self._on_eos)
        bus.connect("message::state-changed", self._on_state_changed)

        self._runtime.loop = glib.MainLoop()
        self._runtime.loop_thread = threading.Thread(target=self._runtime.loop.run, daemon=True)
        self._runtime.loop_thread.start()

        ret = self.pipeline.set_state(gst.State.PLAYING)
        if ret == gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Failed to start pipeline")

        self._runtime.running = True
        self._runtime.start_time = glib.get_monotonic_time()
        logger.info("Streaming pipeline started")

        if self.webrtcbin and _WS_AVAILABLE:
            self._signaling.task = asyncio.create_task(self._start_signaling_server())

    def _setup_webrtc(self) -> None:
        """Configure WebRTC bin signals and STUN server."""
        self.webrtcbin.connect("on-negotiation-needed", self._on_negotiation_needed)
        self.webrtcbin.connect("on-ice-candidate", self._on_ice_candidate)
        self.webrtcbin.connect("pad-added", self._on_pad_added)
        self.webrtcbin.set_property("stun-server", "stun://stun.l.google.com:19302")
        logger.info("WebRTC configured")

    def _on_negotiation_needed(self, webrtcbin: Any) -> None:
        """Handle WebRTC negotiation."""
        logger.debug("Negotiation needed")
        gst = _GST_MODULES["Gst"]
        promise = gst.Promise.new_with_change_func(self._on_offer_created, webrtcbin, None)
        webrtcbin.emit("create-offer", None, promise)

    def _on_offer_created(self, promise: Any, webrtcbin: Any, _user_data: Any) -> None:
        """Handle WebRTC SDP offer creation."""
        logger.info("WebRTC offer created callback triggered")
        reply = promise.get_reply()
        if reply is None:
            logger.error("Promise reply is None - offer creation failed")
            return
        offer = reply.get_value("offer")
        if offer is None:
            logger.error("Offer is None in promise reply")
            return
        gst = _GST_MODULES["Gst"]
        local_promise = gst.Promise.new()
        webrtcbin.emit("set-local-description", offer, local_promise)
        local_promise.interrupt()

        sdp_text = offer.sdp.as_text()
        logger.debug("Created offer: %s...", sdp_text[:100])
        self._signaling.local_sdp = sdp_text

    def _on_ice_candidate(self, webrtcbin: Any, mline_index: int, candidate: str) -> None:
        """Handle WebRTC ICE candidate."""
        del webrtcbin
        logger.debug("ICE candidate: %s", candidate)
        self._signaling.ice_candidates.append({"candidate": candidate, "sdpMLineIndex": mline_index})

    def _on_pad_added(self, webrtcbin: Any, pad: Any) -> None:
        """Handle new pad on webrtcbin."""
        del webrtcbin
        logger.debug("Pad added: %s", pad.get_name())

    def _on_error(self, bus: Any, message: Any) -> None:
        """Handle GStreamer bus error."""
        del bus
        err, debug = message.parse_error()
        logger.error("Pipeline error: %s", err.message)
        logger.debug("Debug info: %s", debug)

    def _on_eos(self, bus: Any, message: Any) -> None:
        """Handle GStreamer end-of-stream."""
        del bus, message
        logger.info("End of stream")
        self.stop()

    def _on_state_changed(self, bus: Any, message: Any) -> None:
        """Handle GStreamer pipeline state changes."""
        del bus
        if message.src == self.pipeline:
            old, new, _pending = message.parse_state_changed()
            logger.debug("Pipeline state: %s -> %s", old.value_nick, new.value_nick)

    def _push_gst_buffer(self, buf: Any, timestamp_ns: int | None, label: str) -> bool:
        """Timestamp and push a prepared GStreamer buffer to appsrc."""
        gst = _GST_MODULES["Gst"]
        glib = _GST_MODULES["GLib"]
        if timestamp_ns is None:
            timestamp_ns = (glib.get_monotonic_time() - self._runtime.start_time) * 1000
        buf.pts = timestamp_ns
        buf.dts = timestamp_ns
        buf.duration = gst.SECOND // self.config.framerate

        ret = self.appsrc.emit("push-buffer", buf)
        if ret != gst.FlowReturn.OK:
            logger.warning("Failed to push %s buffer: %s", label, ret)
            return False

        self._runtime.frame_count += 1
        return True

    def push_frame(self, frame: np.ndarray, timestamp_ns: int | None = None) -> bool:
        """Push a BGRA numpy frame of shape (height, width, 4) to the pipeline."""
        if not self._runtime.running or not self.appsrc:
            return False

        if frame.dtype != np.uint8:
            frame = frame.astype(np.uint8)
        if not frame.flags["C_CONTIGUOUS"]:
            frame = np.ascontiguousarray(frame)

        gst = _GST_MODULES["Gst"]
        data = frame.tobytes()
        buf = gst.Buffer.new_allocate(None, len(data), None)
        buf.fill(0, data)
        return self._push_gst_buffer(buf, timestamp_ns, "BGRA")

    def push_frame_bgr(self, frame_bgr: np.ndarray) -> bool:
        """Push a BGR numpy frame of shape (height, width, 3) after converting to BGRA."""
        height, width = frame_bgr.shape[:2]
        frame_bgra = np.zeros((height, width, 4), dtype=np.uint8)
        frame_bgra[:, :, :3] = frame_bgr
        frame_bgra[:, :, 3] = 255
        return self.push_frame(frame_bgra)

    def push_frame_yuyv(self, frame_yuyv: np.ndarray | bytes, timestamp_ns: int | None = None) -> bool:
        """Push a YUYV frame directly to the pipeline."""
        if not self._runtime.running or not self.appsrc:
            return False

        if isinstance(frame_yuyv, np.ndarray):
            if not frame_yuyv.flags["C_CONTIGUOUS"]:
                frame_yuyv = np.ascontiguousarray(frame_yuyv)
            data = frame_yuyv.tobytes()
        else:
            data = bytes(frame_yuyv)

        gst = _GST_MODULES["Gst"]
        buf = gst.Buffer.new_wrapped(data)
        return self._push_gst_buffer(buf, timestamp_ns, "YUYV")

    def stop(self) -> None:
        """Stop the streaming pipeline and clean up background tasks."""
        if not self._runtime.running:
            return

        self._runtime.running = False

        if self._signaling.server:
            self._signaling.server.close()

        if self._signaling.task and not self._signaling.task.done():
            self._signaling.task.cancel()
        self._signaling.task = None

        if self.appsrc:
            self.appsrc.emit("end-of-stream")

        if self.pipeline:
            self.pipeline.set_state(_GST_MODULES["Gst"].State.NULL)

        if self._runtime.loop:
            self._runtime.loop.quit()

        logger.info("Pipeline stopped. Frames processed: %s", self._runtime.frame_count)

    def get_stats(self) -> dict[str, Any]:
        """Get streaming statistics."""
        glib = _GST_MODULES["GLib"]
        elapsed = (glib.get_monotonic_time() - self._runtime.start_time) / 1_000_000 if self._runtime.start_time else 0
        fps = self._runtime.frame_count / elapsed if elapsed > 0 else 0

        return {
            "running": self._runtime.running,
            "frames": self._runtime.frame_count,
            "elapsed_seconds": elapsed,
            "fps": fps,
            "encoder": self._get_encoder_element(),
            "resolution": f"{self.config.width}x{self.config.height}",
            "bitrate_kbps": self.config.bitrate,
        }

    def _apply_sdp_answer(self, sdp: str) -> None:
        """Apply a remote WebRTC SDP answer to webrtcbin."""
        gst = _GST_MODULES["Gst"]
        gst_sdp = _GST_MODULES["GstSdp"]
        gst_webrtc = _GST_MODULES["GstWebRTC"]
        _res, sdpmsg = gst_sdp.SDPMessage.new()
        gst_sdp.sdp_message_parse_buffer(bytes(sdp, "utf-8"), sdpmsg)
        answer = gst_webrtc.WebRTCSessionDescription.new(gst_webrtc.WebRTCSDPType.ANSWER, sdpmsg)
        promise = gst.Promise.new()
        self.webrtcbin.emit("set-remote-description", answer, promise)
        promise.interrupt()
        logger.info("Set remote description from answer")

    async def _handle_signaling_message(self, websocket: Any, client_id: int, raw_message: str) -> None:
        """Handle a single JSON signaling message from a WebRTC client."""
        data = json.loads(raw_message)
        msg_type = data.get("type")

        if msg_type == "request_offer":
            logger.info("Client %s requested offer, have SDP: %s", client_id, bool(self._signaling.local_sdp))
            if self._signaling.local_sdp:
                logger.info("Sending offer to client %s", client_id)
                await websocket.send(json.dumps({"type": "offer", "sdp": self._signaling.local_sdp}))
                logger.info("Sending %s ICE candidates", len(self._signaling.ice_candidates))
                for candidate in self._signaling.ice_candidates:
                    await websocket.send(json.dumps({"type": "ice-candidate", **candidate}))
            else:
                logger.warning("No SDP offer available yet for client %s", client_id)
            return

        if msg_type == "answer":
            sdp = data.get("sdp")
            if sdp and self.webrtcbin:
                self._apply_sdp_answer(sdp)
            return

        if msg_type == "ice-candidate":
            candidate = data.get("candidate")
            sdp_mline_index = data.get("sdpMLineIndex", 0)
            if candidate and self.webrtcbin:
                self.webrtcbin.emit("add-ice-candidate", sdp_mline_index, candidate)

    async def _start_signaling_server(self) -> None:
        """Start WebSocket signaling server for WebRTC."""
        ws_serve = _WS_DEPS.get("serve")
        if not _WS_AVAILABLE or ws_serve is None:
            logger.warning("WebSocket not available, skipping signaling server")
            return

        self._signaling.ice_candidates = []

        async def handle_client(websocket: Any, path: str = "") -> None:
            del path
            client_id = id(websocket)
            logger.info("WebRTC client connected: %s", client_id)
            try:
                async for message in websocket:
                    await self._handle_signaling_message(websocket, client_id, message)
            except (OSError, ValueError, RuntimeError) as exc:
                logger.error("Signaling error: %s", exc)
            finally:
                logger.info("WebRTC client disconnected: %s", client_id)

        try:
            self._signaling.server = await ws_serve(
                handle_client,
                self.config.signaling_host,
                self.config.signaling_port,
            )
            logger.info(
                "WebRTC signaling server started on %s:%s",
                self.config.signaling_host,
                self.config.signaling_port,
            )
            await self._signaling.server.wait_closed()
        except (OSError, RuntimeError) as exc:
            logger.error("Signaling server error: %s", exc)

    @property
    def is_running(self) -> bool:
        """Return whether the streaming pipeline is currently running."""
        return self._runtime.running

    @property
    def signaling_task(self) -> asyncio.Task[None] | None:
        """Return the active WebRTC signaling background task, if any."""
        return self._signaling.task


def create_intel_pipeline(
    width: int = 1920,
    height: int = 1080,
    framerate: int = 30,
    flip: bool = False,
    v4l2_device: str | None = None,
) -> IntelStreamingPipeline:
    """Create an Intel streaming pipeline with optimal VA-API H.264 settings."""
    config = StreamConfig(
        width=width,
        height=height,
        framerate=framerate,
        flip=flip,
        v4l2_device=v4l2_device,
        encoder="va",
        codec="h264",
        bitrate=4000,
    )
    return IntelStreamingPipeline(config)


__all__ = [
    "IntelStreamingPipeline",
    "MJPEGStreamServer",
    "StreamConfig",
    "create_intel_pipeline",
]
