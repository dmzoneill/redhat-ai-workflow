"""Shared setup for the video daemon tests.

The video daemon imports the renderer package, which needs OpenCV and a GPU stack. It is imported here against a
stand-in ``video_generator`` module so the tests run anywhere. The tests import everything from this module.
"""

import asyncio
import sys
from dataclasses import dataclass
from types import ModuleType

VIDEO_GENERATOR = "tool_modules.aa_meet_bot.src.video_generator"


@dataclass
class FakeVideoConfig:
    """Stand-in for VideoConfig."""

    name: str = "1080p"

    @classmethod
    def hd_720p(cls) -> "FakeVideoConfig":
        """The 720p preset."""
        return cls(name="720p")


@dataclass
class FakeAttendee:
    """Stand-in for Attendee."""

    name: str


class FakeRenderer:
    """Stand-in for RealtimeVideoRenderer that records what the daemon asks of it."""

    stream_error: Exception | None = None  # raised by stream_realtime when set

    def __init__(self, config=None, audio_source=None, sink_input_index=None):
        self.init = {"config": config, "audio_source": audio_source, "sink_input_index": sink_input_index}
        self.modes: list[str] = []
        self.attendees: list[dict] = []
        self.stream_calls: list[dict] = []
        self.stopped = 0
        self.stop_error: Exception | None = None
        self.audio_capture_starts = 0
        self.__dict__["_audio_capture"] = None

    def set_video_mode(self, mode: str) -> None:
        """Record the video mode."""
        self.modes.append(mode)

    def update_attendees(self, attendees: list[dict]) -> None:
        """Record the attendees."""
        self.attendees = attendees

    async def stop_async(self) -> None:
        """Record the stop (and fail when asked to)."""
        self.stopped += 1
        if self.stop_error:
            raise self.stop_error

    async def stream_realtime(self, **kwargs) -> None:
        """Record the call and fail when asked to."""
        self.stream_calls.append(kwargs)
        if self.stream_error:
            raise self.stream_error

    async def _start_audio_capture(self) -> None:
        """Record the audio capture start."""
        self.audio_capture_starts += 1


def _stand_in_module() -> ModuleType:
    module = ModuleType(VIDEO_GENERATOR)
    module.__dict__.update(RealtimeVideoRenderer=FakeRenderer, VideoConfig=FakeVideoConfig, Attendee=FakeAttendee)
    return module


_original = sys.modules.get(VIDEO_GENERATOR)
sys.modules[VIDEO_GENERATOR] = _stand_in_module()
try:
    from services.video import daemon as video
    from services.video import renderer as renderer_module
    from services.video import slack_lookup
    from services.video.state import RenderState, StartVideoRequest, StreamState
finally:
    # Only the stand-in is taken out again: dropping modules imported meanwhile would load C extensions twice.
    if _original is None:
        del sys.modules[VIDEO_GENERATOR]
    else:
        sys.modules[VIDEO_GENERATOR] = _original

real_sleep = asyncio.sleep

__all__ = [
    "FakeAttendee",
    "FakeRenderer",
    "FakeVideoConfig",
    "RenderState",
    "StartVideoRequest",
    "StreamState",
    "private",
    "real_sleep",
    "renderer_module",
    "set_private",
    "slack_lookup",
    "video",
]


def private(obj, name):
    """Read a private attribute by name (tests only)."""
    return getattr(obj, name)


def set_private(obj, name, value):
    """Set an attribute by name (tests only)."""
    setattr(obj, name, value)
