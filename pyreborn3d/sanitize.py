"""Limits and cleaners for everything a 3D server sends. Pure Python, no graphics imports.

The client connects to servers nobody here controls, so every string and number that enters the
world model passes through this module once, and the text sinks run it again. The limits live
here, in one place.
"""
from __future__ import annotations

import math
import re
import unicodedata
from functools import lru_cache
from typing import Any, List, Sequence, Tuple

NAME_MAX = 64          # object name, nickname, class name, asset name
CHAT_MAX = 256
REASON_MAX = 200       # a close or rejection reason shown in the HUD
MATERIALS_MAX = 256    # names kept from a "setmaterials" text
MATERIAL_NAME_MAX = 64
MATERIALS_SCAN_BYTES = 65536   # prefix of a setmaterials payload that is read at all
TEXT_ENTRY_BYTES = 256  # per-entry bytes kept of a stored text message
POSITION_LIMIT = 1.0e6      # world units, per component
SCALE_LIMIT = 1.0e3         # per component, sign kept
FOV_MAX_DEGREES = 179
SQUARE_SIZE_MAX = 1024      # metres per terrain square
CHUNKS_PER_SIDE = 16

MAX_TEXTURES_PER_SHAPE = 128  # texture names one loaded shape may add to the session's requests
STEM_OK = re.compile(r"^[a-z0-9_.\-]{1,100}$")

Vec3 = Tuple[float, float, float]


def clean_text(value: Any, limit: int = NAME_MAX) -> str:
    """``value`` as printable text of at most ``limit`` characters.

    Bytes decode as UTF-8 (undecodable bytes dropped); control, format, surrogate, private-use and
    unassigned characters (NUL, newline, tab, DEL, C1 ...) are removed.
    """
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value[:limit * 4]).decode("utf-8", "ignore")
    elif not isinstance(value, str):
        value = "" if value is None else str(value)[:limit * 4]
    if len(value) > limit * 4:
        value = value[:limit * 4]
    out = [c for c in value if unicodedata.category(c)[0] != "C"]
    return "".join(out)[:limit]


def finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, float(value)))


def checked_vec3(new: Any, old: Vec3, limit: float) -> Vec3:
    """``new`` clamped to +-``limit`` per component; ``old`` when it is not three finite numbers."""
    try:
        if len(new) == 3 and all(finite(c) for c in new):
            return (clamp(new[0], limit), clamp(new[1], limit), clamp(new[2], limit))
    except TypeError:
        pass
    return old


def checked_angle(new: Any, old: float) -> float:
    return math.fmod(float(new), 2.0 * math.pi) if finite(new) else old


def checked_colour(new: Any, old: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    try:
        if len(new) == 4 and all(finite(c) for c in new):
            return tuple(max(0, min(255, int(c))) for c in new)  # type: ignore[return-value]
    except TypeError:
        pass
    return old


def parse_materials(message: Any) -> List[str]:
    """Names from a ``setmaterials`` text message: at most 256, each at most 64 characters.

    Only the first bytes of the payload are decoded, so a megabyte text costs no more than a
    short one.
    """
    data = message.data[:MATERIALS_SCAN_BYTES]
    names: List[str] = []
    for part in data.decode("latin-1").split(",", MATERIALS_MAX + 1):
        name = clean_text(part.strip(), MATERIAL_NAME_MAX)
        if name:
            names.append(name)
            if len(names) >= MATERIALS_MAX:
                break
    return names


def trimmed_message(message: Any) -> Any:
    """A copy of a TextMessage holding only truncated text (field text and a payload prefix)."""
    from dataclasses import replace
    return replace(message, s1=clean_text(message.s1, NAME_MAX), s2=clean_text(message.s2, NAME_MAX),
                   s3=clean_text(message.s3, NAME_MAX), data=bytes(message.data[:TEXT_ENTRY_BYTES]))


def usable_asset_name(name: str) -> bool:
    """A plain file name the server may name: printable ASCII, no path separators, no dot-dot."""
    return (0 < len(name) <= 128 and ".." not in name and "\\" not in name and "/" not in name
            and ":" not in name and all(32 <= ord(c) < 127 for c in name))


@lru_cache(maxsize=4096)
def image_key(name: str) -> str:
    """The lookup key for a texture name: lower case, no directory, no extension; '' if unusable."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return stem if STEM_OK.match(stem) and not stem.startswith(".") and ".." not in stem else ""


def texture_request_name(raw: object) -> str:
    """The name to ask a server for when a downloaded shape names a texture; '' if it is unusable.

    The name comes from INSIDE a hostile file, so it passes the same check as a server-named asset
    (printable ASCII, no path separator, no colon, no dot-dot, at most 128 characters) and then the
    stem rules of :func:`image_key`. The real client drops the image extension, lower-cases the name
    and asks for that bare stem (third-party/Graal_analysis/graal3d/community-guide.md section 5.4;
    ``lowerName`` and ``lookupTexturePath`` in graal3dengine/render/resources.cpp).
    """
    if not isinstance(raw, str):
        return ""
    name = raw.strip()
    return image_key(name) if usable_asset_name(name) else ""


def clamp_floats(values: Sequence[float], low: float, high: float) -> Tuple[float, ...]:
    return tuple(min(max(float(v), low), high) for v in values)
