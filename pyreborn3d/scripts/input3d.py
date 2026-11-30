"""The input state a 3D server's scripts read: held keys, mouse position and buttons.

Pure Python. glfw and pygame are never imported: the frame loop builds an :class:`InputSnapshot`
(plain data, key codes already Windows virtual-key numbers) and :meth:`ScriptInput.apply` takes it
once per frame. :func:`vk_from_glfw` translates glfw key numbers (its stable public API values,
written out below) for the frame loop.

Semantics, from the hosted 3D server's scripts and the 3D notes
(scratchpad/3d-client/hosted-server-scripts.md section 3.2):

* ``keydown2(code, true)`` reads HELD in 3D: the walker and free-camera scripts poll it on a timer
  and move while it is true. The 2D engine reads the second argument as "pressed this frame only"
  (``gs1_client/host_functions.py``); the 3D host answers from :meth:`ScriptInput.held` instead,
  whatever the second argument says.
* Key codes are Windows VK numbers (37-40 arrows, 33/34 Page Up/Down, 16 Shift, 27 Escape, 119 F8).
* ``mousescreenx``/``mousescreeny`` are pixels from the window origin; ``rightmousebutton`` is the
  right button held.
* While a text entry (chat line, GUI text field) has focus the scripts see no keys and no buttons,
  so typing into chat does not walk the player (as the 2D client clears ``keys_raw``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, Optional

# -- Windows virtual-key codes the 3D scripts use -------------------------------------------------
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12          # Alt
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21         # Page Up
VK_NEXT = 0x22          # Page Down
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_F1 = 0x70
VK_F8 = 0x77
VK_LSHIFT, VK_RSHIFT = 0xA0, 0xA1
VK_LCONTROL, VK_RCONTROL = 0xA2, 0xA3
VK_LMENU, VK_RMENU = 0xA4, 0xA5

#: Side-specific modifier codes also report the generic one (Windows does the same for
#: GetAsyncKeyState(VK_SHIFT)), so a script polling 16 sees either Shift key.
_GENERIC = {VK_LSHIFT: VK_SHIFT, VK_RSHIFT: VK_SHIFT, VK_LCONTROL: VK_CONTROL,
            VK_RCONTROL: VK_CONTROL, VK_LMENU: VK_MENU, VK_RMENU: VK_MENU}

#: GS1 ``keydown(i)`` control indices for the arrows (0 up, 1 left, 2 down, 3 right).
_DIRECTION_INDEX = {VK_UP: 0, VK_LEFT: 1, VK_DOWN: 2, VK_RIGHT: 3}

#: Held keys taken from one snapshot. A keyboard holds far fewer; the cap only bounds a bad caller.
MAX_HELD_KEYS = 64
#: Mouse coordinates are clamped to this many pixels either side of the origin.
MOUSE_LIMIT = 100_000.0

# glfw key numbers (glfw3.h, stable public API) -> VK.
_GLFW_TO_VK: Dict[int, int] = {
    32: VK_SPACE, 256: VK_ESCAPE, 257: VK_RETURN, 258: VK_TAB, 259: VK_BACK,
    260: VK_INSERT, 261: VK_DELETE, 262: VK_RIGHT, 263: VK_LEFT, 264: VK_DOWN, 265: VK_UP,
    266: VK_PRIOR, 267: VK_NEXT, 268: VK_HOME, 269: VK_END,
    335: VK_RETURN,                                     # keypad Enter
    340: VK_LSHIFT, 341: VK_LCONTROL, 342: VK_LMENU,
    344: VK_RSHIFT, 345: VK_RCONTROL, 346: VK_RMENU,
}
for _k in range(65, 91):            # letters: glfw and VK both use the upper-case ASCII code
    _GLFW_TO_VK[_k] = _k
for _k in range(48, 58):            # top-row digits
    _GLFW_TO_VK[_k] = _k
for _i in range(10):                # keypad digits: glfw 320..329, VK 0x60..0x69
    _GLFW_TO_VK[320 + _i] = 0x60 + _i
for _i in range(24):                # F1..F24: glfw 290..313, VK 0x70..0x87
    _GLFW_TO_VK[290 + _i] = VK_F1 + _i
del _k, _i


def vk_from_glfw(glfw_key: int) -> int:
    """The Windows VK code for a glfw key number, 0 when unmapped."""
    return _GLFW_TO_VK.get(int(glfw_key), 0)


@dataclass
class InputSnapshot:
    """One frame of input, as plain data. ``keys`` holds VK codes of the keys held now."""

    keys: Iterable[int] = ()
    mouse_x: float = 0.0
    mouse_y: float = 0.0
    left: bool = False
    middle: bool = False
    right: bool = False
    wheel: float = 0.0
    text_focus: bool = False           # a chat line or GUI text field has the keyboard
    window_width: int = 0              # 0 = leave the last known size
    window_height: int = 0


def _coord(value: float, old: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return old
    if not math.isfinite(v):
        return old
    return max(-MOUSE_LIMIT, min(MOUSE_LIMIT, v))


@dataclass
class ScriptInput:
    """What the scripts see. Updated only through :meth:`apply` (and :meth:`clear`)."""

    held_keys: FrozenSet[int] = frozenset()
    previous_keys: FrozenSet[int] = frozenset()
    mouse_x: float = 0.0
    mouse_y: float = 0.0
    left: bool = False
    middle: bool = False
    right: bool = False
    wheel: float = 0.0
    focused_elsewhere: bool = False
    window_width: int = 800
    window_height: int = 600
    _taken: int = field(default=0, repr=False)

    def apply(self, snap: Optional[InputSnapshot]) -> None:
        """Take one frame's snapshot. ``None`` keeps the last state (no new input this frame)."""
        if snap is None:
            return
        self.previous_keys = self.held_keys
        if snap.window_width > 0 and snap.window_height > 0:
            self.window_width = min(int(snap.window_width), 16384)
            self.window_height = min(int(snap.window_height), 16384)
        self.mouse_x = _coord(snap.mouse_x, self.mouse_x)
        self.mouse_y = _coord(snap.mouse_y, self.mouse_y)
        self.focused_elsewhere = bool(snap.text_focus)
        if self.focused_elsewhere:
            self.held_keys = frozenset()
            self.left = self.middle = self.right = False
            self.wheel = 0.0
            return
        keys = set()
        for code in snap.keys:
            if len(keys) >= MAX_HELD_KEYS:
                break
            try:
                vk = int(code)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 < vk < 256:
                keys.add(vk)
                generic = _GENERIC.get(vk)
                if generic is not None:
                    keys.add(generic)
        self.held_keys = frozenset(keys)
        self.left, self.middle, self.right = bool(snap.left), bool(snap.middle), bool(snap.right)
        self.wheel = _coord(snap.wheel, 0.0)
        self._taken += 1

    def clear(self) -> None:
        """Release everything (focus lost, session ended)."""
        self.previous_keys = self.held_keys = frozenset()
        self.left = self.middle = self.right = False
        self.wheel = 0.0

    def held(self, code: object) -> bool:
        """``keydown2(code, ...)`` in 3D: the key is held now."""
        try:
            return int(float(code)) in self.held_keys
        except (TypeError, ValueError, OverflowError):
            return False

    def pressed(self, code: object) -> bool:
        """The key went down since the previous snapshot."""
        try:
            vk = int(float(code))
        except (TypeError, ValueError, OverflowError):
            return False
        return vk in self.held_keys and vk not in self.previous_keys

    def direction_indices(self) -> FrozenSet[int]:
        """GS1 ``keydown(i)`` indices for the held arrows."""
        return frozenset(i for vk, i in _DIRECTION_INDEX.items() if vk in self.held_keys)

    @property
    def button_mask(self) -> float:
        """``mousebuttons``: left 1, middle 2, right 4."""
        return float(self.left) + 2.0 * self.middle + 4.0 * self.right
