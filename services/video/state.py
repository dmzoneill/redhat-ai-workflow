"""State and request types for the video daemon."""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from services.video.renderer import DaemonRenderer
    from tool_modules.aa_meet_bot.src.intel_streaming import IntelStreamingPipeline, MJPEGStreamServer


class VideoOptions(TypedDict, total=False):
    """Optional settings of the video daemon (keyword arguments of ``VideoDaemon``)."""

    create_device: bool  # the daemon creates the v4l2 device itself
    default_flip: bool  # initial horizontal flip
    test_mode: bool  # use the default microphone and speakers


@dataclass
class StartVideoRequest:
    """Arguments of the ``start_video`` D-Bus call, in the order the callers send them."""

    device: str
    audio_input: str = ""
    audio_output: str = ""
    width: int = 1920
    height: int = 1080
    flip: bool = False
    sink_input_index: int = -1


@dataclass
class RenderJob:
    """The renderer and where it is in its life."""

    status: str = "idle"  # idle, rendering, error
    device: str | None = None
    video_mode: str | None = None  # "black" (idle/disabled), "full" (AI overlay), None (stopped)
    renderer: "DaemonRenderer | None" = None
    task: asyncio.Task | None = None


@dataclass
class VideoFormat:
    """Frame size and mirroring."""

    width: int = 1920
    height: int = 1080
    flip: bool = False


@dataclass
class AudioRouting:
    """Audio sources for the waveform and for TTS output."""

    input: str | None = None  # sink monitor for the waveform
    output: str | None = None  # source for TTS output
    sink_input_index: int | None = None  # monitor-stream capture from this sink-input


@dataclass
class RenderStats:
    """Frame counters of the current rendering session."""

    frame_rate: float = 0.0
    frames_rendered: int = 0
    start_time: float | None = None


@dataclass
class RenderState:
    """Everything the daemon knows about the current rendering session."""

    job: RenderJob = field(default_factory=RenderJob)
    format: VideoFormat = field(default_factory=VideoFormat)
    audio: AudioRouting = field(default_factory=AudioRouting)
    stats: RenderStats = field(default_factory=RenderStats)
    attendees: list[dict] = field(default_factory=list)


@dataclass
class StreamState:
    """The WebRTC/MJPEG preview stream."""

    mode: str | None = None  # "webrtc", "mjpeg" or None
    port: int = 8765
    pipeline: "IntelStreamingPipeline | MJPEGStreamServer | None" = None
