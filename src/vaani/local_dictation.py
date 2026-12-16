"""Incremental offline English and Hinglish dictation from the recorder's WAV."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

from . import vad
from .config import Settings
from .groq import GroqError, TranscriptResult
from .romanize import romanize_devanagari
from .stt_chunks import _data_offset

RATE = 16000
CHUNK_BYTES = RATE * 2  # one second of 16-bit mono PCM
POLL_S = 0.04


def local_dictation_enabled() -> bool:
    return os.environ.get("VAANI_DICTATION_STT", "").strip().casefold() == "local"


class LocalDictation:
    def __init__(self, model_dir: Path, logger: logging.Logger):
        self.model_dir = model_dir
        self.logger = logger
        self._lock = threading.Lock()
        self._model = None

    @classmethod
    def configured(cls, logger: logging.Logger) -> LocalDictation | None:
        if not local_dictation_enabled():
            return None
        engine = cls(Settings.from_home().data_dir / "dictation-models", logger)
        threading.Thread(target=engine._preload, name="vaani-local-stt-preload", daemon=True).start()
        return engine

    def _load(self):
        with self._lock:
            if self._model is None:
                from cactus import Whistle, set_threads

                suffix = {"darwin": "dylib", "win32": "dll"}.get(sys.platform, "so")
                library = self.model_dir / f"libcactus.{suffix}"
                weights = self.model_dir / "shruti.cact"
                if not library.is_file() or not weights.is_file():
                    raise GroqError("local_stt", f"Local dictation files missing in {self.model_dir}")
                # Use pre-installed artifacts only, even if the runtime cannot load.
                ctypes.CDLL(str(library))
                os.environ["CACTUS_LIB_PATH"] = str(library)
                os.environ["CACTUS_TELEMETRY"] = "0"
                set_threads(4)
                self._model = Whistle(weights=str(weights))
                self.logger.info("event=local_stt_ready model=shruti")
            return self._model

    def _preload(self) -> None:
        try:
            self._load()
        except Exception as exc:
            self.logger.error("event=local_stt_load_failed detail=%s", type(exc).__name__)

    def start(self, path: Path) -> LiveLocalDictation:
        return LiveLocalDictation(self, path).start()

    def transcribe(self, path: Path, *, cancel: threading.Event) -> TranscriptResult:
        if cancel.is_set():
            raise GroqError("cancelled", "request cancelled")
        started = time.monotonic()
        try:
            result = self._load().transcribe(str(path))
        except GroqError:
            raise
        except Exception as exc:
            raise GroqError("local_stt", f"Local transcription failed ({type(exc).__name__})") from exc
        if cancel.is_set():
            raise GroqError("cancelled", "request cancelled")
        text = romanize_devanagari(result.get("text", "")).strip()
        if not text:
            raise GroqError("local_stt", "Local model returned no text for the recording")
        self.logger.info("event=local_stt_done source=file elapsed=%.2f chars=%d",
                         time.monotonic() - started, len(text))
        return TranscriptResult(text, "local")


class LiveLocalDictation:
    def __init__(self, engine: LocalDictation, path: Path):
        self._engine = engine
        self._path = path
        self._stopped = threading.Event()
        self._aborted = threading.Event()
        self._done = threading.Event()
        self._heard_speech = threading.Event()
        self._text: str | None = None

    def start(self) -> LiveLocalDictation:
        threading.Thread(target=self._run, name="vaani-local-stt", daemon=True).start()
        return self

    def _chunks(self) -> Iterator[object]:
        import numpy as np

        cursor = None
        speech = vad.new_stream()
        unscored = b""
        while not self._aborted.is_set():
            stopped = self._stopped.is_set()
            with self._path.open("rb") as audio:
                if cursor is None and os.fstat(audio.fileno()).st_size >= 44:
                    cursor = _data_offset(self._path)
                if cursor is None:
                    pcm = b""
                else:
                    audio.seek(cursor)
                    pcm = audio.read(CHUNK_BYTES)
            if len(pcm) == CHUNK_BYTES or (stopped and len(pcm) >= 2):
                pcm = pcm[:len(pcm) - len(pcm) % 2]
                cursor += len(pcm)
                if speech is not None and not self._heard_speech.is_set():
                    unscored += pcm
                    whole = len(unscored) // vad.FRAME_BYTES * vad.FRAME_BYTES
                    if whole:
                        speech.feed(unscored[:whole])
                        unscored = unscored[whole:]
                        if vad.has_speech(speech.probs):
                            self._heard_speech.set()
                yield np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
            elif stopped:
                return
            else:
                self._stopped.wait(POLL_S)

    def _run(self) -> None:
        started = time.monotonic()
        try:
            parts = []
            for result in self._engine._load().stream(self._chunks()):
                if result.get("text"):
                    parts.append(result["text"].strip())
            if not self._aborted.is_set():
                self._text = romanize_devanagari(" ".join(parts)).strip()
                self._engine.logger.info("event=local_stt_done source=stream elapsed=%.2f chars=%d",
                                         time.monotonic() - started, len(self._text))
        except Exception as exc:
            if not self._aborted.is_set():
                self._engine.logger.warning("event=local_stt_stream_failed detail=%s", type(exc).__name__)
        finally:
            self._done.set()

    def stop_watching(self, final_path: Path | str | None = None) -> None:
        if final_path is not None:
            self._path = Path(final_path)
        self._stopped.set()

    def has_speech(self) -> bool:
        return self._heard_speech.is_set() or vad.wav_has_speech(self._path)

    def finish(self, final_path: Path | str | None = None, *, timeout: float = 15.0) -> str | None:
        started = time.monotonic()
        self.stop_watching(final_path)
        if not self._done.wait(timeout):
            self.abort()
            raise GroqError("local_stt", "Local dictation did not finish in time")
        self._engine.logger.info("event=local_stt_final_wait seconds=%.2f", time.monotonic() - started)
        return self._text

    def abort(self) -> None:
        self._aborted.set()
        self._stopped.set()
