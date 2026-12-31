"""Real loopback mTLS and HTTP. Synthetic Core, AI, speech and owner decisions."""
import asyncio
from contextvars import ContextVar
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web

from voice_bridge.gateway import Gateway
from voice_bridge.pair import issue
from voice_bridge.server import application, server_tls
from voice_bridge.speech import Speech
from voice_bridge.state import Sessions
from voice_bridge.turn import Turns

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: mod}):
        spec.loader.exec_module(mod)
    return mod


ha = load('ha_wire', 'custom_components/hermes_conversation/api.py')
guard = load('wire_guard', 'guard/voice_guard.py')
frames = load('wire_frames', 'checks/test_speech.py')


class LocalGatewayHTTP:
    """Only remap the two reviewed loopback URLs to a random test port."""
    def __init__(self, http, origin):
        self.http, self.origin = http, origin

    def get(self, url, **kwargs):
        if url != 'http://127.0.0.1:8642' + guard.CAPS:
            raise AssertionError('unexpected URL')
        return self.http.get(self.origin + guard.CAPS, **kwargs)

    def post(self, url, **kwargs):
        path = url.removeprefix('http://127.0.0.1:8642')
        if path not in (guard.PATH, guard.ASK_PATH):
            raise AssertionError('unexpected URL')
        return self.http.post(self.origin + path, **kwargs)


class Joined(unittest.IsolatedAsyncioTestCase):
    async def serve(self, app, tls=None):
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True,
                               auto_decompress=False, shutdown_timeout=2)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, '127.0.0.1', 0, ssl_context=tls).start()
        return runner.addresses[0][1]

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        pin = issue(root / 'pair', '127.0.0.1')
        self.store = Sessions(root / 'state.db')
        self.addCleanup(self.store.close)
        self.owner = Obj(ask=AsyncMock(return_value=True))
        self.posts = []
        self.available = True
        self.reply = frames.SCRIPT
        self.mode = 'normal'
        # Synthetic authority only. Use the actual route/header and JSON validators.
        stub = ModuleType('gateway.platforms.api_server')
        stub._api_request_profile = ContextVar('profile', default=None)
        self.enterContext(patch.dict(sys.modules, {'gateway.platforms.api_server': stub}))
        self.enterContext(patch.object(guard, '_available', lambda adapter: self.available))
        app = web.Application()
        self.adapter = Obj(_app=app, _api_key='fixture', _handle_voice_responses=self.voice,
                           _handle_voice_approval=self.approval,
                           _check_auth=lambda r: None if r.headers.get('Authorization') == 'Bearer fixture' else False,
                           _handle_responses=self.respond)
        app.router.add_get(guard.CAPS, self.capabilities)
        app.router.add_post(guard.PATH, self.voice)
        app.router.add_post(guard.ASK_PATH, self.approval)
        port = await self.serve(app)
        http = await self.enterAsyncContext(aiohttp.ClientSession(trust_env=False,
                             connector=aiohttp.TCPConnector(force_close=True)))
        self.gateway = Gateway(LocalGatewayHTTP(http, f'http://127.0.0.1:{port}'), 'fixture')
        self.provider = MagicMock()
        self.transcript = 'Ask a question'
        self.provider.post.return_value.__aenter__.return_value = Obj(
            status=200, content_type='application/json', content=Obj(iter_chunked=self.chunks))
        self.socket = frames.Socket(frames.events())
        self.provider.ws_connect.return_value.__aenter__.return_value = self.socket
        self.speech = Speech(self.provider, 'synthetic', self.store.charge)
        self.scope = ('demo', 'device', 'assistant')
        self.turns = Turns(self.scope, self.store, self.speech, self.gateway, self.owner)
        port = await self.serve(application(self.turns, '127.0.0.1', pin), server_tls(root / 'pair' / 'host'))
        tls = ha.client_tls(str(root / 'pair' / 'client'))
        self.bridge = ha.Bridge('100.64.0.1', port, tls)
        # Keep production's tailnet-only check; never contact the configured address.
        self.bridge._base = f'https://127.0.0.1:{port}/turn/'

    async def chunks(self, size):
        yield json.dumps({'text': self.transcript}).encode()

    async def capabilities(self, request):
        return web.json_response({'platform': 'hermes-agent', 'auth': {'required': True},
            'features': {'responses_api': True, 'voice_guard_v1': guard.ready(self.adapter, request)}})

    async def voice(self, request):
        self.posts.append(request.headers.get('Idempotency-Key'))
        return await guard.handle_voice(self.adapter, request, web)

    async def approval(self, request):
        return await guard.handle_approval(self.adapter, request, web)

    async def respond(self, request, *, voice):
        self.body = guard.voice_body(await request.read())
        if not voice or self.mode == 'error':
            return web.json_response({}, status=503)
        message = {'role': 'assistant', 'type': 'message', 'status': 'completed',
                   'content': [{'type': 'output_text', 'text': self.reply}]}
        return web.json_response({'id': 'synthetic', 'object': 'response', 'status': 'completed',
                                  'output': [message], 'created_at': 1, 'model': 'fixture', 'usage': {}})

    async def send(self, digit, text=None):
        kind, body = ('typed', text.encode()) if text is not None else ('pcm', b'ab' * 8000)
        async with asyncio.timeout(4):
            return await self.bridge.send(digit * 32, kind, body, lambda: True)

    async def test_speech_then_typed(self):
        result = await self.send('1')
        self.assertEqual((result.pcm, result.question, result.text), (frames.PCM, True, ''))
        self.assertEqual(self.posts, ['speaker-' + '1'*32])
        self.assertEqual(self.body, {'conversation': self.store.peek(self.scope), 'input': self.transcript})
        self.assertEqual((await self.send('2', 'Hello')).text, frames.SCRIPT)
        self.assertNotEqual(self.body['conversation'], self.store.peek(self.scope))
        self.provider.post.assert_called_once()
        self.provider.ws_connect.assert_called_once()
        self.provider.ws_connect.return_value.__aexit__.assert_awaited_once()
        self.assertEqual([c.kwargs['channel'] for c in self.owner.ask.await_args_list],
                         ['speaker', 'speaker', 'typed', 'typed'])
        self.assertEqual([c['type'] for c in self.socket.sent], ['session.update', 'response.create'])
        self.assertEqual([row[0] for row in self.store.db.execute('SELECT kind FROM usage ORDER BY rowid')],
                         ['transcribe_ms_attempted', 'realtime_attempt', 'realtime'])

    async def test_explicit_close_is_silent_and_fresh_after_resume(self):
        for ix, phrase in enumerate(('Goodbye!', 'That’s all.')):
            before = self.store.begin(self.scope, 'seed-' + str(ix))
            self.transcript = phrase
            self.assertIsNone(await self.send(str(ix)))
            self.assertIsNone(self.store.peek(self.scope))
            self.assertNotEqual(before, self.store.begin(self.scope, 'resume-' + str(ix)))
        self.transcript = 'Stop.'
        before = self.store.peek(self.scope)
        self.assertIsNone(await self.send('3'))
        self.assertEqual(self.store.peek(self.scope), before)
        self.assertEqual(self.provider.post.call_count, 3)
        self.assertFalse(self.posts)
        self.owner.ask.assert_not_called()
        self.provider.ws_connect.assert_not_called()

    async def test_no_ready_no_charge(self):
        self.available = False
        with self.assertRaises(ValueError):
            await self.send('3')
        self.provider.post.assert_not_called()
        self.assertFalse(self.posts)

    async def test_cancel_before_accept(self):
        await self.bridge.stop('4'*32)
        with self.assertRaises(ValueError):
            await self.send('4')
        self.provider.post.assert_not_called()
        self.assertFalse(self.posts)

    async def test_unknown_stays_blocked(self):
        self.mode = 'error'
        with self.assertRaises(ValueError):
            await self.send('5', 'Name')
        self.assertTrue(self.store.outstanding())
        self.mode = 'normal'
        with self.assertRaises(ValueError):
            await self.send('6')
        self.assertEqual(len(self.posts), 1)
        self.provider.post.assert_not_called()

    async def test_spoken_length_gate_before_review_and_render_not_typed(self):
        for n, text in enumerate(('x'*241, 'a ' * 41, 'x' * 600)):
            self.reply = text.strip()
            self.owner.ask.reset_mock()
            with self.assertRaises(ValueError):
                await self.send(str(n))
            self.assertEqual([x.args[0] for x in self.owner.ask.await_args_list], ['submit'])
            self.provider.ws_connect.assert_not_called()
            self.assertFalse(self.store.outstanding() or self.turns.uncertain)
            self.assertEqual((await self.send(str(n+4), 'typed')).text, self.reply)
        self.assertEqual(len(self.posts), 6)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM usage WHERE kind LIKE 'realtime%'").fetchone()[0], 0)

    async def test_comparisons_reach_both_reviews_and_the_renderer_unchanged(self):
        script = '> ten degrees\n> USD 20\n> pH 7\n- ten degrees\n3\n* 8'
        self.reply = script
        typed = await self.send('a', 'Compare thresholds')
        self.assertEqual(typed.text, script)
        self.assertEqual(self.owner.ask.await_args.args[:2], ('publish', script))
        self.assertEqual(self.owner.ask.await_args.kwargs['channel'], 'typed')
        self.socket.frames = frames.events(script)
        result = await self.send('b')
        self.assertEqual(result.pcm, frames.PCM)
        self.assertEqual(self.owner.ask.await_args.args[:2], ('publish', script))
        self.assertEqual(self.owner.ask.await_args.kwargs['channel'], 'speaker')
        sent = self.socket.sent[1]['response']['input'][0]['content'][0]['text']
        self.assertEqual(json.loads(sent), script)
        self.provider.ws_connect.assert_called_once()

    async def test_missing_comparison_in_rendered_transcript_withholds_audio(self):
        self.reply = '> USD 20'
        self.socket.frames = frames.events('USD 20')
        with self.assertRaises(ValueError):
            await self.send('c')
        self.assertEqual(self.owner.ask.await_args.args[:2], ('publish', self.reply))
        self.provider.ws_connect.assert_called_once()
        self.assertFalse(self.store.outstanding() or self.turns.uncertain)

    async def test_markdown_removed_before_review_with_exact_readback(self):
        self.reply = '• **Is Zeno** _42_?'
        result = await self.send('a')
        self.assertEqual((result.pcm, result.question), (frames.PCM, True))
        self.assertEqual(self.owner.ask.await_args.args[:2], ('publish', frames.SCRIPT))
        self.provider.ws_connect.assert_called_once()
        self.assertEqual(len(self.posts), 1)

    async def test_unspeakable_completed_turn_is_not_unknown(self):
        self.reply = 'X' * 601
        with self.assertRaises(ValueError):
            await self.send('7')
        self.provider.ws_connect.assert_not_called()
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.store.outstanding())
        self.assertFalse(self.turns.uncertain)
        self.reply = frames.SCRIPT
        self.assertEqual((await self.send('8')).pcm, frames.PCM)
        self.assertEqual(len(self.posts), 2)

    async def test_guard_disallowed_text_never_admitted(self):
        for digit, text in enumerate(('!test', 'two\nlines', '／new', '@file:test', 'See MEDIA:demo', 'a\u200bb')):
            with self.assertRaises(ValueError):
                await self.send(str(digit), text)
            self.assertFalse(self.posts)
        self.assertFalse(self.store.outstanding())
        self.owner.ask.assert_not_called()
        self.assertEqual((await self.send('e', 'Good input')).text, frames.SCRIPT)

    async def test_late_guard_loss_blocks_before_admission(self):
        async def lose_guard(*args, **kwargs):
            self.available = False
            return True
        self.owner.ask.side_effect = lose_guard
        with self.assertRaises(ValueError):
            await self.send('9')
        self.assertFalse(self.posts)
        self.assertFalse(self.store.outstanding())
        self.assertIsNone(self.store.peek(self.scope))
        self.provider.ws_connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
