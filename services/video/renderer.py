"""The video daemon's renderer: the realtime renderer plus a public way to re-point its audio capture."""

from tool_modules.aa_meet_bot.src.video_generator import RealtimeVideoRenderer, VideoConfig


class DaemonRenderer(RealtimeVideoRenderer):
    """RealtimeVideoRenderer whose waveform can be moved to another sink-input while it renders."""

    def __init__(
        self,
        config: VideoConfig | None = None,
        audio_source: str | None = None,
        sink_input_index: int | None = None,
    ):
        super().__init__(config=config, audio_source=audio_source, sink_input_index=sink_input_index)
        self._sink_input_index = sink_input_index

    async def restart_audio_capture(self, sink_input_index: int | None) -> None:
        """Stop the current audio capture and start one on the given sink-input (None: use the audio source)."""
        if self._audio_capture:
            await self._audio_capture.stop()
        self._sink_input_index = sink_input_index
        await self._start_audio_capture()
