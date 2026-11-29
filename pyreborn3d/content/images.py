"""Image decoding for textures a server supplied, with the size checked before anything is decoded.

The dimensions come from the file header (PNG, GIF, JPEG), so a decompression bomb is refused
before pygame allocates its pixels. Formats the original client does not draw (16-bit PNG, BMP,
TGA, DDS) are not accepted either.
"""
from __future__ import annotations

import io
import re
import struct
from dataclasses import dataclass
from typing import Optional, Tuple

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_DIMENSION = 4096
MAX_PIXELS = 4096 * 2048           # decoded RGBA is at most 4 bytes each: 32 MiB
MAX_JPEG_STEPS = 4096              # segments looked at before a JPEG header is given up on
MAX_JPEG_SCAN = 1024 * 1024        # bytes of a JPEG looked at


class ImageError(ValueError):
    pass


@dataclass
class Image:
    width: int
    height: int
    rgba: bytes                    # top row first


_FF_RUN = re.compile(rb"\xff+")
_SOF = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF))


def _jpeg_size(data: bytes) -> Tuple[int, int, str]:
    """The size from the first start-of-frame segment, looked for within a fixed number of steps and bytes.

    ``bytes.find`` and a regular expression skip filler in C, so a file made of marker floods or
    0xFF runs cannot make this loop long: at most MAX_JPEG_STEPS iterations over the first
    MAX_JPEG_SCAN bytes.
    """
    limit = min(len(data), MAX_JPEG_SCAN)
    at = 2
    for _step in range(MAX_JPEG_STEPS):
        at = data.find(b"\xff", at, limit)
        if at < 0:
            break
        end = _FF_RUN.match(data, at, limit).end()      # type: ignore[union-attr]
        if end + 1 > limit:
            break
        marker = data[end]
        at = end + 1
        if marker in _SOF:
            if end + 8 > limit:
                break
            h, w = struct.unpack(">HH", data[end + 4:end + 8])
            return w, h, "jpeg"
        if marker == 0 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue                                    # stuffed byte, or a marker with no length
        if marker in (0xD9, 0xDA) or end + 3 > limit:
            break                                       # end of image / start of scan data: no frame header
        length = struct.unpack(">H", data[end + 1:end + 3])[0]
        if length < 2:
            break
        at = end + 1 + length
    raise ImageError("unsupported or unreadable image header")


def header_size(data: bytes) -> Tuple[int, int, str]:
    """(width, height, kind) from the file header; raises :class:`ImageError` for anything else."""
    if len(data) > MAX_FILE_BYTES:
        raise ImageError("file too large")
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 26 and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if data[24] == 16:
            raise ImageError("16-bit PNG")
        return w, h, "png"
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return w, h, "gif"
    if data[:2] == b"\xff\xd8":
        return _jpeg_size(data)
    raise ImageError("unsupported or unreadable image header")


def decode_image(data: bytes) -> Image:
    """Decode to RGBA; raises :class:`ImageError` on a bad or oversized file."""
    if len(data) > MAX_FILE_BYTES:
        raise ImageError("file too large")
    w, h, _kind = header_size(data)
    if not (0 < w <= MAX_DIMENSION and 0 < h <= MAX_DIMENSION and w * h <= MAX_PIXELS):
        raise ImageError("image dimensions out of range")
    import pygame
    try:
        surf = pygame.image.load(io.BytesIO(data))
        if surf.get_size() != (w, h):
            raise ImageError("header size disagrees with the decoded image")
        rgba = pygame.image.tobytes(surf, "RGBA", False)
    except pygame.error as exc:
        raise ImageError("undecodable image: %s" % exc)
    return Image(w, h, rgba)


def load_image(data: bytes) -> Optional[Image]:
    """:func:`decode_image` that returns None instead of raising."""
    try:
        return decode_image(data)
    except (ImageError, ValueError, MemoryError, OverflowError, struct.error):
        return None
