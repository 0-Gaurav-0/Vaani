"""Whisper Hindi2Hinglish Swift: writes Hinglish in Roman letters, offline."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import numpy as np

from .parakeet import RATE, on_cpus, performance_cores

# Whisper's window is 30 s. Shorter is faster, but below 10 s a one-second clip
# came back as "BBBBBBBB" or as the same sentence three times.
MIN_WINDOW_S = 10.0
# Optional and local only: words this user says that the model avoids or blanks.
# "prompt" is earlier text the model is told it wrote. "restore" maps a regular
# expression for a blanked word to the word.
WORDS_FILE = "words.json"


def load_words(directory: Path) -> tuple[str, list[tuple[re.Pattern[str], str]]]:
    """Prompt and repairs from ``WORDS_FILE``; empty when it is missing or invalid."""
    path = directory / WORDS_FILE
    if not path.is_file():
        return "", []
    try:
        words = json.loads(path.read_text(encoding="utf-8"))
        restore = [(re.compile(k, re.I), str(v)) for k, v in words.get("restore", {}).items()]
        return str(words.get("prompt", "")).strip(), restore
    except (OSError, ValueError, AttributeError, re.error) as exc:
        logging.getLogger("vaani").warning("event=words_file_ignored detail=%s", type(exc).__name__)
        return "", []


def unblank(text: str, restore: list[tuple[re.Pattern[str], str]]) -> str:
    """Restore words the model writes with letters missing."""
    for pattern, word in restore:
        def said(match: re.Match[str]) -> str:
            full = match.expand(word)
            return full[:1].upper() + full[1:] if match[0][:1].isupper() else full

        text = pattern.sub(said, text)
    return text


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
        prompt, self._restore = load_words(directory)
        self._prompt = [
            *([self._tokenizer.sot_prev, *self._tokenizer.encode(" " + prompt)] if prompt else []),
            *self._tokenizer.sot_sequence, self._tokenizer.no_timestamps,
        ]

    def transcribe(self, audio: np.ndarray) -> str:
        from faster_whisper.audio import pad_or_trim

        seconds = len(audio) / RATE
        window = min(3000, int(max(MIN_WINDOW_S, seconds + 1) * 100) // 2 * 2)
        with on_cpus(self._cpus):
            encoded = self._model.encode(pad_or_trim(self._model.feature_extractor(audio), window))
            result = self._model.model.generate(
                encoded,
                [self._prompt],
                beam_size=1,
                max_length=min(448, len(self._prompt) + 20 + int(seconds * 12)),
            )[0]
        return unblank(self._tokenizer.decode(result.sequences_ids[0]).strip(), self._restore)
