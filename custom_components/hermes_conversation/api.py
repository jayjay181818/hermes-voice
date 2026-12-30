"""Single-use requests to the private turn bridge. No retries, proxy or trust store."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import ssl

import aiohttp

TAILNET = IPv4Network("100.64.0.0/10")
MAX_AUDIO = 30 * 24000 * 2
MAX_JSON = 8192
TURN_TIMEOUT = 225


@dataclass(frozen=True, slots=True, repr=False)
class Reply:
    pcm: bytes = b""
    question: bool = False
    text: str = ""


def endpoint(host: str, port: int) -> str:
    if not isinstance(host, str) or IPv4Address(host) not in TAILNET:
        raise ValueError
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    return f"https://{host}:{port}/turn/"


def client_tls(directory: str) -> ssl.SSLContext:
    """Load a dedicated, owner-only bundle off the event loop."""
    root = Path(directory)
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise ValueError
    ca, cert, key = (root / f for f in ("ca.pem", "client.pem", "client.key"))
    for path in (root, ca, cert, key):
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077 or path.is_symlink():
            raise ValueError
        if path != root and (not path.is_file() or info.st_nlink != 1):
            raise ValueError
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cafile=ca)
    context.load_cert_chain(cert, key, password=lambda: b"")
    return context


def _single_field(pairs):
    if len(pairs) != 1:
        raise ValueError
    return dict(pairs)


def decode(kind: str, mime: str, flags: list[str], body: bytes) -> Reply | None:
    """Reject cross-modality responses, including text returned for speech."""
    if kind == "pcm" and mime == "application/octet-stream":
        if flags not in (["0"], ["1"]) or not 0 < len(body) <= MAX_AUDIO or len(body) % 2:
            raise ValueError
        return Reply(pcm=body, question=flags == ["1"])
    if mime != "application/json" or flags or len(body) > MAX_JSON:
        raise ValueError
    obj = json.loads(body.decode("utf-8"), object_pairs_hook=_single_field)
    if obj in ({"action": "stop"}, {"action": "retire"}):
        return None
    if kind == "typed" and isinstance(obj, dict) and obj.keys() == {"text"}:
        text = obj["text"]
        if isinstance(text, str) and text.strip() and len(text) <= 600:
            text.encode("utf-8")
            return Reply(text=text)
    raise ValueError


class Bridge:
    def __init__(self, host: str, port: int, tls: ssl.SSLContext) -> None:
        self._base = endpoint(host, port)
        self._tls = tls

    async def send(
        self, nonce: str, kind: str, body: bytes, permitted: Callable[[], bool]
    ) -> Reply | None:
        if not re.fullmatch("[a-f0-9]{32}", nonce) or not permitted():
            raise ValueError
        if kind == "typed":
            mime = "text/plain"
            if len(body) > 8000 or not 1 <= len(body.decode().strip()) <= 2000:
                raise ValueError
        elif kind == "pcm" and 3200 <= len(body) <= 960000 and not len(body) % 2 and any(body):
            mime = "application/octet-stream"
        elif kind == "stop" and not body:
            mime = "application/octet-stream"
        else:
            raise ValueError

        async def check(*_args) -> None:
            # The TLS handshake can outlive the satellite's permission to send.
            if not permitted():
                raise ValueError

        trace = aiohttp.TraceConfig()
        trace.on_request_headers_sent.append(check)
        trace.on_request_chunk_sent.append(check)
        timeout = 3 if kind == "stop" else TURN_TIMEOUT
        async with (
            asyncio.timeout(timeout),
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._tls, force_close=True),
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                trace_configs=[trace],
                timeout=aiohttp.ClientTimeout(total=timeout, connect=5),
            ) as client,
            client.post(
                self._base + kind,
                headers={"X-Turn": nonce, "Content-Type": mime, "Accept-Encoding": "identity"},
                data=body,
                allow_redirects=False,
            ) as response,
        ):
            headers = response.headers
            if (response.status != 200 or "Content-Encoding" in headers
                    or len(headers.getall("Content-Type", [])) != 1):
                raise ValueError
            if kind == "stop":
                return None
            mime = response.content_type
            limit = MAX_AUDIO if kind == "pcm" and mime == "application/octet-stream" else MAX_JSON
            if (response.content_length or 0) > limit:
                raise ValueError
            data = bytearray()
            async for part in response.content.iter_chunked(16384):
                if len(data) + len(part) > limit or not permitted():
                    raise ValueError
                data.extend(part)
            return decode(kind, mime, headers.getall("X-Question", []), bytes(data))

    async def stop(self, nonce: str) -> None:
        try:
            await self.send(nonce, "stop", b"", lambda: True)
        except Exception:
            # Local revocation never waits for, or depends on, remote success.
            pass
