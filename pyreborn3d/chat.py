"""Chat for the 3D client, pure logic: the one-line entry, the line sanitiser and the scrollback.

How chat travels (third-party/Graal_analysis/torque/3d-player-identity-420r6-2026-11-25.md and the
community guide, section 7.1 "What reaches a script in 3D"): a script's ``player.chat`` goes to every other 3D
client in the player's own object update (GameObject section 9, a pstring); typed chat goes over the TCP
side as in 2D. Nothing draws the own chat bubble (the 3D view shows no self name label or bubble), so the
scrollback is where the player sees the line they sent. The 2D chat line does not draw in the 3D view; the
scrollback here is our own HUD.
"""
from __future__ import annotations

import math
from collections import OrderedDict, deque
from typing import Deque, List, Optional, Tuple

from .sanitize import clean_text

#: Longest chat line sent. The earliest 3D client cut at 200 characters
#: (third-party/Graal_analysis/graal3d/client-behaviour.md, "Chat"); pygserver caps relayed chat at 200 too.
LINE_MAX = 200
#: Lines kept in the scrollback, and the longest nickname shown in front of one.
SCROLLBACK_LINES = 8
NICK_MAX = 24
#: A line leaves the scrollback this long after it arrived.
LINE_TTL_S = 30.0
#: How long the own object's chat field stays set after sending (the field is a bubble, not a log).
BUBBLE_S = 6.0
#: Most lines one sweep of the world may add (a flood of chat changes must not stall a frame).
MAX_NEW_PER_SWEEP = 16
#: Objects whose last chat text is remembered.
SEEN_MAX = 4096


def compose_line(text: object, limit: int = LINE_MAX) -> str:
    """A typed or received chat line as safe, single-line printable text of at most ``limit`` characters.

    Control and format characters go (including newline and tab), runs of spaces collapse and the ends are
    trimmed. A line that was cut ends in ``...`` as in the earliest client.
    """
    raw = clean_text(text, limit * 4 + 8)
    flat = " ".join(raw.split())
    if len(flat) <= limit:
        return flat
    return flat[:max(limit - 3, 0)].rstrip() + "..."


class ChatEntry:
    """The one-line entry at the bottom of the window: closed, or open with a buffer.

    ``open`` (Enter), ``insert`` (the glfw char callback), ``backspace``, ``submit`` (Enter) and ``cancel``
    (Esc). ``submit`` returns the sanitised line to send, or None when the buffer was empty; either way the
    entry closes. While open the caller feeds no movement.
    """

    def __init__(self, limit: int = LINE_MAX) -> None:
        self.limit = limit
        self.active = False
        self.buffer = ""

    def open(self) -> None:
        self.active = True
        self.buffer = ""

    def insert(self, text: object) -> None:
        if not self.active:
            return
        room = self.limit - len(self.buffer)
        if room <= 0:
            return
        flat = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
        self.buffer += clean_text(flat, room)

    def backspace(self) -> None:
        if self.active:
            self.buffer = self.buffer[:-1]

    def cancel(self) -> None:
        self.active = False
        self.buffer = ""

    def submit(self) -> Optional[str]:
        line = compose_line(self.buffer, self.limit) if self.active else ""
        self.cancel()
        return line or None

    def display(self) -> str:
        """The line as drawn: a prompt, the buffer and a caret."""
        return "> " + self.buffer + "_" if self.active else ""


class ChatLog:
    """The recent chat lines, newest last, as ``(arrived_at, text)``; bounded in count, length and age."""

    def __init__(self, lines: int = SCROLLBACK_LINES, ttl: float = LINE_TTL_S) -> None:
        self.ttl = ttl
        self.lines: Deque[Tuple[float, str]] = deque(maxlen=max(1, lines))
        self._seen: "OrderedDict[int, str]" = OrderedDict()   # the last chat text seen per index, oldest first

    def add(self, text: object, now: float, nick: object = "") -> None:
        body = compose_line(text)
        if not body:
            return
        who = compose_line(nick, NICK_MAX)
        self.lines.append((now, "%s: %s" % (who, body) if who else body))

    def observe(self, objects, now: float, skip_index: int = -1) -> int:
        """Add a line for every object whose chat field changed to a new non-empty text since the last sweep.

        ``objects`` maps index to something with ``nickname``, ``name`` and ``chat`` (the world's objects).
        An index that is gone is forgotten. Returns how many lines were added.
        """
        added = 0
        live = set()
        for index, obj in list(objects.items()):
            live.add(index)
            chat = getattr(obj, "chat", "") or ""
            prev = self._seen.get(index)
            if chat != prev:
                self._seen[index] = chat
                self._seen.move_to_end(index)
                if chat and index != skip_index and added < MAX_NEW_PER_SWEEP:
                    self.add(chat, now, getattr(obj, "nickname", "") or getattr(obj, "name", ""))
                    added += 1
        for index in [i for i in self._seen if i not in live]:
            del self._seen[index]
        while len(self._seen) > SEEN_MAX:
            # a bounded table: the oldest silent entry goes first (forgetting one cannot re-show a line), and only
            # when every entry holds a line, the oldest of those
            victim = next((i for i, text in self._seen.items() if not text), None)
            if victim is None:
                self._seen.popitem(last=False)
            else:
                del self._seen[victim]
        return added

    def visible(self, now: float) -> List[str]:
        """The lines still young enough, oldest first. A non-finite ``now`` shows nothing."""
        if not math.isfinite(now):
            return []
        return [text for at, text in self.lines if now - at <= self.ttl]
