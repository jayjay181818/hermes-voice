"""Run only on a separate signed-in workstation, over a private SSH Unix socket forward."""
import base64
import getpass
import json
import os
import re
from pathlib import Path
import socket
import stat
import sys
import time
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization as ser


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('interactive terminal required')
    sock, identity, scope = sys.argv[1:]
    if not scope or len(scope) > 120:
        raise SystemExit('invalid expected scope')
    for path, predicate in ((sock,stat.S_ISSOCK),(identity,stat.S_ISREG)):
        info = Path(path).lstat()
        parent = Path(path).parent.lstat()
        if (not predicate(info.st_mode) or info.st_uid != os.getuid()
                or not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077
                or parent.st_uid != os.getuid() or info.st_mode & 0o077):
            raise SystemExit('private path required')
    key = ser.load_ssh_private_key(Path(identity).read_bytes(),getpass.getpass('Signing key passphrase: ').encode())
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit('dedicated Ed25519 identity required')
    print("Return checks for a request. 'window' opens live voice for its usual time, 'window 2h' or 'window 45m' "
          "for another, 'close' ends it. Ctrl-C exits.")
    while True:
        word = input('> ').strip()
        length = re.fullmatch(r'window ([1-9][0-9]{0,2})([mh])', word)
        if length:
            window(sock, key, scope, int(length[1])*{'m':60,'h':3600}[length[2]])
        elif word == 'window':
            window(sock, key, scope)
        elif word == 'close':
            close_window(sock)
        elif not word:
            check_once(sock, key, scope)
        else:
            print('Not understood. Nothing sent.')


def exchange(sock, first, answer=None):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(35)
        s.connect(sock)
        s.sendall(first)
        with s.makefile('rb') as reader:
            wire = reader.readline(32768)
            if answer is None:
                return wire
            reply = answer(wire)
            if reply is None:
                return None
            s.sendall(reply)
            return reader.readline(64)


def close_window(sock):
    try:
        done = exchange(sock, b'close\n') == b'closed\n'
    except OSError:
        done = False
    print('Voice window closed.' if done else 'NOT confirmed closed. Mute the speaker, then check the relay.')


def window(sock, key, scope, seconds=None):
    """Sign one time-limited window. The exact terms shown are the bytes signed."""
    def answer(wire):
        longest = re.fullmatch(rb'longest ([1-9][0-9]{1,4})\n', wire)
        if longest:
            print('Not opened. The longest your settings allow is', int(longest[1])//60, 'minutes.')
            return None
        item = json.loads(wire or b'{}')
        if (set(item) != {'purpose','scope','seconds','terms','nonce','expires'}
                or wire != (json.dumps(item, sort_keys=True, ensure_ascii=True)+'\n').encode('ascii')
                or item['purpose'] != 'speaker-window-v1' or item['scope'] != scope
                or type(item['seconds']) is not int or not 60 <= item['seconds'] <= 43200
                or seconds not in (None, item['seconds'])
                or not isinstance(item['terms'], str) or not re.fullmatch('[a-f0-9]{48}', item['nonce'])
                or not 0 < item['expires']-time.time() <= 61):
            print('No valid offer (a request may be waiting for review). Nothing signed.')
            return None
        print('Open live voice for', item['seconds']//60, 'minutes on', ascii(scope), '\n', ascii(item['terms']))
        expected = 'OPEN '+item['nonce'][-6:]
        if input('Type '+expected+' to sign: ') != expected or time.time() >= item['expires']:
            print('Not signed.')
            return None
        return base64.b64encode(key.sign(wire))+b'\n'
    try:
        result = exchange(sock, b'window\n' if seconds is None else b'window %d\n' % seconds, answer)
    except (OSError, ValueError, TypeError):
        result = b''
    if result is not None:
        print('Voice window open.' if result == b'open\n' else 'NOT confirmed open. Do not assume either way.')


def check_once(sock, key, scope):
    """One operator-initiated check. Never retry an ambiguous send."""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(4)
            s.connect(sock)
            with s.makefile('rb') as reader:
                wire = reader.readline(32768)
            if not wire:
                print('No pending request.')
                return
            item = json.loads(wire)
            if (not isinstance(item, dict) or set(item) != {
                    'purpose', 'scope', 'stage', 'text', 'turn', 'nonce', 'channel', 'expires'}
                    or wire != (json.dumps(item, sort_keys=True, ensure_ascii=True)+'\n').encode('ascii')
                    or item['purpose'] != 'speaker-review-v1' or item['scope'] != scope
                    or item['channel'] not in ('typed','speaker')
                    or not isinstance(item['text'], str) or not item['text'].strip()
                    or not re.fullmatch('[a-f0-9]{48}',item['nonce'])
                    or not re.fullmatch('[a-f0-9]{32}',item['turn'])
                    or item['stage'] not in ('submit','publish') or not wire.endswith(b'\n')
                    or type(item['expires']) not in (float, int)
                    or not 0 < (remaining := item['expires'] - time.time()) <= 61):
                print('Invalid or expired request. No signature sent.')
                return
            deadline = time.monotonic() + remaining
            prompt = ('Send to personal Hermes and its memory' if item['stage']=='submit'
                      else 'Speak via speech API to the room' if item['channel']=='speaker'
                      else 'Display reply in typed Assist')
            print('Channel:',item['channel'],'turn:',item['turn'][-8:])
            print(prompt, 'for', ascii(item['scope']), '\n', ascii(item['text']))
            expected = 'ALLOW '+item['nonce'][-6:]
            decision = input('Type '+expected+' to sign once: ')
            if time.time() >= item['expires'] or time.monotonic() >= deadline:
                print('Request expired. No signature sent.')
                return
            if decision == expected:
                s.sendall(base64.b64encode(key.sign(wire))+b'\n')
            else:
                s.sendall(b'deny\n')
    except OSError:
        print('Review connection closed. Delivery unknown; no automatic retry.')
    except (ValueError, TypeError, OverflowError, RecursionError):
        print('Invalid request. No signature sent.')


if __name__=='__main__':
    main()
