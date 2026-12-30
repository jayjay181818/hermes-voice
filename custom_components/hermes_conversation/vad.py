"""A bounded 16 kHz PCM gate, also providing endpointing for Dot follow-ups."""

from collections import deque
from collections.abc import AsyncIterable, Callable

FRAME = 320  # 10 ms, mono int16
FRAME_MS = 10
MAX_FRAMES = 3000
WARMUP_FRAMES = 77
START_RESERVE_MS = 500
EOF_QUIET_FRAMES = 20


def _prime(detector):
    # Prime a fresh detector, never with samples from a previous utterance.
    silence = bytes(FRAME)
    for _ in range(WARMUP_FRAMES):
        detector.Process10ms(silence)


def check_detector(factory):
    """Probe a disposable detector, not one that will process a real turn."""
    detector = factory()
    _prime(detector)
    # Check the first frame capture relies on, not just the last frame.
    for _ in range(100 - WARMUP_FRAMES):
        score = detector.Process10ms(bytes(FRAME))
        if type(score) not in (float, int) or not 0 <= score <= 1:
            raise ValueError("Detector did not return a probability after warmup")


async def capture(
    stream: AsyncIterable[bytes], detector, *, window: int = 15,
    on_start: Callable[[int], None] | None = None,
    listen_ms: float | None = None,
) -> bytes | None:
    """Require timely sustained voice and a positive quiet endpoint.

    Retain 700 ms of onset history. Count even discarded history against
    the wake-relative listening limit, not against the 30 s payload cap.
    Never truncate an overlong utterance into a different command.
    """
    if type(window) is not int or not 1 <= window <= 30:
        raise ValueError("Invalid speech window")
    onset_ms = window * 1000 - START_RESERVE_MS
    # microVAD 1.0.1 needs 74 feature steps plus its 30 ms frontend window.
    # Prime with silence, not a previous utterance: a short "stop" can end
    # before a cold detector would ever return its first probability.
    _prime(detector)
    history = deque(maxlen=70)
    votes = deque(maxlen=20)
    pending = b""
    audio = bytearray()
    quiet = frames = 0
    async for chunk in stream:
        if not chunk or len(chunk) > FRAME * MAX_FRAMES:
            return None
        data = pending + chunk
        end = len(data) - len(data) % FRAME
        pending = data[end:]
        for pos in range(0, end, FRAME):
            frame = bytes(data[pos : pos + FRAME])
            frames += 1
            elapsed_ms = frames * FRAME_MS
            if ((not audio and elapsed_ms >= onset_ms)
                    or (listen_ms is not None and elapsed_ms >= listen_ms)
                    or len(audio) >= FRAME * MAX_FRAMES):
                return None
            score = detector.Process10ms(frame)
            if type(score) not in (float, int) or not 0 <= score <= 1:
                return None
            voiced = 0.5 < score <= 1.0 and any(frame)
            if not audio:
                history.append(frame)
                votes.append(voiced)
                if sum(votes) >= 12:
                    # Signal while consuming this chunk, not after EOF. The Dot
                    # only extends its short follow-up timer on this event.
                    if on_start is not None:
                        on_start(elapsed_ms - FRAME_MS)
                    audio.extend(b"".join(history))
                continue
            audio.extend(frame)
            quiet = quiet + 1 if score <= 0.5 else 0
            if quiet >= 70:
                return bytes(audio)
    # Firmware can queue End before Stop. EOF alone is not an endpoint.
    if quiet < EOF_QUIET_FRAMES or len(pending) % 2 or any(pending):
        return None
    if pending:
        # Only digital silence may be padded; never count it toward quiet.
        if (len(audio) >= FRAME * MAX_FRAMES
                or (listen_ms is not None and (frames + 1) * FRAME_MS >= listen_ms)):
            return None
        audio.extend(pending.ljust(FRAME, b"\x00"))
    return bytes(audio)
