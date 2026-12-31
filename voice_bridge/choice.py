"""Owner-only settings for one satellite: engine, voice window and daily limit. No network or profile changes."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from .recovery import _owner_terminal, check_socket, instance, private_directory, state_file
from .speech import DEFAULT_VOICE, LIVE, TTS


# Owner's numbers for live voice, in minutes: (lowest, highest, usual).
_NUMBERS = {'window_minutes': (1, 720, 30), 'window_longest_minutes': (1, 720, 720), 'live_daily_minutes': (1, 240, 30)}
_TURNS = frozenset({'scope', 'listen', 'peer', 'port', 'client_sha256'})
_SPEAKER = frozenset({'scope', 'live_listen', 'live_peer', 'live_port', 'live_client_sha256'})
_FIELDS = _TURNS | _SPEAKER | {'mode', 'hourly_limit', 'idle_seconds', 'style'} | set(_NUMBERS)
_POLICY = (
    'You are the voice of Hermes, the owner\'s own assistant, on a speaker in a room at home. Hermes does '
    'the thinking. Delegate every question and request to Hermes: facts, advice, opinions, plans, and '
    'anything about the owner, the home or earlier conversations. Do not answer those yourself and do not '
    'guess. Handle only greetings, thanks, and asking somebody to repeat themselves. While you wait, say a '
    'few words at most. When a result arrives, say it as given: keep every name, number, date, negation '
    'and question exact and add nothing to it. Never say something was done unless the result says so. '
    'When Hermes asks for an approval, only the words I approve, or approved, give it. If somebody only says '
    'yes, tell them to say I approve. Never say that something is approved yourself. '
    'Stay quiet when people are not talking to you. Delivery style only: ')


def resolve(cfg):
    if not isinstance(cfg, dict) or cfg.keys() - _FIELDS:
        raise ValueError('unexpected bridge settings')
    mode = cfg.get('mode', LIVE)
    if mode == 'turns':  # An explicit pre-selector Mini configuration, not a fallback.
        return TTS
    if mode not in (LIVE, TTS):
        raise ValueError('unsupported voice engine')
    return mode


def numbers(cfg):
    """The owner's live voice limits, checked together."""
    found = {}
    for name, (low, high, usual) in _NUMBERS.items():
        value = found[name] = cfg.get(name, usual)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'{name} is {low} to {high}')
    if found['window_minutes'] > found['window_longest_minutes']:
        raise ValueError('the usual window is longer than the longest')
    return found


def live_start(cfg):
    """Build the Live protocol offer only. This does not grant audio or tool access."""
    if resolve(cfg) != LIVE:
        raise ValueError('wrong engine for Live')
    style = cfg.get('style', '')
    if not isinstance(style, str) or len(style) > 500 or not style.isprintable():
        raise ValueError('invalid delivery style')
    return {'type': 'session.start', 'session': {
        'model': LIVE,
        'audio': {'format': {'type': 'audio/pcm', 'rate': 16000},
                  'output': {'voice': DEFAULT_VOICE}},
        'delegation': {'type': 'client'},
        'store': False,
        'instructions': _POLICY + json.dumps(style),
    }}


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('duplicate setting')
    return data


def load(root):
    private_directory(root)
    path = root / 'config.json'
    original = state_file(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        if not os.path.samestat(original, os.fstat(stream.fileno())):
            raise PermissionError('settings changed')
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError('oversized settings')
    cfg = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    resolve(cfg)
    numbers(cfg)
    return cfg


def change(root, model=None, **limits):
    if model not in (None, LIVE, TTS) or limits.keys() - _NUMBERS.keys() or (model is None and not limits):
        raise ValueError('unsupported setting')
    _owner_terminal()
    with instance(root) as directory:
        check_socket(root)
        path = root / 'config.json'
        original = state_file(path)
        prior = load(root)
        updated = dict(prior, mode=model or resolve(prior), **limits)
        if not (_SPEAKER if resolve(updated) == LIVE else _TURNS) <= prior.keys():
            raise ValueError('not a paired bridge configuration')
        numbers(updated)
        raw = (json.dumps(updated, ensure_ascii=True, allow_nan=False, indent=2) + '\n').encode()
        if len(raw) > 16384:
            raise ValueError('oversized settings')
        fd, name = tempfile.mkstemp(dir=root, prefix='.choice-')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            _owner_terminal()
            if (not os.path.samestat(directory, private_directory(root))
                    or not os.path.samestat(original, state_file(path)) or load(root) != prior):
                raise PermissionError('settings changed')
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
        if load(root) != updated:
            raise ValueError('check saved settings')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='private bridge state directory')
    parser.add_argument('--set', dest='model', choices=(LIVE, TTS), help='requires a stopped bridge')
    for name, (low, high, usual) in _NUMBERS.items():
        parser.add_argument('--' + name.replace('_', '-'), dest=name, type=int, metavar='N',
                            help=f'{low} to {high}, usually {usual}; requires a stopped bridge')
    args = parser.parse_args()
    limits = {name: getattr(args, name) for name in _NUMBERS if getattr(args, name) is not None}
    try:
        if args.model is not None or limits:
            change(args.directory, args.model, **limits)
        cfg = load(args.directory)
        selected, limits = resolve(cfg), numbers(cfg)
    except (OSError, ValueError, RecursionError):
        raise SystemExit('Check the private owner terminal, stopped bridge and settings.') from None
    status = 'live, only inside a signed voice window' if selected == LIVE else 'buffered turns only'
    print(f'Selected: {selected} / {DEFAULT_VOICE} ({status}). No session started.')
    print('Voice window: {window_minutes} minutes unless you ask for another, at most {window_longest_minutes}. '
          'Paid voice: at most {live_daily_minutes} minutes a day.'.format(**limits))


if __name__ == '__main__':
    main()
