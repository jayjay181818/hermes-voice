"""Only Core's in-memory streaming path can redeem a spoken reply."""

import asyncio
import struct

from homeassistant.components import tts
from homeassistant.exceptions import HomeAssistantError

from .const import LANGUAGES, NAME
from .turns import stream_turn


async def async_setup_entry(hass, entry, async_add_entities):
    entry.runtime_data.tts = PrivatePlayback(entry)
    async_add_entities([entry.runtime_data.tts])


class PrivatePlayback(tts.TextToSpeechEntity):
    _attr_name = NAME
    _attr_default_language = "en"
    _attr_supported_languages = LANGUAGES

    def __init__(self, entry):
        self._attr_unique_id = entry.entry_id + "_stream"
        self.adapter = entry.runtime_data

    async def async_get_tts_audio(self, message, language, options):
        return None, None

    async def async_stream_tts_audio(self, request):
        turn = stream_turn.get()
        if not turn or turn.adapter is not self.adapter or not turn.playing:
            raise HomeAssistantError("No active private stream")
        try:
            # The loader starts eagerly inside the delta listener. Wait for the
            # end of that single message, not merely the first matching fragment.
            async with asyncio.timeout(5):
                token = await anext(request.message_gen)
                if await anext(request.message_gen, None) is not None:
                    raise ValueError
                if not turn.owner.done():
                    await asyncio.wait({turn.owner})
                pcm = turn.redeem(token)
        except asyncio.CancelledError:
            turn.revoke()
            raise
        except Exception:
            turn.revoke()
            raise HomeAssistantError("Private stream expired") from None

        async def wav():
            # A WAV container is required by Core's in-memory format converter.
            if not turn.allowed():
                return
            yield struct.pack(
                "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ",
                16, 1, 1, 24000, 48000, 2, 16, b"data", len(pcm),
            )
            for pos in range(0, len(pcm), 4800):
                if not turn.allowed():
                    return
                yield pcm[pos : pos + 4800]
                await asyncio.sleep(0)

        return tts.TTSAudioResponse("wav", wav())
