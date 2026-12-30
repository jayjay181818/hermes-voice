"""Synthetic tests; no service, dependency loader, credentials, network or inference."""
import ast
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


def local(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'guard' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


v = local('voice_guard')
b = local('build')
CHAT = 'voice-' + 'a' * 48
SID = 'voice-v1-' + 'a' * 48
BODY = {'conversation': CHAT, 'input': 'sample'}


class Response:
    def __init__(self, obj, status=200, headers=None):
        self.status, self.headers = status, headers or {}
        self.body = json.dumps(obj).encode()


class Request:
    def __init__(self, body=BODY, *, get=False):
        self.match_info = {}
        self.method, self.raw_path = ('GET', v.CAPS) if get else ('POST', v.PATH)
        self.path = self.raw_path
        self.addresses = {'sockname': ('127.0.0.1', 8642), 'peername': ('127.0.0.1', 1234)}
        self.transport = Obj(get_extra_info=self.addresses.get)
        self.headers = {'Authorization': 'Bearer synthetic', 'Host': '127.0.0.1:8642'}
        self.raw = json.dumps(body).encode()
        self.content_length = len(self.raw)
        if not get:
            self.headers.update({'Idempotency-Key': 'speaker-' + '1' * 32,
                                 'Content-Type': 'application/json', 'Content-Length': str(len(self.raw))})

    async def read(self):
        return self.raw


class GuardTests(unittest.TestCase):
    def test_bridge_readiness_contract_static(self):
        # The bridge is separately owned: inspect, never import/execute it here.
        def method(file, owner, name):
            tree = ast.parse((ROOT / 'voice_bridge' / file).read_bytes())
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner)
            return next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)

        ready = ast.unparse(method('gateway.py', 'Gateway', 'ready'))
        self.assertIn(v.CAPS, ready)
        self.assertIn("flags.get('voice_guard_v1') is True", ready)
        self.assertIn('allow_redirects=False', ready)
        handle = method('turn.py', 'Turns', 'handle')
        gate, = [n for n in ast.walk(handle) if isinstance(n, ast.If)
                 and ast.unparse(n.test).startswith('await self.gateway.ready() is not True')]
        self.assertIsInstance(gate.body[0], ast.Raise)
        stt, = [n for n in ast.walk(handle) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == 'self.speech.transcribe']
        self.assertLess(gate.end_lineno, stt.lineno)

    def test_schema(self):
        self.assertEqual(v.voice_body(json.dumps(BODY).encode()), BODY)
        for key in ('instructions', 'tools', 'model', 'model_options', 'previous_response_id', 'stream',
                    'store', 'provider', 'session_id', 'conversation_history', 'metadata', 'voice_guard_v1'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                v.voice_body(json.dumps({**BODY, key: None}).encode())

    def test_invalid_wire(self):
        for raw in (b'{}', b'null', b'[]', b'\xff', b'{' + b' ' * 32768,
                    b'{"input":"x",' + json.dumps(BODY).encode()[1:]):
            with self.assertRaises(ValueError):
                v.voice_body(raw)

    def test_plain_text_only(self):
        for text in (None, [], {}, False, '', ' ', ' /approve', '／new', '!command', '@file:x',
                     'a\n/stop', '\u200b/approve', 'MEDIA:file', 'x\x00', '\ud800', 'a' * 2001):
            with self.subTest(text=repr(text)[:24]), self.assertRaises(ValueError):
                v.voice_body(json.dumps(dict(BODY, input=text)).encode())

    def test_scope(self):
        for name in (CHAT + '0', CHAT[:-1], CHAT.upper(), SID, None, ['a'], 'other'):
            with self.assertRaises(ValueError):
                v.voice_body(json.dumps(dict(BODY, conversation=name)).encode())
        self.assertNotEqual(v.voice_scope('0' * 64), '0' * 64)

    def test_no_authority_or_hooks(self):
        adapter = Obj(_check_auth=lambda r: None, _api_key=True, _handle_responses=AsyncMock())
        response = asyncio.run(v.handle_voice(adapter, Request(), Obj(json_response=Response)))
        self.assertEqual(response.status, 503)
        adapter._handle_responses.assert_not_awaited()

    def test_no_success_marker_on_errors(self):
        adapter = Obj(_check_auth=lambda r: None, _api_key=True)
        with patch.object(v, 'ready', return_value=True):
            for reply in [Response({}, 301), Response({}, 409), Response({}, 500),
                          Response({'status': 'failed'}), Response({'status': 'incomplete'}),
                          Response({'object': 'response', 'status': 'completed', 'output': []})]:
                adapter._handle_responses = AsyncMock(return_value=reply)
                result = asyncio.run(v.handle_voice(adapter, Request(), Obj(json_response=Response)))
                self.assertNotEqual(result.status, 200)
                self.assertNotIn('X-Voice-Guard', result.headers)

    def test_defensive_scope(self):
        for attrs in ({'_voice_guard_v1': True}, {'session_id': SID}, {'_chat_id': SID},
                      {'_gateway_session_key': v.ROUTE + SID}):
            self.assertTrue(v.denied(Obj(**attrs)))
        self.assertFalse(v.denied(Obj(session_id='ordinary', _chat_id=CHAT)))

    def test_provider_extensions(self):
        agent = Obj(session_id=SID, api_mode='chat_completions', provider='fixture')
        v.check_provider(agent, {'tools': []})
        for ext in ({'tools': [{}]}, {'web_search_options': {}}, {'plugins': ['x']}, {'mcp_servers': ['x']}):
            for body in (ext, {'extra_body': ext}):
                with self.assertRaises(PermissionError):
                    v.check_provider(agent, body)
                v.check_provider(Obj(session_id='other'), body)
        agent.api_mode = 'unknown'
        with self.assertRaises(PermissionError):
            v.check_provider(agent, {})

    def test_unpinned_input_refused(self):
        with self.assertRaises(ValueError):
            b.overlay({k: b'not trusted' for k in b.PINS})
        with self.assertRaises(ValueError):
            b.build(ROOT, ROOT / 'guard' / 'must-not-write')
        for text in ('', 'twice twice'):
            with self.assertRaises(ValueError):
                b.once(text, 'twice', '')


if __name__ == '__main__':
    unittest.main()
