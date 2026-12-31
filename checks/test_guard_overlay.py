"""Opt-in rehearsal on reviewed, digest-locked source slices. Never import Hermes.

Run directly with -ISB, an explicit pinned source checkout and a scratch directory.
The patch is applied ONLY to a new temporary tree of verified blobs. No startup,
HTTP, live tools, inference, plugin system, user profile or checkout on sys.path.
"""
from __future__ import annotations

import ast
import asyncio
from contextlib import nullcontext
import contextvars
from dataclasses import dataclass, field
from functools import partial, wraps
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import sqlite3
import tempfile
import threading
from types import ModuleType, SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch
import uuid


SOURCE = SCRATCH = None


def fixture_code():
    path = Path(__file__).with_name('test_guard.py')
    spec = importlib.util.spec_from_file_location('fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fixture = fixture_code()
b, v, SID = fixture.b, fixture.v, fixture.SID
Request, Response = fixture.Request, fixture.Response
web = Obj(json_response=Response)


def stub(name, **values):
    if name not in sys.modules:
        module = sys.modules[name] = ModuleType(name)
        if '.' in name:
            parent, attr = name.rsplit('.', 1)
            setattr(stub(parent), attr, module)
    module = sys.modules[name]
    vars(module).update(values)
    return module


def extract(root, images, rel, names, *, owner=None, **values):
    """Only enumerated definitions from in-memory verified postimages, no top-level startup."""
    mod = stub(rel[:-3].replace('/', '.'), __file__=str(root / rel), **values)
    tree = ast.parse(images[rel])
    nodes = tree.body if not owner else next(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner)
    wanted = set(names.split())
    keep = [node for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in wanted]
    if len(keep) != len(wanted):
        raise AssertionError('unexpected pinned definitions')
    exec(compile(ast.Module(keep, type_ignores=[]), rel, 'exec'), vars(mod))
    return mod


def constants(images, rel, *names):
    return {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(images[rel]).body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id in names}


def nothing(*args, **kwargs):
    return None


def forbid(*args, **kwargs):
    raise AssertionError('unexpected side effect')


class Refusal(Exception):
    pass


def ref(profile, sid):
    return Obj(profile_id=profile, session_id=sid)


class Store(dict):
    """Small deterministic fake of the Responses store and canonical session store."""
    _db_path = 'synthetic'

    def __init__(self):
        super().__init__()
        self.bindings, self.rows, self.sessions, self.state_meta = {}, {}, {}, {}
        self.admissions = Obj(admit=self.admit, retired_replay=nothing)

    def admit(self, *, session_id, request_id, payload, api_target, **kw):
        self.sessions[session_id] = Obj(source='api_server')
        self.state_meta['gateway.api.settings.v1.' + session_id] = json.dumps(api_target.settings)
        row = dict(admission_id=request_id, status='queued', payload=payload, target_session_id=session_id)
        self.rows[request_id] = row
        return row, True

    def request_key_matches(self, key, binding):
        return self.bindings.get(key, binding) == binding

    def bind_request_key(self, key, binding, **kw):
        return self.bindings.setdefault(key, binding) == binding

    def forget_unadmitted_request(self, key):
        self.bindings.pop(key)

    def atomically(self, fn, *args):
        return fn(*args)

    async def off_loop(self, fn, *args):
        return fn(*args)

    put = dict.__setitem__
    bind_request_admission = nothing
    request_created_at = lambda self, key: 1
    request_model = lambda self, key, model: model
    order_output = lambda self, key, items: items
    get_conversation = set_conversation = forbid


def drive(steps):
    value = None
    try:
        while True:
            value = steps.send(value)()
    except StopIteration as done:
        return done.value


def modules(root, images):
    def load(rel, names, **kw):
        return extract(root, images, rel, names, **kw)

    def methods(rel, owner, names, **kw):
        module = load(rel, names, owner=owner, **kw)
        return {key: getattr(module, key) for key in names.split()}

    guard = stub('agent.voice_guard', __file__=str(root / b.NEW))
    # Builder-owned helper; no input tree code is loaded from the scratch volume.
    exec(compile(images[b.NEW], b.NEW, 'exec'), vars(guard))
    stub('persistence', AuthorityRefusal=Refusal)
    stub('persistence.authority.admissions', ApiTargetClaim=Obj)
    stub('gateway.session_contract', SessionRef=ref)
    stub('gateway.session_runtime_workers', cancel_turn_warmup=nothing)
    stub('gateway.session_api_media', rehydrate_api_images=lambda content, media: content)
    stub('gateway.platforms.api_server_response_identity', durable_response_id=lambda k: 'resp_' + b.digest(k.encode()),
         identify_output=lambda items, rid: items)
    stub('gateway.platforms.api_server_authority_runs', store_error_response=lambda _, exc: Response({}, 409))
    stub('agent.subagents.config', gateway_delegation_inline=nothing, gateway_delegation_inline_scope=nullcontext)

    def authority(runner, store=None):
        a = runner.session_authority
        if a is None or (store and store() is not a.persistence):
            raise Refusal()
        return a

    stub('gateway.session_authorities', require_active_authority=authority)

    def restore(a, sid):
        a.sessions[sid] = Obj(source=Obj(chat_id=sid, platform='api_server'), route=v.ROUTE + sid)
        return ref(a.profile_id, sid)

    def bind(a, sid, **kwargs):
        if any(kwargs.values()):
            raise AssertionError('unexpected caller routing data')
        yield nothing
        return restore(a, sid)

    async def off_loop(a, steps, **kw):
        return drive(steps)

    turn = load(b.TURN, 'api_settings check_api_settings check_api_turn admit_api_steps _admit_api_payload '
                'admit_api_turn_async schedule_orphan prepare_api_execution api_runtime_locked',
                AuthorityRefusal=Refusal, api_execution=contextvars.ContextVar('api_execution', default=None),
                Platform=Obj(API_SERVER='api_server'), restore_api_session=restore, bind_api_steps=bind,
                authority_persistence=lambda a: a.persistence, canonical_json=json.dumps, json=json,
                run_steps_off_loop=off_loop, admission_row=lambda row: row, uuid=uuid,
                **constants(images, b.TURN, '_SETTING_KEYS', '_SETTINGS_PREFIX'))
    admit = load(b.ADMIT, 'request_binding _restore_admitted _admit_steps _admit admitted_context prepare_context',
                 AuthorityRefusal=Refusal, partial=partial, _lookup_call=lambda a, *args: (a.db, (nothing,)))
    execution = methods(b.EXECUTION, 'GatewaySessionAgentMixin', '_resolve_turn_agent', api_execution=turn.api_execution,
                        api_runtime_locked=turn.api_runtime_locked, turn_abandoned=nothing, turn_device=nothing,
                        _refresh_local_compaction=nothing, user_device_build_scope=nullcontext, nullcontext=nullcontext,
                        logger=Mock())
    # Only this reviewed method from the pinned Git object, not the working copy.
    runner_path = 'gateway/run_turn_runner.py'
    clean = b.git(SOURCE, 'cat-file', 'blob', b.COMMIT + ':' + runner_path)
    if b.digest(clean) != '39df8224c7b4219202862ff1400d649937c4c474ef5da37bb8d25c6a1c2f0201':
        raise AssertionError('unexpected history reader')
    reader = extract(root, {runner_path: clean}, runner_path, '_load_turn_history', owner='TurnRunner')
    stub('gateway.run', _build_gateway_agent_history=lambda rows, **kw: (rows, None),
         _message_timestamps_enabled=nothing, _select_cached_agent_history=forbid)
    stub('gateway.run_media_append', _collect_history_media_paths=nothing)
    runner = type('TurnRunner', (), dict(execution, _load_turn_history=reader._load_turn_history))
    stub('gateway.session_execution', GatewaySessionAgentMixin=runner)
    stub('gateway.run_turn_runner', TurnRunner=runner)
    policy = load(b.POLICY, 'tool_policy_block', _evaluate=nothing, logger=Mock(), _unavailable_message=lambda name: 'BLOCKED: policy')
    tools = load(b.TOOLS, '_ToolCallRef _ManagedToolResult _dispatch_authorized_once _run_agent_tool_execution_middleware',
                 turn_tool_tally=Obj(track_attempt=lambda fn: fn), dataclass=dataclass, field=field,
                 DispatchFacts=dict, hosted_tool_refusal=nothing, threading=threading)
    load(b.PROVIDER, 'build_planned_kwargs build_request_payload', sanitize_outbound_kwargs=nothing)
    routes = load(b.ROUTES, '_settled _responses_fingerprint_keys _response_identity _matching_replay '
                  '_store_nonstream_response _message_item _response_status', web=web, logger=Mock(),
                  **constants(images, b.ROUTES, '_RESPONSES_FINGERPRINT_KEYS'))
    mixin = type('OpenAICompatRoutesMixin', (), methods(b.ROUTES, 'OpenAICompatRoutesMixin',
                 '_responses_durable_replay _handle_responses _run_idempotent _extract_output_items'))
    routes.OpenAICompatRoutesMixin = mixin
    api = load(b.API, '_admit_api_agent_request _release_pending_api_work _require_auth _make_request_fingerprint '
               '_invalid_request _coerce_request_bool _error_response _openai_error', web=web, wraps=wraps,
               hashlib=hashlib, _api_request_profile=contextvars.ContextVar('profile', default=None),
               _api_agent_request_reservation=contextvars.ContextVar('reserved', default=None),
               _api_runs=Obj(_uses_room_run_auth=nothing, _idempotency_capabilities=nothing),
               _CAPABILITY_ENDPOINTS=(), _STATIC_FEATURE_FLAGS={}, RunIdempotencyStore=None,
               _prefix_names_served_profile=lambda name: name == 'default', _idem_cache=None,
               ThreadSafeAsyncQueue=None, _responses_usage_payload=lambda usage: usage, _redact_api_error_text=str,
               _resolve_media_to_data_urls=forbid, secrets_match=lambda a, b: a == b,
               bearer_token=lambda text: text.removeprefix('Bearer '), logger=Mock())
    attrs = methods(b.API, 'APIServerAdapter', '_check_auth _expected_api_key _auth_failed_response '
                    '_handle_capabilities _handle_voice_responses _handle_voice_approval _voice_ready _parse_session_key_header')
    attrs['_handle_responses'] = api._admit_api_agent_request(mixin._handle_responses)
    adapter = type('Adapter', (mixin,), attrs)
    return Obj(**locals())


@unittest.skipUnless(__name__ == '__main__', 'explicit offline source/scratch arguments required')
class Overlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.before = b.baseline(SOURCE)
        cls.images = b.overlay(cls.before)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        for rel, data in cls.images.items():
            path = cls.root / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        modules_patch = patch.dict(sys.modules)
        modules_patch.start()
        cls.addClassCleanup(modules_patch.stop)
        cls.m = modules(cls.root, cls.images)

    def setUp(self):
        self.db = Store()
        self.history = self.root / (self._testMethodName + ".sqlite")
        self.adapter = self.new_adapter()
        self.m.turn.observe_api_turn = self.observe
        self.calls = []

    def new_adapter(self):
        a = self.m.adapter()
        runner = a.gateway_runner = Obj(_adapter_for_source=lambda src: a)
        runner.session_authority = Obj(runner=runner, persistence=self.db, profile_id='fixture', sessions={},
                                       logical_owner=str, physical_target=lambda target: target.session_id,
                                       _require_admission_open=nothing, gate_refusal=nothing, epoch=1)
        a._app = Obj(router=Obj(routes=lambda: [Obj(method='POST', resource=Obj(canonical=v.PATH),
                                                    handler=a._handle_voice_responses),
                                                Obj(method='POST', resource=Obj(canonical=v.ASK_PATH),
                                                    handler=a._handle_voice_approval)]))
        a._api_key, a._model_name, a._cors_origins = 'synthetic', 'fixture', ()
        a.db = self.db
        a._current_response_store = a._ensure_store = lambda: a.db
        a._request_audit_log_suffix = nothing
        a._run_idempotency_scope = lambda req: 'd' * 64
        a._concurrency_limited_response = a._draining_response = nothing
        a._pending_agent_requests = 0
        a._response_messages_turn_start_index = lambda *args: 0
        a._run_agent = forbid
        return a

    async def observe(self, admitted):
        a, target, row = admitted
        prepared = self.m.turn.prepare_api_execution(a, target, row['payload'])
        sid = target.session_id
        db = sqlite3.connect(self.history)
        try:
            db.execute('CREATE TABLE IF NOT EXISTS fixture(sid TEXT, content TEXT)')
            rows = [r[0] for r in db.execute('SELECT content FROM fixture WHERE sid=? ORDER BY rowid', (sid,))]
            runner = self.m.runner()
            runner._ctx = Obj(history=rows, user_config={}, channel_prompt=None)
            token = self.m.turn.api_execution.set(prepared)
            try:
                history, _, _ = runner._load_turn_history(None, False)
            finally:
                self.m.turn.api_execution.reset(token)
            self.calls.append((sid, list(history), prepared))
            db.execute('INSERT INTO fixture VALUES (?,?)', (sid, prepared['content']))
            db.commit()
        finally:
            db.close()
        return dict(final_response='sample', completed=True, messages=[]), {}

    def caps(self, request=None):
        response = asyncio.run(self.adapter._handle_capabilities(request or Request(get=True)))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return json.loads(response.body)['features'][v.MARK]

    def post(self, req=None, expected=200):
        response = asyncio.run(self.adapter._handle_voice_responses(req or Request()))
        self.assertEqual(response.status, expected)
        self.assertEqual(response.headers.get('X-Voice-Guard'), '1' if expected == 200 else None)
        self.assertEqual(self.adapter._pending_agent_requests, 0)
        return json.loads(response.body)

    def test_authenticated_non_inference_readiness(self):
        self.assertTrue(self.m.guard._hooks(self.adapter))
        self.assertIs(self.caps(), True)
        self.assertFalse(self.db.bindings or self.calls)
        for name, value in [('_api_key', ''), ('_ensure_store', lambda: None), ('_draining_response', lambda: 1)]:
            with patch.object(self.adapter, name, value):
                self.assertIs(self.caps(), False)
                self.post(expected=401 if not self.adapter._api_key else 503)
        with patch.object(self.adapter.gateway_runner, 'session_authority', None):
            self.assertIs(self.caps(), False)
            self.post(expected=503)
        with patch.object(self.db, '_db_path', None):
            self.assertIs(self.caps(), False)
            self.post(expected=503)
        with patch.object(self.adapter._app.router, 'routes', lambda: []):
            self.assertIs(self.caps(), False)
            self.post(expected=503)
        self.assertFalse(self.db.bindings or self.calls)

    def test_guard_loss_during_body_read(self):
        req = Request()
        async def read():
            self.adapter.gateway_runner.session_authority = None
            return req.raw

        req.read = read
        self.post(req, 503)
        self.assertFalse(self.calls or self.db.bindings)

    def test_auth(self):
        for auth in ('', 'Bearer invalid'):
            req = Request()
            req.headers['Authorization'] = auth
            self.post(req, 401)
            req = Request(get=True)
            req.headers['Authorization'] = auth
            self.assertEqual(asyncio.run(self.adapter._handle_capabilities(req)).status, 401)
        self.assertFalse(self.calls)

    def test_no_proxies_profiles_or_overrides(self):
        for extra in ('Origin', 'X-Forwarded-For', 'Forwarded', 'X-Hermes-Session-Key', 'X-Hermes-Session-Id',
                      'X-Voice-Guard', 'x-model', 'authorization', 'idempotency-key', 'Content-Encoding'):
            req = Request()
            req.headers[extra] = 'x'
            self.post(req, 503)
        for field in ('sockname', 'peername'):
            for addr in (None, ('192.0.2.1', 80), 'local'):
                req = Request()
                req.addresses[field] = addr
                self.post(req, 503)
        for suffix in ('?stream=true', '/'):
            req = Request()
            req.raw_path += suffix
            self.post(req, 503)
        req = Request()
        req.match_info['profile'] = 'default'
        self.post(req, 503)
        self.assertFalse(self.calls)

    def test_reject_bad_input_before_admission(self):
        for value in ['', 'other', 'speaker-' + 'A' * 32, 'speaker-' + 'a' * 31]:
            req = Request()
            req.headers['Idempotency-Key'] = value
            self.post(req, 400)
        for body in ({}, dict(fixture.BODY, input='/approve'), dict(fixture.BODY, stream=True),
                     dict(fixture.BODY, instructions='x'), dict(fixture.BODY, conversation=SID)):
            self.post(Request(body), 400)
        self.assertFalse(self.db.bindings or self.calls)

    def test_replay_and_isolation(self):
        self.db['idem:' + 'd' * 64 + ':speaker-' + '1' * 32] = {'response': {'status': 'foreign'}}
        answer = self.post()
        self.assertEqual(answer['status'], 'completed')
        self.assertEqual(answer['output'][-1]['content'][0], {'type': 'output_text', 'text': 'sample'})
        self.assertEqual(self.post(), answer)
        self.post(Request(dict(fixture.BODY, input='changed')), 409)
        self.post(Request(dict(fixture.BODY, conversation='voice-' + 'b' * 48)), 409)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], SID)
        self.assertEqual(self.calls[0][2]['settings'][v.MARK], SID)
        self.assertIsNone(self.calls[0][2]['history'])
        self.assertEqual(len(self.db), 2)  # no ordinary Responses snapshot
        self.assertEqual(len(self.db.rows), 1)

    def test_session_history_after_adapter_reconstruction(self):
        self.post()
        self.adapter = self.new_adapter()
        for name, nonce in [('b', '2'), ('a', '3')]:
            req = Request(dict(fixture.BODY, conversation='voice-' + name * 48, input='second'))
            req.headers['Idempotency-Key'] = 'speaker-' + nonce * 32
            self.post(req)
        self.assertEqual([item[1] for item in self.calls], [[], [], ['sample']])
        self.assertEqual(len(self.db.sessions), 2)

    def test_reserved_target(self):
        self.db.sessions[SID] = Obj(source='api_server')
        self.post(expected=409)
        self.db.sessions.clear()
        with patch.object(self.adapter.gateway_runner.session_authority, 'logical_owner', lambda sid: 'other'):
            self.post(expected=409)
        with self.assertRaises(Refusal):
            drive(self.m.turn.admit_api_steps(self.adapter, session_id=SID, user_message='x', conversation_history=[]))
        self.assertFalse(self.calls)

    def test_queued_revalidation_and_stock_refusal(self):
        self.post()
        a = self.adapter.gateway_runner.session_authority
        target = ref(a.profile_id, SID)
        payload = next(iter(self.db.rows.values()))['payload']
        stock = extract(self.root, self.before, b.TURN, 'check_api_turn')
        # Keep the original patched module for the remaining tests.
        try:
            with self.assertRaises(Refusal):
                stock.check_api_turn(a, target, payload)
        finally:
            extract(self.root, self.images, b.TURN, 'check_api_turn')
        for change in ({'history': []}, {'settings': {}}, {'media': []},
                       {'settings': dict(payload['api_turn_v1']['settings'], requested_model='other')}):
            altered = dict(payload, api_turn_v1={**payload['api_turn_v1'], **change})
            with self.assertRaises(Refusal):
                self.m.turn.prepare_api_execution(a, target, altered)
        with patch.object(self.m.tools, '_dispatch_authorized_once', None):
            with self.assertRaises(Refusal):
                self.m.turn.prepare_api_execution(a, target, payload)

    def test_ordinary_admission_unchanged(self):
        a, target, row = drive(self.m.turn.admit_api_steps(
            self.adapter, session_id='other', user_message='x', conversation_history=['prior']))
        data = self.m.turn.prepare_api_execution(a, target, row['payload'])
        self.assertEqual(data['history'], ['prior'])
        self.assertNotIn(v.MARK, data['settings'])
        self.assertNotIn('voice_target', data)

    def test_partial_images(self):
        for rel, blob in self.images.items():
            path = self.root / rel
            try:
                path.write_bytes(self.before.get(rel, b''))
                self.assertIs(self.caps(), False, rel)
                self.post(expected=503)
            finally:
                path.write_bytes(blob)
        self.assertIs(self.caps(), True)
        self.assertFalse(self.calls)

    def test_partial_loaded_hooks(self):
        for owner, attr in [(self.m.tools, '_dispatch_authorized_once'),
                            (self.m.tools, '_run_agent_tool_execution_middleware'),
                            (self.m.admit, 'prepare_context'), (self.m.turn, 'admit_api_steps'),
                            (self.m.guard, 'denied'), (self.m.guard, 'bind_agent'),
                            (self.m.runner, '_resolve_turn_agent'), (self.m.policy, 'tool_policy_block')]:
            with patch.object(owner, attr, nothing):
                self.assertIs(self.caps(), False)
                self.post(expected=503)
        self.assertFalse(self.calls)

    def resolve(self, agent, cached):
        turn = self.m.runner()
        turn._runner = Obj(_extract_cache_busting_config=nothing, _agent_config_signature=nothing,
                           _idle_compact_after_for_source=nothing, _apply_fallback_chain_to_agent=nothing,
                           _refresh_fallback_model=nothing)
        turn._ctx = Obj(user_config={}, source=Obj(chat_id=SID), session_id='rotated', session_key=v.ROUTE + SID,
                        enabled_toolsets=[], interim_assistant_messages_enabled=False)
        turn._skip_context_files = turn._current_message_count = nothing
        turn._cached_sid_is_dead = lambda *args: (None, False)
        turn._lookup_cached_agent = lambda *args: Obj(agent=agent if cached else None, reused=cached, evicted=None)
        turn._build_fresh_agent = lambda *args: agent
        return turn._resolve_turn_agent({'model': 'fixture', 'runtime': {}}, 'api_server', None, 1, {}, {})

    def test_agent_binding(self):
        self.adapter.gateway_runner.session_authority.physical_target = lambda target: 'rotated'
        self.post()
        agent = Obj(session_id='rotated', _gateway_session_key=v.ROUTE + SID, _chat_id=SID, tools=[1],
                    api_mode='chat_completions', provider='fixture')
        with self.assertRaises(PermissionError):
            self.resolve(agent, False)
        current = self.m.turn.api_execution
        token = current.set(self.calls[0][2])
        try:
            for cached in (False, True):
                agent.tools = [1]
                self.assertEqual(self.resolve(agent, cached), (agent, cached))
                self.assertEqual(agent.tools, [1])
                self.assertTrue(agent.skip_background_review)
                self.assertFalse(self.m.guard.detached(agent))
            with patch.dict(self.calls[0][2], voice_target='foreign'), self.assertRaises(PermissionError):
                self.resolve(agent, True)
            judge = self.m.policy.tool_policy_block
            self.assertIn('BLOCKED', judge('any', {}))  # no reachable owner here
            self.assertIsNone(judge('web_search', {}))
            with patch.object(self.m.guard, 'tool_block', side_effect=RuntimeError):
                self.assertIn('BLOCKED', judge('web_search', {}))
            with patch.object(self.m.policy, '_evaluate', lambda *a: 'BLOCKED: own rule'):
                self.assertEqual(judge('web_search', {}), 'BLOCKED: own rule')
            agent._chat_id = 'other'
            with self.assertRaises(PermissionError):
                self.resolve(agent, True)
        finally:
            current.reset(token)
        self.assertIsNone(self.m.policy.tool_policy_block('any', {}))
        self.assertTrue(self.m.guard.detached(agent))
        self.assertTrue(self.m.guard.denied(agent))

    def test_real_executor_both_boundaries(self):
        te = self.m.tools
        callback = Mock(side_effect=forbid)
        for name in ('memory', 'tool_call', 'terminal', 'delegate_task', 'skill_manage', 'mcp__x', 'unknown'):
            for agent in (Obj(session_id=SID), Obj(session_id='rotated', _gateway_session_key=v.ROUTE + SID),
                          Obj(_voice_guard_v1=True)):
                advance = Mock()
                state = te._run_agent_tool_execution_middleware(agent, function_name=name, function_args={},
                    effective_task_id='t', tool_call_id='c', execute=callback, begin_execution=advance)
                self.assertTrue(state.blocked)
                self.assertFalse(state.dispatched)
                self.assertIs(json.loads(state.result)['executed'], False)
                advance.assert_called_once_with(None)
                state.blocked = False
                result = te._dispatch_authorized_once(agent, state, te._ToolCallRef(name, {}, 't', 'c', []),
                    execute=callback, scope_block=None, display_index=None, begin_execution=advance,
                    authorization_gate=None, sdk_wrappers=[callback])
                self.assertTrue(state.blocked)
                self.assertIs(json.loads(result)['executed'], False)
                self.assertEqual(advance.call_count, 2)
        callback.assert_not_called()

    def test_planned_provider_payload(self):
        provider = sys.modules['agent.turn_api_request']
        agent = Obj(session_id=SID, api_mode='chat_completions', provider='fixture', tools=[])
        agent._build_api_kwargs = lambda m: {'messages': m}
        self.assertEqual(provider.build_planned_kwargs(agent, [], []), {'messages': []})
        agent._build_api_kwargs = lambda m: {'tools': [{'type': 'mcp'}]}
        with self.assertRaises(PermissionError):
            provider.build_planned_kwargs(agent, [], [])

    def test_nonvoice_dispatch_control(self):
        te = self.m.tools
        cm = lambda *args: nullcontext()
        # The stubs below replace shared names: put them back for the tests that follow.
        for name in ('approval.tool_policy', 'agent.relay_tools', 'hermes_cli.middleware'):
            if name in sys.modules:
                self.addCleanup(vars(sys.modules[name]).update, dict(vars(sys.modules[name])))
        stub('approval.tool_policy', tool_policy_block=nothing)
        stub('agent.terminal_approval_batch', prepare_current_terminal=nothing, bind_prepared_dispatch=lambda f: f)
        stub('agent.tool_attempts', bind_attempt_recorder=lambda f: f)
        stub('tools.mcp.elicitation', bound_form_asker=cm)
        stub('agent.relay_tools', execute=lambda name, args, cb, **kw: (cb(args), args))
        stub('hermes_cli.middleware', agent_tool_wrappers=lambda: ([], []),
             apply_tool_request_middleware=lambda name, args, **kw: Obj(payload=args, trace=[]),
             run_tool_execution_middleware=lambda name, args, cb, **kw: cb(args))
        agent = Obj(session_id='normal', tool_progress_callback=None,
                    _tool_guardrails=Obj(before_call=lambda *a: Obj(allows_execution=True)))
        execute = Mock(return_value='ran')
        with patch.dict(vars(te), has_effect_fence=nothing, tool_hook_ids=lambda *a: {}, approvals_checked=cm,
                        _pre_tool_block=lambda agent, ref: (None, ref.args), ApprovalSnapshot=Obj(of=nothing),
                        fenced_refusal=nothing, coerce_tool_args=lambda n, a: a, _pruned_arguments_block=nothing,
                        refuse_unrecorded_dispatch=nothing, _release_post_claim=lambda: True,
                        _begin_tool_execution=nothing, emit_on_tool_start=nothing, bound_tool_progress=cm,
                        collect_dispatch_facts=lambda: nullcontext(dict), session_worktrees=Obj(recording_nested_calls=cm),
                        enforcing=cm, _run_with_activity_heartbeat=lambda a, name, fn: fn()):
            state = te._run_agent_tool_execution_middleware(agent, function_name='synthetic', function_args={},
                effective_task_id='t', tool_call_id='c', execute=execute)
        self.assertTrue(state.dispatched and not state.blocked)
        self.assertEqual(state.result, 'ran')
        execute.assert_called_once_with({})

    def test_pins_and_route_registration(self):
        for name in self.before:
            with self.subTest(name=name), self.assertRaises(ValueError):
                b.overlay({**self.before, name: self.before[name] + b' '})
        self.assertNotIn(v.PATH.encode(), self.before[b.API])
        self.assertIn(b'("POST", "/v1/voice/responses", self._handle_voice_responses)', self.images[b.API])
        self.assertIn(b'("POST", "/v1/voice/approval", self._handle_voice_approval)', self.images[b.API])
        self.assertNotIn('gateway/run_turn_runner.py', self.images)
        self.assertNotIn('agent/agent_runtime_helpers.py', self.images)

    def test_patch_roundtrip(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            work = Path(tmp)
            out = work / 'patches'
            report = b.build(SOURCE, out)
            with self.assertRaises(FileExistsError):
                b.build(SOURCE, out)
            for rel, blob in self.before.items():
                (work / rel).parent.mkdir(exist_ok=True, parents=True)
                (work / rel).write_bytes(blob)
            for label, expected in [('forward.patch', self.images), ('reverse.patch', self.before)]:
                self.assertEqual(b.digest((out / label).read_bytes()), report['patches'][label])
                b.git(work, 'apply', '--check', '--whitespace=error', str(out / label))
                b.git(work, 'apply', '--whitespace=error', str(out / label))
                self.assertEqual({str(p.relative_to(work)): p.read_bytes() for p in work.rglob('*.py')}, expected)


if __name__ == '__main__':
    if len(sys.argv) != 3 or not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit('usage: python -ISB checks/test_guard_overlay.py SOURCE SCRATCH')
    SOURCE, SCRATCH = (Path(arg).resolve(strict=True) for arg in sys.argv[1:])
    if SCRATCH.is_relative_to(SOURCE) or SCRATCH.is_relative_to(fixture.ROOT):
        raise SystemExit('scratch must be outside both checkouts')
    unittest.main(argv=[sys.argv[0]], verbosity=2)
