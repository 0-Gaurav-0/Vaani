"""Prepare captured audio for faster Groq upload (smaller than raw WAV)."""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from pathlib import Path

LOGGER = logging.getLogger("vaani")


def prepare_transcription_upload(wav_path: Path) -> tuple[Path, str, str, bool]:
    """Return ``(path, filename, content_type, is_temp)`` for multipart upload.

    Drops non-speech (see :mod:`vaani.vad`) and encodes Opus, falling back to
    FLAC, then the original WAV when no encoder is available.
    """
    wav_path = Path(wav_path)
    compressed = _try_soundfile_compress(wav_path)
    if compressed is None and os.name != "nt":
        compressed = _try_afconvert_m4a(wav_path)
    if compressed is None:
        return wav_path, wav_path.name, "audio/wav", False
    path, name, ctype = compressed
    try:
        src = wav_path.stat().st_size
        dst = path.stat().st_size
        LOGGER.info(
            "event=audio_compress src_bytes=%s dst_bytes=%s format=%s",
            src,
            dst,
            ctype,
        )
    except OSError:
        pass
    return path, name, ctype, True


# Upload size, not model time, dominated latency on this uplink (2026-11-10:
# the same 20 s clip took a median 4.0 s as 418 KB FLAC and 1.6 s as 74 KB
# Opus; a 400 KB POST that the server rejected still took 3 s). Opus at
# libsndfile's default (~29 kbps) agreed with the other model at least as well
# as FLAC did on 17 archived speech packets. VAANI_UPLOAD_FORMAT=flac restores
# lossless uploads.
def upload_format() -> str:
    fmt = os.environ.get("VAANI_UPLOAD_FORMAT", "opus").strip().lower()
    return fmt if fmt in {"opus", "flac"} else "opus"


def speech_only(data, rate: int):
    """Drop non-speech with :func:`vaani.vad.plan`; unchanged when VAD is off,
    the clip has no clear speech, or nothing would be removed."""
    if rate != 16000:
        return data
    try:
        from . import vad

        mono = data if data.ndim == 1 else data.mean(axis=1).astype("int16")
        pcm = mono.astype("<i2").tobytes()
        scored = vad.score(pcm)
        if scored is None:
            return data
        probs, reliable = scored
        speech = vad.plan(probs, reliable=reliable)
        if speech is None or speech.removed_s < vad.MIN_DROP_S:
            return data
        kept = vad.apply(pcm, speech)
        LOGGER.info("event=audio_trim saved_s=%.2f %s", speech.removed_s, vad.describe(speech, len(probs)))
        import numpy as np

        return np.frombuffer(kept, dtype="<i2").copy()
    except Exception as exc:
        LOGGER.debug("event=audio_trim_failed detail=%s", type(exc).__name__)
        return data


def _try_soundfile_compress(wav_path: Path) -> tuple[Path, str, str] | None:
    try:
        import soundfile as sf
    except Exception:
        return None
    try:
        data, rate = sf.read(str(wav_path), dtype="int16")
    except Exception as exc:
        LOGGER.debug("event=audio_compress_read_failed detail=%s", type(exc).__name__)
        return None
    # Dictation packets arrive already reduced to speech (stt_chunks.SPEECH_PREFIX).
    if not wav_path.name.startswith("speech-"):
        data = speech_only(data, rate)
    formats = [("OGG", "OPUS", ".ogg", "audio/ogg"), ("FLAC", None, ".flac", "audio/flac")]
    if upload_format() == "flac":
        formats = formats[1:]
    for fmt, subtype, suffix, ctype in formats:
        fd, out = tempfile.mkstemp(prefix="vaani-", suffix=suffix)
        os.close(fd)
        out_path = Path(out)
        try:
            sf.write(str(out_path), data, rate, format=fmt, subtype=subtype)
            if out_path.stat().st_size > 64:
                return out_path, out_path.name, ctype
        except Exception as exc:
            LOGGER.debug("event=audio_compress_failed format=%s detail=%s", fmt, type(exc).__name__)
        out_path.unlink(missing_ok=True)
    return None


def _try_afconvert_m4a(wav_path: Path) -> tuple[Path, str, str] | None:
    """macOS built-in compressor — no extra Python deps."""
    afconvert = "/usr/bin/afconvert"
    if not Path(afconvert).is_file():
        return None
    fd, out = tempfile.mkstemp(prefix="vaani-", suffix=".m4a")
    os.close(fd)
    out_path = Path(out)
    try:
        result = subprocess.run(
            [afconvert, "-f", "m4af", "-d", "aac", str(wav_path), str(out_path)],
            check=False,
            capture_output=True,
            timeout=120,
        )
        if result.returncode != 0 or out_path.stat().st_size < 32:
            out_path.unlink(missing_ok=True)
            return None
        return out_path, out_path.name, "audio/mp4"
    except Exception as exc:
        LOGGER.debug("event=audio_compress_afconvert_failed detail=%s", type(exc).__name__)
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
