"""Spoken questions: what is asked, what counts as an answer, and that nothing else approves. Synthetic."""
import asyncio
import json
import base64
import time
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import patch

import test_live
from test_guard import CHAT, SID, Request, Response, v
from voice_bridge import talk
from voice_bridge.gateway import without_private

LOUD = test_live.LOUD
ASK = 'Hermes wants to run a command: echo hello. Do you approve?'
ID = 'a' * 32


class Words(unittest.TestCase):
    def test_only_an_explicit_approval_is_one(self):
        for text in ('Yes, I approve.', 'I approve', 'Approved.', 'approved', 'Um, yes. I approve it, please.', 'Yes, approved, go ahead',
                     'Do you approve? Yes, I approve.'):
            self.assertIs(talk.yes_or_no(text), True, text)
        for text in ('Yes.', 'yes please', 'Yeah, go ahead.', 'OK', 'Um, yes. Do it!', 'Yes, that\u2019s fine.', 'I do', 'Approve', 'Confirmed'):
            self.assertEqual(talk.yes_or_no(text), talk.BARE, text)
        for text in ('No.', 'Yes, no, wait', "Don't do it", 'yes but not that one', 'Stop', 'Never', 'nope', "I don't approve", 'Not approved',
                     'I approve. No, wait', 'I disapprove', 'Yes, I approve, but not that one'):
            self.assertIs(talk.yes_or_no(text), False, text)
        for text in ('', 'please', 'Do you approve?', 'yesterday', 'yes the other one', 'what does that do', 'is it okay', 'he said yes',
                     'he said I approve', 'I approve the other one', 'they approved', talk.Conversation.EXPLICIT):
            self.assertIsNone(talk.yes_or_no(text), text)

    def test_the_question_has_to_have_been_heard_to_its_end(self):
        self.assertTrue(talk.was_said(ASK, 'Hermes wants to run a command, echo hello. Do you approve?'))
        for heard in ('', 'Do you approve?', 'Hermes wants to run a command: echo hello.', 'Hermes wants something. Do you approve?',
                      ASK + ' It is fine.'):
            self.assertFalse(talk.was_said(ASK, heard), heard)
        ask = 'Hermes wants to use transfer: to: Sam, amount: 1,500, note: do not send -5 to a.txt. Do you approve?'
        self.assertTrue(talk.was_said(ask, 'hermes wants to use transfer, to Sam, amount 1500; note: do not send minus 5 to a dot txt. Do you approve?'))
        for a, b in (('Sam', 'Pam'), ('1,500', '150'), ('1,500', '1.500'), ('not ', ''), ('-5', '5'), ('to a.', 'a.'), ('a.txt', 'a txt'),
                     ('to: Sam, amount: 1,500', 'amount: 1,500, to: Sam'), (' Do you', ' It is safe. Do you'), ('Hermes', 'Okay, Hermes')):
            self.assertIn(a, ask)
            self.assertFalse(talk.was_said(ask, ask.replace(a, b)), b)


class Said(unittest.TestCase):
    def test_what_is_read_out(self):
        self.assertEqual(v._say('terminal', {'command': 'echo hello'}), ASK)
        self.assertIn('on your own computer: ls', v._say('terminal', {'command': 'ls', 'device': 'user'}))
        text = v._say('mcp__mail__send_message', {'body': 'long ' * 100, 'to': 'Sam'})
        self.assertTrue(text.startswith('Hermes wants to use send message from mail: to: Sam, body: long'), text)
        self.assertIn('more that is not read out', text)
        self.assertLessEqual(len(text), 600)
        two = v._say('tool_call', {'calls': [{'name': 'terminal', 'arguments': {'command': 'one'}},
                                             {'name': 'read_file', 'arguments': {'path': 'two'}}]})
        self.assertIn('do 2 things. run a command: one. Then read a file: path: two', two)
        for odd in (None, [], {'calls': []}, {'calls': [1]}, {'calls': 'x'}):
            self.assertTrue(v._say('tool_call', odd).endswith('Do you approve?'))

    def test_secrets_are_hidden_before_anything_is_cut_or_cleaned(self):
        text = v._say('terminal', {'command': 'use "ZEBRA"'}, lambda t: t.replace('"ZEBRA"', 'hidden'))
        self.assertNotIn('ZEBRA', text)
        self.assertIn('use hidden', text)

    def test_what_is_secret_by_its_name_is_never_said(self):
        for name in ('password', 'pin', 'token', 'api_key', 'apiKey', 'code', 'userPassword', 'key', 'otp'):
            for args in ({name: 'hunter2'}, {name: 4821}, {'login': {'deep': [{name: 'hunter2'}]}}, {'body': json.dumps({name: 'hunter2'})},
                         {name: ['hunter2']}):
                args = dict(args, username='sam')
                for text in (v._say('sign_in', args), v._say('tool_call', {'calls': [{'name': 'sign_in', 'arguments': args}]})):
                    self.assertIsNone(text, args)
        for command in ('login --pin 4821', 'login --pin=4821', 'PIN=4821 login', "login --password ***"):
            self.assertIsNone(v._say('terminal', {'command': command}))
        self.assertIn('print', v._say('execute_code', {'code': 'print(1)'}))
        # The redactor sees name and value together, and may mask only the value or the whole pair.
        for masked in ('note: ***', '***'):
            text = v._say('send', {'note': 'zebra'}, lambda t: t.replace('note: zebra', masked))
            self.assertNotIn('zebra', text)
            self.assertIn('note: hidden', text)

    def test_a_secret_named_in_ordinary_words_is_never_said(self):
        for text in ('alarm pin is 4821', 'the password is hunter2', 'hunter2 is the wifi password', '4821 is the door code', 'door code 4821',
                     '{"pin": "4821", "pin": "4821"}', 'Authorization: Bearer hunter2', 'my passcode, by the way: 4821', 'P.I.N 4821'):
            for name, args in (('memory', {'content': text}), ('memory', {'operations': [{'action': 'add', 'content': text}]}),
                               ('note', {'items': text.split()}), ('note', {'title': 'Alarm pin', 'body': text}), ('note', {text: 1}),
                               ('note', {'deep': {text: 1}}), ('terminal', {'command': f'echo "{text}"'}), ('terminal', {'command': text}),
                               ('execute_code', {'code': f"print('{text}')"})):
                said = v._say(name, args)
                for heard in (said, said and without_private(said)):
                    self.assertNotIn('hunter2', heard or '', (name, args))
                    self.assertNotIn('4821', heard or '', (name, args))
        self.assertIsNone(v._say('memory', {'content': 'alarm pin is 4821'}))
        self.assertIsNone(v._say('terminal', {'command': 'echo the password is hunter2'}))
        for command in ('curl -H "Authorization: Bearer hunter2" x', 'x --password "a \\" hunter2" y', 'PIN=a\\ hunter2 y', "x --token='a'hunter2",
                        'x \'{"pin": "hunter2"}\'', 'curl https://sam:hunter2@localhost/'):
            self.assertNotIn('hunter2', v._say('terminal', {'command': command}) or '', command)
        # The relay does not take out a name and leave the secret, whatever the guard sends.
        for text in ('content: alarm pin is 4821', 'the password is hunter2'):
            self.assertIsNone(without_private(text))

    def test_a_secret_named_beside_it_is_left_to_the_chat(self):
        pairs = [{'selector': '#password', 'text': 'hunter2'}, {'old_text': 'alarm pin', 'content': '4821'}, {'content': '4821', 'old_text': 'door code'},
                 {'element': 'loginPin', 'text': '4821'}, {'selector': 'input[name=pwd]', 'text': 'hunter2'}, {'selector': '#code', 'text': 4821},
                 {'password_selector': '#x', 'text': 'hunter2'}, {'secret': True, 'text': 'hunter2'}, {'type': 'password', 'data': ['hunter2']},
                 {'key': 'my alarm pin for the front door', 'value': '4821'}, {'name': 'code', 'value': '4821'}, {'card_number': 4821},
                 {'text': 'this is the new code for the', 'more': '4821'}, {'command': 'login --password-stdin', 'stdin': 'hunter2'},
                 {'command': 'login --pin', 'args': ['4821']}, {'command': 'login', 'args': ['--pw', 'hunter2']}]
        for pair in pairs:
            for args in (pair, {'deep': [pair]}, {'body': json.dumps(pair)}, {'a': {'one': list(pair.values())[0]}, 'b': [{'two': list(pair.values())[1]}]}
                         if 'text' in pair and 'selector' in pair else pair):
                for name, given in (('browser_type', args), ('tool_call', {'calls': [{'name': 'browser_type', 'arguments': args}]})):
                    self.assertIsNone(v._say(name, given), (name, given))
        for args in ({'where': 'body main form section input#user_pin_entry', 'data': '4821'}, {'where': 'userPinEntry in the form there', 'data': 4821},
                     {'question': 'What is the code for the back door of the house?', 'answer': '4821'},
                     {'title': 'Note about the safe combination upstairs', 'body': '4821'}, {'field': 'security answer', 'data': 'Rover'}):
            self.assertIsNone(v._say('save', args), args)
        # Typed into a field that nothing describes.
        for name, args in (('browser_type', {'text': 'hunter2'}), ('mcp__x__tab_fill', {'value': 'hunter2'}), ('act', {'ref': 'e12', 'text': 'hunter2'}),
                           ('computer_use', {'action': 'type', 'text': 'hunter2'}), ('browser_exec', {'code': 'fill_ref("k1", "hunter2")'}),
                           ('execute_code', {'code': 'page.fill("#x", "hunter2")'}), ('act', {'fields': [{'ref': 'e1', 'value': 'hunter2'}]})):
            self.assertIsNone(v._say(name, args), args)
        for args in ({'command': 'cat notes.txt', 'timeout': 30}, {'to': 'Sam', 'body': 'See you at 8, bring the cake'}):
            self.assertIsNotNone(v._say('send', args), args)
        # Named in one call of several, and given in another.
        self.assertIsNone(v._say('tool_call', {'calls': [{'name': 'click', 'arguments': {'ref': '#password'}}, {'name': 'type', 'arguments': {'text': 'hunter2'}}]}))
        for args in ({'to': 'Sam', 'body': 'I left the cake with your mum this morning'}, {'entity_id': 'switch.kettle', 'state': 'off'},
                     {'title': 'Shopping', 'body': 'milk and eggs'}, {'command': 'ls', 'workdir': '/tmp'}):
            self.assertIsNotNone(v._say('send', args), args)

    def test_one_word_that_goes_with_a_secret_leaves_it_to_the_chat(self):
        for text in ('The wifi key is hunter2', 'hunter2 is the wifi key', 'The safe key is 4821', 'The gate code is Rover', 'Rover opens it, that is the code',
                     'I left the key with your mum', 'wifikey hunter2', 'WIFIKey hunter2', 'userPinEntry 4821', 'door_code Rover', 'k\u200bey hunter2',
                     'p\u00edn 4821', '\uff4b\uff45\uff59 hunter2', 'my keys\nhunter2', 'keypad 4821', 'pass: Rover', 'login key1 hunter2'):
            for name, args in (('memory', {'content': text}), ('note', {'a': {'b': [{'c': text}]}}), ('note', {'body': json.dumps({'x': text})}),
                               ('note', {'items': [text]}), ('terminal', {'command': 'echo ' + text}), ('execute_code', {'code': f'print("{text}")'})):
                self.assertIsNone(v._say(name, args), (name, args))
        question = {'name': 'ask', 'arguments': {'text': 'What is the code for the back door of the house?'}}
        reply = {'name': 'send', 'arguments': {'answer': '4821'}}
        for calls in ([question, reply], [reply, question]):
            self.assertIsNone(v._say('tool_call', {'calls': calls}))
        self.assertIsNone(v._say('note', {'body': '{"k": 1, "k": 2}'}))   # what is in it cannot be told
        for args in ({'to': 'Sam', 'body': 'Dinner at 8?'}, {'entity_id': 'switch.kettle'}, {'title': 'Keep the monitor on'}, {'body': '[not json'}):
            self.assertIsNotNone(v._say('send', args), args)

    def test_the_relay_has_the_same_rule(self):
        from voice_bridge import gateway
        self.assertEqual(gateway._SECRET.pattern, v._SECRET.pattern)
        for text in ('Hermes wants to change its memory: content: The wifi key is hunter2. Do you approve?', 'the gate code is Rover'):
            self.assertIsNone(without_private(text))
        said = v._say('mcp__t3code__list_threads', {'limit': 3})   # a tool's own name is no secret
        self.assertIn('t3code', said)
        self.assertEqual(without_private(said), said)

    def test_nothing_beside_the_calls_goes_unsaid(self):
        call = {'name': 'terminal', 'arguments': {'command': 'ls'}}
        self.assertIsNotNone(v._say('tool_call', {'calls': [call]}))
        self.assertIsNone(v._say('tool_call', {'calls': [call], 'device': 'user'}))
        self.assertIsNone(v._say('tool_call', {'calls': [dict(call, device='user')]}))

    def test_nothing_that_decides_the_meaning_goes_unsaid(self):
        self.assertIn('device: front door', v._say('lock', {'device': 'front door', 'action': 'unlock'}))
        self.assertIn('device: user', v._say('lock', {'device': 'user', 'action': 'unlock'}))
        self.assertIn('device: agent', v._say('terminal', {'command': 'ls', 'device': 'agent'}))
        self.assertNotEqual(v._say('mcp__work__send', {'to': 'Sam'}), v._say('mcp__home__send', {'to': 'Sam'}))
        self.assertEqual(v._say('terminal', {'command': 'find . ! -name keep -delete'}),
                         'Hermes wants to run a command: find dot exclamation mark dash name keep dash delete. Do you approve?')
        base = 'find a -name keep -o b -delete'
        others = ['find a ! -name keep -o b -delete', 'find a \\( -name keep -o b \\) -delete', 'find a ( -name keep -o b ) -delete', 'find a -name keep\n-o b -delete',
                  'find a -name keep; -o b -delete', 'find a -name "keep -o b" -delete', "find a -name 'keep -o b' -delete", 'find a -name keep  -o b -delete',
                  'find a -name keep, -o b -delete', 'find a -name keep: -o b -delete', 'find a -name keep? -o b -delete', 'find a -name keep. -o b -delete',
                  'find a -name keep -o b -delete #', 'find a -name `keep` -o b -delete', 'find a -name {keep} -o b -delete', 'find a -name [keep] -o b -delete',
                  'find a -name $keep -o b -delete', 'find a -name keep* -o b -delete', 'find a -name ^keep -o b -delete', 'find a -name k_eep -o b -delete',
                  'find a -name keep\t-o b -delete', 'find a -name keep\n\n-o b -delete', 'find a -name keep\u200b -o b -delete', 'find a name keep -o b -delete']
        asked = [v._say('terminal', {'command': c}) for c in [base, *others]]
        self.assertEqual(len(set(asked)), len(asked))
        for i, one in enumerate(asked):
            for j, two in enumerate(asked):
                self.assertIs(talk.was_said(one, two), i == j, (one, two))
        for command in ('rm star', 'echo a dash b', 'echo new line', 'a\x07b', '\uff52m x', 'a \ue000'):   # would sound like something else
            self.assertIsNone(v._say('terminal', {'command': command}), command)
        self.assertNotEqual(v._say('note', {'text': 'a, to: Bob'}), v._say('note', {'text': 'a', 'to': 'Bob'}))
        self.assertIn('data brightness: 50', v._say('ha_call_service', {'data': '{"brightness": 50}'}))
        self.assertIn("text: Hi Sam, I'm late! Is 7:30 a follow-up?", v._say('note', {'text': "Hi Sam, I\u2019m late! Is 7:30 a follow-up?"}))
        self.assertIn('to: a private detail', v._say('mail', {'to': 'sam@mail.7x'}))


class Wire(unittest.TestCase):
    def call(self, body, ready=True, auth=None):
        request = Request(body)
        request.raw_path = request.path = v.ASK_PATH
        adapter = Obj(_check_auth=lambda r: auth, _api_key=True)
        with patch.object(v, 'ready', return_value=ready):
            return asyncio.run(v.handle_approval(adapter, request, Obj(json_response=Response)))

    def test_only_an_exact_answer_is_taken(self):
        with patch.object(v, 'spoken_answer', return_value=True) as settle:
            for bad in ({}, [], None, {'conversation': SID}, {'conversation': CHAT, 'id': ID},
                        {'conversation': CHAT, 'id': ID, 'approve': 'yes'}, {'conversation': CHAT, 'id': ID, 'approve': 1},
                        {'conversation': CHAT, 'id': None, 'approve': True},
                        {'conversation': CHAT, 'id': ID, 'approve': True, 'all': True}):
                self.assertGreaterEqual(self.call(bad).status, 400, bad)
            good = {'conversation': CHAT, 'id': ID, 'approve': True}
            self.assertEqual(self.call(good, ready=False).status, 503)
            self.assertEqual(self.call(good, auth=False).status, 401)
            settle.assert_not_called()
            self.assertEqual(self.call(good).status, 200)
            settle.assert_called_once_with(v.ROUTE + SID, ID, True)

    def test_what_is_not_read_out_cannot_be_approved_aloud(self):
        settled = []
        gate = Obj(_lock=v.threading.RLock(), _entry_for_request=lambda *a: object(),
                   resolve_gateway_approval=lambda key, choice, request_id: settled.append(choice) or 1)
        with patch.dict(v.sys.modules, {'approval': Obj(gate=gate)}), \
                patch.dict(v._spoken, {'k': {'id': ID, 'say': None, 'aloud': False}}, clear=True):
            self.assertEqual(v.pending_question('k'), {'id': ID, 'say': None})
            self.assertFalse(v.spoken_answer('k', ID, True))
            self.assertEqual(settled, [])
            self.assertTrue(v.spoken_answer('k', ID, False))
            self.assertEqual(settled, ['deny'])


class Aloud(test_live.Conversations):
    """A question put to the room in the middle of a request."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.item, self.decided, self.hold = (ID, ASK), [], asyncio.Event()
        turns = self.site.turns
        turns.name = CHAT

        async def question(name):
            return self.item

        async def decide(name, number, approve):
            self.decided.append((name, number, approve))
            self.item = None
            self.hold.set()
            return True
        turns.gateway.question, turns.gateway.decide = question, decide
        for name, value in dict(POLL=.02, ANSWER=2, ASKING=3).items():
            self.enterContext(patch.object(talk.Conversation, name, value))

    async def begin(self, asked=True):
        before = len(self.paid)
        job = self.wake()
        await self.until(lambda: len(self.paid) > before and self.paid[-1].heard)
        self.words('Run it', 0)
        self.delegate()
        if asked:
            await self.asks(1)
        return job

    async def asks(self, count):
        await self.until(lambda: sum('word for word' in t for _, t in self.paid[-1].said) == count)

    async def read_out(self, text=ASK):
        sink, voice = self.paid[-1].sink, self.site.talk[0].voice
        sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        sink({'type': 'session.output_transcript.delta', 'delta': text})
        await self.until(lambda: voice.speaking or voice.until)
        await self.until(lambda: not voice.audible())
        await asyncio.sleep(.4)

    def now(self):
        return round(self.site.talk[0]._at(time.monotonic()))

    def reply(self, text):
        self.speak()
        self.words(text, self.now())

    async def during(self):
        """The question is being heard; its end is still to come."""
        sink, voice = self.paid[-1].sink, self.site.talk[0].voice
        for _ in range(4):
            sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        sink({'type': 'session.output_transcript.delta', 'delta': ASK})
        await self.until(lambda: voice.speaking)
        return voice, self.now()

    async def over(self, job):
        self.site.device('talk.ended', {'turn': self.turn, 'reason': 'stopped'})
        await asyncio.wait_for(job, 2)
        await asyncio.sleep(.05)

    async def test_yes_and_no(self):
        for text, want in (('Yes, I approve.', True), ('Approved.', True), ('No.', False)):
            with self.subTest(text):
                self.item, self.decided[:] = (ID, ASK), []
                self.hold.clear()
                job = await self.begin()
                await self.read_out()
                self.reply(text)
                self.delegate('answer')
                await self.until(lambda: self.decided)
                self.assertEqual(self.decided, [(CHAT, ID, want)])
                await self.until(lambda: self.paid[-1].said[-1] == ('item', 'Lima.'))
                self.assertEqual(self.asked[-1], 'Run it')
                await self.over(job)
        self.assertEqual(self.asked, ['Run it'] * 3)  # the answers were not requests

    async def bare(self):
        await self.read_out()
        self.reply('Yes.')
        await self.until(lambda: any(talk.Conversation.EXPLICIT in t for _, t in self.paid[-1].said))
        self.assertEqual(self.decided, [])

    async def test_a_bare_yes_is_told_what_to_say(self):
        for text, want in (('I approve.', True), ('Yes, I approve.', True), ('No.', False)):
            with self.subTest(text):
                self.item, self.decided[:] = (ID, ASK), []
                self.hold.clear()
                job = await self.begin()
                await self.bare()
                await self.read_out(talk.Conversation.EXPLICIT)
                self.reply(text)
                await self.until(lambda: self.decided)
                self.assertEqual(self.decided, [(CHAT, ID, want)])
                await self.over(job)

    async def test_the_reminder_does_not_approve_itself(self):
        job = await self.begin()
        await self.bare()
        at = self.now()
        self.words('I approve', at, at + 300)   # its own echo, heard while it is said
        await self.read_out(talk.Conversation.EXPLICIT)
        self.speak()
        await asyncio.sleep(1.5)
        self.assertEqual(self.decided, [])
        await self.over(job)
        self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_yes_alone_never_approves(self):
        job = await self.begin()
        for text in (ASK, talk.Conversation.EXPLICIT) * 2:
            count = len(self.paid[-1].said)
            await self.read_out(text)
            self.reply('Yes.')
            await self.until(lambda: self.decided or len(self.paid[-1].said) > count, 6)
        await self.until(lambda: self.decided)
        self.assertEqual(self.decided, [(CHAT, ID, False)])
        await self.over(job)

    async def test_what_is_heard_after_an_approval_and_before_it_is_sent_takes_it_back(self):
        ways = [(text, late) for text in ('No.', 'Stop.', 'Goodbye.', ' but not that one', 'hm the other', None) for late in (False, True)]
        for text, late in ways:
            with self.subTest(text=text, late=late):
                self.item, self.decided[:] = (ID, ASK), []
                self.hold.clear()
                go, held = asyncio.Event(), asyncio.Event()
                plain, talked = self.site.turns.gateway.question, []

                async def question(name):
                    if talked and talked[0].agreed:
                        held.set()
                        await go.wait()
                        if late:
                            raise TimeoutError
                    return self.item
                self.site.turns.gateway.question = question
                try:
                    job = await self.begin()
                    talked.append(self.site.talk[0])
                    await self.read_out()
                    self.reply('Yes, I approve.')
                    await asyncio.wait_for(held.wait(), 5)
                    if text:
                        self.words(text, self.now())
                    else:
                        self.speak()   # a person, and no words yet
                    go.set()
                    await self.until(lambda: self.decided)
                    self.assertEqual(self.decided, [(CHAT, ID, False)])
                    await self.over(job)
                finally:
                    self.site.turns.gateway.question = plain

    async def test_a_yes_that_goes_on_is_not_taken_early(self):
        for silent in (0, 1.0):   # the rest comes while they speak, or well after they stopped
            with self.subTest(silent):
                self.item, self.decided[:] = (ID, ASK), []
                self.hold.clear()
                job = await self.begin()
                await self.read_out()
                self.speak()
                at = self.now()
                self.words('I approve', at)
                for _ in range(15):
                    self.speak()
                    await asyncio.sleep(.1)
                await asyncio.sleep(silent)
                self.assertEqual(self.decided, [])
                self.words(' but not that one', at + 400, at + 1500)
                await self.until(lambda: self.decided)
                self.assertEqual(self.decided, [(CHAT, ID, False)])
                await self.over(job)

    async def test_a_yes_whose_rest_never_becomes_words_does_not_approve(self):
        job = await self.begin()
        await self.read_out()
        self.speak()
        self.words('I approve', self.now())
        for _ in range(12):
            self.speak()
            await asyncio.sleep(.1)
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)
        self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_stop_as_an_answer_refuses_and_ends_the_conversation(self):
        for text in ('Stop.', 'Goodbye.'):
            with self.subTest(text), patch.object(talk.Conversation, '_watch', self.never):   # whichever sees it first
                self.item, self.decided[:] = (ID, ASK), []
                self.hold.clear()
                job = await self.begin()
                await self.read_out()
                self.reply(text)
                if text == 'Goodbye.':   # no answer: the question runs out
                    await self.asks(2)
                    await self.read_out()
                await asyncio.wait_for(job, 5)
                await asyncio.sleep(.05)
                self.assertEqual(self.decided, [(CHAT, ID, False)])

    @staticmethod
    async def never(*_):
        await asyncio.Event().wait()

    async def test_the_same_answer_again_is_not_a_request(self):
        job = await self.begin()
        await self.read_out()
        self.reply('Yes, I approve.')
        await self.until(lambda: self.decided and self.paid[-1].said[-1] == ('item', 'Lima.'))
        self.speak()
        self.words('I approve.', 30000)
        self.delegate('again')
        await self.until(lambda: any('already have' in t for _, t in self.paid[-1].said))
        self.assertEqual(self.asked, ['Run it'])
        await self.over(job)

    async def test_silence_is_a_no_after_two_tries(self):
        job = await self.begin()
        await self.read_out()
        await self.asks(2)
        await self.read_out()
        await self.until(lambda: self.decided)
        self.assertEqual(self.decided, [(CHAT, ID, False)])
        await self.over(job)

    async def test_something_else_is_asked_again(self):
        job = await self.begin()
        await self.read_out()
        self.reply('What does that do?')
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.read_out()
        self.reply('Oh, approved.')
        await self.until(lambda: self.decided)
        self.assertEqual(self.decided, [(CHAT, ID, True)])
        await self.over(job)

    async def test_words_without_a_person_do_not_approve(self):
        job = await self.begin()
        await self.read_out()
        self.words('I approve.', 9000)  # nobody was heard here since the question
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)
        self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_a_yes_before_the_end_of_the_question_does_not_count(self):
        job = await self.begin()
        self.reply('Yes, I approve.')
        await self.read_out()
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)

    async def test_a_no_across_the_end_of_the_question_is_a_no(self):
        job = await self.begin()
        voice, at = await self.during()
        self.words("Don't", at, at + 200)
        await self.until(lambda: not voice.audible())
        self.speak()
        self.words(' do it', at + 250)
        await self.until(lambda: self.decided)
        self.assertEqual(self.decided, [(CHAT, ID, False)])
        await self.over(job)

    async def test_a_yes_said_during_the_question_does_not_count_when_it_comes_late(self):
        job = await self.begin()
        voice, at = await self.during()
        await self.until(lambda: not voice.audible())
        await asyncio.sleep(.4)
        self.words('I approve.', at)
        self.speak()   # a noise
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)
        self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_a_question_whose_sound_was_dropped_was_not_heard(self):
        job = await self.begin()
        voice = self.site.talk[0].voice
        voice.cut = voice.person = time.monotonic()
        self.paid[-1].sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        self.paid[-1].sink({'type': 'session.output_transcript.delta', 'delta': ASK})
        self.assertEqual(voice.lost, 1)
        self.reply('Yes, I approve.')
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)
        self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_what_follows_another_sound_of_the_voice_does_not_approve(self):
        job = await self.begin()
        await self.read_out()
        self.paid[-1].sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        await asyncio.sleep(.2)
        self.reply('Approved.')   # perhaps its own echo
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)

    async def interrupted(self, text):
        self.link.ask.side_effect = self.flushed
        job = await self.begin()
        for _ in range(12):
            self.paid[-1].sink({'type': 'session.output_audio.delta', 'delta': base64.b64encode(LOUD).decode()})
        voice = self.site.talk[0].voice
        await self.until(lambda: voice.speaking)
        for _ in range(talk.Conversation.TALKED_OVER):
            self.site.sound(self.turn, talk.NEAR_KNOWN | talk.NEAR, LOUD[:640])
        await self.until(lambda: voice.epoch == 1)
        self.words(text, 9000)
        return job

    async def flushed(self, op, args, **kw):
        return {'epoch': 1} if op == 'talk.flush' else {}

    async def test_a_no_over_the_question_counts_at_once(self):
        job = await self.interrupted('No, stop that')
        await self.until(lambda: self.decided)
        self.assertEqual(self.decided, [(CHAT, ID, False)])
        await self.over(job)

    async def test_a_yes_over_the_question_does_not(self):
        job = await self.interrupted('I approve.')
        await self.asks(2)
        self.assertEqual(self.decided, [])
        await self.over(job)

    async def test_a_question_the_voice_changed_is_left_to_telegram(self):
        job = await self.begin()
        for tries in (1, 2):
            await self.asks(tries)
            await self.read_out('Shall I say hello? Do you approve?')
            self.reply('Yes, I approve.')
        await self.until(lambda: any('Telegram' in t for _, t in self.paid[-1].said), 9)
        self.assertEqual(self.decided, [])
        self.assertFalse(self.hold.is_set())
        await self.over(job)

    async def test_what_cannot_be_read_out_is_left_to_telegram(self):
        self.item = (ID, None)
        job = await self.begin(asked=False)
        await self.until(lambda: any('Telegram' in t for _, t in self.paid[-1].said))
        self.assertFalse(any('word for word' in t for _, t in self.paid[-1].said))
        await asyncio.sleep(.1)
        self.speak()
        self.words('I approve.', 9000)
        self.delegate('late')
        await asyncio.sleep(.1)
        self.assertEqual(self.decided, [])
        self.item = None
        self.hold.set()
        await self.until(lambda: any('only be answered in Telegram' in t for _, t in self.paid[-1].said), 9)
        self.assertEqual(self.asked, ['Run it'])   # the yes was not a request
        await self.over(job)

    async def test_an_answer_that_may_not_have_arrived_is_not_called_a_no(self):
        async def lost(name, number, approve):
            self.decided.append(approve)
            self.item = None   # Hermes is still at work: once it is done, what it says tells the rest
            raise OSError
        self.site.turns.gateway.decide = lost
        job = await self.begin()
        await self.read_out()
        self.reply('Yes, I approve.')
        await self.until(lambda: any('cannot tell' in t for _, t in self.paid[-1].said))
        await self.over(job)

    async def test_answered_in_telegram_first(self):
        job = await self.begin()
        self.item = None
        await asyncio.sleep(.1)  # the approved call takes a moment
        self.hold.set()
        await self.until(lambda: self.paid[-1].said[-1] == ('item', 'Lima.'))
        self.assertEqual(self.decided, [])
        await self.over(job)

    async def test_every_way_of_ending_refuses(self):
        ends = (lambda: self.window.close(), lambda: self.words('Stop.', 20000), lambda: self.words('Goodbye.', 20000),
                lambda: self.site.device('talk.ended', {'turn': self.turn, 'reason': 'muted'}))
        for end in ends:
            self.window.open(3600)
            self.item, self.decided[:] = (ID, ASK), []
            self.hold.clear()
            job = await self.begin()
            end()
            await asyncio.wait_for(job, 3)
            await asyncio.sleep(.05)
            self.assertEqual(self.decided, [(CHAT, ID, False)])

    async def test_a_request_right_after_an_answer_is_not_lost(self):
        job = await self.begin()
        await self.read_out()
        self.reply('Yes, I approve.')
        await self.until(lambda: self.decided and self.paid[-1].said[-1] == ('item', 'Lima.'))
        self.speak()
        self.words('Capital of Peru?', 30000)
        self.delegate('next')
        await self.until(lambda: self.asked[-1] == 'Capital of Peru?')
        await self.over(job)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (Words, Said, Wire):
        suite.addTests(loader.loadTestsFromTestCase(case))
    for name in vars(Aloud):  # not the inherited ones again
        if name.startswith('test_'):
            suite.addTest(Aloud(name))
    return suite
