import math
import struct
import time
import wave
from pathlib import Path

from vaani import vad
from vaani.groq import GroqError
from vaani.stt_chunks import ChunkedTranscriber, find_cut


def _tone(seconds: float, amp: float = 0.3) -> bytes:
    n = int(16000 * seconds)
    return struct.pack("<%dh" % n, *(int(amp * 32767 * math.sin(i * 0.3)) for i in range(n)))


def _silence(seconds: float) -> bytes:
    return b"\x00\x00" * int(16000 * seconds)


def _wav(path: Path, pcm: bytes) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return path


def _f(seconds: float) -> int:
    return int(round(seconds / vad.FRAME_S))


def _probs(*spans):
    out = []
    for seconds, prob in spans:
        out.extend([prob] * _f(seconds))
    return out


CUT = dict(min_frames=_f(3.0), max_frames=_f(10.0), pause_frames=_f(0.45))


def test_find_cut_waits_for_min_then_cuts_in_pause():
    probs = _probs((1.2, 0.9), (2.0, 0.0), (1.0, 0.9))
    assert find_cut(probs, 0, **CUT) is None  # packets keep >= min audio for context
    probs = _probs((3.2, 0.9), (0.6, 0.0), (1.0, 0.9))
    cut = find_cut(probs, 0, **CUT)
    assert cut is not None and _f(3.2) <= cut <= _f(3.8)


def test_find_cut_ignores_silence_only_pending():
    probs = _probs((3.5, 0.9), (0.6, 0.0), (5.0, 0.0))
    first = find_cut(probs[: _f(4.1)], 0, **CUT)
    assert first is not None
    assert find_cut(probs, first, **CUT) is None  # nothing spoken since the cut


def test_find_cut_forces_cut_past_max_without_pause():
    probs = _probs((11.0, 0.9))
    cut = find_cut(probs, 0, **CUT)
    assert cut is not None and _f(3.0) <= cut <= len(probs)


def _durations(calls):
    out = []
    for p in calls:
        with wave.open(str(p), "rb") as w:
            out.append(round(w.getnframes() / 16000, 1))
    return out


def test_chunker_transcribes_packets_and_tail(tmp_path):
    pcm = _tone(1.2, 0.2) + _silence(0.6) + _tone(1.2, 0.4) + _silence(0.6) + _tone(0.8, 0.6)
    path = _wav(tmp_path / "rec.wav", pcm)
    seen = []

    def transcribe(chunk: Path) -> str:
        seen.append(chunk)
        with wave.open(str(chunk), "rb") as wav:
            count = wav.getnframes()
            peak = max(struct.unpack(f"<{count}h", wav.readframes(count)))
        # Identify packets by audio, regardless of when a worker starts.
        return ("one", "two", "three")[round(peak / (0.2 * 32767)) - 1]

    c = ChunkedTranscriber(
        path, transcribe, min_chunk_s=1.0, max_chunk_s=30, speculate_s=0, overlap_s=0, poll_s=0.01, workers=1
    ).start()
    deadline = time.monotonic() + 3
    while c.chunks < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.chunks == 2
    assert c.finish(path) == "one two three"
    assert not any(p.exists() for p in seen)  # temp chunks cleaned up


def test_chunker_never_uploads_a_packet_without_speech(tmp_path):
    pcm = _tone(1.0) + _silence(3.0) + _tone(1.0)
    path = _wav(tmp_path / "rec.wav", pcm)
    calls = []

    def transcribe(chunk: Path) -> str:
        calls.append(chunk)
        return f"part{len(calls)}"

    c = ChunkedTranscriber(
        path, transcribe, min_chunk_s=0.5, max_chunk_s=30, pause_s=0.3, speculate_s=0, overlap_s=0, poll_s=0.01
    ).start()
    deadline = time.monotonic() + 3
    while c.chunks < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.finish(path) == "part1 part2"
    assert len(calls) == 2  # silent packets were skipped, not sent


def test_short_clip_returns_none_for_normal_path(tmp_path):
    path = _wav(tmp_path / "rec.wav", _tone(2.0))
    c = ChunkedTranscriber(path, lambda p: "x", min_chunk_s=20, speculate_s=0, poll_s=0.01).start()
    time.sleep(0.05)
    assert c.finish(path) is None


def test_failed_packet_falls_back_to_whole_file(tmp_path):
    path = _wav(tmp_path / "rec.wav", _tone(1.2) + _silence(0.6) + _tone(1.0))

    def transcribe(chunk: Path) -> str:
        raise GroqError("network")

    c = ChunkedTranscriber(path, transcribe, min_chunk_s=1.0, speculate_s=0, overlap_s=0, poll_s=0.01).start()
    time.sleep(0.1)
    assert c.finish(path) is None


def test_has_speech_uses_scored_audio(tmp_path):
    path = _wav(tmp_path / "rec.wav", _silence(2.0))
    c = ChunkedTranscriber(path, lambda p: "x", poll_s=0.01).start()
    c.stop_watching(path)
    assert c.has_speech() is False
    c.abort()


def test_speculation_is_the_answer_when_user_stops_after_a_pause(tmp_path):
    path = _wav(tmp_path / "rec.wav", _tone(2.0) + _silence(1.5))
    calls = []

    def transcribe(chunk: Path) -> str:
        calls.append(chunk)
        return "done already"

    c = ChunkedTranscriber(path, transcribe, min_chunk_s=20, speculate_s=1.0, poll_s=0.01).start()
    deadline = time.monotonic() + 3
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.finish(path) == "done already"
    assert len(calls) == 1  # stop did not send the audio again


def test_speculation_dropped_when_user_keeps_talking(tmp_path):
    path = _wav(tmp_path / "rec.wav", _tone(2.0) + _silence(1.5))
    calls = []

    def transcribe(chunk: Path) -> str:
        calls.append(chunk)
        return "stale"

    c = ChunkedTranscriber(path, transcribe, min_chunk_s=20, speculate_s=1.0, poll_s=0.01).start()
    deadline = time.monotonic() + 3
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    with open(path, "ab") as fh:  # the user speaks again after the pause
        fh.write(_tone(1.0))
    # Short clip and the speculation is stale: the caller transcribes the file.
    assert c.finish(path) is None


def test_completed_speculation_is_reused_before_a_long_tail(tmp_path):
    path = _wav(tmp_path / "rec.wav", _tone(2.0) + _silence(1.5))
    durations = []
    texts = iter(("first phrase", "rest of the dictation"))

    def transcribe(chunk: Path) -> str:
        durations.extend(_durations([chunk]))
        return next(texts)

    c = ChunkedTranscriber(path, transcribe, min_chunk_s=20, speculate_s=1.0)
    c._feed()
    c._speculate()
    assert c._spec.future.result(timeout=3) == "first phrase"
    with path.open("ab") as fh:
        fh.write(_tone(5.5))
    assert c.finish(path) == "first phrase rest of the dictation"
    assert len(durations) == 2
    assert 5.4 <= durations[1] <= 7.1  # tail including the pause, with no repeated prefix speech


def test_overlap_remainder_cuts_words_already_transcribed():
    from vaani.stt_chunks import overlap_remainder

    prev = "then give it the correct answer and then from it it will learn is that even possible"
    heard = "ect answer and then from it it will learn is that even possible or not"
    assert overlap_remainder(prev, heard) == "or not"
    assert overlap_remainder(prev, "or not?") is None  # nothing to align: not trusted
    assert overlap_remainder(prev, "something completely different here") is None
    assert overlap_remainder(prev, "it will learn is that even possible") is None  # nothing new


def _short_packet_setup(tmp_path, monkeypatch, overlap_answer):
    from concurrent.futures import Future

    from vaani.stt_chunks import FRAME_BYTES, FRAME_S

    path = _wav(tmp_path / "rec.wav", _tone(8.0) + _tone(1.0))
    c = ChunkedTranscriber(path, lambda p: "x", speculate_s=0)
    c._feed()
    done = Future()
    done.set_result("then give it the correct answer and then from it it will learn is that even possible")
    split = int(round(8.0 / FRAME_S))
    c._futures, c._bounds = [done], [(0, split)]
    sends = []

    def fake_send(pcm, probs, label, context=None):
        sends.append((label, len(pcm), context))
        return overlap_answer if label.endswith("+overlap") else "alone answer"

    monkeypatch.setattr(c, "_send", fake_send)
    pcm = c._read(split * FRAME_BYTES)
    return c, pcm, list(c.probs[split:]), sends, FRAME_BYTES, FRAME_S


def test_short_packet_is_heard_with_previous_audio(tmp_path, monkeypatch):
    c, pcm, probs, sends, fb, fs = _short_packet_setup(
        tmp_path, monkeypatch, "answer and then from it it will learn is that even possible or not"
    )
    assert c._transcribe_packet(pcm, probs, "1", 1) == "or not"
    assert sends == [("1+overlap", len(pcm) + int(round(6.0 / fs)) * fb, None)]


def test_unaligned_overlap_falls_back_to_packet_with_text_context(tmp_path, monkeypatch):
    c, pcm, probs, sends, _fb, _fs = _short_packet_setup(tmp_path, monkeypatch, "Понятно")
    assert c._transcribe_packet(pcm, probs, "1", 1) == "alone answer"
    assert [s[0] for s in sends] == ["1+overlap", "1"]
    assert sends[1][2].endswith("is that even possible")  # previous text as context
