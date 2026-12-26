"""Local dictation packets: Parakeet for English, a second writer for Hinglish.

Cuts are the ones :class:`~vaani.stt_chunks.ChunkedTranscriber` makes. The
differences are what one local model allows:

* Each packet is decoded with the last ``CONTEXT_S`` of speech before it.
  Without that, short packets raised the word error rate from 12.0% to 14.5%.
* Two packets are joined at a word both heard at the same moment. The end of a
  packet comes from the next one, which also hears what follows. A packet
  heard alone ends in a full stop at every thinking pause, and a cut inside
  "complete" gave "come te".
* The language comes from Parakeet's own output. A clear score decides alone;
  a doubtful one is averaged with the two packets before it.
* After ``SPECULATE_S`` of pause the open packet is transcribed at once. If no
  speech follows, that result is used and release has nothing left to do.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from . import vad
from .parakeet import RATE, Parakeet
from .session_archive import SessionArchive
from .stt_chunks import (
    BYTES_PER_S,
    FRAME_BYTES,
    FRAME_S,
    MIN_PACKET_SPEECH_S,
    NO_SPEECH_TEXT,
    ChunkedTranscriber,
    trailing_pause,
)

CONTEXT_S = 3.0
SPECULATE_S = 0.25
MAX_UNHEARD_SPEECH_S = 0.1  # speech a reused early result may lack
CLEAR_SCORE = 0.5
CLEAR_HINGLISH_RUN = -0.3
# With no earlier packet a doubtful clip is probably English: on 2.2 s clips
# this took English errors from 22 to 8 of 179, Hinglish from 1 to 2 of 89.
FIRST_HINGLISH_SCORE = -0.2
SAME_WORD_S = 0.35  # how far apart two packets may place one word


@dataclass
class _Heard:
    text: str = ""
    audio: np.ndarray | None = None  # speech only; None when there was none
    score: float = 0.0
    hinglish: bool = False
    # English words by start time in ``audio``; context words are negative.
    words: list[tuple[float, str]] = field(default_factory=list)


@dataclass
class _Piece:
    start: int
    end: int
    previous: _Piece | None
    pcm: bytes
    future: Future | None = None


def join_pieces(texts: list[str]) -> str:
    """Join packets; a mark that opens a packet belongs to the word before it."""
    joined = ""
    for text in texts:
        mark = re.match(r"\s*([.,?!]+)\s*(.*)", text, re.S)
        if mark:
            if joined and joined[-1].isalnum():
                joined += mark[1][0]
            text = mark[2]
        if text:
            joined += (" " if joined else "") + text
    return joined


def _bare(word: str) -> str:
    return re.sub(r"[^\w']", "", word).casefold()


def _splice(
    before: list[tuple[float, str]], after: list[tuple[float, str]], edge: float
) -> list[tuple[float, str]]:
    """Continue ``before`` with ``after`` from the last word that both heard."""
    for i in range(len(before) - 1, max(-1, len(before) - 9), -1):
        at, word = before[i]
        same = [
            j for j, (t, w) in enumerate(after)
            if _bare(w) and _bare(w) == _bare(word) and abs(t - at) < SAME_WORD_S
        ]
        if same:
            before, after = before[:i], after[min(same, key=lambda j: abs(after[j][0] - at)) :]
            break
    else:
        after = [w for w in after if w[0] >= edge - 0.05]
    if before and after and before[-1][1][-1:] in {".", "?", "!"}:
        at, word = after[0]
        after = [(at, word[:1].upper() + word[1:]), *after[1:]]
    return before + after


def join_heard(heard: list[_Heard]) -> str:
    texts: list[str] = []
    run: list[tuple[float, str]] = []  # English words since the last Hinglish packet
    edge = 0.0  # start of the packet, in seconds of speech
    for packet in heard:
        if packet.audio is None:
            continue
        if packet.hinglish:
            texts += [" ".join(w for _, w in run), packet.text]
            run = []
        else:
            words = [(edge + at, w) for at, w in packet.words]
            run = _splice(run, words, edge) if run else [w for w in words if w[0] >= edge - 0.05]
        edge += len(packet.audio) / RATE
    return join_pieces([*texts, " ".join(w for _, w in run)])


class LocalChunker(ChunkedTranscriber):
    def __init__(
        self,
        wav_path: Path | str,
        english: Callable[[], Parakeet],
        hinglish: Callable[[np.ndarray], str],
        *,
        cancel: threading.Event,
        logger: logging.Logger,
        archive: SessionArchive | None = None,
        **options,
    ):
        super().__init__(
            wav_path, lambda chunk: "", min_chunk_s=3.2, max_chunk_s=8.0, speculate_s=SPECULATE_S,
            overlap_s=0, poll_s=0.1, workers=2, logger=logger, archive=archive, **options,
        )
        self._english = english
        self._hinglish = hinglish
        self._cancel = cancel
        self._pieces: list[_Piece] = []
        self._early: _Piece | None = None
        # Every packet worked and none had words: a second model would invent some.
        self.heard_no_words = False

    @property
    def chunks(self) -> int:
        return len(self._pieces)

    def start(self) -> LocalChunker:
        # The model may be swapped out after a long idle time (1.0 s to read back).
        self._pool.submit(lambda: self._english().warm())
        super().start()
        return self

    # ---- one packet --------------------------------------------------------

    def _open(self, start: int, end: int) -> _Piece:
        piece = _Piece(
            start, end, self._pieces[-1] if self._pieces else None,
            self._read(start * FRAME_BYTES, end * FRAME_BYTES),
        )
        piece.future = self._pool.submit(self._hear, piece)
        return piece

    def _speech(self, piece: _Piece) -> np.ndarray | None:
        pcm = piece.pcm
        if self._prune:
            speech = vad.plan(self._stream.probs[piece.start : piece.end], reliable=self._reliable)
            if speech is None:
                return None
            pcm = vad.apply(pcm, speech)
        pcm = pcm[: len(pcm) // 2 * 2]
        return np.frombuffer(pcm, "<i2").astype(np.float32) / 32768 if pcm else None

    def _hear(self, piece: _Piece) -> _Heard:
        # Packets start in order, so waiting for an earlier one cannot deadlock.
        started = time.monotonic()
        audio = self._speech(piece)
        if audio is None:
            return _Heard()
        context = np.zeros(0, np.float32)
        past: list[float] = []
        earlier = piece.previous
        while earlier is not None and len(past) < 2:
            heard = earlier.future.result()
            if heard.audio is not None:
                if len(context) < CONTEXT_S * RATE:
                    context = np.concatenate([heard.audio, context])
                past.append(heard.score)
            earlier = earlier.previous
        if self._cancel.is_set():
            raise RuntimeError("cancelled")
        if self._stop.is_set() and len(past) == 2 and sum(past) / 2 < CLEAR_HINGLISH_RUN:
            # The user is waiting and the language is settled: skip the check.
            score, hinglish, text, words = past[0], True, "", []
        else:
            context = context[-int(CONTEXT_S * RATE) :]
            offset = len(context) / RATE
            model = self._english()
            decoded = model.decode(np.concatenate([context, audio]))
            score = model.english_score(decoded, offset)
            decisive = score if abs(score) > CLEAR_SCORE else sum([score, *past]) / (1 + len(past))
            hinglish = decisive < (0 if past else FIRST_HINGLISH_SCORE)
            text = decoded.text(offset)
            words = [(at - offset, word) for at, word in decoded.words()]
        if hinglish:
            text = self._hinglish(audio)
        self._logger.info(
            "event=stt_chunk_done packet=%.1f-%.1f language=%s score=%.2f chars=%s elapsed=%.2f",
            piece.start * FRAME_S, piece.end * FRAME_S, "hinglish" if hinglish else "en",
            score, len(text), time.monotonic() - started,
        )
        return _Heard(text, audio, score, hinglish, words)

    # ---- cutting -----------------------------------------------------------

    def _early_covers(self, end: int) -> bool:
        early = self._early
        if early is None or early.start != self._cut:
            return False
        between = self._stream.probs[min(early.end, end) : max(early.end, end)]
        return vad.speech_seconds(between) < MAX_UNHEARD_SPEECH_S

    def _submit(self, start: int, end: int) -> None:
        reuse = self._early_covers(end)
        self._pieces.append(self._early if reuse else self._open(start, end))
        self._early = None

    def _speculate(self) -> None:
        probs = self._stream.probs
        if (
            trailing_pause(probs, self._cut) < self.spec_frames
            or self._early_covers(len(probs))
            or vad.speech_seconds(probs[self._cut :]) < MIN_PACKET_SPEECH_S
        ):
            return
        if self._early is not None:
            self._early.future.cancel()
        self._early = self._open(self._cut, len(probs))

    def abort(self) -> None:
        for piece in (*self._pieces, self._early):
            if piece is not None:
                piece.future.cancel()
        super().abort()

    def finish(self, final_path: Path | str | None = None, *, timeout: float = 60.0) -> str | None:
        """Text of the whole recording; None if a packet failed or none had words."""
        self.stop_watching(final_path)
        total = len(self._stream.probs)
        ready = False
        if self._early_covers(total):
            ready = self._early.future.done()
            self._pieces.append(self._early)
        elif vad.has_speech(self._stream.probs[self._cut :]) or not self._prune:
            self._pieces.append(self._open(self._cut, total))
        deadline = time.monotonic() + timeout
        try:
            heard = [p.future.result(timeout=max(0.1, deadline - time.monotonic())) for p in self._pieces]
        except Exception as exc:
            self._logger.warning("event=stt_chunk_failed detail=%s", type(exc).__name__)
            return None
        finally:
            self._shutdown()
        joined = join_heard(heard)
        self.heard_no_words = not joined
        self._logger.info(
            "event=stt_chunks_joined chunks=%s tail_ready=%s hinglish=%s chars=%s",
            len(heard), ready, sum(h.hinglish for h in heard), len(joined),
        )
        if self._archive is not None:
            # After the text is out: disk work must not add to the wait.
            threading.Thread(target=self._keep, args=(heard,), daemon=True, name="vaani-stt-archive").start()
        return joined or None

    def _keep(self, heard: list[_Heard]) -> None:
        for index, (piece, result) in enumerate(zip(self._pieces, heard)):
            if len(piece.pcm) < 0.1 * BYTES_PER_S:
                continue
            self._keep_audio(index, piece.pcm)
            self._keep_text(index, NO_SPEECH_TEXT if result.audio is None else result.text)
