"""Screen-space drawer for script-made image, text and polygon layers (offscreen).

The GS1 and GS2 engines keep one record per ``showimg``/``showtext``/``showpoly`` layer in a table
per owner (``gs1.weapon_imgs`` maps a program key to ``{index: record}``). The 2D client draws
them in :mod:`pyreborn.game.render_layers`; this module reads the same record fields but treats
every coordinate as a screen pixel, whatever the layer's band (an assumption of the 3D client:
there is no tile camera to project through).

Everything a script supplies is untrusted: text is cleaned and capped, image names must be plain
file names, sizes and coordinates are clamped, and the work per draw is bounded by count caps.
Pure pygame surface work; ``pygame.display`` is never touched.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pygame

from ..sanitize import clean_text, usable_asset_name

MAX_LAYERS = 256            # layer records drawn per pass, over all tables
MAX_TABLES = 64             # owner tables scanned per pass
MAX_POLY_VERTICES = 256
TEXT_MAX = 256              # characters of one text layer
COORD_LIMIT = 1.0e5         # pixels; farther than this is off-screen anyway
ZOOM_MIN, ZOOM_MAX = 0.05, 16.0
IMAGE_SIDE_MAX = 4096       # drawn pixels per side after zoom
TEXT_SIZE_MIN, TEXT_SIZE_MAX = 8, 96
TEXT_BASE_SIZE = 24         # px of a zoom-1 text layer (the C# client's fixed GUI-band size)
SURFACE_CACHE_MAX = 128

Record = Dict[str, Any]
ImageLoader = Callable[[str], Optional[pygame.Surface]]


class DefaultFonts:
    """Minimal font provider: pygame's built-in face at the asked size (``at``/``get``)."""

    _ROLE_SIZES = {"small": 14, "normal": 18, "large": 24}

    def __init__(self) -> None:
        self._cache: Dict[Tuple[int, bool], pygame.font.Font] = {}

    def at(self, size: int, bold: bool = False, path: Optional[str] = None) -> pygame.font.Font:
        if not pygame.font.get_init():
            pygame.font.init()
        key = (int(size), bool(bold))
        font = self._cache.get(key)
        if font is None:
            font = pygame.font.Font(None, key[0])
            font.set_bold(key[1])
            self._cache[key] = font
        return font

    def get(self, role: str) -> pygame.font.Font:
        return self.at(self._ROLE_SIZES.get(role, 16))


def _num(value: Any, default: float = 0.0, limit: float = COORD_LIMIT) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    return max(-limit, min(limit, out))


def _channel(value: float) -> int:
    return max(0, min(255, int(round(value * 255.0))))


def layer_colors(rec: Record) -> Optional[Tuple[float, ...]]:
    """(r, g, b, a) multipliers 0..1 of a layer, or None when the script never coloured it.

    Same rule as the 2D client: the packed ``colors`` tuple wins, else per-channel keys with 1.0 for
    the channels left alone.
    """
    colors = rec.get("colors")
    if colors:
        try:
            vals = [float(c) for c in colors][:4]
        except (TypeError, ValueError):
            return None
        while len(vals) < 4:
            vals.append(1.0)
        return tuple(vals)
    keys = ("red", "green", "blue", "alpha")
    if not any(k in rec for k in keys):
        return None
    return tuple(_num(rec.get(k, 1.0), 1.0, 1.0e3) for k in keys)


class LayerDrawer:
    """Draws layer tables onto a surface in screen pixels."""

    def __init__(self, load_image: ImageLoader, fonts: Any = None,
                 on_missing: Optional[Callable[[str], None]] = None) -> None:
        self._load_image = load_image
        self._fonts = fonts if fonts is not None else DefaultFonts()
        self._on_missing = on_missing
        self._asked: set = set()
        self._text_cache: Dict[tuple, pygame.Surface] = {}
        self.last_drawn = 0
        self.last_skipped = 0

    # -- selection ---------------------------------------------------------------

    @staticmethod
    def _ordered(stores: Iterable[Any]) -> List[Tuple[int, Any, Record]]:
        """Visible records of the first MAX_TABLES tables, at most MAX_LAYERS, in draw order.

        Within a table the order is (vis, index) like the 2D client; tables keep their own order.
        """
        out: List[Tuple[int, Any, Record]] = []
        for t, store in enumerate(stores):
            if t >= MAX_TABLES or len(out) >= MAX_LAYERS:
                break
            if not isinstance(store, dict):
                continue
            keyed = []
            for idx, rec in store.items():
                if isinstance(rec, dict) and rec.get("visible") is not False:
                    vis = rec.get("vis", 4)
                    keyed.append((vis if isinstance(vis, (int, float)) else 4, str(idx), idx, rec))
            keyed.sort(key=lambda k: (k[0], k[1]))
            for vis, _s, idx, rec in keyed:
                if len(out) >= MAX_LAYERS:
                    break
                out.append((t, idx, rec))
        return out

    def fingerprint(self, stores: Iterable[Any]) -> int:
        """A hash of what a draw would read, for change detection (bounded by the same caps)."""
        acc = []
        for t, idx, rec in self._ordered(stores):
            acc.append((t, str(idx), rec.get("image"), rec.get("text"), rec.get("x"), rec.get("y"),
                        rec.get("zoom"), rec.get("vis"), rec.get("rotation"), rec.get("style"),
                        rec.get("font"), repr(rec.get("colors")), repr(rec.get("part")),
                        tuple(rec["poly"][:MAX_POLY_VERTICES * 3]) if isinstance(rec.get("poly"), (list, tuple))
                        else None,
                        rec.get("red"), rec.get("green"), rec.get("blue"), rec.get("alpha")))
        return hash(tuple(acc))

    # -- drawing -----------------------------------------------------------------

    def draw(self, surf: pygame.Surface, stores: Iterable[Any]) -> int:
        """Draw every layer of ``stores`` (an iterable of {index: record} dicts); return the count drawn."""
        self.last_drawn = 0
        self.last_skipped = 0
        for _t, _idx, rec in self._ordered(stores):
            try:
                if rec.get("poly"):
                    ok = self._draw_poly(surf, rec)
                elif rec.get("image"):
                    ok = self._draw_image(surf, rec)
                elif rec.get("text"):
                    ok = self._draw_text(surf, rec)
                else:
                    ok = False          # gani layers and empty records: not drawn in 3D
            except (pygame.error, ValueError, TypeError, OverflowError):
                ok = False
            if ok:
                self.last_drawn += 1
            else:
                self.last_skipped += 1
        return self.last_drawn

    def _draw_image(self, surf: pygame.Surface, rec: Record) -> bool:
        name = rec.get("image")
        if not isinstance(name, str) or not usable_asset_name(name):
            return False
        sheet = self._load_image(name)
        if sheet is None:
            if self._on_missing is not None and name not in self._asked and len(self._asked) < 4096:
                self._asked.add(name)
                self._on_missing(name)
            return False
        part = rec.get("part")
        if isinstance(part, (list, tuple)) and len(part) >= 4:
            px, py, pw, ph = (int(_num(v, 0.0, 1.0e6)) for v in part[:4])
            area = pygame.Rect(px, py, pw, ph).clip(sheet.get_rect())
            if pw > 0 and ph > 0:
                if area.w <= 0 or area.h <= 0:
                    return False
                sheet = sheet.subsurface(area)
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, _num(rec.get("zoom") or 1.0, 1.0, ZOOM_MAX)))
        w = max(1, int(sheet.get_width() * zoom))
        h = max(1, int(sheet.get_height() * zoom))
        if w > IMAGE_SIDE_MAX or h > IMAGE_SIDE_MAX:
            return False
        out = sheet if (w, h) == sheet.get_size() else pygame.transform.scale(sheet, (w, h))
        colors = layer_colors(rec)
        if colors:
            out = out.copy()          # never recolour the host's shared sheet
            out.fill((_channel(colors[0]), _channel(colors[1]), _channel(colors[2]), 255),
                     special_flags=pygame.BLEND_RGB_MULT)
            if colors[3] < 1.0:
                out.fill((255, 255, 255, _channel(colors[3])), special_flags=pygame.BLEND_RGBA_MULT)
        x, y = _num(rec.get("x")), _num(rec.get("y"))
        rot = rec.get("rotation")
        if rot:
            rotated = pygame.transform.rotate(out, math.degrees(_num(rot, 0.0, 1.0e3)))
            x -= (rotated.get_width() - out.get_width()) / 2.0
            y -= (rotated.get_height() - out.get_height()) / 2.0
            out = rotated
        surf.blit(out, (int(x), int(y)))
        return True

    def _draw_text(self, surf: pygame.Surface, rec: Record) -> bool:
        text = clean_text(rec.get("text"), TEXT_MAX)
        if not text:
            return False
        style = rec.get("style", "")
        style = style if isinstance(style, str) else ""
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, _num(rec.get("zoom") or 1.0, 1.0, ZOOM_MAX)))
        size = max(TEXT_SIZE_MIN, min(TEXT_SIZE_MAX, int(TEXT_BASE_SIZE * zoom)))
        colors = layer_colors(rec)
        rgb = (_channel(colors[0]), _channel(colors[1]), _channel(colors[2])) if colors else (255, 255, 255)
        alpha = _channel(colors[3]) if colors else 255
        bold = "b" in style
        key = (text, size, bold, rgb)
        img = self._text_cache.get(key)
        if img is None:
            font = self._fonts.at(size, bold)
            img = font.render(text, True, rgb)
            shadow = font.render(text, True, (0, 0, 0))     # one-pixel outline for legibility
            plate = pygame.Surface((img.get_width() + 2, img.get_height() + 2), pygame.SRCALPHA)
            for dx, dy in ((0, 1), (2, 1), (1, 0), (1, 2)):
                plate.blit(shadow, (dx, dy))
            plate.blit(img, (1, 1))
            img = plate
            if len(self._text_cache) >= SURFACE_CACHE_MAX:
                self._text_cache.clear()
            self._text_cache[key] = img
        if alpha < 255:
            img = img.copy()
            img.fill((255, 255, 255, alpha), special_flags=pygame.BLEND_RGBA_MULT)
        x, y = _num(rec.get("x")), _num(rec.get("y"))
        if "c" in style:
            x -= img.get_width() / 2.0
            y -= img.get_height() / 2.0
        surf.blit(img, (int(x), int(y)))
        return True

    def _draw_poly(self, surf: pygame.Surface, rec: Record) -> bool:
        pts = rec.get("poly")
        if not isinstance(pts, (list, tuple)):
            return False
        stride = 3 if rec.get("poly_dim") == 3 else 2
        count = min(len(pts) // stride, MAX_POLY_VERTICES)
        if count < 3:
            return False
        points = [(int(_num(pts[i * stride])), int(_num(pts[i * stride + 1]))) for i in range(count)]
        colors = layer_colors(rec)
        col = ((_channel(colors[0]), _channel(colors[1]), _channel(colors[2]), _channel(colors[3]))
               if colors else (255, 255, 255, 255))
        if col[3] == 0:
            return False
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        box = pygame.Rect(min(xs), min(ys), max(1, max(xs) - min(xs)), max(1, max(ys) - min(ys)))
        box = box.clip(surf.get_rect())
        if box.w <= 0 or box.h <= 0:
            return False
        if col[3] == 255:
            pygame.draw.polygon(surf, col, points)
            return True
        # draw.polygon writes alpha instead of blending it: go through a temporary plate
        # no larger than the visible part of the polygon.
        plate = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.polygon(plate, col, [(px - box.x, py - box.y) for px, py in points])
        surf.blit(plate, box.topleft)
        return True
