import asyncio
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from voice_bridge.state import Sessions
from voice_bridge.turn import Turns
from voice_bridge.gateway import answer


class TurnsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name)/'state.db'
        self.now = 20000
        self.scope = ('integration','satellite','assistant')
        self.a, self.b = 'a'*32, 'b'*32
        self.speech = SimpleNamespace(transcribe=AsyncMock(return_value='Synthetic sample'),
                                      render=AsyncMock(return_value=bytes(100)))
        self.backend = SimpleNamespace(ready=AsyncMock(return_value=True),
                                       ask=AsyncMock(return_value='Which number?'))
        self.owner = SimpleNamespace(ask=AsyncMock(return_value=True))
        self.open()

    def open(self):
        self.store = Sessions(self.path,clock=lambda:self.now)
        self.addCleanup(self.store.close)
        self.t = Turns(self.scope,self.store,self.speech,self.backend,self.owner)

    async def test_no_billed_keepalive_full_hour(self):
        r = await self.t.handle(self.a,audio=b'fixture')
        self.assertTrue(r['question'])
        identity = self.store.peek(self.scope)
        self.assertTrue(identity)
        self.open()
        for n in range(1,3601):
            self.now += 1
            self.store.expire()
            if n in (301,3540,3599):
                self.assertEqual(self.store.peek(self.scope),identity)
        self.assertIsNone(self.store.peek(self.scope))
        self.speech.render.assert_awaited_once()
        self.speech.transcribe.assert_awaited_once()
        self.backend.ask.assert_awaited_once_with(identity,self.a,'Synthetic sample')
        self.assertNotIn(b'Synthetic sample',self.path.read_bytes())

    async def test_approval_must_match_stage_and_turn(self):
        self.owner.ask.side_effect=[True,False]
        with self.assertRaises(PermissionError):
            await self.t.handle(self.a,audio=b'fixture')
        self.assertEqual([x.args for x in self.owner.ask.await_args_list],
                         [('submit','Synthetic sample',self.a),('publish','Which number?',self.a)])
        self.speech.render.assert_not_called()

    async def test_denied_input(self):
        self.owner.ask.return_value=False
        with self.assertRaises(PermissionError):
            await self.t.handle(self.a,typed='sample')
        self.backend.ask.assert_not_called()
        self.assertIsNone(self.store.peek(self.scope))

    async def test_typed_separate_and_silent(self):
        self.assertEqual(await self.t.handle(self.a,typed='test'),{'text':'Which number?'})
        self.assertIsNone(self.store.peek(self.scope))
        self.speech.render.assert_not_called()
        self.assertEqual([call.kwargs['channel'] for call in self.owner.ask.await_args_list],
                         ['typed','typed'])
        await self.t.handle(self.b,audio=b'fixture')
        first,second = self.backend.ask.await_args_list
        self.assertNotEqual(first.args[0],second.args[0])

    async def test_retry_after_restart(self):
        await self.t.handle(self.a,audio=b'fixture')
        self.open()
        with self.assertRaises(ValueError):
            await self.t.handle(self.a,audio=b'fixture')
        self.speech.transcribe.assert_awaited_once()
        self.speech.render.assert_awaited_once()
        self.backend.ask.assert_awaited_once()

    async def test_stop_before_upload(self):
        self.t.stop(self.a)
        with self.assertRaises(ValueError):
            await self.t.handle(self.a,audio=b'fixture')
        self.speech.transcribe.assert_not_called()

    async def test_cancel_running(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        async def slow(*args):
            started.set()
            await finish.wait()
            return 'Late answer'
        self.backend.ask.side_effect=slow
        job=asyncio.create_task(self.t.handle(self.a,audio=b'fixture'))
        await asyncio.wait_for(started.wait(),1)
        self.t.stop(self.b)
        self.assertFalse(job.done())
        self.t.stop(self.a)
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(len(self.t.jobs),1)
        self.assertTrue(self.store.outstanding())
        finish.set()
        await asyncio.gather(*self.t.jobs)
        await asyncio.sleep(0)
        self.assertFalse(self.store.outstanding())
        self.speech.render.assert_not_called()

    async def test_unknown_is_durable(self):
        self.backend.ask.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.t.handle(self.a,audio=b'fixture')
        self.open()
        self.assertTrue(self.t.uncertain)
        with self.assertRaises(ValueError):
            await self.t.handle(self.b,typed='other')
        self.backend.ask.assert_awaited_once()

    async def test_goodbye(self):
        await self.t.handle(self.a,audio=b'fixture')
        self.speech.transcribe.return_value='That’s all.'
        self.assertEqual(await self.t.handle(self.b,audio=b'fixture'),{'action':'retire'})
        self.assertIsNone(self.store.peek(self.scope))
        self.backend.ask.assert_awaited_once()
        self.speech.render.assert_awaited_once()

    async def test_missing_guard_no_paid_request(self):
        self.backend.ready.return_value=False
        with self.assertRaises(PermissionError):
            await self.t.handle(self.a,audio=b'fixture')
        self.speech.transcribe.assert_not_called()
        self.backend.ask.assert_not_called()

    async def test_cost_cap_persists(self):
        self.t.limit = 1
        await self.t.handle(self.a,audio=b'fixture')
        self.open()
        self.t.limit = 1
        with self.assertRaises(PermissionError):
            await self.t.handle(self.b,audio=b'fixture')
        self.speech.transcribe.assert_awaited_once()
        self.now += 3600
        await self.t.handle('c'*32,audio=b'fixture')
        self.assertEqual(self.speech.transcribe.await_count,2)

    def test_bad_reply(self):
        for bad in ['cancelled','failed','incomplete',None]:
            with self.assertRaises(ValueError):
                answer({'status':bad, 'output':[]})
