"""Opens or closes the voice window without a passphrase, for the owner's assistant on this host.

Its key is separate from the owner's and the relay accepts it for windows only. Use it when the
owner has asked for a window in a signed-in chat.
"""
import json
from pathlib import Path
import re
import sys
import time

from cryptography.hazmat.primitives.serialization import load_ssh_private_key

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review


def main():
    sock, identity, scope, word = sys.argv[1:]
    if word == 'close':
        review.close_window(sock)
        return
    if not re.fullmatch('[1-9][0-9]{0,2}', word):
        raise SystemExit('minutes, or close')
    for path in (Path(identity), Path(identity).parent):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != Path.home().stat().st_uid or info.st_mode & 0o077:
            raise SystemExit('private path required')
    key, seconds = load_ssh_private_key(Path(identity).read_bytes(), None), int(word) * 60

    def answer(wire):
        item = json.loads(wire or b'{}') if wire.startswith(b'{') else {}
        if (item.get('purpose') != 'speaker-window-v1' or item.get('scope') != scope
                or item.get('seconds') != seconds or not 0 < item.get('expires', 0) - time.time() <= 61):
            return None
        return review.base64.b64encode(key.sign(wire)) + b'\n'
    if review.exchange(sock, b'window %d\n' % seconds, answer) != b'open\n':
        raise SystemExit('NOT confirmed open.')
    print('Voice window open for', word, 'minutes.')


if __name__ == '__main__':
    main()
