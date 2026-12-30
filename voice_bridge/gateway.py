"""No personal API key crosses the host boundary. Requires the guarded route."""
import asyncio
import re
import unicodedata

# Markdown that TTS engines would read aloud literally.
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
# A leading '>' may mean greater than, even before prose or a unit.
# Leave it visible to the reviewer; never guess whether it is a quote.
_MD_SYMBOLS = re.compile(r"(^#{1,6}[ \t]+|`+)", re.MULTILINE)
_EMPHASIS = re.compile(
    r"(?<![\w*\\])(?P<mark>\*\*|__|\*|_)(?![\s*_])(?P<words>[^\n*_]+?)"
    r"(?<!\s)(?P=mark)(?![\w*])"
)
# Likewise, '-' and '*' can be arithmetic operators across a line break.
_BULLET = re.compile(r"^[ \t]*•[ \t]+", re.MULTILINE)


def _speakable(text: str) -> str:
    """Strip markdown so it is not spoken literally."""
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_SYMBOLS.sub("", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


def spoken_text(text: str) -> str:
    """Clean common prose formatting before consent, not after signing.

    Preserve numeric prefixes, spaced minus signs and infix operators.
    Do not strip underscores inside identifiers or parse arbitrary code.
    """
    text = ''.join(' ' if unicodedata.category(c) == 'Zs' else c for c in text)  # '21\u00a0degrees'
    text = _EMPHASIS.sub(r"\g<words>", text)
    return _BULLET.sub("", text).strip()


# Obvious private details that a spoken answer must not carry. A net for the plain cases, not a
# judgement of what is personal: the owner accepted the rest with the window's terms.
_PRIVATE = re.compile(
    r"(?<![\d.])(?!(?:19|20)\d\d[ -])(?:\d[ -]?){6,}|(?:\+|\b0)\d(?:[ .-]?\d){7,}"
    r"|(?-i:\b\d{1,4}[A-Za-z]? (?:[A-Z][a-z]+ ){1,3}(?:Street|St|Road|Rd|Avenue|Ave|Lane|Drive|Close|Way|Court|"
    r"Gardens|Crescent|Place|Terrace|Grove|Square)\b)|[\w.+-]+@[\w-]+\.\w|https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b|\b(?=\w*\d)(?=\w*[A-Za-z])[\w-]{16,}\b"
    r"|\b(?:password|passcode|passphrase|pin (?:is|code|number)|api key|access token|secret key|sort code|"
    r"account number|card number|national insurance|recovery (?:code|phrase)|security code)\b", re.I)


def private(text):
    return _PRIVATE.search(unicodedata.normalize('NFKC', text)) is not None


class Unpublishable(ValueError):
    """A guarded, completed text reply failed only the local delivery policy."""


class TooLong(Unpublishable):
    """Only its length is in the way."""


def valid_utterance(value):
    # Mirror guard._utterance before owner review and before booking work.
    # The gateway independently validates the submitted bytes.
    if (type(value) is not str or not 0 < len(value) <= 2000 or not value.strip()
            or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for c in value)):
        return False
    text = unicodedata.normalize('NFKC', value).strip()
    return not (text.startswith(('/', '!', '\\', '∕', '⁄', '@', '$', '>'))
                or re.search(r'(?:^|\s)(?:MEDIA:|data:|file:|@file:|@folder:)', text, re.I))


class Gateway:
    def __init__(self, http, key):
        if not key:
            raise ValueError('missing gateway key')
        self.http = http
        self.headers = {'Authorization': 'Bearer '+key}

    async def ready(self):
        async with asyncio.timeout(3), self.http.get(
                'http://127.0.0.1:8642/v1/capabilities',
                allow_redirects=False, headers=self.headers) as response:
            if response.status != 200:
                return False
            data = await response.json()
            flags = data.get('features', {})
            return (data.get('platform') == 'hermes-agent'
                    and data.get('auth', {}).get('required') is True
                    and flags.get('responses_api') is True
                    and flags.get('voice_guard_v1') is True)

    async def ask(self, name, nonce, text, limit=600):
        if (not re.fullmatch('voice-[a-f0-9]{48}', name)
                or not re.fullmatch('[a-f0-9]{32}', nonce)
                or not valid_utterance(text)):
            raise ValueError('wrong scope')
        async with asyncio.timeout(150), self.http.post(
            'http://127.0.0.1:8642/v1/voice/responses',
            json={'input':text, 'conversation':name}, allow_redirects=False,
            headers={**self.headers,'Idempotency-Key':'speaker-'+nonce},
        ) as response:
            if (response.status != 200 or response.headers.get('X-Voice-Guard') != '1'
                    or response.headers.getall('X-Voice-Guard', []) != ['1']):
                raise ValueError('voice guard unavailable')
            payload = await response.json()
        if payload.get('object') != 'response':
            raise ValueError('not a guarded response')
        return answer(payload, limit)


def answer(payload, limit=600):
    if payload.get('status') != 'completed' or payload.get('error'):
        raise ValueError('unfinished turn')
    items = payload.get('output', [])
    if len(items) != 1 or not isinstance(items[0],dict):
        raise ValueError('ambiguous answer')
    item = items[0]
    parts = item.get('content', [])
    if (item.get('type') != 'message' or item.get('role') != 'assistant'
            or item.get('status','completed') != 'completed' or len(parts) != 1
            or parts[0].get('type') != 'output_text'):
        raise ValueError('not an ordinary text response')
    raw = parts[0].get('text')
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('missing answer')
    if re.search(r'(?i)media:|data:|\x00', raw):
        raise Unpublishable('not speakable')
    if len(raw)>4096 or len(text := _speakable(raw))>limit:
        raise TooLong('too long')
    if not text:
        raise Unpublishable('not speakable')
    return text
