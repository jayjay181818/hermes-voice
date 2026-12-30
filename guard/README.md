# Default gateway voice guard — offline candidate only

Target: Hermes Agent **v1.1.2**, commit `d8778557d325ba4ad5c7da02ec9717c7e7b72e66`.
No installer, listener, replacement profile, hot patch or restart. `voice_guard.py` is
a template, not a usable plugin. Do not copy it into a running service.

## Build and rehearse

Use an existing trusted Python (tested with 3.13), Git, the local source checkout
and a verified, non-sensitive scratch directory **outside both repositories**.
Run from this project root, with `CORE` and `SCRATCH` set to those absolute paths.
Use a fresh output name. No dependency resolution or network access is needed.

```sh
env -i PATH=/usr/bin:/bin HOME="$SCRATCH" TMPDIR="$SCRATCH" "$(command -v python3.13)" -ISB checks/test_guard.py -v
env -i PATH=/usr/bin:/bin HOME="$SCRATCH" TMPDIR="$SCRATCH" "$(command -v python3.13)" -ISB checks/test_guard_overlay.py "$CORE" "$SCRATCH"
env -i PATH=/usr/bin:/bin HOME="$SCRATCH" TMPDIR="$SCRATCH" "$(command -v python3.13)" -ISB guard/build.py "$CORE" "$SCRATCH/candidate"
```

The second suite runs only as the explicit standalone command, **not** via test
discovery. It executes selected reviewed, hash-locked function definitions with
synthetic dependencies, not the target application or its bootstrap. Only the clean
pinned Git blob supplies the unmodified TurnRunner history reader. A temporary
SQLite transcript fixture is closed and reopened; authority, binding, scheduling,
HTTP, provider and tool backends are stand-ins. The bridge ordering check is static.
The test applies and reverses the patches **only on disposable verified copies** and
compares every byte and path. `build.py` itself only emits `forward.patch`,
`reverse.patch` and `manifest.json` (pre/post and patch SHA-256); no apply mode.
It requires the pinned HEAD, eight clean file images matching both the Git blobs
and their SHA-256 pins, and an absent new module. It never exports a tree or a
working diff. Neither `gateway/run_turn_runner.py` nor
`agent/agent_runtime_helpers.py` is a patch target. Unrelated changes are not
validated, replaced or included. Never execute a modified checkout to test it.

## Wire and enforcement

* Before **every** transcription/submission, require an authenticated, direct
  loopback `GET /v1/capabilities` with redirects disabled. Only HTTP 200, platform
  `hermes-agent`, `auth.required`, `features.responses_api` and
  `features.voice_guard_v1` all literal JSON `true` (for the three booleans)
  permit proceeding. Timeout, malformed/absent fields, or anything else: stop
  **before STT**. No inference or tool probe. This checks the registered route,
  loaded hook linkage and on-disk patch images, default profile, enabled normal
  bearer auth, available non-draining canonical authority and persistence including
  disk-backed Responses storage. It does not predict model/provider availability.
* The distinct `POST /v1/voice/responses` repeats checks and uses normal Responses
  authentication, drain/concurrency limits, durable request binding and observation.
  No fallback to a normal endpoint or legacy executor. Direct numeric loopback
  socket and matching Host with port; no profile prefix, query, Origin, forwarding,
  session or custom headers. Send exactly `application/json` UTF-8 with Content-Length
  (up to 32 KiB), `Idempotency-Key: speaker-<32 lowercase hex>` and exactly
  `input` (nonblank single-line text, at most 2000 characters) and `conversation`
  (`voice-<48 lowercase hex>`). Duplicate keys, command prefixes, control characters,
  media directives, streaming, history, runtime and tool overrides are refused.
  Success: completed nonstream Responses envelope, only the final assistant message,
  `X-Voice-Guard: 1`, no-store. Never treat a failure or lost reply as proof of no
  execution. Reconcile outstanding work; do not retry under a new identity.
* The voice namespace separates durable idempotency from stock Responses, even for
  identical wire bodies and nonces. No ordinary conversation pointer, previous
  response chain, declared session key or response snapshot is used. The canonical
  owner is `voice-v1-<48 hex>` and the generated DM route must be
  `agent:main:api_server:dm:<owner>`. `history_from_session=True` persists `history`
  as null, selecting session history rather than an empty request transcript.
  Foreign owners, existing unmarked rows, wrong physical tips, cache mismatches and
  unmarked admissions targeting the namespace fail closed. A crashed first bind
  without a committed marker can strand a conversation; reconcile, don't adopt it.
* A server-only durable setting binds that owner and is checked at admission and
  recovery. Stock v1.1.2 rejects the extra setting. Both fresh and reused agents
  must match the execution context; a sticky agent stamp and stable route cover
  worker threads and physical session rotations. The guard suppresses tool schemas
  and background review, but **execution** is independently denied before Relay
  and at `_dispatch_authorized_once`, including concurrent order-gate handling.
  The existing shared scope refusal hook also denies nested registry/inline calls
  in the voice context. Provider assembly rejects tool-bearing requests and
  unsupported modes instead of selecting a different model. No tool exceptions,
  approval bypass or text-based unlock. Input and publication consent remain
  separate bridge responsibilities, never exact-action tool approvals.

## Boundaries and later cutover (not authorized by a build)

This is not a sandbox against an operator, a compromised host, other clients with
the full API bearer, malicious in-process code, alternate transports or external
provider behavior. The normal profile model, personality and memory paths remain;
shared automatic memory, hooks, logging and retention can have effects outside
Hermes tool calls. The transcript and durable replay data are not ephemeral.
Protect the bearer, prevent proxying the route, and audit those paths separately.
Authentication does not identify the person speaking. File/link checks detect mixed
installs, not adversarial runtime mutation. A partial install can also disrupt
ordinary calls: deploy or restore **all** files together, never while serving.

Before separate owner-approved cutover: review the exact manifest and diff, the
actual unpatched local runner/transport modifications and any plugins. Rehearse a
complete isolated gateway with fake provider, real HTTP auth and persistence,
restart/replay, compression, blocked tool and ordinary-tool controls. Verify the
bridge fails before STT on stock, errors and partial images. With intake disabled,
drain and reconcile queued, started and unknown work, preserve a verified private
backup of code and state, confirm preimages, deploy the reviewed set atomically
and perform a coordinated cold restart outside the active gateway. Verify loaded
images, readiness and canaries before enabling intake. For rollback disable intake,
drain/reconcile first, verify postimages, use the reviewed inverse or verified code
backup, cold restart, and require stock readiness to be absent/false. Do not
remove markers to force recovery. The inverse restores code, not stored sessions,
provider effects, memory, or in-flight work. Re-pin and requalify on any upgrade.
