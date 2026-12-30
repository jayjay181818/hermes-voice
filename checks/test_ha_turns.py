"""Synthetic turn boundary checks. No Home Assistant installation or network required."""

import importlib.util
import json
from pathlib import Path
import ssl
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

from multidict import CIMultiDict

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "hermes_conversation"


def module(name):
    spec = importlib.util.spec_from_file_location(name, COMPONENT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: mod}):
        spec.loader.exec_module(mod)
    return mod


api = module("api")
vad = module("vad")
QUIET = bytes(320)
VOICE = b"ab" * 160


async def chunks(*parts):
    for part in parts:
        yield part


class Detector:
    def Process10ms(self, frame):
        assert type(frame) is bytes and len(frame) == 320
        return 0.95 if frame == VOICE else 0.1


class NativeContractTests(unittest.TestCase):
    def test_probe_checks_the_first_frame_capture_scores(self):
        class Warming(Detector):
            def __init__(self, invalid):
                self.calls = 0
                self.invalid = invalid

            def Process10ms(self, frame):
                self.calls += 1
                return -1 if self.calls <= self.invalid else super().Process10ms(frame)

        vad.check_detector(lambda: Warming(77))
        with self.assertRaises(ValueError):
            vad.check_detector(lambda: Warming(78))

    def test_native_vad_probe_requires_old_interface_and_a_finite_score(self):
        vad.check_detector(Detector)
        for bad in (NS(process_10ms=lambda _: 0.1), NS(Process10ms=lambda _: -1),
                    NS(Process10ms=lambda _: float('nan')), NS(Process10ms=lambda _: 1.01),
                    NS(Process10ms=lambda _: True)):
            with self.assertRaises((AttributeError, ValueError)):
                vad.check_detector(lambda: bad)

    def test_synthetic_and_native_contracts_cannot_share_legacy_dependencies(self):
        root = COMPONENT.parents[1]
        deps = {line for line in (root / 'requirements_test.txt').read_text().splitlines()
                if line and not line.startswith('#')}
        self.assertEqual(deps, {'aiohttp==3.14.5', 'cryptography==50.0.2',
                                'multidict==6.9.1', 'python-dotenv==1.2.4'})
        self.assertIn('testpaths = checks', (root / 'pytest.ini').read_text())
        native = module_from_path(root / 'checks' / 'native_audio.py')
        self.assertEqual(native.REQUIRED['homeassistant'], '2026.12.3')
        self.assertEqual(native.REQUIRED['pyspeex-noise'], '1.0.2')
        self.assertEqual(native.REQUIRED['pymicro-vad'], '1.0.1')
        self.assertEqual(json.loads((COMPONENT / 'manifest.json').read_text())['requirements'],
                         ['pymicro-vad==' + native.REQUIRED['pymicro-vad']])
        native.check_packages(native.REQUIRED.__getitem__)
        for key in native.REQUIRED:
            with self.assertRaises(SystemExit):
                native.check_packages({**native.REQUIRED, key: '0.0.0'}.__getitem__)


def module_from_path(path):
    spec = importlib.util.spec_from_file_location('native_contract', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_onset_emitted_before_the_next_chunk_not_on_return(self):
        observed = []
        async def interrupted():
            yield QUIET * 1400 + VOICE * 20
            self.assertEqual(len(observed), 1)
            self.assertLess(observed[0], 15000)
            yield VOICE * 190 + QUIET * 71
        audio = await vad.capture(interrupted(), Detector(), on_start=observed.append)
        self.assertIn(VOICE * 210, audio)
        self.assertEqual(len(observed), 1)

    async def test_silence_preroll_does_not_use_up_the_response_budget(self):
        audio = await vad.capture(chunks(QUIET * 2900, VOICE * 250, QUIET * 70), Detector(), window=30)
        self.assertIn(VOICE * 250, audio)
        self.assertLessEqual(len(audio), 960000)
        self.assertIsNone(await vad.capture(chunks(QUIET * 2900, VOICE * 3000), Detector(), window=30))

    async def test_silence_click_noise_and_odd_tail(self):
        for data in (b"", QUIET * 500, VOICE * 5 + QUIET * 75, VOICE * 40 + b"x"):
            self.assertIsNone(await vad.capture(chunks(data), Detector()))

    async def test_even_pcm_tail_preserved_only_after_confirmed_quiet(self):
        complete = VOICE * 40 + QUIET * 20
        data = await vad.capture(chunks(complete, bytes(26)), Detector())
        self.assertEqual(data, complete + QUIET)
        self.assertIsNone(await vad.capture(chunks(complete, b'ab' * 13), Detector()))
        self.assertIsNone(await vad.capture(chunks(complete, b'abc'), Detector()))
        self.assertIsNone(await vad.capture(chunks(VOICE * 11, b'ab' * 159), Detector()))
        self.assertIsNone(await vad.capture(chunks(VOICE * 3000, b'ab'), Detector()))

    async def test_split_frames_preroll_and_trailing_cut(self):
        audio = QUIET * 140 + VOICE * 50 + QUIET * 100 + VOICE * 40
        result = await vad.capture(chunks(audio[:77], audio[77:]), Detector())
        self.assertIn(VOICE * 50, result)
        self.assertLess(len(result), 320 * 200)
        self.assertTrue(result.endswith(QUIET))
        self.assertEqual(result.count(VOICE), 50)

    async def test_device_eof_and_strict_limits(self):
        self.assertIsNone(await vad.capture(chunks(VOICE * 15), Detector()))
        self.assertIsNone(await vad.capture(chunks(VOICE * 40), Detector()))
        self.assertIsNone(await vad.capture(chunks(VOICE * 40, QUIET * 19), Detector()))
        complete = VOICE * 40 + QUIET * 20
        self.assertEqual(await vad.capture(chunks(complete), Detector()), complete)
        self.assertIsNone(await vad.capture(chunks(VOICE * 3001), Detector()))
        self.assertIsNone(await vad.capture(chunks(QUIET * 1501, VOICE * 40), Detector()))

    async def test_warmup_does_not_eat_short_stop(self):
        class Cold(Detector):
            count = 0

            def Process10ms(self, frame):
                self.count += 1
                if self.count <= 76:
                    return -1
                return super().Process10ms(frame)

        complete = VOICE * 25 + QUIET * 70
        self.assertEqual(await vad.capture(chunks(complete), Cold()), complete)

    async def test_invalid_scores_do_not_prove_quiet(self):
        for score in (-1, float("nan"), 1.1, False):
            detector = NS(Process10ms=lambda frame: 0.9 if any(frame) else score)
            result = await vad.capture(chunks(VOICE * 15, QUIET * 70), detector)
            self.assertIsNone(result)

    async def test_vad_warmup_is_not_speech(self):
        for score in (-1, 0.0, float("nan"), 1.1):
            detector = NS(Process10ms=lambda frame: score)
            self.assertIsNone(await vad.capture(chunks(VOICE * 50), detector))


class WireTests(unittest.IsolatedAsyncioTestCase):
    def test_only_tailnet_literals_and_valid_ports(self):
        self.assertTrue(api.endpoint("100.64.0.23", 8123).startswith("https://"))
        for host in ("localhost", "127.0.0.1", "100.128.0.1", "::1", "100.64.0.23/a", 1):
            with self.assertRaises(ValueError):
                api.endpoint(host, 8123)
        for port in (False, -1, 0, 65536, "80"):
            with self.assertRaises(ValueError):
                api.endpoint("100.64.0.23", port)

    def test_reply_is_modality_bound(self):
        for flag in "01":
            result = api.decode("pcm", "application/octet-stream", [flag], VOICE)
            self.assertEqual(result.pcm, VOICE)
            self.assertEqual(result.question, flag == "1")
        self.assertEqual(api.decode("typed", "application/json", [], b'{"text":"ok"}').text, "ok")
        for bad in ([], ["true"], ["1", "0"], ["2"]):
            with self.assertRaises(ValueError):
                api.decode("pcm", "application/octet-stream", bad, VOICE)
        for body in (b"", b"x", bytes(1440002)):
            with self.assertRaises(ValueError):
                api.decode("pcm", "application/octet-stream", ["1"], body)
        for body in (b'{"text":"private"}', b'{"action":"other"}', b'{"action":"stop","text":"x"}'):
            with self.assertRaises(ValueError):
                api.decode("pcm", "application/json", [], body)
        with self.assertRaises(ValueError):
            api.decode("typed", "application/octet-stream", ["1"], VOICE)
        with self.assertRaises(ValueError):
            api.decode("typed", "application/json", [], b'{"text":"one","text":"two"}')
        for action in ("stop", "retire"):
            self.assertIsNone(api.decode("pcm", "application/json", [], json.dumps({"action": action}).encode()))

    def test_tls_only_pinned_ca_and_client_pair(self):
        bundle = MagicMock()
        bundle.resolve.return_value = bundle
        bundle.parents = ()
        files = {name: MagicMock() for name in ("client.key", "client.pem", "ca.pem", ".git")}
        bundle.__truediv__.side_effect = files.__getitem__
        files[".git"].exists.return_value = False
        for path in (bundle, *files.values()):
            path.lstat.return_value = NS(st_uid=api.os.getuid(), st_mode=0o600, st_nlink=1)
            path.is_symlink.return_value = False
        with (patch.object(api, "Path", return_value=bundle),
              patch.object(ssl.SSLContext, "load_cert_chain") as pair,
              patch.object(ssl.SSLContext, "load_verify_locations") as ca):
            tls = api.client_tls("bundle")
            self.assertEqual(tls.minimum_version, ssl.TLSVersion.TLSv1_3)
            self.assertEqual(tls.maximum_version, ssl.TLSVersion.TLSv1_3)
            self.assertEqual(tls.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(tls.check_hostname)
            ca.assert_called_once_with(cafile=files["ca.pem"])
            self.assertEqual(pair.call_args.args, (files["client.pem"], files["client.key"]))
            files["client.key"].lstat.return_value.st_mode = 0o644
            with self.assertRaises(ValueError):
                api.client_tls("bundle")
            files[".git"].exists.return_value = True
            with self.assertRaises(ValueError):
                api.client_tls("bundle")

    async def test_exact_wire_and_recheck_after_connection(self):
        bridge = api.Bridge("100.64.0.23", 8123, object())
        nonce = "e" * 32
        for kind, request, body, mime in (
            ("typed", b"test", b'{"text":"answer"}', "text/plain"),
            ("pcm", VOICE * 20, VOICE, "application/octet-stream"),
            ("stop", b"", b"{}", "application/octet-stream"),
        ):
            headers = CIMultiDict({"Content-Type": "application/json"})
            if kind == "pcm":
                headers.update({"Content-Type": mime, "X-Question": "0"})
            with (patch.object(api.aiohttp, "TCPConnector") as connector,
                  patch.object(api.aiohttp, "ClientSession") as session):
                post = session.return_value.__aenter__.return_value.post = MagicMock()
                post.return_value.__aenter__.return_value = NS(
                    status=200, content_length=None, headers=headers, content_type=headers["Content-Type"],
                    content=NS(iter_chunked=lambda n: chunks(body[:2], body[2:])),
                )
                good = True
                reply = await bridge.send(nonce, kind, request, lambda: good)
                if kind == "pcm":
                    self.assertEqual(reply.pcm, VOICE)
                elif kind == "typed":
                    self.assertEqual(reply.text, "answer")
                post.assert_called_once_with(
                    "https://100.64.0.23:8123/turn/" + kind,
                    headers={"Content-Type": mime, "X-Turn": nonce, "Accept-Encoding": "identity"},
                    data=request, allow_redirects=False,
                )
                connector.assert_called_once_with(ssl=bridge._tls, force_close=True)
                options = session.call_args.kwargs
                self.assertFalse(options["trust_env"] or options["auto_decompress"])
                trace, = options["trace_configs"]
                good = False
                for hooks in (trace.on_request_headers_sent, trace.on_request_chunk_sent):
                    with self.assertRaises(ValueError):
                        await hooks[0](None, None, None)

    async def test_redirect_compression_and_chunk_limit(self):
        bridge = api.Bridge("100.64.0.23", 8123, object())
        with (patch.object(api.aiohttp, "TCPConnector"),
              patch.object(api.aiohttp, "ClientSession") as session):
            post = session.return_value.__aenter__.return_value.post = MagicMock()
            for status, extra, data in ((307, {}, VOICE), (200, {"Content-Encoding": "gzip"}, VOICE),
                                        (200, {}, bytes(api.MAX_AUDIO) + VOICE)):
                mime = "application/octet-stream"
                headers = CIMultiDict({"Content-Type": mime, "X-Question": "1", **extra})
                post.return_value.__aenter__.return_value = NS(
                    status=status, content_length=None, headers=headers, content_type=mime,
                    content=NS(iter_chunked=lambda n: chunks(data[:-2], data[-2:])),
                )
                with self.assertRaises(ValueError):
                    await bridge.send("0" * 32, "pcm", VOICE * 20, lambda: True)
            self.assertEqual(post.call_count, 3)

    async def test_invalid_request_never_opens_a_session(self):
        bridge = api.Bridge("100.64.0.23", 8123, object())
        with patch.object(api.aiohttp, "ClientSession") as session:
            for nonce, kind, data in (("A" * 32, "typed", b"ok"), ("0" * 32, "typed", b"x" * 2001),
                                      ("0" * 32, "pcm", b"x"), ("0" * 32, "other", b"x")):
                with self.assertRaises(ValueError):
                    await bridge.send(nonce, kind, data, lambda: True)
            session.assert_not_called()
