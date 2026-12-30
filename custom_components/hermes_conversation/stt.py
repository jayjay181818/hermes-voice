"""An opaque STT interlock, not a transcription endpoint."""

import asyncio

from homeassistant.components import stt
from pymicro_vad import MicroVad

from .const import LANGUAGES, NAME
from .source import Dot, pipeline_input, require
from .vad import capture


async def async_setup_entry(hass, entry, async_add_entities):
    entry.runtime_data.stt = PrivateSpeech(entry)
    async_add_entities([entry.runtime_data.stt])


class PrivateSpeech(stt.SpeechToTextEntity):
    _attr_name = NAME
    supported_languages = LANGUAGES
    supported_formats = [stt.AudioFormats.WAV]
    supported_codecs = [stt.AudioCodecs.PCM]
    supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
    supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
    supported_channels = [stt.AudioChannels.CHANNEL_MONO]
    # Avoid HA's shorter no-speech timeout; the device or our gate ends audio.
    audio_processing = stt.SpeechAudioProcessing(False, True, True)

    def __init__(self, entry):
        self._attr_unique_id = entry.entry_id + "_gate"
        self.adapter = entry.runtime_data

    async def async_process_audio_stream(self, metadata, stream):
        turn = None
        try:
            source = pipeline_input(self.hass, spoken=True)
            require(source.stt_metadata is metadata and self.check_metadata(metadata))
            dot = Dot(self.adapter, source)
            turn = self.adapter.begin(source, dot=dot)
            pcm = await capture(
                stream, MicroVad(), window=dot.window, on_start=turn.speech_started,
                listen_ms=dot.listen_ms,
            )
            if pcm:
                return stt.SpeechResult(turn.stage(pcm), stt.SpeechResultState.SUCCESS)
        except asyncio.CancelledError:
            if turn:
                turn.revoke()
            raise
        except Exception:
            # Do not let provider errors (or raw frames) escape to pipeline logs.
            pass
        if turn:
            turn.revoke()
        return stt.SpeechResult("", stt.SpeechResultState.SUCCESS)
