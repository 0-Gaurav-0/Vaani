import logging
import threading
import wave

import numpy as np
import pytest

from vaani import parakeet
from vaani.local_chunks import LocalChunker, _Heard, join_heard, join_pieces
from vaani.local_dictation import PARAKEET_FILES, LocalDictation
from vaani.parakeet import Decoded
from vaani.session_archive import SessionArchive
from vaani.vad import FRAME_SAMPLES

LOG = logging.getLogger("test")
FRAMES_PER_S = parakeet.RATE / FRAME_SAMPLES


def speech(seconds, level=8000):
    return np.full(int(seconds * parakeet.RATE), level, "<i2")


def silence(seconds):
    return np.zeros(int(seconds * parakeet.RATE), "<i2")


class Loudness:
    """Stands in for Silero: loud is speech."""

    reliable = True

    def __init__(self):
        self.probs = []

    def feed(self, pcm):
        frames = np.frombuffer(pcm, "<i2").reshape(-1, FRAME_SAMPLES)
        self.probs.extend(float(p) for p in (np.abs(frames).mean(1) > 100))


class Model:
    """Says one word per call, at the start of the new audio; the score is scripted."""

    def __init__(self, scores=()):
        self.scores = list(scores)
        self.calls = []

    def warm(self):
        pass

    def decode(self, audio):
        self.calls.append(audio)
        return Decoded([f"\u2581w{len(self.calls)}"], [-0.1], [len(audio) / parakeet.RATE - 0.1], np.zeros((1, 1)))

    def english_score(self, decoded, start_s=0.0):
        self.offset = start_s
        return self.scores.pop(0) if self.scores else 1.0


@pytest.fixture
def make(tmp_path):
    def build(*parts, scores=(), archive=None, hinglish=lambda audio: "haan", cancel=None):
        path = tmp_path / "recording.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, parakeet.RATE, 0, "NONE", "not compressed"))
            wav.writeframes(np.concatenate(parts).tobytes())
        model = Model(scores)
        chunker = LocalChunker(
            path, lambda: model, hinglish, cancel=cancel or threading.Event(), logger=LOG,
            archive=archive, stream_factory=Loudness,
        )
        chunker._feed()
        return chunker, model

    return build


def cut(chunker, *seconds):
    for second in seconds:
        frame = int(second * FRAMES_PER_S)
        chunker._submit(chunker._cut, frame)
        chunker._cut = frame


def test_next_packet_hears_three_seconds_before_it_without_repeating_words(make):
    chunker, model = make(speech(10))
    cut(chunker, 5)
    assert chunker.finish() == "w1 w2"
    assert len(model.calls[1]) / parakeet.RATE == pytest.approx(3 + 5, abs=0.1)
    assert model.offset == 3.0


def test_pause_result_is_reused_at_release(make):
    chunker, model = make(speech(2), silence(0.5))
    chunker._speculate()
    chunker._speculate()  # same pause: no second request
    assert chunker.finish() == "w1"
    assert len(model.calls) == 1


def test_speech_after_the_pause_is_not_lost(make):
    chunker, model = make(speech(2), silence(0.5))
    chunker._speculate()
    with chunker.path.open("ab") as out:
        out.write(speech(1).tobytes())
    assert chunker.finish()
    assert len(model.calls[-1]) / parakeet.RATE == pytest.approx(3.5, abs=0.1)


def test_doubtful_score_follows_the_packets_before_it(make):
    chunker, _ = make(speech(15), scores=[0.9, 0.8, -0.2])
    cut(chunker, 5, 10)
    [p.future.result() for p in chunker._pieces]
    assert "haan" not in chunker.finish()


def test_doubtful_first_packet_is_english(make):
    chunker, _ = make(speech(2), scores=[-0.1])
    assert chunker.finish() == "w1"


def test_clear_score_switches_language_at_once(make):
    chunker, _ = make(speech(15), scores=[0.9, 0.8, -0.9])
    cut(chunker, 5, 10)
    assert chunker.finish() == "w1 w2 haan"


def test_settled_hinglish_skips_the_check_after_release(make):
    chunker, model = make(speech(15), scores=[-0.9, -0.9])
    cut(chunker, 5, 10)
    [p.future.result() for p in chunker._pieces]
    assert chunker.finish() == "haan haan haan"
    assert len(model.calls) == 2


def test_failed_packet_returns_none_so_the_caller_can_fall_back(make):
    def broken(audio):
        raise RuntimeError("no model")

    chunker, _ = make(speech(3), scores=[-1.0], hinglish=broken)
    assert chunker.finish() is None and not chunker.heard_no_words


def test_noise_without_words_is_reported_and_not_a_failure(make):
    chunker, _ = make(speech(3), scores=[-1.0], hinglish=lambda audio: "")
    assert chunker.finish() is None and chunker.heard_no_words


def test_cancelled_recording_returns_nothing(make):
    cancel = threading.Event()
    cancel.set()
    chunker, model = make(speech(3), cancel=cancel)
    assert chunker.finish() is None and not model.calls


def test_audio_and_text_are_archived(make, tmp_path):
    archive = SessionArchive(tmp_path / "sessions", logger=LOG)
    chunker, _ = make(speech(8), archive=archive)
    cut(chunker, 5)
    chunker.finish()
    for thread in threading.enumerate():
        if thread.name == "vaani-stt-archive":
            thread.join(5)
    assert (archive.directory / "transcript.txt").read_text() == "[000] w1\n[001] w2\n"
    assert len(list(archive.directory.glob("chunk-*"))) == 2


def english(seconds, *words):
    return _Heard("", np.zeros(int(seconds * parakeet.RATE)), words=list(words))


def test_word_cut_in_half_is_taken_from_the_next_packet():
    assert join_heard([
        english(5, (4.0, "give"), (4.4, "a"), (4.8, "come")),
        english(3, (-1.0, "give"), (-0.55, "a"), (-0.2, "complete"), (0.5, "text.")),
    ]) == "give a complete text."


def test_full_stop_at_a_thinking_pause_is_dropped():
    assert join_heard([
        english(5, (3.0, "after"), (3.4, "you"), (3.8, "fixed.")),
        english(3, (-1.6, "you"), (-1.2, "fixed"), (0.3, "the"), (0.6, "bug.")),
    ]) == "after you fixed the bug."


def test_same_word_at_another_time_is_not_a_join():
    assert join_heard([
        english(5, (1.0, "the"), (4.0, "cat")),
        english(3, (0.4, "the"), (0.8, "dog")),
    ]) == "the cat the dog"


def test_sentence_after_a_join_starts_with_a_capital():
    assert join_heard([
        english(5, (4.0, "done."), (4.5, "not")),
        english(3, (-0.5, "not"), (0.4, "that")),
    ]) == "done. Not that"


def test_hinglish_between_english_packets_keeps_all_words():
    assert join_heard([
        english(5, (4.0, "okay")),
        _Heard("haan bhai", np.zeros(3 * parakeet.RATE), hinglish=True),
        english(3, (-1.0, "hum"), (0.2, "thanks")),
    ]) == "okay haan bhai thanks"


def test_swift_loads_while_the_user_talks_and_is_released_when_idle(tmp_path, monkeypatch):
    import types

    install(tmp_path)
    (tmp_path / "swift").mkdir()
    (tmp_path / "swift/model.bin").write_bytes(b"x")
    loaded = threading.Event()
    module = types.ModuleType("vaani.swift")
    module.Swift = lambda directory: loaded.set() or object()
    monkeypatch.setitem(__import__("sys").modules, "vaani.swift", module)
    engine = LocalDictation(tmp_path, LOG)
    engine._parakeet = Model()
    chunker = engine.start(tmp_path / "recording.wav", cancel=threading.Event())
    try:
        assert loaded.wait(5)
    finally:
        chunker.abort()
        engine._swift_timer.cancel()
    with engine._swift_lock:
        assert engine._swift is not None
    engine._release_idle_swift()
    assert engine._swift is not None
    engine._swift_used -= 3600
    engine._release_idle_swift()
    assert engine._swift is None


@pytest.mark.parametrize(("texts", "joined"), [
    (["send it", ". Then call"], "send it. Then call"),
    (["Done.", ". Next"], "Done. Next"),
    (["", "one", "", "two"], "one two"),
])
def test_join_pieces(texts, joined):
    assert join_pieces(texts) == joined


def test_performance_cores_of_a_hybrid_cpu(tmp_path):
    (tmp_path / "cpu_core").mkdir()
    (tmp_path / "cpu_core/cpus").write_text("0-3\n")
    for cpu, siblings in enumerate(("0-1", "0-1", "2-3", "2-3")):
        topology = tmp_path / f"system/cpu/cpu{cpu}/topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(siblings)
    assert parakeet.performance_cores(tmp_path) == [{0, 1}, {2, 3}]
    assert parakeet.performance_cores(tmp_path / "none") == []


def install(tmp_path):
    (tmp_path / "parakeet").mkdir()
    for name in PARAKEET_FILES:
        (tmp_path / "parakeet" / name).write_bytes(b"x")


def test_shruti_can_be_forced(tmp_path, monkeypatch):
    install(tmp_path)
    assert LocalDictation(tmp_path, LOG)._use_parakeet
    monkeypatch.setenv("VAANI_LOCAL_MODEL", "shruti")
    assert not LocalDictation(tmp_path, LOG)._use_parakeet


def test_broken_parakeet_files_switch_to_shruti(tmp_path):
    install(tmp_path)
    engine = LocalDictation(tmp_path, LOG)
    with pytest.raises(Exception):
        engine._load_parakeet()
    assert not engine._use_parakeet


def test_controller_pastes_nothing_when_no_words_were_heard(tmp_path):
    from types import SimpleNamespace

    from vaani.controller import Controller
    from vaani.types import AppState

    path = tmp_path / "recording.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, parakeet.RATE, 0, "NONE", "not compressed"))
        wav.writeframes(speech(1).tobytes())
    audio = SimpleNamespace(path=path, duration_seconds=1.0)
    delivered = []
    chunker = SimpleNamespace(
        stop_watching=lambda path: None, has_speech=lambda: True, finish=lambda path: None,
        abort=lambda: None, heard_no_words=True,
    )

    def second_model(*args, **kwargs):
        pytest.fail("the fallback model must not guess")

    controller = Controller(
        recorder=SimpleNamespace(start=lambda: audio, stop=lambda: audio, cleanup=lambda: None),
        groq=SimpleNamespace(), delivery=SimpleNamespace(deliver=delivered.append),
        history=SimpleNamespace(insert=lambda **row: None), key_provider=lambda: "",
        local_stt=SimpleNamespace(start=lambda *a, **k: chunker, transcribe=second_model),
        amplitude_path=tmp_path / "amplitude",
    )
    assert controller.trigger("smart")
    assert controller.stop()
    controller._worker.join(5)
    assert controller.state == AppState.IDLE and not delivered
