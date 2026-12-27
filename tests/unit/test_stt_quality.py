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


def test_short_final_words_under_foreign_label_are_kept(tmp_path):
    """Regression: the last packet "Or not?" was labelled Portuguese and dropped."""
    calls = []

    def fake(audio, key, *, language=None, **_):
        calls.append(language)
        return TranscriptResult("Or not?", "portuguese")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert out.text == "Or not?" and calls == [None]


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


# ---- packets Whisper does not label English go to Gemini ----------------------

def _gemini_on(monkeypatch, result=None, error=None):
    from vaani.groq import GroqError as _GE

    monkeypatch.setenv("VAANI_HINDI_GEMINI", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls = []

    def fake_gemini(path, key, **kw):
        calls.append(kw.get("timeout_s"))
        if error:
            raise _GE(error)
        return TranscriptResult(result, "gemini")

    monkeypatch.setattr("vaani.gemini_stt.transcribe_with_gemini", fake_gemini)
    return calls


def test_english_misread_as_marathi_uses_gemini_english(tmp_path, monkeypatch):
    calls = _gemini_on(monkeypatch, result="The thing with that is that we need to consider the pricing first.")

    def fake(audio, key, *, language=None, prompt=None, **_):
        return TranscriptResult("जब आप परिचित करना नहीं है", "marathi")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    # guard_transcription drops the final period, as for every packet.
    assert out.text == "The thing with that is that we need to consider the pricing first"
    assert out.language == "en" and calls == [10.0]


def test_hindi_packet_uses_gemini_hinglish(tmp_path, monkeypatch):
    _gemini_on(monkeypatch, result="Pata nahi yaar ye sahi se kaam kar raha hai ki nahi. Dekhna padega ye toh.")
    seen = []

    def fake(audio, key, *, language=None, prompt=None, **_):
        seen.append(language)
        return TranscriptResult("पता नहीं यह सही से काम कर रहा है", "hindi")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert out.text.startswith("Pata nahi yaar") and out.language == "hi"
    assert seen == [None]  # no Whisper Hindi retry when Gemini answered


def test_gemini_failure_falls_back_to_whisper_path(tmp_path, monkeypatch):
    _gemini_on(monkeypatch, error="network")
    seen = []

    def fake(audio, key, *, language=None, prompt=None, **_):
        seen.append(language)
        return TranscriptResult("मुझे कल की मीटिंग के बारे में बताओ", "hindi")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert out.text and seen[0] is None and "hi" in seen  # old codemix retry ran


def test_english_packet_never_calls_gemini(tmp_path, monkeypatch):
    calls = _gemini_on(monkeypatch, result="should not be used")

    def fake(audio, key, *, language=None, **_):
        return TranscriptResult("Can you check the dashboard today?", "english")

    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k")
    assert out.text == "Can you check the dashboard today?" and calls == []


# ---- previous packet's text as Whisper context ---------------------------------

def test_context_prompt_uses_english_tail_only():
    from vaani.groq import context_prompt

    assert context_prompt(None) is None
    assert context_prompt("mujhe kal ki meeting ke baare mein batao yaar") is None  # Hinglish
    long = "we should check this with the team and then decide " * 6 + "is that even possible"
    out = context_prompt(long)
    assert out.endswith("is that even possible") and len(out) <= 200 and not out.startswith(" ")


def test_echoes_context():
    from vaani.groq import echoes_context

    prompt = "then give it the correct answer and then from it it will learn is that even possible"
    assert echoes_context("it will learn is that even possible", prompt)
    assert not echoes_context("or not?", prompt)
    assert not echoes_context("so we should fix that as well today", prompt)


def test_packet_context_is_sent_and_echo_is_retried(tmp_path):
    seen = []

    def fake(audio, key, *, language=None, prompt=None, **_):
        seen.append(prompt)
        if prompt:
            return TranscriptResult("it will learn is that even possible", "english")  # echo
        return TranscriptResult("or not?", "russian")

    ctx = "then give it the correct answer and then from it it will learn is that even possible"
    out = _client(fake).transcribe_hinglish(_wav(tmp_path), "k", context=ctx)
    assert seen == [ctx, None]
    assert out.text == "or not?"
