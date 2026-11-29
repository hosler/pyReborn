"""Injectable host-input state for the GS2 GUI manager.

The manager used to read pygame's global mouse/keyboard/clock state in a
handful of places. A host with no pygame window (the 3D client) supplies its
own object with the same four methods; the default calls exactly the pygame
functions the manager always called, looked up at call time so tests that
patch `pygame.time.get_ticks` keep working.
"""
from __future__ import annotations

from typing import Tuple

import pygame


class PygameInputSource:
    """Default source: the global pygame state, unchanged behaviour."""

    def set_cursor_visible(self, visible: bool) -> None:
        pygame.mouse.set_visible(bool(visible))

    def mouse_pressed(self) -> Tuple[bool, ...]:
        return pygame.mouse.get_pressed()

    def key_mods(self) -> int:
        return pygame.key.get_mods()

    def mouse_pos(self) -> Tuple[int, int]:
        return pygame.mouse.get_pos()

    def ticks(self) -> int:
        return pygame.time.get_ticks()
