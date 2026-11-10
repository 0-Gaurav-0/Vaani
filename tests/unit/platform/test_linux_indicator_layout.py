import json
import math

from vaani.platform.linux import indicator_app as ia

LAPTOP = (0, 0, 1920, 1080)
HDMI_RIGHT = (1920, 0, 2560, 1440)
# _GTK_WORKAREAS_D0 / _NET_WORKAREA on the laptop: the top bar takes y 0..31.
LAPTOP_WORK = (0, 32, 1920, 1048)


def test_pick_monitor_containing_nearest_and_empty():
    rects = [LAPTOP, HDMI_RIGHT]
    assert ia._pick_monitor(rects, 100, 100) == 0
    assert ia._pick_monitor(rects, 2000, 100) == 1
    # Off every monitor: nearest wins.
    assert ia._pick_monitor(rects, 5000, 200) == 1
    assert ia._pick_monitor([], 0, 0) == 0


def test_clamp_follows_the_monitor_under_the_center():
    rects = [LAPTOP, HDMI_RIGHT]
    # Center crossed onto the external display: clamp there, not to item 0.
    assert ia._clamp_to_monitors(1900, 500, 204, 42, rects) == (1920, 500)
    # Past the laptop's bottom edge: pulled back fully on-screen.
    assert ia._clamp_to_monitors(800, 1070, 204, 42, rects) == (800, 1038)


def test_zone_orientation_edges_landscape_middle_portrait():
    assert ia._zone_orientation(1011, LAPTOP) == "h"  # default bottom spot
    assert ia._zone_orientation(40, LAPTOP) == "h"
    assert ia._zone_orientation(540, LAPTOP) == "v"
    assert ia._zone_orientation(540, LAPTOP, "v") == "v"


def test_zone_orientation_hysteresis():
    edge = LAPTOP[3] * ia.EDGE_BAND
    just_inside = edge + 10  # inside the middle band, but within hysteresis
    assert ia._zone_orientation(just_inside, LAPTOP, "h") == "h"
    assert ia._zone_orientation(just_inside, LAPTOP, "v") == "v"


def test_relative_position_round_trips_and_survives_new_layout():
    x, y = ia._default_pos(*LAPTOP)
    rx, ry = ia._rel_from_pos(x, y, ia.WIDTH, ia.HEIGHT, LAPTOP)
    assert ia._pos_from_rel(rx, ry, ia.WIDTH, ia.HEIGHT, LAPTOP) == (x, y)
    # Laptop moved in root space (external plugged in above it): same spot.
    moved = (0, 1440, 1920, 1080)
    assert ia._pos_from_rel(rx, ry, ia.WIDTH, ia.HEIGHT, moved) == (x, y + 1440)


def test_answer_card_grows_up_from_bottom_and_down_from_top():
    pw, ph = ia.WIDTH, ia.HEIGHT
    # Bottom pill: card bottom stays on the pill bottom, centered on it.
    x, y = ia._answer_anchor_pos(800, 990, pw, ph, 400, 120, LAPTOP)
    assert (x, y + 120) == (800 + pw // 2 - 200, 990 + ph)
    # Top pill: card top stays on the pill top.
    _x, y = ia._answer_anchor_pos(800, 20, pw, ph, 400, 120, LAPTOP)
    assert y == 20
    # Near the right edge: clamped on-screen.
    x, _y = ia._answer_anchor_pos(1900 - pw, 990, pw, ph, 480, 120, LAPTOP)
    assert x == 1920 - 480


def test_pill_dims_swap_for_portrait():
    assert ia._pill_dims("h") == (ia.WIDTH, ia.HEIGHT)
    assert ia._pill_dims("v") == (ia.HEIGHT, ia.WIDTH)


def test_save_position_keeps_legacy_xy_and_adds_monitor(tmp_path):
    path = tmp_path / "indicator.json"
    ia._save_position(path, 10, 20, monitor="eDP-1", rx=0.5, ry=0.95)
    data = json.loads(path.read_text())
    assert data == {"x": 10, "y": 20, "monitor": "eDP-1", "rx": 0.5, "ry": 0.95}
    assert ia._load_position(path) == (10, 20)  # tk fallback still reads it
    assert ia._load_layout(path)["monitor"] == "eDP-1"


def test_legacy_save_survives_hotplug_that_moves_the_laptop():
    names, rects = ["eDP-1"], [LAPTOP]
    # Legacy file had only absolute x/y; startup derives the spot from it.
    spot = ia._spot_for_pos(859, 1038 - 48, ia.WIDTH, ia.HEIGHT, names, rects, 0)
    assert spot["monitor"] == "eDP-1"
    # HDMI plugged in above; it becomes item 0 and primary, laptop shifts down.
    names2, rects2 = ["HDMI-1", "eDP-1"], [(0, 0, 2560, 1440), (0, 1440, 1920, 1080)]
    rect, rx, ry = ia._resolve_spot(spot, names2, rects2, 0, ia.WIDTH, ia.HEIGHT)
    assert rect == (0, 1440, 1920, 1080)
    assert ia._pos_from_rel(rx, ry, ia.WIDTH, ia.HEIGHT, rect) == (859, 1440 + 990)


def test_spot_on_unplugged_monitor_falls_back_to_primary_same_place():
    spot = {"monitor": "HDMI-1", "rx": 0.25, "ry": 0.9}
    rect, rx, ry = ia._resolve_spot(spot, ["eDP-1"], [LAPTOP], 0, ia.WIDTH, ia.HEIGHT)
    assert (rect, rx, ry) == (LAPTOP, 0.25, 0.9)


def test_no_spot_means_primary_bottom_center():
    rect, rx, ry = ia._resolve_spot({}, ["HDMI-1", "eDP-1"], [HDMI_RIGHT, LAPTOP], 1, ia.WIDTH, ia.HEIGHT)
    assert rect == LAPTOP
    assert ia._pos_from_rel(rx, ry, ia.WIDTH, ia.HEIGHT, rect) == ia._default_pos(*LAPTOP)


# ---- work area: GNOME Shell owns input over its top bar, even above the pill ----


class _Rect:
    def __init__(self, x, y, width, height):
        self.x, self.y, self.width, self.height = x, y, width, height


class _Mon:
    """Stand-in for GdkX11.X11Monitor.get_workarea()."""

    def __init__(self, workarea=None, exc=None):
        self._workarea, self._exc = workarea, exc

    def get_workarea(self):
        if self._exc is not None:
            raise self._exc
        return _Rect(*self._workarea)


def test_saved_top_edge_spot_is_clamped_below_the_top_bar():
    # The saved spot that made the buttons unclickable: content at y=3.
    x, y = ia._pos_from_rel(0.7865, 0.0222, ia.WIDTH, ia.HEIGHT, LAPTOP)
    assert (x, y) == (1408, 3)
    clamp = ia._clamp_into_workarea
    assert clamp(x, y, ia.WIDTH, ia.HEIGHT, [LAPTOP], [LAPTOP_WORK]) == (1408, 32)
    # Already inside the work area: untouched (default bottom spot).
    dx, dy = ia._default_pos(*LAPTOP)
    assert clamp(dx, dy, ia.WIDTH, ia.HEIGHT, [LAPTOP], [LAPTOP_WORK]) == (dx, dy)
    # Portrait pill dragged into the bar: same floor.
    assert clamp(8, 0, ia.HEIGHT, ia.WIDTH, [LAPTOP], [LAPTOP_WORK]) == (8, 32)


def test_dual_layout_clamps_only_the_monitor_with_the_bar():
    edp, edp_work = (0, 1118, 1920, 1080), (0, 1150, 1920, 1048)
    rects, works = [edp, HDMI_RIGHT], [edp_work, HDMI_RIGHT]
    clamp = ia._clamp_into_workarea
    # Laptop below-left of HDMI (seen in indicator.err): restored at y=1121.
    assert clamp(1408, 1121, ia.WIDTH, ia.HEIGHT, rects, works) == (1408, 1150)
    # The external display has no top bar: its top edge stays usable.
    assert clamp(2500, 0, ia.WIDTH, ia.HEIGHT, rects, works) == (2500, 0)


def test_monitor_is_picked_by_geometry_not_by_nearest_work_area():
    upper, lower = (0, 0, 1920, 1080), (0, 1080, 1920, 1080)
    lower_work = (0, 1112, 1920, 1048)  # top bar on the lower (primary) monitor
    # Centre 6 px into the lower monitor's bar, nearer the upper work area.
    y = 1080 + 6 - ia.HEIGHT // 2
    rects, works = [upper, lower], [upper, lower_work]
    assert ia._clamp_into_workarea(500, y, ia.WIDTH, ia.HEIGHT, rects, works, 1) == (500, 1112)
    # A nearest-work-area pick would have thrown it onto the upper monitor.
    assert ia._clamp_to_monitors(500, y, ia.WIDTH, ia.HEIGHT, works, 1) == (500, 1038)


def test_clamp_into_workarea_falls_back_to_geometry():
    clamp = ia._clamp_into_workarea
    assert clamp(1408, 3, ia.WIDTH, ia.HEIGHT, [LAPTOP], []) == (1408, 3)
    assert clamp(1408, 3, ia.WIDTH, ia.HEIGHT, [LAPTOP], [(0, 0, 0, 0)]) == (1408, 3)
    assert clamp(5, 7, ia.WIDTH, ia.HEIGHT, [], []) == (5, 7)
    # Still kept fully on the monitor.
    assert clamp(1900, 1070, ia.WIDTH, ia.HEIGHT, [LAPTOP], []) == (1716, 1038)


def test_rect_intersect():
    assert ia._rect_intersect((0, 0, 10, 10), (5, 5, 10, 10)) == (5, 5, 5, 5)
    assert ia._rect_intersect((0, 0, 10, 10), (10, 0, 5, 5)) is None  # touching
    assert ia._rect_intersect((0, 0, 10, 10), (20, 20, 5, 5)) is None


def test_workarea_or_prefers_gdk_and_reads_net_workarea_lazily():
    calls = []

    def net():
        calls.append(1)
        return (0, 0, 1920, 1080)

    assert ia._workarea_or(_Mon(LAPTOP_WORK), LAPTOP, net) == LAPTOP_WORK
    assert calls == []  # _NET_WORKAREA is read only when GDK has nothing
    # A work area reaching past the monitor is clipped to it.
    assert ia._workarea_or(_Mon((0, 32, 4480, 1440)), LAPTOP) == LAPTOP_WORK


def test_workarea_or_falls_back_to_net_workarea_then_geometry():
    no_gdk = object()  # plain Gdk.Monitor: no get_workarea
    assert ia._workarea_or(no_gdk, LAPTOP, LAPTOP_WORK) == LAPTOP_WORK
    assert ia._workarea_or(no_gdk, LAPTOP, lambda: LAPTOP_WORK) == LAPTOP_WORK
    raising = _Mon(exc=RuntimeError("no X11 monitor"))
    assert ia._workarea_or(raising, LAPTOP, lambda: LAPTOP_WORK) == LAPTOP_WORK
    # A zero-size GDK answer counts as missing.
    assert ia._workarea_or(_Mon((0, 0, 0, 0)), LAPTOP, LAPTOP_WORK) == LAPTOP_WORK
    # _NET_WORKAREA can be a bounding box of all monitors: intersect.
    edp = (0, 1118, 1920, 1080)
    assert ia._workarea_or(no_gdk, edp, (0, 0, 4480, 2198)) == edp
    # Nothing usable: the full geometry.
    assert ia._workarea_or(no_gdk, LAPTOP) == LAPTOP
    assert ia._workarea_or(no_gdk, LAPTOP, lambda: None) == LAPTOP
    assert ia._workarea_or(_Mon((0, 0, 0, 0)), LAPTOP) == LAPTOP
    assert ia._workarea_or(no_gdk, LAPTOP, (1920, 0, 2560, 1440)) == LAPTOP  # disjoint


def test_net_workarea_rect_picks_the_current_desktop():
    vals = [0, 32, 1920, 1048, 0, 0, 1920, 1080]
    assert ia._net_workarea_rect(vals, 0) == LAPTOP_WORK
    assert ia._net_workarea_rect(vals, 1) == LAPTOP
    assert ia._net_workarea_rect(vals, 7) == LAPTOP_WORK  # out of range: desktop 0
    assert ia._net_workarea_rect([0, 32, 1920], 0) is None
    assert ia._net_workarea_rect([0, 0, 0, 0], 0) is None


def test_button_press_tolerates_trackpoint_jitter():
    jitter = math.hypot(6.0, 0.0)
    assert jitter < ia._drag_threshold(True)  # press on ✕ / ■: still a click
    assert jitter >= ia._drag_threshold(False)  # press on the body: a drag
    assert ia._drag_threshold(True) == ia.BUTTON_DRAG_THRESHOLD == 10.0
    assert ia._drag_threshold(False) == ia.DRAG_THRESHOLD == 4.0


def test_click_grace_is_short_only_for_stop_while_recording():
    assert ia._click_grace("right", "recording") == ia.STOP_CLICK_GRACE_S == 0.25
    # Buttons are fully drawn before the stop guard ends.
    assert ia.STOP_CLICK_GRACE_S >= ia.APPEAR_MS / 1000.0
    # Ghost presses land on the left pad: full guard.
    assert ia._click_grace("left", "recording") == ia.CLICK_GRACE_S == 0.75
    # Processing (■ = cancel wait): full guard, so a double-clicked stop
    # cannot turn into stop + cancel.
    assert ia._click_grace("right", "processing") == ia.CLICK_GRACE_S
    assert ia._click_grace(None, "answer") == ia.CLICK_GRACE_S
    assert ia._click_grace(None, "recording") == ia.CLICK_GRACE_S
