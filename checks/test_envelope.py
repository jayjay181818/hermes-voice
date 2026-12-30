import unittest
from unittest.mock import MagicMock, AsyncMock
from voice_bridge.gateway import Gateway, answer


def message(text):
    return {'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}


class Envelope(unittest.IsolatedAsyncioTestCase):
    def test_blockquote_cleanup_preserves_comparisons_before_review(self):
        from voice_bridge.gateway import spoken_text
        for raw, expected in [('> 5', '> 5'), ('> -2.5', '> -2.5'), ('>   +3', '>   +3'),
                              ('> .25', '> .25'), ('> −7', '> −7'), ('>  £20', '>  £20'),
                              ('> **5**', '> 5'), ('> `5`', '> 5'), ('> 5\n> 6', '> 5\n> 6'),
                              ('> ten degrees', '> ten degrees'), ('> USD 20', '> USD 20'),
                              ('> pH 7', '> pH 7'), ('> Example prose.', '> Example prose.'),
                              ('Limits:\n> ten degrees\n> USD 20\n> pH 7',
                               'Limits:\n> ten degrees\n> USD 20\n> pH 7')]:
            with self.subTest(raw=raw):
                typed = answer({'status': 'completed', 'output': [message(raw)]})
                self.assertEqual(spoken_text(typed), expected)
                if '*' not in raw:
                    self.assertEqual(typed, expected)

    def test_signed_quantities(self):
        for text in ('-12 degrees?', '3 * 8', 'Is B_2 14?', 'Maya: -4.5, plus 10?'):
            self.assertEqual(answer({'status':'completed','output':[message(text)]}),text)

    def test_list_and_emphasis_keep_math_identifiers_and_signs(self):
        from voice_bridge.gateway import spoken_text
        for raw, expected in [('**Blue** and __green__?', 'Blue and green?'),
                              ('* **Zeno**: -12.5\n- _Maya_ uses B_2', '* Zeno: -12.5\n- Maya uses B_2'),
                              ('- ten degrees', '- ten degrees'), ('- USD 20', '- USD 20'),
                              ('Total:\n- **ten**', 'Total:\n- ten'), ('3\n* 8', '3\n* 8'),
                              ('* USD 20', '* USD 20'), ('- **Is Zeno** _42_?', '- Is Zeno 42?'),
                              ('-12 degrees?', '-12 degrees?'), ('- 12', '- 12'),
                              ('- -4.5', '- -4.5'), ('3 * 8 * 2', '3 * 8 * 2'),
                              ('x*y*z', 'x*y*z'), ('part_a_b', 'part_a_b'),
                              ('3 ** 2', '3 ** 2'), ('*hello*', 'hello'),
                              ('• Tea\n* Coffee', 'Tea\n* Coffee'), ('• **Tea**\n• Coffee', 'Tea\nCoffee')]:
            with self.subTest(raw=raw):
                self.assertEqual(spoken_text(raw), expected)

    def test_reject_ambiguous_output(self):
        good = message('Text')
        for items in ([{**good,'status':'incomplete'}],[good,good],
                      [{'type':'function_call'},good], [message('data:audio/mock')],
                      [{**good,'content':good['content']+[{'type':'refusal'}]}]):
            with self.assertRaises(ValueError):
                answer({'status':'completed','output':items})

    async def test_only_guarded_endpoint_and_no_retry(self):
        http=MagicMock()
        gw=Gateway(http,'synthetic')
        name='voice-'+'b'*48
        turn='a'*32
        for key,nonce,text in [('shared',turn,'one'),(name,turn,' /admin'),(name,'bad','two')]:
            with self.assertRaises(ValueError):
                await gw.ask(key,nonce,text)
        http.post.assert_not_called()
        r=http.post.return_value.__aenter__.return_value
        r.status=200
        r.headers={}
        r.json=AsyncMock(return_value={'status':'completed','output':[message('Hi')]})
        with self.assertRaises(ValueError):
            await gw.ask(name,turn,'one')
        http.post.assert_called_once_with('http://127.0.0.1:8642/v1/voice/responses',
              json={'input':'one','conversation':name},allow_redirects=False,
              headers={'Authorization':'Bearer synthetic','Idempotency-Key':'speaker-'+turn})
        r.json.assert_not_called()

    async def test_stock_offline(self):
        http=MagicMock()
        gw=Gateway(http,'synthetic')
        r=http.get.return_value.__aenter__.return_value
        r.status=200
        for auth,flag,want in [(True,None,False),(False,True,False),(True,'yes',False),(True,True,True)]:
            r.json=AsyncMock(return_value={'platform':'hermes-agent','auth':{'required':auth},
                           'features':{'responses_api':True,'voice_guard_v1':flag}})
            self.assertIs(await gw.ready(),want)
