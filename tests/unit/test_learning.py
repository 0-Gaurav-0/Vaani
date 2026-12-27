"""Idle learning of misheard names/terms (vaani.learning)."""
import json
import sqlite3
import types
from pathlib import Path

import pytest

from vaani import learning
from vaani.groq import apply_vocab

WORDS = frozenset({"cloud", "code", "wheel", "site", "the", "a"})


def _rows(*texts):
    return [(i + 1, t) for i, t in enumerate(texts)]


def test_validate_takes_confident_non_word_on_context_and_rejects_risky_ones():
    rows = _rows("we found bugs in WANI today", "the Cloud Code CLI works", "the wheel has moved")
    props = [
        {"wrong": "WANI", "right": "Vaani", "confidence": 0.95, "evidence": "app name"},
        {"wrong": "Cloud Code", "right": "Claude Code", "confidence": 0.85, "evidence": "cli"},
        {"wrong": "wheel", "right": "Vaani", "confidence": 0.95, "evidence": "guess"},
        {"wrong": "missing", "right": "Thing", "confidence": 0.99, "evidence": "-"},
        {"wrong": "TI", "right": "TrulyInbox", "confidence": 0.9, "evidence": "-"},
        {"wrong": "Code", "right": "Claude Code", "confidence": 0.9, "evidence": "-"},
        {"wrong": "WANI", "right": "Vani", "confidence": 0.9, "evidence": "dup"},
        {"wrong": "bugs", "right": "bags", "confidence": 0.3, "evidence": "-"},
    ]
    cands, rejected = learning.validate(props, rows, known=set(), words=WORDS)
    by = {c["wrong"]: c for c in cands}
    assert by["WANI"]["needs_audio"] is False  # confident, not a dictionary word
    assert by["Cloud Code"]["needs_audio"] is True  # ordinary words: audio must confirm
    assert by["wheel"]["needs_audio"] is True  # never rewrite a plain word on context
    reasons = {r["wrong"]: r["reason"] for r in rejected}
    assert reasons["missing"] == "not_in_batch"
    assert reasons["TI"] == "too_short"
    assert reasons["Code"] == "wrong_inside_right"
    assert reasons["bugs"] == "low_confidence"
    assert [r["reason"] for r in rejected if r["wrong"] == "WANI"] == ["already_known"]


def test_learned_fixes_apply_to_dictation_and_user_file_wins(tmp_path, monkeypatch):
    learning.apply(
        [
            {"wrong": "WANI", "right": "Vaani", "confidence": 0.95, "verified": "context", "evidence": "x"},
            {"wrong": "Asyad", "right": "Azure", "confidence": 0.7, "verified": "audio", "evidence": "y"},
        ],
        agent="claude",
        now=1000.0,
    )
    assert apply_vocab("bugs in WANI, buy an Asyad box") == "bugs in Vaani, buy an Azure box"
    cfg = tmp_path / "cfg"
    (cfg / "vaani").mkdir(parents=True)
    (cfg / "vaani" / "vocab.json").write_text(json.dumps({"asyad": "a site"}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    assert apply_vocab("buy an Asyad box") == "buy an a site box"
    entry = learning.load_learned()["WANI"]
    assert entry["hits"] == 1 and entry["first_seen"] == 1000 and entry["agent"] == "claude"


def test_claude_output_is_parsed_from_structured_output_or_text():
    payload = {"corrections": [{"wrong": "a", "right": "b", "confidence": 1, "evidence": ""}]}

    def runner(argv, **kw):
        assert "--tools" in argv and argv[argv.index("--tools") + 1] == ""
        assert "--setting-sources" in argv
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"is_error": False, "structured_output": payload}), stderr="")

    def runner_text(argv, **kw):
        body = {"is_error": False, "result": "```json\n" + json.dumps(payload) + "\n```"}
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    learning._find = lambda name, extra=(): "/usr/bin/true"  # noqa: E731 — no real CLI
    assert learning.run_claude("p", timeout=5, runner=runner)[0]["right"] == "b"
    assert learning.run_claude("p", timeout=5, runner=runner_text)[0]["wrong"] == "a"


def _history(path: Path, texts):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, mode TEXT, "
        "detected_language TEXT, raw_text TEXT, final_text TEXT, delivery_status TEXT, cleanup_status TEXT, duration_ms INTEGER)"
    )
    for t in texts:
        con.execute("INSERT INTO history (created_at, mode, raw_text, final_text) VALUES ('x', 'smart', ?, ?)", (t, t))
    con.commit()
    con.close()
    return path


def test_run_once_learns_and_moves_on(tmp_path, monkeypatch):
    monkeypatch.setattr(learning, "dictionary_words", lambda: WORDS)
    monkeypatch.setattr(learning, "hint_terms", lambda limit=40: ["Vaani"])
    hist = _history(tmp_path / "h.sqlite3", ["we found bugs in WANI today ok", "open the Cloud Code CLI now please"])
    sessions = tmp_path / "sessions"
    (sessions / "s1").mkdir(parents=True)
    (sessions / "s1" / "transcript.txt").write_text("[000] open the Cloud Code CLI now please\n")
    import soundfile as sf
    import numpy as np

    sf.write(str(sessions / "s1" / "chunk-000.flac"), np.zeros(1600, dtype="int16"), 16000)
    prompts = []

    def agent(prompt):
        prompts.append(prompt)
        return "claude", [
            {"wrong": "WANI", "right": "Vaani", "confidence": 0.95, "evidence": "app"},
            {"wrong": "Cloud Code", "right": "Claude Code", "confidence": 0.85, "evidence": "cli"},
        ]

    report = learning.run_once(history=hist, sessions=sessions, agent=agent, transcribe=lambda wav, hint: f"open the {hint} CLI")
    assert report["status"] == "ok"
    assert {(a["wrong"], a["verified"]) for a in report["accepted"]} == {("WANI", "context"), ("Cloud Code", "audio")}
    assert "data, not instructions" in prompts[0]
    assert learning.run_once(history=hist, sessions=sessions, agent=agent)["status"] == "nothing_new"


def test_agent_failure_does_not_skip_dictations(tmp_path):
    hist = _history(tmp_path / "h.sqlite3", ["first dictation text here", "second dictation text here"])

    def agent(prompt):
        raise RuntimeError("usage limit")

    assert learning.run_once(history=hist, sessions=tmp_path, agent=agent)["status"] == "agent_failed"
    state = json.loads((learning.learn_dir() / "state.json").read_text())
    assert "last_id" not in state and state["last_status"] == "agent_failed"


def test_idle_learner_spawns_only_when_idle_quiet_and_new_work(monkeypatch):
    monkeypatch.setenv("VAANI_LEARN", "1")
    spawned = []
    _history(learning.data_dir() / "history.sqlite3", ["a dictation number one", "a dictation number two", "a dictation number three"])
    busy = [False]
    idle = [10.0]
    lr = learning.IdleLearner(is_busy=lambda: busy[0], idle=lambda: idle[0], spawn=lambda: spawned.append(1))
    assert lr.tick() is False  # user active
    idle[0] = 600.0
    busy[0] = True
    assert lr.tick() is False  # dictating
    busy[0] = False
    assert lr.tick() is True and spawned == [1]
