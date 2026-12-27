"""On-disk meeting job state (``job.json``); every step resumes from here."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

JOB_FILE = "job.json"

# Ordered pipeline states. A worker advances one state at a time and saves.
RECORDING = "recording"
RECORDED = "recorded"
PREPARED = "prepared"
TRANSCRIBED = "transcribed"
WRITTEN = "written"
FAILED = "failed"
STATES = (RECORDING, RECORDED, PREPARED, TRANSCRIBED, WRITTEN)
TERMINAL = (RECORDING, WRITTEN, FAILED)  # not waiting for a worker
ERROR_HISTORY = 20


@dataclass
class MeetingJob:
    dir: Path
    state: str = RECORDING
    started: float = 0.0
    stopped: float = 0.0
    output: str = "speaker"  # "speaker" (mic only) or "headphones" (mix both)
    pids: list[int] = field(default_factory=list)
    parts: list[dict] = field(default_factory=list)
    error: str = ""  # current error; cleared when the job advances
    retry_after: float = 0.0
    attempts: int = 0  # real failures only; quota pauses never count toward FAILED
    paused_total: float = 0.0  # seconds paused so far (not recorded)
    paused_since: float = 0.0  # epoch while paused, else 0
    quota_streak: int = 0  # quota pauses in a row without progress (0 = not quota-paused)
    transcription_backend: str = ""
    errors: list[dict] = field(default_factory=list)  # last ERROR_HISTORY errors, kept on advance

    @property
    def path(self) -> Path:
        return self.dir / JOB_FILE

    def save(self) -> None:
        data = asdict(self)
        data["dir"] = str(self.dir)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @classmethod
    def load(cls, directory: Path) -> "MeetingJob":
        data = json.loads((Path(directory) / JOB_FILE).read_text(encoding="utf-8"))
        data["dir"] = Path(directory)
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def advance(self, state: str, **changes) -> None:
        self.state = state
        self.error = ""
        for key, value in changes.items():
            setattr(self, key, value)
        self.save()

    def fail(self, error: str, *, retry_after: float = 0.0, attempt: bool = True) -> None:
        """Record an error without losing progress; ``retry_after`` = epoch seconds.

        ``attempt=False`` (quota pauses) leaves ``attempts`` alone, so a busy
        free tier can never push a job to FAILED. Every error is also kept in
        ``errors``, which survives ``advance``.
        """
        self.error = error
        self.retry_after = retry_after
        if attempt:
            self.attempts += 1
        self.errors = [*self.errors, {"at": round(time.time(), 1), "error": error[:500]}][-ERROR_HISTORY:]
        self.save()

    def due(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.state not in TERMINAL and now >= self.retry_after


def next_retry_at(jobs: list[MeetingJob], now: float, *, quota_only: bool = False) -> float | None:
    """Earliest future ``retry_after`` among jobs still waiting for a worker.

    ``quota_only`` limits it to jobs paused by a quota 429 (not error backoff).
    """
    times = [
        job.retry_after
        for job in jobs
        if job.state not in TERMINAL and job.retry_after > now and (job.quota_streak > 0 or not quota_only)
    ]
    return min(times) if times else None


def find_jobs(root: Path) -> list[MeetingJob]:
    jobs: list[MeetingJob] = []
    if not root.is_dir():
        return jobs
    for entry in sorted(root.iterdir()):
        if (entry / JOB_FILE).is_file():
            try:
                jobs.append(MeetingJob.load(entry))
            except (OSError, ValueError, TypeError):
                continue
    return jobs
