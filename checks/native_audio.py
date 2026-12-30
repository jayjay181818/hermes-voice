"""Offline native compatibility check. Never creates a Core instance or fetches packages."""
from importlib import metadata, util
from pathlib import Path
import sys

REQUIRED = {
    'homeassistant': '2026.12.3',
    'pymicro-vad': '1.0.1',
    'pyspeex-noise': '1.0.2',
    'aioesphomeapi': '46.30.0',
    'probatio': '0.13.0',
    'aiohttp': '3.14.5',
}


def check_packages(version=metadata.version):
    for name, expected in REQUIRED.items():
        try:
            installed = version(name)
        except metadata.PackageNotFoundError:
            raise SystemExit('HOLD: missing ' + name) from None
        if installed != expected:
            raise SystemExit('HOLD: incompatible ' + name)


def main():
    if not (sys.flags.isolated and sys.dont_write_bytecode and sys.version_info >= (3, 14, 2)):
        raise SystemExit('HOLD: use isolated Python 3.14.2+ with -IB')
    check_packages()
    from homeassistant.components.assist_pipeline.audio_enhancer import MicroVadSpeexEnhancer
    from homeassistant.components.assist_pipeline.default_pipeline import _DefaultPipelineProcessor
    from homeassistant.components.assist_pipeline.models import AudioSettings, PipelineEventType
    from homeassistant.components.assist_pipeline.const import WAKE_WORD_COOLDOWN
    from pymicro_vad import MicroVad
    from types import SimpleNamespace

    source = Path(__file__).resolve().parents[1] / 'custom_components' / 'hermes_conversation' / 'vad.py'
    spec = util.spec_from_file_location('private_vad', source)
    gate = util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    gate.check_detector(MicroVad)
    engine = MicroVadSpeexEnhancer(0, 1, True)
    for n in range(100):
        sample = engine.enhance_chunk(bytes(gate.FRAME), n * 10)
    if len(sample.audio) != gate.FRAME or not 0 <= sample.speech_probability <= 1:
        raise SystemExit('HOLD: unexpected native output')
    events = []
    host = SimpleNamespace(audio_settings=AudioSettings(), process_event=events.append)
    processor = _DefaultPipelineProcessor(host)
    processor._async_stt_vad_start(14110)
    processor._async_stt_vad_end(16500)
    if WAKE_WORD_COOLDOWN != 2 or [(event.type, event.data) for event in events] != [
        (PipelineEventType.STT_VAD_START, {'timestamp': 14110}),
        (PipelineEventType.STT_VAD_END, {'timestamp': 16500}),
    ]:
        raise SystemExit('HOLD: unexpected event contract')
    print('PASS: native silence frames, Speex, processor event interface and cooldown only')


if __name__ == '__main__':
    main()
