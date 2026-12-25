"""Whisper Hindi2Hinglish Swift: writes Hinglish in Roman letters, offline."""
from __future__ import annotations

from pathlib import Path

import numpy as np

from .parakeet import RATE, on_cpus, performance_cores


class Swift:
    def __init__(self, directory: Path):
        from faster_whisper import WhisperModel
        from faster_whisper.tokenizer import Tokenizer

        self._cpus = set().union(*performance_cores())
        with on_cpus(self._cpus):  # its worker threads inherit this
            self._model = WhisperModel(
                str(directory), device="cpu", compute_type="int8", cpu_threads=2, local_files_only=True
            )
        # Swift was trained to write Hinglish under the English tag.
        self._tokenizer = Tokenizer(self._model.hf_tokenizer, True, task="transcribe", language="en")

    def transcribe(self, audio: np.ndarray) -> str:
        from faster_whisper.audio import pad_or_trim

        seconds = len(audio) / RATE
        # Encode the audio plus 1 s, not Whisper's fixed 30 s window.
        window = min(3000, int((seconds + 1) * 100) // 2 * 2)
        with on_cpus(self._cpus):
            encoded = self._model.encode(pad_or_trim(self._model.feature_extractor(audio), window))
            result = self._model.model.generate(
                encoded,
                [[*self._tokenizer.sot_sequence, self._tokenizer.no_timestamps]],
                beam_size=1,
                max_length=min(448, 20 + int(seconds * 12)),
            )[0]
        return self._tokenizer.decode(result.sequences_ids[0]).strip()
