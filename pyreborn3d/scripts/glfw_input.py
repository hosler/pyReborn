"""Translate glfw input to the pygame shapes the GS2 GUI manager consumes, and route it.

Pure tables and functions. glfw is never imported: the GLFW key, button, action and modifier
numbers are part of its stable public API and are written out below (the test suite checks them
against the real module when it is installed). pygame supplies only key constants and plain event
objects here; no display or event queue is touched.

glfw delivers a pressed key and the character it types separately. A printable key therefore
produces its pygame KEYDOWN from the character callback (:func:`char_event`, which carries the
text a field inserts) and not from the key callback, so typing is not seen twice; with Ctrl or Alt
held no character arrives, so :func:`key_event` emits the KEYDOWN itself.
"""
from __future__ import annotations

import math
from typing import Dict, Optional

import pygame

# glfw actions
RELEASE, PRESS, REPEAT = 0, 1, 2
# glfw modifier bits
MOD_SHIFT, MOD_CONTROL, MOD_ALT, MOD_SUPER, MOD_CAPS_LOCK, MOD_NUM_LOCK = 1, 2, 4, 8, 16, 32
# glfw mouse buttons -> pygame button numbers (1 left, 2 middle, 3 right)
_BUTTONS = {0: 1, 2: 2, 1: 3}

_KEYS: Dict[int, int] = {
    32: pygame.K_SPACE, 39: pygame.K_QUOTE, 44: pygame.K_COMMA, 45: pygame.K_MINUS,
    46: pygame.K_PERIOD, 47: pygame.K_SLASH, 59: pygame.K_SEMICOLON, 61: pygame.K_EQUALS,
    91: pygame.K_LEFTBRACKET, 92: pygame.K_BACKSLASH, 93: pygame.K_RIGHTBRACKET,
    96: pygame.K_BACKQUOTE,
    256: pygame.K_ESCAPE, 257: pygame.K_RETURN, 258: pygame.K_TAB, 259: pygame.K_BACKSPACE,
    260: pygame.K_INSERT, 261: pygame.K_DELETE, 262: pygame.K_RIGHT, 263: pygame.K_LEFT,
    264: pygame.K_DOWN, 265: pygame.K_UP, 266: pygame.K_PAGEUP, 267: pygame.K_PAGEDOWN,
    268: pygame.K_HOME, 269: pygame.K_END, 280: pygame.K_CAPSLOCK, 281: pygame.K_SCROLLLOCK,
    282: pygame.K_NUMLOCK, 283: pygame.K_PRINTSCREEN, 284: pygame.K_PAUSE,
    330: pygame.K_KP_PERIOD, 331: pygame.K_KP_DIVIDE, 332: pygame.K_KP_MULTIPLY,
    333: pygame.K_KP_MINUS, 334: pygame.K_KP_PLUS, 335: pygame.K_KP_ENTER, 336: pygame.K_KP_EQUALS,
    340: pygame.K_LSHIFT, 341: pygame.K_LCTRL, 342: pygame.K_LALT, 343: pygame.K_LSUPER,
    344: pygame.K_RSHIFT, 345: pygame.K_RCTRL, 346: pygame.K_RALT, 347: pygame.K_RSUPER,
    348: pygame.K_MENU,
}
for _c in range(ord("A"), ord("Z") + 1):                  # glfw letters are the upper-case ASCII code
    _KEYS[_c] = pygame.K_a + (_c - ord("A"))
for _c in range(10):
    _KEYS[ord("0") + _c] = pygame.K_0 + _c                # digits are ASCII
    _KEYS[320 + _c] = getattr(pygame, "K_KP%d" % _c)      # keypad 0..9
for _c in range(1, 16):                                   # F1..F15 (pygame's ceiling)
    _KEYS[289 + _c] = getattr(pygame, "K_F%d" % _c)
del _c

# keys whose character arrives through the char callback when no Ctrl/Alt is held
_PRINTABLE = {k for k, v in _KEYS.items()
              if k < 128 or 320 <= k <= 336 and k not in (335,)}

_MOD_BITS = ((MOD_SHIFT, pygame.KMOD_SHIFT), (MOD_CONTROL, pygame.KMOD_CTRL), (MOD_ALT, pygame.KMOD_ALT),
             (MOD_SUPER, pygame.KMOD_META), (MOD_CAPS_LOCK, pygame.KMOD_CAPS), (MOD_NUM_LOCK, pygame.KMOD_NUM))


def key_to_pygame(glfw_key: int) -> int:
    """The pygame key constant for a glfw key code, 0 when there is none."""
    return _KEYS.get(glfw_key, 0)


def mods_to_pygame(glfw_mods: int) -> int:
    """glfw modifier bits as the pygame KMOD bit mask."""
    out = 0
    for bit, kmod in _MOD_BITS:
        if glfw_mods & bit:
            out |= kmod
    return out


def button_to_pygame(glfw_button: int) -> int:
    """pygame mouse button number (1 left, 2 middle, 3 right), 0 for buttons the GUI ignores."""
    return _BUTTONS.get(glfw_button, 0)


def key_event(glfw_key: int, action: int, glfw_mods: int = 0) -> Optional["pygame.event.Event"]:
    """The pygame KEYDOWN/KEYUP for a glfw key callback, or None when nothing should be sent.

    Unknown keys give None. A printable key pressed or repeated without Ctrl/Alt gives None (its
    character arrives through :func:`char_event`).
    """
    key = key_to_pygame(glfw_key)
    if not key:
        return None
    mod = mods_to_pygame(glfw_mods)
    if action == RELEASE:
        return pygame.event.Event(pygame.KEYUP, key=key, unicode="", mod=mod, scancode=0)
    if action not in (PRESS, REPEAT):
        return None
    if glfw_key in _PRINTABLE and not glfw_mods & (MOD_CONTROL | MOD_ALT):
        return None
    return pygame.event.Event(pygame.KEYDOWN, key=key, unicode="", mod=mod, scancode=0)


def char_event(codepoint: int, glfw_mods: int = 0) -> Optional["pygame.event.Event"]:
    """The pygame KEYDOWN for a typed character (glfw char callback); None for control codes."""
    if not isinstance(codepoint, int) or codepoint < 32 or codepoint == 127 or codepoint > 0x10FFFF \
            or 0xD800 <= codepoint <= 0xDFFF:
        return None
    ch = chr(codepoint)
    key = pygame.K_a + (ord(ch.lower()) - ord("a")) if "a" <= ch.lower() <= "z" and ch.isascii() \
        else (_KEYS.get(ord(ch), 0) if ch.isascii() else 0)
    return pygame.event.Event(pygame.KEYDOWN, key=key, unicode=ch, mod=mods_to_pygame(glfw_mods),
                              scancode=0)


def mouse_button_event(glfw_button: int, action: int, pos) -> Optional["pygame.event.Event"]:
    """MOUSEBUTTONDOWN/UP at ``pos`` (already in overlay pixels); None for an unmapped button."""
    button = button_to_pygame(glfw_button)
    if not button or action not in (PRESS, RELEASE):
        return None
    kind = pygame.MOUSEBUTTONDOWN if action == PRESS else pygame.MOUSEBUTTONUP
    return pygame.event.Event(kind, pos=(int(pos[0]), int(pos[1])), button=button)


def mouse_motion_event(pos, rel=(0, 0), buttons=(False, False, False)) -> "pygame.event.Event":
    return pygame.event.Event(pygame.MOUSEMOTION, pos=(int(pos[0]), int(pos[1])),
                              rel=(int(rel[0]), int(rel[1])), buttons=tuple(int(bool(b)) for b in buttons))


def _finite(value) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def scroll_event(dx: float, dy: float, pos) -> Optional["pygame.event.Event"]:
    """MOUSEWHEEL: glfw's scroll offsets are signed like pygame's (up is positive y).

    Whole steps only (a stateless call truncates); None when nothing whole is left or a value is
    not finite. Use :class:`ScrollAccumulator` to keep a touchpad's fractional remainder.
    """
    return ScrollAccumulator().event(dx, dy, pos)


class ScrollAccumulator:
    """Per-axis fractional scroll: a touchpad sends 0.1-sized offsets that sum to whole wheel steps."""

    LIMIT = 1.0e4

    def __init__(self) -> None:
        self._x = 0.0
        self._y = 0.0

    def event(self, dx: float, dy: float, pos) -> Optional["pygame.event.Event"]:
        self._x = max(-self.LIMIT, min(self.LIMIT, self._x + _finite(dx)))
        self._y = max(-self.LIMIT, min(self.LIMIT, self._y + _finite(dy)))
        wx, wy = int(self._x), int(self._y)
        if not wx and not wy:
            return None
        self._x -= wx
        self._y -= wy
        return pygame.event.Event(pygame.MOUSEWHEEL, x=wx, y=wy, pos=(int(pos[0]), int(pos[1])))


def route_input(kind: str, chat_active: bool, gui_visible: bool, keyboard_captured: bool,
                cursor_free: bool) -> str:
    """Which consumer gets an input event: "chat", "gui" or "controls".

    ``kind`` is "key", "char" or "mouse". The chat entry takes keys and characters first. The GUI
    takes the mouse when it has a visible root and the cursor is free, and keys and characters
    when it has a visible root and either holds the keyboard (a focused text field) or the cursor
    is free. Everything else goes to the 3D controls; a host also passes a key the GUI did not
    consume on to the controls.
    """
    if kind in ("key", "char"):
        if chat_active:
            return "chat"
        if gui_visible and (keyboard_captured or cursor_free):
            return "gui"
        return "controls"
    if kind == "mouse":
        return "gui" if gui_visible and cursor_free else "controls"
    raise ValueError("unknown input kind %r" % (kind,))
