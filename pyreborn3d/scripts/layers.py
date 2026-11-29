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
IMAGE_SIDE_SURFACE_FACTOR = 2   # ... and at most this many surface widths/heights per side
MAX_PASS_PIXELS = 16_000_000    # pixels one draw pass may scale, recolour or rotate, over all layers
FINGERPRINT_FIELD_CHARS = 128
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


def _finite_value(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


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
        self.last_over_budget = 0
        self._spent = 0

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

    @staticmethod
    def _stable(value: Any) -> str:
        """A bounded, stable text of any record value (never raises, never hashes the value itself)."""
        try:
            if isinstance(value, (list, tuple)):
                value = list(value[:MAX_POLY_VERTICES * 3])
            elif isinstance(value, dict):
                value = sorted(((str(k), v) for k, v in list(value.items())[:64]), key=lambda kv: kv[0])
            return repr(value)[:FINGERPRINT_FIELD_CHARS * 8 if isinstance(value, list) else FINGERPRINT_FIELD_CHARS]
        except Exception:
            return "?"

    def fingerprint(self, stores: Iterable[Any]) -> int:
        """A hash of what a draw would read, for change detection (bounded by the same caps).

        Total: a record value of any type, however nested, only ever contributes its bounded text.
        """
        acc = []
        stable = self._stable
        keys = ("image", "text", "x", "y", "zoom", "vis", "rotation", "style", "font", "colors", "part",
                "poly", "red", "green", "blue", "alpha")
        for t, idx, rec in self._ordered(stores):
            acc.append((t, str(idx)[:64]) + tuple(stable(rec.get(k)) for k in keys))
        return hash(tuple(acc))

    # -- drawing -----------------------------------------------------------------

    def draw(self, surf: pygame.Surface, stores: Iterable[Any]) -> int:
        """Draw every layer of ``stores`` (an iterable of {index: record} dicts); return the count drawn."""
        self.last_drawn = 0
        self.last_skipped = 0
        self.last_over_budget = 0
        self._spent = 0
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
        raw_zoom, rot = rec.get("zoom") or 1.0, rec.get("rotation")
        if not _finite_value(raw_zoom) or (rot and not _finite_value(rot)):
            return False
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, _num(raw_zoom, 1.0, ZOOM_MAX)))
        w = max(1, int(sheet.get_width() * zoom))
        h = max(1, int(sheet.get_height() * zoom))
        sw_, sh_ = surf.get_size()
        if (w > IMAGE_SIDE_MAX or h > IMAGE_SIDE_MAX or w > IMAGE_SIDE_SURFACE_FACTOR * sw_
                or h > IMAGE_SIDE_SURFACE_FACTOR * sh_):
            return False
        colors = layer_colors(rec)
        x, y = _num(rec.get("x")), _num(rec.get("y"))
        if not rot:
            return self._blit_clipped(surf, sheet, int(x), int(y), w, h, colors)
        angle = _num(rot, 0.0, 1.0e3)
        c, sn = abs(math.cos(angle)), abs(math.sin(angle))
        cost = w * h + int((w * c + h * sn) * (w * sn + h * c))
        if not self._afford(cost):
            return False
        out = sheet if (w, h) == sheet.get_size() else pygame.transform.scale(sheet, (w, h))
        out = self._tint(out, colors)
        rotated = pygame.transform.rotate(out, math.degrees(angle))
        x -= (rotated.get_width() - out.get_width()) / 2.0
        y -= (rotated.get_height() - out.get_height()) / 2.0
        surf.blit(rotated, (int(x), int(y)))
        return True

    def _afford(self, cost: int) -> bool:
        if self._spent + cost > MAX_PASS_PIXELS:
            self.last_over_budget += 1
            return False
        self._spent += cost
        return True

    @staticmethod
    def _tint(img: pygame.Surface, colors: Optional[Tuple[float, ...]]) -> pygame.Surface:
        if not colors:
            return img
        img = img.copy()          # never recolour the host's shared sheet
        img.fill((_channel(colors[0]), _channel(colors[1]), _channel(colors[2]), 255),
                 special_flags=pygame.BLEND_RGB_MULT)
        if colors[3] < 1.0:
            img.fill((255, 255, 255, _channel(colors[3])), special_flags=pygame.BLEND_RGBA_MULT)
        return img

    def _blit_clipped(self, surf: pygame.Surface, sheet: pygame.Surface, x0: int, y0: int, w: int, h: int,
                      colors: Optional[Tuple[float, ...]]) -> bool:
        """Scale, tint and blit only the part of the (w x h) image that lands on the surface."""
        vis = pygame.Rect(x0, y0, w, h).clip(surf.get_rect())
        if vis.w <= 0 or vis.h <= 0:
            return True                      # fully off-screen: valid, nothing to draw
        if not self._afford(vis.w * vis.h):
            return False
        sw, sh = sheet.get_size()
        if (w, h) == (sw, sh):
            src = sheet.subsurface(pygame.Rect(vis.x - x0, vis.y - y0, vis.w, vis.h))
            out = src
        else:
            left, top = (vis.x - x0) * sw // w, (vis.y - y0) * sh // h
            right = min(sw, -(-(vis.right - x0) * sw // w))
            bottom = min(sh, -(-(vis.bottom - y0) * sh // h))
            src = sheet.subsurface(pygame.Rect(left, top, max(1, right - left), max(1, bottom - top)))
            out = pygame.transform.scale(src, vis.size)
        surf.blit(self._tint(out, colors), vis.topleft)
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
