"""Configuration and GStreamer pipeline string builders for Intel Zero-Copy Streaming."""

from __future__ import annotations

import logging
from typing import NamedTuple

logger = logging.getLogger(__name__)

_ENCODERS: dict[tuple[str, str], str] = {
    ("h264", "va"): "vah264enc",
    ("h264", "qsv"): "qsvh264enc",
    ("h265", "va"): "vah265enc",
    ("h265", "qsv"): "qsvh265enc",
    ("av1", "va"): "vaav1enc",
    ("av1", "qsv"): "qsvav1enc",
}

_PAYLOADERS: dict[str, str] = {
    "h264": "rtph264pay",
    "h265": "rtph265pay",
    "av1": "rtpav1pay",
}


class StreamConfig(NamedTuple):
    """Configuration for the Intel zero-copy streaming pipeline."""

    width: int = 1920
    height: int = 1080
    framerate: int = 30
    bitrate: int = 4000
    encoder: str = "va"
    codec: str = "h264"
    signaling_port: int = 8765
    rtp_host: str = "127.0.0.1"
    rtp_port: int = 5000
    v4l2_device: str | None = None
    flip: bool = False
    input_format: str = "bgra"
    signaling_host: str = "127.0.0.1"


def get_encoder_element(config: StreamConfig) -> str:
    """Return the GStreamer hardware encoder element for the configured codec/encoder."""
    element = _ENCODERS.get((config.codec, config.encoder))
    if not element:
        logger.warning(
            "Unknown encoder combo %s/%s, falling back to vah264enc",
            config.codec,
            config.encoder,
        )
        return "vah264enc"
    return element


def get_rtp_payloader(config: StreamConfig) -> str:
    """Return the GStreamer RTP payloader element for the configured codec."""
    return _PAYLOADERS.get(config.codec, "rtph264pay")


def _build_input_stage(config: StreamConfig) -> list[str]:
    """Build the GStreamer source and optional flip pipeline elements."""
    w, h, fps = config.width, config.height, config.framerate
    if config.v4l2_device:
        src = (
            f"v4l2src device={config.v4l2_device} ! "
            f"video/x-raw,format=YUY2,width={w},height={h},framerate={fps}/1 ! "
            "videoconvert"
        )
        parts = [src]
    elif config.input_format == "yuyv":
        src = (
            "appsrc name=src format=time is-live=true do-timestamp=true "
            f'caps="video/x-raw,format=YUY2,width={w},height={h},framerate={fps}/1"'
        )
        parts = [src]
    else:
        src = (
            "appsrc name=src format=time is-live=true do-timestamp=true "
            f'caps="video/x-raw,format=BGRA,width={w},height={h},framerate={fps}/1"'
        )
        parts = [src]

    if config.flip:
        parts.append("videoflip method=horizontal-flip")
    return parts


def _build_encode_stage(config: StreamConfig, encoder: str) -> list[str]:
    """Build color-conversion, hardware-encoder, and H.264 profile elements."""
    parts: list[str] = []
    if config.encoder == "va":
        parts.append("vapostproc ! video/x-raw(memory:VAMemory),format=NV12")
    else:
        parts.append("videoconvert ! video/x-raw,format=NV12")

    bitrate = config.bitrate
    if encoder.startswith("va"):
        parts.append(f"{encoder} rate-control=cbr bitrate={bitrate} target-percentage=95 cpb-size={bitrate * 2}")
    else:
        parts.append(f"{encoder} bitrate={bitrate} rate-control=cbr low-latency=true")

    if config.codec == "h264":
        parts.append("video/x-h264,profile=constrained-baseline")
    return parts


def _build_output_stages(config: StreamConfig, mode: str, payloader: str) -> tuple[list[str], list[str]]:
    """Build main-chain and tee-branch output stages for WebRTC and/or RTP."""
    needs_tee = mode == "both"
    main_parts: list[str] = ["tee name=t"] if needs_tee else []
    branch_parts: list[str] = []
    prefix = "t. ! queue ! " if needs_tee else ""

    if mode in ("webrtc", "both"):
        webrtc_stage = f"{prefix}{payloader} config-interval=1 pt=96 ! webrtcbin name=webrtc bundle-policy=max-bundle"
        (branch_parts if needs_tee else main_parts).append(webrtc_stage)

    if mode in ("rtp", "both"):
        rtp_stage = (
            f"{prefix}{payloader} config-interval=1 pt=96 ! udpsink host={config.rtp_host} port={config.rtp_port}"
        )
        (branch_parts if needs_tee else main_parts).append(rtp_stage)

    return main_parts, branch_parts


def build_pipeline_string(config: StreamConfig, mode: str = "webrtc") -> str:
    """Build a complete GStreamer pipeline launch string for the given mode ('webrtc', 'rtp', or 'both')."""
    encoder = get_encoder_element(config)
    payloader = get_rtp_payloader(config)

    main_parts = _build_input_stage(config) + _build_encode_stage(config, encoder)
    out_main, branch_parts = _build_output_stages(config, mode, payloader)
    main_parts.extend(out_main)

    pipeline = " ! ".join(main_parts)
    if branch_parts:
        pipeline += " " + " ".join(branch_parts)
    return pipeline
