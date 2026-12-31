"""Owner review on a private socket. The owner workstation holds the owner's signing key.

An optional second key, kept by the owner's own assistant on this host, can open a window
when the owner tells it to in a signed-in chat. It can approve nothing else.
"""
import asyncio
import base64
import json
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


TERMS = ('While this window is open, anyone near the speaker can talk to personal Hermes, and it can '
         'answer aloud from its memory without asking you. During a conversation the sound of the room and '
         'the answers go to OpenAI, on your account. Lookups and lights run '
         'at once; anything else it tries is asked aloud first, and a yes from ANYONE near the speaker, '
         'or a sound like one, approves it: messages, spending, deleting and commands included. '
         'A wake word or a voice proves nothing.')


class Window:
    """One owner-signed permission for ordinary live conversation. Kept in memory only.

    It approves no tool call. A restart, its end, or 'close' leaves it shut. Wall and
    monotonic time both have to agree: one of them can stop while the host sleeps.
    """
    LONGEST = 12 * 3600  # whatever the settings say

    def __init__(self, clock=time.time, steady=time.monotonic, *, usual=1800, longest=LONGEST):
        if type(usual) is not int or type(longest) is not int or not 60 <= usual <= longest <= self.LONGEST:
            raise ValueError('window settings')
        self.clock, self.steady = clock, steady
        self.usual, self.longest = usual, longest
        self.until = None

    @property
    def active(self):
        if self.until and (self.clock() >= self.until[0] or self.steady() >= self.until[1]):
            self.until = None
        return self.until is not None

    def open(self, seconds):
        if type(seconds) is not int or not 60 <= seconds <= self.longest:
            raise ValueError('window length')
        self.until = (self.clock() + seconds, self.steady() + seconds)

    def close(self):
        self.until = None


class Consent:
    def __init__(self, owner, scope, seconds=30, window=None, desk=None):
        if not isinstance(owner, Ed25519PublicKey) or not 0 < seconds <= 60:
            raise ValueError('review configuration')
        if desk is not None and not isinstance(desk, Ed25519PublicKey):
            raise ValueError('review configuration')
        self.owner, self.scope, self.seconds = owner, scope, seconds
        self.pending = {}
        self.window, self.desk = window, desk

    async def ask(self, stage, text, turn, *, channel='speaker'):
        if self.pending or stage not in ('submit','publish') or channel not in ('speaker','typed'):
            return False
        challenge = secrets.token_hex(24)
        envelope = {'purpose':'speaker-review-v1', 'scope':self.scope, 'stage':stage,
                    'text':text, 'turn':turn, 'nonce':challenge, 'channel':channel,
                    'expires':time.time()+self.seconds}
        wire = (json.dumps(envelope, sort_keys=True, ensure_ascii=True)+'\n').encode('ascii')
        ready = asyncio.get_running_loop().create_future()
        deadline = asyncio.get_running_loop().time()+self.seconds
        self.pending[challenge] = (wire, ready)
        try:
            async with asyncio.timeout_at(deadline):
                allowed = await ready
                return (allowed and time.time() < envelope['expires']
                        and asyncio.get_running_loop().time() < deadline)
        except TimeoutError:
            return False
        finally:
            self.pending.pop(challenge, None)

    async def handle(self, reader, writer):
        try:
            async with asyncio.timeout(self.seconds):
                if not self.pending and self.window is not None:
                    await self._window(reader, writer)
                    return
                if len(self.pending) != 1:
                    return
                nonce, (wire, future) = next(iter(self.pending.items()))
                writer.write(wire)
                await writer.drain()
                reply = await reader.readline()
                if not reply or nonce not in self.pending or future.done():
                    return
                try:
                    self.owner.verify(base64.b64decode(reply.strip(), validate=True), wire)
                except (InvalidSignature, ValueError):
                    future.set_result(False)
                else:
                    future.set_result(True)
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    async def _window(self, reader, writer):
        # The operator speaks first here. Closing needs no signature: it only takes away.
        try:
            async with asyncio.timeout(1):
                line = await reader.readline()
        except TimeoutError:
            return
        if line == b'close\n':
            self.window.close()
            writer.write(b'closed\n')
            await writer.drain()
            return
        ask = re.fullmatch(rb'window(?: ([1-9][0-9]{1,4}))?\n', line)
        if not ask:
            return
        seconds = int(ask[1] or self.window.usual)
        if not 60 <= seconds <= self.window.longest:
            writer.write(b'longest %d\n' % self.window.longest)
            await writer.drain()
            return
        envelope = {'purpose': 'speaker-window-v1', 'scope': self.scope, 'seconds': seconds,
                    'terms': TERMS, 'nonce': secrets.token_hex(24), 'expires': time.time()+self.seconds}
        wire = (json.dumps(envelope, sort_keys=True, ensure_ascii=True)+'\n').encode('ascii')
        writer.write(wire)
        await writer.drain()
        reply = await reader.readline()
        for key in (self.owner, self.desk):
            try:
                if key is not None:
                    key.verify(base64.b64decode(reply.strip(), validate=True), wire)
                    break
            except (InvalidSignature, ValueError):
                pass
        else:
            return
        if time.time() < envelope['expires']:
            self.window.open(envelope['seconds'])
            writer.write(b'open\n')
            await writer.drain()
