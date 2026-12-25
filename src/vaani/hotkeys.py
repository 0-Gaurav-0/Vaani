"""Exact X11 passive grabs for Vaani's two recording chords."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable
import re, select, subprocess, threading, time

try:
    from Xlib import X, XK, error
except Exception:  # pragma: no cover
    X = XK = error = None

SMART = "smart"
LITERAL = "literal"
ASSISTANT = "assistant"

# Esc is read globally, so a single Esc meant for another app (stopping an
# agent, dismissing a screenshot tool) used to cancel the dictation and delete
# its audio. Cancel now needs two presses within this window.
ESC_DOUBLE_S = 0.6


def esc_double_window_s() -> float:
    import os

    try:
        return max(0.0, float(os.environ.get("VAANI_ESC_DOUBLE_S", ESC_DOUBLE_S)))
    except ValueError:
        return ESC_DOUBLE_S


class EscapeGate:
    """Turn Esc presses into a cancel only on a quick double press.

    ``VAANI_ESC_DOUBLE_S=0`` restores single-press cancel.
    """

    def __init__(self, window_s: float | None = None, clock: Callable[[], float] | None = None):
        self.window_s = esc_double_window_s() if window_s is None else window_s
        self._clock = clock or time.monotonic
        self._armed_at: float | None = None

    def press(self) -> bool:
        """Register one Esc press (key-down edge); True means cancel now."""
        if self.window_s <= 0:
            return True
        now = self._clock()
        if self._armed_at is not None and now - self._armed_at <= self.window_s:
            self._armed_at = None
            return True
        self._armed_at = now
        return False

    def reset(self) -> None:
        self._armed_at = None

@dataclass(frozen=True)
class HotkeyRegistration:
    mode: str
    keycode: int
    modifiers: int

class HotkeyManager:
    def __init__(self, on_trigger: Callable[[str], None], display: Any | None = None,
                 on_release: Callable[[str], None] | None = None):
        self.on_trigger, self.on_release, self.display = on_trigger, on_release, display
        self.root = display.screen().root if display is not None else None
        self._registrations: list[HotkeyRegistration] = []
        self._down = False
        self._held_mode: str | None = None
        self._keycode = None
        self._autorepeat_disabled = False

    @staticmethod
    def _variants(mods: int) -> tuple[int, ...]:
        lock = X.LockMask if X else 2
        num = X.Mod2Mask if X else 16
        return tuple(mods | l | n for l in (0, lock) for n in (0, num))

    def _set_space_autorepeat(self, enabled: bool) -> None:
        """Per-key autorepeat off while grabs are live (python-xlib has no XKB module)."""
        if self.display is None or self._keycode is None or X is None:
            return
        mode = X.AutoRepeatModeOn if enabled else X.AutoRepeatModeOff
        try:
            self.display.change_keyboard_control(key=self._keycode, auto_repeat_mode=mode)
            self.display.sync()
            self._autorepeat_disabled = not enabled
        except Exception:
            pass

    def register(self) -> None:
        if self.display is None: raise RuntimeError("X11 display unavailable")
        self._keycode = self.display.keysym_to_keycode(XK.string_to_keysym("space"))
        # VibeTyper-style toggle: Ctrl+Space starts/stops recording.
        specs = [(SMART, X.ControlMask), (LITERAL, X.ControlMask | X.ShiftMask),
                 (ASSISTANT, X.ControlMask | X.Mod1Mask)]
        made: list[HotkeyRegistration] = []
        try:
            for mode, mods in specs:
                for variant in self._variants(mods):
                    self.root.grab_key(self._keycode, variant, True, X.GrabModeAsync, X.GrabModeAsync)
                    made.append(HotkeyRegistration(mode, self._keycode, variant))
            self.display.sync()
            # Prevent X from synthesizing Release+Press pairs while Space is held.
            # The peek heuristic alone is unreliable on some compositors (timestamps
            # differ / other events interleave), which thrashes hold-to-talk.
            self._set_space_autorepeat(False)
        except Exception as exc:
            for r in made:
                try: self.root.ungrab_key(r.keycode, r.modifiers)
                except Exception: pass
            self._registrations.clear()
            raise RuntimeError("shortcut registration failed (possibly already in use)") from exc
        self._registrations = made

    def unregister(self) -> None:
        for r in self._registrations:
            try: self.root.ungrab_key(r.keycode, r.modifiers)
            except Exception: pass
        if self._autorepeat_disabled:
            self._set_space_autorepeat(True)
        if self.display is not None:
            try: self.display.sync()
            except Exception: pass
        self._registrations.clear()
        self._down = False
        self._held_mode = None

    def _key_is_down(self, keycode: int) -> bool:
        """Read the server keymap bit for ``keycode`` (XQueryKeymap)."""
        if self.display is None:
            return False
        try:
            keymap = self.display.query_keymap()
            return bool(keymap[keycode // 8] & (1 << (keycode % 8)))
        except Exception:
            return False

    def poll_release(self) -> None:
        """Stop hold-to-talk when Space is physically up (backup for missed KeyRelease).

        Passive XGrabKey on some compositors delivers KeyPress reliably but drops or
        delays KeyRelease. The main loop calls this on a short timeout so release
        still stops recording without needing the pill's Stop button.
        """
        if not self._down or self._keycode is None:
            return
        if not self._key_is_down(self._keycode):
            self._fire_release()

    def _fire_release(self) -> None:
        if not self._down:
            return
        self._down = False
        mode = self._held_mode
        self._held_mode = None
        if self.on_release and mode is not None:
            self.on_release(mode)

    def _is_autorepeat(self, release_event: Any) -> bool:
        """Peek for a synthetic KeyPress that follows a held-key auto-repeat Release.

        Skipped when per-key autorepeat is already disabled. Defense in depth
        otherwise: any same-keycode KeyPress within the peek window counts.
        """
        if self._autorepeat_disabled or self.display is None:
            return False
        try:
            if not self.display.pending_events():
                fd = self.display.fileno()
                ready, _, _ = select.select([fd], [], [], 0.03)
                if not ready or not self.display.pending_events():
                    return False
            nxt = self.display.next_event()
        except Exception:
            return False
        if nxt.type == getattr(X, "KeyPress", 2) and nxt.detail == release_event.detail:
            return True
        # Not a repeat pair; this buffered event still needs handling.
        self.handle_event(nxt)
        return False

    def handle_event(self, event: Any) -> bool:
        if event.type == getattr(X, "KeyRelease", 3):
            if event.detail == self._keycode and self._down:
                if self._is_autorepeat(event):
                    return False
                self._fire_release()
            return False
        if event.type != getattr(X, "KeyPress", 2) or event.detail != self._keycode:
            return False
        if self._down: return False
        self._down = True
        state = int(getattr(event, "state", 0))
        clean = state & ~(X.LockMask | X.Mod2Mask)
        mode = None
        if clean == X.ControlMask: mode = SMART
        elif clean == (X.ControlMask | X.ShiftMask): mode = LITERAL
        elif clean == (X.ControlMask | X.Mod1Mask): mode = ASSISTANT
        if mode:
            self._held_mode = mode
            self.on_trigger(mode)
            return True
        self._down = False
        return False

    # Names convenient for event-loop adapters.
    handle = handle_event
    start = register
    stop = unregister

def open_hotkeys(callback: Callable[[str], None]) -> HotkeyManager:
    from Xlib.display import Display
    manager = HotkeyManager(callback, Display()); manager.register(); return manager

HotkeyRegistrar = HotkeyManager


class XInputHotkeyManager:
    """Hold-to-talk via ``xinput query-state`` (no XGrabKey, no GNOME shortcut).

    Polls the physical keyboard device so Ctrl+Space works even when passive
    grabs are unreliable or stolen by the desktop keybinding daemon.
    """
    def __init__(self, on_trigger: Callable[[str], None], on_release: Callable[[str], None] | None = None,
                 on_cancel: Callable[[], None] | None = None):
        self.on_trigger, self.on_release, self.on_cancel = on_trigger, on_release, on_cancel
        self._proc = None; self._thread = None; self._stop = threading.Event()
        self._down: set[int] = set(); self._triggered = False
        self._held_mode: str | None = None
        self._session_active = False
        # Defaults match a typical PC AT keyboard; refined at register() time.
        self.ctrl_keys = {37, 105}   # Control_L / Control_R
        self.shift_keys = {50, 62}   # Shift_L / Shift_R
        self.alt_keys = {64, 108}    # Alt_L / Alt_R
        self.super_keys = {133, 134} # Super_L / Super_R
        self.space, self.escape = 65, 9
        self._escape_seen = False
        self._escape_gate = EscapeGate()

    def _resolve_keycodes(self) -> None:
        try:
            from Xlib import display, XK
            dpy = display.Display()
            def kc(name: str) -> int | None:
                try:
                    code = dpy.keysym_to_keycode(XK.string_to_keysym(name))
                    return int(code) if code else None
                except Exception:
                    return None
            ctrls = {c for c in (kc("Control_L"), kc("Control_R")) if c}
            shifts = {c for c in (kc("Shift_L"), kc("Shift_R")) if c}
            alts = {c for c in (kc("Alt_L"), kc("Alt_R"), kc("Meta_L"), kc("Meta_R")) if c}
            supers = {c for c in (kc("Super_L"), kc("Super_R")) if c}
            space = kc("space")
            escape = kc("Escape")
            if ctrls: self.ctrl_keys = ctrls
            if shifts: self.shift_keys = shifts
            if alts: self.alt_keys = alts
            if supers: self.super_keys = supers
            if space: self.space = space
            if escape: self.escape = escape
            # Keep legacy attrs used by older tests / callers.
            self.ctrl = next(iter(self.ctrl_keys))
            self.shift = next(iter(self.shift_keys))
            self.super = next(iter(self.super_keys)) if self.super_keys else 133
            dpy.close()
        except Exception:
            self.ctrl = 37
            self.shift = 50
            self.super = 133

    def register(self) -> None:
        self._resolve_keycodes()
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    start = register

    def _chord_mode(self, down: set[int]) -> str | None:
        space = self.space in down
        ctrl = bool(down & self.ctrl_keys)
        shift = bool(down & self.shift_keys)
        alt = bool(down & self.alt_keys)
        super_ = bool(down & self.super_keys)
        if not (space and ctrl):
            return None
        # Ctrl+Super+Space kept as an assistant alias (historical).
        if (alt or super_) and not shift:
            return ASSISTANT
        if shift and not alt:
            return LITERAL
        if not shift and not alt:
            return SMART
        return None

    def _poll(self) -> None:
        try:
            device = subprocess.check_output(
                ["xinput", "list", "--id-only", "AT Translated Set 2 keyboard"],
                text=True,
            ).strip()
        except Exception:
            device = "11"
        while not self._stop.is_set():
            try:
                out = subprocess.check_output(
                    ["xinput", "query-state", device],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
                down = {
                    int(c)
                    for c, state in re.findall(r"key\[(\d+)\]=(up|down)", out)
                    if state == "down"
                }
                if self.escape in down and not self._escape_seen:
                    self._escape_seen = True
                    if self.on_cancel and self._escape_gate.press():
                        self.on_cancel()
                elif self.escape not in down:
                    self._escape_seen = False
                mode = self._chord_mode(down)
                if mode and not self._triggered:
                    self._held_mode = mode
                    self._triggered = True
                    started = False
                    try:
                        started = bool(self.on_trigger(mode))
                    except Exception:
                        started = False
                    self._session_active = started
                elif not mode and self._triggered:
                    was_active = getattr(self, "_session_active", True)
                    held = self._held_mode or SMART
                    self._triggered = False
                    self._session_active = False
                    self._held_mode = None
                    if was_active and self.on_release:
                        self.on_release(held)
            except Exception:
                pass
            self._stop.wait(0.06)

    def _read(self) -> None:
        detail = None
        while self._proc and self._proc.stdout and not self._stop.is_set():
            line = self._proc.stdout.readline()
            if not line: break
            m = re.search(r"EVENT type (2|3) ", line)
            if m: detail = int(m.group(1)); continue
            m = re.search(r"detail:\s*(\d+)", line)
            if not m or detail is None: continue
            kind, code = detail, int(m.group(1)); detail = None
            if kind == 2:
                self._down.add(code)
                if code == self.space and self.ctrl in self._down and self.super in self._down and not self._triggered:
                    self._triggered = True
                    self.on_trigger(ASSISTANT)
            else:
                self._down.discard(code)
                if code == self.space and self._triggered:
                    self._triggered = False
                    if self.on_release: self.on_release("smart")

    def unregister(self) -> None:
        self._stop.set()
        if self._proc:
            self._proc.terminate()
            try: self._proc.wait(timeout=1)
            except subprocess.TimeoutExpired: self._proc.kill()
        self._proc = None; self._thread = None; self._down.clear()
        self._triggered = False
        self._held_mode = None
        self._session_active = False

    stop = unregister


class MiddleButtonGesture:
    """Single-hold → smart; short-click then press-hold → assistant; short click alone → no-op."""

    def __init__(
        self,
        *,
        hold_ms: float = 150.0,
        double_ms: float = 500.0,
        clock: Callable[[], float] | None = None,
    ):
        import time as _time

        self.hold_ms = hold_ms
        self.double_ms = double_ms
        self._clock = clock or _time.monotonic
        self.reset()

    def reset(self) -> None:
        self.down = False
        self.down_at = 0.0
        self.armed_until = -1.0
        self.mode: str | None = None
        self.active = False

    def on_down(self) -> str | None:
        """Return mode to start immediately, if any."""
        now = self._clock()
        self.down = True
        self.down_at = now
        if self.armed_until >= 0.0 and now <= self.armed_until:
            self.armed_until = -1.0
            self.mode = ASSISTANT
            self.active = True
            return ASSISTANT
        return None

    def on_up(self) -> bool:
        """Return True when an active session should stop."""
        now = self._clock()
        was_active = self.active
        held_ms = (now - self.down_at) * 1000.0 if self.down else 0.0
        self.down = False
        if was_active:
            self.active = False
            self.mode = None
            self.armed_until = -1.0
            return True
        if held_ms < self.hold_ms:
            self.armed_until = now + (self.double_ms / 1000.0)
        else:
            self.armed_until = -1.0
        return False

    def tick(self) -> str | None:
        """While held, promote a pending single press into smart after hold_ms."""
        if self.active or not self.down:
            return None
        now = self._clock()
        if (now - self.down_at) * 1000.0 >= self.hold_ms:
            self.mode = SMART
            self.active = True
            self.armed_until = -1.0
            return SMART
        return None


class XTestMediaKeySender:
    """Send global XF86 media keys through XTEST (play/pause, next, seek, …)."""

    def __init__(
        self,
        display: Any | None = None,
        fake_input: Callable[[Any, int, int], None] | None = None,
    ):
        self.display = display
        self.fake_input = fake_input

    def play_pause(self) -> None:
        self._tap_xf86("XK_XF86_AudioPlay")

    def pause(self) -> None:
        self._tap_xf86("XK_XF86_AudioPause")

    def stop(self) -> None:
        self._tap_xf86("XK_XF86_AudioStop")

    def next_track(self) -> None:
        self._tap_xf86("XK_XF86_AudioNext")

    def previous_track(self) -> None:
        self._tap_xf86("XK_XF86_AudioPrev")

    def seek_forward(self) -> None:
        self._tap_xf86("XK_XF86_AudioForward")

    def seek_backward(self) -> None:
        self._tap_xf86("XK_XF86_AudioRewind")

    def _tap_xf86(self, attr: str, *, times: int = 1) -> None:
        from Xlib.keysymdef import xf86

        keysym = getattr(xf86, attr, None)
        if not keysym:
            raise RuntimeError(f"{attr} is unavailable")
        owns_display = self.display is None
        if owns_display:
            from Xlib.display import Display

            dpy = Display()
        else:
            dpy = self.display
        fake_input = self.fake_input
        if fake_input is None:
            from Xlib.ext import xtest

            fake_input = xtest.fake_input
        try:
            keycode = int(dpy.keysym_to_keycode(keysym) or 0)
            if not keycode:
                raise RuntimeError(f"{attr} is not mapped in the X11 keymap")
            for _ in range(max(1, int(times))):
                try:
                    fake_input(dpy, X.KeyPress, keycode)
                finally:
                    fake_input(dpy, X.KeyRelease, keycode)
        finally:
            try:
                dpy.sync()
            finally:
                if owns_display:
                    dpy.close()


# Hands-free latch: tap Fn, then click the TrackPoint middle button.
# ThinkPads report Fn pressed alone as KEY_WAKEUP → X keycode 151 (XF86WakeUp).
LATCH_KEYSYM_DEFAULT = "XF86WakeUp"
LATCH_ARM_S = 1.5  # Fn tap → click must follow within this window
LATCH_DOUBLE_S = 0.4  # second click within this → assistant instead of dictation
MEETING_TAP_S = 0.5  # TrackPoint + R taps closer than this count together (R R = stop)
GENERIC_EVENT_CODE = 35  # X11 GenericEvent (carries XInput2 events)
XI_RAW_KEY_PRESS = 13
XI_HIERARCHY_CHANGED = 11
# Seconds after a device change to look the TrackPoint up again. The second
# look covers a slow re-add or a scroll setting applied late by the desktop.
DEVICE_RECHECK_S = (0.5, 3.0)


def resolve_latch_keycode(dpy: Any) -> int | None:
    """X keycode for the hands-free latch key (default Fn → XF86WakeUp).

    ``VAANI_LATCH_KEYCODE`` (int) wins; ``VAANI_LATCH_KEYSYM`` picks a keysym;
    ``off`` disables. python-xlib only knows XF86 names after loading the
    ``xf86`` group, and spells them ``XF86_WakeUp``.
    """
    import os as _os

    raw_code = _os.environ.get("VAANI_LATCH_KEYCODE", "").strip()
    if raw_code:
        try:
            return int(raw_code) or None
        except ValueError:
            pass
    name = _os.environ.get("VAANI_LATCH_KEYSYM", LATCH_KEYSYM_DEFAULT).strip()
    if not name or name.lower() in {"0", "off", "none"}:
        return None
    try:
        XK.load_keysym_group("xf86")
    except Exception:
        pass
    for candidate in (name, name.replace("XF86", "XF86_", 1) if "XF86_" not in name else name):
        keysym = XK.string_to_keysym(candidate)
        if keysym:
            code = dpy.keysym_to_keycode(keysym)
            if code:
                return int(code)
    return None


class MiddleButtonHotkeyManager:
    """ThinkPad middle-button hold-to-talk (owns button 2 while Vaani runs).

    Hands-free: Fn + click → dictation, Fn + double-click → assistant; the
    session stays open without holding until Fn + click again (or pill ✓ / Esc).
    """

    TRACKPOINT_NAMES = (
        "Elan TrackPoint",
        "TPPS/2 Elan TrackPoint",
        "TPPS/2 IBM TrackPoint",
        "ThinkPad TrackPoint",
    )

    def __init__(
        self,
        on_trigger: Callable[[str], None],
        on_release: Callable[[str], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        on_touchpad_middle: Callable[[], None] | None = None,
        *,
        hold_ms: float = 150.0,
        double_ms: float = 500.0,
        on_handsfree: Callable[[str], bool] | None = None,
        is_recording: Callable[[], bool] | None = None,
        clock: Callable[[], float] | None = None,
        on_meeting: Callable[[int], None] | None = None,
        on_abort_quiet: Callable[[], None] | None = None,
    ):
        self.on_trigger = on_trigger
        self.on_release = on_release
        self.on_cancel = on_cancel
        self.on_touchpad_middle = on_touchpad_middle
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._gesture = MiddleButtonGesture(hold_ms=hold_ms, double_ms=double_ms)
        self._pointer_id: str | None = None
        self._keyboard_id: str | None = None
        self._saved_scroll_button: str | None = None
        self._escape = 9
        self._escape_seen = False
        self._escape_gate = EscapeGate(clock=clock)
        self._session_active = False
        self._held_mode: str | None = None
        self._ignore_until_up = False
        self._button_source: str | None = None
        # Hands-free latch state.
        self.on_handsfree = on_handsfree
        self.is_recording = is_recording
        self._clock = clock or time.monotonic
        self._latch_keycode: int | None = None
        self._fn_armed_until = -1.0
        self._latched: str | None = None
        self._latch_clicks = 0
        self._latch_first_at = 0.0
        self._swallow_release = False
        # Meeting shortcut: R tapped while the TrackPoint middle button is held.
        self.on_meeting = on_meeting
        self.on_abort_quiet = on_abort_quiet
        self._r_keycode: int | None = None
        self._r_grabbed = False
        self._r_down = False
        self._r_taps = 0
        self._r_last = 0.0
        self._meeting_hold = False
        self._dpy: Any = None
        self._root: Any = None
        self._device_checks: list[float] = []

    def _xinput(self, *args: str) -> str:
        return subprocess.check_output(["xinput", *args], text=True, stderr=subprocess.DEVNULL)

    def _resolve_devices(self) -> None:
        try:
            listing = self._xinput("list")
        except Exception:
            listing = ""
        pointer = None
        for name in self.TRACKPOINT_NAMES:
            if name in listing:
                try:
                    pointer = self._xinput("list", "--id-only", name).strip().splitlines()[0]
                    break
                except Exception:
                    continue
        # Do not fall back to an arbitrary pointer: that could resolve the
        # touchpad and turn its synthetic middle clicks into Vaani triggers.
        self._pointer_id = pointer
        try:
            self._keyboard_id = self._xinput(
                "list", "--id-only", "AT Translated Set 2 keyboard"
            ).strip().splitlines()[0]
        except Exception:
            self._keyboard_id = "11"
        try:
            from Xlib import display, XK

            dpy = display.Display()
            code = dpy.keysym_to_keycode(XK.string_to_keysym("Escape"))
            if code:
                self._escape = int(code)
            import os as _os

            self._latch_keycode = resolve_latch_keycode(dpy)
            r_code = dpy.keysym_to_keycode(XK.string_to_keysym("r"))
            self._r_keycode = int(r_code) if r_code else None
            dpy.close()
        except Exception:
            self._escape = 9

    def _trackpoint_middle_state(self) -> bool | None:
        """Return button-2 state for the resolved TrackPoint, or None if unknown."""
        if not self._pointer_id:
            return None
        try:
            state = self._xinput("query-state", self._pointer_id)
        except Exception:
            return None
        match = re.search(r"button\[2\]=(down|up)", state)
        if match is None:
            return None
        return match.group(1) == "down"

    def _trackpoint_middle_state_for_press(self) -> bool | None:
        """Classify a button-2 press; prefer TrackPoint when xinput lags the X event.

        A TrackPoint click can deliver X ButtonPress a few ms before
        ``xinput query-state`` shows button[2]=down. Treating that race as a
        touchpad middle-click fires play/pause instead of dictation.
        """
        state = self._trackpoint_middle_state()
        if state is True:
            return True
        if state is None:
            return None
        for _ in range(3):
            time.sleep(0.008)
            again = self._trackpoint_middle_state()
            if again is True:
                return True
            if again is None:
                continue
        return False

    def _media_topology_is_verified(self) -> bool:
        try:
            listing = self._xinput("list")
        except Exception:
            return False
        names = re.findall(
            r"↳\s*(.*?)\s+id=\d+\s+\[slave\s+pointer",
            listing,
        )
        physical = [name.strip() for name in names if "XTEST" not in name]
        touchpads = [name for name in physical if name == "Elan Touchpad"]
        trackpoints = [name for name in physical if name in self.TRACKPOINT_NAMES]
        return (
            len(physical) == 2
            and len(touchpads) == 1
            and len(trackpoints) == 1
        )

    def _disable_button_scroll(self) -> None:
        pid = self._pointer_id
        if not pid:
            return
        try:
            props = self._xinput("list-props", pid)
            m = re.search(r"libinput Button Scrolling Button[^:]*:\s*(\d+)", props)
            # Already 0 means we did it earlier: keep the saved original value.
            if m and m.group(1) != "0":
                self._saved_scroll_button = m.group(1)
                subprocess.run(
                    ["xinput", "set-prop", pid, "libinput Button Scrolling Button", "0"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            pass

    def on_devices_changed(self) -> None:
        """An input device came or went; look the TrackPoint up again shortly."""
        now = self._clock()
        self._device_checks = [now + delay for delay in DEVICE_RECHECK_S]

    def device_tick(self) -> None:
        """Follow the TrackPoint when a driver reload or replug recreates it.

        The new device gets a new X id (the old id can become the touchpad) and
        default button scrolling, which withholds button 2 while it is held.
        """
        if not self._device_checks or self._clock() < self._device_checks[0]:
            return
        self._device_checks.pop(0)
        old = self._pointer_id
        self._resolve_devices()
        self._disable_button_scroll()
        if self._pointer_id != old:
            try:
                import logging

                logging.getLogger("vaani").info(
                    "event=trackpoint_changed old=%s new=%s", old, self._pointer_id
                )
            except Exception:
                pass

    def _restore_button_scroll(self) -> None:
        pid = self._pointer_id
        if not pid or self._saved_scroll_button is None:
            return
        try:
            subprocess.run(
                [
                    "xinput",
                    "set-prop",
                    pid,
                    "libinput Button Scrolling Button",
                    self._saved_scroll_button,
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        self._saved_scroll_button = None

    def _escape_down(self, dpy=None) -> bool:
        # Prefer XQueryKeymap on the grab display (no subprocess). Fall back to xinput.
        if dpy is not None:
            try:
                data = bytes(dpy.query_keymap())
                kc = int(self._escape)
                if 0 <= kc < len(data) * 8:
                    return bool(data[kc // 8] & (1 << (kc % 8)))
            except Exception:
                pass
        try:
            out = self._xinput("query-state", self._keyboard_id or "11")
        except Exception:
            return False
        return bool(re.search(rf"key\[{self._escape}\]=down", out))

    def on_escape_press(self) -> None:
        """One Esc key-down. The first press of a pair only arms the cancel."""
        if self._escape_gate.press():
            try:
                import logging

                logging.getLogger("vaani").info("event=esc_double_cancel")
            except Exception:
                pass
            self._cancel_now()

    def _cancel_now(self) -> None:
        """Esc (or equivalent): abort session; only ignore middle-button if it is down."""
        self._grab_r(False)
        self._r_taps = 0
        self._meeting_hold = False
        if self.on_cancel:
            try:
                self.on_cancel()
            except Exception:
                pass
        self._session_active = False
        self._held_mode = None
        self._latched = None
        self._latch_clicks = 0
        self._fn_armed_until = -1.0
        # Only arm ignore-until-up when button 2 is physically held. Esc while
        # Idle used to set this forever: press was ignored (gesture.down stayed
        # False) so the matching release never cleared the flag → dead hotkey
        # until restart.
        self._ignore_until_up = self._trackpoint_middle_state() is True
        self._gesture.active = False
        self._gesture.mode = None
        self._gesture.armed_until = -1.0

    def _start_mode(self, mode: str) -> None:
        self._held_mode = mode
        started = False
        try:
            started = bool(self.on_trigger(mode))
        except Exception:
            started = False
        self._session_active = started
        if not started:
            # Controller refused (usually still processing). Freeze the gesture
            # until physical release so tick() cannot spam re-trigger.
            self._gesture.active = False
            self._gesture.mode = None
            self._gesture.armed_until = -1.0
            self._ignore_until_up = True
            self._held_mode = None

    def _stop_mode(self) -> None:
        was_active = self._session_active
        held = self._held_mode or SMART
        self._session_active = False
        self._held_mode = None
        if was_active and self.on_release:
            try:
                self.on_release(held)
            except Exception:
                pass

    def _finish_trackpoint_release(self) -> bool:
        """Apply TrackPoint button-2 up to the gesture (shared by event + poll)."""
        if self._button_source != "trackpoint" or not self._gesture.down:
            return False
        self._button_source = None
        self._grab_r(False)
        if self._meeting_hold:
            # Poll-path release after a meeting tap: same reset as the event path.
            self._meeting_hold = False
            if self._r_taps:
                self._resolve_meeting_taps()
            self._gesture.reset()
            self._ignore_until_up = False
            return True
        if self._gesture.on_up():
            self._stop_mode()
        else:
            self._gesture.down = False
        return True

    def _sync_trackpoint_release(self) -> bool:
        """Recover when a TrackPoint release event was missed or lag-ignored.

        If button_source stays latched after a short click, the next press is
        dropped and tick() promotes the stale hold into smart dictation — so
        double-press+hold looks like plain transcription.
        """
        if self._button_source != "trackpoint" or not self._gesture.down:
            return False
        if self._trackpoint_middle_state() is not False:
            return False
        return self._finish_trackpoint_release()

    # ---- meeting shortcut (TrackPoint + R / R R) ----------------------------

    def _grab_r(self, on: bool) -> None:
        """Own R only while button 2 is held, so no stray 'r' reaches the app."""
        if self._r_keycode is None or self._root is None or on == self._r_grabbed or self.on_meeting is None:
            return
        any_mod = getattr(X, "AnyModifier", 1 << 15)
        try:
            if on:
                self._root.grab_key(self._r_keycode, any_mod, False, X.GrabModeAsync, X.GrabModeAsync)
            else:
                self._root.ungrab_key(self._r_keycode, any_mod)
            self._dpy.flush()
            self._r_grabbed = on
        except Exception:
            self._r_grabbed = False

    def on_r_key(self, pressed: bool) -> None:
        """R key event while grabbed (i.e. while the middle button is held)."""
        if not pressed:
            self._r_down = False
            return
        if self._trackpoint_middle_state() is not True:
            # Stale grab (missed release): never let a typed "r" start a meeting.
            self._grab_r(False)
            self._r_taps = 0
            return
        if self._r_down:  # autorepeat
            return
        self._r_down = True
        if self._r_taps == 0:
            # The hold may already have started dictation: drop it silently.
            if self._session_active and self.on_abort_quiet:
                try:
                    self.on_abort_quiet()
                except Exception:
                    pass
            self._session_active = False
            self._held_mode = None
            self._gesture.active = False
            self._gesture.mode = None
            self._gesture.armed_until = -1.0
            self._ignore_until_up = True  # no dictation for the rest of this hold
            self._meeting_hold = True
        self._r_taps += 1
        self._r_last = self._clock()

    def meeting_tick(self) -> None:
        if self._r_taps and self._clock() - self._r_last >= MEETING_TAP_S:
            self._resolve_meeting_taps()

    def _resolve_meeting_taps(self) -> None:
        taps, self._r_taps = self._r_taps, 0
        self._r_down = False
        if self.on_meeting and taps:
            try:
                self.on_meeting(taps)
            except Exception:
                pass

    # ---- hands-free latch -------------------------------------------------

    def on_latch_key(self) -> None:
        """Fn tapped: the next TrackPoint click(s) within LATCH_ARM_S latch."""
        self._fn_armed_until = self._clock() + LATCH_ARM_S
        try:
            import logging

            logging.getLogger("vaani").info("event=latch_key_armed window_s=%.1f", LATCH_ARM_S)
        except Exception:
            pass

    def _fn_armed(self) -> bool:
        return self._clock() <= self._fn_armed_until

    def _latched_live(self) -> bool:
        """Drop a stale latch when the session ended elsewhere (✓, Esc, cap)."""
        if self._latched is None:
            return False
        if self.is_recording is not None:
            try:
                if not self.is_recording():
                    self._latched = None
                    return False
            except Exception:
                pass
        return True

    def _latch_press(self) -> bool | None:
        """Handle a TrackPoint press for the latch; None = not a latch press."""
        if self._latched_live():
            self._swallow_release = True
            if self._fn_armed():
                self._fn_armed_until = -1.0
                mode, self._latched = self._latched, None
                if self.on_release:
                    try:
                        self.on_release(mode)
                    except Exception:
                        pass
            # Plain click while hands-free is ignored (no accidental stop).
            return True
        if self._latch_clicks == 1:
            # Second click inside the window → assistant.
            self._swallow_release = True
            self._latch_clicks = 0
            self._fn_armed_until = -1.0
            self._start_latched(ASSISTANT)
            return True
        if self._fn_armed() and not self._session_active:
            self._swallow_release = True
            self._latch_clicks = 1
            self._latch_first_at = self._clock()
            return True
        return None

    def latch_tick(self) -> None:
        """Single Fn+click resolves to dictation once the double window passes."""
        if self._latch_clicks == 1 and self._clock() - self._latch_first_at >= LATCH_DOUBLE_S:
            self._latch_clicks = 0
            self._fn_armed_until = -1.0
            self._start_latched(SMART)

    def _start_latched(self, mode: str) -> None:
        fn = self.on_handsfree or self.on_trigger
        try:
            started = bool(fn(mode))
        except Exception:
            started = False
        self._latched = mode if started else None
        try:
            import logging

            logging.getLogger("vaani").info("event=handsfree_latch mode=%s started=%s", mode, started)
        except Exception:
            pass

    def _handle_button_event(self, event_type: int) -> bool:
        """Route button 2 to TrackPoint dictation or verified touchpad media."""
        press_type = getattr(X, "ButtonPress", 4)
        release_type = getattr(X, "ButtonRelease", 5)
        if event_type == press_type:
            if self._ignore_until_up:
                return False
            # Clear a stale TrackPoint latch before rejecting a new press.
            if self._button_source is not None:
                self._sync_trackpoint_release()
            if self._button_source is not None:
                return False
            trackpoint_down = self._trackpoint_middle_state_for_press()
            if trackpoint_down is False and self._media_topology_is_verified():
                self._button_source = "touchpad"
                return True
            if trackpoint_down is not True:
                return False
            latch = self._latch_press()
            if latch is not None:
                return latch
            self._button_source = "trackpoint"
            self._grab_r(True)
            mode = self._gesture.on_down()
            if mode:
                self._start_mode(mode)
            return True
        if event_type != release_type:
            return False
        self._grab_r(False)
        if self._r_taps:
            self._resolve_meeting_taps()
        if self._meeting_hold:
            # Fully reset so this hold can't arm a double-press → assistant.
            self._meeting_hold = False
            self._gesture.reset()
            self._button_source = None
            self._ignore_until_up = False
            return True
        if self._swallow_release:
            self._swallow_release = False
            self._ignore_until_up = False
            return True
        if self._button_source == "touchpad":
            self._button_source = None
            if self.on_touchpad_middle:
                try:
                    self.on_touchpad_middle()
                except Exception:
                    pass
            return True
        # Always clear Esc-armed ignore on a real button-2 release, even when
        # the press was ignored (gesture.down False) — otherwise the hotkey dies.
        self._ignore_until_up = False
        if self._button_source != "trackpoint" or not self._gesture.down:
            self._button_source = None
            return False
        if self._trackpoint_middle_state() is True:
            # A touchpad middle-click can arrive while TrackPoint button 2 is
            # held. Do not let that unrelated release stop hold-to-talk.
            return False
        # Unknown state is safe to release: it can stop an accepted physical
        # press, but can never start a session or leave the microphone stuck.
        return self._finish_trackpoint_release()

    def _run(self) -> None:
        if X is None:
            return
        from Xlib import display
        from Xlib import X as Xconst

        dpy = display.Display()
        root = dpy.screen().root
        self._dpy, self._root = dpy, root
        event_mask = Xconst.ButtonPressMask | Xconst.ButtonReleaseMask
        grabbed_mods: list[int] = []
        for mods in (
            0,
            Xconst.LockMask,
            Xconst.Mod2Mask,
            Xconst.LockMask | Xconst.Mod2Mask,
            Xconst.ControlMask,
            Xconst.ShiftMask,
            Xconst.Mod1Mask,
            Xconst.Mod4Mask,
            getattr(Xconst, "AnyModifier", 1 << 15),
        ):
            try:
                root.grab_button(
                    2,
                    mods,
                    False,
                    event_mask,
                    Xconst.GrabModeAsync,
                    Xconst.GrabModeAsync,
                    Xconst.NONE,
                    Xconst.NONE,
                )
                grabbed_mods.append(mods)
            except Exception:
                continue
        # Watch the latch key with XInput2 *raw* events: a copy of every key
        # press, no grab. (An XGrabKey on Fn turned into an active keyboard
        # grab while Fn was held, swallowing Fn+F1/F2/F3 mute/volume.)
        raw_opcode = self._select_raw_keys(dpy, root) if self._latch_keycode else None
        device_opcode = self._select_device_changes(dpy, root)
        try:
            dpy.sync()
        except Exception:
            pass

        self._ignore_until_up = False
        try:
            while not self._stop.is_set():
                try:
                    self.device_tick()
                    self.latch_tick()
                    self.meeting_tick()
                    self._sync_trackpoint_release()
                    if not self._ignore_until_up:
                        mode = self._gesture.tick()
                        if mode:
                            self._start_mode(mode)

                    esc = self._escape_down(dpy)
                    if esc and not self._escape_seen:
                        self._escape_seen = True
                        self.on_escape_press()
                    elif not esc:
                        self._escape_seen = False

                    readable, _, _ = select.select([dpy.fileno()], [], [], 0.03)
                    if not (readable or dpy.pending_events()):
                        continue
                    while dpy.pending_events():
                        ev = dpy.next_event()
                        detail = getattr(ev, "detail", None)
                        if (
                            device_opcode is not None
                            and ev.type == GENERIC_EVENT_CODE
                            and getattr(ev, "extension", None) == device_opcode
                            and getattr(ev, "evtype", None) == XI_HIERARCHY_CHANGED
                        ):
                            self.on_devices_changed()
                            continue
                        if raw_opcode is not None and ev.type == GENERIC_EVENT_CODE:
                            if (
                                getattr(ev, "extension", None) == raw_opcode
                                and getattr(ev, "evtype", None) == XI_RAW_KEY_PRESS
                                and getattr(getattr(ev, "data", None), "detail", None)
                                == self._latch_keycode
                            ):
                                self.on_latch_key()
                            continue
                        if ev.type in (Xconst.KeyPress, Xconst.KeyRelease):
                            if detail == self._r_keycode:
                                self.on_r_key(ev.type == Xconst.KeyPress)
                            continue
                        if detail != 2:
                            continue
                        self._handle_button_event(ev.type)
                except Exception:
                    if self._stop.wait(0.05):
                        break
        finally:
            self._grab_r(False)
            self._dpy = self._root = None
            for mods in grabbed_mods:
                try:
                    root.ungrab_button(2, mods)
                except Exception:
                    pass
            try:
                dpy.sync()
            except Exception:
                pass
            try:
                dpy.close()
            except Exception:
                pass

    @staticmethod
    def _select_raw_keys(dpy: Any, root: Any) -> int | None:
        """Subscribe to XI2 RawKeyPress on root; returns the XInput opcode."""
        try:
            from Xlib.ext import xinput
            from Xlib.protocol import rq

            ext = dpy.query_extension("XInputExtension")
            if not ext or not ext.present:
                return None
            raw = rq.Struct(
                rq.Card16("deviceid"),
                rq.Card32("time"),
                rq.Card32("detail"),
                rq.Card16("sourceid"),
                rq.Card16("valuators_len"),
                rq.Card32("flags"),
                rq.Pad(4),
            )
            dpy.ge_add_event_data(ext.major_opcode, XI_RAW_KEY_PRESS, raw)
            root.xinput_select_events([(xinput.AllMasterDevices, xinput.RawKeyPressMask)])
            return int(ext.major_opcode)
        except Exception:
            return None

    @staticmethod
    def _select_device_changes(dpy: Any, root: Any) -> int | None:
        """Subscribe to XI2 HierarchyChanged on root; returns the XInput opcode."""
        try:
            from Xlib.ext import xinput

            ext = dpy.query_extension("XInputExtension")
            if not ext or not ext.present:
                return None
            root.xinput_select_events([(xinput.AllDevices, xinput.HierarchyChangedMask)])
            return int(ext.major_opcode)
        except Exception:
            return None

    def register(self) -> None:
        self._device_checks = []
        self._resolve_devices()
        self._disable_button_scroll()
        self._gesture.reset()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    start = register

    def unregister(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout=1.5)
            except Exception:
                pass
        self._restore_button_scroll()
        self._gesture.reset()
        self._session_active = False
        self._held_mode = None
        self._escape_seen = False
        self._ignore_until_up = False
        self._button_source = None
        self._latched = None
        self._latch_clicks = 0
        self._fn_armed_until = -1.0
        self._swallow_release = False

    stop = unregister
