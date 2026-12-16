"""Transcribe long dictation in packets while the user is still speaking.

Groq Whisper is a batch upload API (no streaming). :class:`ChunkedTranscriber`
watches the growing parec WAV, scores it with :mod:`vaani.vad` as it grows,
and cuts packets at natural pauses so each packet is transcribed while the
user keeps talking. After release only the short tail is uploaded.

Cut rules (frames are 32 ms):

* a pause of ``PAUSE_S`` once a packet holds ``MIN_CHUNK_S`` of audio
  (packets stay long enough for Whisper to have context: a 2 s phrase on its
  own came back as "At least fix that" instead of "so please fix that");
* ``MAX_CHUNK_S`` without a pause: cut at the least speech-like frame, so a
  packet never exceeds Whisper's 30 s window.

Speculation: after a pause of ``SPECULATE_PAUSE_S`` the pending packet is
transcribed in the background without cutting it. If the user presses stop
without speaking again, that answer is the tail and stop pastes at once. If
they keep talking, a completed answer can cover the first part of a short
dictation when there is enough new speech to transcribe the tail separately.

Each packet is reduced to speech with :func:`vaani.vad.plan` before upload.
A packet without speech is never uploaded: Whisper turns silence, clicks and
breaths into text ("Undertekster av Amara.org…", "Thank you for watching").

Any packet failure makes :meth:`ChunkedTranscriber.finish` return None, and
the caller transcribes the whole recording as before.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import vad
from .session_archive import SessionArchive

LOGGER = logging.getLogger("vaani")

RATE = 16000
BYTES_PER_S = RATE * 2  # s16le mono
FRAME_BYTES = vad.FRAME_BYTES  # 32 ms
FRAME_S = vad.FRAME_S
MIN_CHUNK_S = 10.0
MAX_CHUNK_S = 28.0
PAUSE_S = 0.45
SPECULATE_PAUSE_S = 1.0
MIN_PACKET_SPEECH_S = 0.3  # a pause only ends (or speculates) a packet with this much speech
MIN_TAIL_S = 0.25
# A packet with less speech than this waits for the previous packet's text
# (its context) up to CONTEXT_WAIT_S; longer packets use it only if ready.
SHORT_PACKET_SPEECH_S = 4.0
CONTEXT_WAIT_S = 3.0
OVERLAP_S = 6.0  # previous-packet audio sent with a short packet
POLL_S = 0.25
WORKERS = 2  # a slow request must not hold up the next packet
# Below this a frame counts as pause (Silero's usual "negative" threshold).
PAUSE_PROB = 0.35
# Files with this prefix already hold only speech; upload skips a second VAD pass.
SPEECH_PREFIX = "speech-"
NO_SPEECH_TEXT = "<no speech>"


def chunked_stt_enabled() -> bool:
    return os.environ.get("VAANI_CHUNKED_STT", "1").strip().lower() not in {"0", "false", "no", "off"}


def speculate_pause_s() -> float:
    """``VAANI_STT_SPECULATE_S``: pause before speculating (0 disables)."""
    try:
        return max(0.0, float(os.environ.get("VAANI_STT_SPECULATE_S", SPECULATE_PAUSE_S)))
    except ValueError:
        return SPECULATE_PAUSE_S


def _data_offset(path: Path) -> int:
    """Byte offset of PCM in a (possibly still-growing) WAV."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return 44
    idx = head.find(b"data")
    return idx + 8 if idx >= 12 else 44


def write_wav(pcm: bytes, directory: Path, *, prefix: str = "chunk-") -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".wav", dir=directory)
    os.close(fd)
    path = Path(name)
    os.chmod(path, 0o600)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)
    return path


def find_cut(
    probs: list[float],
    start: int,
    *,
    min_frames: int,
    max_frames: int,
    pause_frames: int,
) -> int | None:
    """Frame index to cut the packet that starts at ``start``, or None."""
    total = len(probs)
    pending = total - start
    if pending <= 0:
        return None
    if pending >= min_frames:
        min_spoken = MIN_PACKET_SPEECH_S / FRAME_S
        spoken = sum(1 for p in probs[start : start + min_frames] if p >= vad.SPEECH_THRESHOLD)
        run = 0
        for i in range(start + min_frames, total):
            if probs[i] >= vad.SPEECH_THRESHOLD:
                spoken += 1
            if probs[i] < PAUSE_PROB:
                run += 1
                # A pause only ends a packet that holds speech; silence keeps
                # accumulating (and is trimmed) instead of becoming a packet.
                if run >= pause_frames and spoken >= min_spoken:
                    return i + 1 - run // 2
            else:
                run = 0
    if pending >= max_frames:
        lo = max(start + min(min_frames, pending - 1), total - int(5.0 / FRAME_S))
        return min(range(lo, total), key=lambda k: (probs[k], -k))
    return None


def _words(text: str) -> list[str]:
    return [w for w in (re.sub(r"[^\w']", "", t).casefold() for t in text.split())]


def overlap_remainder(prev_text: str, heard: str) -> str | None:
    """Words of ``heard`` after the end of ``prev_text`` (None if not aligned).

    ``heard`` transcribes the end of the previous packet plus a short new
    packet. The match must cover the last words of ``prev_text`` (allowing
    two differing words at its very end) and at least three words.
    """
    import difflib

    raw = heard.split()
    if not raw:
        return None
    # Punctuation-only tokens normalize to "" and must not match each other.
    prev = [w or "\x01" for w in _words(prev_text)][-25:]
    got = [w or "\x02" for w in _words(heard)]
    blocks = [b for b in difflib.SequenceMatcher(None, prev, got, autojunk=False).get_matching_blocks() if b.size]
    if not blocks or sum(b.size for b in blocks) < 3:
        return None
    last = blocks[-1]
    if last.a + last.size < len(prev) - 2:
        return None
    return " ".join(raw[last.b + last.size :]).strip() or None


def trailing_pause(probs: list[float], start: int = 0) -> int:
    """Frames of pause at the end of ``probs`` (not before ``start``)."""
    run = 0
    for i in range(len(probs) - 1, start - 1, -1):
        if probs[i] >= PAUSE_PROB:
            break
        run += 1
    return run


@dataclass
class _Speculation:
    start: int  # packet start frame (the pending packet when submitted)
    end: int  # frame where its speech ended
    future: Future


class ChunkedTranscriber:
    def __init__(
        self,
        wav_path: Path | str,
        transcribe: Callable[[Path], str],
        *,
        min_chunk_s: float = MIN_CHUNK_S,
        max_chunk_s: float = MAX_CHUNK_S,
        pause_s: float = PAUSE_S,
        speculate_s: float | None = None,
        overlap_s: float = OVERLAP_S,
        poll_s: float = POLL_S,
        workers: int = WORKERS,
        logger: logging.Logger = LOGGER,
        archive: SessionArchive | None = None,
        stream_factory: Callable[[], object | None] = vad.new_stream,
    ):
        self.path = Path(wav_path)
        self._transcribe = transcribe
        try:
            import inspect

            params = inspect.signature(transcribe).parameters
            self._accepts_context = "context" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._accepts_context = False
        self.min_frames = max(1, int(round(min_chunk_s / FRAME_S)))
        self.max_frames = max(self.min_frames, int(round(max_chunk_s / FRAME_S)))
        self.pause_frames = max(1, int(round(pause_s / FRAME_S)))
        spec_s = speculate_pause_s() if speculate_s is None else speculate_s
        self.spec_frames = int(round(spec_s / FRAME_S)) if spec_s > 0 else 0
        self.trail_frames = int(round(vad.TRAIL_PAD_S / FRAME_S))
        self.overlap_frames = max(0, int(round(overlap_s / FRAME_S)))
        self.poll_s = poll_s
        self._logger = logger
        self._archive = archive
        stream = stream_factory()
        # VAD off: cut on loudness, but never skip or trim (old behaviour).
        self._prune = stream is not None
        self._stream = stream if stream is not None else vad.EnergyStream()
        self._reliable = bool(getattr(self._stream, "reliable", False))
        self._offset: int | None = None
        self._fed = 0  # PCM bytes scored so far
        self._cut = 0  # frame index where the pending packet starts
        self._feed_lock = threading.Lock()
        self._stop = threading.Event()
        self._futures: list[Future] = []
        self._bounds: list[tuple[int, int]] = []  # frame range of each packet
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="vaani-stt-chunk")
        self._spec: _Speculation | None = None
        # Two slots: a newer speculation must not queue behind an older one.
        self._spec_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vaani-stt-spec")
        self._thread: threading.Thread | None = None

    @property
    def chunks(self) -> int:
        return len(self._futures)

    @property
    def probs(self) -> list[float]:
        return self._stream.probs

    def start(self) -> "ChunkedTranscriber":
        self._thread = threading.Thread(target=self._watch, daemon=True, name="vaani-stt-watch")
        self._thread.start()
        return self

    # ---- reading + scoring -------------------------------------------------

    def _data_start(self) -> int:
        if self._offset is None:
            offset = _data_offset(self.path)
            try:
                if self.path.stat().st_size >= offset:
                    self._offset = offset
            except OSError:
                pass
            return offset
        return self._offset

    def _read(self, start: int, end: int | None = None) -> bytes:
        """PCM bytes ``[start, end)`` (``end=None``: to the end of the file)."""
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self._data_start() + start)
                return fh.read() if end is None else fh.read(max(0, end - start))
        except OSError:
            return b""

    def _feed(self) -> None:
        """Score the audio written since the last call (whole frames only)."""
        with self._feed_lock:
            data = self._read(self._fed)
            whole = len(data) // FRAME_BYTES * FRAME_BYTES
            if whole:
                self._stream.feed(data[:whole])
                self._fed += whole

    def has_speech(self) -> bool:
        """Did the whole recording (scored so far) contain speech?"""
        return vad.has_speech(self._stream.probs)

    # ---- packets -----------------------------------------------------------

    def _keep_audio(self, index: int, pcm: bytes) -> None:
        # Before the upload: a failure or hang there must not lose the audio.
        if self._archive is not None:
            self._archive.save_audio(index, pcm)

    def _keep_text(self, index: int, text: str | None) -> None:
        if self._archive is not None:
            self._archive.save_text(index, text)

    def _previous_text(self, index: int) -> str | None:
        """Text of the packet before ``index``; waits up to CONTEXT_WAIT_S."""
        if index <= 0 or index > len(self._futures):
            return None
        try:
            return self._futures[index - 1].result(timeout=CONTEXT_WAIT_S) or None
        except Exception:
            return None

    def _call(self, chunk: Path, context: str | None) -> str:
        if context and self._accepts_context:
            return self._transcribe(chunk, context=context)
        return self._transcribe(chunk)

    def _send(self, pcm: bytes, probs: list[float], label: str, context: str | None = None) -> str | None:
        """Speech-only upload; None when ``pcm`` holds no speech."""
        send = pcm
        if self._prune:
            speech = vad.plan(probs, reliable=self._reliable)
            if speech is None:
                self._logger.info(
                    "event=stt_chunk_skipped packet=%s reason=no_speech seconds=%.1f",
                    label,
                    len(pcm) / BYTES_PER_S,
                )
                return None
            send = vad.apply(pcm, speech)
        chunk = write_wav(send, self.path.parent, prefix=SPEECH_PREFIX if self._prune else "chunk-")
        started = time.monotonic()
        text = ""
        try:
            text = (self._call(chunk, context) or "").strip()
        finally:
            try:
                chunk.unlink(missing_ok=True)
            except OSError:
                pass
        self._logger.info(
            "event=stt_chunk_done packet=%s seconds=%.1f sent_s=%.1f chars=%s elapsed=%.2f",
            label,
            len(pcm) / BYTES_PER_S,
            len(send) / BYTES_PER_S,
            len(text),
            time.monotonic() - started,
        )
        return text

    def _transcribe_packet(
        self, pcm: bytes, probs: list[float], label: str, index: int | None = None
    ) -> str | None:
        """Transcribe one packet; None when it holds no speech.

        A short packet that follows another is heard with the last
        ``OVERLAP_S`` of the previous packet's audio, and the words that
        packet already produced are cut from the answer (see
        :func:`overlap_remainder`). Heard alone, a final "or not?" came back
        as "Понятно.", "Connect." or "o neto"; with the overlap it came back
        as "or not" in 3 of 3 runs. If the words cannot be aligned, the packet
        is sent alone with the previous text as Whisper context.
        """
        index = len(self._futures) if index is None else index
        if (
            not self._prune
            or not self.overlap_frames
            or vad.speech_seconds(probs) >= SHORT_PACKET_SPEECH_S
            or index <= 0
        ):
            return self._send(pcm, probs, label)
        if not vad.has_speech(probs):
            return self._send(pcm, probs, label)  # logs the skip
        prev_text = self._previous_text(index)
        if prev_text and index - 1 < len(self._bounds):
            ps, pe = self._bounds[index - 1]
            ov = min(self.overlap_frames, pe - ps)
            prev_pcm = self._read((pe - ov) * FRAME_BYTES, pe * FRAME_BYTES)
            prev_probs = list(self._stream.probs[pe - ov : pe])
            if len(prev_pcm) == ov * FRAME_BYTES and len(prev_probs) == ov:
                heard = self._send(prev_pcm + pcm, prev_probs + probs, f"{label}+overlap")
                rest = overlap_remainder(prev_text, heard or "")
                if rest:
                    self._logger.info("event=stt_overlap_used packet=%s chars=%s", label, len(rest))
                    return rest
                self._logger.info("event=stt_overlap_unaligned packet=%s", label)
        return self._send(pcm, probs, label, context=prev_text)

    def _job(self, index: int, pcm: bytes, probs: list[float]) -> str:
        self._keep_audio(index, pcm)
        text: str | None = None
        done = False
        try:
            text = self._transcribe_packet(pcm, probs, str(index), index)
            done = True
            return text or ""
        finally:
            self._keep_text(index, NO_SPEECH_TEXT if done and text is None else text)

    def _submit(self, start: int, end: int) -> None:
        pcm = self._read(start * FRAME_BYTES, end * FRAME_BYTES)
        probs = list(self._stream.probs[start:end])
        index = len(self._futures)
        self._bounds.append((start, end))
        self._futures.append(self._pool.submit(self._job, index, pcm, probs))

    def _speculate(self) -> None:
        """Transcribe the pending packet during a long pause (see module doc)."""
        if not self.spec_frames:
            return
        probs = self._stream.probs
        total, start = len(probs), self._cut
        run = trailing_pause(probs, start)
        if run < self.spec_frames:
            return
        end = total - run
        if vad.speech_seconds(probs[start:end]) < MIN_PACKET_SPEECH_S:
            return
        spec = self._spec
        if spec is not None and spec.start == start and spec.end == end:
            return
        upto = min(total, end + self.trail_frames)
        pcm = self._read(start * FRAME_BYTES, upto * FRAME_BYTES)
        future = self._spec_pool.submit(self._transcribe_packet, pcm, list(probs[start:upto]), "spec")
        self._spec = _Speculation(start, end, future)
        self._logger.info(
            "event=stt_speculate start_s=%.1f speech_end_s=%.1f", start * FRAME_S, end * FRAME_S
        )

    def _usable_speculation(self) -> _Speculation | None:
        spec = self._spec
        if spec is None or spec.start != self._cut or spec.future.cancelled():
            return None
        if spec.future.done() and spec.future.exception() is not None:
            return None
        # Anything said after the speculated speech needs a fresh request.
        if vad.speech_seconds(self._stream.probs[spec.end :]) >= vad.MIN_SPEECH_S:
            return None
        return spec

    def _completed_prefix(self) -> _Speculation | None:
        spec = self._spec
        if spec is None or spec.start != self._cut or not spec.future.done() or spec.future.cancelled():
            return None
        if spec.future.exception() is not None or not spec.future.result():
            return None
        # Very short tails benefit from retranscribing with the full context.
        if vad.speech_seconds(self._stream.probs[spec.end :]) < SHORT_PACKET_SPEECH_S:
            return None
        return spec

    def _watch(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                self._feed()
                while not self._stop.is_set():
                    cut = find_cut(
                        self._stream.probs,
                        self._cut,
                        min_frames=self.min_frames,
                        max_frames=self.max_frames,
                        pause_frames=self.pause_frames,
                    )
                    if cut is None or cut <= self._cut:
                        break
                    self._submit(self._cut, cut)
                    self._cut = cut
                if not self._stop.is_set():
                    self._speculate()
            except Exception as exc:
                self._logger.warning("event=stt_chunk_watch_failed detail=%s", type(exc).__name__)
                return

    def stop_watching(self, final_path: Path | str | None = None) -> None:
        """Stop cutting packets and score the rest of the file."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if final_path is not None:
            self.path = Path(final_path)
        try:
            self._feed()
        except Exception as exc:
            self._logger.warning("event=stt_chunk_feed_failed detail=%s", type(exc).__name__)

    def _shutdown(self) -> None:
        self._pool.shutdown(wait=False)
        self._spec_pool.shutdown(wait=False)

    def abort(self) -> None:
        self._stop.set()
        for future in self._futures:
            future.cancel()
        if self._spec is not None:
            self._spec.future.cancel()
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._spec_pool.shutdown(wait=False, cancel_futures=True)

    def finish(self, final_path: Path | str | None = None, *, timeout: float = 60.0) -> str | None:
        """Stop watching, transcribe the tail, return stitched text.

        None → something failed, or a short clip had neither a packet nor a
        usable speculation; the caller then transcribes the whole recording.
        """
        self.stop_watching(final_path)
        spec = self._usable_speculation()
        prefix = None
        if not self._futures and spec is None:
            prefix = self._completed_prefix()
            if prefix is None:
                # Whole-file fallback keeps short dictations out of the archive.
                self._shutdown()
                return None
            self._cut = prefix.end
        tail = self._read(self._cut * FRAME_BYTES)
        tail_probs = list(self._stream.probs[self._cut :])
        tail_future: Future | None = None
        tail_pool: ThreadPoolExecutor | None = None
        if spec is not None:
            tail_future = spec.future
            self._logger.info("event=stt_speculation_used ready=%s", spec.future.done())
            if self._futures:
                index = len(self._futures)
                self._keep_audio(index, tail)
                tail_future.add_done_callback(
                    lambda f, i=index: self._keep_text(i, None if f.exception() else f.result())
                )
        elif len(tail) >= MIN_TAIL_S * BYTES_PER_S:
            if self._prune and not vad.has_speech(tail_probs):
                self._logger.info("event=stt_tail_skipped reason=no_speech seconds=%.1f", len(tail) / BYTES_PER_S)
            else:
                # The tail never waits behind a packet that is still uploading.
                tail_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vaani-stt-tail")
                if prefix is not None:
                    tail_future = tail_pool.submit(self._transcribe_packet, tail, tail_probs, "tail")
                else:
                    tail_future = tail_pool.submit(self._job, len(self._futures), tail, tail_probs)
        futures = [*self._futures, *([tail_future] if tail_future else [])]
        if not futures:
            self._shutdown()
            return None
        parts: list[str] = []
        deadline = time.monotonic() + timeout
        try:
            for future in futures:
                try:
                    text = future.result(timeout=max(0.1, deadline - time.monotonic()))
                except Exception as exc:
                    # Empty-transcript packets (pure pause) are fine; others fail over.
                    if getattr(exc, "category", "") == "malformed":
                        continue
                    self._logger.warning(
                        "event=stt_chunk_failed detail=%s category=%s",
                        type(exc).__name__,
                        getattr(exc, "category", "-"),
                    )
                    return None
                if text:
                    parts.append(text)
        finally:
            self._shutdown()
            if tail_pool is not None:
                tail_pool.shutdown(wait=False)
        if prefix is not None:
            if not parts:
                return None
            parts.insert(0, prefix.future.result())
            self._logger.info("event=stt_speculative_prefix_used seconds=%.1f", prefix.end * FRAME_S)
        joined = " ".join(parts).strip()
        self._logger.info(
            "event=stt_chunks_joined chunks=%s tail_s=%.1f chars=%s",
            len(self._futures),
            len(tail) / BYTES_PER_S,
            len(joined),
        )
        return joined or None
