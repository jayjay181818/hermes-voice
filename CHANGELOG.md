# Changelog

This fork keeps its own version line. Versions before 1.0.0-beta.1 are the original project's
([ericgla/hermes-agent-home-assistant-voice](https://github.com/ericgla/hermes-agent-home-assistant-voice)).
Every part (relay, speaker add-on, Home Assistant integration) carries the same version; run matching ones.

## [1.0.0-beta.1] - 2026-12-30

First release of the rework. **Experimental:** tested offline and against the speaker firmware's own add-on
server, not yet with a real speaker, a paid GPT-Live session or a live Hermes gateway.

### Added

- **Live voice.** A TECHO5 speaker add-on (`addon/`), a private relay (`voice_bridge/`) and GPT-Live 1.2 with the
  Cedar voice. Hermes does the thinking. It can be talked over.
- **Any wake word the speaker has**, including one of your own. It is chosen on the speaker's setup page, not in code.
- **Voice window.** Live voice stays shut until the owner signs a time-limited window. The usual length, the longest
  allowed and the daily paid minutes are settings (`python -m voice_bridge.choice`).
- **Limits on paid time.** Booked before a session opens; closed on silence, stop, mute, goodbye, faults and long waits.
- **Realtime 2.1 Mini** as a second engine, chosen by hand, for answers read word for word.
- **Gateway guard** (`guard/`) for Hermes Agent v1.1.2: a separate voice route in which every tool is denied.
- Offline recovery for a request whose outcome is unknown. It is never sent twice.

### Changed

- The Home Assistant integration no longer talks to Hermes directly. It uses the paired relay over mutual TLS.
- Each part is private by default: no public listener, no Hermes or OpenAI credential on the speaker or in Home Assistant.

### Removed

- Streaming replies, delayed announcements, health sensors and the ask action.

The original project's test workflows are still in the tree but switched off here. Its `tests/` cover the old design.

### Known limits

- No tools by voice: no web search, calendar or home control through Hermes.
- A wake word does not identify anybody. While a window is open, anyone near the speaker can use it.
- GPT-Live may rephrase Hermes' answers.
- Noise and echo handling have only been simulated.

[1.0.0-beta.1]: ../../releases/tag/v1.0.0-beta.1
