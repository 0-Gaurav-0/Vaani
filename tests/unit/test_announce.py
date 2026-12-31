import logging

from vaani.platform.linux import runtime


def test_announce_only_when_the_launcher_asked(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda args, **_: calls.append(args))
    logger = logging.getLogger("test")
    assert runtime.announce_ready(logger, str(tmp_path)) is False
    (tmp_path / runtime.ANNOUNCE_FLAG).touch()
    assert runtime.announce_ready(logger, str(tmp_path)) is True
    assert not (tmp_path / runtime.ANNOUNCE_FLAG).exists()
    assert "Vaani is on" in calls[0]
    assert runtime.announce_ready(logger, str(tmp_path)) is False
