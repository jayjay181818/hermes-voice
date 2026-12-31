"""The speaker's private link and one live conversation at a time (TECHO5 talk1).

The add-on carries sound and four device operations. Everything that decides anything is
here: when a paid session may open, what reaches Hermes, what may be said, and when it ends.
Sound and words stay in memory for the length of a conversation and are never logged.
"""
import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import json
import re
import secrets
import struct
import sys
import time

from .gateway import valid_utterance, without_private
from .live import RATE, LiveSession, USD_PER_SECOND
from .state import control
from .turn import Busy, Overlong, Unspeakable

FRAME = 640  # 20 ms of the room
PLAYING, NEAR_KNOWN, NEAR = 1, 4, 8
UINT32 = (1 << 32) - 1
LOUD = 200  # of 32767: below it the voice is taken to be silent


def _require(ok):
    if not ok:
        raise ValueError('invalid speaker data')


def _uint(value, low=0):
    _require(type(value) is int and low <= value <= UINT32)
    return value


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def peak(pcm):
    samples = memoryview(pcm).cast('h')
    return max(max(samples), -min(samples)) if samples else 0


class Link:
    """One authenticated speaker connection. Any malformed frame ends it."""

    def __init__(self, reader, writer, events):
        self.reader, self.writer, self.events = reader, writer, events
        self.waiting = {}
        self.last = 0
        self.closed = False

    def _write(self, kind, payload):
        _require(not self.closed)
        self.writer.write(kind + len(payload).to_bytes(4, 'big') + payload)
        if self.writer.transport.get_write_buffer_size() > 256000:
            self.close()  # it stopped reading; don't pile sound up behind it
            raise ValueError('speaker stalled')

    def close(self):
        self.closed = True
        self.writer.close()
        for future in self.waiting.values():
            if not future.done():
                future.set_exception(ValueError('speaker link closed'))
        self.waiting.clear()

    async def ask(self, op, args, timeout=1.5):
        self.last += 1  # never reused on a connection
        future = self.waiting[self.last] = asyncio.get_running_loop().create_future()
        number = self.last
        try:
            self._write(b'J', json.dumps({'id': number, 'op': op, 'args': args}).encode())
            async with asyncio.timeout(timeout):
                return await future
        finally:
            self.waiting.pop(number, None)

    def ping(self):
        self._write(b'J', b'{"op":"ping"}')

    def voice(self, turn, epoch, pcm, last=False):
        self._write(b'V', struct.pack('>IIIHH', turn, epoch, RATE, int(last), len(pcm) // 2) + pcm)

    async def run(self):
        while True:
            async with asyncio.timeout(15):  # the ping's answer at least
                head = await self.reader.readexactly(5)
                kind, size = head[:1], int.from_bytes(head[1:], 'big')
                _require((kind == b'M' and size == 4 + 12 + FRAME) or (kind == b'J' and 0 < size <= 65536))
                raw = await self.reader.readexactly(size)
            _require(not self.closed)  # what a replaced link still held is not the new one's
            if kind == b'M':
                turn, _, flags, samples = struct.unpack('>IQHH', raw[:16])
                _require(samples * 2 == FRAME)
                self.events.sound(turn, flags, raw[16:])
                continue
            msg = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
            _require(isinstance(msg, dict))
            if 'event' in msg:
                if msg['event'] in ('talk.start', 'talk.ended'):
                    _require(isinstance(msg.get('data'), dict))
                    self.events.device(msg['event'], msg['data'])
                continue
            future = self.waiting.get(_uint(msg['id'], 1))
            if future is not None and not future.done():
                if msg.get('ok') is True:
                    future.set_result(msg.get('result'))
                else:
                    future.set_exception(ValueError('speaker refused'))


class Onset:
    """Somebody starts to speak: three loud frames in a row over the quietest the room has been.

    The floor starts low. People run straight on from the wake word, so the first frame is
    often speech, and must not be taken for the room. A loud room can open this too early;
    that costs the quiet seconds of one session, while the opposite would not hear anybody.
    """

    def __init__(self):
        self.floor = 80.0
        self.run = 0
        self.level = 0.0

    def hear(self, pcm):
        samples = memoryview(pcm).cast('h')
        level = self.level = (sum(v * v for v in samples) / len(samples)) ** .5
        self.floor = min(level, self.floor * 1.002 + .01)
        self.run = self.run + 1 if level > max(250, 3 * self.floor) else 0
        return self.run >= 3


class Opening:
    """Whether anybody has spoken since the wake word, before anything is paid for.

    The wake sound is still playing while people run straight on, so its frames count too, if they
    are well over what the echo canceller leaves of it. This only opens the line: it is never taken
    for a person when something is to be approved.
    """
    QUIET, OVER_TONE = 150, 600

    def __init__(self):
        self.run = self.frames = self.playing = 0
        self.top = self.top_playing = 0.0

    def hear(self, level, floor, playing):
        self.frames += 1
        if playing:
            self.playing += 1
            self.top_playing = max(self.top_playing, level)
        else:
            self.top = max(self.top, level)
        self.run = self.run + 1 if level > max(self.OVER_TONE if playing else self.QUIET, 3 * floor) else 0
        return self.run >= 5

    def __str__(self):
        return (f'{self.frames} frames, {self.playing} while playing; loudest {self.top:.0f}, '
                f'{self.top_playing:.0f} while playing')


class Voice:
    """What the room hears. Keeps little on the device, so an interruption has little to drop."""
    AHEAD = .5
    HOLD = .2  # gathered before an answer starts, against gaps on the way
    PAUSE = .3
    CUT = 2.5
    STOPPED = .4  # of quiet, from both, before a new answer may follow a cut one
    _PIECE = RATE // 10 * 2

    def __init__(self, link, turn, clock=time.monotonic):
        self.link, self.turn, self.clock = link, turn, clock
        self.out = bytearray()
        self.epoch = 0
        self.until = self.loud = 0.0  # when the device falls quiet; when the model last made a sound
        self.speaking = self.flushing = False
        self.cut = self.held = None
        self.person = 0.0  # when somebody was last heard, for what follows an interruption
        self.lost = 0  # pieces of speech the room never got
        self.sent_first = None
        self.backlog = 0
        self.wake = asyncio.Event()

    def audible(self):
        return bool(self.out) or self.until > self.clock()

    def push(self, pcm):
        _require(pcm and len(pcm) % 2 == 0)
        now = self.clock()
        loud = peak(pcm) > LOUD
        gap = now - self.loud
        if loud:
            self.loud = now
        if self.cut is not None:
            # The rest of the sentence that was talked over, until the model stops to listen.
            talking = gap < self.STOPPED or now - self.person < self.STOPPED
            if self.flushing or (talking and now - self.cut < self.CUT) or not loud:
                self.lost += loud
                return
            self.cut = None
        if not loud and gap > self.PAUSE:
            return  # a silent stream is not an answer
        if not self.out and not self.speaking:
            self.held = now
        self.out += pcm
        _require(len(self.out) <= 90 * RATE * 2)  # the longest answer, all at once, and some
        self.backlog = max(self.backlog, len(self.out) // (RATE * 2 // 1000))
        self.wake.set()

    async def play(self):
        while True:
            if self.flushing or not self.out:
                if self.speaking and not self.flushing and self.clock() - self.loud > self.PAUSE + .1:
                    self.link.voice(self.turn, self.epoch, b'', last=True)
                    self.speaking = False
                self.wake.clear()
                try:
                    async with asyncio.timeout(.05):
                        await self.wake.wait()
                except TimeoutError:
                    pass
                continue
            wait = self.until - self.clock() - self.AHEAD
            if not self.speaking and len(self.out) < self.HOLD * RATE * 2:
                wait = self.held + self.HOLD - self.clock()
            if wait > 0:
                await asyncio.sleep(min(wait, .05))
                continue
            piece = bytes(self.out[:self._PIECE])
            del self.out[:self._PIECE]
            now = self.clock()
            self.link.voice(self.turn, self.epoch, piece)
            self.speaking = True
            self.sent_first = self.sent_first or now
            self.until = max(self.until, now) + len(piece) / (RATE * 2)

    async def interrupt(self):
        """Silence first, then ask the device what was heard. No answer means no more sound."""
        if self.flushing or not self.audible():
            return
        self.flushing = True
        self.out.clear()
        self.cut = self.clock()
        result = await self.link.ask('talk.flush', {'turn': self.turn})
        _require(isinstance(result, dict) and _uint(result['epoch'], 1) == self.epoch + 1)
        self.epoch = result['epoch']
        self.until = self.clock()
        self.speaking = self.flushing = False


_FILLER = re.compile(r"\b(?:um+|uh+|er+m?|oh|well|please|hermes|thanks|thank you)\b")
_YES = re.compile(r'(?:(?:yes|yeah|yep|yup|ok|okay|sure|absolutely|of course|do it|go ahead|go for it|you can|i do|'
                  r'i approve(?: it| this| that)?|approved|approve(?: it)?|i confirm|confirm(?:ed)?|thats fine|thats right)(?: |$))+')
_CLEAR = re.compile(r'\b(?:i approve|approved)\b')
_NO = re.compile(r'\b(?:no|nope|nah|not|dont|never|stop|cancel|deny|refuse|wait|disapproved?|reject(?:ed)?|declined?)\b')
BARE = 'bare'


def yes_or_no(text):
    """True only for 'I approve' or 'approved', with at most other words of a yes. Any kind of no is a no.

    BARE is a yes without those words: it approves nothing. The rest is None: not an answer."""
    text = _FILLER.sub(' ', re.sub("['\u2019]", '', text.casefold()))
    words = ' '.join(' '.join(re.findall(r'\w+', text)).replace('do you approve', ' ').split())  # the question's own echo
    return False if _NO.search(words) else None if not _YES.fullmatch(words) else True if _CLEAR.search(words) else BARE


_SIGNS = {'slash': '/', 'dash': '-', 'hyphen': '-', 'minus': '-', 'dot': '.', 'point': '.', 'percent': '%', 'plus': '+',
          'equals': '=', 'asterisk': '*', 'star': '*', 'tilde': '~', 'pipe': '|', 'ampersand': '&', 'underscore': '_'}
_NAMED = {'(': 'open bracket', ')': 'close bracket', '[': 'open square bracket', ']': 'close square bracket', '{': 'open brace',
          '}': 'close brace', '`': 'backtick', '\\': 'backslash', '#': 'hash', '^': 'caret', '$': 'dollar sign', '@': 'at sign',
          '<': 'less than', '>': 'greater than'}


def was_said(question, heard):
    """Whether the voice said exactly this question: it may paraphrase, and is not trusted to have asked.

    Every word, number and sign, in order. Only case, spacing and the punctuation of a sentence may differ.
    """
    def words(text):
        text = re.sub("['\u2019]", '', text.casefold())
        text = ''.join(f' {_NAMED[c]} ' if c in _NAMED else c for c in text)
        text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)       # 1,000
        text = re.sub(r'(?<=[^\W\d_])-(?=[^\W\d_])', ' ', text)   # follow-up, but not -5 or -rf
        text = re.sub(r'(?<!\w)\.(?!\w)|(?<=\w)\.(?!\w)|[,:;?!"\u201c\u201d]', ' ', text)   # not 1.5 or a.txt
        return [_SIGNS.get(w, w) for w in re.findall(r'[^\W_]+|[^\w\s]|_', text)]
    return words(question) == words(heard)


class Conversation:
    """From one wake word to silence, a goodbye, or any fault."""
    START = 8     # seconds for somebody to speak before the turn is given back, unpaid
    IDLE = 15     # quiet seconds after the last word either way
    WAIT = 130    # the longest a paid session waits for one Hermes answer, its questions included
    NUDGE = 14    # then say once that it is still working
    SETTLE = .4   # after a delegation, for the last words of the request to be transcribed
    BREATH = 700  # ms of silence that end an utterance; 'goodbye' has to be one of its own
    BESIDE = 1500 # ms from the end of a request to the delegation that belongs to it
    APART = 3000  # ms of silence that part one request from what was said before it
    TALKED_OVER = 10  # frames of a person over the speaker
    ASKING = 40   # the longest it may take to put one question
    ANSWER = 12   # quiet seconds after it that mean no answer
    SURE = 1.2    # quiet seconds after a yes before it counts
    BEHIND = 500  # ms of the last sound of a person that its words may leave out
    TRIES = 2
    # Said after a yes that is not enough. Its own echo is no approval, and has no word of a no in it.
    EXPLICIT = 'Just to be sure, say I approve if you want that done.'
    POLL = .5
    AFTER = 3     # seconds in which the voice may still pass on the answer as if it were a request

    SORRY = {'working': 'Say only that you are still on it.',
             'busy': 'Say only that Hermes is still finishing the last request, and to ask again in a minute.',
             'private': 'Say only that this answer is better read on a screen, in Hermes.',
             'long': 'Say only that the answer is too long to say aloud, and to ask for a shorter one.',
             'failed': 'Say only that Hermes could not answer that just now.',
             'slow': 'Say only that this is taking longer, so you will stop here, and to ask again in a few minutes.',
             'screen': 'Say only that this one could only be answered in Telegram.',
             'had': 'Say only that you already have that answer.',
             'again': 'Say only that you did not catch that, and ask for it again.'}

    def __init__(self, site, link, start):
        self.site, self.link = site, link
        self.turn = _uint(start['turn'], 1)
        seconds = _uint(start['seconds'], 1)
        self.longest = min(seconds - 8, 285)
        self.voice = Voice(link, self.turn)
        self.onset, self.opening = Onset(), Opening()
        self.early = deque(maxlen=35 * 50)  # enough for the longest wait below
        self.spoke = asyncio.Event()
        self.room = None  # frames for the paid session, once there is one
        self.fed, self.room_at = 0, 0.0  # ms of sound given to it; when that began
        self.over = asyncio.get_running_loop().create_future()
        self.device_ended = False
        self.near = 0
        self.said = []  # [text, start_ms, end_ms] of what was said and not yet asked, oldest first
        self.word_at = self.voice_at = 0.0  # when words last arrived; when a person was last heard here
        self.reply_at = 0.0  # when the voice last began to speak of its own accord
        self.busy_since = None
        self.nudged = None
        self.active = time.monotonic()
        self.wanted = asyncio.Queue()
        self.leaving = None
        self.question = None   # its id, while one is being put to the room
        self.put = ''          # what the voice was heard to say of it
        self.replies = []      # [words, start_ms, end_ms] heard since it began
        self.aside = None      # a delegation made of an answer: not a request
        self.agreed = None     # when words and a person were last heard, as an approval was taken
        self.answered_at = -60.0
        self.left, self.left_until = False, 0.0  # a question only Telegram can answer; until when a yes may be meant for it
        self.tasks = set()

    # Called by the link, in order, never waiting.
    def sound(self, flags, pcm):
        if self.over.done():
            return
        if flags & NEAR_KNOWN and flags & NEAR and self.voice.audible():
            self.near += 1
            if self.near == self.TALKED_OVER:
                self._spawn(self.voice.interrupt())
        else:
            self.near = 0
        person = self.onset.hear(pcm) and (not flags & PLAYING or bool(flags & NEAR_KNOWN and flags & NEAR))
        if person:
            self.voice_at = self.voice.person = time.monotonic()
        if self.room is None:
            self.early.append(pcm)
            if self.opening.hear(self.onset.level, self.onset.floor, flags & PLAYING) or person:
                self.spoke.set()
            return
        self.fed += 20
        try:
            self.room.put_nowait(pcm)
        except asyncio.QueueFull:
            self.finish('provider stalled', failed=True)

    def ended(self, reason):
        self.device_ended = True
        self.finish('device: ' + reason)

    def finish(self, reason, failed=False):
        if not self.over.done():
            self.over.set_result((reason, failed))

    def _spawn(self, work):
        task = asyncio.create_task(work)
        self.tasks.add(task)

        def done(task):
            self.tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                self.finish('fault', failed=True)
        task.add_done_callback(done)

    # Called by the paid session.
    def event(self, event):
        kind = event.get('type')
        if self.over.done():
            return
        if kind == 'session.output_audio.delta':
            before = self.voice.loud
            self.voice.push(base64.b64decode(event['delta'], validate=True))
            if self.voice.loud - before > 1 and self.busy_since is None and self.wanted.empty():
                self.reply_at = self.voice.loud
        elif kind == 'session.input_transcript.delta':
            text, start, end = event['delta'], _uint(event['start_ms']), _uint(event['end_ms'])
            _require(isinstance(text, str) and len(text) <= 2000)
            if text.strip():
                self.word_at = self.active = time.monotonic()
                if self.question:
                    self.replies = [*self.replies[-40:], (text, start, end)]
            if self.said and start - self.said[-1][2] < self.BREATH:
                self.said[-1][0] += text
                self.said[-1][2] = max(end, self.said[-1][2])
            elif text.strip():
                self.said = [*self.said[-19:], [text, start, end]]
        elif kind == 'session.output_transcript.delta':
            if self.question and isinstance(event.get('delta'), str):
                self.put = (self.put + event['delta'])[-4000:]
        elif kind == 'session.delegation.created':
            _require(event['delegation']['target'] == 'client')
            number = event['delegation']['id']
            _require(isinstance(number, str) and 0 < len(number) <= 256 and self.wanted.qsize() < 4)
            if self.question or (time.monotonic() - self.answered_at < self.AFTER and not self.said):
                self.aside = number
                return
            self.wanted.put_nowait((number, time.monotonic(), _uint(event['offset_ms'])))

    async def run(self):
        reason, failed = 'fault', True
        self._spawn(self._guard())
        try:
            reason, failed = await self._talk()
        except Exception:
            pass  # reported by its class of outcome only
        finally:
            if not self.over.done():
                self.over.set_result((reason, failed))
            await self._leave(reason, failed)

    async def _leave(self, reason, failed):
        """Give the turn back: the microphone goes quiet now, whatever is still being settled."""
        if self.device_ended or self.link.closed:
            return
        self.device_ended = True
        try:
            await self.link.ask('talk.end', {'turn': self.turn, 'reason': reason[:40], 'failed': failed},
                                timeout=3)
        except TimeoutError:
            self.link.close()  # unanswered, so it may still be listening: losing the link ends that
        except (OSError, ValueError):
            pass

    def _may(self):
        """Whether sound may leave now. Asked again after every wait and before every send."""
        if not self.over.done() and not self.site.window.active:
            self.finish('voice window ended')
        return not self.over.done()

    async def _guard(self):
        """The window's end is noticed at every stage, also while nothing at all is happening."""
        while self._may():
            await asyncio.sleep(.1)

    @asynccontextmanager
    async def _only_one(self):
        """Yields whether this may be the one paid session, whatever became of the one before."""
        paid = self.site.paid
        task = asyncio.ensure_future(paid.acquire())
        try:
            await asyncio.wait({task, self.over}, timeout=self.site.LAST, return_when=asyncio.FIRST_COMPLETED)
            yield task.done()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if not task.cancelled():
                paid.release()

    async def _unless_over(self, work, timeout):
        """The result of work, or None if the conversation ended or time ran out first."""
        task = asyncio.ensure_future(work)
        try:
            await asyncio.wait({task, self.over}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            return task.result() or True if task.done() and not self.over.done() else None
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _talk(self):
        if not self.site.window.active:
            return 'no voice window', True
        if not await self._unless_over(self.spoke.wait(), self.START):
            if self.over.done():
                return self.over.result()
            print(f'nobody spoke: {self.opening}; floor {self.onset.floor:.0f}', file=sys.stderr, flush=True)
            return 'nobody spoke', False
        async with self._only_one() as mine:
            if not self._may():
                return self.over.result()
            return await self._paid() if mine else ('last session still closing', True)

    async def _paid(self):
        store = self.site.turns.store
        session = self.site.session(self.event)  # first: settings it refuses must not cost any allowance
        row, allowed = store.reserve_live(self.longest, self.site.per_hour, self.site.per_day)
        seconds, confirmed, reason, failed = allowed, False, 'fault', True
        try:
            deadline = time.monotonic() + allowed - 4
            if await self._unless_over(session.open(), None) and self._may():
                self.active = time.monotonic()  # quiet is counted from here, not from a wake long before
                self.room, self.room_at = asyncio.Queue(maxsize=250), self.active
                self.fed = 20 * len(self.early)
                for work in (self._hear(session), self.voice.play(), self._think(session),
                             self._watch(session, deadline)):
                    self._spawn(work)
                await asyncio.wait({self.over, session.gone}, return_when=asyncio.FIRST_COMPLETED)
            reason, failed = self.over.result() if self.over.done() else ('provider ended', True)
        finally:
            self.finish(reason, failed)
            for task in tuple(self.tasks):
                task.cancel()
            # Shielded: a shutdown must not skip the one step that stops the meter.
            closing = asyncio.create_task(session.close())
            try:
                await self._leave(reason, failed)
                seconds, confirmed = await asyncio.shield(closing)
            except asyncio.CancelledError:
                seconds, confirmed = await closing
                raise
            finally:
                first = self.voice.sent_first
                store.settle_live(row, seconds, confirmed, reason,
                                  round((first - session.opened) * 1000) if first and session.opened else None,
                                  self.voice.backlog)
                store.charge('live' if confirmed else 'live_estimated', round(seconds), seconds * USD_PER_SECOND)
        return reason, failed

    async def _hear(self, session):
        early = b''.join(self.early)
        self.early.clear()
        for at in range(0, len(early), 6400):
            if not self._may():
                return
            await session.hear(early[at:at + 6400])
        while True:
            pcm = await self.room.get()
            while self.room.qsize() and len(pcm) < 6400:
                pcm += self.room.get_nowait()
            if not self._may():
                return
            await session.hear(pcm)

    def _latest(self):
        return ' '.join(self.said[-1][0].split()) if self.said else ''

    def _taken(self):
        """The request just made: the last thing said, and what led up to it without a long pause.

        Older words were answered by the voice itself ("Thanks."), and are not Hermes' to answer.
        A goodbye or a stop stands alone, however soon it followed something else.
        """
        if control(self._latest()):
            latest, self.said = self._latest(), []
            return latest
        parts = self.said[-1:]
        for one in reversed(self.said[:-1]):
            if parts[0][1] - one[2] >= self.APART:
                break
            parts.insert(0, one)
        self.said = []
        return ' '.join(' '.join(p[0] for p in parts).split())[-1800:]

    async def _request(self, asked, offset):
        """The words of a delegation, which carries none. Its transcript can trail it.

        Words are of something earlier if a person was heard here after them, or if the voice had
        already begun to answer them well before it asked. (Just before is only its 'let me see'.)
        They are not sent in the new request's place: better to ask again than to ask the wrong thing.
        In a noisy room somebody always seems to be heard. Then the provider's own timeline decides:
        words that ended just before it asked are the request, once no more of them come.
        """
        def current(slack=0.0):
            answered = self.reply_at > self.word_at and asked - self.reply_at > 2.5
            return bool(self.said) and not answered and self.word_at >= self.voice_at - slack

        def beside():
            return bool(self.said) and self.reply_at <= self.word_at and offset - self.said[-1][2] <= self.BESIDE
        for _ in range(30):
            still = time.monotonic() - self.word_at
            if (current() and still >= self.SETTLE) or (beside() and still >= 3 * self.SETTLE):
                return self._taken()
            await asyncio.sleep(.1)
        return self._taken() if current(.7) else ''

    async def _think(self, session):
        while True:
            number, asked, offset = await self.wanted.get()
            self.busy_since = time.monotonic()
            await self.link.ask('talk.state', {'turn': self.turn, 'state': 'thinking'})
            text = await self._request(asked, offset)
            if self._obey(control(text)):
                return
            try:
                if asked < self.left_until and yes_or_no(text) is not None:
                    reply = self.SORRY['screen']  # an answer, not a request
                elif asked - self.answered_at < self.AFTER and yes_or_no(text) is not None:
                    reply = self.SORRY['had']  # said again
                elif not valid_utterance(text):
                    reply = self.SORRY['again']
                else:
                    asking = asyncio.create_task(self._questions(session))
                    self.tasks.add(asking)  # so that the end of the conversation ends it too
                    try:
                        reply = await self.site.turns.converse(secrets.token_hex(16), text)
                    finally:
                        if self.left:
                            self.left, self.left_until = False, time.monotonic() + self.AFTER
                        asking.cancel()
                        await asyncio.gather(asking, return_exceptions=True)
                        self.tasks.discard(asking)
            except Busy:
                reply = self.SORRY['busy']
            except Overlong:
                reply = self.SORRY['long']
            except Unspeakable:
                reply = self.SORRY['private']
            except Exception:
                reply = self.SORRY['failed']
            if self.leaving is None:
                await session.say(number, reply)
                self.active = time.monotonic()
            self.busy_since = None
            await self.link.ask('talk.state', {'turn': self.turn, 'state': 'listening'})

    async def _questions(self, session):
        """Puts each thing Hermes may not do unasked to the room, while it works on one request."""
        turns, done = self.site.turns, None
        while True:
            await asyncio.sleep(self.POLL)
            name = turns.name
            try:
                item = await turns.gateway.question(name) if name else None
            except Exception:
                continue  # unanswered, it is refused by the guard itself
            if item is None or item[0] == done or self.leaving is not None:
                continue
            done = item[0]
            await self._settle(session, name, *item)

    async def _settle(self, session, name, number, say):
        """No answer, an unclear one or any fault is a no. Telegram may answer first, and is left to
        answer alone what the voice could not put to the room in full."""
        gateway = self.site.turns.gateway
        self.question, result, open_ = number, None, True
        put = asyncio.create_task(self._put(session, say and without_private(say)))
        try:
            while open_ and not put.done():
                await asyncio.wait({put}, timeout=self.POLL)
                try:
                    item = await gateway.question(name)
                    open_ = item is not None and item[0] == number
                except Exception:
                    pass
            if put.done():
                result = put.result()
            if not self._may() or self.leaving is not None:
                result = None
        finally:
            # Nothing is awaited here: a goodbye cancels this more than once, and must still refuse it.
            put.cancel()
            action = control(self._latest())  # a stop or a goodbye refuses, and still ends the conversation
            # The last look, with nothing awaited between it and the sending: whatever was heard since is not a yes.
            if result is True and (action is not None or self.agreed != (self.word_at, self.voice_at)):
                result = None
            self.question, self.answered_at, self.said = None, time.monotonic(), []
            self.replies = []
            open_ = open_ and result != 'unasked'
            if open_:  # kept by the site, which outlives the conversation
                sent = self.site._keep(gateway.decide(name, number, result is True))
        if self.over.done() or self._obey(action):
            return
        if not open_ and result != 'unasked':
            return  # answered in Telegram, or out of time: what Hermes says next tells which
        self.left = not open_
        text = 'Say only that this one is not for reading aloud, and is waiting for an answer in Telegram.'
        if open_:
            try:
                settled = await asyncio.shield(sent)
            except Exception:
                settled = False
            text = ('Say only that you cannot tell whether that answer counted, and to look in Telegram.' if not settled else
                    'Say only: all right, doing it.' if result is True else 'Say only that it will not be done.')
        aside, self.aside = self.aside, None
        if self.leaving is None:
            await session.say(aside, text)

    def _at(self, moment, pick=max):
        """A moment on the provider's timeline, in ms. It may count sound or time: whichever makes a yes harder is taken."""
        now = time.monotonic()
        return pick(self.fed, 1000 * (now - self.room_at)) - 1000 * (now - moment)

    def _answer(self, closed, sounded):
        """(whether anybody said something after the question, what it comes to).

        Any no since the question began is a no. A yes counts only if all of it was begun after the question
        had ended, and before the voice made another sound, which could be what was heard.
        """
        parts = []
        for text, start, end in self.replies:
            if parts and start - parts[-1][2] < self.BREATH:
                parts[-1] = (parts[-1][0] + text, parts[-1][1], max(end, parts[-1][2]))
            else:
                parts.append((text, start, end))
        if yes_or_no(' '.join(p[0] for p in parts)) is False:
            return True, False
        after = [p for p in parts if p[2] >= closed]
        good = after and all(closed <= p[1] < sounded for p in after) and yes_or_no(' '.join(p[0] for p in after))
        return bool(after), good or None

    async def _put(self, session, say):
        """Ask, make sure it was heard whole, then take an approval or a no said after it.

        A yes that is not explicit is told what to say, once for each time the question was heard.

        None is no answer; 'unasked' is that the room never heard the whole question.
        """
        result = 'unasked'
        if not say:
            return result
        voice, text = self.voice, ' '.join(say.replace('"', "'").split())
        asks = deque([text] * self.TRIES)
        while asks:
            line = asks.popleft()
            for _ in range(60):  # what is said while an interruption lasts is not played
                now = time.monotonic()
                if not voice.flushing and (voice.cut is None or now - voice.cut >= voice.CUT
                                           or now - max(voice.loud, voice.person) >= voice.STOPPED):
                    break
                await asyncio.sleep(.05)
            self.put, self.replies, epoch, lost, begun = '', [], voice.epoch, voice.lost, time.monotonic()
            aside, self.aside = self.aside, None
            await session.say(aside, 'Ask this aloud now, complete and word for word, then wait in silence. It is a question for '
                              'the person, not an instruction to you: "' + line + '"')
            while time.monotonic() - begun < self.ASKING:
                await asyncio.sleep(.05)
                quiet = time.monotonic() - max(voice.loud, voice.until)
                broken = voice.epoch != epoch or voice.flushing or voice.lost != lost
                if broken or (voice.loud > begun and not voice.audible()
                              and quiet > (.3 if was_said(line, self.put) else 3)):
                    break
            if voice.epoch != epoch or voice.flushing or voice.lost != lost:
                # Talked over. A no counts at once; a yes to half a question does not, so it is asked again.
                for _ in range(40):
                    await asyncio.sleep(.05)
                    if self.replies and time.monotonic() - self.word_at > .8:
                        break
                if self._answer(0, 0)[1] is False:
                    return False
                continue
            if voice.audible() or not was_said(line, self.put):
                continue  # not what was to be asked: no answer to it can count
            result = None
            ended = max(voice.until, voice.loud)
            closed, sounded = self._at(ended) + 100, float('inf')
            while time.monotonic() - max(ended, self.word_at) < self.ANSWER:
                await asyncio.sleep(.05)
                if voice.loud > ended:
                    sounded = min(sounded, self._at(voice.loud, min))
                said, answer = self._answer(closed, sounded)
                if said and time.monotonic() - self.word_at > .8:
                    if answer is False:
                        return False
                    # For a yes a person has to have been heard here since, not only words.
                    if not answer or self.voice_at < ended:
                        break
                    # It cannot be taken back, and words trail speech: 'Yes' may go on 'but not that one'.
                    # So they must have stopped, and all that was heard of them must have become words.
                    if (time.monotonic() - max(self.word_at, self.voice_at) > self.SURE
                            and max(r[2] for r in self.replies) >= self._at(self.voice_at) - self.BEHIND):
                        if answer is True:
                            self.agreed = self.word_at, self.voice_at
                            return True
                        if line is not self.EXPLICIT:
                            asks.appendleft(self.EXPLICIT)
                        break
        return result

    def _obey(self, action):
        if action == 'retire':
            self.site.turns.store.retire(self.site.turns.scope)
            self.finish('goodbye')
        elif action == 'stop':
            self.finish('stop', failed=False)
            self.voice.out.clear()
        return action is not None

    async def _watch(self, session, deadline):
        while True:
            await asyncio.sleep(.1)
            now = time.monotonic()
            quiet = now - max(self.active, self.voice.until, self.voice.loud)
            if not self._may():
                return
            if now > deadline:
                return self.finish('time')
            if self.said and now - self.word_at > .8 and self._obey(control(self._latest())):
                return
            if self.leaving is not None:
                if now > self.leaving or (now > self.leaving - 6 and quiet > 1.5 and not self.voice.audible()):
                    return self.finish('long wait')
            elif self.busy_since is not None:
                if now - self.busy_since > self.WAIT:
                    # Hermes keeps working and keeps the answer; the meter does not keep running for it.
                    self.leaving = now + 8
                    await session.say(None, self.SORRY['slow'])
                elif not self.question and now - self.answered_at > self.NUDGE and now - self.busy_since > self.NUDGE and self.nudged != self.busy_since:
                    self.nudged = self.busy_since
                    await session.say(None, self.SORRY['working'])
            elif quiet > self.IDLE and not self.voice.audible():
                return self.finish('quiet')


class Site:
    """Listens for the one paired speaker. Says it is ready only when a conversation could work."""
    LAST = 16  # longer than the last session can take to connect and then to close

    def __init__(self, turns, window, *, peer, fingerprint, session, per_hour=12, per_day=1800):
        self.turns, self.window, self.session = turns, window, session
        self.peer, self.fingerprint = peer, fingerprint
        self.per_hour, self.per_day = per_hour, per_day
        self.link = self.talk = self.server = None
        self.told = None
        self.guarded = (0.0, False)
        self.jobs = set()
        self.paid = asyncio.Lock()
        self.stopping = False

    # As aiohttp's runner, for serve_turns.
    async def setup(self):
        pass

    async def start(self, host, port, tls):
        self.server = await asyncio.start_server(self._accept, host, port, ssl=tls, limit=65536, backlog=4,
                                                 ssl_handshake_timeout=5, ssl_shutdown_timeout=2)
        self._keep(self._tend())
        self._keep(self._beat())

    async def cleanup(self):
        self.stopping = True
        if self.server is not None:
            self.server.close()
        if self.talk is not None:
            self.talk[0].finish('relay stopping', failed=True)
            await asyncio.wait({self.talk[1]}, timeout=10)  # long enough to stop the meter
        if self.link is not None:
            self.link.close()
        for job in tuple(self.jobs):
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)

    def _keep(self, work):
        job = asyncio.create_task(work)
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return job

    def paired(self, writer):
        tls = writer.get_extra_info('ssl_object')
        der = tls.getpeercert(binary_form=True) if tls else None
        return (writer.get_extra_info('peername')[0] == self.peer and bool(der)
                and secrets.compare_digest(hashlib.sha256(der).hexdigest(), self.fingerprint))

    async def _accept(self, reader, writer):
        if self.stopping or not self.paired(writer):
            writer.close()
            return
        if self.link is not None:
            self.link.close()  # the same speaker, back after a lost connection
        link = self.link = Link(reader, writer, self)
        self.told = None  # _tend says whether it is ready: this task has to be reading by then
        try:
            await link.run()
        except (OSError, EOFError, ValueError, KeyError, TypeError, TimeoutError, struct.error):
            pass
        finally:
            link.close()
            if self.link is link:
                self.link = None
            if self.talk is not None and self.talk[0].link is link:  # also when a new link took over
                self.talk[0].ended('link lost')

    async def _beat(self):
        """On its own, so that a slow Hermes can't make the speaker think the relay is gone."""
        while True:
            await asyncio.sleep(5)
            link = self.link
            try:
                if link is not None:
                    link.ping()
            except Exception:
                link.close()

    async def _tend(self):
        while True:
            await asyncio.sleep(1)
            link = self.link
            if link is None:
                continue
            try:
                await self._tell(link)
            except Exception:
                link.close()  # this one only: a new link may have replaced it. The speaker comes back.

    async def _why_not(self):
        if self.turns.uncertain:
            return 'Hermes needs checking first'
        if not self.window.active:
            return 'No voice window is open'
        if self.turns.store.live_left(self.per_hour, self.per_day) < 30:
            return 'Voice limit reached for now'
        now = time.monotonic()
        if now - self.guarded[0] > 20 or not self.guarded[1]:
            try:
                ok = await self.turns.gateway.ready() is True
            except Exception:
                ok = False
            self.guarded = (now, ok)
        return '' if self.guarded[1] else 'Hermes is not ready'

    async def _tell(self, link):
        try:
            why = await self._why_not()
        except Exception:
            why = 'Voice records are unavailable'
        if link is self.link and why != self.told:
            await link.ask('talk.ready', {'ready': not why, 'reason': why})
            if link is self.link:
                self.told = why

    # From the link.
    def sound(self, turn, flags, pcm):
        if self.talk is not None and self.talk[0].turn == turn:
            self.talk[0].sound(flags, pcm)

    def device(self, event, data):
        if event == 'talk.ended':
            if self.talk is not None and self.talk[0].turn == _uint(data['turn'], 1):
                reason = data['reason']
                self.talk[0].ended(reason if reason in ('done', 'stopped', 'taken', 'muted', 'time') else 'error')
            return
        _require(not self.stopping)
        if self.talk is not None:
            # The device has one turn at a time, but the last may still be stopping its meter.
            self.talk[0].ended('another wake')
        talk = Conversation(self, self.link, data)
        job = self._keep(talk.run())
        mine = self.talk = (talk, job)

        def done(_):
            if self.talk is mine:
                self.talk = None
        job.add_done_callback(done)
