"""Parakeet TDT 110M on plain onnxruntime, plus the English/Hinglish decision.

Used by :mod:`vaani.local_dictation`. sherpa-onnx runs the same model, but its
spinning thread pools cost about seven times the CPU for the same wait. Here
one encoder pool of two threads sits on two performance cores and never spins.

The language decision is free: a linear probe reads the encoder output and the
token confidence that transcription produces anyway.
"""
from __future__ import annotations

import ctypes
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np

RATE = 16000
STEP_S = 0.08  # one encoder frame
_BLANK = 1024
_MAX_TOKENS_PER_STEP = 10


def _cpu_list(text: str) -> list[int]:
    out: list[int] = []
    for part in text.strip().split(","):
        if part:
            first, _, last = part.partition("-")
            out.extend(range(int(first), int(last or first) + 1))
    return out


def performance_cores(root: Path = Path("/sys/devices")) -> list[set[int]]:
    """Logical CPUs of each performance core on a hybrid Intel CPU, else []."""
    try:
        cores: list[set[int]] = []
        for cpu in _cpu_list((root / "cpu_core/cpus").read_text()):
            siblings = root / f"system/cpu/cpu{cpu}/topology/thread_siblings_list"
            core = set(_cpu_list(siblings.read_text()))
            if core not in cores:
                cores.append(core)
        return cores if len(cores) >= 2 else []
    except (OSError, ValueError):
        return []


@contextmanager
def on_cpus(cpus: set[int]) -> Iterator[None]:
    """Keep the calling thread, and threads it creates, on ``cpus``."""
    if not cpus or not hasattr(os, "sched_setaffinity"):
        yield
        return
    before = os.sched_getaffinity(0)
    try:
        os.sched_setaffinity(0, cpus)
    except OSError:
        yield
        return
    try:
        yield
    finally:
        os.sched_setaffinity(0, before)


def _mel_filters(bins: int = 257, mels: int = 80) -> np.ndarray:
    """Slaney mel filters, as NeMo computes them."""
    log_step = np.log(6.4) / 27
    top = 15 + np.log(8.0) / log_step
    mel = np.linspace(0, top, mels + 2)
    hz = np.where(mel >= 15, 1000 * np.exp(log_step * (mel - 15)), mel * 200 / 3)
    ramps = hz[:, None] - np.linspace(0, RATE / 2, bins)[None]
    width = np.diff(hz)[:, None]
    filters = np.maximum(0, np.minimum(-ramps[:-2] / width[:-1], ramps[2:] / width[1:]))
    return (filters * (2 / (hz[2:] - hz[:-2]))[:, None]).astype(np.float32)


_FILTERS = _mel_filters()
_WINDOW = np.zeros(512, np.float32)
_WINDOW[56:456] = np.hanning(400)


def features(audio: np.ndarray) -> np.ndarray:
    """Normalized log-mel features, shape (80, frames)."""
    x = np.append(audio[:1], audio[1:] - 0.97 * audio[:-1])
    x = np.pad(x, 256)
    frames = np.lib.stride_tricks.sliding_window_view(x, 512)[::160] * _WINDOW
    spectrum = np.fft.rfft(frames, axis=1)
    power = (spectrum.real**2 + spectrum.imag**2).astype(np.float32)
    # einsum, not @: a BLAS call here wakes a spinning thread per CPU.
    mel = np.log(np.einsum("tf,mf->mt", power, _FILTERS) + 2**-24)
    return (mel - mel.mean(1, keepdims=True)) / (mel.std(1, ddof=1, keepdims=True) + 1e-5)


@dataclass
class Decoded:
    tokens: list[str]
    log_probs: list[float]
    times: list[float]  # seconds from the start of the audio
    encoded: np.ndarray  # (channels, encoder frames)

    def words(self) -> list[tuple[float, str]]:
        """(start time, word); punctuation belongs to the word before it."""
        words: list[tuple[float, str]] = []
        for token, at in zip(self.tokens, self.times):
            if token.startswith("\u2581") or not words:
                words.append((at, token.lstrip("\u2581")))
            else:
                words[-1] = (words[-1][0], words[-1][1] + token)
        return words

    def text(self, start_s: float = 0.0) -> str:
        """Text of the tokens spoken from ``start_s`` on."""
        kept = (t for t, at in zip(self.tokens, self.times) if at >= start_s - 0.05)
        return "".join(kept).replace("\u2581", " ").strip()


class Parakeet:
    def __init__(self, directory: Path):
        import onnxruntime as ort

        cores = performance_cores()
        self._cpus = cores[0] if cores else set()

        def session(name: str, threads: int):
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            options.inter_op_num_threads = 1
            options.log_severity_level = 3
            options.enable_cpu_mem_arena = False  # saves about 200 MB
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            if cores and threads == 2:
                # The caller is thread one; onnxruntime counts CPUs from 1.
                helper = ",".join(str(cpu + 1) for cpu in sorted(cores[1]))
                options.add_session_config_entry("session.intra_op_thread_affinities", helper)
            return ort.InferenceSession(str(directory / name), options, providers=["CPUExecutionProvider"])

        self._encoder = session("encoder.onnx", 2)
        self._decoder = session("decoder.onnx", 1)
        self._joiner = session("joiner.onnx", 1)
        self._decoder_inputs = [i.name for i in self._decoder.get_inputs()]
        lines = (directory / "tokens.txt").read_text(encoding="utf-8").splitlines()
        self._vocabulary = [line.rsplit(" ", 1)[0] for line in lines]
        with np.load(directory / "language.npz", allow_pickle=False) as probe:
            self._probe = {name: probe[name] for name in ("mu", "sd", "w", "b")}
        if sys.platform == "linux":
            try:
                ctypes.CDLL("libc.so.6").malloc_trim(0)  # return model-loading memory
            except (OSError, AttributeError):
                pass
        self.warm()

    def warm(self) -> None:
        """Touch the model so pages swapped out while idle are back in memory."""
        self.decode(np.zeros(RATE // 2, np.float32))

    def _predict(self, token: int, state: tuple[np.ndarray, np.ndarray]):
        names = self._decoder_inputs
        out = self._decoder.run(None, {
            names[0]: np.array([[token]], np.int32),
            names[1]: np.array([1], np.int32),
            names[2]: state[0],
            names[3]: state[1],
        })
        return out[0], (out[2], out[3])

    def decode(self, audio: np.ndarray) -> Decoded:
        """Greedy TDT decoding of mono 16 kHz float audio."""
        with on_cpus(self._cpus):
            mel = features(audio)[None]
            encoded = self._encoder.run(None, {
                "audio_signal": mel, "length": np.array([mel.shape[2]], np.int64),
            })[0]
            zeros = np.zeros((1, 1, 640), np.float32)
            predicted, state = self._predict(_BLANK, (zeros, zeros))
            tokens: list[str] = []
            log_probs: list[float] = []
            times: list[float] = []
            step = emitted = 0
            while step < encoded.shape[2]:
                scores = self._joiner.run(None, {
                    "encoder_outputs": encoded[:, :, step : step + 1], "decoder_outputs": predicted,
                })[0].ravel()
                token_scores = scores[: _BLANK + 1]
                token = int(token_scores.argmax())
                skip = int(scores[_BLANK + 1 :].argmax())
                if token != _BLANK:
                    best = token_scores.max()
                    log_probs.append(float(-np.log(np.exp(token_scores - best).sum())))
                    tokens.append(self._vocabulary[token])
                    times.append(step * STEP_S)
                    predicted, state = self._predict(token, state)
                    emitted += 1
                if skip == 0 and (token == _BLANK or emitted >= _MAX_TOKENS_PER_STEP):
                    skip = 1
                if skip:
                    emitted = 0
                step += skip
        return Decoded(tokens, log_probs, times, encoded[0])

    def english_score(self, decoded: Decoded, start_s: float = 0.0) -> float:
        """Above 0: English. Below 0: Hindi or Hinglish. Judges audio from ``start_s``."""
        first = int(round(start_s / STEP_S))
        encoded = decoded.encoded
        if encoded.shape[1] - first > 3:
            encoded = encoded[:, first:]
        confidence = np.array(
            [p for p, at in zip(decoded.log_probs, decoded.times) if at >= start_s - 0.05] or [-3.0]
        )
        stats = [
            confidence.mean(), np.percentile(confidence, 10),
            np.percentile(confidence, 25), (confidence < -0.7).mean(),
        ]
        x = np.concatenate([encoded.mean(1), encoded.std(1), np.repeat(stats, 8)])
        probe = self._probe
        return float(((x - probe["mu"]) / probe["sd"]) @ probe["w"] + probe["b"])
