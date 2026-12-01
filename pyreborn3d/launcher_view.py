"""Drawing the launcher: a :class:`~pyreborn3d.launcher.View` into pixels with the client's own text renderer
(render/text.py, pygame's font module) over a plain gradient, and a tiny GL painter that shows them full window.

The pixel work (:func:`draw_view`) needs pygame but no GL and no window, so it is testable and used by the
offscreen run; :class:`Painter` needs a moderngl context. Neither is imported by ``import pyreborn3d``.
"""
from __future__ import annotations

from typing import Any, Optional, Tuple

from .launcher import View
from .render.text import font

BACKGROUND_TOP = (18, 26, 44)
BACKGROUND_BOTTOM = (6, 9, 18)
TEXT = (232, 236, 244)
DIM = (120, 128, 144)
TITLE = (150, 205, 255)
SELECTED_BG = (44, 84, 140)
OK = (120, 220, 140)
BAD = (255, 130, 120)
ACTIVE = (255, 214, 120)
HEADER = (170, 176, 196)
WARN = (255, 190, 90)
ROW_H = 30
MARGIN = 48


def max_rows(size: Tuple[int, int]) -> int:
    return max(4, (size[1] - 2 * MARGIN - 150) // ROW_H)


def _wrap(text: str, f: Any, width: int) -> list:
    lines, cur = [], ""
    for word in text.split(" "):
        trial = (cur + " " + word).strip()
        if f.size(trial)[0] <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    return lines + ([cur] if cur else [])


def draw_view(view: View, size: Tuple[int, int], pad_name: str = "") -> Tuple[int, int, bytes]:
    """(width, height, RGBA bytes with the top row first) of the launcher screen."""
    import pygame
    w, h = max(int(size[0]), 320), max(int(size[1]), 240)
    surf = pygame.Surface((w, h))
    for y in range(h):
        t = y / max(h - 1, 1)
        surf.fill(tuple(int(a + (b - a) * t) for a, b in zip(BACKGROUND_TOP, BACKGROUND_BOTTOM)), (0, y, w, 1))
    big, mid, small = font(44), font(26), font(20)
    surf.blit(big.render(view.title, True, TITLE), (MARGIN, MARGIN - 8))
    if pad_name:
        surf.blit(small.render("controller: " + pad_name, True, DIM), (w - MARGIN - 300, MARGIN))
    y = MARGIN + 52
    if view.more_above:
        surf.blit(small.render("... %d more above" % view.more_above, True, DIM), (MARGIN + 10, y - 4))
    y += 14
    label_w = int(w * 0.40)
    for row in view.rows:
        colour = {"header": HEADER, "hint": DIM, "ok": OK, "bad": BAD, "active": ACTIVE}.get(row.kind, TEXT)
        if row.dim:
            colour = DIM
        if row.selected:
            surf.fill(SELECTED_BG, (MARGIN - 8, y - 2, w - 2 * MARGIN + 16, ROW_H - 2))
        if row.kind == "header":
            surf.blit(small.render(row.label, True, colour), (MARGIN, y + 4))
        elif row.kind in ("hint", "bad") and not row.detail:
            lines = _wrap(row.label, mid, w - 2 * MARGIN)
            for i, line in enumerate(lines[:6]):
                surf.blit(mid.render(line, True, colour), (MARGIN, y + i * ROW_H))
            y += ROW_H * (min(len(lines), 6) - 1)
        else:
            label = row.label if mid.size(row.label)[0] <= label_w else row.label[:max(len(row.label) * label_w // mid.size(row.label)[0] - 1, 1)] + "~"
            surf.blit(mid.render(label, True, colour), (MARGIN, y))
            surf.blit(small.render(row.detail, True, colour if row.kind != "row" else (TEXT if not row.dim else DIM)),
                      (MARGIN + label_w + 12, y + 5))
        y += ROW_H
    if view.more_below:
        surf.blit(small.render("... %d more below" % view.more_below, True, DIM), (MARGIN + 10, y))
    base = h - MARGIN
    if view.footer:
        surf.blit(small.render(view.footer, True, DIM), (MARGIN, base))
    if view.warning:
        surf.blit(small.render(view.warning, True, WARN if "compile" in view.warning and "off" not in view.warning[:22] else DIM),
                  (MARGIN, base - 52))
    if view.note:
        surf.blit(mid.render(view.note, True, ACTIVE), (MARGIN, base - 28 - 24))
    return w, h, pygame.image.tobytes(surf, "RGBA")


_VERT = """#version 330
in vec2 in_pos;
out vec2 uv;
void main() { uv = vec2(in_pos.x * 0.5 + 0.5, 0.5 - in_pos.y * 0.5); gl_Position = vec4(in_pos, 0.0, 1.0); }
"""
_FRAG = """#version 330
uniform sampler2D tex;
in vec2 uv;
out vec4 colour;
void main() { colour = texture(tex, uv); }
"""


class Painter:
    """Uploads the launcher's pixels when they change and draws them over the whole target."""

    def __init__(self, ctx: Any) -> None:
        import numpy as np
        self.ctx = ctx
        self.prog = ctx.program(vertex_shader=_VERT, fragment_shader=_FRAG)
        self.vbo = ctx.buffer(np.array([-1, -1, 3, -1, -1, 3], dtype="f4").tobytes())
        self.vao = ctx.vertex_array(self.prog, [(self.vbo, "2f", "in_pos")])
        self.tex: Optional[Any] = None
        self._key: Any = None

    def paint(self, view: View, size: Tuple[int, int], fbo: Any, pad_name: str = "") -> None:
        import moderngl
        key = (view, tuple(size), pad_name)
        if key != self._key or self.tex is None:
            w, h, data = draw_view(view, size, pad_name)
            if self.tex is not None:
                self.tex.release()
            self.tex = self.ctx.texture((w, h), 4, data)
            self.tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            self._key = key
        fbo.use()
        self.ctx.viewport = (0, 0, size[0], size[1])
        self.ctx.disable(moderngl.DEPTH_TEST | moderngl.CULL_FACE | moderngl.BLEND)
        self.tex.use(0)
        self.prog["tex"].value = 0
        self.vao.render(moderngl.TRIANGLES)

    def release(self) -> None:
        if self.tex is not None:
            self.tex.release()
            self.tex = None
        self.vao.release()
        self.vbo.release()
        self.prog.release()
