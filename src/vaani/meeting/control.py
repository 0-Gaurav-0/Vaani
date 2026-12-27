"""Meeting shortcut + pill handling inside the Vaani daemon (no heavy imports).

TrackPoint + R starts a meeting; TrackPoint + R R stops it; a single R while
recording is ignored so a stray tap can't end a meeting. The meeting pill
(its own process) shows a live waveform and recorded time with ⏸/▶ and ■;
it disappears the moment the meeting stops — processing runs in a detached
worker, so a new meeting can start right away. The 4 h cap counts recorded
time only (pauses excluded); hitting it stops *and processes*.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .job import TERMINAL, MeetingJob, find_jobs, next_retry_at
from .recorder import MAX_MEETING_S, WARN_BEFORE_MAX_S, MeetingRecorder
from .util import meeting_transcription_enabled, meeting_transcription_uses_cli, notify

LOGGER = logging.getLogger("vaani")

RETRY_CHECK_S = 30 * 60  # idle: no job waiting for a worker
RETRY_POLL_S = 5 * 60  # a job is being processed: notice a new long pause soon
# Spawn this long after a retry_after, so a worker already sleeping through
# the pause (it wakes 1-5 s after, worker.JITTER_S) takes the job first.
RETRY_GRACE_S = 15.0
RETRY_MIN_S = 5.0
TICK_S = 0.05  # pill waveform + button poll


def retry_delay(jobs: list[MeetingJob], now: float) -> float:
    """Seconds until the retry loop should look again.

    Wakes at the earliest pending ``retry_after`` (plus grace) instead of a
    fixed 30 min, so a 60 s free-tier pause no longer becomes a 30 min wait.
    """
    pending = [job for job in jobs if job.state not in TERMINAL]
    if not pending:
        return RETRY_CHECK_S
    delay = RETRY_POLL_S if any(job.retry_after <= now for job in pending) else RETRY_CHECK_S
    wake = next_retry_at(pending, now)
    if wake is not None:
        delay = min(delay, wake - now + RETRY_GRACE_S)
    return max(RETRY_MIN_S, delay)


class MeetingControl:
    def __init__(
        self,
        root: Path,
        *,
        recorder: MeetingRecorder | None = None,
        pill=None,
        sound: Callable[[str], None] | None = None,
        spawn: Callable[[], None] | None = None,
        logger: logging.Logger = LOGGER,
        max_s: float = MAX_MEETING_S,
    ):
        self.root = Path(root)
        self.recorder = recorder or MeetingRecorder(self.root, logger=logger)
        self.pill = pill
        self._sound = sound or (lambda cue: None)
        self._spawn = spawn or self._spawn_worker
        self._logger = logger
        self._lock = threading.RLock()
        self._token = 0
        self.max_s = max_s
        self._warned = False
        self._stop = threading.Event()
        self._kick = threading.Event()  # re-plan the retry loop (worker spawned / shutdown)

    @property
    def active(self) -> bool:
        return self.recorder.active

    # ---- user actions ------------------------------------------------------

    def shortcut(self, taps: int) -> bool:
        """Handle TrackPoint+R (taps=1) / TrackPoint+R R (taps>=2)."""
        with self._lock:
            if not self.recorder.active:
                return self._start()
            if taps >= 2:
                return self._finish("shortcut")
        self._logger.info("event=meeting_single_tap_ignored")
        self._sound("busy")
        return False

    def pause(self) -> bool:
        with self._lock:
            if not self.recorder.pause():
                return False
            self._sync_pill()
        self._sound("processing")
        return True

    def resume(self) -> bool:
        with self._lock:
            try:
                ok = self.recorder.resume()
            except Exception as exc:
                self._logger.error("event=meeting_resume_failed detail=%s", exc)
                self._sound("failure")
                notify("Meeting resume failed", f"{exc}"[:200] + "\nThe part recorded so far is kept.")
                self._finish("resume_failed")
                return False
            if not ok:
                return False
            self._sync_pill()
        self._sound("start")
        return True

    # ---- lifecycle ---------------------------------------------------------

    def _start(self) -> bool:
        try:
            job = self.recorder.start()
        except Exception as exc:
            self._logger.error("event=meeting_start_failed detail=%s", exc)
            self._sound("failure")
            notify("Meeting recording failed to start", str(exc)[:200])
            return False
        self._sound("start")
        self._begin_session()
        notify("Meeting recording", f"TrackPoint + R R or ■ on the red pill to stop.\n{job.dir}")
        return True

    def _begin_session(self) -> None:
        self._token += 1
        self._warned = False
        if self.pill is not None:
            job = self.recorder.job
            try:
                self.pill.show(
                    started=job.started,
                    max_s=self.max_s,
                    warn_s=max(0.0, self.max_s - WARN_BEFORE_MAX_S),
                    paused_total=job.paused_total,
                    paused_since=job.paused_since,
                )
            except Exception as exc:
                self._logger.warning("event=meeting_pill_failed detail=%s", type(exc).__name__)
        threading.Thread(target=self._loop, args=(self._token,), daemon=True, name="vaani-meeting").start()

    def _sync_pill(self) -> None:
        job = self.recorder.job
        if self.pill is None or job is None:
            return
        try:
            self.pill.update(
                started=job.started,
                max_s=self.max_s,
                warn_s=max(0.0, self.max_s - WARN_BEFORE_MAX_S),
                paused_total=job.paused_total,
                paused_since=job.paused_since,
            )
        except Exception:
            pass

    def _finish(self, reason: str) -> bool:
        with self._lock:
            self._token += 1
            if self.pill is not None:
                self.pill.hide()  # gone now; processing is background work
            job = self.recorder.stop()
        if job is None:
            return False
        self._logger.info("event=meeting_finish reason=%s", reason)
        self._sound("stop")
        if meeting_transcription_enabled():
            notify("Meeting saved", "Transcribing in the background; you'll get a notification.")
            self._spawn()
            self._kick.set()  # retry loop: a job is pending now, re-plan its next check
        else:
            notify("Meeting saved", f"Transcription is paused. Audio saved in {job.dir}")
        return True

    def _loop(self, token: int) -> None:
        ticks = 0
        while not self._stop.wait(TICK_S):
            with self._lock:
                if token != self._token or not self.recorder.active:
                    return
            ticks += 1
            if self.pill is not None:
                self.pill.level(self.recorder.level())
                command = self.pill.poll_command()
                if command == "stop":
                    self._finish("pill")
                    return
                if command == "pause":
                    self.pause()
                elif command == "resume":
                    self.resume()
            if ticks % 20 == 0:
                recorded = self.recorder.elapsed
                if not self._warned and recorded >= self.max_s - WARN_BEFORE_MAX_S:
                    self._warned = True
                    self._sound("warn")
                    notify("Meeting will stop in 5 minutes", "4 hour limit. Start a new meeting to continue.")
                if recorded >= self.max_s:
                    self._finish("cap")
                    return

    def startup(self) -> None:
        """Adopt a meeting that survived a restart; queue work left by a crash."""
        closed = self.recorder.adopt()
        if self.recorder.active:
            self._begin_session()
        if not meeting_transcription_enabled():
            return
        local = meeting_transcription_uses_cli()
        if closed or any(
            (local and job.state not in TERMINAL and job.transcription_backend != "cli") or job.due()
            for job in find_jobs(self.root)
        ):
            self._spawn()
        threading.Thread(target=self._retry_loop, daemon=True, name="vaani-meeting-retry").start()

    def _retry_loop(self) -> None:
        """Spawn a worker when a paused job comes due (see :func:`retry_delay`)."""
        while not self._stop.is_set():
            try:
                delay = retry_delay(find_jobs(self.root), time.time())
            except Exception:
                delay = RETRY_CHECK_S
            kicked = self._kick.wait(delay)
            self._kick.clear()
            if self._stop.is_set():
                return
            if kicked:
                continue  # a worker was just spawned; only re-plan
            try:
                if any(job.due() for job in find_jobs(self.root)):
                    self._spawn()
            except Exception:
                pass

    def shutdown(self) -> None:
        # Deliberately leaves a running meeting recording; the next start adopts it.
        self._stop.set()
        self._kick.set()
        if self.pill is not None:
            self.pill.hide()

    def _spawn_worker(self) -> None:
        argv = [sys.executable, "-m", "vaani.meeting.worker", str(self.root)]
        if shutil.which("systemd-run"):
            # No fixed unit name: back-to-back meetings each get a worker;
            # the per-job flock stops two workers doing the same job.
            argv = ["systemd-run", "--user", "--collect", "--quiet", "--nice=10", *argv]
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self._logger.info("event=meeting_worker_spawned")
        except OSError as exc:
            self._logger.error("event=meeting_worker_spawn_failed detail=%s", exc)
