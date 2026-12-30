"""One paid GPT-Live session over its primary WebSocket. No tools, storage, retry or fallback.

https://developers.openai.com/api/docs/guides/voice-websockets?api=live
Transcripts and audio pass through in memory. Nothing here writes or logs either.
"""
import asyncio
import base64
import json
import time

import aiohttp

from .speech import DEFAULT_VOICE, LIVE, _object, _one_upgrade, _require, _string

URL = 'wss://api.openai.com/v1/live/sessions'
RATE = 16000
USD_PER_SECOND = .05 / 60  # audio only; confirm with the provider before relying on it
_OPEN = 8
_CLOSE = 6


class LiveSession:
    """The owner of the socket. Events go to sink(event) in order, on the loop, until it closes."""

    def __init__(self, client, key, start, sink):
        _require(isinstance(key, str) and key and key.isascii() and key.isprintable() and key.strip() == key)
        self.client, self.start, self.sink = client, start, sink
        self.headers = {'Authorization': 'Bearer ' + key}
        self.ws = self.opened = None
        self.seconds = 0.0
        self.started = self.confirmed = self.closing = False
        self._stack = self._reader = None
        self._count = 0

    async def open(self):
        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        self.gone = loop.create_future()
        stack = _one_upgrade(self.client)
        async with asyncio.timeout(_OPEN):
            client = await stack.__aenter__()
            self._stack = stack
            # Billing may begin here, so the clock does too.
            self.opened = time.monotonic()
            self.ws = await client.ws_connect(URL, headers=self.headers, max_msg_size=2_000_000, heartbeat=20,
                                              timeout=aiohttp.ClientWSTimeout(ws_close=2))
            self._reader = asyncio.create_task(self._read())
            await self.ws.send_json(self.start)
            await self._ready

    async def _read(self):
        try:
            async for msg in self.ws:
                _require(msg.type == aiohttp.WSMsgType.TEXT)
                event = json.loads(msg.data, object_pairs_hook=_object)
                _require(isinstance(event, dict))
                self._take(event)
                if self.confirmed:
                    break
        except Exception:
            pass  # The reason stays private; its effect is the same: the session is over.
        finally:
            if not self._ready.done():
                self._ready.set_exception(ValueError('live session refused'))
            if not self.gone.done():
                self.gone.set_result(None)

    def _take(self, event):
        kind = event.get('type')
        if kind == 'session.started':
            _require(not self.started)
            self.started = True
            if not self.closing:
                self._agreed(event['session'])
                self._ready.set_result(None)
            return
        if kind in ('session.usage.updated', 'session.closed'):
            seconds = event['usage']['seconds']
            _require(type(seconds) in (int, float) and self.seconds <= seconds <= 86400)
            self.seconds = float(seconds)
            self.confirmed = kind == 'session.closed'
            return
        _require(self.started)
        if kind == 'error':
            # Late appends are refused once closing has begun. Otherwise an error can mean lost or
            # moderated speech: end the conversation rather than guess what was heard.
            _require(self.closing)
            return
        if not self.closing:
            self.sink(event)

    def _agreed(self, session):
        """Never let a different model, voice, format, tool owner or recording begin."""
        want = self.start['session']
        _string(session['id'], 256)
        _require(session['model'] == LIVE and session['audio']['output']['voice'] == DEFAULT_VOICE
                 and session['audio']['format'] == want['audio']['format']
                 and session['delegation']['type'] == 'client' and session.get('store', False) is False
                 and session.get('instructions', want['instructions']) == want['instructions']
                 and not session.get('triggers'))

    async def _send(self, event):
        _require(self.started and not self.closing and not self.gone.done())
        self._count += 1
        await self.ws.send_json({'event_id': f'e{self._count}', **event})

    async def hear(self, pcm):
        _require(pcm and len(pcm) % 2 == 0)
        await self._send({'type': 'session.input_audio.append', 'audio': base64.b64encode(pcm).decode()})

    async def say(self, delegation, text):
        """Words cleared for the room. The model may paraphrase them: this is not an exact reading."""
        _string(text, 1400)  # under the 500-token limit of one append
        await self._send({'type': 'session.commentary.append', 'delegation_id': delegation, 'content': text})

    async def close(self):
        """Ask for the final bill, then let go whatever happens. Returns (seconds, confirmed)."""
        if self.ws is not None and not self.gone.done():  # also one that was still starting
            self.closing = True
            try:
                async with asyncio.timeout(_CLOSE):
                    await self.ws.send_json({'type': 'session.close'})
                    await asyncio.shield(self.gone)
            except Exception:
                pass
        self.closing = True
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self.ws is not None:
            try:
                async with asyncio.timeout(3):  # over all of it; cancelled, aiohttp drops the connection
                    await self.ws.close()
            except Exception:
                pass
        if self.opened and self._ready.done() and not self._ready.cancelled():
            self._ready.exception()  # seen: open() may have been cancelled before it could be
        if self._stack is not None:
            await self._stack.__aexit__(None, None, None)
            self._stack = None
        if self.confirmed:
            return self.seconds, True
        # No final event: count from before the connection, never below what was reported.
        return max(self.seconds, time.monotonic() - self.opened if self.opened else 0.0), False
