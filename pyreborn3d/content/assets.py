"""Finds, reads and decodes the shape and image files a session has cached, off the frame thread.

The session's TCP side drops downloaded files into one cache directory per server. This store
looks names up there case-insensitively, reads the ones a renderer asked for and decodes them
within hard limits, all on ONE worker thread with a bounded request queue and a bounded queue of
finished results. The frame thread only calls :meth:`AssetStore.want` (a lock and a set insert) and
:meth:`AssetStore.take` (a lock and a pop), then uploads what it took to the GPU under its own
time budget. Nothing here touches GL.

Every file is hostile. Beyond the per-file limits in the parsers, a session has a budget of total
parse seconds for shapes and another for images; once one is spent, further files of that kind
count as failed without being read (the object stays a box). A request that nothing has asked for
within WANT_TTL_S (the renderer re-asks every frame while it still needs the name) is dropped, and
so is a finished result nobody took in that time. A file that is missing is looked for again later;
one that fails to parse is counted and never retried by the caller.

Lookups are by kind. A shape is its exact lower-cased file name, with a shape extension. An image is
found by stem among IMAGE_EXTENSIONS in that order, then as an extensionless file of exactly that
name; the cache's own bookkeeping (``index.json``) is never a candidate for either.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from ..sanitize import MAX_TEXTURES_PER_SHAPE, STEM_OK as _STEM_OK, image_key, texture_request_name
from .images import Image, load_image
from .dts import load_dts
from .three_ds import MAX_FILE_BYTES as MAX_SHAPE_BYTES, Shape3D, load_3ds

KIND_SHAPE = "shape"
KIND_IMAGE = "image"
MAX_QUEUE = 256
MAX_DONE = 4                     # finished results waiting for the frame thread (an image can be 32 MiB)
MAX_LISTING = 20000
MAX_IMAGE_BYTES = 8 * 1024 * 1024
RELIST_S = 1.0
RETRY_MISSING_S = 2.0            # a missing file is looked for again after this (a file the session stores skips it)
MAX_ARRIVALS = 256
WANT_TTL_S = 5.0
FRAME_BUDGET_S = 0.008
SHAPE_PARSE_BUDGET_S = 20.0      # session total; real files take 1 to 30 ms each
IMAGE_PARSE_BUDGET_S = 40.0
WORKER_PAUSE_S = 0.002           # between files, so the frame thread gets the interpreter
SHAPE_EXTENSIONS = (".3ds", ".dts")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif")
_Item = Tuple[str, str]
_MISSING = object()


def shape_texture_names(shape: Shape3D, limit: int = MAX_TEXTURES_PER_SHAPE) -> List[str]:
    """Request names for the textures a shape's drawn parts use: usable, distinct, biggest part first,
    at most ``limit``. A material no part uses is not asked for."""
    weight: Dict[int, int] = {}
    for part in shape.parts:
        weight[part.material] = weight.get(part.material, 0) + len(part.indices)
    out: List[str] = []
    for index in sorted(weight, key=lambda i: (-weight[i], i)):
        if len(out) >= limit:
            break
        if 0 <= index < len(shape.materials):
            key = texture_request_name(shape.materials[index].texture)
            if key and key not in out:
                out.append(key)
    return out


def shape_key(name: str) -> str:
    """The lookup key for a shape file name (lower case, plain file name); '' if unusable."""
    base = name.strip().lower()
    return base if _STEM_OK.match(base) and not base.startswith(".") and ".." not in base else ""


class AssetStore:
    def __init__(self, directory: Optional[Path]) -> None:
        self.directory = Path(directory) if directory else None
        self.shapes_loaded = self.shapes_failed = self.images_loaded = self.images_failed = 0
        self.shapes_skipped = 0          # failed without a parse because the session's shape budget was spent
        self.shape_parse_s = self.image_parse_s = 0.0
        self.shape_budget_s = SHAPE_PARSE_BUDGET_S
        self.image_budget_s = IMAGE_PARSE_BUDGET_S
        self._cond = threading.Condition()
        self._requests: Deque[_Item] = deque()
        self._wanted: Dict[_Item, float] = {}       # queued or in flight -> when it was last asked for
        self._missing_until: Dict[_Item, float] = {}
        self._done: Deque[Tuple[_Item, Optional[object], float]] = deque()
        self._inflight: Optional[_Item] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        # worker-thread state
        self._by_name: Dict[str, str] = {}
        self._images: Dict[str, Dict[str, str]] = {}
        self._listed_at = -1e9
        self._relist_now = False
        self._arrivals: Dict[str, float] = {}      # key (lower-cased name and its stem) -> when it was stored

    # -- frame-thread side ----------------------------------------------------

    def want(self, kind: str, key: str) -> None:
        """Ask for a file; asking again keeps the request alive. Never blocks on I/O."""
        if not key:
            return
        item = (kind, key)
        now = time.monotonic()
        with self._cond:
            if self._closed:
                return
            if item in self._wanted:
                self._wanted[item] = now
                return
            if len(self._wanted) >= MAX_QUEUE:
                return
            self._wanted[item] = now
            self._requests.append(item)
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="pyreborn3d-assets", daemon=True)
                self._thread.start()
            self._cond.notify()

    def file_arrived(self, name: str) -> None:
        """The session stored ``name`` (a file it downloaded): a request that found nothing for it is looked at
        again now instead of after RETRY_MISSING_S, and the directory is listed afresh. Names nobody asked for
        change nothing. Never blocks on I/O."""
        low = name.strip().lower() if isinstance(name, str) else ""
        if not low:
            return
        keys = {low, image_key(low)} - {""}
        now = time.monotonic()
        with self._cond:
            if self._closed:
                return
            if len(self._arrivals) >= MAX_ARRIVALS:
                self._arrivals.clear()
            for key in keys:
                self._arrivals[key] = now
            woke = [item for item in self._missing_until if item[1] in keys]
            for item in woke:
                del self._missing_until[item]
            if woke or any(item[1] in keys for item in self._requests):
                self._relist_now = True
                self._cond.notify()

    @property
    def busy(self) -> bool:
        """True while a request has not been looked for yet or a result waits to be taken (names with no
        file are not counted)."""
        with self._cond:
            return bool(self._inflight or self._done
                        or any(item not in self._missing_until for item in self._requests))

    @property
    def pending(self) -> int:
        with self._cond:
            return len(self._requests) + len(self._done) + (1 if self._inflight else 0)

    def take(self) -> Optional[Tuple[str, str, Optional[object]]]:
        """One finished ``(kind, key, result)`` or None. ``result`` is a :class:`Shape3D` or :class:`Image`,
        or None for a file that exists but cannot be used. O(1); counts the outcome."""
        now = time.monotonic()
        with self._cond:
            while self._done:
                (kind, key), result, stamp = self._done.popleft()
                self._wanted.pop((kind, key), None)       # from here a new ask is a new request
                self._cond.notify()
                if now - stamp > WANT_TTL_S:
                    continue                          # nobody wants it any more
                if kind == KIND_SHAPE:
                    self.shapes_loaded += result is not None
                    self.shapes_failed += result is None
                else:
                    self.images_loaded += result is not None
                    self.images_failed += result is None
                return kind, key, result
        return None

    def pump(self) -> List[Tuple[str, str, Optional[object]]]:
        """Everything finished so far (at most MAX_DONE items)."""
        out = []
        while True:
            got = self.take()
            if got is None:
                return out
            out.append(got)

    def drain(self, timeout: float = 30.0) -> List[Tuple[str, str, Optional[object]]]:
        """Wait until the worker has nothing left to look at and return every result (for tests and tools)."""
        out: List[Tuple[str, str, Optional[object]]] = []
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            out.extend(self.pump())
            if not self.busy:
                out.extend(self.pump())
                break
            time.sleep(0.003)
        return out

    def close(self) -> None:
        """Stop the worker (idempotent). A parse in progress is bounded by its own time limit."""
        with self._cond:
            self._closed = True
            self._requests.clear()
            self._wanted.clear()
            self._done.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    # -- worker-thread side ---------------------------------------------------

    def _next(self, now: float) -> Optional[_Item]:
        """The next request that is wanted and not waiting out a retry pause (caller holds the lock)."""
        for _ in range(len(self._requests)):
            item = self._requests.popleft()
            if now - self._wanted.get(item, -1e9) > WANT_TTL_S:
                self._wanted.pop(item, None)
                self._missing_until.pop(item, None)
                continue
            if self._missing_until.get(item, 0.0) > now:
                self._requests.append(item)
                continue
            return item
        return None

    def _work(self) -> None:
        while True:
            with self._cond:
                item = None
                while not self._closed:
                    if len(self._done) < MAX_DONE:
                        item = self._next(time.monotonic())
                        if item is not None:
                            break
                    self._cond.wait(timeout=0.2)
                if self._closed:
                    return
                self._inflight = item
            began = time.monotonic()
            try:
                result = self._process(item)       # type: ignore[arg-type]
            except Exception:                      # a hostile file must never end the worker
                result = None
            if self._finish(item, result, began):  # type: ignore[arg-type]
                return
            time.sleep(WORKER_PAUSE_S)

    def _finish(self, item: _Item, result: object, began: float = 0.0) -> bool:
        """Record one processed request; True when the store was closed meanwhile.

        A finished result stays in ``_wanted`` until :meth:`take` hands it out. Dropping it here would
        let the frame thread's next ``want`` of the same name queue a second parse of a file whose
        first result nobody has taken yet, and a file that fails would be counted failed twice.
        """
        with self._cond:
            self._inflight = None
            if self._closed:
                return True
            now = time.monotonic()
            if result is _MISSING:
                # the file was stored while this look was under way: look once more at once
                stored_meanwhile = self._arrivals.get(item[1], -1.0) >= began
                self._missing_until[item] = now if stored_meanwhile else now + RETRY_MISSING_S
                self._relist_now = self._relist_now or stored_meanwhile
                self._requests.append(item)
            else:
                self._missing_until.pop(item, None)
                stamp = self._wanted.get(item, now)
                if now - stamp <= WANT_TTL_S:
                    self._done.append((item, result, stamp))
                else:
                    self._wanted.pop(item, None)
        return False

    def _relist(self, now: float) -> None:
        self._listed_at = now
        self._by_name, self._images = {}, {}
        if self.directory is None:
            return
        try:
            paths = list(self.directory.iterdir())[:MAX_LISTING]
        except OSError:
            return
        for path in paths:
            name = path.name
            low = name.lower()
            self._by_name.setdefault(low, name)
            ext = "." + low.rsplit(".", 1)[1] if "." in low else ""
            if ext in IMAGE_EXTENSIONS or not ext:
                stem = low[:-len(ext)] if ext else low
                self._images.setdefault(stem, {}).setdefault(ext, name)

    def _find(self, kind: str, key: str) -> Optional[Path]:
        if self.directory is None:
            return None
        now = time.monotonic()
        if self._relist_now or now - self._listed_at >= RELIST_S:
            self._relist_now = False
            self._relist(now)
        if kind == KIND_SHAPE:
            real = self._by_name.get(key) if key.endswith(SHAPE_EXTENSIONS) else None
        else:
            found = self._images.get(key, {})
            real = next((found[ext] for ext in IMAGE_EXTENSIONS + ("",) if ext in found), None)
        return self.directory / real if real is not None else None

    def _read(self, path: Path, limit: int) -> Optional[bytes]:
        try:
            if not path.is_file() or path.stat().st_size > limit:
                return None
            with open(path, "rb") as fh:
                return fh.read(limit + 1)[:limit]
        except OSError:
            return None

    def _process(self, item: _Item) -> object:
        kind, key = item
        path = self._find(kind, key)
        if path is None:
            return _MISSING
        shape = kind == KIND_SHAPE
        if (self.shape_parse_s >= self.shape_budget_s) if shape else (self.image_parse_s >= self.image_budget_s):
            if shape:
                self.shapes_skipped += 1
            return None
        data = self._read(path, MAX_SHAPE_BYTES if shape else MAX_IMAGE_BYTES)
        if data is None:
            return None
        began = time.perf_counter()
        try:
            if shape:
                return load_dts(data) if key.endswith(".dts") else load_3ds(data)
            return load_image(data)
        finally:
            spent = time.perf_counter() - began
            if shape:
                self.shape_parse_s += spent
            else:
                self.image_parse_s += spent


__all__ = ["AssetStore", "Image", "Shape3D", "image_key", "shape_key", "texture_request_name", "shape_texture_names",
           "MAX_TEXTURES_PER_SHAPE", "KIND_SHAPE", "KIND_IMAGE"]
