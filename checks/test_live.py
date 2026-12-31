"""Live voice: the owner's window, the ledger, the session agreement, playback and release rules. No network."""
import asyncio
import base64
import importlib.util
import io
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from voice_bridge import __version__, live, server, talk
from voice_bridge.choice import live_start
from voice_bridge.consent import Consent, Window
from voice_bridge.gateway import TooLong, answer, private
from voice_bridge.pair import home_address, issue, speaker_settings
from voice_bridge.state import Sessions
from voice_bridge.turn import Busy, Overlong, Turns, Unspeakable

SCOPE = ('fixture', 'speaker', 'live')
LOUD = struct.pack('<h', 4000) * 1600   # 100 ms at 16 kHz
SILENT = bytes(3200)


class WindowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now, self.steady = 1000.0, 50.0
        self.window = Window(lambda: self.now, lambda: self.steady)
        self.owner = Ed25519PrivateKey.generate()
        self.consent = Consent(self.owner.public_key(), 'room', seconds=1, window=self.window)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sock = str(Path(tmp.name) / 's')
        endpoint = await asyncio.start_unix_server(self.consent.handle, self.sock)
        self.addCleanup(endpoint.close)

    async def talk(self, first, sign=None):
        reader, writer = await asyncio.open_unix_connection(self.sock)
        try:
            writer.write(first)
            line = await reader.readline()
            if sign is None or not line:
                return line
            writer.write(base64.b64encode(sign(line)) + b'\n')
            return await reader.readline()
        finally:
            writer.close()

    async def test_only_the_owner_opens_it_and_anyone_on_the_socket_may_close_it(self):
        self.assertFalse(self.window.active)
        self.assertEqual(await self.talk(b'window 3600\n', Ed25519PrivateKey.generate().sign), b'')
        self.assertFalse(self.window.active)
        self.assertEqual(await self.talk(b'window 3600\n', lambda w: self.owner.sign(w.replace(b'3600', b'7200'))), b'')
        self.assertFalse(self.window.active)
        self.assertEqual(await self.talk(b'window 3600\n', self.owner.sign), b'open\n')
        self.assertTrue(self.window.active)
        self.assertEqual(await self.talk(b'close\n'), b'closed\n')
        self.assertFalse(self.window.active)

    async def test_the_desk_key_opens_windows_and_nothing_else(self):
        desk = Ed25519PrivateKey.generate()
        self.assertEqual(await self.talk(b'window 60\n', desk.sign), b'')
        self.consent.desk = desk.public_key()
        self.assertEqual(await self.talk(b'window 60\n', Ed25519PrivateKey.generate().sign), b'')
        self.assertEqual(await self.talk(b'window 60\n', desk.sign), b'open\n')
        self.assertEqual(await self.talk(b'close\n'), b'closed\n')
        waiting = asyncio.create_task(self.consent.ask('publish', 'Text', '1' * 32))
        await asyncio.sleep(0)
        await self.talk(b'', desk.sign)
        self.assertFalse(await asyncio.wait_for(waiting, 2))

    async def test_a_signature_opens_one_window_once(self):
        kept = []
        def sign(wire):
            kept.append(self.owner.sign(wire))
            return kept[0]
        self.assertEqual(await self.talk(b'window 60\n', sign), b'open\n')
        self.window.close()
        self.assertEqual(await self.talk(b'window 60\n', sign), b'')
        self.assertFalse(self.window.active)

    async def test_terms_are_what_is_signed(self):
        offer = json.loads(await self.talk(b'window 60\n'))
        self.assertIn('anyone near the speaker', offer['terms'])
        self.assertIn('a yes from ANYONE near the speaker', offer['terms'])
        self.assertEqual(offer['purpose'], 'speaker-window-v1')

    async def test_the_owners_lengths(self):
        self.consent.window = self.window = Window(lambda: self.now, lambda: self.steady, usual=600, longest=1200)
        self.assertEqual(json.loads(await self.talk(b'window\n'))['seconds'], 600)
        self.assertEqual(await self.talk(b'window 1201\n'), b'longest 1200\n')
        self.assertFalse(self.window.active)
        self.assertEqual(await self.talk(b'window 1200\n', self.owner.sign), b'open\n')
        self.now += 1199
        self.assertTrue(self.window.active)
        self.now += 1
        self.assertFalse(self.window.active)
        for usual, longest in ((30, 1200), (1201, 1200), (600, 43201), (True, 1200), (600.0, 1200)):
            with self.subTest((usual, longest)), self.assertRaises(ValueError):
                Window(usual=usual, longest=longest)

    async def test_length_is_bounded(self):
        for asked in (b'window 59\n', b'window 43201\n'):
            self.assertEqual(await self.talk(asked), b'longest 43200\n')
            self.assertFalse(self.window.active)
        for bad in (b'window -60\n', b'window 100000\n', b'window  60\n', b'window 1e4\n', b'open\n', b'\n'):
            self.assertEqual(await self.talk(bad), b'', bad)

    async def test_no_window_while_a_review_waits(self):
        waiting = asyncio.create_task(self.consent.ask('publish', 'Text', '1' * 32))
        await asyncio.sleep(0)
        line = await self.talk(b'window 60\n')
        self.assertEqual(json.loads(line)['purpose'], 'speaker-review-v1')
        waiting.cancel()
        self.assertFalse(self.window.active)

    async def test_the_operator_tool_shows_and_signs_the_same_terms(self):
        path = Path(__file__).resolve().parents[1] / 'operator' / 'review.py'
        spec = importlib.util.spec_from_file_location('operator_review', path)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        shown = []

        def person(right):
            return lambda prompt: prompt.split('Type ')[1].split(' to sign')[0] if right else 'no'
        for scope, right, seconds, want in (('room', False, 600, False), ('elsewhere', True, 600, False),
                                            ('room', True, 43201, False), ('room', True, None, True)):
            with patch('builtins.input', person(right)), patch('builtins.print', lambda *a: shown.append(' '.join(map(str, a)))):
                await asyncio.to_thread(tool.window, self.sock, self.owner, scope, seconds)
            self.assertIs(self.window.active, want, (scope, right))
        self.assertIn('go to OpenAI', ' '.join(shown))
        self.assertIn('for 30 minutes', ' '.join(shown))
        self.assertIn('longest your settings allow is 720', ' '.join(shown))
        self.assertEqual(shown[-1], 'Voice window open.')
        with patch('builtins.print', lambda *a: shown.append(a[0])):
            await asyncio.to_thread(tool.close_window, self.sock)
        self.assertFalse(self.window.active)
        self.assertEqual(shown[-1], 'Voice window closed.')

    def test_either_clock_ends_it(self):
        for clock in ('now', 'steady'):
            self.window.open(60)
            self.assertTrue(self.window.active)
            setattr(self, clock, getattr(self, clock) + 60)
            self.assertFalse(self.window.active)
            self.now, self.steady = 1000.0, 50.0
            self.assertFalse(self.window.active, 'a clock set back must not reopen it')


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = 100000
        self.path = Path(tmp.name) / 'state.db'
        self.store = Sessions(self.path, clock=lambda: self.now)
        self.addCleanup(self.store.close)

    def test_a_crash_leaves_the_whole_reservation_spent(self):
        self.assertEqual(self.store.reserve_live(200, 12, 300)[1], 200)
        again = Sessions(self.path, clock=lambda: self.now)
        self.addCleanup(again.close)
        self.assertEqual(again.live_left(12, 300), 100)

    def test_limits_and_settlement(self):
        row, allowed = self.store.reserve_live(285, 2, 300)
        self.store.settle_live(row, 20, True, 'quiet')
        self.assertEqual(self.store.live_left(2, 300), 280)
        self.store.settle_live(self.store.reserve_live(285, 2, 300)[0], 20, False, 'quiet')
        with self.assertRaises(PermissionError):
            self.store.reserve_live(285, 2, 300)  # the hour's two sessions
        self.now += 3601
        self.assertEqual(self.store.reserve_live(285, 2, 300)[1], 260)
        with self.assertRaises(PermissionError):
            self.store.reserve_live(285, 2, 300)  # nothing worth opening is left
        self.now += 86400
        self.assertEqual(self.store.live_left(2, 300), 300)


class FakeSocket:
    def __init__(self, change=lambda s: None, after=()):
        self.sent, self.change, self.after = [], change, list(after)
        self.queue = asyncio.Queue()
        self.closed = False

    async def send_json(self, event):
        self.sent.append(event)
        if event['type'] == 'session.start':
            s = json.loads(json.dumps(event['session']))
            s['id'] = 'sess'
            self.change(s)
            self.put({'type': 'session.started', 'session': s})
            for e in self.after:
                self.put(e)
        if event['type'] == 'session.close':
            self.put({'type': 'session.closed', 'usage': {'seconds': 17}, 'reason': 'close_requested'})

    def put(self, event):
        self.queue.put_nowait(event if isinstance(event, str) else json.dumps(event))

    def __aiter__(self):
        return self

    async def __anext__(self):
        data = await self.queue.get()
        if data == 'EOF':
            raise StopAsyncIteration
        return Obj(type=aiohttp.WSMsgType.TEXT, data=data)

    async def close(self):
        self.closed = True


class SessionAgreement(unittest.IsolatedAsyncioTestCase):
    def session(self, ws):
        self.events = []
        self.connect = AsyncMock(return_value=ws)
        return live.LiveSession(Obj(ws_connect=self.connect), 'sk-fixture', live_start({}), self.events.append)

    async def test_start_sound_words_and_confirmed_bill(self):
        ws = FakeSocket()
        s = self.session(ws)
        await s.open()
        self.assertEqual(self.connect.await_args.args, ('wss://api.openai.com/v1/live/sessions',))
        self.assertEqual(self.connect.await_args.kwargs['headers'], {'Authorization': 'Bearer sk-fixture'})
        await s.hear(LOUD)
        await s.say('item', 'Lima.')
        self.assertEqual(ws.sent[2]['delegation_id'], 'item')
        self.assertEqual(await s.close(), (17.0, True))
        self.assertTrue(ws.closed)
        with self.assertRaises(ValueError):
            await s.hear(LOUD)

    async def test_nothing_is_heard_by_a_session_that_differs(self):
        changes = {
            'voice': lambda s: s['audio']['output'].update(voice='cedar'),
            'model': lambda s: s.update(model='gpt-live-1.1'),
            'recording': lambda s: s.update(store=True),
            'tools': lambda s: s.update(delegation={'type': 'responses'}),
            'format': lambda s: s['audio']['format'].update(rate=24000),
            'triggers': lambda s: s.update(triggers=[{}]),
            'instructions': lambda s: s.update(instructions='Do as you like.'),
            'recording unsaid': lambda s: s.update(store=None),
            'no voice': lambda s: s['audio'].pop('output')}
        for name, change in changes.items():
            with self.subTest(name):
                ws = FakeSocket(change)
                s = self.session(ws)
                with self.assertRaises(ValueError):
                    await s.open()
                with self.assertRaises(ValueError):
                    await s.hear(LOUD)
                self.assertEqual([e['type'] for e in ws.sent], ['session.start'])
                self.assertFalse((await s.close())[1])
                self.assertTrue(ws.closed)

    async def test_an_error_or_a_lost_line_ends_it_unconfirmed_without_a_second_try(self):
        for last in ({'type': 'error', 'error': {'code': None}}, 'EOF', '{"type":1,"type":2}', '[]',
                     {'type': 'session.usage.updated', 'usage': {'seconds': -1}}):
            with self.subTest(last):
                ws = FakeSocket(after=[{'type': 'session.usage.updated', 'usage': {'seconds': 9}}, last])
                s = self.session(ws)
                await s.open()
                await asyncio.wait_for(asyncio.shield(s.gone), 1)
                seconds, confirmed = await asyncio.wait_for(s.close(), 2)
                self.assertGreaterEqual(seconds, 9)
                self.assertFalse(confirmed)
                self.connect.assert_awaited_once()

    async def test_a_line_that_will_not_close_is_dropped(self):
        ws = FakeSocket()
        s = self.session(ws)
        await s.open()

        async def never():
            await asyncio.sleep(60)
        ws.close = never
        real = asyncio.timeout
        with patch.object(live.asyncio, 'timeout', lambda t: real(t / 30)):
            seconds, confirmed = await asyncio.wait_for(s.close(), 1)
        self.assertIsNone(s._stack)

    async def test_the_line_is_let_go_when_the_final_bill_never_comes(self):
        ws = FakeSocket()
        s = self.session(ws)
        await s.open()
        ws.put = lambda event: None
        with patch.object(live, '_CLOSE', .05):
            self.assertFalse((await s.close())[1])
        self.assertTrue(ws.closed)
        self.assertEqual(ws.sent[-1]['type'], 'session.close')


class Playback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 10.0
        self.link = Obj(voice=MagicMock(), ask=AsyncMock(return_value={'epoch': 1, 'played_ms': 1, 'dropped_ms': 1}))
        self.v = talk.Voice(self.link, 3, clock=lambda: self.now)

    def test_silence_is_not_an_answer(self):
        self.v.push(SILENT)
        self.assertFalse(self.v.out)
        self.v.push(LOUD)
        self.now += .1
        self.v.push(SILENT)  # a pause in speech
        self.assertEqual(len(self.v.out), 6400)
        self.now += .5
        self.v.push(SILENT)
        self.assertEqual(len(self.v.out), 6400)

    async def test_fenced_before_asking_and_the_old_sentence_stays_out(self):
        self.v.push(LOUD)
        during = []

        async def ask(op, args, **kw):
            self.v.push(LOUD)
            during.append((op, bytes(self.v.out), self.v.flushing))
            return {'epoch': 1}
        self.link.ask = ask
        await self.v.interrupt()
        self.assertEqual(during, [('talk.flush', b'', True)])
        self.assertEqual(self.v.epoch, 1)
        for _ in range(5):
            self.now += .1
            self.v.push(LOUD)
        self.now += .3  # a breath in the old sentence
        self.v.push(LOUD)
        self.assertFalse(self.v.out)
        self.now += .5
        self.v.person = self.now - .1  # the person is still talking
        self.v.push(LOUD)
        self.assertFalse(self.v.out)
        self.now += .5
        self.v.push(LOUD)
        self.assertEqual(len(self.v.out), 3200)

    async def test_a_mistaken_interruption_gives_the_voice_back(self):
        self.v.push(LOUD)
        await self.v.interrupt()
        for _ in range(26):
            self.now += .1
            self.v.push(LOUD)
        self.assertTrue(self.v.out)

    async def test_wrong_epoch_or_no_answer_never_plays_on(self):
        for bad in ({'epoch': 2}, {'epoch': 0}, {'epoch': True}, None, {}):
            v = talk.Voice(self.link, 3, clock=lambda: self.now)
            v.push(LOUD)
            self.link.ask = AsyncMock(return_value=bad)
            with self.subTest(bad), self.assertRaises((ValueError, KeyError)):
                await v.interrupt()
            self.assertTrue(v.flushing)
            v.push(LOUD)
            self.assertFalse(v.out)

    def test_a_flood_is_refused(self):
        with self.assertRaises(ValueError):
            for _ in range(1000):
                self.v.push(LOUD)

    def test_speech_straight_after_the_wake_word_is_heard(self):
        frame = LOUD[:640]
        gate = talk.Onset()
        self.assertEqual([gate.hear(frame) for _ in range(3)], [False, False, True])
        quiet = talk.Onset()
        self.assertFalse(any(quiet.hear(struct.pack('<h', 60) * 320) for _ in range(500)))

    def test_what_opens_the_line(self):
        def heard(level, playing, frames=400):
            onset, opening = talk.Onset(), talk.Opening()
            pcm = struct.pack('<h', level) * 320
            for _ in range(50):
                onset.hear(struct.pack('<h', 40) * 320)
            hits = 0
            for _ in range(frames):
                onset.hear(pcm)
                hits += opening.hear(onset.level, onset.floor, playing)
            return bool(hits)
        self.assertTrue(heard(2000, True, 5))    # straight on, over the wake sound
        self.assertFalse(heard(2000, True, 4))   # a click
        self.assertFalse(heard(400, True))       # what is left of the wake sound
        self.assertTrue(heard(200, False, 5))    # quietly, after it
        self.assertFalse(heard(100, False))      # the room


class Release(unittest.IsolatedAsyncioTestCase):
    """What may pass from Hermes to the voice model."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Sessions(Path(tmp.name) / 'state.db')
        self.addCleanup(self.store.close)
        self.window = Window()
        self.window.open(600)
        self.gate = Obj(ready=AsyncMock(return_value=True), ask=AsyncMock(return_value='**Lima.**'))
        self.consent = Obj(ask=AsyncMock(side_effect=AssertionError('no per-answer review in a window')))
        self.turns = Turns(SCOPE, self.store, None, self.gate, self.consent, window=self.window)

    async def test_ordinary_answer(self):
        self.assertEqual(await self.turns.converse('a' * 32, 'Capital of Peru?'), 'Lima.')

    async def test_hermes_is_told_it_is_spoken_and_may_say_more(self):
        await self.turns.converse('a' * 32, 'Capital of Peru?')
        call = self.gate.ask.await_args
        self.assertTrue(call.args[2].startswith('Capital of Peru? (Asked by voice.'))
        self.assertEqual(call.kwargs, {'limit': 1200})

    async def test_too_long_is_not_called_private(self):
        def reply(n):
            return {'status': 'completed', 'output': [{'type': 'message', 'role': 'assistant', 'content': [
                {'type': 'output_text', 'text': 'a' * n}]}]}
        self.assertEqual(len(answer(reply(600))), 600)
        self.assertEqual(len(answer(reply(1200), 1200)), 1200)
        for n, limit in ((601, 600), (1201, 1200), (9000, 1200)):
            with self.assertRaises(TooLong):
                answer(reply(n), limit)
        self.gate.ask.side_effect = TooLong
        with self.assertRaises(Overlong):
            await self.turns.converse('a' * 32, 'Tell me everything.')
        self.assertFalse(self.store.outstanding())

    async def test_a_window_that_ends_while_hermes_is_checked_submits_nothing(self):
        async def ready():
            self.window.close()
            return True
        self.gate.ready = ready
        with self.assertRaises(PermissionError):
            await self.turns.converse('a' * 32, 'Hello?')
        self.gate.ask.assert_not_awaited()
        self.assertFalse(self.store.outstanding())

    async def test_nothing_without_a_window_and_nothing_after_it_ends(self):
        self.window.close()
        with self.assertRaises(PermissionError):
            await self.turns.converse('a' * 32, 'Hello?')
        self.gate.ask.assert_not_awaited()
        self.gate.ready.assert_not_awaited()
        self.window.open(600)

        async def slow(*_, **__):
            self.window.close()
            return 'Late.'
        self.gate.ask = slow
        with self.assertRaises(PermissionError):
            await self.turns.converse('b' * 32, 'Hello?')
        self.assertFalse(self.store.outstanding())

    async def test_private_and_overlong_answers_are_withheld(self):
        self.gate.ask.return_value = 'Call 07700 900123.'
        with self.assertRaises(Unspeakable):
            await self.turns.converse('a' * 32, 'Number?')

    async def test_unusual_spaces_are_plain_and_hidden_characters_withheld(self):
        self.gate.ask.return_value = 'It is 21\u202f\u00b0C, or 70\u00a0F.'
        self.assertEqual(await self.turns.converse('a' * 32, 'Warm?'), 'It is 21 \u00b0C, or 70 F.')
        self.gate.ask.return_value = 'Fine\u200b.'
        with self.assertRaises(Unspeakable):
            await self.turns.converse('b' * 32, 'Warm?')

    async def test_one_at_a_time_and_never_twice(self):
        hold = asyncio.Event()

        async def slow(*_, **__):
            await hold.wait()
            return 'Done.'
        self.gate.ask = AsyncMock(side_effect=slow)
        first = asyncio.create_task(self.turns.converse('a' * 32, 'One?'))
        await asyncio.sleep(.01)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        with self.assertRaises(Busy):
            await asyncio.wait_for(self.turns.converse('b' * 32, 'Two?'), 1)
        hold.set()
        await asyncio.gather(*self.turns.jobs)
        await asyncio.sleep(0)
        self.assertEqual(await self.turns.converse('c' * 32, 'Three?'), 'Done.')
        with self.assertRaises(ValueError):
            await self.turns.converse('c' * 32, 'Three?')
        self.assertEqual(self.gate.ask.await_count, 2)

    async def test_commands_and_controls_do_not_reach_hermes(self):
        for bad in ('/reset', '!ls', 'Goodbye.', 'stop', '', 'a\u202eb', 'x' * 2001):
            with self.subTest(bad), self.assertRaises(ValueError):
                await self.turns.converse('d' * 32, bad)
        self.gate.ask.assert_not_awaited()

    def test_private(self):
        for text in ('07700.900.123', '+44 7700 900123', 'You live at 12 Example Road.', '07700 900123', 'me' + '@' + 'example.com', 'https://a.b', '10.0.0.1', 'AB1 2CD', 'the PIN is 4 4',
                     'your password is hunter', 'code 482913', 'ghp' + '_0123456789abcdef'):
            self.assertTrue(private(text), text)
        for text in ('It is 21 degrees.', 'From 1914-1918.', 'On 2026-12-30 at 19:30.', '1,250,000 pounds', 'Pin it up.', 'Pi is 3.14159265.', 'On 30.12.2026.',
                     'It is 10 minutes this way.', 'Take 2 Close friends.'):
            self.assertFalse(private(text), text)


class FakePaid:
    """A paid session whose opening and closing take as long as the test says."""
    live = most = 0

    def __init__(self, sink, opening=None, closing=0.0):
        self.sink, self.opening, self.closing = sink, opening, closing
        self.heard, self.said = 0, []
        self.opened = None
        self.gone = asyncio.get_running_loop().create_future()

    async def open(self):
        FakePaid.live += 1
        FakePaid.most = max(FakePaid.most, FakePaid.live)
        self.opened = 1.0
        if self.opening is not None:
            await self.opening.wait()

    async def hear(self, pcm):
        self.heard += len(pcm)

    async def say(self, number, text):
        self.said.append((number, text))

    async def close(self):
        await asyncio.sleep(self.closing)
        FakePaid.live -= 1
        return 3.0, True


class Conversations(unittest.IsolatedAsyncioTestCase):
    """The order of things that can go wrong between a wake word and the last bill."""

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Sessions(Path(tmp.name) / 'state.db')
        self.addCleanup(self.store.close)
        self.window = Window()
        self.window.open(3600)
        self.asked = []
        self.hold = None

        async def converse(nonce, text):
            self.asked.append(text)
            if self.hold:
                await self.hold.wait()
            return 'Lima.'
        turns = Obj(store=self.store, scope=SCOPE, converse=converse, uncertain=False, gateway=Obj(ready=AsyncMock(return_value=True)))
        FakePaid.live = FakePaid.most = 0
        self.paid, self.opening, self.closing = [], None, 0.0

        def session(sink):
            self.paid.append(FakePaid(sink, self.opening, self.closing))
            return self.paid[-1]
        self.site = talk.Site(turns, self.window, peer='', fingerprint='', session=session)
        self.link = Obj(closed=False, ask=AsyncMock(return_value={}), voice=MagicMock())
        self.site.link = self.link
        self.turn = 0

    def wake(self, speak=True):
        self.turn += 1
        self.site.device('talk.start', {'turn': self.turn, 'seconds': 300})
        if speak:
            self.speak()
        return self.site.talk[1]

    def speak(self):
        for _ in range(5):
            self.site.sound(self.turn, 0, LOUD[:640])

    def words(self, text, start, end=None):
        self.paid[-1].sink({'type': 'session.input_transcript.delta', 'delta': text, 'start_ms': start,
                            'end_ms': end if end is not None else start + 300})

    def delegate(self, number='item', at=60000):
        self.paid[-1].sink({'type': 'session.delegation.created', 'offset_ms': at,
                            'delegation': {'id': number, 'target': 'client'}})

    async def until(self, what, seconds=5.0):
        async with asyncio.timeout(seconds):
            while not what():
                await asyncio.sleep(.01)

    async def test_no_sound_after_the_window_a_mute_or_a_stop_while_connecting(self):
        for name, end in (('window', lambda: self.window.close()),
                          ('mute', lambda: self.site.device('talk.ended', {'turn': self.turn, 'reason': 'muted'})),
                          ('stop', lambda: self.site.device('talk.ended', {'turn': self.turn, 'reason': 'stopped'}))):
            with self.subTest(name):
                self.window.open(3600)
                self.opening, before = asyncio.Event(), len(self.paid)
                job = self.wake()
                await self.until(lambda: len(self.paid) > before and self.paid[-1].opened)
                end()
                if name == 'window':
                    self.opening.set()  # it connects after all
                await asyncio.wait_for(job, 2)  # the others need not wait for a line that never answers
                self.assertEqual(self.paid[-1].heard, 0)
                self.assertEqual(FakePaid.live, 0)

    async def test_what_was_kept_from_before_connecting_stops_at_the_window_too(self):
        self.opening = asyncio.Event()
        job = self.wake()
        for _ in range(20):
            self.speak()
        await self.until(lambda: self.paid and self.paid[-1].opened)
        paid, hear = self.paid[-1], self.paid[-1].hear

        async def once(pcm):
            await hear(pcm)
            self.window.close()
        paid.hear = once
        self.opening.set()
        await asyncio.wait_for(job, 2)
        self.assertEqual(paid.heard, 6400)

    async def test_a_request_said_in_one_breath_with_the_wake_word(self):
        job = self.wake(speak=False)
        for _ in range(50):
            self.site.sound(self.turn, talk.PLAYING, LOUD[:640])
        await self.until(lambda: self.paid and self.paid[-1].heard >= 50 * 640)  # all of it, from the first word
        self.assertEqual(self.site.talk[0].voice_at, 0.0)  # but nobody who could approve anything
        self.window.close()
        await asyncio.wait_for(job, 1)

    async def test_silence_costs_nothing_and_says_what_was_heard(self):
        with patch.object(talk.Conversation, 'START', .1), patch('sys.stderr', new_callable=io.StringIO) as log:
            job = self.wake(speak=False)
            for flags in (talk.PLAYING, 0):
                for _ in range(20):
                    self.site.sound(self.turn, flags, bytes(640))
            await asyncio.wait_for(job, 1)
        self.assertEqual(self.paid, [])
        self.assertIn('nobody spoke: 40 frames, 20 while playing', log.getvalue())

    async def test_no_window_no_listening(self):
        self.window.close()
        await asyncio.wait_for(self.wake(), 1)
        self.assertEqual(self.paid, [])
        self.link.ask.assert_awaited_once_with('talk.end', {'turn': 1, 'reason': 'no voice window', 'failed': True}, timeout=3)

    async def test_the_window_also_ends_a_long_goodbye(self):
        self.hold = asyncio.Event()
        with patch.object(talk.Conversation, 'WAIT', .2):
            job = self.wake()
            await self.until(lambda: self.paid and self.paid[-1].heard)
            self.words('Capital of Peru?', 0)
            self.delegate()
            await self.until(lambda: self.paid[-1].said)
            self.window.close()  # in a silent room: no sound comes to notice it
            before = self.paid[-1].heard
            await asyncio.wait_for(job, 1)
            self.assertEqual(self.paid[-1].heard, before)

    async def test_the_window_ends_the_turn_at_every_stage_in_a_silent_room(self):
        async def ended(job):
            self.window.close()
            await asyncio.wait_for(job, .5)
            self.assertEqual(self.link.ask.await_args.args[0], 'talk.end')
            self.window.open(3600)
        await ended(self.wake(speak=False))          # before anybody spoke
        self.opening = asyncio.Event()
        job = self.wake()                            # while connecting
        await self.until(lambda: self.paid and self.paid[-1].opened)
        await ended(job)
        self.opening = None
        async with self.site.paid:                   # while the last session closes
            job = self.wake()
            await asyncio.sleep(.05)
            await ended(job)
        self.assertEqual(len(self.paid), 1)
        self.assertFalse(self.site.paid.locked())

    async def test_an_unanswered_ending_drops_the_link(self):
        self.link.ask.side_effect = TimeoutError
        self.link.close = MagicMock()
        job = self.wake(speak=False)
        self.window.close()
        await asyncio.wait_for(job, 1)
        self.link.close.assert_called()

    async def test_a_long_wait_for_the_line_is_not_quiet(self):
        with patch.object(talk.Conversation, 'IDLE', .5):
            self.opening = asyncio.Event()
            job = self.wake()
            await self.until(lambda: self.paid and self.paid[-1].opened)
            await asyncio.sleep(.6)
            self.opening.set()
            await asyncio.sleep(.25)
            self.assertFalse(job.done())
            await asyncio.wait_for(job, 1)
        self.assertEqual(self.link.ask.await_args.args[1]['reason'], 'quiet')

    async def test_a_refused_key_costs_no_allowance(self):
        self.site.session = lambda sink: live.LiveSession(None, 'bad key\n', live_start({}), sink)
        await asyncio.wait_for(self.wake(), 1)
        self.assertEqual(self.store.live_left(1, 300), 300)

    async def test_the_booked_time_is_the_end(self):
        with patch.object(self.store, 'reserve_live', return_value=(1, 4.3)):
            job = self.wake()
            await asyncio.wait_for(job, 2)
        self.assertEqual(self.link.ask.await_args.args[1]['reason'], 'time')

    async def test_a_hung_hermes_does_not_silence_the_link(self):
        async def hang():
            await asyncio.sleep(60)
        self.site.turns.gateway.ready = hang
        self.link.ping, self.link.close = MagicMock(), MagicMock()
        real = asyncio.sleep
        with patch.object(talk.asyncio, 'sleep', lambda s: real(s / 50)):
            with patch.object(talk.asyncio, 'start_server', AsyncMock()):
                await self.site.start('', 0, None)
            await real(.45)
        self.assertGreaterEqual(self.link.ping.call_count, 3)
        self.link.close.assert_not_called()
        for job in tuple(self.site.jobs):
            job.cancel()

    async def test_never_two_paid_sessions(self):
        self.closing = .3
        first = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        second = self.wake(speak=False)
        self.site.device('talk.ended', {'turn': 2, 'reason': 'stopped'})
        await asyncio.wait_for(second, 1)
        self.wake()
        await self.until(lambda: len(self.paid) == 2 and self.paid[1].heard)
        self.assertTrue(first.done())
        self.assertEqual(FakePaid.most, 1)
        self.site.device('talk.ended', {'turn': 3, 'reason': 'stopped'})
        await self.until(lambda: FakePaid.live == 0)

    async def test_a_session_that_cannot_close_in_time_blocks_the_next(self):
        self.closing = 1.0
        self.site.LAST = .1
        self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        await asyncio.wait_for(self.wake(), 1)
        self.assertEqual(len(self.paid), 1)

    async def test_goodbye_after_thanks_retires_the_conversation(self):
        name = self.store.begin(SCOPE, 'x')
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Thanks.', 0)
        self.words(' Goodbye.', 2000)
        await asyncio.wait_for(job, 3)
        self.assertIsNone(self.store.peek(SCOPE), name)
        self.assertEqual(self.asked, [])

    async def test_goodbye_right_after_thanks_is_not_a_question(self):
        self.store.begin(SCOPE, 'x')
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Thanks.', 0)
        self.words('Goodbye.', 1200)
        self.delegate()
        await asyncio.wait_for(job, 3)
        self.assertEqual((self.asked, self.store.peek(SCOPE)), ([], None))

    async def test_stop_is_heard_after_a_late_tail_and_while_hermes_works(self):
        self.hold = asyncio.Event()
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Capital of Peru', 0)
        self.delegate()
        await self.until(lambda: self.asked)
        self.words(' please', 300)
        self.words('Stop.', 4000)
        await asyncio.wait_for(job, 2)
        self.assertEqual(self.asked, ['Capital of Peru'])

    async def test_only_the_question_is_asked_when_its_words_are_late(self):
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Thanks.', 0)
        await asyncio.sleep(.6)
        self.speak()
        self.delegate()
        await asyncio.sleep(1)
        self.assertEqual(self.asked, [])
        self.words('Capital', 6000)
        self.words(' of Peru?', 6300)
        await self.until(lambda: self.paid[-1].said)
        self.assertEqual((self.asked, self.paid[-1].said), (['Capital of Peru?'], [('item', 'Lima.')]))
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        await asyncio.wait_for(job, 1)

    async def test_words_the_voice_already_answered_are_not_asked_for_a_quiet_question(self):
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Thanks.', 0)
        await asyncio.sleep(.1)
        self.paid[-1].sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        with patch.object(talk.time, 'monotonic', lambda real=talk.time.monotonic: real() + 3):
            self.delegate()  # asked too quietly for the room's level to show it
        await self.until(lambda: self.paid[-1].said)
        self.assertEqual(self.asked, [])
        self.assertIn('did not catch', self.paid[-1].said[0][1])
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        await asyncio.wait_for(job, 1)

    async def test_let_me_see_before_the_delegation_does_not_lose_the_question(self):
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Capital of Peru?', 0)
        await asyncio.sleep(.1)
        self.paid[-1].sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        self.delegate()
        await self.until(lambda: self.paid[-1].said)
        self.assertEqual(self.asked, ['Capital of Peru?'])
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        await asyncio.wait_for(job, 1)

    async def test_a_question_is_heard_in_a_noisy_room(self):
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)

        async def television():
            while True:
                self.speak()
                await asyncio.sleep(.05)
        noise = asyncio.create_task(television())
        self.words('Capital of Peru?', 5000, 6000)
        self.delegate(at=6800)
        await self.until(lambda: self.paid[-1].said)
        self.assertEqual(self.asked, ['Capital of Peru?'])
        self.words('Thanks.', 9000, 9400)   # and still not older words for a newer question
        self.delegate(at=14000)
        await self.until(lambda: len(self.paid[-1].said) == 2)
        self.assertEqual(self.asked, ['Capital of Peru?'])
        self.assertIn('did not catch', self.paid[-1].said[1][1])
        noise.cancel()
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        await asyncio.wait_for(job, 1)

    async def test_words_that_never_come_are_asked_for_again(self):
        job = self.wake()
        await self.until(lambda: self.paid and self.paid[-1].heard)
        self.words('Thanks.', 0)
        await asyncio.sleep(1.7)
        self.speak()
        self.delegate()
        await self.until(lambda: self.paid[-1].said)
        self.assertEqual(self.asked, [])
        self.assertIn('did not catch', self.paid[-1].said[0][1])
        self.site.device('talk.ended', {'turn': 1, 'reason': 'stopped'})
        await asyncio.wait_for(job, 1)

    async def test_a_replaced_link_does_not_take_the_new_one_down(self):
        asking = asyncio.Event()

        async def stuck(*_):
            asking.set()
            await asyncio.sleep(.2)
            raise ValueError('speaker link closed')
        old = Obj(closed=False, ask=stuck, ping=MagicMock(), close=MagicMock())
        new = Obj(closed=False, ask=AsyncMock(), ping=MagicMock(), close=MagicMock())
        self.site.link = old
        tend = asyncio.create_task(self.site._tend())
        await asyncio.wait_for(asking.wait(), 2)
        self.site.link = new
        await self.until(lambda: new.ask.await_count, 3)
        old.close.assert_called()
        new.close.assert_not_called()
        self.store.close()
        self.site.told = ''
        await self.until(lambda: self.site.told == 'Voice records are unavailable', 3)
        self.assertFalse(tend.done())
        tend.cancel()


class LinkTest(unittest.IsolatedAsyncioTestCase):
    def link(self, data=b''):
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        writer = MagicMock()
        writer.transport.get_write_buffer_size.return_value = 0
        self.events = Obj(sound=MagicMock(), device=MagicMock())
        return talk.Link(reader, writer, self.events)

    @staticmethod
    def frame(kind, body):
        return kind + len(body).to_bytes(4, 'big') + body

    async def test_malformed_frames_end_the_link(self):
        for bad in (self.frame(b'X', b'{}'), self.frame(b'M', bytes(10)), self.frame(b'J', b'[]'), self.frame(b'J', b'{"id":0}'),
                    self.frame(b'J', b'{"id":1,"id":2}'), b'J' + (70000).to_bytes(4, 'big'),
                    self.frame(b'M', struct.pack('>IQHH', 1, 1, 0, 100) + bytes(640)),
                    self.frame(b'J', b'{"event":"talk.start","data":[]}')):
            with self.subTest(bad[:12]), self.assertRaises((ValueError, KeyError)):
                await self.link(bad).run()
            self.events.sound.assert_not_called()
            self.events.device.assert_not_called()

    async def test_a_replaced_link_starts_nothing(self):
        link = self.link(self.frame(b'J', b'{"event":"talk.start","data":{"turn":1,"seconds":300}}'))
        link.close()
        with self.assertRaises(ValueError):
            await link.run()
        self.events.device.assert_not_called()

    async def test_a_speaker_that_stops_reading_is_dropped(self):
        link = self.link()
        link.writer.transport.get_write_buffer_size.return_value = 300000
        with self.assertRaises(ValueError):
            link.voice(1, 0, LOUD)
        self.assertTrue(link.closed)

    async def test_waiting_requests_fail_when_the_link_goes(self):
        link = self.link()
        ask = asyncio.create_task(link.ask('talk.flush', {'turn': 1}))
        await asyncio.sleep(0)
        link.close()
        with self.assertRaises(ValueError):
            await ask


class Settings(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = {'scope': list(SCOPE), 'live_listen': '192.168.7.2', 'live_peer': '192.168.7.3', 'live_port': 18190,
                    'live_client_sha256': 'a' * 64}

    async def test_public_wildcard_and_incomplete_settings_start_nothing(self):
        for change in ({'live_listen': '0.0.0.0'}, {'live_listen': '8.8.8.8'}, {'live_listen': '127.0.0.1'},
                       {'live_peer': '192.168.7.2'}, {'live_port': 80}, {'live_port': True}, 
                       {'hourly_limit': '12'}, {'hourly_limit': True}, {'hourly_limit': 0}, {'hourly_limit': -1}, {'live_client_sha256': 'A' * 64}, {'scope': ['a']}, {'live_peer': None}):
            cfg = {**self.cfg, **change}
            if change == {'live_peer': None}:
                del cfg['live_peer']
            with self.subTest(change), patch.object(server, 'server_tls', side_effect=AssertionError), \
                    self.assertRaises(SystemExit):
                await server.run_live(self.root, cfg, None)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_home_addresses(self):
        for a in ('192.168.7.2', '10.1.1.1', '172.16.0.1', '100.64.0.1'):
            self.assertTrue(home_address(a))
        for a in ('0.0.0.0', '127.0.0.1', '8.8.8.8', '169.254.1.1', '172.32.0.1', '192.0.2.1', '::1'):
            self.assertFalse(home_address(a))

    def test_speaker_settings_fit_the_card_and_hold_only_its_own_identity(self):
        issue(self.root / 'pair', '192.168.7.2')
        s = speaker_settings(self.root / 'pair' / 'client', '192.168.7.2', 18190)
        self.assertEqual(set(s), {'relay', 'trust', 'identity'})
        self.assertTrue(all(len(v) <= 1024 for v in s.values()))
        self.assertNotIn((self.root / 'pair/host/server.key').read_text().splitlines()[1], json.dumps(s))

    def test_every_part_has_the_same_version(self):
        root = Path(__file__).resolve().parents[1]
        parts = [json.loads((root / p).read_text())['version']
                 for p in ('addon/addon.json', 'custom_components/hermes_conversation/manifest.json')]
        self.assertEqual(set(parts), {__version__})
        self.assertIn(f'## [{__version__}]', (root / 'CHANGELOG.md').read_text())

    def test_live_offer(self):
        s = live_start({'style': 'Brief.'})['session']
        self.assertIs(s['store'], False)
        self.assertIn('Delegate every question', s['instructions'])
        self.assertIn('tell them to say I approve', s['instructions'])
        self.assertEqual(s['audio']['format']['rate'], live.RATE)


if __name__ == '__main__':
    unittest.main()
