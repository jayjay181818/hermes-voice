"""Build a deterministic review patch and its inverse. No install/apply mode."""
from __future__ import annotations

import argparse
import difflib
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

COMMIT = 'd8778557d325ba4ad5c7da02ec9717c7e7b72e66'  # v1.1.2
API = 'gateway/platforms/api_server.py'
ROUTES = 'gateway/platforms/api_server_openai_routes.py'
ADMIT = 'gateway/platforms/api_server_response_admissions.py'
TURN = 'gateway/session_api_turn.py'
EXECUTION = 'gateway/session_execution.py'
TOOLS = 'agent/tool_executor.py'
POLICY = 'approval/tool_policy.py'
PROVIDER = 'agent/turn_api_request.py'
NEW = 'agent/voice_guard.py'
PINS = {
    API: '113dca881c6c32fbfdf44a3f75d70b069eec55b53bcf809c05850c5653b54810',
    ROUTES: '56fa3cc56b0127560d36535fb4495fcaac63fb27309c51f014534d043cb2bf64',
    ADMIT: '58f474e9429dd595a9b13202bd4956a6a5c1391fc7dfa7621558b7c45a2dbd93',
    TURN: 'e01327dea8eaf0f79862e84ef32725e0499bd01e2a633deb645458bdf51bbd29',
    EXECUTION: '7ac9496ed4f094abef45021c2b5865a61225d7b6af2ef39f9e009503440abec5',
    TOOLS: '1f7871039aff926abd499cce36c79028b597c599155d0c74ce2ba212b0513ac2',
    POLICY: '81f86d6693a7ea809406239ec6617a18e7906814549af48e633e0e3ff9730727',
    PROVIDER: '8a6ded373067db3b85e493af14ace7a7234fc28a132fc48a666374680473c5cc',
}


def digest(data):
    return sha256(data).hexdigest()


def git(source, *args):
    # Local plumbing only. Do not consult user/system Git setup, replacements,
    # external diff drivers, hooks, filters, or a partial clone's promisor.
    env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_ALLOW_PROTOCOL='',
               GIT_NO_LAZY_FETCH='1')
    return subprocess.check_output(['git', '-C', str(source), '-c', 'core.hooksPath=' + os.devnull,
                                    '-c', 'core.fsmonitor=false', *args], env=env)


def baseline(source):
    source = source.resolve(strict=True)
    if git(source, 'rev-parse', 'HEAD').decode().strip() != COMMIT:
        raise ValueError('expected the pinned v1.1.2 revision')
    if os.path.lexists(source / NEW):
        raise ValueError('new module already present')
    result = {}
    for name, pin in PINS.items():
        path = source / name
        blob = git(source, 'cat-file', 'blob', COMMIT + ':' + name)
        if (digest(blob) != pin or path.resolve() != path or not path.is_file()
                or path.read_bytes() != blob):
            raise ValueError('not a clean pinned input: ' + name)
        result[name] = blob
    return result


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('missing or ambiguous insertion point: ' + old[:60])
    return text.replace(old, new)


def overlay(before):
    if {name: digest(data) for name, data in before.items()} != PINS:
        raise ValueError('input set differs from pins')
    files = {name: blob.decode('utf-8') for name, blob in before.items()}

    def replace(name, old, new):
        files[name] = once(files[name], old, new)

    def after(name, line, addition):
        replace(name, line + '\n', line + '\n' + addition)

    after(API, '    _handle_responses = _admit_api_agent_request(OpenAICompatRoutesMixin._handle_responses)', '''
    async def _handle_voice_responses(self, request):
        from agent.voice_guard import handle_voice
        return await handle_voice(self, request, web)

    async def _handle_voice_approval(self, request):
        from agent.voice_guard import handle_approval
        return await handle_approval(self, request, web)

    def _voice_ready(self, request):
        try:
            from agent.voice_guard import ready
            return ready(self, request) is True
        except Exception:
            return False
''')
    after(API, '            ("POST", "/v1/responses", self._handle_responses),',
          '            ("POST", "/v1/voice/responses", self._handle_voice_responses),\n'
          '            ("POST", "/v1/voice/approval", self._handle_voice_approval),\n')
    after(API, '                self._app.router.add_route(method, path, handler)',
          '                if path in ("/v1/voice/responses", "/v1/voice/approval"):\n                    continue\n')
    after(API, '            **_STATIC_FEATURE_FLAGS,',
          '            "voice_guard_v1": self._voice_ready(request),\n')
    replace(API, '                if len(entry) < 3 or features[entry[2]]},\n        })',
            '                if len(entry) < 3 or features[entry[2]]},\n        }, headers={"Cache-Control": "no-store"})')

    # This is a server-only kwarg, never a header, body field or path inference.
    replace(ROUTES, '_handle_responses(self, request: web.Request)',
            '_handle_responses(self, request: web.Request, *, voice=False)')
    replace(ROUTES, '_responses_durable_replay(self, request: web.Request, body: dict[str, Any], stream: bool)',
            '_responses_durable_replay(self, request: web.Request, body: dict[str, Any], stream: bool, *, voice=False)')
    after(ROUTES, '            idempotency_scope = self._run_idempotency_scope(request)', '''            if voice:
                from agent.voice_guard import voice_scope
                idempotency_scope = voice_scope(idempotency_scope)
''')
    replace(ROUTES, '''            body = await request.json()
        except Exception:
            return _invalid_request("Invalid JSON in request body")
        raw_input = body.get("input")''', '''            if voice:
                from agent.voice_guard import voice_body
                body = voice_body(await request.read())
            else:
                body = await request.json()
        except Exception:
            return _invalid_request("Invalid JSON in request body")
        raw_input = body.get("input")''')
    replace(ROUTES, '        store = _coerce_request_bool(body.get("store"), default=True)',
            '        store = not voice and _coerce_request_bool(body.get("store"), default=True)')
    replace(ROUTES, '            request, body, stream)\n        if replayed is not None:', '''            request, body, stream, voice=voice)
        if voice and (not durable_key or stream or gateway_session_key is not None):
            return _error_response('Voice admission unavailable', 503)
        if replayed is not None:''')
    replace(ROUTES, '                self, request, body, gateway_session_key, durable_key, idempotency_scope, idempotency_key)',
            '                self, request, body, gateway_session_key, durable_key, idempotency_scope, idempotency_key, voice=voice)')
    replace(ROUTES, '        final_response = _resolve_media_to_data_urls(result.get("final_response", ""))', '''        final_response = result.get("final_response", "")
        if not voice:
            final_response = _resolve_media_to_data_urls(final_response)''')
    replace(ROUTES, '        full_history = self._build_response_conversation_history(',
            '        full_history = [] if voice else self._build_response_conversation_history(')
    replace(ROUTES, '        response_headers = {"X-Hermes-Session-Id": _effective_session_id}',
            '        response_headers = {} if voice else {"X-Hermes-Session-Id": _effective_session_id}')
    replace(ADMIT, 'gateway_session_key, durable_key, scope, key):', 'gateway_session_key, durable_key, scope, key, *, voice=False):')
    after(ADMIT, '    """Validate first-time requests; exact retries use the accepted payload and result only."""', '''    if voice:
        from agent.voice_guard import admit_voice
        return await admit_voice(adapter, request, body, durable_key, scope, key)
''')

    # Never add a null setting to ordinary turns: that would invalidate their retry identity.
    replace(TURN, "        if set(data['settings']) - set(_SETTING_KEYS):", '''        from agent.voice_guard import check_payload
        extra = check_payload(adapter, authority, ref, payload, data['settings'])
        if set(data['settings']) - set(_SETTING_KEYS) - extra:''')
    after(TURN, '    settings = {key: kwargs.get(key) for key in _SETTING_KEYS}', '''    from agent.voice_guard import check_target
    check_target(adapter, authority, store, sid, kwargs, settings)
''')
    replace(TURN, '    check_api_settings(adapter, settings)\n    return adapter', '''    if 'api_turn_v1' not in payload:
        from agent.voice_guard import check_payload
        check_payload(adapter, authority, ref, payload, settings)
    check_api_settings(adapter, settings)
    return adapter''')
    replace(TURN, "            'live': authority.sessions[ref.session_id]}", '''            **({'voice_target': authority.physical_target(ref)} if 'voice_guard_v1' in settings else {}),
            'live': authority.sessions[ref.session_id]}''')
    after(EXECUTION, '        agent = found.agent', '''        from agent.voice_guard import bind_agent
        if agent is not None:
            bind_agent(ctx, agent, api_execution.get())
''')
    after(EXECUTION, '                    skip_context_files,\n                )',
          '                bind_agent(ctx, agent, api_execution.get())\n')

    # These short circuits precede Relay, plugin middleware, approvals and SDK wrappers.
    # Advance the concurrent order gate without publishing a tool-start callback.
    after(TOOLS, '    """Run Relay rewrites before Hermes policy and dispatch exactly once."""', '''    from agent.voice_guard import DENIAL, detached
    if detached(agent):
        if begin_execution is not None:
            begin_execution(None)
        return _ManagedToolResult(result=DENIAL, args=function_args, middleware_trace=[],
                                  blocked=True, dispatched=False)
''')
    after(TOOLS, '        return _blocked_tool_result(agent, ref, block_body=body, block_error_type=error_type, guardrail_decision=decision)', '''
    from agent.voice_guard import DENIAL, detached
    if detached(agent):
        _advance_start_order()
        state.blocked = True
        return DENIAL
''')
    # Both of Hermes' dispatch paths, direct and nested, judge the final arguments here, and a
    # fault inside it blocks the call. The profile's own rules are applied first.
    replace(POLICY, '        return _evaluate(tool_name, args, approval_callback)\n', '''        from agent.voice_guard import tool_block
        return _evaluate(tool_name, args, approval_callback) or tool_block(tool_name, args)
''')
    after(PROVIDER, '    sanitize_outbound_kwargs(agent, api_kwargs)', '''    from agent.voice_guard import check_provider
    check_provider(agent, api_kwargs)
''')
    after(PROVIDER, '        _llm_middleware_trace = []', '''    from agent.voice_guard import check_provider
    check_provider(agent, api_kwargs)
''')
    data = {name: text.encode('utf-8') for name, text in files.items()}
    images = {name: digest(blob) for name, blob in data.items()}
    template = Path(__file__).with_name('voice_guard.py').read_text(encoding='utf-8')
    template = once(template, '_IMAGES = {}  # filled by builder',
                    '_IMAGES = ' + json.dumps(images, sort_keys=True, indent=4))
    data[NEW] = once(template, "_SELF = 'unbuilt'", f"_SELF = '{digest(template.encode())}'").encode()
    for name, blob in data.items():
        compile(blob, name, 'exec', dont_inherit=True)  # syntax only; never import the target
    return data


def diff(before, after):
    lines = []
    for name in sorted(before.keys() | after.keys()):
        lines.append(f'diff --git a/{name} b/{name}\n')
        if name not in before:
            lines.append('new file mode 100644\n')
        if name not in after:
            lines.append('deleted file mode 100644\n')
        lines.extend(difflib.unified_diff(
            before.get(name, b'').decode().splitlines(True), after.get(name, b'').decode().splitlines(True),
            'a/' + name if name in before else '/dev/null', 'b/' + name if name in after else '/dev/null'))
    return ''.join(lines).encode()


def build(source, out):
    if os.path.lexists(out):
        raise FileExistsError('scratch output must be new')
    source, out = source.resolve(strict=True), out.resolve()
    project = Path(__file__).resolve().parents[1]
    if out.is_relative_to(source) or out.is_relative_to(project):
        raise ValueError('choose a fresh scratch output outside both repositories')
    before = baseline(source)
    after = overlay(before)
    patches = {'forward.patch': diff(before, after), 'reverse.patch': diff(after, before)}
    report = {'commit': COMMIT, 'before': PINS,
              'after': {p: digest(data) for p, data in after.items()},
              'patches': {p: digest(data) for p, data in patches.items()}}
    out.mkdir(mode=0o700)
    for name, data in patches.items():
        with (out / name).open('xb') as fp:
            fp.write(data)
    with (out / 'manifest.json').open('x', encoding='utf-8') as fp:
        json.dump(report, fp, indent=2, sort_keys=True)
        fp.write('\n')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.out)['patches'], sort_keys=True))
