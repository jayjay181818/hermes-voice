"""Default API voice lane. Installed as agent.voice_guard by the offline builder.

No prompt, tool name, client option or approval result can grant execution.
"""
from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
from pathlib import Path
import re
import sys
import unicodedata

PATH = '/v1/voice/responses'
CAPS = '/v1/capabilities'
MARK = 'voice_guard_v1'
PREFIX = 'voice-v1-'
ROUTE = 'agent:main:api_server:dm:'
DENIAL = '{"error":"voice_tools_disabled","executed":false}'
_IMAGES = {}  # filled by builder
_SELF = 'unbuilt'


def reserved(value):
    return isinstance(value, str) and re.fullmatch(PREFIX + '[0-9a-f]{48}', value) is not None


def in_voice_turn():
    # Also covers nested registry/inline execution with no agent argument.
    module = sys.modules.get('gateway.session_api_turn')
    current = getattr(module, 'api_execution', None)
    execution = current.get() if current is not None else None
    return bool(execution and MARK in execution['settings'])


def denied(agent):
    # Context propagation alone isn't sufficient for workers. Compression can
    # rotate session_id; the canonical chat, routing key and stamp don't rotate.
    key = getattr(agent, '_gateway_session_key', None)
    return (getattr(agent, '_voice_guard_v1', None) is True
            or reserved(getattr(agent, 'session_id', None))
            or reserved(getattr(agent, '_chat_id', None))
            or (isinstance(key, str) and key.startswith(ROUTE) and reserved(key[len(ROUTE):]))
            or in_voice_turn())


def check_provider(agent, payload):
    if not denied(agent):
        return
    # No command/app-server transports, opaque hosted tools or injected
    # extension requests. Keep the configured text model, or refuse the turn.
    if (agent.api_mode not in {'chat_completions', 'codex_responses', 'anthropic_messages', 'bedrock_converse'}
            or agent.provider == 'moa' or not isinstance(payload, dict)):
        raise PermissionError('unsupported voice transport')
    for body in (payload, payload.get('extra_body', {})):
        if not isinstance(body, dict) or any(body.get(k) for k in (
                'tools', 'functions', 'plugins', 'mcp_servers', 'tool_resources', 'toolConfig')) or (
                'web_search_options' in body or 'computer_use' in body):
            raise PermissionError('voice request must be text only')


def _hooks(adapter):
    """Reject mixed builds before admission AND before resumed execution.

    File pins catch partial hunks; check loaded entry points too (stale modules,
    missing wrappers, a replaced method on the runner or adapter). Not a sandbox
    against arbitrary Python in this process. No inference or tool probes.
    """
    from agent import tool_executor, turn_api_request
    from tools import context
    from gateway import session_api_turn, session_execution
    from gateway.run_turn_runner import TurnRunner
    from gateway.platforms import api_server, api_server_openai_routes, api_server_response_admissions

    modules = (api_server, api_server_openai_routes, api_server_response_admissions,
               session_api_turn, session_execution, tool_executor, context, turn_api_request)
    helper = Path(__file__).resolve()
    root = helper.parents[1]
    template = helper.read_bytes().replace(_SELF.encode(), b'unbuilt', 1)
    if (len(_IMAGES) != len(modules) or hashlib.sha256(template).hexdigest() != _SELF
            or any(globals().get(fn.__name__) is not fn for fn in _BOUND)):
        return False
    for module in modules:
        rel = module.__name__.replace('.', '/') + '.py'
        path = root / rel
        if (Path(module.__file__).resolve() != path or
                hashlib.sha256(path.read_bytes()).hexdigest() != _IMAGES[rel]):
            return False
    checks = (
        (adapter._handle_voice_responses, api_server, 'handle_voice'),
        (adapter._handle_capabilities, api_server, '_voice_ready'),
        (adapter._handle_responses, api_server_openai_routes, 'voice_body'),
        (adapter._responses_durable_replay, api_server_openai_routes, 'voice_scope'),
        (api_server_response_admissions.prepare_context, api_server_response_admissions, 'admit_voice'),
        (session_api_turn.admit_api_steps, session_api_turn, 'check_target'),
        (session_api_turn.check_api_turn, session_api_turn, 'check_payload'),
        (session_api_turn.prepare_api_execution, session_api_turn, 'physical_target'),
        (TurnRunner._resolve_turn_agent, session_execution, 'bind_agent'),
        (tool_executor._run_agent_tool_execution_middleware, tool_executor, 'denied'),
        (tool_executor._dispatch_authorized_once, tool_executor, 'denied'),
        (context.hosted_tool_refusal, context, 'in_voice_turn'),
        (turn_api_request.build_planned_kwargs, turn_api_request, 'check_provider'),
        (turn_api_request.build_request_payload, turn_api_request, 'check_provider'),
    )
    for hook, module, symbol in checks:
        fn = inspect.unwrap(hook)
        if fn.__globals__ is not vars(module) or symbol not in fn.__code__.co_names:
            return False
    return (adapter._handle_responses.__wrapped__ is api_server_openai_routes.OpenAICompatRoutesMixin._handle_responses
            and session_execution.api_execution is session_api_turn.api_execution
            and tool_executor.hosted_tool_refusal is context.hosted_tool_refusal
            and TurnRunner._resolve_turn_agent is session_execution.GatewaySessionAgentMixin._resolve_turn_agent)


def _available(adapter):
    try:
        return _check_runtime(adapter)
    except Exception:
        return False


def _check_runtime(adapter):
    from gateway.platforms import api_server
    from gateway.session_authorities import require_active_authority
    runner = adapter.gateway_runner
    if (not adapter._api_key or not adapter._expected_api_key() or getattr(adapter, 'room_turns_only', False)
            or not api_server._prefix_names_served_profile('default')
            or getattr(runner, 'session_authority', None) is None
            or adapter._draining_response() is not None or not _hooks(adapter)):
        return False
    authority = require_active_authority(runner, adapter._ensure_store)
    if (authority is not runner.session_authority or authority.runner is not runner
            or authority.persistence is None or not adapter._current_response_store()._db_path):
        return False
    authority._require_admission_open()
    return True


_BASE_HEADERS = {'authorization', 'accept', 'accept-encoding', 'host', 'connection',
                 'user-agent', 'cache-control', 'pragma'}
_POST_HEADERS = {'content-type', 'content-length', 'idempotency-key'}


def ready(adapter, request, *, post=False):
    try:
        from gateway.platforms.api_server import _api_request_profile
        if (request.method != ('POST' if post else 'GET') or request.raw_path != (PATH if post else CAPS)
                or _api_request_profile.get() is not None or request.match_info.get('profile')):
            return False
        peer = request.transport.get_extra_info('peername')
        local = request.transport.get_extra_info('sockname')
        if not all(isinstance(addr, tuple) and ipaddress.ip_address(addr[0]).is_loopback
                   for addr in (peer, local)):
            return False
        host = f'[{local[0]}]' if ':' in local[0] else local[0]
        names = [key.lower() for key in request.headers]
        allowed = _BASE_HEADERS | _POST_HEADERS if post else _BASE_HEADERS
        if (len(names) != len(set(names)) or not set(names) <= allowed
                or request.headers.get('Host') != f'{host}:{local[1]}'
                or not request.headers.get('Authorization') or adapter._check_auth(request) is not None):
            return False
        if not any(route.method == 'POST' and route.resource.canonical == PATH
                   and route.handler == adapter._handle_voice_responses for route in adapter._app.router.routes()):
            return False
        return _available(adapter)
    except Exception:
        return False


def _unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError('duplicate field')
    return result


def _utterance(value):
    if (type(value) is not str or not 0 < len(value) <= 2000 or not value.strip()
            or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for c in value)):
        return False
    text = unicodedata.normalize('NFKC', value).strip()
    return not (text.startswith(('/', '!', '\\', '∕', '⁄', '@', '$', '>'))
                or re.search(r'(?:^|\s)(?:MEDIA:|data:|file:|@file:|@folder:)', text, re.I))


def voice_body(raw):
    if not 0 < len(raw) <= 32768:
        raise ValueError('invalid length')
    body = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    if (type(body) is not dict or set(body) != {'input', 'conversation'} or not _utterance(body['input'])
            or type(body['conversation']) is not str or not re.fullmatch(r'voice-[0-9a-f]{48}', body['conversation'])):
        raise ValueError('invalid voice request')
    return body


def voice_scope(scope):
    # Stock scopes are hex. A client-chosen idempotency key cannot create this namespace.
    if not re.fullmatch('[0-9a-f]{64}', scope):
        raise ValueError('invalid scope')
    return 'voice-v1.' + scope


async def handle_voice(adapter, request, web):
    def refuse(status):
        return web.json_response({'error': 'voice unavailable'}, status=status,
                                 headers={'Cache-Control': 'no-store'})
    try:
        if adapter._check_auth(request) is not None or not adapter._api_key:
            return refuse(401)
        if not ready(adapter, request, post=True):
            return refuse(503)
        if (not re.fullmatch(r'speaker-[0-9a-f]{32}', request.headers.get('Idempotency-Key', ''))
                or request.headers.get('Content-Type', '').lower() != 'application/json'
                or not request.content_length or not 0 < request.content_length <= 32768):
            return refuse(400)
        response = await adapter._handle_responses(request, voice=True)
        if response.status != 200:
            return refuse(response.status if 400 <= response.status < 600 else 503)
        data = json.loads(response.body)
        if data.get('status') != 'completed' or data.get('error') or data.get('object') != 'response':
            return refuse(502)
        final = data['output'][-1]
        if (final.get('type') != 'message' or final.get('role') != 'assistant'
                or not any(part.get('type') == 'output_text' and isinstance(part.get('text'), str)
                           and part['text'].strip() for part in final['content'])):
            return refuse(502)
        # Don't return a replay header, reasoning, intermediate tool args or session handles.
        envelope = {k: data[k] for k in ('id', 'object', 'status', 'created_at', 'model', 'usage')}
        return web.json_response({**envelope, 'output': [final]}, headers={
            'X-Voice-Guard': '1', 'Cache-Control': 'no-store'})
    except Exception:
        return refuse(503)


async def admit_voice(adapter, request, body, durable_key, scope, key):
    from gateway.platforms.api_server_response_admissions import _admit, request_binding
    from persistence import AuthorityRefusal
    if (not durable_key or not scope.startswith('voice-v1.') or not ready(adapter, request, post=True)):
        raise AuthorityRefusal('permission_denied')
    sid = PREFIX + body['conversation'][6:]
    kwargs = dict(user_message=body['input'], conversation_history=[], history_from_session=True,
                  session_id=sid, gateway_session_key=None, voice_guard_v1=sid)
    context = await _admit(adapter, durable_key, f'responses:{scope}:{key}',
                           request_binding(adapter, request, durable_key), kwargs, adapter._model_name)
    if context['session_id'] != sid or context['user_message'] != body['input']:
        raise AuthorityRefusal('admission_conflict')
    return context, None


def check_target(adapter, authority, store, sid, kwargs, settings):
    """Only the internal admission can select the reserved logical owner."""
    from persistence import AuthorityRefusal
    from gateway.session_api_turn import api_settings
    from gateway.session_contract import SessionRef
    requested = kwargs.get('session_id')
    if not (reserved(sid) or reserved(requested) or MARK in kwargs):
        return
    if (not reserved(sid) or sid != requested or sid != kwargs.get(MARK)
            or kwargs.get('gateway_session_key') is not None or kwargs.get('history_from_session') is not True
            or not _available(adapter) or authority is not adapter.gateway_runner.session_authority):
        raise AuthorityRefusal('permission_denied')
    if store.sessions.get(sid) is not None:
        saved = api_settings(authority, SessionRef(authority.profile_id, sid))
        if saved.get(MARK) != sid:
            raise AuthorityRefusal('admission_conflict')
    # An extra setting is intentionally incompatible with stock check_api_turn:
    # rolling back with a queued voice admission must not turn it into normal work.
    settings[MARK] = sid


def check_payload(adapter, authority, ref, payload, settings):
    """Permit the extra setting only following full revalidation."""
    from persistence import AuthorityRefusal
    sid = ref.session_id
    if not (reserved(sid) or MARK in settings):
        return set()
    from gateway.session_api_turn import _SETTING_KEYS
    data = payload.get('api_turn_v1')
    live = authority.sessions[sid]
    defaults = dict.fromkeys(_SETTING_KEYS)
    defaults.update(voice_guard_v1=sid, route_source='global', confirmed_runtime_lock=False,
                    session_history_delivery='')
    if (not reserved(sid)
            or not _available(adapter) or authority is not adapter.gateway_runner.session_authority
            or not data or set(data) != {'settings', 'history'} or data['history'] is not None
            or settings != defaults or settings.get('confirmed_runtime_lock') is not False
            or not _utterance(payload.get('text')) or live.source.chat_id != sid
            or live.route != ROUTE + sid or authority.logical_owner(sid) != sid):
        raise AuthorityRefusal('permission_denied')
    return {MARK}


def bind_agent(ctx, agent, execution):
    """Require independent source, route, execution and agent identities to agree."""
    sid = getattr(ctx.source, 'chat_id', None)
    settings = execution['settings'] if execution else {}
    if not (reserved(sid) or reserved(ctx.session_id) or MARK in settings or denied(agent)):
        return
    if (not reserved(sid) or settings.get(MARK) != sid or execution['history'] is not None
            or ctx.session_key != ROUTE + sid or execution['live'].route != ctx.session_key
            or agent._gateway_session_key != ctx.session_key or agent._chat_id != sid
            or execution.get('voice_target') != ctx.session_id or not ctx.session_id
            or agent.session_id != ctx.session_id or not in_voice_turn()):
        raise PermissionError('voice identity mismatch')
    agent._voice_guard_v1 = True
    agent.skip_background_review = True
    agent.tools = []
    agent.valid_tool_names = set()
    check_provider(agent, {})


# Accidental hot replacement must not leave readiness green.
_BOUND = (reserved, in_voice_turn, denied, check_provider, check_target, check_payload,
          bind_agent, voice_body, _utterance, voice_scope, admit_voice, handle_voice)
