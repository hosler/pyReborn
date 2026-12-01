"""Text to RGBA pixels with pygame's font module (no window, no display needed)."""
from __future__ import annotations

from typing import Optional, Sequence, Tuple

from ..sanitize import clean_text

PLACEHOLDER = "?"
TEXT_LIMIT = 256
BLOCK_LINE_LIMIT = 200

_OUTLINE = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))
_fonts: dict = {}


def _font(size: int):
    import pygame
    if not pygame.font.get_init():
        pygame.font.init()
    font = _fonts.get(size)
    if font is None:
        font = _fonts[size] = pygame.font.Font(None, size)
    return font


def font(size: int):
    """The client's text font at ``size`` (shared with the launcher's drawing)."""
    return _font(size)


def _blank() -> Tuple[int, int, bytes]:
    return 1, 1, bytes(4)


def render_text(text: Optional[str], size: int = 22, color: Sequence[int] = (255, 255, 255),
                outline: bool = True) -> Tuple[int, int, bytes]:
    """(width, height, RGBA bytes, top row first) of ``text``, with a dark outline for legibility.

    Total: the text is sanitised and capped here (server strings reach this sink), and a draw
    failure falls back to a placeholder, then to one transparent pixel. It never raises.
    """
    clean = clean_text(text, TEXT_LIMIT) or " "
    for candidate in (clean, PLACEHOLDER):
        try:
            return _render_text(candidate, size, color, outline)
        except Exception:  # pygame refuses some strings; a label must never end the frame loop
            continue
    return _blank()


def _render_text(text: str, size: int, color: Sequence[int], outline: bool) -> Tuple[int, int, bytes]:
    import pygame
    font = _font(size)
    face = font.render(text, True, tuple(color[:3]))
    pad = 1 if outline else 0
    surf = pygame.Surface((face.get_width() + 2 * pad, face.get_height() + 2 * pad), pygame.SRCALPHA)
    if outline:
        shadow = font.render(text, True, (0, 0, 0))
        for dx, dy in _OUTLINE:
            surf.blit(shadow, (pad + dx, pad + dy))
    surf.blit(face, (pad, pad))
    return surf.get_width(), surf.get_height(), pygame.image.tobytes(surf, "RGBA")


def render_block(lines: Sequence[str], size: int = 20, color: Sequence[int] = (240, 240, 240),
                 background: Tuple[int, int, int, int] = (0, 0, 0, 140), padding: int = 6
                 ) -> Tuple[int, int, bytes]:
    """A panel of text lines on a translucent background (the HUD). Sanitises its lines."""
    import pygame
    font = _font(size)
    faces = []
    for line in list(lines)[:40]:
        try:
            faces.append(font.render(clean_text(line, BLOCK_LINE_LIMIT) or " ", True, tuple(color[:3])))
        except Exception:
            faces.append(font.render(PLACEHOLDER, True, tuple(color[:3])))
    width = max([f.get_width() for f in faces] + [1]) + 2 * padding
    height = sum(f.get_height() for f in faces) + 2 * padding
    surf = pygame.Surface((width, height), pygame.SRCALPHA)
    surf.fill(background)
    y = padding
    for f in faces:
        surf.blit(f, (padding, y))
        y += f.get_height()
    return width, height, pygame.image.tobytes(surf, "RGBA")
