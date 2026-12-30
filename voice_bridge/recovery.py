"""Private instance ownership and offline operator CLI. No gateway or service imports."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import sys
import termios

from .state import TERMINAL_OUTCOMES, _resolve


ANCHOR = '.review'


def private_directory(root):
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.getuid() or os.getuid() != os.geteuid()):
        raise PermissionError('private state directory required')
    return info


@contextmanager
def instance(root):
    # Lock the directory inode, not a replaceable PID/lock file or SQLite descriptor.
    info = private_directory(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('voice bridge busy') from None
        if not (os.path.samestat(info, os.fstat(fd)) and os.path.samestat(info, private_directory(root))):
            raise PermissionError('state directory changed')
        yield info
    finally:
        os.close(fd)


def state_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise PermissionError('private state file required')
    return info


def _entry(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _ours(info, original):
    return (info is not None and stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and os.path.samestat(info, original))


def _remove_if_same(path, original):
    if _ours(_entry(path), original):
        path.unlink()


def check_socket(root, *, reclaim=False):
    """Under the instance lock, accept absence or a provably stale published pair."""
    path, anchor = root/'review.sock', root/ANCHOR
    info, proof = _entry(path), _entry(anchor)
    if info is None and proof is None:
        return
    if (info is None or proof is None or info.st_nlink != 2 or not _ours(info, proof)):
        raise PermissionError('unrecognized review endpoint')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            pass  # Any other error (including a full backlog) is ambiguous.
        else:
            raise PermissionError('live review endpoint')
    if not (_ours(_entry(path), info) and _ours(_entry(anchor), info)):
        raise PermissionError('review endpoint changed')
    if reclaim:
        _remove_if_same(path, info)
        _remove_if_same(anchor, info)


@contextmanager
def review_socket(root):
    # Pre-bind so asyncio can neither unlink an existing path before bind nor
    # remove a replacement on close. The second link pins our socket's inode.
    path, anchor = root/'review.sock', root/ANCHOR
    check_socket(root, reclaim=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(anchor))
        info = anchor.lstat()
        try:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError('invalid review socket')
            anchor.chmod(0o600, follow_symlinks=False)
            sock.listen()
            sock.setblocking(False)
            os.link(anchor, path, follow_symlinks=False)
            if not _ours(path.lstat(), info):
                raise PermissionError('review socket changed')
            yield sock
        finally:
            _remove_if_same(path, info)
            _remove_if_same(anchor, info)


def _owner_terminal():
    # No redirected stdin, background session, shared/readable tty or setuid operator.
    first = os.fstat(0)
    if (first.st_uid != os.getuid() or first.st_mode & 0o077
            or not all(os.isatty(fd) and os.path.samestat(os.fstat(fd), first) for fd in (0,1,2))
            or os.tcgetpgrp(0) != os.getpgrp()):
        raise PermissionError('private foreground owner terminal required')


def _pending(db):
    rows = db.execute('SELECT turn,started FROM inflight ORDER BY started,turn').fetchall()
    if any(not isinstance(turn, str) or not re.fullmatch('[a-f0-9]{32}', turn)
           or type(started) not in (int,float) or not math.isfinite(started) for turn,started in rows):
        raise ValueError('invalid admission')
    return rows


def offline(args):
    root = args.directory.absolute()
    with instance(root) as directory:
        check_socket(root)
        path = root/'state.db'
        original = state_file(path)
        mode = 'ro' if args.command == 'list' else 'rw'
        if mode == 'rw':
            _owner_terminal()
        with closing(sqlite3.connect(path.as_uri()+'?mode='+mode, uri=True, timeout=0)) as db:
            rows = _pending(db)
            if args.command == 'list':
                print(json.dumps([{'turn':t,'started':s} for t,s in rows]))
                return
            matches = [s for t,s in rows if t == args.turn]
            if len(matches) != 1:
                raise ValueError('not outstanding')
            termios.tcflush(0, termios.TCIFLUSH)
            confirmation = f'VERIFIED {args.turn} {args.outcome}'
            print('Confirm only after independently verifying this exact gateway outcome. '
                  'If running or uncertain, abort. All conversation mappings will be retired.\n'
                  f'Type {confirmation}: ', end='', flush=True)
            if sys.stdin.readline(128) != confirmation+'\n':
                raise PermissionError('confirmation required')
            _owner_terminal()
            if not (os.path.samestat(directory, private_directory(root))
                    and os.path.samestat(original, state_file(path))):
                raise PermissionError('state changed')
            check_socket(root)
            _resolve(db, args.turn, matches[0], args.outcome)
            print('Resolved one admission; no request sent.')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list').add_argument('directory', type=Path)
    resolve = commands.add_parser('resolve')
    resolve.add_argument('directory', type=Path)
    resolve.add_argument('turn')
    resolve.add_argument('outcome', choices=TERMINAL_OUTCOMES)
    try:
        offline(parser.parse_args())
    except (OSError, sqlite3.Error, ValueError):
        raise SystemExit('Recovery refused: check private owner terminal, offline state and exact turn.') from None


if __name__ == '__main__':
    main()