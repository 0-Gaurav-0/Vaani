from types import SimpleNamespace

from vaani.apps import AppTarget, launch_app, resolve_app


def test_resolves_desktop_app_aliases():
    assert resolve_app("Open Claude").name == "Claude"
    assert resolve_app("Launch the Terminal").name == "Terminal"
    assert resolve_app("Start Text Editor").name == "Text Editor"
    assert resolve_app("Open VS Code").name == "Visual Studio Code"
    assert resolve_app("Open vscode").name == "Visual Studio Code"
    assert resolve_app("Open code").name == "Visual Studio Code"
    assert resolve_app("Show Files").name == "Files"
    assert resolve_app("Cursor kholo").name == "Cursor"
    assert resolve_app("Chrome dikhao").name == "Chrome"
    assert resolve_app("Can you open Slack").name == "Slack"


def test_resolve_app_name_without_verb():
    from vaani.apps import resolve_app_name
    from pathlib import Path

    assert resolve_app_name("cursor").name == "Cursor"
    assert resolve_app_name("vs code").name == "Visual Studio Code"
    assert resolve_app_name("spotify").name == "Spotify"


def test_vaani_project_phrases_go_to_project_finder_not_app_catalog():
    from pathlib import Path
    from vaani.projects import parse_editor_request, project_index

    assert resolve_app("open Vaani project") is None
    for phrase in ("open Vaani project", "initiate project Vani", "resume vani session"):
        req = parse_editor_request(phrase)
        assert req is not None and req.editor is None
        match = project_index().find(req.project)
        assert match is not None and match.path == Path.home() / "Vaani"


def test_resolves_installed_work_and_system_apps():
    expected = {
        "Open Calendar": "Calendar",
        "Open System Monitor": "System Monitor",
        "Open DBeaver": "DBeaver",
        "Open MongoDB Compass": "MongoDB Compass",
        "Open LibreOffice Writer": "LibreOffice Writer",
        "Open Cursor": "Cursor",
        "Open Antigravity": "Antigravity",
        "Open Thunderbird": "Thunderbird",
        "Open Remmina": "Remmina",
    }
    assert {command: resolve_app(command).name for command in expected} == expected


def test_requires_action_and_leaves_web_commands_to_site_router():
    assert resolve_app("I use Claude") is None
    assert resolve_app("Open Claude website") is None
    assert resolve_app("Open Claude in Brave") is None


def test_launch_uses_first_installed_executable_without_shell(monkeypatch):
    seen = []
    monkeypatch.setattr("vaani.apps.shutil.which", lambda name: "/usr/bin/gedit" if name == "gedit" else None)
    monkeypatch.setattr(
        "vaani.apps.subprocess.Popen",
        lambda args, **kwargs: seen.append((args, kwargs)) or SimpleNamespace(),
    )

    result = launch_app(AppTarget("Text Editor", ("gnome-text-editor", "gedit")))

    assert result == "Opened Text Editor."
    assert seen[0][0] == ["/usr/bin/gedit"]
    assert "shell" not in seen[0][1]


def test_missing_application_returns_visible_error(monkeypatch):
    monkeypatch.setattr("vaani.apps.shutil.which", lambda name: None)
    assert launch_app(AppTarget("Example", ("missing",))).startswith("Unable to open Example")


def test_vaani_own_launcher_is_not_an_app_the_assistant_opens(tmp_path, monkeypatch):
    from vaani import xdg_apps

    (tmp_path / "vaani.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Vaani\nExec=vaani-launch\n", encoding="utf-8"
    )
    monkeypatch.setattr(xdg_apps, "_desktop_dirs", lambda: (tmp_path,))
    xdg_apps.clear_desktop_cache()
    try:
        assert xdg_apps.resolve_desktop_app("vaani") is None
    finally:
        xdg_apps.clear_desktop_cache()
