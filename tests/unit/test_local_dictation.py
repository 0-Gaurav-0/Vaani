import logging
import threading
import wave
from types import SimpleNamespace

import pytest

from vaani.controller import Controller
from vaani.local_dictation import LocalDictation
from vaani.types import AppState


@pytest.mark.parametrize(("mode", "expected"), [
    ("smart", "please send it on wednesday"),
    ("literal", "please send it on tuesday oh no i mean wednesday"),
])
def test_local_dictation_streams_before_release_without_cloud(tmp_path, mode, expected):
    path = tmp_path / "recording.wav"
    pcm = b"\x01\x20\xff\xdf" * 8_000  # one second of 16 kHz PCM
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)

    first_chunk = threading.Event()
    chunk_sizes = []
    delivered = []

    class Model:
        def stream(self, chunks):
            for chunk in chunks:
                chunk_sizes.append(len(chunk))
                if len(chunk_sizes) == 1:
                    first_chunk.set()
                    yield {"text": "please send it on tuesday"}
                else:
                    yield {"text": "", "pending": "oh no i mean wednesday"}
            yield {"text": "oh no i mean wednesday"}

    local = LocalDictation(tmp_path, logging.getLogger("test"))
    local._model = Model()
    audio = SimpleNamespace(path=path, duration_seconds=1.5)

    def cloud_called(*args, **kwargs):
        pytest.fail("Local dictation must not use a cloud key or transport")

    controller = Controller(
        recorder=SimpleNamespace(start=lambda: audio, stop=lambda: audio, cleanup=lambda: None),
        groq=SimpleNamespace(warm=cloud_called, transcribe=cloud_called, transcribe_hinglish=cloud_called),
        delivery=SimpleNamespace(deliver=lambda text: delivered.append(text) or "paste_dispatched"),
        history=SimpleNamespace(insert=lambda **row: None),
        key_provider=cloud_called,
        local_stt=local,
        amplitude_path=tmp_path / "amplitude",
    )
    assert controller.trigger(mode)
    assert first_chunk.wait(5)
    assert controller.state == AppState.RECORDING and not delivered
    with path.open("ab") as output:
        output.write(pcm[:16_000])
    assert controller.stop()
    controller._worker.join(5)
    assert controller.state == AppState.IDLE
    assert chunk_sizes == [16_000, 8_000]
    assert delivered == [expected]
