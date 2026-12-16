"""Incremental offline English and Hinglish dictation from the recorder's WAV."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from pathlib import Path
from .config import Settings
from .groq import GroqError, TranscriptResult
from .romanize import romanize_devanagari
from .stt_chunks import ChunkedTranscriber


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

    def start(self, path: Path, *, cancel: threading.Event) -> ChunkedTranscriber:
        def transcribe(chunk: Path) -> str:
            return self.transcribe(chunk, cancel=cancel).text

        # Bounded whole-packet inference stays ahead on CPU. The native
        # rolling stream repeatedly decoded earlier audio and fell behind.
        return ChunkedTranscriber(
            path,
            transcribe,
            min_chunk_s=3.2,
            max_chunk_s=8.0,
            speculate_s=0,
            overlap_s=2.0,
            workers=1,
            logger=self.logger,
        ).start()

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
