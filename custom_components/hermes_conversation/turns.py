"""One current generation. No detached reply or cross-turn audio lookup."""

import asyncio
from contextvars import ContextVar
import secrets

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event

from .api import TURN_TIMEOUT
from .source import require
from .vad import START_RESERVE_MS

ABORT_GRACE = 0.1

# Inherited only by the streaming loader started synchronously by the delta
# listener. A message, service invocation or later replay cannot redeem a token.
stream_turn = ContextVar("private_stream_turn", default=None)


class Adapter:
    def __init__(self, hass, entry, bridge):
        self.hass = hass
        self.satellite = entry.data["satellite"]
        self.device = entry.data["device"]
        self.bridge = bridge
        self.current = None
        self.closed = False
        self.stops = set()

    def begin(self, source, dot=None, admin=None):
        require(not self.closed)
        if self.current:
            self.current.revoke()
        turn = self.current = Turn(self, source, dot, admin)
        return turn

    def stop(self, nonce):
        # Cancellation also closes the request; the explicit stop is scoped
        # to the old nonce and cannot stop a successor. Bound outstanding work.
        if len(self.stops) < 4:
            task = self.hass.async_create_background_task(self.bridge.stop(nonce), "private stop")
            self.stops.add(task)
            task.add_done_callback(self.stops.discard)

    async def close(self):
        self.closed = True
        if self.current:
            self.current.revoke()
        if self.stops:
            await asyncio.gather(*self.stops, return_exceptions=True)


class Turn:
    def __init__(self, adapter, source, dot, admin):
        self.adapter = adapter
        self.source = source
        self.dot = dot
        self.admin = admin
        self.owner = asyncio.current_task()
        self.nonce = secrets.token_hex(16)
        self.handle = self.output = None
        self.audio = b""
        self.sending = self.playing = False
        self.speaker_task = None
        self.timer = self.unsubscribe = None
        self.started = False
        self.arm(dot.remaining(dot.window * 1000 - START_RESERVE_MS) if dot else 32)
        self.owner.add_done_callback(self.finished)
        if dot:
            self.unsubscribe = async_track_state_change_event(
                adapter.hass, dot.watched, self.changed
            )
            dot.connection.disconnect_callbacks.add(self.revoke)

    def arm(self, seconds):
        loop = asyncio.get_running_loop()
        if self.timer:
            self.timer.cancel()
        self.deadline = loop.time() + seconds
        self.timer = loop.call_at(self.deadline, self.revoke)

    def finished(self, task):
        if not self.playing or task.cancelled() or task.exception() is not None:
            self.revoke()

    @callback
    def changed(self, event):
        state = event.data["new_state"]
        if (state is None or state.entity_id != self.dot.satellite.entity_id
                or state.state not in ("processing", "responding")
                or (state.state == "responding" and not self.playing)):
            self.revoke()

    def allowed(self):
        if (self.adapter.current is not self or self.adapter.closed
                or self.owner.cancelling() or self.owner.cancelled()
                or asyncio.get_running_loop().time() >= self.deadline):
            return False
        try:
            if self.dot:
                self.dot.check()
                if self.playing:
                    # The HA loader outlives the pipeline. Release only after a
                    # normal end to *this* run, never on idle or interruption.
                    return (self.dot.satellite.state == "responding"
                            and self.owner.done() and self.owner.exception() is None
                            and self.source.run._ended)
                if self.sending and self.dot.satellite.state != "processing":
                    return False
            elif not (self.admin.is_active and self.admin.is_admin and not self.admin.system_generated):
                return False
            return self.source.run._registered and not self.source.run._processor._invalidated
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    def speech_started(self, timestamp_ms):
        require(not self.started and self.dot and asyncio.current_task() is self.owner and self.allowed())
        self.started = True
        self.dot.speech_started(timestamp_ms)
        require(self.allowed())
        # Only a follow-up gets a fresh device timer. Both paths use the same phrase.
        self.arm(min(32, self.dot.remaining(self.dot.listen_ms)))

    def stage(self, pcm):
        require(self.started)
        require(self.allowed() and self.dot and self.dot.satellite.state == "listening")
        self.arm(min(5, self.dot.remaining(self.dot.listen_ms)))
        self.audio = pcm
        self.handle = "in-" + secrets.token_hex(24)
        return self.handle

    async def request(self, text):
        require(asyncio.current_task() is self.owner and not self.sending and self.allowed())
        if self.dot:
            require(self.handle and self.handle == text and self.dot.satellite.state == "processing")
            self.handle = None
            # Let a queued abort win before marking this as an in-flight send.
            # Keep the PCM revocable on the turn throughout this await.
            await asyncio.sleep(ABORT_GRACE)
            require(self.allowed() and self.dot.satellite.state == "processing")
            self.dot.remaining(self.dot.listen_ms)
            body, self.audio = self.audio, b""
            kind = "pcm"
        else:
            body = text.encode("utf-8")
            kind = "typed"
        self.sending = True
        self.arm(TURN_TIMEOUT)
        reply = await self.adapter.bridge.send(self.nonce, kind, body, self.allowed)
        require(self.allowed())
        self.sending = False
        if reply is None:
            self.revoke()
            return ""
        if not self.dot:
            # Re-read membership in case the principal was deleted during a
            # long review. Recheck generation after the authentication await.
            user_id = self.source.run.context.user_id
            self.admin = await self.adapter.hass.auth.async_get_user(user_id)
            require(self.allowed())
            self.revoke()
            return reply.text
        # Both questions and statements use the same slot-local follow-up.
        # A question must never reserve the next HA conversation agent.
        await self.dot.wait_for_cooldown()
        require(self.allowed() and self.dot.satellite.state == "processing")
        self.audio = reply.pcm
        self.output = "out-" + secrets.token_hex(32)
        self.playing = True
        self.arm(5)  # short, one-use redemption window
        return self.output

    def redeem(self, token):
        require(self.playing and self.output and token == self.output and self.allowed())
        require(self.source.run._processor._streamed_response_text)
        self.output = None
        # This stream's private loader is already running. Detach its random
        # cache key so the proxy token is the only remaining HA lookup. Never
        # clear a shared cache or another engine's entry.
        stream = self.dot.stream
        cache = stream._result_cache.result()
        memory = stream._manager.mem_cache
        require(not stream.use_file_cache and memory.get(cache.cache_key) is cache)
        memory.pop(cache.cache_key)
        # If ESPHome is using the speaker API instead of fetching the URL,
        # only cancel the sender if it owns exactly this ResultStream.
        self.speaker_task = self.dot.speaker_for_stream()
        audio, self.audio = self.audio, b""
        self.arm(len(audio) / 48000 + 5)
        return audio

    @callback
    def revoke(self):
        if self.adapter.current is not self:
            return
        self.adapter.current = None
        self.audio = b""
        self.output = self.handle = None
        self.timer.cancel()
        if self.unsubscribe:
            self.unsubscribe()
            self.dot.connection.disconnect_callbacks.discard(self.revoke)
            self.dot.stream.delete()
            if self.speaker_task and self.speaker_task is not asyncio.current_task():
                self.speaker_task.cancel()
        if self.sending:
            self.sending = False
            self.adapter.stop(self.nonce)
        if (not self.playing and not self.owner.done() and not self.owner.cancelling()
                and self.owner is not asyncio.current_task()):
            self.owner.cancel()
