"""Scripted input for ``--demo walk|orbit|chat``: drives an :class:`InputState` so a run needs no human.

Pure logic. ``drive`` is called once per frame with the time since the demo started; it sets held axes and, for
``chat``, plays a typing sequence through the same :class:`ChatEntry` the keyboard uses, returning the line when
the entry submits it.
"""
from __future__ import annotations

from typing import Optional

from .controls import InputState

DEMOS = ("walk", "orbit", "chat")
DEFAULT_SECONDS = 8.0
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

    def finished(self, t: float) -> bool:
        return t >= self.seconds

    def drive(self, inp: InputState, t: float) -> Optional[str]:
        """Apply the script at demo time ``t``; returns a submitted chat line, else None."""
        if self.finished(t):
            inp.release_all()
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
