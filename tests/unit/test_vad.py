import math
import struct
import wave

import pytest

from vaani import vad


def _frames(seconds: float) -> int:
    return int(round(seconds / vad.FRAME_S))


def _probs(*spans):
    """spans: (seconds, prob) pairs → per-frame probabilities."""
    out = []
    for seconds, prob in spans:
        out.extend([prob] * _frames(seconds))
    return out


def test_plan_none_without_speech():
    assert vad.plan(_probs((5.0, 0.02), (0.06, 0.9), (5.0, 0.02))) is None


def test_plan_keeps_quiet_trailing_word_edges():
    # Speech, then a soft word ending (0.2-0.4), then silence: the soft part
    # stays, plus the trailing pad.
    probs = _probs((2.0, 0.0), (3.0, 0.95), (0.5, 0.3), (4.0, 0.01))
    speech = vad.plan(probs)
    assert speech is not None
    start, end = speech.keep[0]
    assert start * vad.FRAME_S == pytest.approx(2.0 - vad.LEAD_PAD_S, abs=0.05)
    assert end * vad.FRAME_S >= 2.0 + 3.0 + 0.5 + vad.TRAIL_PAD_S - 0.05


def test_plan_collapses_long_pause_but_keeps_short_one():
    probs = _probs((1.0, 0.9), (0.6, 0.0), (1.0, 0.9), (6.0, 0.0), (1.0, 0.9))
    speech = vad.plan(probs)
    assert speech is not None
    assert len(speech.keep) == 2  # short 0.6 s pause kept, 6 s pause cut
    gap = speech.keep[1][0] - speech.keep[0][1]
    assert gap * vad.FRAME_S == pytest.approx(6.0 - vad.LEAD_PAD_S - vad.TRAIL_PAD_S, abs=0.1)
    assert speech.removed_s == pytest.approx(gap * vad.FRAME_S, abs=0.01)


def test_plan_unreliable_scores_never_remove_audio():
    probs = _probs((1.0, 1.0), (6.0, 0.0), (1.0, 1.0))
    speech = vad.plan(probs, reliable=False)
    assert speech is not None and speech.keep == ((0, len(probs)),)


def test_apply_keeps_partial_last_frame():
    pcm = bytes(range(256)) * 8 + b"\x01\x02"  # 2 frames + 2 extra bytes
    speech = vad.SpeechPlan(((1, 2),), 2, 1.0)
    out = vad.apply(pcm, speech)
    assert out == pcm[vad.FRAME_BYTES :]


def _wav(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return path


def test_wav_has_speech_energy_fallback(tmp_path):
    silent = _wav(tmp_path / "s.wav", b"\x00\x00" * 16000)
    n = 16000
    tone = struct.pack("<%dh" % n, *(int(9000 * math.sin(i * 0.3)) for i in range(n)))
    loud = _wav(tmp_path / "t.wav", tone)
    assert vad.wav_has_speech(silent) is False
    assert vad.wav_has_speech(loud) is True
    assert vad.wav_has_speech(tmp_path / "missing.wav") is True  # unreadable: send it


def test_vad_off_keeps_everything(monkeypatch):
    monkeypatch.setenv("VAANI_VAD", "off")
    assert vad.new_stream() is None
    assert vad.score(b"\x00" * 4096) is None


def test_silero_model_scores_silence_low(monkeypatch):
    pytest.importorskip("onnxruntime")
    monkeypatch.setenv("VAANI_VAD", "silero")
    stream = vad.new_stream()
    assert isinstance(stream, vad.SileroStream)
    probs = stream.feed(b"\x00\x00" * 16000)  # 1 s of digital silence
    assert len(probs) == 16000 // vad.FRAME_SAMPLES
    assert max(probs) < 0.2
    # Incremental feeding keeps state: more frames append to the same list.
    stream.feed(b"\x00\x00" * 1024)
    assert len(stream.probs) == len(probs) + 2
