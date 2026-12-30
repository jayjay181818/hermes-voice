import asyncio
import base64
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from voice_bridge.consent import Consent


class ReviewClientTest(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'operator' / 'review.py'
        spec = importlib.util.spec_from_file_location('review_client', path)
        self.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.client)
        self.key = Ed25519PrivateKey.generate()
        self.clock = self.enterContext(patch.object(self.client, 'time', Mock()))
        self.clock.time.return_value = 100
        self.clock.monotonic.return_value = 300
        self.enterContext(patch('builtins.print'))

    def endpoint(self, digit, expiry=120):
        item = dict(purpose='speaker-review-v1', scope='synthetic', stage='publish',
                    channel='speaker', text='OK?', turn=digit*32, nonce=digit*48, expires=expiry)
        wire = (json.dumps(item, sort_keys=True) + '\n').encode('ascii')
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.makefile.return_value = io.BytesIO(wire)
        return sock, wire

    def test_expired_denial_and_broken_pipe_do_not_kill_next_review(self):
        gone, _ = self.endpoint('0', 99)
        late, _ = self.endpoint('1', 101)
        closed, _ = self.endpoint('2')
        closed.sendall.side_effect = BrokenPipeError()
        fresh, wire = self.endpoint('3')
        def answer(prompt):
            if '111111' in prompt:
                self.clock.time.return_value = 102
                return 'ALLOW 111111'
            return 'ALLOW 333333' if '333333' in prompt else ''
        with (patch('builtins.input', side_effect=answer),
              patch.object(self.client.socket, 'socket', side_effect=[gone, late, closed, fresh])):
            for _ in range(4):
                self.client.check_once('synthetic.sock', self.key, 'synthetic')
        gone.sendall.assert_not_called()
        late.sendall.assert_not_called()
        closed.sendall.assert_called_once_with(b'deny\n')
        fresh.sendall.assert_called_once()
        signature = base64.b64decode(fresh.sendall.call_args.args[0].strip(), validate=True)
        self.key.public_key().verify(signature, wire)

    def test_broken_approval_is_not_replayed(self):
        old, _ = self.endpoint('4')
        old.sendall.side_effect = BrokenPipeError()
        fresh, _ = self.endpoint('5')
        with (patch('builtins.input', side_effect=['ALLOW 444444', 'ALLOW 444444']),
              patch.object(self.client.socket, 'socket', side_effect=[old, fresh])):
            for _ in range(2):
                self.client.check_once('synthetic.sock', self.key, 'synthetic')
        old.sendall.assert_called_once()
        fresh.sendall.assert_called_once_with(b'deny\n')


class OwnerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = Ed25519PrivateKey.generate()
        self.approver = Consent(self.owner.public_key(), 'test-room', seconds=1)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sock = str(Path(self.tmp.name)/'s')
        server = await asyncio.start_unix_server(self.approver.handle, self.sock)
        self.addCleanup(server.close)

    async def check(self, response):
        pending = asyncio.create_task(self.approver.ask('publish', 'Is Sam 8?', '3'*32))
        await asyncio.sleep(0)
        reader, writer = await asyncio.open_unix_connection(self.sock)
        try:
            line = await reader.readline()
            self.assertEqual(json.loads(line)['text'], 'Is Sam 8?')
            self.assertEqual(json.loads(line)['scope'], 'test-room')
            self.assertEqual(json.loads(line)['channel'], 'speaker')
            self.assertEqual(json.loads(line)['stage'], 'publish')
            writer.write(base64.b64encode(response(line)) + b'\n')
            await writer.drain()
            return await pending
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_only_owner(self):
        self.assertTrue(await self.check(self.owner.sign))
        self.assertFalse(await self.check(Ed25519PrivateKey.generate().sign))
        self.assertFalse(await self.check(lambda line: b'allow'))

    async def test_exact_bytes(self):
        for old,new in [(b'publish',b'submit'),(b'Sam',b'Sal'),(b'8?',b'9?'),
                        (b'speaker',b'typed'),(b'test-room',b'other')]:
            self.assertFalse(await self.check(lambda line: self.owner.sign(line.replace(old,new))))

    async def test_replay(self):
        captured = []
        def sign(line):
            captured.append(self.owner.sign(line))
            return captured[0]
        self.assertTrue(await self.check(sign))
        self.assertFalse(await self.check(sign))

    async def test_no_owner(self):
        self.approver.seconds = .01
        self.assertFalse(await self.approver.ask('submit','sample','1'*32))
        self.assertFalse(self.approver.pending)
