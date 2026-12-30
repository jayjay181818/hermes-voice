"""Offline adapter tests: synthetic Core task boundaries, ESPHome and bridge."""

import asyncio
from dataclasses import dataclass
from importlib import import_module
from io import BytesIO
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch
import wave

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "hermes_conversation"
VOICE = b"ab" * 160
QUIET = bytes(320)
PCM = VOICE * 40 + QUIET * 70
ANSWER = b"cd" * 240 * 40


class Speech:
    def __init__(self, language):
        self.speech = ""

    def async_set_speech(self, text):
        self.speech = text


@dataclass
class Result:
    response: Speech
    conversation_id: str
    continue_conversation: bool = False


class Gate:
    def check_metadata(self, metadata):
        return metadata.valid


class Detector:
    def Process10ms(self, frame):
        return 0.9 if any(frame) else 0.0


async def frames(*data):
    for chunk in data:
        yield chunk


class PipelineInput(NS):
    async def execute(self):
        return await self.flow.intent(self, self.intent_input)


async def from_audio(flow, audio_stream, context, wake_word_phrase):
    # Mirror Core's inline STT -> intent and eager child for the TTS cache loader.
    await asyncio.sleep(0)
    pipeline_input = flow.make_input(True, context)
    pipeline_input.stt_stream = audio_stream
    pipeline_input.wake_word_phrase = wake_word_phrase
    gate = flow.adapter.stt
    text, _ = await gate.async_process_audio_stream(pipeline_input.stt_metadata, audio_stream)
    flow.handles.append(text)
    if text:
        flow.sat.change("processing")
        result = await flow.intent(pipeline_input, flow.override or text)
        if result.response.speech:
            flow.sat.change("responding")
        pipeline_input.run._registered = False
        pipeline_input.run._ended = True
        return result
    return None


class Satellite:
    entity_id = "assist_satellite.synthetic"
    available = True
    pipeline_entity_id = "select.primary"
    _pipeline_task = None
    _tts_streaming_task = None

    def __init__(self, flow):
        self.flow = flow
        self.change("idle")

    def get_pipeline_entity(self, index):
        return ["select.primary", "select.secondary"][index]

    def get_wake_word_entity(self, index):
        return ["select.first", "select.second"][index]

    def async_get_configuration(self):
        return NS(active_wake_words=["one", "two"], available_wake_words=[
            NS(id="one", wake_word="Hey Jarvis"), NS(id="two", wake_word="Alexa")])

    def _internal_on_pipeline_event(self, event):
        pass

    def change(self, state):
        self.state = state
        self.flow.set_state(self.entity_id, state)

    async def async_accept_pipeline_from_satellite(self, audio_stream, wake_word_phrase):
        context = NS(user_id=None, parent_id=None)
        self.change("listening")
        self._pipeline_task = asyncio.create_task(
            from_audio(self.flow, audio_stream, context, wake_word_phrase), eager_start=True
        )
        try:
            return await self._pipeline_task
        finally:
            self._pipeline_task = None

    async def _wrap_audio_stream(self):
        yield self.audio

    def start(self, phrase="Hey Jarvis", audio=PCM):
        self.audio = audio
        self._pipeline_task = asyncio.create_task(
            self.async_accept_pipeline_from_satellite(self._wrap_audio_stream(), phrase), eager_start=True
        )
        return self._pipeline_task


def load_component():
    modules = {}

    def stub(name, **attrs):
        mod = modules[name] = ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    pkg = stub("synthetic_turns")
    pkg.__path__ = [str(COMPONENT)]
    stub("pymicro_vad", MicroVad=Detector)
    stub("aioesphomeapi", SwitchInfo="switch", SwitchState="switch", NumberInfo="number",
         NumberState="number", build_device_unique_id=lambda mac, info: info.object_id)
    stub("homeassistant")
    stub("homeassistant.core", callback=lambda fn: fn)
    stub("homeassistant.exceptions", HomeAssistantError=RuntimeError)
    stub("homeassistant.helpers", intent=NS(IntentResponse=Speech),
         entity_registry=NS(async_get=lambda hass: hass.registry))
    stub("homeassistant.helpers.event", async_track_state_change_event=lambda h, ids, fn: h.track(ids, fn))
    pipeline = stub("homeassistant.components.assist_pipeline", PipelineInput=PipelineInput,
                    async_pipeline_from_audio_stream=from_audio, async_get_pipelines=lambda h: h.pipes)
    stub("homeassistant.components.assist_pipeline.const", DATA_CONFIG="config", CONF_DEBUG_RECORDING_DIR="record",
         DATA_LAST_WAKE_UP="wake_clock", WAKE_WORD_COOLDOWN=2)
    stub("homeassistant.components.assist_pipeline.runtime", KEY_ASSIST_PIPELINE="pipelines")
    stub("homeassistant.components.assist_satellite.const", DATA_COMPONENT="satellites")
    stub("homeassistant.components", assist_pipeline=pipeline,
         voice_support=NS(async_is_enabled=lambda h: h.preview),
         conversation=NS(HOME_ASSISTANT_AGENT="local", ConversationEntity=object, ConversationResult=Result),
         stt=NS(SpeechToTextEntity=Gate, AudioFormats=NS(WAV="wav"), AudioCodecs=NS(PCM="pcm"),
                AudioBitRates=NS(BITRATE_16=16), AudioSampleRates=NS(SAMPLERATE_16000=16000),
                AudioChannels=NS(CHANNEL_MONO=1), SpeechAudioProcessing=lambda *args: args,
                SpeechResult=lambda *args: args, SpeechResultState=NS(SUCCESS="success")),
         tts=NS(TextToSpeechEntity=object, TTSAudioResponse=lambda *args: args))
    with patch.dict(sys.modules, modules):
        return NS(**{name: import_module(f"synthetic_turns.{name}")
                     for name in ("api", "source", "turns", "stt", "conversation", "tts")})


ha = load_component()


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.preview = False
        self.stream_enabled = True
        self.valid = True
        self.override = None
        self.states = {}
        self.listeners = {}
        self.handles = []
        self.onsets = []
        self.start_event = self.onsets.append
        self.deltas = []
        self.loaders = []
        self.sat = Satellite(self)
        self.data = {"config": {}, "pipelines": NS(device_audio_queues={}),
                     "wake_clock": {"Hey Jarvis": time.monotonic() - 3},
                     "satellites": NS(get_entity=lambda key: self.sat)}
        self.admin = NS(is_admin=True, is_active=True, system_generated=False)
        self.auth = NS(async_get_user=AsyncMock(return_value=self.admin))
        self.registered = NS(entity_id=self.sat.entity_id, device_id="device", platform="esphome",
                             config_entry_id="esp")
        self.registry = NS(async_get=lambda key: self.registered,
                           async_get_entity_id=lambda domain, platform, uid: f"{domain}.{uid}")
        info = {"switch": {}, "number": {}}
        self.esp = NS(info=info, state={"switch": {}, "number": {}},
                      entry_id="esp", device_info=NS(mac_address="synthetic"),
                      available=True, stale_state=set(), disconnect_callbacks=set())
        self.sat.config_entry = NS(entry_id="esp", runtime_data=self.esp)
        for key, state in {"switch.mic_mute": "off", "switch.microphone_end_of_speech": "on",
                           "number.follow_up_1": "15.0", "number.follow_ups_1": "0",
                           "number.max_listen_1": "35", "number.max_think_1": "250", "select.primary": "private",
                           "select.secondary": "local", "select.first": "Hey Jarvis",
                           "select.second": "Alexa"}.items():
            domain, uid = key.split(".")
            if domain in info:
                info[domain][uid] = NS(object_id=uid, key=uid, device_id=0)
                value = state == "on" if domain == "switch" else float(state)
                self.esp.state[domain][0, uid] = NS(state=value, missing_state=False)
            self.set_state(key, state)
        self.pipes = [NS(name="private", stt_engine="stt.gate", tts_engine="tts.stream",
                         conversation_engine="conversation.private", prefer_local_intents=False),
                      NS(name="local", conversation_engine="local", stt_engine="stt.local", tts_engine="tts.local")]
        self.bridge = NS(send=AsyncMock(return_value=ha.api.Reply(pcm=ANSWER, question=True)), stop=AsyncMock())
        entry = NS(entry_id="test", data={"satellite": "registry-id", "device": "device"})
        self.adapter = entry.runtime_data = ha.turns.Adapter(self, entry, self.bridge)
        for mod, entity_id in ((ha.stt, "stt.gate"), (ha.tts, "tts.stream"),
                               (ha.conversation, "conversation.private")):
            added = []
            await mod.async_setup_entry(self, entry, added.extend)
            entity, = added
            entity.hass, entity.entity_id = self, entity_id
        self.addAsyncCleanup(self.adapter.close)

    def async_create_background_task(self, coro, name):
        return asyncio.create_task(coro, name=name, eager_start=True)

    def track(self, keys, fn):
        self.listeners[fn] = keys
        return lambda: self.listeners.pop(fn)

    def set_state(self, key, value):
        self.states[key] = state = NS(entity_id=key, state=value)
        for fn, keys in self.listeners.copy().items():
            if key in keys:
                fn(NS(data={"new_state": state}))

    def make_input(self, spoken=False, context=None, text="test"):
        cache = NS(cache_key="test-cache")
        self.stream = NS(engine="tts.stream", use_file_cache=True, delete=Mock(),
                         _result_cache=NS(result=lambda: cache),
                         _manager=NS(mem_cache={"test-cache": cache, "other": True}))
        proc = NS(_invalidated=False, _audio_run=None, stt_provider=self.adapter.stt,
                  _async_stt_vad_start=self.start_event, _sent_stt_vad_end=False,
                  response_audio=self.stream, intent_agent=NS(id="conversation.private"),
                  supports_streaming_response=True, _streamed_response_text=False)
        run = NS(hass=self, context=context or NS(user_id="admin", parent_id=None),
                 _registered=True, _ended=False, _processor=proc, pipeline=self.pipes[0],
                 start_stage="stt" if spoken else "intent", end_stage="tts" if spoken else "intent",
                 satellite_id=self.sat.entity_id if spoken else None, device_id="device" if spoken else None,
                 runner_data=None if spoken else {"stt_binary_handler_id": None},
                 debug_recording_queue=None, event_callback=self.sat._internal_on_pipeline_event)
        proc.host = run
        run.audio_settings = NS(is_vad_enabled=True)
        return PipelineInput(run=run, flow=self, stt_metadata=NS(valid=self.valid) if spoken else None,
                             stt_stream=None, wake_word_phrase=None, conversation_extra_system_prompt=None,
                             intent_input=None if spoken else text, tts_input=None)

    async def intent(self, source, text):
        run = source.run
        user = NS(text=text, context=run.context, agent_id="conversation.private", language="en",
                  conversation_id="never-forward", satellite_id=run.satellite_id,
                  device_id=run.device_id, extra_system_prompt=None)
        queue = asyncio.Queue()

        async def messages():
            while (value := await queue.get()) is not None:
                yield value

        async def add_delta(agent, deltas):
            async for delta in deltas:
                self.deltas.append(delta)
                if self.stream_enabled and len(delta["content"]) > 60:
                    run._processor._streamed_response_text = True
                    queue.put_nowait(delta["content"])
                    self.loaders.append(asyncio.create_task(
                        self.adapter.tts.async_stream_tts_audio(NS(message_gen=messages())), eager_start=True
                    ))
                yield delta

        chat = NS(content=["history-canary"], delta_listener=True, async_add_delta_content_stream=add_delta)
        result = await self.adapter.agent._async_handle_message(user, chat)
        queue.put_nowait(None)
        return result

    async def test_spoken_followups_are_independent_and_stream_only(self):
        for _ in range(2):
            result = await self.sat.start()
            self.assertFalse(result.continue_conversation)
            self.assertFalse(self.stream.use_file_cache)
            self.assertRegex(self.handles[-1], "^in-[a-f0-9]{48}$")
            token = result.response.speech
            self.assertEqual(self.deltas[-1], {"role": "assistant", "content": token})
            self.assertRegex(token, "^out-[a-f0-9]{64}$")
            extension, data = await self.loaders[-1]
            self.assertEqual(self.stream._manager.mem_cache, {"other": True})
            self.assertEqual(extension, "wav")
            with wave.open(BytesIO(b"".join([chunk async for chunk in data]))) as audio:
                self.assertEqual(audio.getparams()[:3], (1, 2, 24000))
                self.assertEqual(audio.readframes(audio.getnframes()), ANSWER)
            with self.assertRaises(ValueError):
                self.adapter.current.redeem(token)
            self.sat.change("idle")
            self.stream.delete.assert_called_once()
        self.assertNotEqual(*self.handles)
        self.assertNotEqual(*self.deltas)
        first, second = self.bridge.send.await_args_list
        self.assertNotEqual(first.args[0], second.args[0])
        for call in (first, second):
            self.assertRegex(call.args[0], "^[a-f0-9]{32}$")
            self.assertEqual(call.args[1:3], ("pcm", PCM))
            self.assertNotIn(call.args[0], str(self.deltas) + str(self.handles))
        self.assertFalse(self.listeners or self.esp.disconnect_callbacks)

    async def test_late_followup_signals_before_deadline_and_captures_tail(self):
        frame = PCM[:320]
        quiet = bytes(320)
        self.bridge.send.return_value = None
        await self.sat.start(audio=quiet * 1400 + frame * 230 + quiet * 75)
        self.assertEqual(len(self.onsets), 1)
        self.assertTrue(14000 <= self.onsets[0] < 15000)
        self.bridge.send.assert_awaited_once()
        self.assertIn(frame * 230, self.bridge.send.await_args.args[2])

    async def test_voiced_eof_does_not_stage_or_dispatch(self):
        self.bridge.send.return_value = None
        for tail in (b"", QUIET * 19, QUIET * 30 + VOICE):
            with self.subTest(tail_frames=len(tail) // 320):
                self.assertIsNone(await self.sat.start(audio=VOICE * 15 + tail))
                self.assertFalse(self.adapter.current or any(self.handles))
        self.assertEqual(self.onsets, [110] * 3)
        self.bridge.send.assert_not_called()

    async def test_short_stop_with_quiet_and_silent_bridge_result(self):
        self.bridge.send.return_value = None
        short = VOICE * 15 + QUIET * 20
        result = await self.sat.start(audio=short)
        self.bridge.send.assert_awaited_once()
        self.assertEqual(self.bridge.send.await_args.args[1:3], ("pcm", short))
        self.assertFalse(result.response.speech or result.continue_conversation or self.loaders)
        self.assertIsNone(self.adapter.current)

    async def test_onset_margin_checks_frame_end_and_elapsed_since_wake(self):
        self.bridge.send.return_value = None
        self.set_state("number.follow_up_1", "1")
        self.esp.state["number"][0, "follow_up_1"].state = 1
        for lead, age in ((78, 0), (38, 0), (0, 0.5), (0, 0.9)):
            with self.subTest(lead=lead, age=age):
                self.data["wake_clock"]["Hey Jarvis"] = time.monotonic() - age
                self.assertIsNone(await self.sat.start(audio=QUIET * lead + PCM))
        self.assertFalse(self.onsets)
        self.bridge.send.assert_not_called()
        self.data["wake_clock"]["Hey Jarvis"] = time.monotonic()
        await self.sat.start(audio=QUIET * 37 + PCM)
        self.assertEqual(self.onsets, [480])
        self.bridge.send.assert_awaited_once()

    async def test_max_listen_counts_preroll_wait_and_elapsed_from_wake(self):
        self.bridge.send.return_value = None
        self.set_state("number.follow_up_1", "30")
        self.esp.state["number"][0, "follow_up_1"].state = 30
        for voice, age in ((2600, 0), (2350, 0), (40, 34)):
            with self.subTest(voice=voice, age=age):
                clock = NS(monotonic=lambda: 100.0)
                self.data["wake_clock"]["Hey Jarvis"] = 100.0
                def advance(stamp):
                    self.onsets.append(stamp)
                    clock.monotonic = lambda: 100.0 + age
                self.start_event = advance
                with patch.object(ha.source, "time", clock):
                    # Split long input: neither chunk exceeds the existing 30 s cap.
                    async def split(self):
                        yield QUIET * 980 + VOICE * 20
                        yield VOICE * (voice - 20) + QUIET * 70
                    with patch.object(Satellite, "_wrap_audio_stream", split):
                        self.assertIsNone(await self.sat.start())
        self.assertEqual(self.onsets, [9910] * 3)
        self.assertFalse(any(self.handles))
        self.bridge.send.assert_not_called()

    async def test_abort_mute_or_replaced_wake_before_dispatch_never_posts(self):
        self.bridge.send.return_value = None
        for event in ("abort", "mute", "replace", "late"):
            with self.subTest(event=event):
                clock = NS(monotonic=lambda: 100.0)
                self.data["wake_clock"]["Hey Jarvis"] = 100.0
                processing = asyncio.Event()
                original = self.sat.change
                def changed(state):
                    original(state)
                    if state == "processing":
                        processing.set()
                with patch.object(self.sat, "change", changed), patch.object(ha.source, "time", clock):
                    task = self.sat.start()
                    await asyncio.wait_for(processing.wait(), 1)
                    await asyncio.sleep(0.02)
                    if event == "abort":
                        task.cancel()
                    elif event == "mute":
                        self.set_state("switch.mic_mute", "on")
                        self.set_state("switch.mic_mute", "off")
                    elif event == "replace":
                        self.data["wake_clock"]["Hey Jarvis"] = 99.0
                    else:
                        clock.monotonic = lambda: 134.0
                    if event in ("mute", "abort"):
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        self.assertFalse((await task).response.speech)
                self.assertFalse(self.adapter.current or self.deltas or self.loaders)
                self.assertEqual(self.bridge.send.await_count, 0)
                self.bridge.stop.assert_not_called()

    async def test_silence_click_wrong_slot_and_disabled_vad_have_no_start(self):
        self.assertIsNone(await self.sat.start(audio=bytes(320 * 1500)))
        self.assertIsNone(await self.sat.start(audio=PCM[:320 * 4]))
        self.assertIsNone(await self.sat.start(phrase="Alexa"))
        original = self.make_input
        def disabled(*args):
            source = original(*args)
            source.run.audio_settings.is_vad_enabled = False
            return source
        with patch.object(self, "make_input", disabled):
            self.assertIsNone(await self.sat.start())
        self.assertFalse(self.onsets)
        self.bridge.send.assert_not_called()

    async def test_missing_or_failed_start_callback_does_not_upload(self):
        for handler in (None, Mock(side_effect=RuntimeError)):
            self.start_event = handler
            self.assertIsNone(await self.sat.start())
        self.assertFalse(self.loaders or self.adapter.current)
        self.bridge.send.assert_not_called()

    async def test_configured_window_is_enforced_locally(self):
        def configure(key, value):
            self.set_state("number." + key, str(value))
            self.esp.state["number"][0, key].state = float(value)
        self.bridge.send.return_value = None
        configure("follow_up_1", 4)
        self.assertIsNone(await self.sat.start(audio=bytes(320 * 402) + PCM))
        self.assertFalse(self.onsets)
        await self.sat.start(audio=bytes(320 * 300) + PCM)
        self.bridge.send.assert_awaited_once()
        configure("follow_up_1", 20)
        await self.sat.start(audio=bytes(320 * 1800) + PCM)
        self.assertEqual(self.bridge.send.await_count, 2)
        for key, value in (("follow_up_1", 0), ("follow_up_1", 31), ("follow_up_1", 2.5),
                           ("max_listen_1", 10)):
            configure("follow_up_1", 15)
            configure(key, value)
            self.assertIsNone(await self.sat.start())
        self.assertEqual(self.bridge.send.await_count, 2)

    async def test_fast_answer_waits_out_cooldown_before_publishing(self):
        stamp = time.monotonic() - 1.7
        self.data["wake_clock"]["Hey Jarvis"] = stamp
        task = self.sat.start()
        await asyncio.sleep(0.01)
        self.assertFalse(self.deltas)
        result = await asyncio.wait_for(task, 1)
        self.assertGreaterEqual(time.monotonic() - stamp, 2)
        self.assertTrue(result.response.speech)
        self.assertFalse(result.continue_conversation)
        self.bridge.send.assert_awaited_once()
        _, stream = await self.loaders[0]
        await stream.aclose()

    async def test_muting_during_cooldown_prevents_delivery(self):
        self.data["wake_clock"]["Hey Jarvis"] = time.monotonic()
        sent = asyncio.Event()
        async def fast_answer(*args):
            sent.set()
            return self.bridge.send.return_value
        self.bridge.send.side_effect = fast_answer
        task = self.sat.start()
        await asyncio.wait_for(sent.wait(), 1)
        self.bridge.send.assert_awaited_once()
        self.assertFalse(self.deltas)
        self.set_state("switch.mic_mute", "on")
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.adapter.current or self.loaders or self.deltas)

    async def test_missing_clock_refuses_and_silent_end_never_waits(self):
        self.data["wake_clock"].clear()
        self.assertIsNone(await self.sat.start())
        self.bridge.send.assert_not_called()
        self.data["wake_clock"]["Hey Jarvis"] = time.monotonic()
        self.bridge.send.return_value = None
        result = await asyncio.wait_for(self.sat.start(), 0.5)
        self.assertFalse(result.response.speech or result.continue_conversation or self.loaders)

    async def test_only_current_typed_text_from_frontend_admin(self):
        self.bridge.send.return_value = ha.api.Reply(text="answer?")
        result = await asyncio.create_task(self.make_input().execute())
        self.assertEqual(result.response.speech, "answer?")
        self.assertFalse(result.continue_conversation)
        self.assertEqual(self.bridge.send.await_args.args[1:3], ("typed", b"test"))
        self.assertFalse(self.loaders or self.adapter.current)

    async def test_missing_user_automations_and_speech_are_not_typed(self):
        for attr, value in (("is_active", False), ("is_admin", False), ("system_generated", True)):
            with patch.object(self.admin, attr, value):
                await asyncio.create_task(self.make_input().execute())
        for field, value in (("device_id", "other"), ("satellite_id", "other"), ("start_stage", "stt"),
                             ("runner_data", None), ("end_stage", "tts")):
            source = self.make_input()
            setattr(source.run, field, value)
            await asyncio.create_task(source.execute())
        for context in (NS(user_id=None, parent_id=None), NS(user_id="admin", parent_id="script")):
            await asyncio.create_task(self.make_input(context=context).execute())
        await self.intent(self.make_input(), "test")  # direct agent invocation, not Assist
        await asyncio.create_task(self.make_input(text="in-" + "a" * 48).execute())
        self.bridge.send.assert_not_called()

    async def test_unauthorized_sources_do_not_consume_pcm(self):
        for phrase in ("Alexa", "Jarvis", "", None):
            self.assertIsNone(await self.sat.start(phrase))
        for obj, key, value in ((self, "valid", False), (self, "preview", True),
                                (self.registered, "device_id", "other"),
                                (self.registered, "entity_id", "assist_satellite.other"),
                                (self.pipes[0], "prefer_local_intents", True),
                                (self.pipes[1], "stt_engine", "stt.gate"),
                                (self.pipes[1], "conversation_engine", "conversation.private"),
                                (self.esp, "available", False),
                                (self.sat, "pipeline_entity_id", "select.secondary")):
            with patch.object(obj, key, value):
                self.assertIsNone(await self.sat.start())
        self.data["config"]["record"] = True
        self.assertIsNone(await self.sat.start())
        self.data["config"].clear()
        self.data["pipelines"].device_audio_queues["device"] = object()
        self.assertIsNone(await self.sat.start())
        self.assertFalse(any(self.handles))
        self.bridge.send.assert_not_called()

    async def test_mute_wrong_configuration_stale_switch_or_missing_selector(self):
        for name, value in (("switch.mic_mute", "on"), ("switch.mic_mute", "unavailable"),
                            ("switch.microphone_end_of_speech", "off"), ("select.first", "Alexa"),
                            ("number.follow_up_1", "0"), ("number.follow_ups_1", "1"),
                            ("number.max_think_1", "60"), ("select.second", "unknown")):
            with patch.dict(self.states, {name: NS(state=value)}):
                self.assertIsNone(await self.sat.start())
        for attr in ("missing_state", "state"):
            with patch.object(self.esp.state["switch"][0, "mic_mute"], attr, True):
                self.assertIsNone(await self.sat.start())
        self.esp.stale_state.add(("switch", 0, "mic_mute"))
        self.assertIsNone(await self.sat.start())
        self.esp.stale_state.clear()
        del self.esp.info["switch"]["mic_mute"]
        self.assertIsNone(await self.sat.start())
        self.bridge.send.assert_not_called()

    async def test_silent_and_wrong_handle_never_post(self):
        self.assertIsNone(await self.sat.start(audio=bytes(len(PCM))))
        self.override = "in-" + "a" * 48
        result = await self.sat.start()
        self.assertTrue(self.handles[-1])
        self.assertFalse(result.response.speech)
        self.bridge.send.assert_not_called()
        self.assertFalse(self.adapter.current)

    async def test_stop_and_retire_are_silent(self):
        self.bridge.send.return_value = None
        for task in (self.sat.start, lambda: asyncio.create_task(self.make_input().execute())):
            result = await task()
            self.assertFalse(result.response.speech or result.continue_conversation)
            self.assertIsNone(self.adapter.current)
        self.assertFalse(self.loaders)

    async def test_stolen_token_and_nonstreaming_fallback_fail_closed(self):
        self.stream_enabled = False
        result = await self.sat.start()
        self.assertFalse(result.response.speech or self.loaders or self.adapter.current)
        token = self.deltas[0]["content"]
        with self.assertRaises(RuntimeError):
            await self.adapter.tts.async_stream_tts_audio(NS(message_gen=frames(token)))
        self.assertEqual(await self.adapter.tts.async_get_tts_audio(token, "en", {}), (None, None))

    async def test_error_text_is_not_published_or_logged(self):
        self.bridge.send.side_effect = ValueError("sensitive-error-canary")
        with self.assertNoLogs(level="DEBUG"):
            result = await self.sat.start()
        self.assertFalse(result.response.speech or self.deltas)
        self.bridge.stop.assert_awaited_once_with(self.bridge.send.await_args.args[0])

    async def pending(self, *, swallow=False):
        started = asyncio.Event()

        async def wait_for_stop(nonce, kind, data, permitted):
            self.assertTrue(permitted())
            if kind == "typed":
                return ha.api.Reply(text="new")
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not swallow:
                    raise
                return ha.api.Reply(pcm=ANSWER, question=True)

        self.bridge.send.side_effect = wait_for_stop
        task = self.sat.start()
        await asyncio.wait_for(started.wait(), 1)
        return task, self.bridge.send.await_args.args[0]

    async def test_abort_posts_stop_with_original_nonce(self):
        task, nonce = await self.pending()
        task.cancel("satellite_abort")
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.bridge.stop.assert_awaited_once_with(nonce)
        self.assertFalse(self.adapter.current or self.loaders)
        self.stream.delete.assert_called_once()

    async def test_mute_latches_across_unmute_even_if_transport_ignores_cancel(self):
        task, nonce = await self.pending(swallow=True)
        self.set_state("switch.mic_mute", "on")
        self.set_state("switch.mic_mute", "off")
        result = await task
        self.assertFalse(result.response.speech or self.deltas or self.adapter.current)
        self.bridge.stop.assert_awaited_once_with(nonce)

    async def test_superseding_admin_turn_does_not_publish_old_reply(self):
        task, nonce = await self.pending(swallow=True)
        result = await asyncio.create_task(self.make_input().execute())
        self.assertEqual(result.response.speech, "new")
        self.assertFalse((await task).response.speech or self.deltas)
        self.bridge.stop.assert_awaited_once_with(nonce)
        self.assertNotEqual(nonce, self.bridge.send.await_args.args[0])

    async def test_deadline_and_idle_discard_late_response(self):
        for event in ("expiry", "idle", "listening", "unavailable", "disconnect"):
            task, nonce = await self.pending(swallow=True)
            if event == "expiry":
                self.adapter.current.arm(0)
            elif event == "disconnect":
                for stop in self.esp.disconnect_callbacks.copy():
                    stop()
            else:
                self.sat.change(event)
            result = await asyncio.wait_for(task, 1)
            self.assertFalse(result.response.speech or self.adapter.current or self.loaders)
            self.bridge.stop.assert_awaited_with(nonce)

    async def test_unload_aborts_an_open_request(self):
        task, nonce = await self.pending(swallow=True)
        await self.adapter.close()
        self.assertFalse((await task).response.speech or self.listeners)
        self.bridge.stop.assert_awaited_once_with(nonce)
        self.assertIsNone(await self.sat.start())

    async def test_muted_stream_stops_yielding_and_revokes_proxy(self):
        await self.sat.start()
        _, stream = await self.loaders[0]
        self.assertTrue((await anext(stream)).startswith(b"RIFF"))
        self.set_state("switch.mic_mute", "on")
        self.assertIsNone(await anext(stream, None))
        self.stream.delete.assert_called_once()
        self.assertIsNone(self.adapter.current)

    async def test_arbitrary_audio_injection_with_matching_ids_and_phrase(self):
        self.sat._pipeline_task = asyncio.create_task(
            self.sat.async_accept_pipeline_from_satellite(frames(PCM), "Hey Jarvis"),
            eager_start=True,
        )
        self.assertIsNone(await self.sat._pipeline_task)
        self.bridge.send.assert_not_called()

    async def test_typed_revocation_before_reply(self):
        async def lose_access(*args):
            self.admin.is_active = False
            return ha.api.Reply(text="private")

        self.bridge.send.side_effect = lose_access
        result = await asyncio.create_task(self.make_input().execute())
        self.assertFalse(result.response.speech)
        self.bridge.stop.assert_awaited_once_with(self.bridge.send.await_args.args[0])

    async def test_mute_cancels_only_corresponding_speaker_sender(self):
        async def stream_to_speaker(tts_result):
            await asyncio.Event().wait()

        for own in (True, False):
            async def reply(*args):
                self.sat._tts_streaming_task = asyncio.create_task(
                    stream_to_speaker(self.stream if own else object()), eager_start=True
                )
                return ha.api.Reply(pcm=ANSWER)

            self.bridge.send.side_effect = reply
            self.set_state("switch.mic_mute", "off")
            await self.sat.start()
            _, data = await self.loaders[-1]
            sender = self.sat._tts_streaming_task
            try:
                self.set_state("switch.mic_mute", "on")
                self.assertEqual(bool(sender.cancelling()), own)
                self.assertIsNone(await anext(data, None))
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)

    async def test_deleted_admin_gets_no_reply(self):
        self.auth.async_get_user.side_effect = [self.admin, None]
        self.bridge.send.return_value = ha.api.Reply(text="private")
        result = await asyncio.create_task(self.make_input().execute())
        self.assertFalse(result.response.speech or self.adapter.current)

    async def test_new_spoken_turn_replaces_before_old_stream_can_yield(self):
        await self.sat.start()
        _, old_stream = await self.loaders[0]
        old_proxy = self.stream
        await self.sat.start()
        _, new_stream = await self.loaders[1]
        self.assertIsNone(await anext(old_stream, None))
        old_proxy.delete.assert_called_once()
        self.assertTrue((await anext(new_stream)).startswith(b"RIFF"))
        self.stream.delete.assert_not_called()
