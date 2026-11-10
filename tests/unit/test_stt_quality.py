"""Dictation quality fixes from the 2026-11-10 RCA (junk text, model backup)."""
import json
import threading
import time
import wave

import httpx

from vaani.groq import GroqClient, TranscriptResult, collapse_repeats, guard_transcription


def test_foreign_subtitle_credit_removed_inside_dictation():
    text = "it will reset at the end of the month Undertekster av Amara.org-gemenskapen or it will give a user"
    assert guard_transcription(text) == "it will reset at the end of the month or it will give a user"


def test_foreign_junk_alone_is_rejected():
    assert guard_transcription("Takk for ating med") is None
    assert guard_transcription("Undertekster av Amara.org-gemenskapen") is None
    assert guard_transcription("Untertitel im Auftrag des ZDF") is None


def test_english_subtitles_word_survives():
    text = "let's make a video with proper subtitles and AI voice in background"
    assert guard_transcription(text) == text


def test_collapse_repeats():
    assert collapse_repeats("and they won't and they won't and they won't") == "and they won't"
    assert collapse_repeats("I said no no no to that") == "I said no no no to that"
    assert collapse_repeats("we can do it, we can do it") == "we can do it, we can do it"


def _client(fake):
    c = GroqClient(sleep=lambda _: None)
    c.transcribe = fake  # type: ignore[method-assign]
    return c


def _wav(tmp_path):
    p = tmp_path / "a.wav"
    p.write_bytes(b"RIFF")
    return p


def test_mislabeled_english_is_kept_without_hindi_retry(tmp_path):
    seen = []

    def fake(audio, key, *, language=None, prompt=None, **_):
        seen.append((language, prompt))
        return TranscriptResult("so this is the way we should do the warm up", "norwegian nynorsk")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert seen == [(None, None)]  # no prompted Hindi retry (prompt echoes came from it)
    assert out.text == "so this is the way we should do the warm up"


def test_one_word_noise_under_foreign_label_is_dropped(tmp_path):
    calls = []

    def fake(audio, key, *, language=None, **_):
        calls.append(language)
        return TranscriptResult("Kjell", "norwegian nynorsk")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert out.text == "" and calls == [None]


# ---- backup model (separate Groq quota) --------------------------------------

def _audio(tmp_path):
    p = tmp_path / "speech-a.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x00" * 16000)
    return p


def _model_of(request: httpx.Request) -> str:
    body = request.content.decode("latin-1")
    marker = 'name="model"\r\n\r\n'
    i = body.index(marker) + len(marker)
    return body[i : body.index("\r\n", i)]


def test_backup_model_answers_when_primary_hits_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("VAANI_STT_ALT_MODEL", "whisper-large-v3-turbo")
    seen = []

    def handler(request):
        model = _model_of(request)
        seen.append(model)
        if model == "whisper-large-v3":
            return httpx.Response(429, json={"error": "rate"})
        return httpx.Response(200, json={"text": "hello there", "language": "english"})

    c = GroqClient(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    out = c.transcribe(_audio(tmp_path), "k", language=None, prompt=None)
    assert out.text == "hello there"
    assert seen[0] == "whisper-large-v3" and seen[-1] == "whisper-large-v3-turbo"


def test_backup_model_races_a_slow_primary(tmp_path, monkeypatch):
    monkeypatch.setenv("VAANI_STT_ALT_MODEL", "whisper-large-v3-turbo")
    monkeypatch.setenv("VAANI_STT_HEDGE_S", "0.05")
    release = threading.Event()

    def handler(request):
        if _model_of(request) == "whisper-large-v3":
            release.wait(2.0)
            return httpx.Response(200, json={"text": "slow", "language": "english"})
        return httpx.Response(200, json={"text": "fast", "language": "english"})

    c = GroqClient(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    started = time.monotonic()
    out = c.transcribe(_audio(tmp_path), "k", language=None, prompt=None)
    release.set()
    assert out.text == "fast"
    assert time.monotonic() - started < 1.5


def test_non_english_backup_answer_waits_for_primary(tmp_path, monkeypatch):
    monkeypatch.setenv("VAANI_STT_ALT_MODEL", "whisper-large-v3-turbo")
    monkeypatch.setenv("VAANI_STT_HEDGE_S", "0.05")

    def handler(request):
        if _model_of(request) == "whisper-large-v3":
            time.sleep(0.3)
            return httpx.Response(200, json={"text": "मुझे कल बताना", "language": "hindi"})
        return httpx.Response(200, json={"text": "mujhe kal batana garbled", "language": "hindi"})

    c = GroqClient(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    out = c.transcribe(_audio(tmp_path), "k", language=None, prompt=None)
    assert out.text == "मुझे कल बताना"


def test_backup_off_sends_one_request(tmp_path):
    seen = []

    def handler(request):
        seen.append(_model_of(request))
        return httpx.Response(200, json={"text": "ok", "language": "english"})

    c = GroqClient(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    assert c.transcribe(_audio(tmp_path), "k", language=None, prompt=None).text == "ok"
    assert seen == ["whisper-large-v3"]
