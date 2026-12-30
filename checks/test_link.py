"""Real TLS to an ephemeral loopback port, simulated paid and agent services."""
import asyncio
import base64
import json
import pathlib
import ssl
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from voice_bridge.consent import Consent
from voice_bridge.pair import issue
from voice_bridge.server import application, server_tls
from voice_bridge.turn import Turns
from voice_bridge.state import Sessions


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.fp = issue(self.root/'pair', '127.0.0.1')
        self.db = Sessions(self.root/'db')
        self.addCleanup(self.db.close)
        self.speech = SimpleNamespace(transcribe=AsyncMock(return_value='Test input'),
                                      render=AsyncMock(return_value=bytes(340)))
        self.backend = SimpleNamespace(ask=AsyncMock(return_value='Which one?'),
                                       ready=AsyncMock(return_value=True))
        self.consent = SimpleNamespace(ask=AsyncMock(return_value=True))
        self.turns = Turns(('unit','satellite','assistant'),self.db,self.speech,
                           self.backend,self.consent)
        self.client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4))
        self.addAsyncCleanup(self.client.close)
        self.nonce = {'X-Turn':'a'*32}
        self.audio = b'\x01\x01'*8000

    async def start(self,peer='127.0.0.1',pin=None):
        app = application(self.turns,peer,pin or self.fp)
        runner = web.AppRunner(app,access_log=None,handler_cancellation=True,
                               auto_decompress=False,shutdown_timeout=2)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner,'127.0.0.1',0,ssl_context=server_tls(self.root/'pair'/'host'))
        await site.start()
        self.url = 'https://127.0.0.1:'+str(runner.addresses[0][1])+'/turn/'
        d = self.root/'pair'/'client'
        self.ctx = ssl.create_default_context(cafile=str(d/'ca.pem'))
        self.ctx.load_cert_chain(d/'client.pem',d/'client.key')

    async def post(self, path, headers=None, data=b''):
        return await self.client.post(self.url+path, ssl=self.ctx, headers=headers or self.nonce,
                                      data=data, allow_redirects=False)

    async def test_no_overwrite_and_separate_credentials(self):
        self.assertEqual(set(p.name for p in (self.root/'pair'/'client').iterdir()),
                         {'client.pem','client.key','ca.pem'})
        self.assertEqual(set(p.name for p in (self.root/'pair'/'host').iterdir()),
                         {'server.pem','server.key','ca.pem'})
        with self.assertRaises(FileExistsError):
            issue(self.root/'pair','127.0.0.1')

    async def test_valid_and_duplicate(self):
        await self.start()
        r=await self.post('pcm',data=self.audio)
        self.assertEqual(r.status,200)
        self.assertEqual(r.headers.get('Cache-Control'),'no-store')
        self.assertEqual(r.headers.get('X-Question'),'1')
        self.assertEqual(await r.read(),bytes(340))
        other=await self.post('pcm',data=self.audio)
        self.assertEqual(other.status,409)
        self.speech.transcribe.assert_awaited_once_with(self.audio)
        self.speech.render.assert_awaited_once_with('Which one?')
        self.backend.ask.assert_awaited_once()

    async def test_missing_guard(self):
        await self.start()
        self.backend.ready.return_value=False
        self.assertEqual((await self.post('ready')).status,503)
        self.assertEqual((await self.post('pcm',data=self.audio)).status,403)
        self.speech.transcribe.assert_not_called()

    async def test_bad_peer(self):
        await self.start(peer='127.0.0.2')
        self.assertEqual((await self.post('pcm',headers={**self.nonce,'X-Forwarded-For':'127.0.0.2'},data=self.audio)).status,403)
        self.speech.transcribe.assert_not_called()

    async def test_wrong_pin(self):
        await self.start(pin='f'*64)
        self.assertEqual((await self.post('ready')).status,403)

    async def test_no_identity(self):
        await self.start()
        self.ctx = ssl.create_default_context(cafile=str(self.root/'pair'/'client'/'ca.pem'))
        with self.assertRaises((aiohttp.ClientConnectionError,OSError)):
            await self.post('ready')
        self.speech.transcribe.assert_not_called()

    async def test_narrow_surface(self):
        await self.start()
        for path, headers, status in [
            ('ready?access=x',self.nonce,403), ('ready',{'Origin':'null'},403),
            ('pcm',{'X-Turn':'bad'},400), ('pcm',[('X-Turn','a'*32),('X-Turn','b'*32)],400),
            ('pcm',{'Content-Encoding':'gzip',**self.nonce},409),
            ('voice/responses',self.nonce,404),('live',self.nonce,404)]:
            self.assertEqual((await self.post(path,headers,self.audio)).status,status)
        self.speech.transcribe.assert_not_called()

    async def test_typed(self):
        await self.start()
        r=await self.post('typed',data='Synthetic request')
        self.assertEqual(await r.json(), {'text':'Which one?'})
        self.speech.transcribe.assert_not_called()
        self.speech.render.assert_not_called()

    async def test_signed_review_over_real_link(self):
        # Exercise both trust boundaries together; only speech and the model are fakes.
        owner = Ed25519PrivateKey.generate()
        requested = asyncio.Queue()

        class ObservedConsent(Consent):
            async def ask(self, stage, text, turn, *, channel):
                requested.put_nowait(stage)
                return await super().ask(stage, text, turn, channel=channel)

        consent = ObservedConsent(owner.public_key(), 'synthetic-room', seconds=2)
        self.turns.consent = consent
        sock = str(self.root/'review.sock')
        await self.start()
        async with await asyncio.start_unix_server(consent.handle, sock, limit=512):
            task = asyncio.create_task(self.post('pcm', data=self.audio))
            try:
                for stage, text in [('submit','Test input'), ('publish','Which one?')]:
                    self.assertEqual(await asyncio.wait_for(requested.get(), 1), stage)
                    self.assertFalse(task.done())
                    self.speech.render.assert_not_called()
                    if stage == 'submit':
                        self.backend.ask.assert_not_called()
                    else:
                        self.backend.ask.assert_awaited_once()
                    reader,writer = await asyncio.open_unix_connection(sock)
                    try:
                        challenge = await asyncio.wait_for(reader.readline(), 1)
                        item = json.loads(challenge)
                        self.assertEqual((item['stage'],item['text'],item['channel'],item['turn']),
                                         (stage,text,'speaker',self.nonce['X-Turn']))
                        writer.write(base64.b64encode(owner.sign(challenge))+b'\n')
                        await writer.drain()
                    finally:
                        writer.close()
                        await writer.wait_closed()
                response = await asyncio.wait_for(task, 1)
                self.assertEqual(response.status,200)
                self.assertEqual(await response.read(),bytes(340))
                self.assertEqual(response.headers['X-Question'],'1')
                self.assertFalse(consent.pending)
                self.speech.render.assert_awaited_once_with('Which one?')
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def test_mute_during_synthesis(self):
        await self.start()
        started = asyncio.Event()
        closed = asyncio.Event()
        async def audio(text):
            started.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()
        self.speech.render.side_effect = audio
        task = asyncio.create_task(self.post('pcm',data=self.audio))
        try:
            await asyncio.wait_for(started.wait(),2)
            r = await self.post('stop')
            self.assertEqual(r.status,200)
            await asyncio.wait_for(closed.wait(),1)
            try:
                cancelled = await asyncio.wait_for(task,1)
                self.assertNotEqual(cancelled.status,200)
            except aiohttp.ClientConnectionError:
                pass
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
