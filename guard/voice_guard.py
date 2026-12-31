"""Default API voice lane. Installed as agent.voice_guard by the offline builder.

Voice turns use the profile's own tools. A wake word identifies nobody, so lookups and
lights run, and any other call waits for one yes: a tap by the owner in the owner's own
Telegram chat, or a yes said aloud at the speaker, which the owner chose to accept from
whoever is near it. No answer, no chat, a lost context or any fault means the call is not run.
"""
from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
import logging
from pathlib import Path
import re
import sys
import threading
import time
import unicodedata
import uuid

PATH = '/v1/voice/responses'
ASK_PATH = '/v1/voice/approval'
CAPS = '/v1/capabilities'
MARK = 'voice_guard_v1'
PREFIX = 'voice-v1-'
ROUTE = 'agent:main:api_server:dm:'
DENIAL = '{"error":"voice_tools_disabled","executed":false}'
_IMAGES = {}  # filled by builder
_SELF = 'unbuilt'


def reserved(value):
    return isinstance(value, str) and re.fullmatch(PREFIX + '[0-9a-f]{48}', value) is not None


def _execution():
    # Copied into tool threads, nested calls and delegated agents along with their context.
    module = sys.modules.get('gateway.session_api_turn')
    current = getattr(module, 'api_execution', None)
    execution = current.get() if current is not None else None
    return execution if execution and MARK in execution['settings'] else None


def in_voice_turn():
    return _execution() is not None


def denied(agent):
    # Context propagation alone isn't sufficient for workers. Compression can
    # rotate session_id; the canonical chat, routing key and stamp don't rotate.
    key = getattr(agent, '_gateway_session_key', None)
    return (getattr(agent, '_voice_guard_v1', None) is True
            or reserved(getattr(agent, 'session_id', None))
            or reserved(getattr(agent, '_chat_id', None))
            or (isinstance(key, str) and key.startswith(ROUTE) and reserved(key[len(ROUTE):]))
            or in_voice_turn())


def detached(agent):
    """A voice agent whose turn cannot be identified: nothing could ask the owner, so run nothing."""
    return denied(agent) and not in_voice_turn()


# Lookups that change nothing. Files, long-term memory, past chats, finances, health, messages and every
# unknown or new tool are deliberately absent: those ask.
FREE = frozenset({
    'web_search', 'x_search', 'tool_search', 'tool_describe', 'skills_list', 'skill_view',
    'todo_list', 'ha_list_services', 'spotify_search',
    'mcp__ha_mcp__ha_list_services', 'mcp__ha_mcp__ha_list_floors_areas',
    'mcp__context7__resolve_library_id', 'mcp__context7__query_docs',
    'mcp__folync__get_stock_quote', 'mcp__folync__get_price_at', 'mcp__folync__get_price_history'})
_LIGHT_DATA = {'brightness', 'brightness_pct', 'brightness_step_pct', 'color_name', 'color_temp_kelvin',
               'rgb_color', 'hs_color', 'transition'}
# Pages on sites whose logs a stranger cannot read, so an address cannot carry anything to one.
_SITES = ('bbc.co.uk', 'bbc.com', 'metoffice.gov.uk', 'gov.uk', 'nhs.uk', 'wikipedia.org')
# Nothing that shows who is home, where a phone is, or whether a door is locked.
_HOME = re.compile(r'(?:weather|sun|light)\.[a-z0-9_]+'
                   r'|sensor\.(?![a-z0-9_]*(?:body|person|skin|wrist|basal|fever))(?:[a-z0-9]+_)*(?:temperature|humidity|rain|wind_speed|air_quality|aqi|co2|pm25|pm2_5)')
ASK_SECONDS = 110   # for all the questions of one request together; the speaker is waiting
TURN_SECONDS = 125   # no question outlives the relay's own wait for the whole request
ASK_LIMIT = 4
_asking = threading.Lock()
_spoken = {}   # route: the one question that may be answered aloud now. Changed under the approval lock.
_SAY = {'terminal': 'run a command', 'execute_code': 'run a script', 'browser_exec': 'run a browser script',
        'read_file': 'read a file', 'write_file': 'write a file', 'patch': 'change a file',
        'search_files': 'search files', 'memory': 'change its memory', 'session_search': 'search past chats',
        'delegate_task': 'start another agent', 'cronjob_manage': 'change scheduled jobs',
        'ha_call_service': 'control the home', 'mcp__ha_mcp__ha_call_service': 'control the home'}
SAY_DETAIL = 300


def _light(name, args):
    if name not in ('ha_call_service', 'mcp__ha_mcp__ha_call_service') or not isinstance(args, dict):
        return False
    given = {k: v for k, v in args.items() if v is not None}
    data = given.get('data', {})
    if isinstance(data, str):
        data = json.loads(data or '{}', object_pairs_hook=_unique)
    ids = given.get('entity_id')
    ids = [part.strip(' ') for part in ids.split(',')] if isinstance(ids, str) else ids
    return (set(given) <= {'domain', 'service', 'entity_id', 'data'} and given.get('domain') == 'light'
            and given.get('service') in ('turn_on', 'turn_off', 'toggle')
            and isinstance(ids, list) and bool(ids)
            and all(isinstance(i, str) and re.fullmatch(r'light\.[a-z0-9_]+', i) for i in ids)
            and isinstance(data, dict) and set(data) <= _LIGHT_DATA)


def _lookup(name, args):
    if not isinstance(args, dict):
        return False
    given = {k: v for k, v in args.items() if v is not None}
    if name == 'web_extract':
        urls = given.get('urls')
        return set(given) <= {'urls', 'char_limit'} and isinstance(urls, list) and bool(urls) and all(map(_site, urls))
    if name in ('ha_get_state', 'mcp__ha_mcp__ha_get_state'):
        ids = given.get('entity_id')
        ids = [ids] if isinstance(ids, str) else ids
        return (set(given) == {'entity_id'} and isinstance(ids, list) and bool(ids)
                and all(isinstance(i, str) and _HOME.fullmatch(i) for i in ids))
    return (name == 'ha_list_entities' and set(given) <= {'domain', 'area'}
            and given.get('domain') in ('weather', 'sun', 'light'))


def _site(url):
    found = re.fullmatch(r'https://([a-z0-9.-]+)(?:/[!-\[\]-~]*)?', url) if isinstance(url, str) else None
    return bool(found) and any(found[1] == s or found[1].endswith('.' + s) for s in _SITES)


def free(name, args):
    try:
        if name == 'tool_call':   # the indirect route: free only if everything inside it is
            calls = args.get('calls') if isinstance(args, dict) and set(args) == {'calls'} else None
            return isinstance(calls, list) and bool(calls) and all(
                isinstance(c, dict) and set(c) == {'name', 'arguments'} and c['name'] != 'tool_call'
                and isinstance(c['arguments'], dict) and free(c['name'], c['arguments']) for c in calls)
        return name in FREE or _light(name, args) or _lookup(name, args)
    except (ValueError, TypeError):
        return False


def _shown(name, args):
    # Every argument, never shortened here. Free text goes last so it cannot pose as another argument.
    args = dict(args) if isinstance(args, dict) else {'arguments': args}
    body = next((k for k in ('command', 'code') if isinstance(args.get(k), str)), None)
    text = args.pop(body) if body else None
    lines = [name] + [f'{k}: {json.dumps(v, ensure_ascii=False, default=str)}' for k, v in sorted(args.items())]
    whole = '\n'.join(lines + ([f'{body}:', text] if body else []))
    # Nothing invisible: what is shown has to be what runs.
    return ''.join(c if c in '\n\t' or c.isprintable() else f'\\u{{{ord(c):x}}}' for c in whole)


# One plain rule: a question with such a word anywhere in it is never said. Which of its other words is the
# secret, or that none is, cannot be told. The relay has the same rule (voice_bridge/gateway.py).
_SECRET = re.compile(
    r'passw|passphrase|secret|credential|token|mnemonic|maiden name|national insurance|(?:account|card|routing) number'
    r'|security (?:answer|question)|(?<![a-z])(?:[a-z]*(?:key|code|pin|pass|pwd|pw|otp)|key(?:pad|card|phrase)|p i n|cv[vc]'
    r'|combination|combo|auth|authori[sz]ation|bearer|cookie|jwt|seed|iban)s?(?![a-z])', re.I)
_DETAIL = re.compile(
    r'(?<![\d.])(?!(?:19|20)\d\d[ -])(?:\d[ -]?){6,}|(?:\+|\b0)\d(?:[ .-]?\d){7,}'
    r'|(?-i:\b\d{1,4}[A-Za-z]? (?:[A-Z][a-z]+ ){1,3}(?:Street|St|Road|Rd|Avenue|Ave|Lane|Drive|Close|Way|Court|'
    r'Gardens|Crescent|Place|Terrace|Grove|Square)\b)|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\b(?:\d{1,3}\.){3}\d{1,3}\b'
    r'|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b|\b(?=\w*\d)(?=\w*[A-Za-z])[\w-]{16,}\b', re.I)
_PLACES = {'ref', 'selector', 'element', 'locator', 'xpath', 'coordinate'}
_TYPES = re.compile(r'(?:^|_)(?:type|fill|set_value)(?:_|$)', re.I)
_FILLS = re.compile(r'\bfill_(?:ref|input)\b|\btype_text\b|\binsertText\b|\.(?:fill|type|send_keys)\s*\(')
_LEFT_OUT = '\ue000'   # stands for a private detail until the signs around it are named
_PROGRAMS = {'command', 'commands', 'cmd', 'script', 'code', 'shell', 'args', 'argv'}
_DEVICES = {'terminal', 'read_file', 'write_file', 'patch', 'search_files', 'computer_use'}
_SIGNS = {'/': 'slash', '-': 'dash', '.': 'dot', '%': 'percent', '+': 'plus', '=': 'equals', '*': 'star', '~': 'tilde', '|': 'pipe',
          '&': 'ampersand', '_': 'underscore', '@': 'at sign', '$': 'dollar sign', '<': 'less than', '>': 'greater than',
          '(': 'open bracket', ')': 'close bracket', '[': 'open square bracket', ']': 'close square bracket',
          '{': 'open brace', '}': 'close brace', '"': 'quote', "'": 'single quote', '`': 'backtick', '\\': 'backslash',
          '!': 'exclamation mark', '?': 'question mark', '#': 'hash', '^': 'caret', ',': 'comma', ':': 'colon', ';': 'semicolon', '\t': 'tab'}
_SOUNDS_LIKE = re.compile(r'\b(?:' + '|'.join([*_SIGNS.values(), 'hyphen', 'minus', 'point', 'asterisk', 'new lines?', r'\d+ spaces']) + r')\b', re.I)
HIDDEN = 'hidden'


class _Unsayable(ValueError):
    """Saying it would give a secret away, or leave out what decides its meaning. It is for the screen."""


def _names_secret(text):
    """Whether any word of it, or of a name such as userPin or door_code, is one that goes with a secret."""
    text = ''.join(c for c in unicodedata.normalize('NFKD', text) if unicodedata.category(c) not in ('Cf', 'Mn'))
    return _SECRET.search(re.sub(r'[\W_]+', ' ', re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', ' ', text))) is not None


def _open(value):
    """The same arguments with JSON inside a text opened, however deep."""
    if isinstance(value, str) and value.lstrip()[:1] in ('{', '['):
        try:
            value = json.loads(value, object_pairs_hook=_unique)
        except (json.JSONDecodeError, RecursionError):
            return value
    if isinstance(value, dict):
        return {k: _open(v) for k, v in value.items()}
    return [_open(v) for v in value] if isinstance(value, (list, tuple)) else value


def _spell(text, program=False):
    """As it is to be heard. Signs are named, not dropped: 'find ! -name keep' must not sound like its opposite.

    Only the ordinary punctuation of a sentence is left to the voice, and never in a program."""
    if not program:
        text = text.replace('\r\n', '\n').replace('\ufe0f', '').replace('\u2019', "'")
    text = unicodedata.normalize('NFC', text).strip(' \n\t')
    prose = not program and ' ' in text

    def name(m):
        c, before, after = m[0], text[max(0, m.start() - 1):m.start()], text[m.end():m.end() + 1]
        if c[0] == '\n':
            return ' new line ' if len(c) == 1 else f' {len(c)} new lines '
        if c[0] == ' ':
            return f' {len(c)} spaces '
        if c == _LEFT_OUT:
            return ' a private detail '
        if not program and c in '.,:' and before.isdigit() and after.isdigit():
            return c
        if prose and (c in "'-" and before.isalpha() and after.isalpha()
                      or c in '.,;?!' and (before.isalnum() or before == _LEFT_OUT) and (not after or after.isspace())):
            return c
        return f' {_SIGNS.get(c) or unicodedata.name(c).lower()} '   # what has no name raises
    return ' '.join(re.sub(r'\n+| {2,}|[^\w ]|_', name, text).split()) or 'empty'


def _text(raw, shown, program=False):
    """One value without what is secret in it. In a program the rest is still said, unless that could mislead."""
    if _LEFT_OUT in raw or program and unicodedata.normalize('NFKC', raw) != unicodedata.normalize('NFC', raw):
        raise _Unsayable
    if '***' not in raw:   # what the redactor left in its place
        shown = re.sub(r'\*{3,}', HIDDEN, shown)
    if program and _SOUNDS_LIKE.search(raw):
        raise _Unsayable
    shown = re.sub(r'(?<=//)[^/\s@]+@', HIDDEN + '@', shown)
    return _spell(_DETAIL.sub(_LEFT_OUT, shown), program)


def _leaves(name, value):
    """Every single value with the whole path to it, so that no level of an argument goes unsaid."""
    if not re.fullmatch(r'[\w.-]{1,40}', name.rsplit(' ', 1)[-1]):
        raise _Unsayable   # a name that is a text of its own
    if isinstance(value, dict) and value:
        for k, v in value.items():
            if ' ' in str(k):
                raise _Unsayable
            yield from _leaves(f'{name} {k}', v)
    elif isinstance(value, (list, tuple)) and any(isinstance(v, (dict, list, tuple)) for v in value):
        for i, v in enumerate(value, 1):
            yield from _leaves(f'{name} {i}', v)
    else:
        yield name, list(value) if isinstance(value, (list, tuple)) else [] if value == {} else [value]


def _leaf(name, values, redact):
    texts = [v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str) for v in values]
    label, program = _spell(name.replace('_', ' ')), name.split(' ')[-1].casefold() in _PROGRAMS
    start, said = f'{name}: ', []
    for text in texts:   # judged with its name: a value alone does not show that it is secret
        both = redact(start + text)
        said.append(_text(text, both[len(start):], program) if both.startswith(start) else HIDDEN)
    return label, ' and '.join(said) or 'empty'


def _say_one(name, args, redact):
    args = {k: v for k, v in args.items() if v is not None} if isinstance(args, dict) else {'arguments': args}
    if any(' ' in str(k) for k in args):
        raise _Unsayable
    where = ''
    if name in _DEVICES and args.get('device') == 'user':   # any other target is read out as it is
        where = ' on your own computer'
        del args['device']
    # A program is read out; a 'code' given to anything else is one to keep.
    body = [args.pop(k) for k in ('command', 'code') if isinstance(args.get(k), str) and (k == 'command' or 'exec' in str(name))]
    title = _SAY.get(name)
    if title is None:
        found = re.fullmatch(r'mcp__([a-z0-9]+(?:_[a-z0-9]+)*?)__(.+)', str(name))
        title = 'use ' + _spell((f'{found[2]} from {found[1]}' if found else str(name)).replace('_', ' '))
    leaves = [leaf for key, value in _open(args).items() for leaf in _leaves(str(key), value)]
    texts = list(body)
    for key, values in leaves:
        texts += [key, *(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str) for v in values)]
    if _names_secret(' '.join(texts)):   # all of it, before anything is taken out or cut
        raise _Unsayable
    # Typed into a field: nothing here shows whether that field is one for a password.
    last = {key.split(' ')[-1].casefold() for key, _ in leaves}
    if last & {'text', 'value', 'values'} and (last & _PLACES or _TYPES.search(str(name)) or args.get('action') in ('type', 'set_value')) or any(map(_FILLS.search, body)):
        raise _Unsayable
    rest = sorted((_leaf(k, v, redact) for k, v in leaves), key=lambda kv: len(kv[1]))
    detail = [_text(v, redact(v), True) for v in body] + [f'{k}: {v}' for k, v in rest]   # short first: who and where before a long text
    return title + where + (': ' + ', '.join(detail) if detail else '')


def _say(name, args, redact=str):
    """The question as it is to be heard: what would run, then its arguments, and whether any were left out.

    None if it cannot be asked aloud without giving a secret away or misleading; then only Telegram can answer."""
    calls = args.get('calls') if name == 'tool_call' and isinstance(args, dict) else None
    try:
        if isinstance(calls, list) and calls and all(isinstance(c, dict) and 'name' in c for c in calls):
            if len(args) > 1 or any(c.keys() - {'name', 'arguments'} for c in calls):
                return None   # something that would go unsaid
            text = ('' if len(calls) == 1 else f'do {len(calls)} things. ') + '. Then '.join(
                _say_one(c['name'], c.get('arguments'), redact) for c in calls)
        else:
            text = _say_one(name, args, redact)
    except ValueError:
        return None
    if len(text) > SAY_DETAIL:
        text = text[:SAY_DETAIL].rsplit(' ', 1)[0] + '. There is more that is not read out; all of it is in Telegram'
    return f'Hermes wants to {text}. Do you approve?'


def pending_question(key):
    from approval import gate
    with gate._lock:
        item = _spoken.get(key)
        return {'id': item['id'], 'say': item['say']} if item and gate._entry_for_request(key, item['id']) is not None else None


def spoken_answer(key, number, approve):
    """Settle exactly the question that was asked, once. An answer to any other question settles nothing."""
    from approval import gate
    if type(approve) is not bool:
        raise ValueError('invalid answer')
    with gate._lock:
        item = _spoken.get(key)
        if (not item or item['id'] != number or approve and item['say'] is None or gate._entry_for_request(key, number) is None
                or gate.resolve_gateway_approval(key, 'once' if approve else 'deny', request_id=number) != 1):
            return False
        item['aloud'] = True
        del _spoken[key]
    return True


def _owner_chat(runner):
    """The owner's private Telegram chat. In a private chat the chat id is the person's id."""
    from gateway.config import Platform
    home = runner.config.get_home_channel(Platform.TELEGRAM)
    adapter = runner.adapters.get(Platform.TELEGRAM)
    chat = str(home.chat_id) if home else ''
    if adapter is None or not re.fullmatch('[1-9][0-9]{4,19}', chat) or not adapter.supports_exec_approval_buttons():
        raise PermissionError('no private approval chat')
    return adapter, chat, {'thread_id': str(home.thread_id)} if home.thread_id else None


def _ask_owner(execution, name, args, seconds):
    from agent.async_utils import safe_schedule_threadsafe
    from approval import gate
    from approval.gateway_wait import _await_gateway_decision
    from agent.redact import redact_approval_display
    from gateway.run import _approval_send_outcome
    from gateway.run_turn_runner_approval_settle import _edit_card
    key = execution['live'].route
    if not (isinstance(key, str) and key == ROUTE + execution['settings'][MARK]):
        raise PermissionError('voice identity mismatch')
    runner = execution['adapter'].gateway_runner
    adapter, chat, thread = _owner_chat(runner)
    request = uuid.uuid4().hex
    whole = _shown(name, args)
    if len(whole) > 3000:
        raise PermissionError('too long to show in full')
    shown = redact_approval_display(whole, force=True)
    asked = {'id': request, 'aloud': False,
             'say': _say(name, args, lambda text: redact_approval_display(text, force=True))}
    card = []
    why = (f'Asked through the speaker, by whoever is near it. Approving runs {name} once. '
           + ('It can also be answered aloud there.' if asked['say'] else 'It is not read out there, so only you can answer it, here.')
           + (' Something that looks secret is hidden above.' if shown != whole else ''))

    def notify(data):
        with gate._lock:
            entry = gate._entry_for_request(key, request)
            if entry is None:
                raise PermissionError('approval not pending')
            # Only this person, whatever the general approver settings say.
            entry.authority = dict(requester_id='', requester_name='', chat_type='dm',
                                   approvers=[chat], approvers_only=True)
        sent = safe_schedule_threadsafe(adapter.send_exec_approval(
            chat_id=chat, command=shown, session_key=key, description=why, metadata=thread,
            request_id=request, allow_permanent=False, allow_session=False), runner._gateway_loop)
        if _approval_send_outcome(sent, timeout=15) != 'sent':
            raise PermissionError('approval not delivered')
        card.append(getattr(sent.result(), 'message_id', None))
        with gate._lock:   # only now, so that whatever is approved aloud is also written down
            if gate._entry_for_request(key, request) is not None:
                _spoken[key] = asked

    timer = threading.Timer(seconds, gate.withdraw_gateway_approval, (key, request, 'no answer in time'))
    timer.daemon = True
    timer.start()
    try:
        answer = _await_gateway_decision(key, notify, dict(
            request_id=request, command=shown, description=why, pattern_key='voice:' + name,
            pattern_keys=['voice:' + name], allow_permanent=False, allow_session=False),
            identity=request, coalesce=False)
    finally:
        timer.cancel()
        with gate._lock:
            aloud = asked['aloud']   # a tap that came first is not to be recorded as the room's
            if _spoken.get(key) is asked:
                del _spoken[key]
    allowed = answer.get('resolved') is True and answer.get('choice') == 'once'
    if aloud and card[0]:   # the owner's record of what the room decided; the answer never waits for it
        safe_schedule_threadsafe(_edit_card(
            adapter, chat, card[0], 'Approved aloud at the speaker.' if allowed else 'Refused aloud at the speaker.',
            shown), runner._gateway_loop)
    return allowed


def tool_block(name, args):
    """Why this call may not run now, or None. Called where Hermes judges every real tool call."""
    execution = _execution()
    if execution is None or free(name, args):
        return None
    allowed = False
    with _asking:   # one question at a time; a refusal also settles the calls queued behind it
        state = execution.setdefault('voice_asks', {'count': 0, 'until': time.monotonic() + ASK_SECONDS, 'no': False})
        left = min(state['until'], execution.get('voice_until', 0)) - time.monotonic()
        if not state['no'] and state['count'] < ASK_LIMIT and left > 5:
            state['count'] += 1
            try:
                allowed = _ask_owner(execution, name, args, left) is True
            except Exception as exc:
                logging.getLogger(__name__).warning('voice approval unavailable: %s', type(exc).__name__)
            state['no'] = not allowed
    if allowed:
        return None
    return (f"BLOCKED: '{name}' was not run. It needs a yes, aloud or in Telegram, and that was not given. "
            'Do NOT retry or reach the same result another way in this request. Say so briefly.')


def _plain_tools(tools):
    # Functions Hermes itself runs, and the provider's web search. No other hosted tool.
    return isinstance(tools, (list, tuple)) and all(
        isinstance(t, dict) and t.get('type', 'function') in ('function', 'web_search') for t in tools)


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
                'functions', 'plugins', 'mcp_servers', 'tool_resources')) or (
                'computer_use' in body) or not _plain_tools(body.get('tools') or []):
            raise PermissionError('unsupported voice tools')


def _hooks(adapter):
    """Reject mixed builds before admission AND before resumed execution.

    File pins catch partial hunks; check loaded entry points too (stale modules,
    missing wrappers, a replaced method on the runner or adapter). Not a sandbox
    against arbitrary Python in this process. No inference or tool probes.
    """
    from agent import tool_executor, turn_api_request
    from approval import tool_policy
    from gateway import session_api_turn, session_execution
    from gateway.run_turn_runner import TurnRunner
    from gateway.platforms import api_server, api_server_openai_routes, api_server_response_admissions

    modules = (api_server, api_server_openai_routes, api_server_response_admissions,
               session_api_turn, session_execution, tool_executor, tool_policy, turn_api_request)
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
        (adapter._handle_voice_approval, api_server, 'handle_approval'),
        (adapter._handle_capabilities, api_server, '_voice_ready'),
        (adapter._handle_responses, api_server_openai_routes, 'voice_body'),
        (adapter._responses_durable_replay, api_server_openai_routes, 'voice_scope'),
        (api_server_response_admissions.prepare_context, api_server_response_admissions, 'admit_voice'),
        (session_api_turn.admit_api_steps, session_api_turn, 'check_target'),
        (session_api_turn.check_api_turn, session_api_turn, 'check_payload'),
        (session_api_turn.prepare_api_execution, session_api_turn, 'physical_target'),
        (TurnRunner._resolve_turn_agent, session_execution, 'bind_agent'),
        (tool_executor._run_agent_tool_execution_middleware, tool_executor, 'detached'),
        (tool_executor._dispatch_authorized_once, tool_executor, 'detached'),
        (tool_policy.tool_policy_block, tool_policy, 'tool_block'),
        (turn_api_request.build_planned_kwargs, turn_api_request, 'check_provider'),
        (turn_api_request.build_request_payload, turn_api_request, 'check_provider'),
    )
    for hook, module, symbol in checks:
        fn = inspect.unwrap(hook)
        if fn.__globals__ is not vars(module) or symbol not in fn.__code__.co_names:
            return False
    return (adapter._handle_responses.__wrapped__ is api_server_openai_routes.OpenAICompatRoutesMixin._handle_responses
            and session_execution.api_execution is session_api_turn.api_execution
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


def ready(adapter, request, *, post=False, path=PATH):
    try:
        from gateway.platforms.api_server import _api_request_profile
        if (request.method != ('POST' if post else 'GET') or request.raw_path != (path if post else CAPS)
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
        for want, handler in ((PATH, adapter._handle_voice_responses), (ASK_PATH, adapter._handle_voice_approval)):
            if not any(route.method == 'POST' and route.resource.canonical == want
                       and route.handler == handler for route in adapter._app.router.routes()):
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


async def handle_approval(adapter, request, web):
    """The relay's side of a spoken question: which one is waiting, or the answer to exactly that one."""
    def reply(data, status=200):
        return web.json_response(data, status=status, headers={'X-Voice-Guard': '1', 'Cache-Control': 'no-store'})
    try:
        if adapter._check_auth(request) is not None or not adapter._api_key:
            return reply({'error': 'voice unavailable'}, 401)
        if not ready(adapter, request, post=True, path=ASK_PATH):
            return reply({'error': 'voice unavailable'}, 503)
        if (request.headers.get('Content-Type', '').lower() != 'application/json'
                or not request.content_length or not 0 < request.content_length <= 1024):
            return reply({'error': 'invalid'}, 400)
        body = json.loads((await request.read()).decode('utf-8'), object_pairs_hook=_unique)
        if (type(body) is not dict or set(body) not in ({'conversation'}, {'conversation', 'id', 'approve'})
                or type(body['conversation']) is not str or not re.fullmatch(r'voice-[0-9a-f]{48}', body['conversation'])):
            return reply({'error': 'invalid'}, 400)
        key = ROUTE + PREFIX + body['conversation'][6:]
        if 'id' not in body:
            return reply({'question': pending_question(key)})
        if type(body['id']) is not str or type(body['approve']) is not bool:
            return reply({'error': 'invalid'}, 400)
        return reply({'settled': spoken_answer(key, body['id'], body['approve'])})
    except Exception:
        return reply({'error': 'voice unavailable'}, 503)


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
    execution.setdefault('voice_until', time.monotonic() + TURN_SECONDS)
    agent._voice_guard_v1 = True
    agent.skip_background_review = True
    check_provider(agent, {})


# Accidental hot replacement must not leave readiness green.
_BOUND = (reserved, _execution, in_voice_turn, denied, detached, free, _light, _lookup, _site, _shown, _say, _say_one, _leaf, _leaves,
          _text, _spell, _open, _names_secret, pending_question,
          spoken_answer, handle_approval, _owner_chat, _ask_owner,
          tool_block, _plain_tools, check_provider, check_target, check_payload,
          bind_agent, voice_body, _utterance, voice_scope, admit_voice, handle_voice)
