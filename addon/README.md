# Speaker add-on

A small program for a TECHO5 speaker with live voice (`talk1`, tested against the server code of `dot-v1.0.119`). It answers a wake word you give it, and carries sound both ways between the speaker and **your own relay**.

**Where the sound goes:** to your relay, on your own network, only during a conversation somebody opened with the wake word or the speaker's button. The relay sends it to **OpenAI GPT-Live** on your API key. OpenAI bills you.

**What it can do:** the `talk` and `settings` capabilities. It passes on four operations (`talk.ready`, `talk.state`, `talk.flush`, `talk.end`) and refuses anything else from the relay. It opens no port, stores no sound, logs no words, and holds no OpenAI, Hermes or Home Assistant credential. It cannot control the house.

**Its three settings** come from `python -B -m voice_bridge.pair PARENT ADDRESS PORT` as `pair/client/speaker.json`:

| Setting | |
|---|---|
| Relay address and port | A literal private or tailnet IPv4 address |
| Relay certificate authority | Made for this one link; its key is discarded once both ends are signed |
| This speaker's identity | A secret. It opens this link and nothing else. Expires after 90 days |

Build with Go 1.27, standard library only: `CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -trimpath -ldflags='-s -w'`.

The framing between the add-on and the relay is private and may change; run matching versions. The device's API is TECHO5's, MIT licensed; this is an independent client of it.
