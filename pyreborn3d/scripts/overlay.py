"""One offscreen RGBA surface for the script GUI and script layers of the 3D client.

pygame is used only as a surface and font library here: no display is ever initialised and no GL
call is made. The host asks :meth:`Overlay.update` once per frame; it redraws only when something
asked for it (an explicit :meth:`mark_dirty`, a changed layer table, a resize, or the heartbeat
while anything is visible) and never more often than :data:`MAX_HZ`. A later stage uploads
``OverlayFrame.pixels`` as a texture when ``changed`` is set.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional

import pygame

from .layers import LayerDrawer

MAX_HZ = 30.0
HEARTBEAT_SECONDS = 0.25        # redraw interval while something is visible and nothing asked
SIZE_MAX = 8192
REASON_LIMIT = 8                # reasons remembered for one pending redraw (diagnostics only)


@dataclass
class OverlayFrame:
    """Result of one :meth:`Overlay.update`.

    ``changed``: the texture must be re-uploaded (``pixels`` holds the new bytes).
    ``visible``: the overlay should be drawn at all this frame (False after the final clear).
    """
    changed: bool
    visible: bool
    pixels: Optional[bytes] = None


class Overlay:
    """Owns the surface, the dirty state and the redraw schedule."""

    def __init__(self, width: int, height: int, clock: Callable[[], float] = time.monotonic,
                 flip_for_gl: bool = True) -> None:
        self._clock = clock
        self._flip = flip_for_gl
        self.width = self.height = 0
        self.surface: pygame.Surface = pygame.Surface((1, 1), pygame.SRCALPHA)
        self._alloc(width, height)
        self._dirty = False
        self._reasons: List[str] = []
        self._last_draw: Optional[float] = None
        self._was_visible = False
        self._layer_print: Optional[int] = None
        self.redraws = 0
        self.errors = 0                                  # updates that failed and were absorbed
        self.on_error: Optional[Callable[[str], None]] = None
        self._error_logged = False

    # -- state ---------------------------------------------------------------------

    def _alloc(self, width: int, height: int) -> None:
        w = max(1, min(SIZE_MAX, int(width)))
        h = max(1, min(SIZE_MAX, int(height)))
        self.width, self.height = w, h
        self.surface = pygame.Surface((w, h), pygame.SRCALPHA)

    def mark_dirty(self, reason: str = "") -> None:
        """Ask for a redraw at the next allowed frame."""
        self._dirty = True
        if len(self._reasons) < REASON_LIMIT:
            self._reasons.append(str(reason)[:40])

    def resize(self, width: int, height: int) -> None:
        """New window size: reallocate the surface and redraw."""
        if (max(1, min(SIZE_MAX, int(width))), max(1, min(SIZE_MAX, int(height)))) == (self.width, self.height):
            return
        self._alloc(width, height)
        self.mark_dirty("resize")

    @property
    def pending(self) -> bool:
        return self._dirty

    # -- per frame ---------------------------------------------------------------------

    def update(self, visible: bool, gui: Any = None, drawer: Optional[LayerDrawer] = None,
               stores: Optional[Iterable[Any]] = None, fonts: Any = None,
               sprite_mgr: Any = None) -> OverlayFrame:
        """Advance one frame; never raises (see :meth:`_update`). A failure marks the overlay dirty, is
        counted in ``errors`` and logged once."""
        try:
            return self._update(visible, gui, drawer, stores, fonts, sprite_mgr)
        except Exception as exc:
            self.errors += 1
            self._dirty = True
            try:
                self._last_draw = self._clock()      # a failing redraw retries at MAX_HZ, not every frame
            except Exception:
                pass
            if not self._error_logged:
                self._error_logged = True
                text = "overlay update failed: %s: %s" % (type(exc).__name__, str(exc)[:200])
                (self.on_error or logging.getLogger(__name__).warning)(text)
            return OverlayFrame(False, bool(visible))

    def _update(self, visible: bool, gui: Any, drawer: Optional[LayerDrawer],
                stores: Optional[Iterable[Any]], fonts: Any, sprite_mgr: Any) -> OverlayFrame:
        """Advance one frame.

        ``visible``: whether anything would be drawn (a visible GUI root or any layer). When it is
        False the call costs nothing beyond one final clear after the last visible frame.
        ``stores`` are the layer tables (drawn first); ``gui`` is a GS2GuiManager (drawn on top).
        """
        now = self._clock()
        if not visible:
            if self._was_visible:
                self._was_visible = False
                self._dirty = False
                self._reasons.clear()
                self._layer_print = None
                self.surface.fill((0, 0, 0, 0))
                self._last_draw = now
                return OverlayFrame(True, False, self._pixels())
            self._dirty = False
            return OverlayFrame(False, False)
        if drawer is not None and stores is not None:
            tables = list(stores)
            print_ = drawer.fingerprint(tables)
            if print_ != self._layer_print:
                self._layer_print = print_
                self.mark_dirty("layers")
            stores = tables
        if not self._was_visible:
            self.mark_dirty("shown")
        last = self._last_draw
        heartbeat = last is None or now - last >= HEARTBEAT_SECONDS
        if not (self._dirty or heartbeat):
            return OverlayFrame(False, True)
        if last is not None and now - last < 1.0 / MAX_HZ:
            return OverlayFrame(False, True)          # capped; stays dirty for a later frame
        self._redraw(gui, drawer, stores, fonts, sprite_mgr)
        self._last_draw = now
        self._dirty = False
        self._reasons.clear()
        self._was_visible = True
        return OverlayFrame(True, True, self._pixels())

    def _redraw(self, gui: Any, drawer: Optional[LayerDrawer], stores: Optional[Iterable[Any]],
                fonts: Any, sprite_mgr: Any) -> None:
        self.redraws += 1
        self.surface.fill((0, 0, 0, 0))
        if drawer is not None and stores is not None:
            drawer.draw(self.surface, stores)
        if gui is not None:
            gui.render(self.surface, fonts, sprite_mgr)

    def _pixels(self) -> bytes:
        return pygame.image.tobytes(self.surface, "RGBA", self._flip)
