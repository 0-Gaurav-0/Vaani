"""Speech detection for dictation audio (Silero VAD, energy fallback).

Why this exists (RCA 2026-11-10, from the 48 h chunk archive):

* The old edge trim kept audio above ``3 x`` the clip's 10th-percentile RMS.
  This mic's noise floor is ~0.01 RMS, so the cut-off (~0.03) sat above soft
  trailing words: "...does not [do it properly, so please fix that]" was
  trimmed away before upload.
* The old energy speech gate passed keyboard clicks and coughs (RMS up to
  0.5). Of the 18 archived packets with at most 0.03 s of Silero speech
  (out of 579), 15 came back from Whisper as invented text that was pasted
  ("Undertekster av Amara.org-gemenskapen", "Takk for ating med",
  "The first", the Hindi prompt echo "bhej doonga, phir dashboard check
  kar dena"); the other 3 returned nothing.

Silero VAD (MIT, 2.3 MB ONNX, ~4 ms CPU per second of audio) scores each
32 ms frame. Dictation uses the scores to skip packets without speech, to
keep soft word edges, and to shorten long thinking pauses before upload.

When onnxruntime or the model is missing, :class:`EnergyStream` is used. It is
deliberately conservative: it never skips audio that is louder than a muted
mic and it never removes pauses, so a missing model cannot lose words.
"""
from __future__ import annotations

import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

LOGGER = logging.getLogger("vaani")

RATE = 16000
FRAME_SAMPLES = 512  # Silero's window at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # s16le mono
FRAME_S = FRAME_SAMPLES / RATE  # 0.032 s
_CONTEXT = 64  # Silero v5+ prepends the previous 64 samples to each window

# A frame at or above this probability is speech.
SPEECH_THRESHOLD = 0.5
# Frames at or above this, touching speech, are kept as word edges
# (soft endings such as a trailing "...that").
SOFT_THRESHOLD = 0.15
# Silence kept around speech. Generous on the trailing side: trailing words
# are the ones users lose.
LEAD_PAD_S = 0.3
TRAIL_PAD_S = 0.5
# Only remove a pause when at least this much would be removed.
MIN_DROP_S = 0.7
# Less speech than this in a packet means "no speech" (junk packets measured
# 0.00-0.03 s; the shortest real utterance in the archive measured 0.35 s).
MIN_SPEECH_S = 0.15
# Energy fallback: anything louder than a muted mic counts as possible speech.
ENERGY_SPEECH_RMS = 0.012

_MODEL_PATH = Path(__file__).resolve().parent / "models" / "silero_vad.onnx"


def vad_mode() -> str:
    """``VAANI_VAD``: ``silero`` (default), ``energy``, or ``off``."""
    mode = os.environ.get("VAANI_VAD", "silero").strip().lower()
    return mode if mode in {"silero", "energy", "off"} else "silero"


class _SileroModel:
    def __init__(self, path: Path = _MODEL_PATH):
        import numpy as np
        import onnxruntime as ort

        opts = ort.SessionOptions()
        # One thread: dictation must not compete with the desktop for CPU.
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self.np = np
        self.session = ort.InferenceSession(
            str(path), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self.sr = np.array(RATE, dtype=np.int64)


_model: _SileroModel | None = None
_model_failed = False
_model_lock = threading.Lock()


def _load_model() -> _SileroModel | None:
    global _model, _model_failed
    if _model is not None or _model_failed:
        return _model
    with _model_lock:
        if _model is None and not _model_failed:
            try:
                _model = _SileroModel()
                LOGGER.info("event=vad_ready engine=silero")
            except Exception as exc:
                _model_failed = True
                LOGGER.warning("event=vad_unavailable engine=silero detail=%s", type(exc).__name__)
    return _model


def preload() -> bool:
    """Load the model off the hot path (first dictation must not pay for it)."""
    if vad_mode() != "silero":
        return False
    return _load_model() is not None


class SileroStream:
    """Speech probability per 32 ms frame for one growing recording."""

    reliable = True

    def __init__(self, model: _SileroModel):
        np = model.np
        self._m = model
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._ctx = np.zeros((1, _CONTEXT), dtype=np.float32)
        self.probs: list[float] = []

    def feed(self, pcm: bytes) -> list[float]:
        """Score every whole frame in ``pcm``; the caller keeps any remainder."""
        np = self._m.np
        n = len(pcm) // FRAME_BYTES
        if n <= 0:
            return []
        x = np.frombuffer(pcm[: n * FRAME_BYTES], dtype="<i2").astype(np.float32) / 32768.0
        x = x.reshape(n, FRAME_SAMPLES)
        out: list[float] = []
        run = self._m.session.run
        sr = self._m.sr
        state, ctx = self._state, self._ctx
        for i in range(n):
            window = np.concatenate([ctx, x[i : i + 1]], axis=1)
            prob, state = run(None, {"input": window, "state": state, "sr": sr})
            out.append(float(np.asarray(prob).reshape(-1)[0]))
            ctx = window[:, -_CONTEXT:]
        self._state, self._ctx = state, ctx
        self.probs.extend(out)
        return out


class EnergyStream:
    """Fallback without a model: loud frames are 'speech', nothing is pruned."""

    reliable = False

    def __init__(self, threshold: float = ENERGY_SPEECH_RMS):
        self.threshold = threshold
        self.probs: list[float] = []

    def feed(self, pcm: bytes) -> list[float]:
        n = len(pcm) // FRAME_BYTES
        out = [1.0 if r >= self.threshold else 0.0 for r in frame_rms(pcm[: n * FRAME_BYTES])]
        self.probs.extend(out)
        return out


def frame_rms(pcm: bytes) -> list[float]:
    n = len(pcm) // FRAME_BYTES
    if n <= 0:
        return []
    try:
        import numpy as np

        arr = np.frombuffer(pcm[: n * FRAME_BYTES], dtype="<i2").astype(np.float32)
        arr = arr.reshape(n, FRAME_SAMPLES)
        return (np.sqrt((arr * arr).mean(axis=1)) / 32768.0).tolist()
    except ImportError:
        import struct

        out = []
        for i in range(n):
            vals = struct.unpack("<%dh" % FRAME_SAMPLES, pcm[i * FRAME_BYTES : (i + 1) * FRAME_BYTES])
            out.append(math.sqrt(sum(v * v for v in vals) / FRAME_SAMPLES) / 32768.0)
        return out


def new_stream() -> SileroStream | EnergyStream | None:
    """A per-recording detector, or None when VAD is switched off."""
    mode = vad_mode()
    if mode == "off":
        return None
    if mode == "silero":
        model = _load_model()
        if model is not None:
            return SileroStream(model)
    return EnergyStream()


def score(pcm: bytes) -> tuple[list[float], bool] | None:
    """One-shot ``(probs, reliable)`` for a whole clip; None when VAD is off."""
    stream = new_stream()
    if stream is None:
        return None
    try:
        stream.feed(pcm)
    except Exception as exc:
        LOGGER.warning("event=vad_failed detail=%s", type(exc).__name__)
        fallback = EnergyStream()
        fallback.feed(pcm)
        return fallback.probs, False
    return stream.probs, stream.reliable


def speech_seconds(probs: Sequence[float], threshold: float = SPEECH_THRESHOLD) -> float:
    return sum(1 for p in probs if p >= threshold) * FRAME_S


def has_speech(probs: Sequence[float], min_speech_s: float = MIN_SPEECH_S) -> bool:
    return speech_seconds(probs) >= min_speech_s


@dataclass(frozen=True)
class SpeechPlan:
    """Frame ranges ``[start, end)`` to keep, in order."""

    keep: tuple[tuple[int, int], ...]
    frames: int
    speech_s: float

    @property
    def kept_frames(self) -> int:
        return sum(e - s for s, e in self.keep)

    @property
    def removed_s(self) -> float:
        return (self.frames - self.kept_frames) * FRAME_S


def _regions(probs: Sequence[float]) -> list[tuple[int, int]]:
    """Speech regions: core frames grown over adjacent soft frames."""
    n = len(probs)
    out: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if probs[i] < SPEECH_THRESHOLD:
            i += 1
            continue
        start = i
        while i < n and probs[i] >= SPEECH_THRESHOLD:
            i += 1
        end = i
        while start > 0 and probs[start - 1] >= SOFT_THRESHOLD:
            start -= 1
        while end < n and probs[end] >= SOFT_THRESHOLD:
            end += 1
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
        i = max(i, end)
    return out


def plan(probs: Sequence[float], *, reliable: bool = True) -> SpeechPlan | None:
    """What to send for a clip; None when it holds no speech.

    Reliable (Silero) scores: keep speech plus pads, drop pauses longer than
    ``LEAD_PAD_S + TRAIL_PAD_S + MIN_DROP_S``. Unreliable (energy) scores only
    decide "no speech at all"; everything else is kept unchanged.
    """
    n = len(probs)
    speech_s = speech_seconds(probs)
    if speech_s < MIN_SPEECH_S:
        return None
    if not reliable:
        return SpeechPlan(((0, n),), n, speech_s)
    lead = int(math.ceil(LEAD_PAD_S / FRAME_S))
    trail = int(math.ceil(TRAIL_PAD_S / FRAME_S))
    min_drop = int(math.ceil(MIN_DROP_S / FRAME_S))
    keep: list[tuple[int, int]] = []
    for s, e in _regions(probs):
        s, e = max(0, s - lead), min(n, e + trail)
        if keep and s - keep[-1][1] < min_drop:
            keep[-1] = (keep[-1][0], max(keep[-1][1], e))
        else:
            keep.append((s, e))
    # Never shave a sliver off an edge.
    if keep and keep[0][0] < min_drop:
        keep[0] = (0, keep[0][1])
    if keep and n - keep[-1][1] < min_drop:
        keep[-1] = (keep[-1][0], n)
    return SpeechPlan(tuple(keep), n, speech_s)


def apply(pcm: bytes, speech: SpeechPlan) -> bytes:
    """Concatenate the kept ranges; a range reaching the last frame keeps any
    partial frame after it."""
    parts: list[bytes] = []
    for s, e in speech.keep:
        end = len(pcm) if e >= speech.frames else e * FRAME_BYTES
        parts.append(pcm[s * FRAME_BYTES : end])
    return b"".join(parts)


def last_speech_end(probs: Sequence[float], start: int = 0) -> int | None:
    """Frame index just after the last speech frame at or after ``start``."""
    for i in range(len(probs) - 1, start - 1, -1):
        if probs[i] >= SPEECH_THRESHOLD:
            return i + 1
    return None


def pause_run(probs: Sequence[float], start: int = 0) -> int:
    """Frames of non-speech at the end of ``probs`` (not before ``start``)."""
    run = 0
    for i in range(len(probs) - 1, start - 1, -1):
        if probs[i] >= SOFT_THRESHOLD:
            break
        run += 1
    return run


def describe(speech: SpeechPlan | None, frames: int) -> str:
    if speech is None:
        return f"speech_s=0.00 kept_s=0.00 of_s={frames * FRAME_S:.2f}"
    return (
        f"speech_s={speech.speech_s:.2f} kept_s={speech.kept_frames * FRAME_S:.2f} "
        f"of_s={frames * FRAME_S:.2f}"
    )




def wav_has_speech(path: Path | str) -> bool:
    """False only when VAD finds no speech in a 16 kHz mono s16 WAV.

    Unreadable or unexpected files count as speech: the caller then sends
    them, as before, instead of silently dropping a dictation.
    """
    import wave

    try:
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getframerate() != RATE or wav.getsampwidth() != 2:
                return True
            pcm = wav.readframes(wav.getnframes())
    except Exception:
        return True
    scored = score(pcm)
    if scored is None:
        return True
    probs, _reliable = scored
    return has_speech(probs)
