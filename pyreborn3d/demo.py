"""Scripted input for ``--demo walk|orbit|chat|script-walk``: drives the input so a run needs no human.

Pure logic. ``drive`` is called once per frame with the time since the demo started; it sets held axes and, for
``chat``, plays a typing sequence through the same :class:`ChatEntry` the keyboard uses, returning the line when
the entry submits it.

``script-walk`` drives nothing of the built-in controller: :meth:`DemoScript.script_keys` gives the keys (Windows
VK codes) the server's scripts see, through the same path the keyboard takes while scripts drive the control
object. It holds "up" (walk ahead), then "up" with "right" (the walker turns right and keeps walking), then
"up" again. The demo clock starts when scripts first drive the control object.

``gui-click`` (offscreen only) stands still, then once clicks the first button of the first visible script
window through the same input path the window client's mouse uses (:meth:`WindowScriptUI.click`).
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from .controls import VK_RIGHT, VK_UP, InputState

DEMOS = ("walk", "orbit", "chat", "script-walk", "gui-click")
SCRIPT_DEMOS = ("script-walk",)
#: script-walk: share of the demo spent walking ahead, then turning while walking; the rest walks ahead again.
SCRIPT_WALK_AHEAD = 0.45
SCRIPT_WALK_TURN = 0.75
#: gui-click: the share of the demo at which the first button of the first script window is clicked.
GUI_CLICK_AT = 0.55
DEFAULT_SECONDS = 8.0
#: A whole second of a demo counts as walking when the own object moved at least this far (world units).
WALKING_MIN_MOVE = 0.25
WALK_TURN = 0.35            # of the turn-key rate: a wide circle
ORBIT_TURN = 0.8
CHAT_LINES = ("hello from the chat demo", "can you see this line?")
#: (time, action) for the chat demo: open the entry, type the text, send it.
_CHAT_PLAN = ((1.0, 0), (1.3, 0), (1.6, 0), (4.0, 1), (4.3, 1), (4.6, 1))


class DemoScript:
    def __init__(self, mode: str, seconds: float = DEFAULT_SECONDS) -> None:
        if mode not in DEMOS:
            raise ValueError("demo must be one of %s" % ", ".join(DEMOS))
        self.mode = mode
        self.seconds = max(float(seconds), 0.5)
        self._done_steps = set()
        self._clicked = False

    def finished(self, t: float) -> bool:
        return t >= self.seconds

    @property
    def through_scripts(self) -> bool:
        """The demo's input goes to the server's scripts, not to the built-in controller."""
        return self.mode in SCRIPT_DEMOS

    def script_keys(self, t: Optional[float]) -> FrozenSet[int]:
        """The VK codes held at demo time ``t`` (None: the demo has not started)."""
        if not self.through_scripts or t is None or t < 0 or self.finished(t):
            return frozenset()
        f = t / self.seconds
        if SCRIPT_WALK_AHEAD <= f < SCRIPT_WALK_TURN:
            return frozenset((VK_UP, VK_RIGHT))
        return frozenset((VK_UP,))

    def click_due(self, t: Optional[float]) -> bool:
        """gui-click: True once, the first time ``t`` is past the click moment."""
        if self.mode != "gui-click" or self._clicked or t is None or t < self.seconds * GUI_CLICK_AT:
            return False
        self._clicked = True
        return True

    def drive(self, inp: InputState, t: float) -> Optional[str]:
        """Apply the script at demo time ``t``; returns a submitted chat line, else None."""
        if self.finished(t) or self.through_scripts:
            inp.release_all()
            return None
        if self.mode == "gui-click":
            inp.release_all()                        # stand still; the click goes through the GUI's own input
            return None
        if self.mode == "walk":
            f = t / self.seconds
            if f < 0.2:
                inp.set_move(forward=1.0, strafe=0.0, turn=0.0)          # walk straight ahead
            elif f < 0.4:
                inp.set_move(forward=0.0, strafe=1.0, turn=0.0)          # change direction: sidestep to the right
            elif f < 0.55:
                inp.set_move(forward=0.0, strafe=0.0, turn=ORBIT_TURN)   # stand still and orbit the camera
            elif f < 0.75:
                inp.set_move(forward=-1.0, strafe=0.0, turn=0.0)         # walk toward the camera
            else:
                inp.set_move(forward=1.0, strafe=0.0, turn=WALK_TURN)    # a wide circle
        elif self.mode == "orbit":
            inp.set_move(forward=0.0, turn=ORBIT_TURN)
        else:
            inp.set_move(forward=0.0, turn=0.25 if t < 4.0 else -0.25)
            return self._chat(inp, t)
        return None

    def _chat(self, inp: InputState, t: float) -> Optional[str]:
        for step, (when, which) in enumerate(_CHAT_PLAN):
            if t < when or step in self._done_steps:
                continue
            self._done_steps.add(step)
            kind = step % 3
            if kind == 0:
                inp.chat.open()
            elif kind == 1:
                inp.chat.insert(CHAT_LINES[which])
            else:
                return inp.chat.submit()
        return None


class DemoStats:
    """What a demo run produced, for the end-of-run line: script time per frame and distinct positions of the
    own object (as the server last placed it, and as drawn: the scripts' override when one is set)."""

    def __init__(self) -> None:
        self.script_ms: List[float] = []
        self._placed: set = set()
        self._drawn: set = set()
        self.first_t: Optional[float] = None
        self.last_t: float = 0.0
        #: Per whole second of the run: the distinct placed positions seen in it, and its first and
        #: last one (a second the object did not move in is standstill, not walking).
        self._seconds: Dict[int, List[Any]] = {}
        self._worst: Tuple[float, float] = (0.0, 0.0)       # (script seconds, seconds into the run)

    def frame(self, t: float, script_seconds: float, placed: Optional[Tuple[float, ...]],
              drawn: Optional[Tuple[float, ...]]) -> None:
        if self.first_t is None:
            self.first_t = t
        self.last_t = t
        self.script_ms.append(script_seconds * 1000.0)
        if script_seconds > self._worst[0]:
            self._worst = (script_seconds, t - self.first_t)
        if placed is not None:
            key = tuple(round(float(v), 4) for v in placed)
            self._placed.add(key)
            bucket = self._seconds.setdefault(int(t - self.first_t), [set(), key, key])
            bucket[0].add(key)
            bucket[2] = key
        if drawn is not None:
            self._drawn.add(tuple(round(float(v), 4) for v in drawn))

    def walking(self) -> Tuple[int, float]:
        """(whole seconds the object moved in, mean distinct placed positions per second over them).
        A second counts as walking when its last position is over :data:`WALKING_MIN_MOVE` from its
        first, so the standstill at the demo's start and end is left out."""
        counts = [len(b[0]) for b in self._seconds.values()
                  if math.dist(b[1][:2], b[2][:2]) >= WALKING_MIN_MOVE]
        return len(counts), (sum(counts) / len(counts) if counts else 0.0)

    def summary(self) -> str:
        span = max(self.last_t - (self.first_t or 0.0), 1e-6)
        if not self.script_ms:
            return "no frames"
        seconds, rate = self.walking()
        return ("%d frames over %.1f s (%.1f fps); script ms/frame median %.2f max %.2f (at %.1f s); distinct "
                "own positions placed %d (%.1f/s), drawn %d (%.1f/s); walking %d s at %.1f placed positions/s" % (
                    len(self.script_ms), span, len(self.script_ms) / span, statistics.median(self.script_ms),
                    max(self.script_ms), self._worst[1], len(self._placed), len(self._placed) / span,
                    len(self._drawn), len(self._drawn) / span, seconds, rate))
