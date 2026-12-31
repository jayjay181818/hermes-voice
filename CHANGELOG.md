# Changelog

This fork keeps its own version line. Versions before 1.0.0-beta.1 are the original project's
([ericgla/hermes-agent-home-assistant-voice](https://github.com/ericgla/hermes-agent-home-assistant-voice)).
Every part (relay, speaker add-on, Home Assistant integration) carries the same version; run matching ones.

## [Unreleased]

### Added

- **Tools by voice.** Lookups and lights run at once; every other call waits for one approval.
- **Approval by voice.** It can be said aloud or tapped in the owner's private Telegram chat, whichever comes first.
  A voice is not checked: anybody near the speaker can approve. It takes "I approve" or "approved"; after a yes alone the speaker says so. Silence is a no.
  Signs in a command are read out by name. What has a word such as key, code or PIN in it, types into a form, or could mislead when read out, is left to the chat.
- An optional second key (`state/desk.pub`, `operator/desk.py`) that can open a voice window and nothing else.
- It says once that it is still working when an answer takes longer than 14 seconds.

### Fixed

- **Speech at wake-up (experimental):** try to catch requests spoken over the wake sound and quieter speech after it. The extra check starts a session only; spoken approval still requires the separate, stricter check. Noise can trigger a paid session. A timeout reports counts and levels, not audio or words. Tested with synthetic input, not verified in a real room.
- **Gateway guard:** with a memory provider and an MCP server configured, the guard refused every voice request.

### Security

- Invisible characters are written out in an approval question. Body-temperature sensors are no longer a free lookup.

### Changed

- A conversation waits up to 130 seconds for Hermes, not 45, so there is time to approve something.

- The default voice is Marin instead of Cedar, on both engines.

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
