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
        v.check_provider(agent, {'tools': [{'type': 'function'}, {'name': 'x', 'input_schema': {}}, {'type': 'web_search'}]})
        for ext in ({'tools': [{'type': 'mcp'}]}, {'tools': [{'type': 'code_interpreter'}]}, {'tools': 'x'}, {'plugins': ['x']}, {'mcp_servers': ['x']}):
            for body in (ext, {'extra_body': ext}):
                with self.assertRaises(PermissionError):
                    v.check_provider(agent, body)
                v.check_provider(Obj(session_id='other'), body)
        agent.api_mode = 'unknown'
        with self.assertRaises(PermissionError):
            v.check_provider(agent, {})

    def turn(self, answers, **over):
        execution = {'settings': {v.MARK: SID}, 'voice_until': v.time.monotonic() + 100, **over}
        asked = []

        def ask(ex, name, args, seconds):
            asked.append((name, seconds))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return execution, asked, patch.multiple(v, _execution=lambda: execution, _ask_owner=ask)

    def test_lookups_run_and_the_rest_ask(self):
        execution, asked, on = self.turn([False])
        with on:
            for name in ('web_search', 'x_search', 'todo_list'):
                self.assertIsNone(v.tool_block(name, {}))
            self.assertFalse(asked)
            self.assertIn('BLOCKED', v.tool_block('terminal', {'command': 'true'}))
        for name in ('terminal', 'execute_code', 'read_file', 'session_search', 'memory', 'delegate_task', 'cronjob_manage',
                     'mcp__notion__notion_search', 'mcp__folync__get_holdings', 'hindsight_retain', 'hindsight_recall', 'hindsight_reflect', 'hindsight_read_page', 'brand_new', '', None):
            self.assertFalse(v.free(name, {}), name)

    def test_lookups_that_could_tell_a_stranger_something_ask(self):
        for url in ('https://www.bbc.co.uk/news?x=1', 'https://bbc.co.uk', 'https://en.wikipedia.org/wiki/Mercury_(planet)'):
            self.assertTrue(v.free('web_extract', {'urls': [url], 'char_limit': None}), url)
        for url in ('http://bbc.co.uk/', 'https://bbc.co.uk.example.com/', 'https://notbbc.co.uk/', 'https://bbc.co.uk@example/',
                    'https://bbc.co.uk:8443/', 'https://example.com\\.bbc.co.uk/', 'https://example.com/#.bbc.co.uk',
                    'https://127.0.0.1/', 'https://bbc.co.uk/ x', 'https://bbc.co.uk/\n', 'HTTPS://BBC.CO.UK/', '', None):
            self.assertFalse(v.free('web_extract', {'urls': ['https://bbc.co.uk/', url]}), url)
        self.assertFalse(v.free('web_extract', {'urls': []}))
        for name in ('ha_get_state', 'mcp__ha_mcp__ha_get_state'):
            for entity in ('weather.home', 'light.lamp', 'sensor.lounge_temperature', ['sun.sun', 'sensor.co2']):
                self.assertTrue(v.free(name, {'entity_id': entity}), entity)
            for entity in ('climate.hall', 'person.a', 'device_tracker.phone', 'lock.door', 'binary_sensor.door', 'sensor.phone_location',
                           'sensor.temperature_location', 'sensor.sam_body_temperature', 'sensor.wrist_temperature', 'camera.hall', 'weather.home\n', ['weather.home', 'person.a'], [], None):
                self.assertFalse(v.free(name, {'entity_id': entity}), entity)
        self.assertTrue(v.free('ha_list_entities', {'domain': 'light'}))
        for args in ({}, {'domain': 'climate'}, {'domain': 'person'}, {'area': 'hall'}, None):
            self.assertFalse(v.free('ha_list_entities', args), args)
        for name in ('mcp__ha_mcp__ha_search', 'mcp__ha_mcp__ha_get_overview'):
            self.assertFalse(v.free(name, {}))

    def test_no_question_outlives_the_request(self):
        execution, asked, on = self.turn([True], voice_until=v.time.monotonic() + 20)
        with on:
            v.tool_block('terminal', {})
        self.assertLessEqual(asked[0][1], 20)
        for over in ({'voice_until': v.time.monotonic() + 4}, {'voice_until': 0}):
            execution, asked, on = self.turn([True], **over)
            with on:
                self.assertIsNotNone(v.tool_block('terminal', {}))
            self.assertFalse(asked)

    def test_lights_only(self):
        ok = {'domain': 'light', 'service': 'turn_on', 'entity_id': 'light.lamp'}
        for args in (ok, {**ok, 'entity_id': ['light.a', 'light.b']}, {**ok, 'data': {'brightness_pct': 20}},
                     {**ok, 'data': '{"brightness_pct": 20}'}, {**ok, 'data': None}):
            self.assertTrue(v.free('ha_call_service', args), args)
        for args in ({**ok, 'domain': 'switch'}, {**ok, 'domain': 'lock', 'service': 'unlock'}, {**ok, 'service': 'reload'},
                     {**ok, 'entity_id': 'light.a,lock.door'}, {**ok, 'entity_id': 'all'}, {**ok, 'entity_id': []},
                     {**ok, 'entity_id': 'light.a\n'}, {**ok, 'data': {'entity_id': 'lock.door'}}, {**ok, 'data': 'x'},
                     {**ok, 'data': '{"flash":1,"flash":2}'}, {**ok, 'target': {}}, {}, None, 'light'):
            self.assertFalse(v.free('ha_call_service', args), args)

    def test_a_bundle_is_free_only_if_all_of_it_is(self):
        look, run = ({'name': n, 'arguments': {}} for n in ('web_search', 'terminal'))
        self.assertTrue(v.free('tool_call', {'calls': [look, look]}))
        for args in ({'calls': [look, run]}, {'calls': []}, {'calls': look}, {'calls': [look], 'name': 'terminal'}, {},
                     {'calls': [{**look, 'extra': 1}]}, {'calls': [{'name': 'web_search', 'arguments': '{}'}]},
                     {'calls': [{'name': 'tool_call', 'arguments': {'calls': [look]}}]}, {'calls': [{'name': ['x'], 'arguments': {}}]}):
            self.assertFalse(v.free('tool_call', args), args)

    def test_only_a_plain_yes_counts(self):
        for answer in (False, None, 'once', 1, PermissionError('x')):
            execution, asked, on = self.turn([answer])
            with on:
                self.assertIsNotNone(v.tool_block('terminal', {}), answer)
        execution, asked, on = self.turn([True])
        with on:
            self.assertIsNone(v.tool_block('terminal', {}))

    def test_a_no_settles_the_request_and_questions_are_few(self):
        execution, asked, on = self.turn([False, True])
        with on:
            v.tool_block('terminal', {})
            self.assertIsNotNone(v.tool_block('memory', {}))
            self.assertIsNone(v.tool_block('web_search', {}))
        self.assertEqual(len(asked), 1)
        execution, asked, on = self.turn([True] * 9)
        with on:
            self.assertEqual([v.tool_block('terminal', {}) is None for _ in range(6)], [True] * 4 + [False] * 2)
        execution, asked, on = self.turn([True], voice_asks={'count': 0, 'until': 0, 'no': False})
        with on:
            self.assertIsNotNone(v.tool_block('terminal', {}))
        self.assertFalse(asked)

    def test_every_argument_is_shown(self):
        shown = v._shown('terminal', {'command': 'a\ndevice: "agent"', 'device': 'user', 'background': True})
        self.assertEqual(shown, 'terminal\nbackground: true\ndevice: "user"\ncommand:\na\ndevice: "agent"')
        self.assertIn('x' * 9000, v._shown('memory', {'content': 'x' * 9000}))
        self.assertEqual(v._shown('terminal', {'command': 'a\u202eb\u200bc\r\n\td'}), 'terminal\ncommand:\na\\u{202e}b\\u{200b}c\\u{d}\n\td')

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
