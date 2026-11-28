"""GS2 host int conversions follow the reference's `static_cast<int>`: an
inf / NaN / out-of-range double yields INT_MIN, it does not raise
(src/TScriptMachine.cpp:3098-3111 for the machine's own casts)."""

from types import SimpleNamespace

import pytest

from pyreborn.gs2_client import ClientGS2
from pyreborn.gs2_client.registry import floor_int32

INT_MIN = -0x80000000
INF, NAN = float("inf"), float("nan")


def call(rt, name, args=(), obj=None):
    return rt.host.call_builtin(None, name, list(args), obj=obj)


@pytest.mark.parametrize("bad", [INF, -INF, NAN, 1e30])
def test_floor_int32_gives_int_min(bad):
    assert floor_int32(bad) == INT_MIN
    assert floor_int32(2.7) == 2 and floor_int32(-0.5) == -1


@pytest.mark.parametrize("bad", [INF, -INF, NAN])
def test_screen_calls_do_not_raise(bad):
    rt = ClientGS2(SimpleNamespace(player=SimpleNamespace(x=bad, y=bad),
                                   players={}))
    rt.game_shell = SimpleNamespace(camera=None)
    assert call(rt, "worldx", [bad, bad]) == INT_MIN
    assert call(rt, "worldy", [bad, bad]) == INT_MIN


def test_getmapx_getmapy_take_a_level_name():
    # TInitStatics.cpp:2103-2128: the level's column / row in the gmap, or -1.
    client = SimpleNamespace(player=SimpleNamespace(x=INF, y=INF), players={},
                             gmap_width=3,
                             gmap_grid={(0, 0): "a.nw", (2, 1): "B.nw"})
    rt = ClientGS2(client)
    assert (call(rt, "getmapx", ["b.nw"]), call(rt, "getmapy", ["b.nw"])) == (2, 1)
    assert call(rt, "getmapx", ["a.nw"]) == 0
    assert call(rt, "getmapx", ["nope.nw"]) == -1
    assert call(rt, "getmapy", []) == -1
    client.gmap_width = 0
    assert call(rt, "getmapx", ["a.nw"]) == -1


def test_format2_integer_conversions_follow_floor_script_index():
    # TFormat2_FormatParameters.cpp:7-14: +1e-4, truncate, -1 if negative and
    # inexact. 2.6 gives 2 (the old v+.5 rounding gave 3).
    rt = ClientGS2(SimpleNamespace(player=SimpleNamespace(), players={}))
    assert call(rt, "format2", ["%d", [2.6]]) == "2"
    assert call(rt, "format2", ["%d", [-2.6]]) == "-3"
    assert call(rt, "format2", ["%x", [255.99]]) == "ff"


def test_image_rect_test_clips_to_the_surface():
    import time
    import pygame
    surface = pygame.Surface((4, 4), pygame.SRCALPHA)
    surface.fill((0, 0, 0, 0))
    surface.set_at((1, 1), (255, 0, 0, 255))
    rt = ClientGS2(SimpleNamespace(player=SimpleNamespace(), players={}))
    rt.host._image_surface = lambda name: surface
    started = time.time()
    assert call(rt, "isimgrectangletransparent", ["x", -10**9, -10**9, 2 * 10**9, 2 * 10**9]) == 0.0
    assert call(rt, "isimgrectangletransparent", ["x", 2, 2, 10**9, 10**9]) == 1.0
    assert call(rt, "isimgrectangletransparent", ["x", 100, 100, 10**9, 10**9]) == 1.0
    assert time.time() - started < 2


@pytest.mark.parametrize("bad", [INF, -INF, NAN])
def test_player_attach_and_selectedweapon_with_bad_numbers(bad):
    rt = ClientGS2(SimpleNamespace(player=SimpleNamespace(), players={},
                                   weapons={"a": {}}))
    # first argument INT_MIN != 0: no attach, no raise
    call(rt, "attachplayertoobj", [bad, 3])
    rt.game_shell = SimpleNamespace(
        inventory_ui=SimpleNamespace(selected_weapon_idx=0,
                                     cursor_weapon_idx=0), camera=None)
    rt.globals_store["selectedweapon"] = bad  # INT_MIN is negative: ignored
    assert rt.game_shell.inventory_ui.selected_weapon_idx == 0


@pytest.mark.parametrize("bad", [INF, -INF, NAN])
def test_message_formatting_percent_c_and_d(bad):
    rt = ClientGS2(SimpleNamespace(player=SimpleNamespace(), players={}))
    for spec in ("%d", "%c", "%x"):
        call(rt, "format", [spec, bad])  # must not raise


# -- file-name helpers (TFileScripting.cpp:471-487, TFiles.cpp) ---------------

@pytest.mark.parametrize("name,arg,expected", [
    ("extractfilepath", "a/b/c.txt", "a/b/"),
    ("extractfilepath", "a\\b.txt", "a\\"),
    ("extractfilepath", "c.txt", ""),
    ("extractfilename", " a/b/c.TXT ", "c.TXT"),
    ("extractfilebase", "a/b/c.tar.gz", "c.tar"),
    ("extractfilebase", "a/b/noext", "noext"),
    ("extractfileext", "a/b/c.GANI", ".gani"),
    ("getextension", "a/b/c.PNG", ".png"),
    ("getextension", "a.b/c", ".b/c"),      # the scan ignores separators
    ("getextension", "noext", ""),
    ("getextension", "c%046Gani", ".gani"),  # an escaped dot
])
def test_file_name_helpers_follow_the_reference(name, arg, expected):
    assert call(ClientGS2(), name, [arg]) == expected
