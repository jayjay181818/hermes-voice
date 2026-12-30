"""Offline fixtures only: no TLS, credentials, network clients or TCP listeners."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from voice_bridge import server
from voice_bridge.recovery import ANCHOR
from voice_bridge.state import Sessions
from voice_bridge.turn import Turns


A, B = 'a'*32, 'b'*32
SCOPE = ('fixture', 'private', 'speaker')
SOURCE = Path(__file__).resolve().parents[1]
BOOT = 'import sys, os; sys.path.insert(0,sys.argv.pop(1)); os.umask(0o077)\n'
CHILD = BOOT + '''
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from voice_bridge import server
from voice_bridge.turn import Turns

async def service(root):
    with server.service_state(root) as db:
        mode = sys.argv[2] if len(sys.argv) > 2 else None
        admitted = asyncio.Event()
        async def lose(*args):
            if mode == 'hung':
                admitted.set()
                await asyncio.Event().wait()
            raise TimeoutError()
        async def handle(reader, writer):
            writer.write(b'.')
            await reader.read(1)
            writer.close()
        consent = SimpleNamespace(ask=AsyncMock(return_value=True), handle=handle)
        backend = SimpleNamespace(ready=AsyncMock(return_value=True), ask=lose)
        turns = Turns(('test','room','device'),db,None,backend,consent)
        runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())
        async def started():
            if mode == 'hung':
                asyncio.create_task(turns.handle('a'*32,typed='synthetic question'))
                await admitted.wait()
            elif mode == 'unknown':
                try:
                    await turns.handle('a'*32,typed='synthetic question')
                except TimeoutError:
                    pass
                assert turns.uncertain and db.outstanding()
            print('ready',flush=True)
        await server.serve_turns(root,turns,runner,started)
        runner.cleanup.assert_awaited_once()

try:
    asyncio.run(server.supervise(Path(sys.argv[1]),service))
except PermissionError:
    raise SystemExit('unsafe endpoint') from None
'''
CLI = BOOT + '''
import fcntl, runpy, termios
if os.isatty(0):
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
runpy.run_module('voice_bridge.recovery',run_name='__main__')
'''


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sock = self.root/'review.sock'
        self.path = self.root/'state.db'
        self.env = dict(PATH='/usr/bin:/bin', HOME=tmp.name, TMPDIR=tmp.name)

    def spawn(self, code, *args, tty=None):
        proc = subprocess.Popen([sys.executable,'-IB','-c',code,SOURCE,*args],
            cwd=self.root, env=self.env, start_new_session=True,
            stdin=tty if tty is not None else subprocess.DEVNULL,
            stdout=tty if tty is not None else subprocess.PIPE,
            stderr=tty if tty is not None else subprocess.STDOUT)
        def finish():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
        self.addCleanup(finish)
        return proc

    def start(self, *args):
        proc = self.spawn(CHILD,self.root,*args)
        self.assertTrue(select.select([proc.stdout],[],[],5)[0])
        line = proc.stdout.readline()
        if line != b'ready\n':
            self.fail(line + proc.communicate(timeout=5)[0])
        self.assertEqual(stat.S_IMODE(self.sock.lstat().st_mode),0o600)
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(2)
            peer.connect(str(self.sock))
            self.assertEqual(peer.recv(1),b'.')
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(peer.recv(1),b'')
        return proc

    def stop(self, proc, sig=signal.SIGTERM):
        proc.send_signal(sig)
        output = proc.communicate(timeout=6)[0]
        self.assertEqual(proc.returncode,-sig if sig == signal.SIGKILL else 0,output)

    def invoke(self, *args, ok=False, code=CLI):
        proc = self.spawn(code,*args)
        out = proc.communicate(timeout=5)[0]
        self.assertEqual(proc.returncode == 0,ok,out)
        self.assertNotIn(b'Traceback',out)
        return out

    def resolve(self, turn=A, outcome='completed', *, answer=None, ok=False, mode=0o600):
        master, slave = pty.openpty()
        try:
            os.fchmod(slave,mode)
            proc = self.spawn(CLI,'resolve',self.root,turn,outcome,tty=slave)
            confirmation = answer if answer is not None else f'VERIFIED {turn} {outcome}'
            out = b''
            deadline = time.monotonic()+5
            while proc.poll() is None and time.monotonic() < deadline:
                if select.select([master],[],[],0.05)[0]:
                    out += os.read(master,4096)
                    if confirmation is not None and b'Type VERIFIED ' in out:
                        os.write(master,(confirmation+'\n').encode())
                        confirmation = None
            status = proc.wait(timeout=1)
            if select.select([master],[],[],0)[0]:
                out += os.read(master,4096)
            self.assertEqual(status == 0,ok,out)
            self.assertNotIn(b'Traceback',out)
            if ok:
                self.assertIn(b'Resolved one admission',out)
            return out
        finally:
            os.close(slave)
            os.close(master)

    def seed(self):
        with closing(Sessions(self.path,clock=lambda:100.0)) as db:
            for turn, scope in [(A,SCOPE),(B,(*SCOPE,'typed'))]:
                db.claim(SCOPE,'request:'+turn)
                db.begin(scope,turn)
                db.track(turn)
        self.path.chmod(0o600)

    def test_restart_after_each_signal(self):
        for sig in (signal.SIGTERM,signal.SIGINT,signal.SIGKILL):
            self.stop(self.start(),sig)
            self.assertEqual(self.sock.exists(),sig == signal.SIGKILL)
            self.stop(self.start())
            self.assertFalse(self.sock.exists())

    def test_lock_even_without_socket_and_replacement_cleanup(self):
        proc = self.start('unknown')
        self.sock.unlink()
        self.assertIn(b'busy',self.invoke(self.root,code=CHILD))
        self.assertIn(b'busy',self.resolve())
        self.assertIn(b'busy',self.invoke('list',self.root))
        with socket.socket(socket.AF_UNIX) as other:
            other.bind(str(self.sock))
            other.listen()
            inode = self.sock.stat().st_ino
            self.stop(proc,signal.SIGINT)
            self.assertEqual(self.sock.stat().st_ino,inode)
        self.invoke('list',self.root)  # replacement still belongs to the fixture
        self.sock.unlink()
        self.assertEqual(json.loads(self.invoke('list',self.root,ok=True))[0]['turn'],A)

    def test_live_and_foreign_sockets_refused(self):
        self.seed()
        with socket.socket(socket.AF_UNIX) as other:
            other.bind(str(self.sock))
            self.sock.chmod(0o600)
            inode = self.sock.stat().st_ino
            other.listen()
            self.resolve()
            self.assertEqual(self.sock.stat().st_ino,inode)
        with closing(Sessions(self.path)) as db:
            self.assertEqual(len(db.outstanding()),2)
            db.settle(A)
            db.settle(B)
        # Even an unlistened endpoint belonging to an unrelated service is not ours.
        self.invoke(self.root,code=CHILD)
        self.assertEqual(self.sock.stat().st_ino,inode)
        self.sock.unlink()
        with socket.socket(socket.AF_UNIX) as live:
            live.bind(str(self.sock))
            live.listen()
            self.sock.chmod(0o600)
            os.link(self.sock,self.root/ANCHOR)
            self.invoke(self.root,code=CHILD)
            self.assertTrue(self.sock.is_socket())
            self.assertTrue((self.root/ANCHOR).samefile(self.sock))

    def test_signal_with_open_reviewer_and_stalled_submission(self):
        proc = self.start('hung')
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(2)
            peer.connect(str(self.sock))
            self.assertEqual(peer.recv(1),b'.')
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(peer.recv(1),b'')
            self.assertIn(b'busy',self.resolve())  # job drain still owns state
            output = proc.communicate(timeout=6)[0]
            self.assertEqual(proc.returncode,0,output)
            self.assertNotIn(b'Traceback',output)
        self.assertFalse(self.sock.exists())
        self.assertIn(b'unresolved',self.invoke(self.root,code=CHILD))
        self.assertEqual(json.loads(self.invoke('list',self.root,ok=True))[0]['turn'],A)

    def test_non_socket_and_symlink_survive(self):
        self.sock.write_bytes(b'fixture')
        self.invoke(self.root,code=CHILD)
        self.assertEqual(self.sock.read_bytes(),b'fixture')
        self.sock.rename(self.root/'other')
        self.sock.symlink_to('other')
        self.invoke(self.root,code=CHILD)
        self.assertTrue(self.sock.is_symlink())

    def test_unknown_blocks_restart_then_verified_terminal_releases(self):
        proc = self.start('unknown')
        self.stop(proc,signal.SIGKILL)
        for _ in range(2):
            self.assertIn(b'unresolved',self.invoke(self.root,code=CHILD))
        rows = json.loads(self.invoke('list',self.root,ok=True))
        self.assertEqual([r['turn'] for r in rows],[A])
        self.resolve(outcome='not-submitted',ok=True)
        self.stop(self.start())
        with closing(Sessions(self.path)) as db:
            self.assertEqual(db.outstanding(),[])
            with self.assertRaises(ValueError):
                db.claim(('test','room','device'),'request:'+A)

    def test_exactly_one_audit_and_no_mapping_or_replay(self):
        self.seed()
        self.resolve(ok=True)
        self.resolve()  # cannot resolve the same ID twice
        self.assertEqual(json.loads(self.invoke('list',self.root,ok=True)),[{'turn':B,'started':100.0}])
        self.assertIn(b'unresolved',self.invoke(self.root,code=CHILD))
        with closing(Sessions(self.path,clock=lambda:101)) as db:
            self.assertIsNone(db.peek(SCOPE))
            self.assertIsNone(db.peek((*SCOPE,'typed')))
            self.assertEqual(db.db.execute('SELECT count(*) FROM spent').fetchone(),(4,))
            with self.assertRaises(ValueError):
                db.begin(SCOPE,A)
            row, = db.db.execute('SELECT * FROM resolutions')
            self.assertEqual(row,(A,100.0,'completed',os.getuid(),row[-1]))
            self.assertGreater(row[-1],100.0)
        self.resolve(B,'failed',ok=True)
        self.stop(self.start())

    def test_refusals_do_not_change_database(self):
        self.seed()
        before = self.path.read_bytes()
        self.invoke('resolve',self.root,A,'completed')
        self.resolve(mode=0o620)
        self.resolve('c'*32)
        self.resolve(A[:10])
        self.resolve(outcome='running')
        self.resolve(outcome='unknown')
        self.resolve(answer='yes')
        self.resolve(answer=f'VERIFIED {B} completed')
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(json.loads(self.invoke('list',self.root,ok=True)),
                         [{'turn':turn,'started':100.0} for turn in (A,B)])

    def test_missing_or_unsafe_state(self):
        self.resolve()
        self.invoke('list',self.root)
        self.assertFalse(self.path.exists())
        self.seed()
        self.path.chmod(0o644)
        self.resolve()
        self.path.chmod(0o600)
        self.root.chmod(0o755)
        self.resolve()
        self.root.chmod(0o700)
        self.path.rename(self.root/'other')
        self.path.symlink_to('other')
        self.resolve()
        self.invoke('list',self.root)

    def test_rollback_on_final_delete_failure(self):
        self.seed()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fail BEFORE DELETE ON inflight BEGIN SELECT RAISE(ABORT,'fixture'); END")
        self.resolve()
        with closing(sqlite3.connect(self.path)) as db:
            for table in ('mapping','inflight'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone(),(2,))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='resolutions'").fetchone())

    def test_shutdown_waits_for_shielded_job_before_closing_store(self):
        async def check(root):
            with server.service_state(root) as db:
                ready = asyncio.Event()
                finish = asyncio.Event()
                async def ask(*args):
                    ready.set()
                    await finish.wait()
                    return 'done'
                backend = SimpleNamespace(ready=AsyncMock(return_value=True), ask=ask)
                consent = SimpleNamespace(ask=AsyncMock(return_value=True), handle=AsyncMock())
                turns = Turns(SCOPE,db,None,backend,consent)
                runner = SimpleNamespace(setup=AsyncMock(),cleanup=AsyncMock(side_effect=finish.set))
                pending = asyncio.create_task(turns.handle(A,typed='fixture'))
                async def started():
                    await asyncio.wait_for(ready.wait(),2)
                    raise RuntimeError('site failed')
                with self.assertRaisesRegex(RuntimeError,'site failed'):
                    await server.serve_turns(root,turns,runner,started)
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                self.assertFalse(turns.jobs)
                self.assertFalse(db.outstanding())
                self.assertFalse(self.sock.exists())
        asyncio.run(server.supervise(self.root,check))
