"""Per-satellite operator choice, without credentials or a network."""
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from voice_bridge import server, speech
from voice_bridge.recovery import instance


class Choice(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / 'config.json'
        self.cfg = {'scope': ['fixture', 'one', 'assistant'], 'listen': '100.64.0.1',
                    'peer': '100.64.0.23', 'client_sha256': 'a' * 64, 'port': 19443,
                    'live_listen': '192.168.7.2', 'live_peer': '192.168.7.3', 'live_port': 19444,
                    'live_client_sha256': 'b' * 64,
                    'hourly_limit': 2, 'idle_seconds': 3600, 'style': 'Brief.'}
        self.path.write_text(json.dumps(self.cfg))
        self.path.chmod(0o600)

    async def test_default_does_not_open_mini_as_fallback(self):
        incomplete = {k: v for k, v in self.cfg.items() if k != 'live_peer'}
        with (patch.object(server, 'listen', new_callable=AsyncMock) as listen,
              patch.object(server, 'run_live', new_callable=AsyncMock) as live):
            await server._run(self.root)
            live.assert_awaited_once()
            listen.assert_not_awaited()
        self.path.write_text(json.dumps(incomplete))
        with patch.object(server, 'listen', new_callable=AsyncMock) as listen:
            with self.assertRaisesRegex(SystemExit, 'no fallback'):
                await server._run(self.root)
            listen.assert_not_awaited()
        self.assertFalse((self.root / 'state.db').exists())

    def test_default_live_session_is_cedar_and_client_delegated(self):
        from voice_bridge.choice import resolve, live_start
        self.assertEqual(resolve(self.cfg), 'gpt-live-1.2')
        event = live_start(self.cfg)
        self.assertEqual(event['type'], 'session.start')
        session = event['session']
        self.assertEqual(session['model'], 'gpt-live-1.2')
        self.assertEqual(session['audio']['output']['voice'], 'cedar')
        self.assertEqual(session['delegation'], {'type': 'client'})
        self.assertEqual(session['audio']['format'], {'type': 'audio/pcm', 'rate': 16000})
        self.assertNotIn('tools', session)
        self.assertNotIn('input', session)
        self.assertNotIn('client_sha256', json.dumps(event))

    async def test_manual_mini_and_back(self):
        from voice_bridge.choice import change, load, live_start, resolve
        from voice_bridge import choice
        with patch.object(choice, '_owner_terminal') as owner:
            change(self.root, 'gpt-realtime-2.1-mini')
            selected = load(self.root)
            self.assertEqual(selected, dict(self.cfg, mode='gpt-realtime-2.1-mini'))
            self.assertEqual(resolve(selected), speech.TTS)
            with self.assertRaises(ValueError):
                live_start(selected)
            with patch.object(server, 'server_tls', return_value=object()), \
                 patch.object(server, 'listen', new_callable=AsyncMock) as listen:
                await server._run(self.root)
                listen.assert_awaited_once()
                self.assertEqual(listen.await_args.args[1], selected)
            change(self.root, 'gpt-live-1.2')
            self.assertTrue(owner.called)
        self.assertEqual(load(self.root), dict(self.cfg, mode='gpt-live-1.2'))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(live_start(load(self.root))['session']['audio']['output']['voice'], 'cedar')

    def test_reject_ambiguous_input_and_unsupported_settings(self):
        from voice_bridge.choice import load, resolve
        self.assertEqual(resolve({'mode': 'turns'}), 'gpt-realtime-2.1-mini')
        for bad in (None, '', False, ['turns'], 'auto', 'gpt-live', 'gpt-realtime', 'unknown'):
            with self.subTest(mode=bad), self.assertRaises(ValueError):
                resolve(dict(self.cfg, mode=bad))
        for field in ('model', 'voice', 'auth', 'fallback', 'url', 'modee'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                resolve({**self.cfg, field: 'other'})
        self.path.write_text('{"mode":"gpt-live-1.2","mode":"turns"}')
        with self.assertRaises(ValueError):
            load(self.root)

    def test_owner_limits_are_checked_together_and_kept(self):
        from voice_bridge.choice import change, load, numbers
        from voice_bridge import choice
        self.assertEqual(numbers(self.cfg), {'window_minutes': 30, 'window_longest_minutes': 720, 'live_daily_minutes': 30})
        with patch.object(choice, '_owner_terminal'):
            change(self.root, window_minutes=60, window_longest_minutes=120)
            self.assertEqual(load(self.root), dict(self.cfg, mode='gpt-live-1.2', window_minutes=60, window_longest_minutes=120))
            kept = self.path.read_bytes()
            for bad in ({'window_minutes': 121}, {'window_longest_minutes': 59}, {'window_longest_minutes': 721},
                        {'window_minutes': 0}, {'window_minutes': '60'}, {'window_minutes': True}, {'live_daily_minutes': 241},
                        {'live_daily_minutes': 0}, {'scope': 1}, {}):
                with self.subTest(bad), self.assertRaises(ValueError):
                    change(self.root, **bad)
            self.assertEqual(self.path.read_bytes(), kept)
        self.path.write_text(json.dumps(dict(self.cfg, window_minutes=700, window_longest_minutes=60)))
        with self.assertRaises(ValueError):
            load(self.root)

    def test_no_switch_while_busy_or_from_non_owner(self):
        from voice_bridge import choice
        old = self.path.read_bytes()
        with patch.object(choice, '_owner_terminal', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                choice.change(self.root, 'gpt-realtime-2.1-mini')
        with patch.object(choice, '_owner_terminal'):
            with instance(self.root), self.assertRaisesRegex(SystemExit, 'busy'):
                choice.change(self.root, 'gpt-realtime-2.1-mini')
            with self.assertRaises(ValueError):
                choice.change(self.root, 'auto')
            with patch.object(os, 'replace', side_effect=OSError), self.assertRaises(OSError):
                choice.change(self.root, 'gpt-realtime-2.1-mini')
        self.assertEqual(self.path.read_bytes(), old)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_real_cli_switches_only_the_fixture_and_refuses_redirected_input(self):
        # Give the CLI its own controlling terminal, not the operator's. Drain the
        # PTY while the child runs; waiting for exit first can stall a terminal.
        source = Path(__file__).resolve().parents[1]
        bootstrap = ('import sys,os,fcntl,termios,runpy; sys.path.insert(0,sys.argv.pop(1)); '
                     'os.isatty(0) and fcntl.ioctl(0,termios.TIOCSCTTY,0); '
                     'runpy.run_module("voice_bridge.choice",run_name="__main__")')
        cmd = [sys.executable, '-IBu', '-c', bootstrap, source, self.root]
        env = {'HOME': str(self.root), 'TMPDIR': str(self.root), 'PATH': '/usr/bin:/bin'}
        mini, live = 'gpt-realtime-2.1-mini', 'gpt-live-1.2'
        def status(model):
            out = subprocess.check_output(cmd, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                          timeout=5, text=True)
            self.assertIn('Selected: ' + model + ' / cedar', out)
        status(live)
        refused = subprocess.run(cmd + ['--set', mini], cwd=self.root, env=env,
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(json.loads(self.path.read_bytes()), self.cfg)
        for model in (mini, live):
            master, slave = pty.openpty()
            try:
                os.fchmod(slave, 0o600)
                child = subprocess.Popen(cmd + ['--set', model], cwd=self.root, env=env,
                                         stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
                try:
                    output = bytearray()
                    deadline = time.monotonic() + 5
                    while child.poll() is None and time.monotonic() < deadline:
                        if select.select([master], [], [], 0.05)[0]:
                            output.extend(os.read(master, 4096))
                    self.assertEqual(child.poll(), 0, output)
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=2)
            finally:
                os.close(slave)
                os.close(master)
            status(model)
            self.assertEqual(json.loads(self.path.read_bytes()), dict(self.cfg, mode=model))
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_no_symlink_or_shared_file(self):
        from voice_bridge.choice import load
        self.path.chmod(0o644)
        with self.assertRaises(PermissionError):
            load(self.root)
        self.path.chmod(0o600)
        original = self.path.rename(self.root / 'other')
        self.path.symlink_to(original)
        with self.assertRaises(PermissionError):
            load(self.root)
