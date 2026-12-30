import tempfile
import unittest
from pathlib import Path
from voice_bridge.state import Sessions, control


class SessionTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / 'state.db'
        self.scope = ('sample', 'speaker', 'assistant')
        self.now = 100
        self.open()

    def open(self):
        self.db = Sessions(self.path, clock=lambda: self.now)
        self.addCleanup(self.db.close)

    def turn(self, key, scope=None):
        return self.db.begin(scope or self.scope, key)

    def test_reconnect(self):
        a = self.turn('a')
        self.now += 301
        self.open()
        self.assertEqual(self.turn('b'), a)
        self.now += 3540
        self.assertEqual(self.turn('c'), a)
        self.now += 3600
        self.assertNotEqual(self.turn('d'), a)

    def test_boundary_and_duplicate(self):
        a = self.turn('a')
        self.now += 3540
        self.assertEqual(self.db.peek(self.scope), a)
        with self.assertRaises(ValueError):
            self.turn('a')
        self.now += 60
        self.assertIsNone(self.db.peek(self.scope))
        self.assertNotEqual(a, self.turn('b'))

    def test_separation_and_reset(self):
        a = self.turn('a')
        for n in range(3):
            s = list(self.scope)
            s[n] = 'other'
            self.assertNotEqual(self.turn(str(n), tuple(s)), a)
        self.db.retire(self.scope)
        self.assertNotEqual(self.turn('b'), a)

    def test_backward_clock(self):
        a = self.turn('a')
        self.now -= 1
        self.assertNotEqual(self.turn('b'), a)

    def test_control(self):
        for phrase in ('Goodbye!', 'That’s all.', 'start over', 'new conversation'):
            self.assertEqual(control(phrase), 'retire')
        self.assertEqual(control('Stop!'), 'stop')
        self.assertIsNone(control('Stop the timer'))
