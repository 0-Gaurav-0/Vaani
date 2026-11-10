import pytest


@pytest.fixture(autouse=True)
def _deterministic_stt_defaults(monkeypatch):
    """Unit-test defaults for the dictation pipeline.

    * Synthetic tones are (correctly) non-speech to Silero, so tests score
      audio with the energy fallback; tests of the real model opt in with
      ``VAANI_VAD=silero``.
    * One transcription model per request (no backup-model race), so request
      counts stay exact; backup-model tests opt in with ``VAANI_STT_ALT_MODEL``.
    """
    monkeypatch.setenv("VAANI_VAD", "energy")
    monkeypatch.setenv("VAANI_STT_ALT_MODEL", "off")
    # Non-English packets stay on Whisper unless a test opts in to Gemini.
    monkeypatch.setenv("VAANI_HINDI_GEMINI", "off")
