# Private Assist turns

This is a **replacement** integration for a fresh installation, not an upgrade
or a companion to another `hermes_conversation` install. The domain is shared.
Do not overlay an existing directory, import old entries, install via HACS or
allow an updater to overwrite this component. No component services are exposed.

## Requirements

- Core **2026.12.3**, ESPHome integration, TECHO5 Dot **v1.0.119**. Core provides
  `aiohttp`, `aioesphomeapi`, `probatio`, `pymicro-vad` and the TTS converter.
  Make FFmpeg available for the device's preferred encoding. Keep the Dot's
  encrypted native API and its playback route private. Use only the Dot speaker.
- Configure the bridge with one literal tailnet IPv4 address and TLS port.
  Its certificate needs that IP in its SAN. Provision an absolute, owner-only
  directory **outside Git and web-served or shared directories**, with
  `ca.pem`, `client.pem`, and `client.key` owned and readable only by the HA
  account. No links or interactive key passwords. Use a dedicated HA client
  certificate and configure the matching peer and fingerprint on the bridge.
  The flow stores only references; it does not probe the endpoint.
- Disable Assist debug recording, device audio capture, Voice Support preview,
  and any device-side recording, text forwarding or external reply routing.
  This integration cannot prevent capture elsewhere in the audio chain. Core
  processes sentence triggers before the agent; avoid matching automations,
  including catch-all triggers. Do not enable debug logs for private conversations.
- Pair the ESPHome satellite once in the integration flow. Create a named English
  pipeline with all three **Hermes Private Turns** entities and local-intent
  preference off. Select it explicitly for **Hey Jarvis** in slot 1. Slot 2
  **Alexa** needs a distinct local pipeline with Home Assistant's built-in agent
  and its own local STT and TTS. The adapter never changes satellite settings.
- Enable **End of speech on the device**. For slot 1 choose **Follow-up time**
  15 seconds (adjustable from 1 to 30 whole seconds), **Follow-ups in a row**
  0 (no count limit), **Max listening time** 35–60 seconds and **Max thinking
  time** 230–300 seconds. Keep these entities and **Microphone mute** enabled.
  Unknown, stale, muted or inconsistent reports block speech. Use a trusted
  room: local follow-ups can capture anyone speaking during that window.

## Boundaries

The adapter accepts the selected satellite's actual audio pipeline, not a
button start without a phrase, arbitrary STT uploads, or a service call. The
Dot repeats its slot phrase for follow-ups. Only locally gated PCM goes to the
bridge. HA gets random handles instead of spoken transcripts. For typed use,
select this agent in Assist and type as an active administrator; only an
intent-to-intent run is accepted. Typed messages and answers remain visible to
HA (including its own chat and trace mechanisms). No HA history, prompts,
entity IDs or conversation IDs are forwarded.

The detector still needs 12 voiced frames in 20 (10 ms each). It sends one
start to the owning pipeline during capture; Core supplies the normal end.
Both the confirming frame's **end** and monotonic time since Core accepted
the wake must be strictly before the configured window minus **500 ms**
(14.5 s at 15 s). This reserves time for device-to-Core skew, scheduling
and the return event. Speech confirmed in time can continue past 15 s.

The first wake and local follow-ups share the slot phrase. Since the first
wake does not restart MaxListen on speech, both paths must finish capture
strictly before **MaxListen minus 1 s** (34–59 s), on both clocks, counting
even discarded leading audio. The extra headroom allows for endpoint and
abort handling. Retained PCM is separately capped at 30 s including up to
700 ms of onset history and the quiet tail. The post-onset watchdog is at
most 32 s; the staged handle lasts at most 5 s, both capped by that same
wake-relative deadline.

Local endpointing takes 700 ms of consecutive non-speech. Device EOF can
precede abort, so it needs at least 200 ms of consecutive complete quiet
frames (valid detector scores at most 0.5); only whole zero samples may
remain in an incomplete frame. A shorter tail can discard a valid command.
Before sending speech the adapter waits a cancellable 100 ms, then checks
the wake stamp, remaining listening time, ownership and mute state again.
These margins are policy, not measured latency bounds. Core acceptance can
lag the device timer; there is no firmware receipt acknowledgement, proof
of a complete utterance, or guarantee an abort arrives before submission.
Very fast responses wait out Core's two-second cooldown from wake acceptance,
not two seconds after the answer. No global cooldown or HA continuation
state is changed.

Spoken responses stay inside the originating pipeline. The Dot follows up
locally for statements and questions alike. The bridge's question bit is
validated but never reserves the next HA agent. No delayed announcement,
retry, non-streaming TTS or text fallback. The Dot cannot see the original
closing phrase: the bridge handles an exact recognised goodbye or reset by
retiring its mapping and returning no audio. Stop is silent without retiring
the mapping. Other closing phrases are not guaranteed to stop a follow-up.

The adapter permits one token redemption. Core's playback URL is a separate
bearer capability and can have multiple readers. Revocation blocks new lookups,
not existing readers, buffered or played bytes or submitted remote work.
Keep the playback path private. Do not approve sensitive speech. Explicit
cancellation at the bridge is best effort.

Core does not expose the originating satellite/wake phrase on STT metadata or
an input-modality field on conversation requests. `source.py` checks the pinned
pipeline coroutine, native audio generator, registry and ESPHome connection.
The streaming path also relies on Core's current eager loader and memory cache
layout. Requalify these private contracts before changing Core. Offline tests
are not a substitute for exercising mute, abort, expiry, follow-up and both
slots with the intended firmware and HA build before use.
