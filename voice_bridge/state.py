"""Opaque mappings only; the profile, not this service, owns chat history."""
import json
import os
import re
import secrets
import sqlite3
import time


TERMINAL_OUTCOMES = ('completed', 'failed', 'cancelled', 'not-submitted')


def _resolve(db, turn, started, outcome):
    """Offline only, after the owner confirmed this admission under the instance lock."""
    if outcome not in TERMINAL_OUTCOMES or not re.fullmatch('[a-f0-9]{32}', turn):
        raise ValueError('invalid resolution')
    with db:
        db.execute('BEGIN EXCLUSIVE')
        db.execute('''CREATE TABLE IF NOT EXISTS resolutions(
            turn TEXT PRIMARY KEY, started REAL NOT NULL, outcome TEXT NOT NULL,
            operator_uid INTEGER NOT NULL, resolved REAL NOT NULL)''')
        db.execute('INSERT INTO resolutions VALUES (?,?,?,?,?)',
                   (turn, started, outcome, os.getuid(), time.time()))
        # The original inflight schema has no channel or scope. Never resume a
        # possibly affected conversation. Keep all spent, usage and cost rows.
        db.execute('DELETE FROM mapping')
        if db.execute('DELETE FROM inflight WHERE turn=? AND started=?', (turn,started)).rowcount != 1:
            raise ValueError('admission changed')


def control(text):
    phrase = ' '.join(re.findall(r"[\w']+", text.casefold().replace('’', "'")))
    if phrase in {'goodbye', 'bye', "that's all", 'that is all', 'start over',
                  'new conversation', 'reset conversation', 'reset'}:
        return 'retire'
    if phrase == 'stop':
        return 'stop'
    return None


class Sessions:
    def __init__(self, path, idle=3600, clock=time.time):
        if type(idle) is not int or not 1 <= idle <= 86400:
            raise ValueError('invalid idle time')
        self.db = sqlite3.connect(path, timeout=1, isolation_level='IMMEDIATE')
        self.clock = clock
        self.idle = idle
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS mapping(scope TEXT PRIMARY KEY, name TEXT, active REAL);
        CREATE TABLE IF NOT EXISTS spent(scope TEXT, nonce TEXT, PRIMARY KEY(scope,nonce));
        CREATE TABLE IF NOT EXISTS usage(kind TEXT, units INTEGER, cost REAL);
        CREATE TABLE IF NOT EXISTS inflight(turn TEXT PRIMARY KEY, started REAL);
        CREATE TABLE IF NOT EXISTS costs(at REAL, seconds REAL);
        CREATE TABLE IF NOT EXISTS live(id INTEGER PRIMARY KEY, at REAL, seconds REAL, state TEXT,
                                        reason TEXT, first_audio_ms INTEGER, backlog_ms INTEGER);
        """)

    def close(self):
        self.db.close()

    def expire(self):
        now = self.clock()
        with self.db:
            self.db.execute('DELETE FROM mapping WHERE active>? OR active<=?', (now, now-self.idle))

    def peek(self, scope):
        self.expire()
        row = self.db.execute('SELECT name FROM mapping WHERE scope=?', (json.dumps(scope),)).fetchone()
        return row[0] if row else None

    def claim(self, scope, nonce):
        try:
            with self.db:
                self.db.execute('INSERT INTO spent VALUES (?,?)', (json.dumps(scope), nonce))
        except sqlite3.IntegrityError:
            raise ValueError('already submitted') from None

    def begin(self, scope, nonce):
        self.claim(scope, nonce)
        name = self.peek(scope) or 'voice-' + secrets.token_hex(24)
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO mapping VALUES (?,?,?)',
                            (json.dumps(scope), name, self.clock()))
        return name

    def retire(self, scope):
        with self.db:
            self.db.execute('DELETE FROM mapping WHERE scope=?', (json.dumps(scope),))

    def track(self, nonce):
        with self.db:
            self.db.execute('INSERT INTO inflight VALUES (?,?)', (nonce,self.clock()))

    def settle(self, nonce):
        with self.db:
            self.db.execute('DELETE FROM inflight WHERE turn=?', (nonce,))

    def outstanding(self):
        return self.db.execute('SELECT turn,started FROM inflight').fetchall()

    def reserve_audio(self, seconds, limit):
        # Count attempted network sends; neither timeout nor disconnect refunds a slot.
        now = self.clock()
        with self.db:
            self.db.execute('DELETE FROM costs WHERE at<=?',(now-3600,))
            count = self.db.execute('SELECT COUNT(*) FROM costs').fetchone()[0]
            if count >= limit:
                raise PermissionError('hourly speech cap')
            self.db.execute('INSERT INTO costs VALUES (?,?)',(now,seconds))

    def live_left(self, per_hour, per_day):
        """Paid live seconds left in the last 24 hours, or 0 when the hour's sessions are used up."""
        now = self.clock()
        used = self.db.execute('SELECT COALESCE(SUM(seconds),0) FROM live WHERE at>?', (now-86400,)).fetchone()[0]
        opened = self.db.execute('SELECT COUNT(*) FROM live WHERE at>?', (now-3600,)).fetchone()[0]
        return 0 if opened >= per_hour else max(0, per_day-used)

    def reserve_live(self, seconds, per_hour, per_day):
        """Book the longest a session may run before it opens. A crash leaves all of it counted."""
        allowed = min(seconds, self.live_left(per_hour, per_day))
        if allowed < 30:
            raise PermissionError('live voice limit')
        with self.db:
            row = self.db.execute('INSERT INTO live(at,seconds,state) VALUES (?,?,?)',
                                  (self.clock(), allowed, 'reserved'))
        return row.lastrowid, allowed

    def settle_live(self, row, seconds, confirmed, reason, first_audio_ms=None, backlog_ms=None):
        with self.db:
            self.db.execute('UPDATE live SET seconds=?,state=?,reason=?,first_audio_ms=?,backlog_ms=? WHERE id=?',
                            (seconds, 'confirmed' if confirmed else 'estimated', reason,
                             first_audio_ms, backlog_ms, row))

    def charge(self, kind, units, estimate):
        with self.db:
            self.db.execute('INSERT INTO usage VALUES (?,?,?)', (kind, units, estimate))
