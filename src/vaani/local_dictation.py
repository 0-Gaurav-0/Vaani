"""Incremental offline English and Hinglish dictation from the recorder's WAV.

With Parakeet installed (``dictation-models/parakeet``), it writes English and
decides the language, and Whisper Swift (``dictation-models/swift``) writes
Hinglish. Shruti does both jobs when Parakeet is missing or fails, or when
``VAANI_LOCAL_MODEL=shruti`` is set.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Settings
from .groq import GroqError, TranscriptResult
from .romanize import romanize_devanagari
from .session_archive import SessionArchive
from .stt_chunks import ChunkedTranscriber

if TYPE_CHECKING:
    import numpy as np

    from .parakeet import Parakeet
    from .swift import Swift

# Swift holds about 200 MB; give it back when the user stops dictating.
SWIFT_IDLE_S = 15 * 60
PARAKEET_FILES = ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt", "language.npz")


def local_dictation_enabled() -> bool:
    return os.environ.get("VAANI_DICTATION_STT", "").strip().casefold() == "local"


class LocalDictation:
    def __init__(self, model_dir: Path, logger: logging.Logger):
        self.model_dir = model_dir
        self.logger = logger
        self._lock = threading.Lock()
        self._model = None
        self._parakeet: Parakeet | None = None
        self._parakeet_dir = model_dir / "parakeet"
        self._use_parakeet = (
            os.environ.get("VAANI_LOCAL_MODEL", "").strip().casefold() != "shruti"
            and all((self._parakeet_dir / name).is_file() for name in PARAKEET_FILES)
        )
        self._swift = None
        self._swift_used = 0.0
        self._swift_timer: threading.Timer | None = None
        self._swift_lock = threading.Lock()  # loading Swift must not hold up English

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
            self._load_parakeet() if self._use_parakeet else self._load()
        except Exception as exc:
            self.logger.error("event=local_stt_load_failed detail=%s", type(exc).__name__)

    def _load_parakeet(self) -> Parakeet:
        with self._lock:
            if self._parakeet is None:
                try:
                    from .parakeet import Parakeet

                    self._parakeet = Parakeet(self._parakeet_dir)
                except Exception:
                    self._use_parakeet = False  # later dictations go straight to Shruti
                    raise
                self.logger.info("event=local_stt_ready model=parakeet")
            return self._parakeet

    def _load_swift(self) -> Swift | None:
        directory = self.model_dir / "swift"
        if not (directory / "model.bin").is_file():
            return None
        with self._swift_lock:
            self._swift_used = time.monotonic()
            if self._swift is None:
                from .swift import Swift

                self._swift = Swift(directory)
                self.logger.info(
                    "event=local_stt_ready model=swift elapsed=%.2f", time.monotonic() - self._swift_used
                )
            return self._swift

    def _preload_swift(self) -> None:
        try:
            self._load_swift()
        except Exception as exc:
            self.logger.warning("event=local_stt_load_failed model=swift detail=%s", type(exc).__name__)

    def _write_hinglish(self, audio: np.ndarray) -> str:
        swift = self._load_swift()
        if swift is None:
            text = self._load().transcribe(audio, language="hi").get("text", "")
        else:
            text = swift.transcribe(audio)
        return romanize_devanagari(text).strip()

    def _release_idle_swift(self) -> None:
        with self._swift_lock:
            if time.monotonic() - self._swift_used >= SWIFT_IDLE_S:
                self._swift = None

    def start(
        self, path: Path, *, cancel: threading.Event, archive: SessionArchive | None = None
    ) -> ChunkedTranscriber:
        if self._use_parakeet:
            # Load while the user talks: after release it took 1.1 s.
            threading.Thread(target=self._preload_swift, name="vaani-swift-preload", daemon=True).start()
            if self._swift_timer is not None:
                self._swift_timer.cancel()
            self._swift_timer = threading.Timer(SWIFT_IDLE_S + 1, self._release_idle_swift)
            self._swift_timer.daemon = True
            self._swift_timer.start()
            from .local_chunks import LocalChunker

            return LocalChunker(
                path, self._load_parakeet, self._write_hinglish,
                cancel=cancel, logger=self.logger, archive=archive,
            ).start()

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
            archive=archive,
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
