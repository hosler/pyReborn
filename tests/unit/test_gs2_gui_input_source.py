"""The GS2 GUI manager takes its pointer, modifier, cursor and clock state from an injectable source."""
import os
import sys

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pygame  # noqa: E402

from pyreborn.game.gs2_gui import GS2GuiManager  # noqa: E402
from pyreborn.game.gs2_gui.input_source import PygameInputSource  # noqa: E402
from pyreborn.game.gs2_gui.base import GuiControl  # noqa: E402
from pyreborn.game.gs2_gui.basic_controls import GuiButtonCtrl, GuiWindowCtrl  # noqa: E402
from pyreborn.game.gs2_gui.text_controls import GuiTextEditCtrl  # noqa: E402


class FakeInput:
    def __init__(self):
        self.visible = []
        self.buttons = (False, False, False)
        self.mods = 0
        self.pos = (0, 0)
        self.now = 0

    def set_cursor_visible(self, visible):
        self.visible.append(visible)

    def mouse_pressed(self):
        return self.buttons

    def key_mods(self):
        return self.mods

    def mouse_pos(self):
        return self.pos

    def ticks(self):
        return self.now


def _guard_pygame(monkeypatch):
    """Any read of pygame's global input state or clock fails the test."""
    def boom(*a, **k):
        raise AssertionError("global pygame state read")
    for mod, name in ((pygame.mouse, "get_pressed"), (pygame.mouse, "get_pos"),
                      (pygame.mouse, "set_visible"), (pygame.key, "get_mods"),
                      (pygame.time, "get_ticks")):
        monkeypatch.setattr(mod, name, boom)


def test_default_source_is_the_pygame_one():
    assert isinstance(GS2GuiManager().input_source, PygameInputSource)


def test_fake_source_drives_cursor_and_mods_and_wheel_pos(monkeypatch):
    _guard_pygame(monkeypatch)
    src = FakeInput()
    mgr = GS2GuiManager(input_source=src)
    mgr.set_cursor_on(False)
    assert src.visible == [False] and mgr.cursor_on is False
    src.mods = pygame.KMOD_SHIFT
    assert mgr._mouse_args((3, 4))[0] != 0.0
    src.pos = (5, 6)
    mgr._on_wheel(pygame.event.Event(pygame.MOUSEWHEEL, x=0, y=1))   # reads mouse_pos, no pygame
    src.now = 12345
    assert mgr.now_ms() == 12345


def test_window_drag_button_click_and_text_edit_without_pygame_state(monkeypatch):
    _guard_pygame(monkeypatch)
    src = FakeInput()
    mgr = GS2GuiManager(input_source=src)
    win = GuiWindowCtrl()
    win.x, win.y, win.width, win.height = 10, 10, 200, 100
    edit = GuiTextEditCtrl()
    edit.x, edit.y, edit.width, edit.height = 20, 40, 100, 20
    win.children.append(edit)
    edit.parent = win
    button = GuiButtonCtrl()
    button.x, button.y, button.width, button.height = 130, 40, 50, 20
    fired = []
    button.set("onaction", lambda *_a: fired.append(1))
    win.children.append(button)
    button.parent = win
    button._manager = mgr
    mgr.roots.append(win)
    win._manager = edit._manager = mgr
    assert isinstance(win, GuiControl)

    # drag the window by its title bar
    ev = pygame.event.Event
    pos0 = (50, 15)
    src.buttons = (True, False, False)
    mgr.handle_event(ev(pygame.MOUSEBUTTONDOWN, pos=pos0, button=1))
    mgr.handle_event(ev(pygame.MOUSEMOTION, pos=(80, 45), rel=(30, 30), buttons=(1, 0, 0)))
    mgr.handle_event(ev(pygame.MOUSEBUTTONUP, pos=(80, 45), button=1))
    src.buttons = (False, False, False)
    assert (win.x, win.y) == (40, 40)

    # click the button (window-local 130,40 -> canvas 170,80)
    mgr.click_point((180, 90))
    assert fired == [1]

    # click the field (it is at window-local 20,40 -> canvas 60,80), then type
    assert mgr.click_point((70, 90)) is True
    assert mgr.keyboard_captured
    for ch in "hi":
        mgr.press_key(ord(ch), ch)
    assert edit.text == "hi"
    mgr.press_key(pygame.K_BACKSPACE)
    assert edit.text == "h"


def test_render_blink_uses_the_source_clock(monkeypatch):
    _guard_pygame(monkeypatch)
    src = FakeInput()
    mgr = GS2GuiManager(input_source=src)
    edit = GuiTextEditCtrl()
    edit.x, edit.y, edit.width, edit.height = 0, 0, 100, 20
    mgr.roots.append(edit)
    edit._manager = mgr
    edit.focused = True
    surf = pygame.Surface((120, 40), pygame.SRCALPHA)
    src.now = 0
    assert edit.ticks_ms() == 0
    mgr.render(surf, None, None)
