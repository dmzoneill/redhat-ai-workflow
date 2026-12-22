"""MJPEG HTTP preview server for Intel Zero-Copy Streaming."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

_MJPEG_DEPS: dict[str, Any] = {}
try:
    from aiohttp import web as _imported_web

    _MJPEG_DEPS["web"] = _imported_web
except ImportError:
    logger.warning("aiohttp not available, MJPEG server disabled")

try:
    import cv2 as _imported_cv2

    _MJPEG_DEPS["cv2"] = _imported_cv2
except ImportError:
    pass


class _FrameStore:
    """Thread-safe container for the most recent JPEG frame."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame: bytes | None = None

    def get(self) -> bytes | None:
        """Return the latest encoded JPEG frame bytes."""
        with self._lock:
            return self._frame

    def set(self, frame: bytes) -> None:
        """Store new encoded JPEG frame bytes."""
        with self._lock:
            self._frame = frame


class MJPEGStreamServer:
    """Simple MJPEG HTTP server for browser preview."""

    def __init__(
        self,
        port: int = 8766,
        width: int = 640,
        height: int = 360,
        host: str = "127.0.0.1",
    ) -> None:
        self.port = port
        self.width = width
        self.height = height
        self._host = host
        self._running = False
        self._frames = _FrameStore()
        self._server: Any = None

    async def start(self) -> None:
        """Start the MJPEG HTTP server."""
        web_mod = _MJPEG_DEPS.get("web")
        if web_mod is None:
            raise RuntimeError("aiohttp is required for MJPEGStreamServer")

        app = web_mod.Application()
        app.router.add_get("/stream.mjpeg", self._handle_stream)
        app.router.add_get("/snapshot.jpg", self._handle_snapshot)
        app.router.add_get("/stats", self._handle_stats)

        runner = web_mod.AppRunner(app)
        await runner.setup()
        self._server = web_mod.TCPSite(runner, self._host, self.port)
        await self._server.start()

        self._running = True
        logger.info("MJPEG server started on %s:%s", self._host, self.port)

    async def _handle_stream(self, request: Any) -> Any:
        """Handle MJPEG multipart stream request."""
        web_mod = _MJPEG_DEPS["web"]
        response = web_mod.StreamResponse()
        response.content_type = "multipart/x-mixed-replace; boundary=frame"
        await response.prepare(request)

        while self._running:
            frame_data = self._frames.get()
            if frame_data:
                await response.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame_data + b"\r\n")
            await asyncio.sleep(1 / 30)

        return response

    async def _handle_snapshot(self, request: Any) -> Any:
        """Handle single-frame JPEG snapshot request."""
        del request
        web_mod = _MJPEG_DEPS["web"]
        frame_data = self._frames.get()
        if frame_data:
            return web_mod.Response(body=frame_data, content_type="image/jpeg")
        return web_mod.Response(status=503, text="No frame available")

    async def _handle_stats(self, request: Any) -> Any:
        """Return server stats as JSON."""
        del request
        web_mod = _MJPEG_DEPS["web"]
        return web_mod.json_response(
            {
                "running": self._running,
                "resolution": f"{self.width}x{self.height}",
                "has_frame": self._frames.get() is not None,
            }
        )

    def push_frame(self, frame_bgr: np.ndarray) -> None:
        """Push a BGR frame to the server, encoding to JPEG."""
        cv2_mod = _MJPEG_DEPS.get("cv2")
        if cv2_mod is None:
            raise RuntimeError("opencv-python (cv2) is required for MJPEGStreamServer.push_frame")

        height, width = frame_bgr.shape[:2]
        if width != self.width or height != self.height:
            frame_bgr = cv2_mod.resize(frame_bgr, (self.width, self.height))

        _, jpeg_data = cv2_mod.imencode(".jpg", frame_bgr, [cv2_mod.IMWRITE_JPEG_QUALITY, 80])
        self._frames.set(jpeg_data.tobytes())

    @property
    def is_running(self) -> bool:
        """Return whether the MJPEG server is currently running."""
        return self._running

    @property
    def latest_frame(self) -> bytes | None:
        """Return the most recently encoded JPEG frame bytes."""
        return self._frames.get()

    def stop(self) -> None:
        """Stop the MJPEG server."""
        self._running = False
