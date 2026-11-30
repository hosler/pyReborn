"""The terrain chunk cache: one server's decoded chunks on disk, so a reconnect only fetches what changed.

Layout and stamp rule are the ones the notes document (third-party/Graal_analysis/torque/terrain-512.md
sections 3 and 4; scratchpad/3d-client/link-spec.md):

* ``<root>/heights<x>-<y>.dat`` (x and y decimal, no padding): the zlib-compressed canonical re-encoding of the
  chunk (mode 2, used materials ascending, larger-alpha material primary): what the client itself would save.
* The stamp of a chunk is ``crc32(canonical encoding) ^ 0xFFFFFFFF`` of THAT encoding, computed here from the
  decoded chunk, never taken from the file name or the server's own stamp field. The 256 stamps (0 = none) go
  in the terrain request, index ``y * 16 + x``; the server resends every chunk whose stamp differs.
* ``root`` lives under the per-server download directory (``<server cache>/levels3d/heights``). The notes'
  ``heights.info`` is the server's material list, fetched over TCP by the asset path; it is not a cache of ours.

The files are never trusted. A file is read only if it is a regular file (no symlink) of a bounded size, its
name matches exactly, it inflates within the cap, decodes, and re-encodes to a chunk whose bytes are stable;
anything else is dropped (and its file removed, since it can only be corrupt or planted). At most 256 files
and :data:`MAX_FILE_BYTES` each are ever read, so the directory costs at most 256 x 32 KiB. Writes are atomic
(temp file, then rename), mode 0600, and skipped when the stored stamp already equals the new one.
Every I/O error degrades to "no cache" for that chunk. Pure Python: no numpy, pygame or GL.
"""
from __future__ import annotations

import os
import re
import stat
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from reborn_protocol.link3d.bitstream import DecodeError
from reborn_protocol.link3d.terrain import TerrainChunk, chunk_stamp, decode_chunk, encode_chunk, inflate_chunk

CHUNKS_PER_SIDE = 16
MAX_FILE_BYTES = 32 * 1024         # a canonical chunk compresses to well under this
_NAME = re.compile(r"^heights(0|[1-9][0-9]?)-(0|[1-9][0-9]?)\.dat$")


def canonical(chunk: TerrainChunk) -> bytes:
    """The canonical inflated encoding of a chunk."""
    return encode_chunk(chunk)


def stamp_of(chunk: TerrainChunk) -> int:
    """The stamp the client reports for ``chunk``: its own re-encoding, as the notes define it."""
    return chunk_stamp(canonical(chunk))


class TerrainCache:
    def __init__(self, root: Optional[Path]) -> None:
        self.root = Path(root) if root is not None else None
        self.stamps: Dict[Tuple[int, int], int] = {}     # chunks known on disk (loaded or written this run)
        self.discarded = 0                               # files refused at load
        self.written = 0
        self.write_errors = 0

    @staticmethod
    def file_name(x: int, y: int) -> str:
        return "heights%d-%d.dat" % (x, y)

    # -- load -----------------------------------------------------------------------------------

    def load(self) -> Dict[Tuple[int, int], TerrainChunk]:
        """Every valid chunk on disk; invalid ones are dropped and counted."""
        out: Dict[Tuple[int, int], TerrainChunk] = {}
        self.stamps = {}
        if self.root is None:
            return out
        try:
            names = sorted(os.listdir(self.root))[:4096]
        except OSError:
            return out
        for name in names:
            m = _NAME.match(name)
            if m is None:
                continue                       # not ours: left alone
            x, y = int(m.group(1)), int(m.group(2))
            if x >= CHUNKS_PER_SIDE or y >= CHUNKS_PER_SIDE:
                continue
            chunk = self._read(self.root / name)
            if chunk is None:
                self.discarded += 1
                self._remove(self.root / name)
                continue
            out[(x, y)] = chunk
            self.stamps[(x, y)] = stamp_of(chunk)
        return out

    @staticmethod
    def _read(path: Path) -> Optional[TerrainChunk]:
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_FILE_BYTES:
                return None
            with open(path, "rb") as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                return None
            plain = inflate_chunk(data)
            if plain is None:
                return None
            chunk = decode_chunk(plain)
            if decode_chunk(encode_chunk(chunk)) is None:      # the re-encoding must decode as well
                return None
            return chunk
        except (OSError, DecodeError, ValueError, zlib.error, IndexError, OverflowError):
            return None

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    # -- the request ----------------------------------------------------------------------------

    def request_stamps(self) -> List[int]:
        """256 stamps for the terrain request, index ``y * 16 + x``; 0 where nothing is cached."""
        return [self.stamps.get((i % CHUNKS_PER_SIDE, i // CHUNKS_PER_SIDE), 0) for i in range(256)]

    # -- save -----------------------------------------------------------------------------------

    def store(self, x: int, y: int, chunk: TerrainChunk) -> bool:
        """Write the canonical form of a chunk the server sent. True when the file was (re)written."""
        if self.root is None or not (0 <= x < CHUNKS_PER_SIDE and 0 <= y < CHUNKS_PER_SIDE):
            return False
        try:
            plain = canonical(chunk)
        except (ValueError, IndexError, OverflowError):
            return False
        stamp = chunk_stamp(plain)
        if self.stamps.get((x, y)) == stamp:
            return False
        data = zlib.compress(plain)
        if len(data) > MAX_FILE_BYTES:
            return False
        path = self.root / self.file_name(x, y)
        tmp = self.root / (".%s.tmp" % path.name)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except OSError:
            self.write_errors += 1
            self._remove(tmp)
            return False
        self.stamps[(x, y)] = stamp
        self.written += 1
        return True


def terrain_cache_dir(host: str, port: int) -> Path:
    """``<per-server download cache>/levels3d/heights`` (not created here)."""
    from pyreborn.asset_paths import server_cache_dir
    return server_cache_dir(host, port) / "levels3d" / "heights"
