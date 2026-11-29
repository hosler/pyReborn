"""Gamepad input for the 3D client, pure logic (no glfw import: the glfw calls are injected).

Built on glfw's gamepad API, so any controller glfw has a mapping for works; a PS5 (DualSense) is the target.
The six axes and fifteen buttons are glfw's standard gamepad layout (Cross is button 0 and Circle 1, Triangle 3,
L1/R1 4 and 5, Create 6, Options 7, PS 8, the sticks' clicks 9 and 10, the D-pad 11 to 14; the triggers are axes
4 and 5 and rest at -1). glfw's layout has no touchpad button, so the chat key is Create.

Nothing here was exercised against real hardware when it was written; it is built by construction and tested
with synthetic states.

Bindings (also in ``BINDINGS``):

=================  =================================================================
Left stick         move relative to the camera, analog (full tilt runs)
Right stick        orbit the camera (look in first person and the free camera)
Cross              jump
Triangle           cycle the camera mode
Circle             cancel (close the chat entry, release the mouse capture)
L1 / R1            zoom the orbit camera in / out
R2 (held)          run; in the free camera fly up (and boost)
L2 (held)          free camera: fly down
Options            show or hide the HUD
Create             open the chat entry
D-pad              unbound
=================  =================================================================
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

# glfw's standard gamepad layout.
BTN_CROSS, BTN_CIRCLE, BTN_SQUARE, BTN_TRIANGLE = 0, 1, 2, 3
BTN_L1, BTN_R1 = 4, 5
BTN_CREATE, BTN_OPTIONS, BTN_PS = 6, 7, 8
BTN_L3, BTN_R3 = 9, 10
BTN_DPAD_UP, BTN_DPAD_RIGHT, BTN_DPAD_DOWN, BTN_DPAD_LEFT = 11, 12, 13, 14
AXIS_LX, AXIS_LY, AXIS_RX, AXIS_RY, AXIS_L2, AXIS_R2 = range(6)
N_BUTTONS, N_AXES = 15, 6

DEAD_ZONE = 0.15
RUN_STICK = 0.95            # a left stick tilted this far (after the dead zone is rescaled out) runs
TRIGGER_PRESSED = 0.5       # a trigger (0 at rest .. 1 fully pressed) held past this counts as held
LOOK_YAW_DEG_PER_S = 140.0
LOOK_PITCH_DEG_PER_S = 90.0
ZOOM_STEP = 2.0             # zoom steps per L1 / R1 press (the keyboard's [ and ] use the same)
RESCAN_S = 1.0
MAX_JOYSTICKS = 16

BINDINGS = (
    ("Left stick", "move relative to the camera (full tilt runs)"),
    ("Right stick", "orbit the camera / look"),
    ("Cross", "jump"),
    ("Triangle", "cycle camera mode"),
    ("Circle", "cancel (close chat, release mouse)"),
    ("L1 / R1", "zoom in / out"),
    ("R2 held", "run; free camera: fly up"),
    ("L2 held", "free camera: fly down"),
    ("Options", "show or hide the HUD"),
    ("Create", "open chat"),
    ("D-pad", "unbound"),
)
UNBOUND_BUTTONS = (BTN_SQUARE, BTN_PS, BTN_L3, BTN_R3, BTN_DPAD_UP, BTN_DPAD_RIGHT, BTN_DPAD_DOWN, BTN_DPAD_LEFT)


def _axis(value: Any) -> float:
    """An axis value in [-1, 1]; non-finite or out-of-range values count as 0."""
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return v if math.isfinite(v) and abs(v) <= 1.0 + 1e-6 else 0.0


def _trigger(value: Any) -> float:
    """A trigger axis (-1 at rest .. 1 fully pressed) as 0 .. 1; a bad value reads as at rest."""
    return (float(value) + 1.0) / 2.0 if _is_axis(value) else 0.0


def _is_axis(value: Any) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(v) and abs(v) <= 1.0 + 1e-6


def stick(x: Any, y: Any, dead_zone: float = DEAD_ZONE) -> Tuple[float, float]:
    """A stick through a radial dead zone: nothing inside it, then rescaled so the magnitude starts at 0 just
    outside the zone and reaches 1 at full tilt (a diagonal is capped at magnitude 1)."""
    fx, fy = _axis(x), _axis(y)
    m = math.hypot(fx, fy)
    if m <= dead_zone:
        return 0.0, 0.0
    scaled = (min(m, 1.0) - dead_zone) / (1.0 - dead_zone)
    return fx / m * scaled, fy / m * scaled


@dataclass(frozen=True)
class GamepadState:
    """One reading: six axes and fifteen buttons in glfw's standard layout."""

    axes: Tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, -1.0, -1.0)
    buttons: Tuple[int, ...] = (0,) * N_BUTTONS

    @classmethod
    def from_glfw(cls, raw: Any) -> Optional["GamepadState"]:
        """From glfw's ``(buttons, axes)`` result (None when glfw had no state); short sequences are padded."""
        if raw is None:
            return None
        try:
            buttons, axes = list(raw.buttons), list(raw.axes)
        except (AttributeError, TypeError):
            try:
                buttons, axes = list(raw[0]), list(raw[1])
            except (TypeError, IndexError):
                return None
        axes = (axes + [0.0, 0.0, 0.0, 0.0, -1.0, -1.0][len(axes):])[:N_AXES]
        buttons = (buttons + [0] * N_BUTTONS)[:N_BUTTONS]
        return cls(tuple(axes), tuple(1 if b else 0 for b in buttons))

    def pressed(self, button: int) -> bool:
        return 0 <= button < len(self.buttons) and bool(self.buttons[button])


@dataclass
class PadFrame:
    """What one poll asks for. Movement is analog; the ``*`` flags fired on a press edge this frame."""

    forward: float = 0.0
    strafe: float = 0.0
    vertical: float = 0.0
    run: bool = False
    jump: bool = False
    d_yaw: float = 0.0           # radians this frame
    d_pitch: float = 0.0
    zoom: float = 0.0            # steps, positive away
    cycle_camera: bool = False
    cancel: bool = False
    toggle_hud: bool = False
    open_chat: bool = False

    @property
    def active(self) -> bool:
        """True when the controller is being used this frame (any stick off its dead zone, any control)."""
        return bool(self.forward or self.strafe or self.vertical or self.run or self.jump or self.d_yaw
                    or self.d_pitch or self.zoom or self.cycle_camera or self.cancel or self.toggle_hud
                    or self.open_chat)


class GamepadMapper:
    """Turns :class:`GamepadState` readings into :class:`PadFrame` values; remembers the last buttons so a press
    fires once."""

    def __init__(self, invert_y: bool = False, dead_zone: float = DEAD_ZONE) -> None:
        self.invert_y = invert_y
        self.dead_zone = dead_zone
        self._held: Optional[Tuple[int, ...]] = (0,) * N_BUTTONS

    def reset(self) -> None:
        """Forget the held buttons (a new device, or the old one left). The next state only seeds them, so a
        button that is still down does not fire again as a new press."""
        self._held = None

    def map(self, state: Optional[GamepadState], dt: float, free_camera: bool = False) -> PadFrame:
        frame = PadFrame()
        if state is None:
            self.reset()
            return frame
        dt = dt if isinstance(dt, (int, float)) and math.isfinite(dt) and dt > 0 else 0.0
        axes = state.axes
        get = lambda i: axes[i] if i < len(axes) else 0.0   # noqa: E731
        lx, ly = stick(get(AXIS_LX), get(AXIS_LY), self.dead_zone)
        frame.strafe, frame.forward = lx, -ly                # stick up is -1 on glfw's Y
        mag = math.hypot(lx, ly)
        r2 = _trigger(get(AXIS_R2))
        l2 = _trigger(get(AXIS_L2))
        r2_held, l2_held = r2 > TRIGGER_PRESSED, l2 > TRIGGER_PRESSED
        frame.run = mag >= RUN_STICK or r2_held
        if free_camera:
            frame.vertical = (1.0 if r2_held else 0.0) - (1.0 if l2_held else 0.0)
        rx, ry = stick(get(AXIS_RX), get(AXIS_RY), self.dead_zone)
        frame.d_yaw = math.radians(LOOK_YAW_DEG_PER_S) * rx * dt
        frame.d_pitch = math.radians(LOOK_PITCH_DEG_PER_S) * (ry if self.invert_y else -ry) * dt
        frame.jump = state.pressed(BTN_CROSS)
        now_held = tuple(1 if state.pressed(b) else 0 for b in range(N_BUTTONS))
        held = now_held if self._held is None else self._held
        edge = lambda b: state.pressed(b) and not held[b]   # noqa: E731
        frame.cycle_camera = edge(BTN_TRIANGLE)
        frame.cancel = edge(BTN_CIRCLE)
        frame.toggle_hud = edge(BTN_OPTIONS)
        frame.open_chat = edge(BTN_CREATE)
        frame.zoom = (ZOOM_STEP if edge(BTN_R1) else 0.0) - (ZOOM_STEP if edge(BTN_L1) else 0.0)
        self._held = now_held
        return frame


def merge_into(inp: Any, frame: PadFrame) -> List[str]:
    """Add the controller's frame to the keyboard and mouse input already written to ``inp`` (either can drive at
    any time). Returns the app-level actions the input state cannot do itself: ``"open_chat"`` and ``"cancel"``.

    While the chat entry is open the sticks and triggers move nothing (the input state zeroes its axes then) and
    only Circle (close the entry) acts.
    """
    chatting = inp.chat.active
    inp.set_move(forward=max(-1.0, min(1.0, inp.forward + frame.forward)),
                 strafe=max(-1.0, min(1.0, inp.strafe + frame.strafe)),
                 vertical=max(-1.0, min(1.0, inp.vertical + frame.vertical)))
    inp.run = inp.run or frame.run
    inp.jump = inp.jump or frame.jump
    actions: List[str] = []
    if frame.cancel:
        actions.append("cancel")
    if chatting:
        return actions
    inp.add_look(frame.d_yaw, frame.d_pitch)
    if frame.zoom:
        inp.add_zoom(frame.zoom)
    if frame.cycle_camera:
        inp.request_cycle_camera()
    if frame.toggle_hud:
        inp.toggle_hud()
    if frame.open_chat:
        actions.append("open_chat")
    return actions


@dataclass
class GamepadSelector:
    """Finds and reads the first joystick that has a gamepad mapping, with the glfw functions injected.

    ``present(jid)``, ``is_gamepad(jid)``, ``state(jid)`` (glfw's ``(buttons, axes)`` or None) and optionally
    ``name(jid)``. :meth:`poll` is called once per frame; the presence scan runs about once per second, so a
    controller plugged in or removed mid-session is noticed. Joysticks without a mapping (laptop touchpads) are
    ignored. Nothing here raises when a device disappears between calls.
    """

    present: Callable[[int], Any]
    is_gamepad: Callable[[int], Any]
    state: Callable[[int], Any]
    name: Optional[Callable[[int], Any]] = None
    rescan_s: float = RESCAN_S
    jid: Optional[int] = None
    device_name: str = ""
    _scan_at: float = field(default=-1e9, repr=False)

    def _drop(self) -> None:
        self.jid, self.device_name = None, ""

    def _scan(self) -> None:
        for jid in range(MAX_JOYSTICKS):
            try:
                if self.present(jid) and self.is_gamepad(jid):
                    self.jid = jid
                    try:
                        raw = self.name(jid) if self.name is not None else ""
                    except Exception:
                        raw = ""
                    self.device_name = str(raw or "gamepad")[:48].encode("ascii", "replace").decode("ascii")
                    return
            except Exception:
                continue
        self._drop()

    def poll(self, now: float) -> Optional[GamepadState]:
        """The current reading of the active gamepad, or None when there is none."""
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            return None
        if now - self._scan_at >= self.rescan_s:
            self._scan_at = now
            if self.jid is not None:
                try:
                    still = bool(self.present(self.jid)) and bool(self.is_gamepad(self.jid))
                except Exception:
                    still = False
                if not still:
                    self._drop()
            if self.jid is None:
                self._scan()
        if self.jid is None:
            return None
        try:
            reading = GamepadState.from_glfw(self.state(self.jid))
        except Exception:
            reading = None
        if reading is None:
            self._drop()
            self._scan_at = now          # look again at the next scan, not every frame
        return reading

    @classmethod
    def for_glfw(cls, glfw: Any) -> "GamepadSelector":
        return cls(present=glfw.joystick_present, is_gamepad=glfw.joystick_is_gamepad,
                   state=glfw.get_gamepad_state, name=getattr(glfw, "get_gamepad_name", None))


#: Key-hint lines with controller glyph names, per camera mode.
PAD_HINTS = {
    "third": "L stick move   R stick orbit   L1/R1 zoom   Cross jump   Triangle camera   Create chat   Options HUD",
    "first": "L stick move   R stick turn   Cross jump   Triangle camera   Create chat   Options HUD",
    "free": "L stick fly   R stick look   R2 up   L2 down   Triangle camera   Create chat   Options HUD",
}
