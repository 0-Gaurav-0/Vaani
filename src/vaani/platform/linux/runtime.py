"""Assemble and run the Linux/X11 PlatformBundle."""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading

from ...audio import AudioRecorderImpl, reap_orphan_parec
from ...codex import CodexRunner, ResultWindow
from ...config import Settings, sweep_audio_directory
from ...controller import Controller
from ...session_archive import recover_recordings
from ...delivery import ClipboardDelivery
from ...groq import GroqClient
from ...history import HistoryStore
from ...hotkeys import MiddleButtonHotkeyManager, XTestMediaKeySender
from ...observability import configure_logging
from ...secrets import SecretServiceKeyStore, effective_key
from ...gemini_stt import gemini_stt_enabled
from ...x11 import X11Probe
from ..protocol import PlatformBundle, PlatformId
from .apps import LinuxAppLauncher
from .browser import LinuxBrowserLauncher
from .feedback import LinuxFeedback
from ...jev import JevClient, jev_enabled, jev_first, jev_groq_fallback


ANNOUNCE_FLAG = "vaani-announce"


def announce_ready(logger, runtime_dir: str | None = None) -> bool:
    """Show "Vaani is on" once when the app launcher asked for it."""
    flag = os.path.join(runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/tmp", ANNOUNCE_FLAG)
    try:
        os.unlink(flag)
    except OSError:
        return False
    try:
        subprocess.Popen(
            # No desktop-entry hint: with it, GNOME 46 drops the banner.
            ["notify-send", "-a", "Vaani", "-i", "vaani", "-t", "3000", "-h", "int:transient:1",
             "Vaani is on", "Hold the middle button to dictate."],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as exc:
        logger.warning("event=announce_failed detail=%s", type(exc).__name__)
        return False
    logger.info("event=announced_ready")
    return True


def _build_jev(logger):
    """Jev brain on OpenRouter when OPENROUTER_API_KEY is set (else None)."""
    if not jev_enabled():
        logger.info("event=jev_disabled")
        return None
    client = JevClient()
    logger.info("event=jev_enabled models=%s first=%s", ",".join(client.models), jev_first())
    return client


def _reap_orphan_indicators() -> None:
    """Kill pills left by a previous crash/restart; visual-only, safe to kill."""
    patterns = (
        # python or the reexec'd /usr/bin/python3 (persistent pill).
        r"python3? -m vaani\.platform\.linux\.indicator_app",
        r"python -m vaani\.indicator",
    )
    for pattern in patterns:
        try:
            subprocess.run(
                ["pkill", "-f", pattern],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def _reap_orphan_mic() -> None:
    """Release the microphone if a prior Vaani crash left ``parec`` running."""
    try:
        killed = reap_orphan_parec()
        if killed:
            print(f"[vaani] released mic: reaped {killed} orphan recorder(s)", flush=True)
    except Exception:
        pass


def build_linux(settings: Settings | None = None) -> PlatformBundle:
    settings = settings or Settings.from_home()
    settings.prepare()
    os.environ.setdefault("VAANI_AMPLITUDE_PATH", str(settings.amplitude_path))
    os.environ.setdefault("VAANI_INDICATOR_CONTROL", str(settings.indicator_control_path))
    return PlatformBundle(
        id=PlatformId.LINUX,
        settings=settings,
        recorder=AudioRecorderImpl(
            settings.audio_dir, amplitude_path=settings.amplitude_path
        ),
        hotkeys=_NoopHotkeys(),
        target=_NoopTarget(),
        delivery=_NoopDelivery(),
        apps=LinuxAppLauncher(),
        browser=LinuxBrowserLauncher(),
        feedback=LinuxFeedback(
            amplitude_path=settings.amplitude_path,
            control_path=settings.indicator_control_path,
            log_dir=settings.log_dir,
        ),
        key_store=SecretServiceKeyStore(),
        run=lambda _controller: run_linux(settings),
    )


class _NoopHotkeys:
    def register(self) -> None:
        return None

    def unregister(self) -> None:
        return None


class _NoopTarget:
    def snapshot(self):
        return None

    def unchanged(self, before) -> bool:
        return False


class _NoopDelivery:
    def deliver(self, text: str, *, snapshot=None):
        raise RuntimeError("use platform.run() to construct live Linux delivery")


def _detect_display_backend(env: dict | None = None) -> str:
    """Pick the Linux backend: Wayland if the session is Wayland, else X11.

    ``WAYLAND_DISPLAY`` is the primary signal (set by the compositor for any
    Wayland session, GNOME/KDE/Sway alike); ``XDG_SESSION_TYPE=wayland`` is
    the fallback for the rare case a Wayland compositor doesn't set the
    former. Anything else (including XWayland-only setups, which still
    export ``DISPLAY``) defaults to the existing X11 backend.
    """
    env = env if env is not None else os.environ
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    if env.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return "wayland"
    return "x11"


def run_linux(settings: Settings) -> int:
    if _detect_display_backend() == "wayland":
        from .wayland.runtime import run_wayland

        return run_wayland(settings)
    return _run_x11(settings)


def _run_x11(settings: Settings) -> int:
    _reap_orphan_indicators()
    _reap_orphan_mic()
    # A crashed session's WAV would be swept below; keep it instead.
    recovered = recover_recordings(settings.audio_dir, settings.sessions_dir)
    sweep_audio_directory(settings.audio_dir)
    os.environ["VAANI_AMPLITUDE_PATH"] = str(settings.amplitude_path)
    os.environ["VAANI_INDICATOR_CONTROL"] = str(settings.indicator_control_path)
    logger = configure_logging(settings.log_dir, debug=settings.debug)
    for path in recovered:
        logger.info("event=session_recovered dir=%s", path.parent.name)
    try:
        from Xlib.display import Display

        display = Display()
    except Exception as exc:
        logger.error("startup failure category=shortcut detail=%s", type(exc).__name__)
        print(
            "[vaani] X11 display unavailable — no X server reachable. "
            f"detail={type(exc).__name__}",
            file=sys.stderr,
            flush=True,
        )
        return 2

    probe = X11Probe(display)
    delivery = ClipboardDelivery(target=probe)
    recorder = AudioRecorderImpl(
        settings.audio_dir, amplitude_path=settings.amplitude_path
    )
    history = HistoryStore(settings.history_db)
    feedback = LinuxFeedback(
        amplitude_path=settings.amplitude_path,
        control_path=settings.indicator_control_path,
        log_dir=settings.log_dir,
    )
    # Warm, hidden pill: first press shows instantly (no python+GTK spawn).
    try:
        feedback.prewarm()
    except Exception:
        pass
    groq = GroqClient()
    store = SecretServiceKeyStore()
    apps = LinuxAppLauncher()
    browser = LinuxBrowserLauncher()
    media_keys = XTestMediaKeySender()
    controller = Controller(
        recorder=recorder,
        groq=groq,
        delivery=delivery,
        history=history,
        feedback=feedback,
        key_provider=lambda: effective_key(store).value,
        amplitude_path=settings.amplitude_path,
        indicator_control_path=settings.indicator_control_path,
        session_archive_dir=settings.sessions_dir,
        browser_launcher=browser,
        app_launcher=apps,
        media_keys=media_keys,
        jev=_build_jev(logger),
        jev_first=jev_first(),
        jev_groq_fallback=jev_groq_fallback(),
        warm_web=True,
    )
    assistant = CodexRunner()

    def show_assistant_result(text: str) -> None:
        # Actions/results use the pill or browser itself — no notify-send spam.
        logger.info("event=assistant_result_ui skipped=notify chars=%s", len(text or ""))

    controller.codex = assistant
    controller.result_window = ResultWindow(show_assistant_result)

    def on_hotkey_press(mode: str) -> bool:
        # Hold-to-talk: press starts. Ignore repeats while already capturing.
        from ...types import AppState

        if controller.state is AppState.PROCESSING:
            logger.info("event=input_blocked reason=processing source=press")
            return False
        if controller.state is AppState.RECORDING:
            # Snap-started assistant has no middle-button gesture session, so a
            # TrackPoint click must complete capture on press (release won't).
            if getattr(controller, "_snap_armed_session", False):
                logger.info("event=snap_session_stop source=trackpoint")
                controller.stop()
            return False
        return bool(controller.trigger(mode))

    def on_handsfree(mode: str) -> bool:
        """Fn + TrackPoint click: recording stays open without holding."""
        from ...types import AppState

        if controller.state is not AppState.IDLE:
            logger.info("event=handsfree_blocked state=%s", controller.state.value)
            return False
        return bool(controller.trigger(mode, handsfree=True))

    def on_hotkey_release(_mode: str) -> None:
        from ...types import AppState

        if controller.state is AppState.PROCESSING:
            return
        # Release stops capture; pill switches to processing animation.
        controller.stop()

    def on_signal_toggle(_signum=None, _frame=None):
        # SIGUSR1 is stop-only. Late pill Stop must never ghost-start when idle.
        # Start dictation via middle-button hold (or file control), not this signal.
        from ...types import AppState

        if controller.state is AppState.RECORDING:
            controller.stop()
        else:
            logger.info(
                "event=signal_usr1_ignored state=%s reason=stop_only",
                getattr(controller.state, "name", controller.state),
            )

    def assistant_trigger(_signum=None, _frame=None):
        on_hotkey_press("assistant")

    def on_touchpad_middle() -> None:
        try:
            media_keys.play_pause()
            logger.info("event=media_play_pause source=touchpad_middle")
        except Exception as exc:
            logger.error(
                "event=media_play_pause_failed detail=%s", type(exc).__name__
            )

    from ...types import AppState as _AppState

    from ...meeting.control import MeetingControl
    from ...meeting.util import default_root as meeting_root

    from ...meeting.pill import MeetingPill

    def meeting_sound(cue: str) -> None:
        # Sound only: the dictation pill must not react to meeting events.
        threading.Thread(target=feedback._play_sound, args=(cue,), daemon=True).start()

    meeting = MeetingControl(
        meeting_root(),
        pill=MeetingPill(settings.cache_dir, settings.log_dir),
        sound=meeting_sound,
        logger=logger,
    )
    try:
        meeting.startup()
    except Exception as exc:
        logger.error("event=meeting_startup_failed detail=%s", type(exc).__name__)

    # Middle button owns hold-to-talk on ThinkPads; Ctrl+Space stays with the desktop.
    hotkeys = MiddleButtonHotkeyManager(
        on_hotkey_press,
        on_release=on_hotkey_release,
        on_cancel=controller.cancel,
        on_touchpad_middle=on_touchpad_middle,
        on_handsfree=on_handsfree,
        is_recording=lambda: controller.state is _AppState.RECORDING,
        # pactl/parec/notify-send take time; keep them off the X event thread.
        on_meeting=lambda taps: threading.Thread(
            target=meeting.shortcut, args=(taps,), daemon=True, name="vaani-meeting-key"
        ).start(),
        on_abort_quiet=controller.abort_quiet,
    )
    controller.hotkeys = hotkeys
    # Learn misheard names/terms from recent dictations while the user is idle.
    try:
        from ...learning import IdleLearner

        IdleLearner(is_busy=lambda: controller.state is not _AppState.IDLE, logger=logger).start()
    except Exception as exc:
        logger.warning("event=learn_start_failed detail=%s", type(exc).__name__)
    snap_listener = None
    try:
        log_path = settings.log_dir / "vaani.log"
        session_type = os.environ.get("XDG_SESSION_TYPE", "unknown")
        print(f"[vaani] log file: {log_path}", flush=True)
        print(
            f"[vaani] debug={'on' if settings.debug else 'off'} (use --debug)",
            flush=True,
        )
        print(
            f"[vaani] session={session_type} (middle-button hold-to-talk; X11 used for paste)",
            flush=True,
        )
        logger.info(
            "event=startup_linux log=%s debug=%s session=%s backend=middle-button stt=%s",
            log_path,
            settings.debug,
            session_type,
            "local" if controller.local_stt is not None else ("gemini" if gemini_stt_enabled() else "groq"),
        )
        hotkeys.register()
        snap_on = False
        wake_on = False
        try:
            from ...snap_listener import snap_assistant_enabled
            from ...wake_listener import WakeListener, wake_assistant_enabled
            from ...types import AppState

            snap_on = snap_assistant_enabled()
            wake_on = wake_assistant_enabled()
            if snap_on or wake_on:

                def _wake_transcribe(path):
                    key = effective_key(store).value
                    if not key:
                        return ""
                    # English only + background flag: Hindi fallback doubled
                    # Groq spend and competed with dictation for free-tier quota.
                    result = groq.transcribe(
                        path,
                        key,
                        delete_audio=False,
                        language="en",
                        prompt=None,
                        background=True,
                    )
                    from ...wake_phrase import normalize_wake_transcript

                    return normalize_wake_transcript(
                        getattr(result, "text", "") or ""
                    )

                snap_listener = WakeListener(
                    on_snap=controller.snap_assistant_toggle if snap_on else None,
                    on_wake=controller.handle_wake_phrase if wake_on else None,
                    transcribe=_wake_transcribe if wake_on else None,
                    should_listen=lambda: controller.state is AppState.IDLE
                    and not controller._shutdown,
                    snap_enabled=snap_on,
                    wake_enabled=wake_on,
                )
                snap_listener.start()
        except Exception as exc:
            logger.warning(
                "event=wake_listener_unavailable detail=%s", type(exc).__name__
            )
            snap_listener = None
            snap_on = False
            wake_on = False
        # First dictation after login paid ~2.7 s importing numpy/soundfile
        # (trim + FLAC) under memory pressure; load them while idle instead.
        def _preload_audio_libs() -> None:
            try:
                import numpy  # noqa: F401
                import soundfile  # noqa: F401
            except Exception:
                pass

        import threading

        threading.Thread(target=_preload_audio_libs, name="vaani-preload", daemon=True).start()
        extras = []
        if snap_listener is not None:
            if snap_on:
                extras.append("double clap/snap toggles assistant")
            if wake_on:
                extras.append("say “hey Vaani” to start assistant")
        logger.info(
            "startup complete; hold ThinkPad middle button to dictate (release to stop); "
            "double-press+hold for assistant; Esc twice cancels while pill is up; "
            "agent handoffs dismiss the pill when Hermes accepts the task"
            + (("; " + "; ".join(extras)) if extras else "")
        )
        announce_ready(logger)
        print(
            "Vaani hotkeys ready (ThinkPad middle button):\n"
            "  Hold middle button              → smart dictation\n"
            "  Double-press + hold middle      → assistant\n"
            "  Esc                             → cancel while pill is up\n"
            "  Fn, then click middle           → hands-free dictation (Fn+click again stops)\n"
            "  Fn, then double-click middle    → hands-free assistant\n"
            + (
                "  Finger snap near mic            → toggle assistant recording\n"
                if snap_listener is not None and snap_on
                else ""
            )
            + (
                "  Say “hey Vaani …”               → assistant (fuzzy name OK)\n"
                if snap_listener is not None and wake_on
                else ""
            )
            + "Release to stop — pill stays up while transcribing.\n"
            "Agent handoffs: pill dismisses when Hermes accepts; desktop notify on\n"
            "  start/done (click opens Hermes). Cancel running agents in Hermes.\n"
            "Ctrl+Space is left for the desktop / IME.\n"
            "Assistant: say “open …” / “play … on YouTube” for fast actions;\n"
            "  say “ask Vaani …” / “say hi to the agent” to pass straight to Hermes;\n"
            "  say “run the <skill> skill …” for Agent Skills (lazy MCP).",
            flush=True,
        )
        signal.signal(signal.SIGINT, lambda *_: controller.shutdown())
        signal.signal(signal.SIGTERM, lambda *_: controller.shutdown())
        signal.signal(signal.SIGUSR1, on_signal_toggle)
        signal.signal(signal.SIGUSR2, lambda *_: controller.cancel())
        assistant_signal = getattr(
            signal, "SIGUSR3", getattr(signal, "SIGRTMIN", signal.SIGUSR1 + 2)
        )
        signal.signal(assistant_signal, assistant_trigger)
        while not controller._shutdown:
            # Keep the X11 connection drained for clipboard/focus helpers.
            readable, _, _ = select.select([display.fileno()], [], [], 0.2)
            if readable or display.pending_events():
                while display.pending_events():
                    display.next_event()
    except KeyboardInterrupt:
        controller.shutdown()
    except Exception as exc:
        logger.error("runtime failure category=shortcut detail=%s", type(exc).__name__)
        print(
            f"[vaani] runtime failure: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        controller.shutdown()
        return 1
    finally:
        try:
            if snap_listener is not None:
                snap_listener.stop()
        except Exception:
            pass
        try:
            hotkeys.unregister()
        except Exception:
            pass
        try:
            meeting.shutdown()  # hides the pill; a recording meeting keeps going
        except Exception:
            pass
        try:
            recorder.cleanup()
        except Exception:
            pass
        try:
            _reap_orphan_mic()
        except Exception:
            pass
        try:
            feedback.shutdown()
        except Exception:
            pass
        try:
            display.close()
        except Exception:
            pass
        logger.info("event=shutdown_linux")
    return 0
