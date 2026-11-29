"""Offscreen overlay, layer drawer and glfw input translation of the 3D client's script GUI."""
import os
import subprocess
import sys

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pygame  # noqa: E402
import pytest  # noqa: E402

from pyreborn.game.gs2_gui import GS2GuiManager  # noqa: E402
from pyreborn.game.gs2_gui.basic_controls import GuiWindowCtrl  # noqa: E402
from pyreborn3d.scripts import glfw_input as gi  # noqa: E402
from pyreborn3d.scripts.layers import (LayerDrawer, MAX_LAYERS, DefaultFonts, layer_colors)  # noqa: E402
from pyreborn3d.scripts.overlay import HEARTBEAT_SECONDS, Overlay  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _pixel(surf, x, y):
    return tuple(surf.get_at((x, y)))


def _sheet(color, size=(8, 8)):
    s = pygame.Surface(size, pygame.SRCALPHA)
    s.fill(color)
    return s


# -- imports stay light ----------------------------------------------------------------------------

def test_import_pyreborn3d_pulls_in_no_graphics_libraries():
    code = ("import sys, pyreborn3d; "
            "bad = [m for m in ('numpy', 'pygame', 'moderngl', 'glfw', 'OpenGL') if m in sys.modules]; "
            "print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=os.path.join(os.path.dirname(__file__), '../..'))
    assert out.stdout.strip() == "[]", out.stdout + out.stderr


def test_glfw_input_does_not_need_glfw():
    assert "glfw" not in sys.modules


# -- layers ---------------------------------------------------------------------------------------

def _drawer(images=None, missing=None):
    images = images or {}
    return LayerDrawer(lambda name: images.get(name), DefaultFonts(),
                       on_missing=(missing.append if missing is not None else None))


def test_image_layer_draws_at_screen_pixels_with_part_zoom_and_colour():
    surf = pygame.Surface((64, 64), pygame.SRCALPHA)
    sheet = pygame.Surface((8, 8), pygame.SRCALPHA)
    sheet.fill((200, 0, 0, 255), pygame.Rect(0, 0, 4, 8))
    sheet.fill((0, 200, 0, 255), pygame.Rect(4, 0, 4, 8))
    d = _drawer({"a.png": sheet})
    store = {1: {"image": "a.png", "x": 10, "y": 20, "part": (4, 0, 4, 8), "zoom": 2.0}}
    assert d.draw(surf, [store]) == 1
    assert _pixel(surf, 12, 24) == (0, 200, 0, 255)          # the right half, doubled to 8x16
    assert _pixel(surf, 17, 35) == (0, 200, 0, 255)
    assert _pixel(surf, 18, 24)[3] == 0 and _pixel(surf, 12, 36)[3] == 0
    surf.fill((0, 0, 0, 0))
    store[1]["colors"] = (0.5, 1.0, 1.0, 0.5)
    assert d.draw(surf, [store]) == 1
    r, g, b, a = _pixel(surf, 12, 24)
    assert abs(g - 200) <= 2 and abs(a - 128) <= 2
    assert sheet.get_at((4, 0)) == (0, 200, 0, 255)           # the shared sheet is not modified


def test_missing_and_hostile_image_names_are_skipped():
    surf = pygame.Surface((32, 32), pygame.SRCALPHA)
    asked = []
    d = _drawer({"ok.png": _sheet((9, 9, 9, 255))}, asked)
    store = {1: {"image": "gone.png", "x": 0, "y": 0}, 2: {"image": "../etc/passwd", "x": 0, "y": 0},
             3: {"image": "a/b.png"}, 4: {"image": 7}, 5: {"image": "ok.png", "x": 4, "y": 4}}
    assert d.draw(surf, [store]) == 1
    assert d.last_skipped == 4 and asked == ["gone.png"]
    d.draw(surf, [store])
    assert asked == ["gone.png"]                              # one request per name
    assert _pixel(surf, 5, 5) == (9, 9, 9, 255)


def test_text_layer_draws_centred_and_is_sanitised_and_capped():
    surf = pygame.Surface((200, 80), pygame.SRCALPHA)
    d = _drawer()
    store = {1: {"text": "HELLO\x00\n" + "x" * 5000, "x": 100, "y": 40, "style": "c",
                 "colors": (1.0, 0.0, 0.0, 1.0)}}
    assert d.draw(surf, [store]) == 1
    reds = [(x, y) for x in range(200) for y in range(80) if _pixel(surf, x, y)[:2] == (255, 0)
            and _pixel(surf, x, y)[3] == 255]
    assert reds
    assert min(x for x, _ in reds) < 100 < max(x for x, _ in reds)          # centred on x
    assert min(y for _, y in reds) < 40 < max(y for _, y in reds)           # and on y
    assert d.draw(surf, [{1: {"text": "\x00\x01\n"}}]) == 0                # nothing printable left


def test_poly_layer_fills_and_alpha_blends():
    surf = pygame.Surface((40, 40), pygame.SRCALPHA)
    d = _drawer()
    tri = {1: {"poly": [0, 0, 39, 0, 0, 39], "colors": (0.0, 0.0, 1.0, 1.0)}}
    assert d.draw(surf, [tri]) == 1
    assert _pixel(surf, 5, 5) == (0, 0, 255, 255) and _pixel(surf, 35, 35)[3] == 0
    surf.fill((0, 0, 0, 255))
    half = {1: {"poly": [0, 0, 39, 0, 0, 39], "colors": (1.0, 1.0, 1.0, 0.5)}}
    d.draw(surf, [half])
    assert 120 <= _pixel(surf, 5, 5)[0] <= 136
    assert d.draw(surf, [{1: {"poly": [0, 0, 5, 5]}}]) == 0                  # fewer than three vertices
    assert d.draw(surf, [{1: {"poly": [0, 0, 39, 0, 0, 39], "colors": (1, 1, 1, 0.0)}}]) == 0
    huge = {1: {"poly": [-1e30, -1e30, 1e30, -1e30, 0, 1e30]}}
    d.draw(surf, [huge])                                                   # clamped, no crash


def test_hidden_layers_skip_and_counts_are_capped():
    surf = pygame.Surface((16, 16), pygame.SRCALPHA)
    d = _drawer({"a.png": _sheet((1, 2, 3, 255), (2, 2))})
    store = {i: {"image": "a.png", "x": 0, "y": 0} for i in range(MAX_LAYERS * 3)}
    store[0]["visible"] = False
    assert d.draw(surf, [store]) == MAX_LAYERS
    assert d.draw(surf, [{1: {"image": "a.png", "zoom": 1e9}}]) == 1       # zoom clamped, still bounded
    assert layer_colors({}) is None and layer_colors({"red": 0.5}) == (0.5, 1.0, 1.0, 1.0)


def test_vis_orders_within_a_table():
    surf = pygame.Surface((8, 8), pygame.SRCALPHA)
    d = _drawer({"r.png": _sheet((255, 0, 0, 255)), "g.png": _sheet((0, 255, 0, 255))})
    d.draw(surf, [{1: {"image": "g.png", "vis": 6}, 2: {"image": "r.png", "vis": 5}}])
    assert _pixel(surf, 2, 2) == (0, 255, 0, 255)


# -- overlay --------------------------------------------------------------------------------------

def _gui_with_window():
    mgr = GS2GuiManager()
    win = GuiWindowCtrl()
    win.x, win.y, win.width, win.height = 10, 10, 60, 40
    mgr.roots.append(win)
    win._manager = mgr
    return mgr, win


def test_overlay_renders_gui_window_and_layers_with_pixel_probes():
    clock = Clock()
    ov = Overlay(128, 96, clock, flip_for_gl=False)
    mgr, _win = _gui_with_window()
    d = _drawer({"a.png": _sheet((255, 0, 0, 255), (6, 6))})
    stores = [{1: {"image": "a.png", "x": 100, "y": 70}, 2: {"text": "hi", "x": 90, "y": 4}}]
    fr = ov.update(True, gui=mgr, drawer=d, stores=stores, fonts=DefaultFonts())
    assert fr.changed and fr.visible and len(fr.pixels) == 128 * 96 * 4
    assert _pixel(ov.surface, 102, 72) == (255, 0, 0, 255)                  # image layer
    assert _pixel(ov.surface, 30, 30)[3] > 0                                # window body
    assert _pixel(ov.surface, 5, 90)[3] == 0                                # untouched corner is clear
    off = (72 * 128 + 102) * 4
    assert fr.pixels[off:off + 4] == bytes((255, 0, 0, 255))                # bytes match the surface


def test_overlay_flip_for_gl_puts_the_bottom_row_first():
    ov = Overlay(4, 4, Clock())
    ov.surface.set_at((0, 3), (7, 8, 9, 255))
    assert ov._pixels()[:4] == bytes((7, 8, 9, 255))


def test_nothing_visible_costs_nothing():
    clock = Clock()
    ov = Overlay(64, 64, clock)
    for _ in range(100):
        clock.t += 1.0
        fr = ov.update(False)
        assert not fr.changed and not fr.visible and fr.pixels is None
    assert ov.redraws == 0


def test_dirty_tracking_and_heartbeat():
    clock = Clock()
    ov = Overlay(64, 64, clock)
    mgr, _ = _gui_with_window()
    assert ov.update(True, gui=mgr).changed                                  # first show
    n = ov.redraws
    clock.t += 0.1
    assert not ov.update(True, gui=mgr).changed                              # nothing changed
    assert ov.redraws == n
    clock.t += HEARTBEAT_SECONDS
    assert ov.update(True, gui=mgr).changed                                  # heartbeat
    clock.t += 0.1
    ov.mark_dirty("script pass")
    assert ov.update(True, gui=mgr).changed                                  # explicit trigger
    clock.t += 0.1
    ov.resize(80, 80)
    fr = ov.update(True, gui=mgr)
    assert fr.changed and len(fr.pixels) == 80 * 80 * 4                      # resize
    ov.resize(80, 80)
    assert not ov.pending                                                    # same size: no trigger


def test_layer_table_change_triggers_a_redraw():
    clock = Clock()
    ov = Overlay(64, 64, clock)
    d = _drawer()
    stores = [{1: {"text": "a"}}]
    assert ov.update(True, drawer=d, stores=stores).changed
    clock.t += 0.1
    assert not ov.update(True, drawer=d, stores=stores).changed
    stores[0][1]["text"] = "b"
    clock.t += 0.1
    assert ov.update(True, drawer=d, stores=stores).changed


def test_redraw_cap_is_30_hz():
    clock = Clock()
    ov = Overlay(32, 32, clock)
    assert ov.update(True).changed
    ov.mark_dirty("a")
    clock.t += 0.01
    fr = ov.update(True)
    assert not fr.changed and ov.pending                                     # capped, still pending
    clock.t += 0.03
    assert ov.update(True).changed and not ov.pending


def test_hiding_clears_once_then_is_free():
    clock = Clock()
    ov = Overlay(32, 32, clock, flip_for_gl=False)
    mgr, _ = _gui_with_window()
    ov.update(True, gui=mgr)
    clock.t += 1
    fr = ov.update(False)
    assert fr.changed and not fr.visible and set(fr.pixels) == {0}
    clock.t += 1
    assert not ov.update(False).changed


def test_display_is_never_initialised():
    # other tests in the same process may have initialised the display; the overlay must not change it
    before = (pygame.display.get_init(), pygame.display.get_surface())
    Overlay(16, 16, Clock()).update(True)
    assert (pygame.display.get_init(), pygame.display.get_surface()) == before


def test_overlay_redraw_cost_at_720p(capsys):
    import time
    ov = Overlay(1280, 720, Clock())
    mgr, _ = _gui_with_window()
    d = _drawer({"a.png": _sheet((255, 0, 0, 255), (64, 64))})
    stores = [{i: {"image": "a.png", "x": i * 10, "y": i * 5} for i in range(20)}]
    ov.update(True, gui=mgr, drawer=d, stores=stores)
    t0 = time.perf_counter()
    for _ in range(10):
        ov.mark_dirty("t")
        ov.update(True, gui=mgr, drawer=d, stores=stores)
        ov._clock.t += 1
    ms = (time.perf_counter() - t0) * 100
    with capsys.disabled():
        print("overlay 1280x720 redraw+tobytes: %.2f ms" % ms)
    assert ms < 200


# -- glfw input -----------------------------------------------------------------------------------

def test_key_tables_and_modifiers():
    assert gi.key_to_pygame(65) == pygame.K_a and gi.key_to_pygame(90) == pygame.K_z
    assert gi.key_to_pygame(48) == pygame.K_0 and gi.key_to_pygame(320) == pygame.K_KP0
    assert gi.key_to_pygame(257) == pygame.K_RETURN and gi.key_to_pygame(259) == pygame.K_BACKSPACE
    assert gi.key_to_pygame(258) == pygame.K_TAB and gi.key_to_pygame(256) == pygame.K_ESCAPE
    assert gi.key_to_pygame(262) == pygame.K_RIGHT and gi.key_to_pygame(265) == pygame.K_UP
    assert gi.key_to_pygame(290) == pygame.K_F1 and gi.key_to_pygame(304) == pygame.K_F15
    assert gi.key_to_pygame(340) == pygame.K_LSHIFT and gi.key_to_pygame(346) == pygame.K_RALT
    assert gi.key_to_pygame(99999) == 0
    assert gi.mods_to_pygame(0) == 0
    assert gi.mods_to_pygame(gi.MOD_SHIFT | gi.MOD_CONTROL) == pygame.KMOD_SHIFT | pygame.KMOD_CTRL
    assert gi.mods_to_pygame(gi.MOD_ALT) & pygame.KMOD_ALT
    assert [gi.button_to_pygame(b) for b in (0, 1, 2, 3)] == [1, 3, 2, 0]


def test_key_and_char_events_do_not_double_type():
    assert gi.key_event(65, gi.PRESS) is None                                # 'a' comes as a char
    up = gi.key_event(65, gi.RELEASE)
    assert up.type == pygame.KEYUP and up.key == pygame.K_a
    ctrl = gi.key_event(65, gi.PRESS, gi.MOD_CONTROL)
    assert ctrl.type == pygame.KEYDOWN and ctrl.unicode == "" and ctrl.mod & pygame.KMOD_CTRL
    bs = gi.key_event(259, gi.REPEAT)
    assert bs.type == pygame.KEYDOWN and bs.key == pygame.K_BACKSPACE
    assert gi.key_event(99999, gi.PRESS) is None
    ch = gi.char_event(ord("Q"), gi.MOD_SHIFT)
    assert ch.unicode == "Q" and ch.key == pygame.K_q and ch.mod & pygame.KMOD_SHIFT
    assert gi.char_event(0x20AC).unicode == "€" and gi.char_event(0x20AC).key == 0
    assert gi.char_event(7) is None and gi.char_event(0xD800) is None and gi.char_event(0x110000) is None


def test_mouse_events():
    d = gi.mouse_button_event(0, gi.PRESS, (3.7, 4.2))
    assert d.type == pygame.MOUSEBUTTONDOWN and d.button == 1 and d.pos == (3, 4)
    assert gi.mouse_button_event(1, gi.RELEASE, (0, 0)).button == 3
    assert gi.mouse_button_event(5, gi.PRESS, (0, 0)) is None
    m = gi.mouse_motion_event((5, 6), (1, 2), (True, False, False))
    assert m.type == pygame.MOUSEMOTION and m.rel == (1, 2) and m.buttons == (1, 0, 0)
    assert gi.scroll_event(0, 1, (2, 2)).y == 1


def test_glfw_constants_match_the_real_module_when_present():
    glfw = pytest.importorskip("glfw")
    assert glfw.KEY_A == 65 and glfw.KEY_ENTER == 257 and glfw.KEY_F1 == 290 and glfw.KEY_KP_0 == 320
    assert glfw.KEY_LEFT_SHIFT == 340 and glfw.KEY_RIGHT_ALT == 346
    assert (glfw.MOD_SHIFT, glfw.MOD_CONTROL, glfw.MOD_ALT) == (1, 2, 4)
    assert (glfw.MOUSE_BUTTON_LEFT, glfw.MOUSE_BUTTON_RIGHT, glfw.MOUSE_BUTTON_MIDDLE) == (0, 1, 2)
    assert (glfw.RELEASE, glfw.PRESS, glfw.REPEAT) == (0, 1, 2)


@pytest.mark.parametrize("kind,chat,gui,kb,free,want", [
    ("key", True, True, True, True, "chat"),
    ("char", True, False, False, False, "chat"),
    ("key", False, True, True, False, "gui"),
    ("char", False, True, False, True, "gui"),
    ("key", False, True, False, False, "controls"),
    ("key", False, False, True, True, "controls"),
    ("mouse", True, True, False, True, "gui"),
    ("mouse", False, True, False, False, "controls"),
    ("mouse", False, False, False, True, "controls"),
])
def test_routing(kind, chat, gui, kb, free, want):
    assert gi.route_input(kind, chat, gui, kb, free) == want


def test_routing_rejects_unknown_kind():
    with pytest.raises(ValueError):
        gi.route_input("pad", False, False, False, False)


# -- review batch: pixel budget, total fingerprint, update never raises, fractional scroll -------------

def test_hostile_zoomed_rotated_tinted_layers_stay_inside_the_pass_budget():
    import time
    sheet = _sheet((200, 100, 50, 255), (256, 256))
    d = LayerDrawer(lambda name: sheet)
    store = {i: {"image": "a.png", "zoom": 16, "rotation": 0.5, "colors": (1, 1, 1, 0.5), "x": 10, "y": 10}
             for i in range(256)}
    surf = pygame.Surface((1280, 720), pygame.SRCALPHA)
    t0 = time.perf_counter()
    d.draw(surf, [store])
    took = time.perf_counter() - t0
    assert took < 0.05, took
    assert d.last_skipped > 0 and d.last_drawn + d.last_skipped == 256


def test_non_finite_and_huge_transform_values_are_rejected_or_clamped():
    sheet = _sheet((255, 255, 255, 255), (8, 8))
    d = LayerDrawer(lambda name: sheet)
    surf = pygame.Surface((64, 64), pygame.SRCALPHA)
    nan, inf = float("nan"), float("inf")
    d.draw(surf, [{0: {"image": "a.png", "zoom": nan, "x": 1, "y": 1},
                   1: {"image": "a.png", "rotation": inf, "x": 1, "y": 1},
                   2: {"image": "a.png", "zoom": 1e308, "x": 1, "y": 1}}])
    assert d.last_drawn + d.last_skipped == 3


def test_fingerprint_is_total_for_unhashable_record_values():
    d = LayerDrawer(lambda name: None)
    store = {0: {"text": ["x"]}, 1: {"image": {"a": 1}}, 2: {"poly": [[1], [2], [3]]},
             3: {"poly": [{}, {}, {}], "colors": [[1]]}, 4: {"x": {"k": [1]}, "part": [[1]]}}
    a = d.fingerprint([store])
    assert a == d.fingerprint([store])
    store[0]["text"] = ["y"]
    assert d.fingerprint([store]) != a


def test_overlay_update_never_raises_and_marks_dirty_once_logged():
    class Boom(LayerDrawer):
        def fingerprint(self, stores):
            raise TypeError("unhashable")

    clock = Clock()
    ov = Overlay(32, 32, clock=clock)
    d = Boom(lambda name: None)
    logs = []
    ov.on_error = logs.append
    for _ in range(3):
        clock.t += 1.0
        frame = ov.update(True, drawer=d, stores=[{0: {"text": "x"}}])
        assert frame.visible
    assert ov.errors >= 3 and len(logs) == 1


def test_fractional_scroll_accumulates_and_non_finite_is_ignored():
    acc = gi.ScrollAccumulator()
    got = [acc.event(0.0, 0.25, (1, 1)) for _ in range(3)]
    assert got == [None, None, None]
    ev = acc.event(0.0, 0.25, (1, 1))
    assert ev is not None and ev.y == 1 and ev.x == 0
    assert acc.event(float("nan"), float("inf"), (1, 1)) is None
    neg = gi.ScrollAccumulator()
    assert neg.event(-0.6, 0.0, (0, 0)) is None
    assert neg.event(-0.6, 0.0, (0, 0)).x == -1
    assert gi.scroll_event(float("nan"), float("nan"), (2, 2)) is None
