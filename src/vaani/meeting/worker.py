"""Process recorded meetings: ``python -m vaani.meeting.worker [ROOT]``.

Runs as its own niced process (spawned via ``systemd-run --user`` so Vaani
restarts don't kill it); the main dictation process imports none of this.
Each job advances one saved state at a time and resumes after a crash. A
free-tier 429 pauses the job (``retry_after``): a short pause (the usual
"retry in 60 s") is slept through here; a longer one ends the run and Vaani
re-spawns the worker when it is due. Audio is never deleted on failure.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import random
import sys
import time
from pathlib import Path

from .assemble import assemble, to_markdown
from .gemini import GeminiTranscriber, QuotaError
from .job import FAILED, PREPARED, RECORDED, TERMINAL, TRANSCRIBED, WRITTEN, MeetingJob, find_jobs, next_retry_at
from .local_stt import LocalMeetingTranscriber
from .prepare import prepare
from .util import default_root, gemini_key, meeting_transcription_enabled, meeting_transcription_uses_cli, notify

LOGGER = logging.getLogger("vaani")

AUDIO_RETENTION_S = 30 * 24 * 3600
AUDIO_SUFFIXES = (".flac", ".raw", ".wav")
MAX_ATTEMPTS = 8
# Quota pauses: the server's retry-after for the first, then doubling while
# 429s keep coming without progress (a daily cap must not mean a retry a minute).
QUOTA_BACKOFF_BASE_S = 60.0
QUOTA_BACKOFF_MAX_S = 3600.0
# Sleep through pauses up to INLINE_WAIT_S (at most INLINE_WAIT_TOTAL_S per run)
# instead of exiting; the daemon's retry timer covers longer ones.
INLINE_WAIT_S = 300.0
INLINE_WAIT_TOTAL_S = 15 * 60.0
# Wake 1-5 s after retry_after. Must stay below control.RETRY_GRACE_S so this
# sleeping worker, not one the daemon spawns at the same moment, takes the job.
JITTER_S = (1.0, 5.0)
MAX_ROUNDS = 40


def run_job(
    job: MeetingJob, transcriber: GeminiTranscriber | LocalMeetingTranscriber | None
) -> None:
    local = isinstance(transcriber, LocalMeetingTranscriber)
    suffix = ".local.json" if local else ".json"
    if job.state == RECORDED:
        parts = prepare(job.dir, mix_system=job.output == "headphones")
        job.advance(PREPARED, parts=parts)
        LOGGER.info("event=meeting_prepared dir=%s parts=%s", job.dir.name, len(parts))
    if job.state == PREPARED or (local and job.state == TRANSCRIBED):
        for part in job.parts:
            out = job.dir / "parts" / Path(part["file"]).with_suffix(suffix)
            if out.is_file():
                continue  # done in an earlier run; never spend quota twice
            if transcriber is None:
                raise RuntimeError("GEMINI_API_KEY missing")
            body = transcriber.transcribe(job.dir / "parts" / part["file"])
            tmp = out.with_suffix(".tmp")
            tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, out)
            if job.quota_streak:  # progress: the next 429 starts a fresh backoff
                job.quota_streak = 0
                job.save()
        if job.state == PREPARED:
            job.advance(TRANSCRIBED)
    if job.state == TRANSCRIBED:
        bodies = [
            json.loads((job.dir / "parts" / Path(p["file"]).with_suffix(suffix)).read_text(encoding="utf-8"))
            for p in job.parts
        ]
        turns = assemble(job.parts, bodies)
        if local:
            from .cli_format import format_turns

            turns = format_turns(turns)
        title = f"Meeting {job.dir.name}"
        (job.dir / "transcript.md").write_text(to_markdown(title, turns), encoding="utf-8")
        job.advance(WRITTEN)
        speakers = len({t.speaker for t in turns})
        LOGGER.info("event=meeting_written dir=%s turns=%s speakers=%s", job.dir.name, len(turns), speakers)
        notify("Meeting transcript ready", str(job.dir / "transcript.md"))


def sweep_old_audio(root: Path, now: float | None = None) -> None:
    """Delete the audio of meetings written more than AUDIO_RETENTION_S ago.

    Only audio goes (``audio/*``, ``parts/*.flac``). ``parts/*.json`` (the
    Gemini responses), ``job.json`` and ``transcript.md`` stay, so a transcript
    can always be rebuilt offline without spending quota.
    """
    now = time.time() if now is None else now
    for job in find_jobs(root):
        if job.state != WRITTEN or not job.stopped or now - job.stopped <= AUDIO_RETENTION_S:
            continue
        for sub in ("audio", "parts"):
            folder = job.dir / sub
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                if path.suffix.lower() in AUDIO_SUFFIXES and path.is_file():
                    try:
                        path.unlink()
                    except OSError:
                        pass
        try:
            (job.dir / "audio").rmdir()  # only succeeds once empty
        except OSError:
            pass


def quota_wait(retry_s: float, streak: int) -> float:
    """Seconds to pause after the ``streak``-th quota 429 in a row."""
    backoff = QUOTA_BACKOFF_BASE_S * 2 ** max(0, streak - 1)
    return max(retry_s, min(QUOTA_BACKOFF_MAX_S, backoff))


def _pending(root: Path) -> int:
    return sum(1 for job in find_jobs(root) if job.state not in TERMINAL)


def _switches_to_cli(job: MeetingJob, local: bool) -> bool:
    return local and job.state not in TERMINAL and job.transcription_backend != "cli"


def process_all(
    root: Path, transcriber: GeminiTranscriber | LocalMeetingTranscriber | None, *, clock=time.time
) -> int:
    """Run every due job. Returns the number still pending.

    Stops at the first quota pause: the limit is per account, so the next job
    would only upload its audio to get the same 429.
    """
    local = isinstance(transcriber, LocalMeetingTranscriber)
    for job in find_jobs(root):
        if not (job.due(clock()) or _switches_to_cli(job, local)):
            continue
        lock = open(job.dir / ".lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            continue  # another worker has it
        try:
            job = MeetingJob.load(job.dir)  # re-read under the lock
            if _switches_to_cli(job, local):
                job.transcription_backend = "cli"
                job.retry_after = 0.0
                job.quota_streak = job.attempts = 0
                job.save()
            elif not job.due(clock()):
                continue
            run_job(job, transcriber)
        except QuotaError as exc:
            job.quota_streak += 1
            wait = quota_wait(exc.retry_s, job.quota_streak)
            job.fail(str(exc)[:500], retry_after=clock() + wait, attempt=False)
            LOGGER.warning(
                "event=meeting_paused dir=%s retry_s=%.0f server_retry_s=%.0f streak=%s",
                job.dir.name,
                wait,
                exc.retry_s,
                job.quota_streak,
            )
            break
        except Exception as exc:
            backoff = min(6 * 3600, 300 * 2 ** job.attempts)
            job.quota_streak = 0
            job.fail(f"{type(exc).__name__}: {exc}"[:500], retry_after=clock() + backoff)
            LOGGER.exception("event=meeting_job_failed dir=%s attempts=%s", job.dir.name, job.attempts)
            if job.attempts >= MAX_ATTEMPTS:
                job.advance(FAILED, error=job.error)
                notify("Meeting processing failed", f"Audio kept in {job.dir}")
        finally:
            lock.close()
    return _pending(root)


def drain(
    root: Path,
    transcriber: GeminiTranscriber | LocalMeetingTranscriber | None,
    *,
    clock=time.time,
    sleep=time.sleep,
    jitter=None,
    max_rounds: int = MAX_ROUNDS,
) -> int:
    """Process jobs until none is due; sleep through short quota pauses.

    Re-scans after every pass, so a meeting stopped while we worked is picked
    up too. A job is retried in this run only after it changed (state or
    retry_after); one held by another worker stays skipped. Returns the number
    of jobs still pending.
    """
    jitter = jitter or (lambda: random.uniform(*JITTER_S))
    local = isinstance(transcriber, LocalMeetingTranscriber)
    seen: set[tuple[str, str, float]] = set()
    waited = 0.0
    for _ in range(max_rounds):
        now = clock()
        jobs = find_jobs(root)
        due = {
            (str(job.dir), job.state, job.retry_after) for job in jobs
            if job.due(now) or _switches_to_cli(job, local)
        }
        if due - seen:
            seen |= due
            process_all(root, transcriber, clock=clock)
            continue
        wake = next_retry_at(jobs, now, quota_only=True)
        if wake is None or wake - now > INLINE_WAIT_S:
            break
        wait = wake - now + jitter()
        if waited + wait > INLINE_WAIT_TOTAL_S:
            break
        LOGGER.info("event=meeting_worker_wait wait_s=%.0f", wait)
        sleep(wait)
        waited += wait
    return _pending(root)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]) if argv else default_root()
    from ..config import Settings
    from ..secrets import load_env_file

    load_env_file(Path.home() / ".config" / "vaani" / "vaani.env")
    if not meeting_transcription_enabled():
        return 0
    # Own file: two processes rotating vaani.log would clobber each other.
    log_dir = Settings.from_home().log_dir
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logging.basicConfig(
        filename=log_dir / "meeting.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines carry upload ids
    try:
        priority = os.nice(0)
        if priority < 10:
            os.nice(10 - priority)
    except OSError:
        pass
    if meeting_transcription_uses_cli():
        transcriber = LocalMeetingTranscriber()
    else:
        key = gemini_key()
        transcriber = GeminiTranscriber(key) if key else None
    sweep_old_audio(root)
    return 1 if drain(root, transcriber) else 0


if __name__ == "__main__":
    raise SystemExit(main())
