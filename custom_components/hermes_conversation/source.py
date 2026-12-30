"""Read-only provenance checks for the pinned Core/ESPHome versions.

SpeechMetadata has no origin or wake phrase. Never infer them from a recently
active satellite, a caller-supplied device id, or the last wake event. Core
runs STT and intent inline on the owning pipeline task. Inspect only that
coroutine's arguments, and fail closed on changes to its shape.
"""

import asyncio
import inspect
import math
import time

from aioesphomeapi import (
    NumberInfo, NumberState, SwitchInfo, SwitchState, build_device_unique_id,
)
from homeassistant.components import assist_pipeline, conversation, voice_support
from homeassistant.components.assist_pipeline.const import (
    CONF_DEBUG_RECORDING_DIR, DATA_CONFIG, DATA_LAST_WAKE_UP, WAKE_WORD_COOLDOWN,
)
from homeassistant.components.assist_pipeline.runtime import KEY_ASSIST_PIPELINE
from homeassistant.components.assist_satellite.const import DATA_COMPONENT
from homeassistant.helpers import entity_registry as er

from .api import TURN_TIMEOUT
from .vad import FRAME_MS, START_RESERVE_MS

WAKE = "Hey Jarvis"
LISTEN_RESERVE_MS = 1000


def require(condition) -> None:
    if not condition:
        raise ValueError


def pipeline_input(hass, *, spoken: bool):
    """Only the Dot's audio task or the frontend's intent-only Assist task."""
    task = asyncio.current_task()
    require(task is not None and not task.cancelling())
    coro = task.get_coro()
    if spoken:
        require(coro.cr_code is assist_pipeline.async_pipeline_from_audio_stream.__code__)
        source = inspect.getcoroutinelocals(coro)["pipeline_input"]
    else:
        require(coro.cr_code is assist_pipeline.PipelineInput.execute.__code__)
        source = inspect.getcoroutinelocals(coro)["self"]
    run = source.run
    require(run.hass is hass and run._registered and not run._ended)
    require(not run._processor._invalidated and source.conversation_extra_system_prompt is None)
    require(run.context.parent_id is None and source.tts_input is None)
    if spoken:
        require(run.start_stage == "stt" and run.end_stage == "tts")
        require(run.context.user_id is None and run.runner_data is None)
        require(source.wake_word_phrase == WAKE and source.intent_input is None)
        require(run.debug_recording_queue is None and run._processor._audio_run is None)
    else:
        require(run.start_stage == run.end_stage == "intent")
        require(run.context.user_id and run.runner_data["stt_binary_handler_id"] is None)
        require(source.stt_stream is None and source.stt_metadata is None)
        require(source.wake_word_phrase is None and run.device_id is run.satellite_id is None)
    return source


def private_capture(hass, device) -> bool:
    return (
        not hass.data[DATA_CONFIG].get(CONF_DEBUG_RECORDING_DIR)
        and device not in hass.data[KEY_ASSIST_PIPELINE].device_audio_queues
        and not voice_support.async_is_enabled(hass)
    )


def _controls(hass, satellite):
    """Resolve sub-device entities on this ESPHome connection, not by friendly name."""
    data = satellite.config_entry.runtime_data
    require(data.available)
    registry = er.async_get(hass)
    controls = {}
    mute_key = None
    for info_type, state_type, domain, name in (
        (SwitchInfo, SwitchState, "switch", "mic_mute"),
        (SwitchInfo, SwitchState, "switch", "microphone_end_of_speech"),
        (NumberInfo, NumberState, "number", "follow_up_1"),
        (NumberInfo, NumberState, "number", "follow_ups_1"),
        (NumberInfo, NumberState, "number", "max_listen_1"),
        (NumberInfo, NumberState, "number", "max_think_1"),
    ):
        info, = (i for i in data.info[info_type].values() if i.object_id == name)
        require((state_type, info.device_id, info.key) not in data.stale_state)
        uid = build_device_unique_id(data.device_info.mac_address, info)
        entity_id = registry.async_get_entity_id(domain, "esphome", uid)
        require(entity_id and registry.async_get(entity_id).config_entry_id == data.entry_id)
        # Cross-check the native report too. An unavailable/missing switch
        # must never be interpreted as unmuted via a restored HA state.
        report = data.state[state_type][info.device_id, info.key]
        require(not report.missing_state)
        reported = hass.states.get(entity_id).state
        if domain == "switch":
            require(reported == ("on" if report.state else "off"))
        else:
            require(float(reported) == report.state)
        controls[name] = entity_id
        if name == "mic_mute":
            mute_key = (info.device_id, info.key)
    return controls, mute_key


class Dot:
    """Snapshot the exact satellite, pipeline and selectors for one run."""

    def __init__(self, adapter, source) -> None:
        self.hass = hass = adapter.hass
        self.run = run = source.run
        registered = er.async_get(hass).async_get(adapter.satellite)
        require(registered.platform == "esphome" and registered.device_id == adapter.device)
        require(registered.entity_id == run.satellite_id and run.device_id == adapter.device)
        self.satellite = sat = hass.data[DATA_COMPONENT].get_entity(registered.entity_id)
        require(sat.config_entry.entry_id == registered.config_entry_id)
        # ESPHome and the satellite base both assign _pipeline_task. With
        # eager tasks it is normally the outer accept task, awaiting this run.
        self.connection = sat.config_entry.runtime_data
        self.owner = sat._pipeline_task
        if self.owner is not asyncio.current_task():
            outer = self.owner.get_coro()
            require(outer.cr_code is sat.async_accept_pipeline_from_satellite.__code__)
            args = inspect.getcoroutinelocals(outer)
            require(args["self"] is sat and args["audio_stream"] is source.stt_stream)
            require(args["context"] is run.context and args["wake_word_phrase"] == WAKE)
        require(run.event_callback == sat._internal_on_pipeline_event)
        require(source.stt_stream.ag_code is sat._wrap_audio_stream.__code__)
        require(inspect.getasyncgenlocals(source.stt_stream)["self"] is sat)
        require(sat.state == "listening" and run._processor.stt_provider is adapter.stt)
        self.stream = run._processor.response_audio
        require(run._processor.supports_streaming_response)
        require(run._processor.intent_agent.id == adapter.agent.entity_id)
        require(self.stream.engine == adapter.tts.entity_id)
        pipe = run.pipeline
        require(pipe.stt_engine == adapter.stt.entity_id and pipe.tts_engine == adapter.tts.entity_id)
        require(pipe.conversation_engine == adapter.agent.entity_id and not pipe.prefer_local_intents)
        self.controls, self.mute_key = _controls(hass, sat)
        self.window = int(float(hass.states.get(self.controls["follow_up_1"]).state))
        self.max_listen = float(hass.states.get(self.controls["max_listen_1"]).state)
        self.listen_ms = self.max_listen * 1000 - LISTEN_RESERVE_MS
        # Read only. Never clear or change the system-wide wake suppression map.
        self.accepted = hass.data[DATA_LAST_WAKE_UP][WAKE]
        require(type(self.accepted) in (int, float) and math.isfinite(self.accepted)
                and self.accepted <= time.monotonic())
        self.selects = (
            sat.get_pipeline_entity(0), sat.get_pipeline_entity(1),
            sat.get_wake_word_entity(0), sat.get_wake_word_entity(1),
        )
        self.watched = (sat.entity_id, *self.controls.values(), *self.selects)
        self.check()
        # Even a change in the streaming threshold must not admit file caching.
        self.stream.use_file_cache = False

    def remaining(self, budget_ms: float) -> float:
        """Use Core's accepted wake, not STT entry or the first voice frame."""
        now = time.monotonic()
        require(self.accepted <= now < self.accepted + budget_ms / 1000)
        return self.accepted + budget_ms / 1000 - now

    def speech_started(self, timestamp_ms: int) -> None:
        """Pinned Core emits provider VAD end, but not provider VAD start."""
        run, proc = self.run, self.run._processor
        require(run._registered and not run._ended and run.audio_settings.is_vad_enabled)
        require(proc.host is run and proc._audio_run is None and not proc._sent_stt_vad_end)
        require(run.event_callback == self.satellite._internal_on_pipeline_event)
        cutoff = self.window * 1000 - START_RESERVE_MS
        require(self.satellite.state == "listening" and 0 <= timestamp_ms < cutoff - FRAME_MS)
        self.remaining(cutoff)
        proc._async_stt_vad_start(timestamp_ms)

    async def wait_for_cooldown(self) -> None:
        """The next slot-local follow-up will repeat this same wake phrase."""
        delay = self.accepted + WAKE_WORD_COOLDOWN - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        require(time.monotonic() >= self.accepted + WAKE_WORD_COOLDOWN)
        require(self.hass.data[DATA_LAST_WAKE_UP][WAKE] == self.accepted)

    def speaker_for_stream(self):
        task = self.satellite._tts_streaming_task
        if task is not None and not task.done():
            args = inspect.getcoroutinelocals(task.get_coro())
            if args.get("tts_result") is self.stream:
                return task
        return None

    def check(self) -> None:
        hass, run, sat = self.hass, self.run, self.satellite
        require(hass.data[DATA_LAST_WAKE_UP][WAKE] == self.accepted)
        require(hass.data[DATA_COMPONENT].get_entity(run.satellite_id) is sat)
        require(not run._processor._invalidated and private_capture(hass, run.device_id))
        require(sat.available and sat.config_entry.runtime_data is self.connection)
        require(self.connection.available)
        mute = self.connection.state[SwitchState][self.mute_key]
        require(mute.state is False and not mute.missing_state)
        require((SwitchState, *self.mute_key) not in self.connection.stale_state)
        require(not self.owner.cancelling() and not self.owner.cancelled())
        if sat.state == "responding":
            require(sat._pipeline_task is None or sat._pipeline_task is self.owner)
        else:
            require(sat._pipeline_task is self.owner and not self.owner.done())
        require(sat.pipeline_entity_id == self.selects[0])
        require(sat.state == hass.states.get(sat.entity_id).state)
        first, second, wake, other = (hass.states.get(key).state for key in self.selects)
        require(wake == WAKE and other == "Alexa")
        config = sat.async_get_configuration()
        phrases = {word.id: word.wake_word for word in config.available_wake_words}
        require([phrases[key] for key in config.active_wake_words[:2]] == [wake, other])
        require(first == run.pipeline.name and first != second and first != "preferred")
        pipes = assist_pipeline.async_get_pipelines(hass)
        primary, = (p for p in pipes if p.name == first)
        require(primary == run.pipeline)
        if second == "preferred":
            local = assist_pipeline.async_get_pipeline(hass)
        else:
            local, = (p for p in pipes if p.name == second)
        require(local.conversation_engine == conversation.HOME_ASSISTANT_AGENT)
        require(local.stt_engine and local.stt_engine != primary.stt_engine)
        require(local.tts_engine and local.tts_engine != primary.tts_engine)
        values = {name: hass.states.get(key).state for name, key in self.controls.items()}
        require(values["mic_mute"] == "off" and values["microphone_end_of_speech"] == "on")
        require(float(values["follow_up_1"]) == self.window and 1 <= self.window <= 30)
        require(float(values["follow_ups_1"]) == 0)
        require(35 <= self.max_listen <= 60 and float(values["max_listen_1"]) == self.max_listen)
        require(TURN_TIMEOUT + 5 <= float(values["max_think_1"]) <= 300)
