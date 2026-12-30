"""Synthetic, in-memory OpenAI protocol tests. No network or credentials."""
import asyncio
import base64
import io
import json
import unittest
import wave
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from voice_bridge import speech


SCRIPT = 'Is Zeno 42?'
PCM = b'\x01\x00' * 1200
OUTPUT = {'voice': 'cedar', 'format': {'type': 'audio/pcm', 'rate': 24000}}


def events(text=SCRIPT):
    ref = dict(response_id='r', output_index=0)
    part_ref = dict(**ref, item_id='m', content_index=0)
    part = dict(type='output_audio', transcript=text)
    item = dict(id='m', type='message', status='in_progress', role='assistant', content=[])
    final = dict(item, status='completed', content=[part])
    response = dict(id='r', output_modalities=['audio'], audio={'output': OUTPUT},
                    conversation_id=None, output=[], status='in_progress')
    usage = dict(input_tokens=120, output_tokens=14, total_tokens=134,
                 input_token_details=dict(text_tokens=120, cached_tokens=20,
                                          cached_tokens_details=dict(text_tokens=20)),
                 output_token_details=dict(text_tokens=12, audio_tokens=2))
    done = dict(response, output=[final], status='completed', usage=usage)
    return [deepcopy(event) for event in [
        dict(type='session.created', session=dict(id='s', model='gpt-realtime-2.1-mini')),
        dict(type='session.updated', session=dict(id='s', model='gpt-realtime-2.1-mini',
             type='realtime', output_modalities=['audio'], tools=[], tool_choice='none',
             audio={'input': {'turn_detection': None}, 'output': OUTPUT}, tracing=None)),
        dict(type='response.created', response=response),
        dict(type='rate_limits.updated'),
        dict(type='response.output_item.added', **ref, item=item),
        dict(type='response.content_part.added', **part_ref, part={'type': 'output_audio'}),
        dict(type='response.output_audio_transcript.delta', **part_ref, delta=text),
        dict(type='response.output_audio.delta', **part_ref, delta=base64.b64encode(PCM).decode()),
        dict(type='response.output_audio.done', **part_ref),
        dict(type='response.output_audio_transcript.done', **part_ref, transcript=text),
        dict(type='response.content_part.done', **part_ref, part=part),
        dict(type='response.output_item.done', **ref, item=final),
        dict(type='response.done', response=done),
    ]]


class Socket:
    def __init__(self, frames):
        self.frames = frames
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    async def __aiter__(self):
        for n, event in enumerate(self.frames):
            if not isinstance(event, dict):
                yield event
                continue
            if event['type'] == 'session.updated':
                event['session'].setdefault('instructions', self.sent[0]['session']['instructions'])
            data = json.dumps({'event_id': str(n), **event})
            yield NS(type=aiohttp.WSMsgType.TEXT, data=data, json=lambda: json.loads(data))


class SpeechTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.charge = MagicMock()
        self.adapter = speech.Speech(self.client, 'synthetic', self.charge)

    def socket(self, frames):
        ws = Socket(frames)
        self.client.ws_connect.return_value.__aenter__.return_value = ws
        return ws

    def test_cedar_is_requested_before_any_script(self):
        update, _ = speech.request_pair(SCRIPT, '')
        self.assertEqual(update['session']['audio']['output']['voice'], 'cedar')

    async def test_no_implicit_alloy_fallback(self):
        frames = events()
        frames[1]['session']['audio']['output']['voice'] = 'alloy'
        ws = self.socket(frames)
        with self.assertRaises(ValueError):
            await self.adapter.render(SCRIPT)
        self.assertEqual([e['type'] for e in ws.sent], ['session.update'])
        self.client.ws_connect.assert_called_once()

    async def test_verbatim_and_price(self):
        ws = self.socket(events())
        self.assertEqual(await self.adapter.render(SCRIPT), PCM)
        self.client.ws_connect.assert_called_once()
        self.client.ws_connect.return_value.__aexit__.assert_awaited_once()
        url, = self.client.ws_connect.call_args.args
        self.assertEqual(url, 'wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini')
        self.assertEqual(len(ws.sent), 2)
        update, create = ws.sent
        self.assertEqual([update['type'], create['type']], ['session.update', 'response.create'])
        session, request = update['session'], create['response']
        for obj in session, request:
            self.assertEqual(obj['tools'], [])
            self.assertEqual(obj['tool_choice'], 'none')
        self.assertEqual(session['audio']['output'], OUTPUT)
        self.assertIsNone(session['audio']['input']['turn_detection'])
        self.assertIsNone(session['tracing'])
        self.assertEqual(request['conversation'], 'none')
        self.assertEqual(request['input'], [dict(type='message', role='user', content=[
            dict(type='input_text', text=json.dumps(SCRIPT))])])
        attempt, result = self.charge.call_args_list
        self.assertEqual(attempt.args, ('realtime_attempt', 1, 0.0))
        kind, units, cost = result.args
        self.assertEqual((kind, units), ('realtime', 2))
        self.assertAlmostEqual(cost, (100 * .60 + 20 * .06 + 12 * 2.40 + 2 * 20) / 1e6)

    async def test_fidelity(self):
        for changed in ('Is Xeno 42?', 'Is Zeno 41?', 'Is Zeno 042?', 'Is Zeno 42.',
                        'Is Zeno 42?.', 'Is Zeno 42？', 'Yes.', 'Is Zeno 42? Yes.'):
            with self.subTest(changed=changed):
                self.socket(events(changed))
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)

    async def test_done_transcript_is_required_but_redundant_copies_are_optional(self):
        frames = events()
        for part in (frames[10]['part'], frames[11]['item']['content'][0],
                     frames[12]['response']['output'][0]['content'][0]):
            del part['transcript']
        self.socket(frames)
        self.assertEqual(await self.adapter.render(SCRIPT), PCM)
        for frame in (10, 11, 12):
            changed = deepcopy(frames)
            parts = [changed[10]['part'], changed[11]['item']['content'][0],
                     changed[12]['response']['output'][0]['content'][0]]
            parts[frame - 10]['transcript'] = 'Is Zeno 41?'
            self.socket(changed)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
        del frames[9]['transcript']
        self.socket(frames)
        with self.assertRaises(ValueError):
            await self.adapter.render(SCRIPT)

    async def test_partial_response_echo_still_requires_verified_session(self):
        frames = events()
        del frames[2]['response']['output_modalities']
        del frames[-1]['response']['audio']
        self.socket(frames)
        self.assertEqual(await self.adapter.render(SCRIPT), PCM)
        for key in ('tools', 'tool_choice', 'audio', 'output_modalities'):
            missing = deepcopy(frames)
            del missing[1]['session'][key]
            ws = self.socket(missing)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
            self.assertEqual(len(ws.sent), 1)
        frames[2]['response']['audio']['output']['voice'] = 'other'
        self.socket(frames)
        with self.assertRaises(ValueError):
            await self.adapter.render(SCRIPT)

    async def test_no_missing_completion(self):
        for index in (8, 9, 10, 11, 12):
            with self.subTest(index=index):
                frames = events()
                frames.pop(index)
                self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)

    async def test_no_silence(self):
        with self.assertRaises(ValueError):
            await self.adapter.transcribe(bytes(16000))
        self.client.post.assert_not_called()

    async def test_cancel_closes(self):
        started = asyncio.Event()
        ws = self.socket(events())

        async def block(obj):
            started.set()
            await asyncio.Future()

        ws.send_json = block
        task = asyncio.create_task(self.adapter.render(SCRIPT))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.client.ws_connect.assert_called_once()
        self.client.ws_connect.return_value.__aexit__.assert_awaited_once()

    async def test_multiple_chunks_and_reversed_finish_order(self):
        script = "Zeno's code is -003.10."
        frames = events(' Zeno’s  code is -003.10. ')
        frames[8], frames[9] = frames[9], frames[8]
        frames.insert(9, deepcopy(frames[7]))
        self.socket(frames)
        self.assertEqual(await self.adapter.render(script), PCM * 2)

    async def test_precise_script(self):
        for expected, spoken in [('One.', 'One?'), ('Are we there？', 'Are we there.'),
                                 ('Zeno 10.50', 'Zeno 1050'), ('Unit A', 'Unit a'),
                                 ('Is it -3?', 'Is it 3?'), ('SS-1', 'ß-1'),
                                 ('One. Two.', 'One. Two...'), ('Safe.', 'Not safe.')]:
            with self.subTest(spoken=spoken):
                self.socket(events(spoken))
                with self.assertRaises(ValueError):
                    await self.adapter.render(expected)

    async def test_session_mismatch_never_sends_script(self):
        for change in [dict(model='gpt-live-1.2'), dict(type='transcription'), dict(id='other'),
                       dict(tools=[{'type': 'function'}]), dict(tool_choice='auto'),
                       dict(output_modalities=['text']), dict(tracing='auto'),
                       dict(instructions='Other instructions.'), dict(prompt={'id': 'other'})]:
            with self.subTest(change=change):
                frames = events()
                frames[1]['session'].update(change)
                ws = self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)
                self.assertEqual(len(ws.sent), 1)
        for change in [dict(voice='other'), dict(format={'rate': 16000, 'type': 'audio/pcm'})]:
            frames = events()
            frames[1]['session']['audio']['output'].update(change)
            ws = self.socket(frames)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
            self.assertEqual(len(ws.sent), 1)

    async def test_reject_failure_even_after_audio_done_and_bill(self):
        for status in ('incomplete', 'cancelled', 'failed', 'in_progress', None):
            with self.subTest(status=status):
                self.charge.reset_mock()
                frames = events()
                frames[-1]['response']['status'] = status
                self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)
                self.assertEqual(self.charge.call_count, 2)
                self.assertEqual(self.charge.call_args.args[:2], ('realtime', 2))

    async def test_reject_extra_items_and_contradictory_final(self):
        for change in [dict(output=[]), dict(status_details={'reason': 'content_filter'}),
                       dict(model='gpt-live-1.2'),
                       dict(conversation_id='other'), dict(id='other'), dict(output_modalities=['text']),
                       dict(audio={'output': {**OUTPUT, 'voice': 'other'}}), dict(error='failure')]:
            with self.subTest(change=change):
                frames = events()
                frames[-1]['response'].update(change)
                self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)
        for kind in ('message', 'function_call', 'mcp_call', 'mcp_approval_request', 'reasoning'):
            frames = events()
            frames[-1]['response']['output'].append(dict(type=kind))
            self.socket(frames)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
        for change in [dict(status='incomplete'), dict(role='user'), dict(type='function_call'),
                       dict(content=[dict(type='output_audio', transcript='Other.')]),
                       dict(content=[dict(type='output_text', transcript=SCRIPT)]),
                       dict(content=[dict(type='output_audio', transcript=SCRIPT)] * 2)]:
            frames = events()
            frames[-1]['response']['output'][0].update(change)
            self.socket(frames)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)

    async def test_stream_binding(self):
        for index, change in [(6, dict(delta='Other.')), (7, dict(response_id='bad')),
                              (7, dict(item_id='bad')), (8, dict(content_index=1)),
                              (9, dict(output_index=True)), (10, dict(part={'type': 'text'})),
                              (11, dict(response_id='bad')), (7, dict(event_id='6'))]:
            with self.subTest(index=index, change=change):
                frames = events()
                frames[index].update(change)
                self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)

    async def test_duplicate_and_late_events(self):
        for index in (1, 2, 4, 5, 6, 7, 8, 9, 10, 11):
            with self.subTest(index=index):
                frames = events()
                frames.insert(10 if index in (6, 7) else index, deepcopy(frames[index]))
                ws = self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)
                self.assertEqual(len(ws.sent), 2)

    async def test_audio_bounds_and_encoding(self):
        for delta in ('', '##', '%%%YWE=', 'AA==', 'AAA=', base64.b64encode(b'a' * 1440002).decode()):
            frames = events()
            frames[7]['delta'] = delta
            self.socket(frames)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
        frames = events()
        frames.pop(7)
        self.socket(frames)
        with self.assertRaises(ValueError):
            await self.adapter.render(SCRIPT)

    async def test_no_tool_error_or_unknown_stream(self):
        for event in [dict(type='response.function_call_arguments.delta'), dict(type='error'),
                      dict(type='response.mcp_call.in_progress'), dict(type='mcp_list_tools.completed'),
                      dict(type='response.output_text.done'), dict(type='unknown'),
                      NS(type=aiohttp.WSMsgType.BINARY, data=b'data'),
                      NS(type=aiohttp.WSMsgType.TEXT, data='{"type":"error","type":"rate_limits.updated"}'),
                      NS(type=aiohttp.WSMsgType.TEXT, data='[]')]:
            frames = events()
            frames.insert(8, event)
            ws = self.socket(frames)
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
            self.assertEqual(len(ws.sent), 2)
            self.client.ws_connect.return_value.__aexit__.assert_awaited()

    async def test_bad_usage_never_reaches_ledger(self):
        for count in (-1, True, '45', 3.2, 10**35, float('inf'), 0):
            frames = events()
            frames[-1]['response']['usage']['output_token_details']['audio_tokens'] = count
            self.socket(frames)
            self.charge.reset_mock()
            with self.assertRaises(ValueError):
                await self.adapter.render(SCRIPT)
            self.assertEqual(self.charge.call_count, 2)
            kind, units, cost = self.charge.call_args.args
            self.assertEqual((kind, units), ('realtime_estimated', 1))
            self.assertTrue(0 < cost < .01)

    async def test_partial_counts_record_one_estimate_without_discarding_audio(self):
        for usage in ({}, {'total_tokens': 134}, {'input_tokens': 120, 'output_tokens': 14},
                      {'output_token_details': {'audio_tokens': 2}},
                      {'input_token_details': {'text_tokens': 120},
                       'output_token_details': {'audio_tokens': 2}},
                      {'input_token_details': {}, 'output_token_details': {'text_tokens': 12}}):
            with self.subTest(fields=list(usage)):
                frames = events()
                frames[-1]['response']['usage'] = usage
                ws = self.socket(frames)
                self.charge.reset_mock()
                self.assertEqual(await self.adapter.render(SCRIPT), PCM)
                self.assertEqual(len(ws.sent), 2)
                self.assertEqual(self.charge.call_count, 2)
                self.assertEqual(self.charge.call_args.args[0], 'realtime_estimated')
                self.assertGreater(self.charge.call_args.args[2], 0)

    async def test_partial_usage_does_not_mask_bad_counts_or_inconsistent_totals(self):
        for usage in ([], {'input_tokens': True}, {'input_token_details': 'bad'},
                      {'input_tokens': 4, 'total_tokens': 3},
                      {'total_tokens': 100, 'output_tokens': 8, 'input_tokens': 7},
                      {'input_token_details': {'cached_tokens_details': {'text_tokens': -1}}},
                      {'output_token_details': {'audio_tokens': 0}},
                      {'output_token_details': {'audio_tokens': -3}},
                      {'output_tokens': 1, 'output_token_details': {'audio_tokens': 4}}):
            with self.subTest(usage=usage):
                frames = events()
                frames[-1]['response']['usage'] = usage
                self.socket(frames)
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)

    async def test_usage_counts_cache_once_and_prices_non_audio_output(self):
        frames = events()
        usage = frames[-1]['response']['usage']
        usage.update(input_tokens=20, output_tokens=18, total_tokens=38)
        usage['input_token_details'] = dict(text_tokens=10, audio_tokens=6, image_tokens=4,
            cached_tokens=6, cached_tokens_details=dict(text_tokens=1, audio_tokens=2, image_tokens=3))
        self.socket(frames)
        self.assertEqual(await self.adapter.render(SCRIPT), PCM)
        expected = (9 * .60 + .06 + 4 * 10 + 2 * .30 + .80 + 3 * .08 + 16 * 2.40 + 2 * 20) / 1e6
        self.assertAlmostEqual(self.charge.call_args.args[2], expected, places=12)

    async def test_ledger_failure_never_publishes_or_replays(self):
        ws = self.socket(events())
        self.charge.side_effect = [None, RuntimeError('synthetic ledger failure')]
        with self.assertRaises(ValueError):
            await self.adapter.render(SCRIPT)
        self.assertEqual(self.charge.call_count, 2)
        self.assertEqual(len(ws.sent), 2)
        self.client.ws_connect.assert_called_once()
        self.client.ws_connect.return_value.__aexit__.assert_awaited_once()

    async def test_usage_missing_and_truncated_stream(self):
        for complete in (True, False):
            frames = events()
            del frames[-1]['response']['usage']
            self.socket(frames if complete else frames[:8])
            self.charge.reset_mock()
            if complete:
                self.assertEqual(await self.adapter.render(SCRIPT), PCM)
            else:
                with self.assertRaises(ValueError):
                    await self.adapter.render(SCRIPT)
            self.assertEqual(self.charge.call_count, 2)
            kind, units, cost = self.charge.call_args.args
            self.assertEqual((kind, units), ('realtime_estimated', 1))
            self.assertGreater(cost, 20 / 1e6)

    async def test_bad_configuration_and_script_fail_locally(self):
        for key, style in [('', ''), ('a\r\nb', ''), ('synthetic', 3), ('synthetic', 'x' * 501)]:
            with self.assertRaises(ValueError):
                speech.Speech(self.client, key, self.charge, style)
        for text in (None, 123, '', '  ', 'a' * 601, 'a\x00b', '\ud800'):
            with self.assertRaises(ValueError):
                await self.adapter.render(text)
        self.charge.assert_not_called()
        self.client.ws_connect.assert_not_called()

    async def test_spoken_gate_boundaries_precede_billing(self):
        for text in ('x' * 241, ('x ' * 41).strip()):
            with self.assertRaises(ValueError):
                await self.adapter.render(text)
            self.charge.assert_not_called()
            self.client.ws_connect.assert_not_called()
        script = ('alpha ' * 40).strip() + '?'
        self.assertEqual((len(script), len(script.split())), (240, 40))
        self.socket(events(script))
        self.assertEqual(await self.adapter.render(script), PCM)
        self.client.ws_connect.assert_called_once()

    async def test_cancel_during_audio_and_absolute_timeout(self):
        for stop, stuck_close in ((True, False), (False, False), (True, True)):
            waiting = asyncio.Event()

            class Paused(Socket):
                async def __aiter__(self):
                    async for msg in super().__aiter__():
                        yield msg
                    waiting.set()
                    await asyncio.Future()

            cm = self.client.ws_connect.return_value
            cm.__aenter__.return_value = Paused(events()[:8])
            if stuck_close:
                async def blocked(*args):
                    await asyncio.Future()
                cm.__aexit__.side_effect = blocked
                self.charge.side_effect = [None, RuntimeError('synthetic ledger failure')]
            self.client.reset_mock()
            self.charge.reset_mock()
            with patch.object(speech, '_RENDER_TIMEOUT', 5 if stop else 0), \
                 patch.object(speech, '_CLOSE_TIMEOUT', 0 if stuck_close else 1):
                task = asyncio.create_task(self.adapter.render(SCRIPT))
                await asyncio.wait_for(waiting.wait(), 1)
                if stop:
                    task.cancel()
                _, pending = await asyncio.wait({task}, timeout=1)
                self.assertFalse(pending)
                with self.assertRaises(asyncio.CancelledError if stop else TimeoutError):
                    await task
            self.client.ws_connect.assert_called_once()
            cm.__aexit__.assert_awaited_once()
            self.assertEqual(self.charge.call_args.args[:2], ('realtime_estimated', 1))

    async def test_hung_close_drops_even_verified_audio(self):
        self.socket(events())
        cm = self.client.ws_connect.return_value

        async def blocked(*args):
            await asyncio.Future()

        cm.__aexit__.side_effect = blocked
        with patch.object(speech, '_CLOSE_TIMEOUT', 0):
            with self.assertRaises(TimeoutError):
                await self.adapter.render(SCRIPT)
        cm.__aexit__.assert_awaited_once()
        self.assertEqual(self.charge.call_count, 2)

    async def test_no_leak_and_no_retry_on_transport_error(self):
        self.client.ws_connect.return_value.__aenter__.side_effect = OSError('private-data')
        with self.assertNoLogs(level='DEBUG'), self.assertRaises(ValueError) as caught:
            await self.adapter.render(SCRIPT)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertNotIn('private-data', str(caught.exception))
        self.client.ws_connect.assert_called_once()
        self.charge.assert_called_once_with('realtime_attempt', 1, 0.0)

    async def test_aiohttp_upgrade_denies_retry_and_redirect_before_second_send(self):
        # Exercise real aiohttp request machinery, with its connector replaced
        # at the first I/O boundary. Not even a loopback server is needed.
        async with aiohttp.ClientSession() as client:
            for exc in (aiohttp.ServerDisconnectedError(), aiohttp.ClientOSError()):
                with patch.object(client.connector, 'connect', AsyncMock(side_effect=exc)) as send:
                    with self.assertRaises(ValueError):
                        await speech.Speech(client, 'synthetic', self.charge).render(SCRIPT)
                    send.assert_awaited_once()
            for status in (301, 302, 303, 307, 308, 429, 500):
                reply = MagicMock(status=status, headers={'Location': 'https://invalid.example/'})
                reply.start = AsyncMock()
                with patch.object(client.connector, 'connect', AsyncMock(return_value=MagicMock())) as connect, \
                     patch.object(aiohttp.ClientRequest, 'send', AsyncMock(return_value=reply)) as send:
                    with self.assertRaises(ValueError):
                        await speech.Speech(client, 'synthetic', self.charge).render(SCRIPT)
                    connect.assert_awaited_once()
                    send.assert_awaited_once()
                    reply.close.assert_called_once()
                    reply.release.assert_not_called()  # aiohttp releases before following a redirect.
            self.assertFalse(client.closed)


INPUT = b'\x02\x00' * 16000


class TranscriptionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.charge = MagicMock()
        self.speech = speech.Speech(self.client, 'synthetic', self.charge)
        self.cm = self.client.post.return_value
        self.reply = self.cm.__aenter__.return_value
        self.reply.content = MagicMock()
        self.reply.status = 200
        self.reply.content_type = 'application/json'

    def body(self, *chunks):
        self.reply.content.iter_chunked.return_value.__aiter__.return_value = chunks

    async def test_single_wav_and_duration_cost(self):
        self.body(b'{"text": "  unit', b' 42? "}')
        self.assertEqual(await self.speech.transcribe(INPUT), 'unit 42?')
        self.client.post.assert_called_once()
        self.cm.__aexit__.assert_awaited_once()
        args, kwargs = self.client.post.call_args
        self.assertEqual(args, ('https://api.openai.com/v1/audio/transcriptions',))
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['headers']['Accept-Encoding'], 'identity')
        self.assertFalse(kwargs['auto_decompress'])
        self.assertEqual(kwargs['middlewares'], ())
        parts = [part for part, _, _ in kwargs['data']()]
        self.assertEqual([await part.as_bytes() for part in parts[:2]], [b'gpt-transcribe', b'json'])
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[2].content_type, 'audio/wav')
        with wave.open(io.BytesIO(await parts[2].as_bytes())) as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 16000))
            self.assertEqual(wav.readframes(20000), INPUT)
        self.charge.assert_called_once_with('transcribe_ms_attempted', 1000, .0045 / 60)

    async def test_invalid_input_no_attempt(self):
        for pcm in (None, 'x' * 4000, b'x' * 3198, b'x' * 3201, b'x' * 960002, bytes(3200)):
            with self.assertRaises(ValueError):
                await self.speech.transcribe(pcm)
        self.charge.assert_not_called()
        self.client.post.assert_not_called()

    async def test_bad_reply_and_no_replay(self):
        for status, data in [(307, b'{"text":"ok"}'), (429, b''), (500, b''),
                             (200, b'{"text":"ok","status":"incomplete"}'),
                             (200, b'{"text":"ok","model":"other"}'),
                             (200, b'{"text":"ok","error":{}}'), (200, b'{"text":3}'),
                             (200, b'{"text":"ok","text":"other"}'), (200, b'{"text":" "}'),
                             (200, b'{"text":"ok"}' + b' ' * 32768), (200, b'{}'), (200, b'\xff'),
                             (200, json.dumps({'text': 'a' * 2001}).encode())]:
            self.reply.status = status
            self.body(data)
            self.client.reset_mock()
            self.charge.reset_mock()
            with self.assertRaises(ValueError):
                await self.speech.transcribe(INPUT)
            self.client.post.assert_called_once()
            self.cm.__aexit__.assert_awaited_once()
            self.charge.assert_called_once()

    async def test_stop_or_timeout_during_body(self):
        for stop in (True, False):
            started = asyncio.Event()

            async def block(size):
                started.set()
                await asyncio.Future()
                yield b''

            self.reply.content.iter_chunked.side_effect = block
            self.client.reset_mock()
            with patch.object(speech, '_STT_TIMEOUT', 1 if stop else 0):
                task = asyncio.create_task(self.speech.transcribe(INPUT))
                await asyncio.wait_for(started.wait(), 1)
                if stop:
                    task.cancel()
                _, pending = await asyncio.wait({task}, timeout=1)
                self.assertFalse(pending)
                with self.assertRaises(asyncio.CancelledError if stop else TimeoutError):
                    await task
            self.client.post.assert_called_once()
            self.cm.__aexit__.assert_awaited_once()
