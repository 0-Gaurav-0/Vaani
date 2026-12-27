import json
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from vaani.meeting import assemble as asm
from vaani.meeting import prepare as prep
from vaani.meeting import worker
from vaani.meeting.control import MeetingControl
from vaani.meeting.gemini import QuotaError, parse_words
from vaani.meeting.job import PREPARED, RECORDED, RECORDING, WRITTEN, MeetingJob
from vaani.meeting.recorder import CLIENT_MARKER, parec_argv


# ---- job -----------------------------------------------------------------

def test_job_roundtrip_and_due(tmp_path):
    job = MeetingJob(tmp_path, started=1.0)
    job.save()
    job.advance(RECORDED, stopped=5.0)
    again = MeetingJob.load(tmp_path)
    assert again.state == RECORDED and again.stopped == 5.0
    again.fail("quota", retry_after=time.time() + 100)
    assert not MeetingJob.load(tmp_path).due()
    assert MeetingJob.load(tmp_path).due(now=time.time() + 200)
    assert (tmp_path / "job.json").stat().st_mode & 0o777 == 0o600


# ---- recorder ------------------------------------------------------------

def test_meeting_parec_is_never_matched_by_dictation_reaper(monkeypatch):
    from vaani import audio as audio_mod

    line = " ".join(parec_argv("@DEFAULT_SOURCE@"))
    assert CLIENT_MARKER in line
    seen = {"n": 0}

    def check_output(argv, **kwargs):
        seen["n"] += 1
        return f" 3333 {line}\n" if seen["n"] == 1 else ""

    kills = []
    monkeypatch.setattr(audio_mod.subprocess, "check_output", check_output)
    monkeypatch.setattr(audio_mod.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.setattr(audio_mod.time, "sleep", lambda _s: None)
    assert audio_mod.reap_orphan_parec() == 0 and kills == []


# ---- prepare -------------------------------------------------------------

def _raw(path: Path, signal: np.ndarray) -> None:
    path.write_bytes((np.clip(signal, -1, 1) * 32767).astype("<i2").tobytes())


def _speechy(seconds: float, gap_at: float | None = None) -> np.ndarray:
    t = np.arange(int(16000 * seconds)) / 16000
    x = 0.05 * np.sin(2 * np.pi * 200 * t)
    if gap_at is not None:
        x[int(gap_at * 16000): int((gap_at + 1.0) * 16000)] = 0
    return x


def test_plan_cuts_picks_the_pause_near_the_limit():
    rms = np.full(50 * 100, 0.1)  # 100 s of "speech" at 50 frames/s
    rms[50 * 80: 50 * 81] = 0.0  # pause at 80-81 s
    cuts = prep.plan_cuts(rms, part_s=90, search_s=30)
    assert len(cuts) == 1 and 80 <= cuts[0] <= 81


def test_prepare_writes_flac_and_overlapping_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(prep, "PART_S", 40)
    monkeypatch.setattr(prep, "SEARCH_S", 15)
    monkeypatch.setattr(prep, "OVERLAP_S", 5)
    audio = tmp_path / "audio"
    audio.mkdir()
    _raw(audio / "mic.raw", _speechy(70, gap_at=33))
    _raw(audio / "system.raw", _speechy(70) * 0.5)
    parts = prep.prepare(tmp_path, mix_system=True)
    for name in ("mic", "system", "mix"):
        assert abs(sf.info(str(audio / f"{name}.flac")).duration - 70) < 0.1
    assert not (audio / "mic.raw").exists() and not (audio / "system.raw").exists()
    assert len(parts) == 2
    assert 33 <= parts[1]["cut"] <= 34 and parts[1]["start"] == pytest.approx(parts[1]["cut"] - 5)
    assert parts[0]["end"] == parts[1]["cut"]
    for p in parts:
        assert (tmp_path / "parts" / p["file"]).is_file()


# ---- gemini parsing + assembly -------------------------------------------

def _body(words):
    """words: [(text, start, speaker)] → interactions-style body (one block).

    start/end_index are UTF-8 *byte* offsets, as the real API returns them.
    """
    text, anns = "", []
    for w, start, spk in words:
        si = len(text.encode("utf-8"))
        text += w + " "
        anns.append({"type": "word_info", "text": w, "speaker": spk, "start_index": si,
                     "end_index": si + len(w.encode("utf-8")),
                     "start_offset": f"{start:.3f}s", "end_offset": f"{start + 0.3:.3f}s"})
    return {"status": "completed", "steps": [{"type": "model_output", "content": [
        {"type": "text", "text": text.strip(), "annotations": anns}]}]}


def test_parse_words_reads_offsets_and_speakers():
    blocks, words = parse_words(_body([("Hello", 0.1, "spk:0"), ("world", 0.5, "spk:1")]))
    assert blocks == ["Hello world"]
    assert words[1].start == pytest.approx(0.5) and words[1].speaker == "spk:1"


def test_parse_words_maps_gemini_byte_offsets_to_str():
    # Regression (2026-11-10): real Hindi meetings carry byte offsets; slicing the
    # str with them put 30-64 % of the text under the wrong speaker.
    spoken = [("नमस्ते", 0.2, "spk:0"), ("दोस्तों,", 0.8, "spk:0"), ("meeting", 1.6, "spk:1"),
              ("शुरू", 2.0, "spk:1"), ("करें?", 2.4, "spk:1"), ("ठीक", 3.6, "spk:0"), ("😀", 4.0, "spk:0")]
    blocks, words = parse_words(_body(spoken))
    assert [blocks[0][w.si:w.ei] for w in words] == [w for w, _, _ in spoken]


def test_assemble_hindi_turns_keep_their_speaker_time_and_text():
    parts = [{"start": 0.0, "cut": 0.0, "end": 20.0}, {"start": 10.0, "cut": 20.0, "end": 40.0}]
    p0 = _body([("हाँ", 1, "spk:0"), ("बोलो", 2, "spk:0"), ("मॉडल", 12, "spk:1"),
                ("का", 14, "spk:1"), ("prompt", 16, "spk:1")])
    # Part 1 hears the overlap again under its own labels, then a new speaker after the cut.
    p1 = _body([("मॉडल", 2, "spk:0"), ("का", 4, "spk:0"), ("prompt", 6, "spk:0"),
                ("चलो", 12, "spk:1"), ("ठीक", 13, "spk:1"), ("है।", 14, "spk:1")])
    turns = asm.assemble(parts, [p0, p1])
    assert [(t.speaker, t.start, t.text) for t in turns] == [
        (1, 1.0, "हाँ बोलो"), (2, 12.0, "मॉडल का prompt"), (3, 22.0, "चलो ठीक है।")]


def test_bad_offsets_fall_back_to_word_text():
    text = "नमस्ते 😀 ok"  # 11 chars, 26 bytes

    def ann(word, si, ei, t, spk="spk:0"):
        return {"type": "word_info", "text": word, "speaker": spk, "start_index": si, "end_index": ei,
                "start_offset": f"{t}s", "end_offset": f"{t + 0.2}s"}

    body = {"steps": [{"content": [{"type": "text", "text": text, "annotations": [
        ann("नमस्ते", 1, 17, 0.1),  # mid-character bytes round outward to whole characters
        ann("😀", 19, 23, 0.5),  # 4-byte character
        ann("ok", 9, 11, 0.9, "spk:1"),  # character offsets (older shape) still accepted
        ann("x", 999, 1005, 1.2, "spk:2"),  # out of range
        ann("y", None, 3, 1.4, "spk:2"),  # missing
    ]}]}]}
    _, words = parse_words(body)
    assert [(w.si, w.ei) for w in words] == [(0, 6), (7, 8), (9, 11), (-1, -1), (-1, -1)]
    turns = asm.assemble([{"start": 0.0, "cut": 0.0, "end": 2.0}], [body])
    assert [(t.speaker, t.text) for t in turns] == [(1, "नमस्ते 😀"), (2, "ok"), (3, "x y")]


def test_overlap_matching_keeps_devanagari_vowel_signs():
    # Old \W stripping turned all of these into "क" → false speaker-link votes.
    assert len({asm._norm(w) for w in ("का", "की", "के", "को", "कि")}) == 5
    assert asm._norm("है।") == asm._norm("है") and asm._norm("Hello,") == asm._norm("hello")
    assert asm._norm("ज़") == asm._norm("ज़")  # precomposed vs combining nukta
    prev = [(14.0, asm._norm("का"), 1)]
    assert asm.link_speakers(prev, [(14.2, asm._norm("की"), "spk:0")]) == {}
    assert asm.link_speakers(prev, [(14.2, asm._norm("का"), "spk:0")]) == {"spk:0": 1}


class ListLogger:
    def __init__(self):
        self.lines = []

    def warning(self, msg, *args):
        self.lines.append(msg % args)

    info = error = warning


def test_quota_429_logs_redacted_body_and_keeps_it():
    import httpx
    from vaani.meeting import gemini as gem

    key = "AIza" + "k" * 35
    log = ListLogger()
    g = gem.GeminiTranscriber(key, client=object(), logger=log)
    body = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                 "message": f"Quota exceeded for metric generate_requests_per_minute (key {key})"}})
    with pytest.raises(QuotaError) as caught:
        g._check(httpx.Response(429, headers={"retry-after": "30"}, text=body), "transcribe")
    err = caught.value
    assert err.retry_s == 60 and "generate_requests_per_minute" in str(err) and key not in str(err)
    assert len(log.lines) == 1 and "requests_per_minute" in log.lines[0]
    assert key not in log.lines[0] and "<key>" in log.lines[0]


def test_assemble_links_speakers_across_parts_and_drops_overlap_duplicates():
    parts = [{"start": 0.0, "cut": 0.0, "end": 20.0}, {"start": 10.0, "cut": 20.0, "end": 40.0}]
    # Part 0: A speaks 0-9, B speaks 12-19 (overlap region 10-20 is B).
    p0 = _body([("alpha", 1, "spk:0"), ("one", 2, "spk:0"), ("bravo", 12, "spk:1"),
                ("two", 14, "spk:1"), ("three", 16, "spk:1")])
    # Part 1 (local time): its labels are swapped; B at 2-6 (abs 12-16), A after cut.
    p1 = _body([("bravo", 2, "spk:0"), ("two", 4, "spk:0"), ("three", 6, "spk:0"),
                ("charlie", 12, "spk:1"), ("four", 14, "spk:1")])
    turns = asm.assemble(parts, [p0, p1])
    assert [(t.speaker, t.text) for t in turns] == [
        (1, "alpha one"), (2, "bravo two three"), (3, "charlie four")]
    md = asm.to_markdown("M", turns, {2: "Rahul"})
    assert "**Rahul** [00:00:12]" in md and "**Speaker 3** [00:00:22]" in md


def test_assemble_maps_returning_speaker_to_same_id():
    parts = [{"start": 0.0, "cut": 0.0, "end": 20.0}, {"start": 10.0, "cut": 20.0, "end": 40.0}]
    p0 = _body([("hi", 1, "spk:0"), ("same", 12, "spk:0"), ("words", 14, "spk:0")])
    p1 = _body([("same", 2, "spk:3"), ("words", 4, "spk:3"), ("later", 15, "spk:3")])
    turns = asm.assemble(parts, [p0, p1])
    assert [(t.speaker, t.text) for t in turns] == [(1, "hi same words later")]


# ---- worker --------------------------------------------------------------

class FakeTranscriber:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = 0, fail_first

    def transcribe(self, path):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise QuotaError(120)
        return _body([("namaste", 0.5, "spk:0"), ("hello", 1.5, "spk:1")])


def _recorded_job(tmp_path):
    d = tmp_path / "2026-10-23 1530"
    (d / "audio").mkdir(parents=True)
    _raw(d / "audio" / "mic.raw", _speechy(3))
    _raw(d / "audio" / "system.raw", _speechy(3))
    MeetingJob(d, state=RECORDED, started=1.0, stopped=4.0).save()
    return d


def test_worker_pauses_on_quota_then_resumes_without_respending(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _recorded_job(tmp_path)
    fake = FakeTranscriber(fail_first=True)
    assert worker.process_all(tmp_path, fake) == 1
    job = MeetingJob.load(d)
    assert job.state == PREPARED and job.retry_after > time.time() and "quota" in job.error
    job.retry_after = 0
    job.save()
    assert worker.process_all(tmp_path, fake) == 0
    assert MeetingJob.load(d).state == WRITTEN and fake.calls == 2
    md = (d / "transcript.md").read_text()
    assert "**Speaker 1** [00:00:00]" in md and "namaste" in md and "**Speaker 2**" in md
    assert worker.process_all(tmp_path, fake) == 0 and fake.calls == 2  # nothing re-sent


def test_worker_without_key_keeps_audio_and_retries_later(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _recorded_job(tmp_path)
    assert worker.process_all(tmp_path, None) == 1
    job = MeetingJob.load(d)
    assert job.state == PREPARED and "GEMINI_API_KEY" in job.error
    assert (d / "audio" / "mix.flac").is_file()


def test_sweep_deletes_only_audio_and_keeps_what_rebuilds_the_transcript(tmp_path):
    d = tmp_path / "2026-10-01 1000"
    (d / "audio").mkdir(parents=True)
    (d / "parts").mkdir()
    for name in ("audio/mic.flac", "audio/mix.flac", "audio/system.raw", "parts/part-00.flac"):
        (d / name).write_bytes(b"x")
    (d / "parts" / "part-00.json").write_text("{}")
    (d / "transcript.md").write_text("# M")
    MeetingJob(d, state=WRITTEN, started=1.0, stopped=100.0).save()
    worker.sweep_old_audio(tmp_path, now=100.0 + worker.AUDIO_RETENTION_S - 1)
    assert (d / "audio" / "mic.flac").is_file()  # not old enough yet
    worker.sweep_old_audio(tmp_path, now=100.0 + worker.AUDIO_RETENTION_S + 1)
    assert not (d / "audio").exists() and not (d / "parts" / "part-00.flac").exists()
    assert (d / "parts" / "part-00.json").is_file() and (d / "transcript.md").is_file()
    assert (d / "job.json").is_file()


class FakeClock:
    def __init__(self, t=1_800_000_000.0):
        self.t, self.sleeps = t, []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.t += seconds


class QuotaThenOk:
    """429 with the given retry hints, then a normal response."""

    def __init__(self, *retry_s):
        self.retry_s, self.calls = list(retry_s), 0

    def transcribe(self, path):
        self.calls += 1
        if self.retry_s:
            raise QuotaError(self.retry_s.pop(0), "RESOURCE_EXHAUSTED per-minute")
        return _body([("नमस्ते", 0.5, "spk:0")])


def _prepared_job(tmp_path, name="2026-11-10 1000"):
    d = tmp_path / name
    (d / "parts").mkdir(parents=True)
    (d / "parts" / "part-00.flac").write_bytes(b"fLaC")
    MeetingJob(d, state=PREPARED, started=1.0, stopped=4.0,
               parts=[{"file": "part-00.flac", "start": 0.0, "cut": 0.0, "end": 3.0}]).save()
    return d


def test_drain_sleeps_through_a_short_quota_pause(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _prepared_job(tmp_path)
    clock, fake = FakeClock(), QuotaThenOk(60)
    assert worker.drain(tmp_path, fake, clock=clock, sleep=clock.sleep, jitter=lambda: 2.0) == 0
    job = MeetingJob.load(d)
    assert job.state == WRITTEN and fake.calls == 2
    assert clock.sleeps == [62.0]  # the server's 60 s + jitter, not the daemon's 30 min tick
    assert job.attempts == 0 and job.quota_streak == 0 and job.error == ""
    assert "RESOURCE_EXHAUSTED" in job.errors[-1]["error"]  # kept after the job advanced


def test_drain_leaves_a_long_quota_pause_to_the_daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _prepared_job(tmp_path)
    clock = FakeClock()
    assert worker.drain(tmp_path, QuotaThenOk(3600), clock=clock, sleep=clock.sleep, jitter=lambda: 2.0) == 1
    job = MeetingJob.load(d)
    assert clock.sleeps == [] and job.state == PREPARED and job.retry_after == clock.t + 3600


def test_drain_backs_off_while_429s_continue_then_hands_over(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _prepared_job(tmp_path)
    clock, fake = FakeClock(), QuotaThenOk(60, 60, 60, 60)
    assert worker.drain(tmp_path, fake, clock=clock, sleep=clock.sleep, jitter=lambda: 2.0) == 1
    job = MeetingJob.load(d)
    # 60, 120, 240 s slept here; the 4th pause (480 s) is left to the daemon's timer.
    assert clock.sleeps == [62.0, 122.0, 242.0] and fake.calls == 4
    assert job.quota_streak == 4 and job.attempts == 0 and job.retry_after == clock.t + 480


def test_quota_wait_doubles_and_caps():
    assert [worker.quota_wait(60, n) for n in (1, 2, 3, 4)] == [60, 120, 240, 480]
    assert worker.quota_wait(60, 30) == worker.QUOTA_BACKOFF_MAX_S
    assert worker.quota_wait(900, 1) == 900  # a longer server hint always wins


def test_quota_pauses_never_push_a_job_to_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    d = _prepared_job(tmp_path)

    class BusyThenBroken:
        calls = 0

        def transcribe(self, path):
            self.calls += 1
            if self.calls <= worker.MAX_ATTEMPTS:
                raise QuotaError(60)
            raise RuntimeError("gemini transcribe http 503")

    clock, fake = FakeClock(), BusyThenBroken()
    for _ in range(worker.MAX_ATTEMPTS + 1):
        worker.process_all(tmp_path, fake, clock=clock)
        clock.t = MeetingJob.load(d).retry_after
    job = MeetingJob.load(d)
    assert fake.calls == worker.MAX_ATTEMPTS + 1
    assert job.state == PREPARED and job.attempts == 1 and job.quota_streak == 0


def test_process_all_stops_at_the_first_quota_pause(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "notify", lambda *a, **k: None)
    a = _prepared_job(tmp_path, "2026-11-10 1000")
    b = _prepared_job(tmp_path, "2026-11-10 1100")
    fake = QuotaThenOk(60)
    assert worker.process_all(tmp_path, fake, clock=FakeClock()) == 2
    assert fake.calls == 1  # b is not uploaded just to hit the same per-account 429
    assert MeetingJob.load(a).quota_streak == 1 and MeetingJob.load(b).retry_after == 0


# ---- control ----------------------------------------------------------

class FakeRecorder:
    def __init__(self):
        self.active, self.elapsed, self.starts, self.stops = False, 0.0, 0, 0
        self.job = None
        self.paused_flag = False

    def start(self):
        self.active = True
        self.starts += 1
        self.job = MeetingJob(Path("/tmp/x"), started=time.time())
        return self.job

    def stop(self):
        self.active = False
        self.stops += 1
        return MeetingJob(Path("/tmp/x"), state=RECORDED)

    def pause(self):
        if self.paused_flag:
            return False
        self.paused_flag = True
        self.job.paused_since = time.time()
        return True

    def resume(self):
        if not self.paused_flag:
            return False
        self.paused_flag = False
        self.job.paused_since = 0.0
        return True

    def level(self):
        return 0.3


class FakePill:
    def __init__(self):
        self.shown = self.hidden = 0
        self.levels, self.commands, self.updates = [], [], []

    def show(self, **kw):
        self.shown += 1

    def update(self, **kw):
        self.updates.append(kw)

    def level(self, v):
        self.levels.append(v)

    def poll_command(self):
        return self.commands.pop(0) if self.commands else None

    def hide(self):
        self.hidden += 1


def _control(monkeypatch, **kw):
    import vaani.meeting.control as ctl
    monkeypatch.setattr(ctl, "notify", lambda *a, **k: None)
    spawned, cues = [], []
    rec, pill = FakeRecorder(), FakePill()
    c = MeetingControl(Path("/tmp/meet"), recorder=rec, pill=pill, sound=cues.append,
                       spawn=lambda: spawned.append(1), **kw)
    return c, rec, pill, spawned, cues


def _wait(cond, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def test_control_r_starts_single_r_ignored_rr_stops_and_pill_hides(monkeypatch):
    c, rec, pill, spawned, cues = _control(monkeypatch)
    assert c.shortcut(1) and rec.active and pill.shown == 1
    assert _wait(lambda: pill.levels)  # waveform fed while recording
    assert not c.shortcut(1) and rec.active  # stray tap does not stop
    assert c.shortcut(2) and not rec.active and spawned == [1]
    assert pill.hidden == 1  # gone immediately, no processing pill
    assert cues == ["start", "busy", "stop"]
    assert c.shortcut(1) and rec.starts == 2  # next meeting right away


def test_paused_meeting_transcription_saves_recording_without_spawning(monkeypatch):
    monkeypatch.setenv("VAANI_MEETING_TRANSCRIPTION", "0")
    c, rec, _, spawned, _ = _control(monkeypatch)
    assert c.shortcut(1) and rec.active
    assert c.shortcut(2) and not rec.active
    assert spawned == []


def test_paused_worker_leaves_meeting_queue_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("VAANI_MEETING_TRANSCRIPTION", "0")

    def unexpected(*args):
        pytest.fail("Paused meetings must not read credentials or process the queue")

    monkeypatch.setattr(worker, "gemini_key", unexpected)
    monkeypatch.setattr(worker, "drain", unexpected)
    assert worker.main([str(tmp_path)]) == 0


def test_cli_worker_resumes_legacy_job_with_no_gemini_upload(tmp_path, monkeypatch):
    from vaani.meeting import cli_format

    monkeypatch.setenv("VAANI_MEETING_TRANSCRIPTION", "cli")
    directory = tmp_path / "meeting"
    parts = directory / "parts"
    parts.mkdir(parents=True)
    (parts / "part-01.json").write_text("{}", encoding="utf-8")  # legacy provider data
    job = MeetingJob(
        directory, state="transcribed", parts=[{"file": "part-01.flac", "start": 0, "cut": 0}],
        retry_after=time.time() + 3600, quota_streak=1,
    )
    monkeypatch.setattr(worker, "gemini_key", lambda: pytest.fail("Gemini key was read"))
    monkeypatch.setattr(worker, "notify", lambda *a: None)
    monkeypatch.setattr(worker.LocalMeetingTranscriber, "transcribe", lambda self, audio: {
        "words": [{"text": "hello", "start": 1, "end": 2, "speaker": "spk:1"}],
    })
    agents = []

    def format_using_agent(agent, rows):
        agents.append(agent)
        if agent == "codex":
            raise FileNotFoundError
        return ["Hello."]

    monkeypatch.setattr(cli_format, "_run_agent", format_using_agent)
    job.save()
    assert worker.main([str(tmp_path)]) == 0
    assert agents == ["codex", "claude"]
    assert "Speaker 1** [00:00:01]" in (directory / "transcript.md").read_text()
    assert "Hello." in (directory / "transcript.md").read_text()
    assert (parts / "part-01.local.json").exists()
    assert (parts / "part-01.json").read_text() == "{}"


def test_control_pill_pause_resume_stop(monkeypatch):
    c, rec, pill, spawned, cues = _control(monkeypatch)
    c.shortcut(1)
    pill.commands += ["pause"]
    assert _wait(lambda: rec.paused_flag)
    assert pill.updates[-1]["paused_since"] > 0
    pill.commands += ["resume"]
    assert _wait(lambda: not rec.paused_flag)
    pill.commands += ["stop"]
    assert _wait(lambda: not rec.active) and spawned == [1] and pill.hidden == 1


def test_control_cap_counts_recorded_time_and_processes(monkeypatch):
    import vaani.meeting.control as ctl
    monkeypatch.setattr(ctl, "WARN_BEFORE_MAX_S", 1)
    c, rec, pill, spawned, cues = _control(monkeypatch, max_s=10)
    c.shortcut(1)
    rec.elapsed = 9.5
    assert _wait(lambda: "warn" in cues)
    assert rec.active
    rec.elapsed = 10.0
    assert _wait(lambda: not rec.active) and spawned == [1]


def test_retry_delay_wakes_at_the_earliest_retry_not_every_30_min():
    import vaani.meeting.control as ctl
    from vaani.meeting import job as job_mod

    now = 1_800_000_000.0

    def job(state, retry_after=0.0, **kw):
        return MeetingJob(Path("/x"), state=state, retry_after=retry_after, **kw)

    assert ctl.retry_delay([], now) == ctl.RETRY_CHECK_S
    assert ctl.retry_delay([job(WRITTEN), job(RECORDING)], now) == ctl.RETRY_CHECK_S
    assert ctl.retry_delay([job(PREPARED, now + 60), job(PREPARED, now + 900)], now) == 60 + ctl.RETRY_GRACE_S
    assert ctl.retry_delay([job(PREPARED, now + 7200)], now) == ctl.RETRY_CHECK_S  # re-plans on the way
    assert ctl.retry_delay([job(RECORDED)], now) == ctl.RETRY_POLL_S  # being processed right now
    # A worker sleeping through the pause wakes before the daemon would spawn another.
    assert max(worker.JITTER_S) < ctl.RETRY_GRACE_S
    backoff, quota = job(PREPARED, now + 100), job(PREPARED, now + 200, quota_streak=1)
    assert job_mod.next_retry_at([backoff, quota], now) == now + 100
    assert job_mod.next_retry_at([backoff, quota], now, quota_only=True) == now + 200


def test_retry_loop_spawns_once_the_pause_is_over_and_a_kick_only_replans(tmp_path, monkeypatch):
    import threading

    import vaani.meeting.control as ctl

    monkeypatch.setattr(ctl, "RETRY_GRACE_S", 0.0)
    monkeypatch.setattr(ctl, "RETRY_MIN_S", 0.01)
    monkeypatch.setattr(ctl, "RETRY_POLL_S", 60.0)  # after the spawn nothing runs the job; keep waiting
    d = tmp_path / "2026-11-10 1000"
    d.mkdir()
    due_at = time.time() + 0.3
    MeetingJob(d, state=PREPARED, retry_after=due_at).save()
    spawned = []
    c = MeetingControl(tmp_path, recorder=FakeRecorder(), spawn=lambda: spawned.append(time.time()))
    loop = threading.Thread(target=c._retry_loop, daemon=True)
    loop.start()
    assert _wait(lambda: spawned, timeout=3.0) and spawned[0] >= due_at
    # The job is still due (nothing ran it). A kick — e.g. a meeting stop that
    # spawned its own worker — only re-plans; it must not spawn a second one.
    c._kick.set()
    time.sleep(0.2)
    assert len(spawned) == 1
    c.shutdown()
    loop.join(2.0)
    assert not loop.is_alive() and len(spawned) == 1


# ---- hotkey --------------------------------------------------------------

def test_hotkey_r_taps_abort_dictation_and_count(monkeypatch):
    from vaani.hotkeys import MiddleButtonHotkeyManager

    now = [0.0]
    meetings, aborts = [], []
    m = MiddleButtonHotkeyManager(lambda mode: True, clock=lambda: now[0],
                                  on_meeting=meetings.append, on_abort_quiet=lambda: aborts.append(1))
    monkeypatch.setattr(m, "_trackpoint_middle_state", lambda: True)
    m._session_active = True  # 150 ms hold already started dictation
    m.on_r_key(True); m.on_r_key(False)
    now[0] = 0.2
    m.on_r_key(True); m.on_r_key(True)  # autorepeat ignored
    m.on_r_key(False)
    m.meeting_tick()
    assert meetings == []  # window still open
    now[0] = 0.8
    m.meeting_tick()
    assert meetings == [2] and aborts == [1]
    assert not m._session_active and m._meeting_hold and m._ignore_until_up


def test_hotkey_meeting_hold_release_resets_gesture(monkeypatch):
    from vaani import hotkeys as hk

    now = [0.0]
    m = hk.MiddleButtonHotkeyManager(lambda mode: True, clock=lambda: now[0], on_meeting=lambda n: None)
    monkeypatch.setattr(m, "_trackpoint_middle_state_for_press", lambda: True)
    middle = [True]
    monkeypatch.setattr(m, "_trackpoint_middle_state", lambda: middle[0])
    monkeypatch.setattr(m, "_media_topology_is_verified", lambda: False)
    m._handle_button_event(4)  # press
    m.on_r_key(True); m.on_r_key(False)
    middle[0] = False
    m._handle_button_event(5)  # release
    assert m._button_source is None and not m._gesture.down and m._gesture.armed_until < 0
    assert not m._ignore_until_up and not m._meeting_hold


class FakeRoot:
    def __init__(self):
        self.grabbed = 0
        self.log = []

    def grab_key(self, *a):
        self.grabbed += 1
        self.log.append("grab")

    def ungrab_key(self, *a):
        self.grabbed -= 1
        self.log.append("ungrab")


def _manager_with_grab(monkeypatch, middle):
    from vaani import hotkeys as hk

    meetings = []
    m = hk.MiddleButtonHotkeyManager(lambda mode: True, on_meeting=meetings.append, on_cancel=lambda: None)
    m._r_keycode, m._root = 27, FakeRoot()
    m._dpy = type("D", (), {"flush": lambda self: None})()
    monkeypatch.setattr(m, "_trackpoint_middle_state_for_press", lambda: True)
    monkeypatch.setattr(m, "_trackpoint_middle_state", lambda: middle[0])
    monkeypatch.setattr(m, "_media_topology_is_verified", lambda: False)
    return m, meetings


def test_r_grab_released_on_poll_release_and_esc(monkeypatch):
    middle = [True]
    m, _ = _manager_with_grab(monkeypatch, middle)
    m._handle_button_event(4)
    assert m._root.grabbed == 1
    middle[0] = False
    m._sync_trackpoint_release()  # release event missed; poll catches it
    assert m._root.grabbed == 0
    middle[0] = True
    m._handle_button_event(4)
    assert m._root.grabbed == 1
    m._cancel_now()  # Esc
    assert m._root.grabbed == 0


def test_r_with_middle_up_never_starts_meeting(monkeypatch):
    middle = [True]
    m, meetings = _manager_with_grab(monkeypatch, middle)
    m._handle_button_event(4)
    middle[0] = False  # release lost, grab stale
    m.on_r_key(True)
    m._r_last = -10
    m.meeting_tick()
    assert meetings == [] and m._root.grabbed == 0


def test_recorder_pause_resume_appends_and_excludes_paused_time(tmp_path, monkeypatch):
    import stat
    from vaani.meeting import recorder as recmod

    fake = tmp_path / "parec"
    fake.write_text("#!/bin/sh\ntrap 'exit 0' INT TERM\nwhile :; do printf 'abcd'; sleep 0.01; done\n")
    fake.chmod(stat.S_IRWXU)
    monkeypatch.setattr(recmod, "scoped", lambda argv: argv)
    monkeypatch.setattr(recmod, "output_kind", lambda: "speaker")
    r = recmod.MeetingRecorder(tmp_path / "meet", parec=str(fake))
    job = r.start()
    mic = job.dir / "audio" / "mic.raw"
    time.sleep(0.3)
    assert r.pause() and not r.pause()
    size_paused = mic.stat().st_size
    assert size_paused > 0
    time.sleep(0.4)
    assert mic.stat().st_size == size_paused  # nothing captured while paused
    assert r.level() == 0.0
    paused_elapsed = r.elapsed
    time.sleep(0.2)
    assert r.elapsed == pytest.approx(paused_elapsed, abs=0.05)  # clock frozen
    assert r.resume()
    time.sleep(0.3)
    assert mic.stat().st_size > size_paused  # appended, not truncated
    done = r.stop()
    assert done.state == RECORDED and done.paused_total >= 0.4 and done.paused_since == 0.0
    assert not [p for p in job.pids if recmod._alive_meeting_pid(p)]


def test_adopt_keeps_a_meeting_paused_at_crash(tmp_path):
    from vaani.meeting import recorder as recmod

    d = tmp_path / "2026-10-23 0900"
    (d / "audio").mkdir(parents=True)
    MeetingJob(d, state=RECORDING, started=time.time() - 60, paused_since=time.time() - 10).save()
    r = recmod.MeetingRecorder(tmp_path)
    assert r.adopt() == [] and r.active and r.paused
