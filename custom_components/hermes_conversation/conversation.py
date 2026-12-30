"""Only an attested speech handle or an admin's intent-only Assist input."""

import asyncio
import re

from homeassistant.components import conversation
from homeassistant.helpers import intent

from .const import LANGUAGES, NAME
from .source import pipeline_input, require
from .turns import stream_turn


async def async_setup_entry(hass, entry, async_add_entities):
    entry.runtime_data.agent = PrivateAgent(entry)
    async_add_entities([entry.runtime_data.agent])


class PrivateAgent(conversation.ConversationEntity):
    _attr_name = NAME
    _attr_supports_streaming = True
    supported_languages = LANGUAGES

    def __init__(self, entry):
        self._attr_unique_id = entry.entry_id + "_turns"
        self.adapter = entry.runtime_data

    async def _async_handle_message(self, user_input, chat_log):
        response = intent.IntentResponse(language=user_input.language)
        result = conversation.ConversationResult(response, user_input.conversation_id)
        turn = None
        try:
            spoken = user_input.satellite_id is not None
            source = pipeline_input(self.hass, spoken=spoken)
            run = source.run
            require(user_input.agent_id == run.pipeline.conversation_engine == self.entity_id)
            require(user_input.context is run.context and user_input.extra_system_prompt is None)
            require(user_input.device_id == run.device_id and user_input.satellite_id == run.satellite_id)
            text = user_input.text
            if not spoken:
                # No command/service, STT pipeline, hardware or automation fallback.
                require(text == source.intent_input and text.strip() and len(text) <= 2000)
                require(not re.fullmatch(r"in-[a-f0-9]{48}|out-[a-f0-9]{64}", text.strip().lower()))
                user = await self.hass.auth.async_get_user(run.context.user_id)
                require(user and user.is_active and user.is_admin and not user.system_generated)
                require(pipeline_input(self.hass, spoken=False) is source)
                turn = self.adapter.begin(source, admin=user)
                if reply := await turn.request(text):
                    response.async_set_speech(reply)
                return result

            active = self.adapter.current
            require(active and active.source is source and active.handle == text)
            require(active.owner is asyncio.current_task() and chat_log.delta_listener is not None)
            turn = active
            if token := await turn.request(text):
                async def delta():
                    # One opaque message over Core's 60-character stream threshold.
                    yield {"role": "assistant", "content": token}

                binding = stream_turn.set(turn)
                try:
                    async for _ in chat_log.async_add_delta_content_stream(self.entity_id, delta()):
                        pass
                finally:
                    stream_turn.reset(binding)
                require(run._processor._streamed_response_text and self.adapter.current is turn)
                response.async_set_speech(token)
        except asyncio.CancelledError:
            if turn:
                turn.revoke()
            raise
        except Exception:
            if turn:
                turn.revoke()
        return result
