"""Serial satellite lifecycle. Only the bridge chooses a conversation identity."""
import asyncio
import re
from .gateway import TooLong, Unpublishable, private, spoken_text, valid_utterance
from .speech import validate_script
from .state import control


class Busy(ValueError):
    """An earlier request is still running, or its outcome is not known."""


class Unspeakable(ValueError):
    """Hermes answered, but the answer is not one to say aloud."""


class Overlong(Unspeakable):
    """Fine to say, but too long to listen to."""


SPOKEN = ' (Asked by voice. The answer is spoken aloud: a few short sentences, no lists, links or formatting.)'
SPOKEN_LIMIT = 1200


class Turns:
    def __init__(self, scope, store, speech, gateway, consent, limit=12, window=None):
        if type(limit) is not int or limit < 1:
            raise ValueError('invalid speech cap')
        self.scope = scope
        self.store = store
        self.speech = speech
        self.gateway = gateway
        self.consent = consent
        self.limit = limit
        self.window = window
        self.current = self.pending = None
        self.name = None  # the conversation of a live request while Hermes works on it
        self.jobs = set()
        self.uncertain = bool(store.outstanding())

    def stop(self, turn=None):
        if turn:
            # A stop racing the POST body retires that nonce before any provider sees it.
            try:
                self.store.claim(self.scope, 'request:'+turn)
            except ValueError:
                pass
            if turn != self.current:
                return
        self.current = None
        if self.pending and self.pending is not asyncio.current_task():
            self.pending.cancel()
        self.pending = None

    def _done(self, task):
        self.jobs.discard(task)
        if task.cancelled() or task.exception() is not None:
            self.uncertain = True

    async def _submit(self, name, turn, text, **limit):
        if self.current != turn:
            return None  # superseded before dispatch; no ambiguous submission
        self.store.track(turn)
        try:
            reply = await self.gateway.ask(name, turn, text, **limit)
        except TooLong:
            reply = TooLong
        except Unpublishable:
            # Only a positive completion can reach this exception. Never
            # confuse a local refusal to speak with an unknown remote run.
            reply = None
        self.store.settle(turn)
        return reply

    async def _exchange(self, turn, text, scope, live=False):
        """Submit once. A cancelled caller leaves the run tracked until it settles."""
        # Approval can take tens of seconds. Do not advance the idle
        # window or submit a request against an obsolete capability.
        ready = await self.gateway.ready()
        if ready is not True or turn != self.current or self.uncertain:
            raise PermissionError('guard unavailable')
        if live and not self.window.active:
            raise PermissionError('voice window ended')
        name = self.store.begin(scope, turn)
        job = asyncio.create_task(self._submit(name,turn,text+SPOKEN,limit=SPOKEN_LIMIT) if live
                                  else self._submit(name,turn,text))
        self.jobs.add(job)
        job.add_done_callback(self._done)
        if live:
            self.name = name
        reply = await asyncio.shield(job)
        if reply is TooLong:
            raise Overlong('too long')
        if reply is None:
            raise Unspeakable('reply withheld')
        if turn != self.current or self.store.peek(scope) != name:
            raise PermissionError()
        return name, reply

    async def converse(self, turn, text):
        """One request from a live conversation, under the owner's open window.

        The text returned may go to the voice model, so every check on it is done
        here. Nothing of an answer that fails one is passed on. Never asks for tools.
        """
        if (not re.fullmatch('[a-f0-9]{32}', turn) or not valid_utterance(text)
                or not valid_utterance(text+SPOKEN) or control(text)):
            raise ValueError('invalid input')
        if self.window is None or not self.window.active:
            raise PermissionError('no voice window')
        if self.uncertain or self.jobs or self.store.outstanding():
            raise Busy('pending work')
        self.store.claim(self.scope, 'request:'+turn)
        self.current = turn
        try:
            async with asyncio.timeout(155):
                _, reply = await self._exchange(turn, text, self.scope, live=True)
            if not self.window.active:
                raise PermissionError('voice window ended')
            reply = spoken_text(reply)
            if private(reply) or not all(c.isprintable() or c in '\n\t' for c in reply):
                raise Unspeakable('private or unprintable')
            return reply
        finally:
            self.name = None
            if turn == self.current:
                self.current = None

    async def handle(self, turn, *, audio=None, typed=None):
        if (not re.fullmatch('[a-f0-9]{32}', turn) or
                (audio is None) == (typed is None)):
            raise ValueError('invalid input')
        self.store.claim(self.scope, 'request:'+turn)
        self.stop()
        self.current = turn
        self.pending = asyncio.current_task()
        channel = 'speaker' if audio is not None else 'typed'
        scope = self.scope if channel == 'speaker' else (*self.scope, 'typed')
        try:
            async with asyncio.timeout(215):
                if self.uncertain:
                    raise ValueError('reconcile previous turn')
                if await self.gateway.ready() is not True or turn != self.current:
                    raise PermissionError('guard unavailable')
                if audio is not None:
                    self.store.reserve_audio(len(audio)/32000,self.limit)
                    text = await self.speech.transcribe(audio)
                    del audio
                else:
                    text = typed.strip()
                if turn != self.current or not valid_utterance(text):
                    raise ValueError('invalid input')
                action = control(text)
                if action:
                    if action == 'retire':
                        self.store.retire(scope)
                    self.stop()
                    return {'action':action}
                if self.uncertain or self.jobs or self.store.outstanding():
                    raise ValueError('pending work')
                if not await self.consent.ask('submit',text,turn,channel=channel) or turn != self.current:
                    raise PermissionError()
                name, reply = await self._exchange(turn, text, scope)
                if channel == 'speaker':
                    reply = spoken_text(reply)
                    validate_script(reply)
                if not await self.consent.ask('publish',reply,turn,channel=channel):
                    raise PermissionError()
                if turn != self.current or self.store.peek(scope) != name:
                    raise PermissionError()
                if typed is not None:
                    return {'text':reply}
                pcm = await self.speech.render(reply)
                if turn != self.current or self.store.peek(scope) != name:
                    raise PermissionError()
                return {'pcm':pcm,'question':reply.endswith(('?', '？'))}
        finally:
            if turn == self.current:
                self.pending = None
                self.current = None
