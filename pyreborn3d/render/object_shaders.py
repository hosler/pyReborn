"""Which server program an object draws with this frame, without a recompile per tick.

The hosted server's scripts bake changing numbers (the sun's direction and colour) into one shader's text every
tick. Compiling each text as it arrives costs a compile and a link per frame and, once the shader cache's
per-frame budget is spent, flips other objects to the client's own shading for a frame. :class:`ObjectShaders`
keeps, per object, the last program that compiled, keyed by the shader pair's SHAPE (the text with its numbers
masked, ``scene_overrides.shader_shape_hash``), and keeps drawing it while a newer text of the same shape waits:
a given object's text is recompiled at most once per ``min_interval`` seconds (so baked constants lag by at
most that), the cache's per-second budget caps all objects together, and an object that has a usable program of
its shape never falls back to the native draw. A different shape, a refusal of the first text, or an exhausted
budget with no program yet, is the native draw.

An object with a script shader for only ONE stage (a vertex shader and no pixel shader, or the reverse) gets a
program too: the cache pairs the script's stage with the client's default for the other one
(:func:`.server_shaders.translate_pair`), keyed ``"<vertex hash>:"`` or ``":<pixel hash>"``.

No shader text is hashed here: the keys are the hashes the override store computed when the script wrote the
text (:class:`pyreborn3d.world.ResolvedOverride`, or the override's ``shader_hashes`` for a single stage); only a
hand-built override without stored hashes is hashed.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, Optional, Tuple

from .server_shaders import ServerProgram, ShaderCache

MIN_RECOMPILE_INTERVAL_S = 0.5
MAX_SLOTS = 8192


def _usable(text: Any) -> bool:
    return isinstance(text, str) and bool(text.strip())


def shader_keys(ov: Any) -> Optional[Tuple[str, Tuple[str, str]]]:
    """(text key, shape key) of an override's shader stages: a pair, or one stage alone; None without any."""
    from ..world import resolved_override
    resolved = resolved_override(ov)
    if resolved.shader_key is not None and resolved.shape_key is not None:
        return "%s:%s" % resolved.shader_key, resolved.shape_key
    shaders = getattr(ov, "shaders", None) or {}
    present = [m for m in ("vertexshader", "pixelshader") if _usable(shaders.get(m))]
    if len(present) != 1:
        return None
    member = present[0]
    text = shaders[member]
    hashes = getattr(ov, "shader_hashes", None) or {}
    shapes = getattr(ov, "shader_shapes", None) or {}
    digest, shape = hashes.get(member), shapes.get(member)
    if digest is None or shape is None:
        from ..scripts.scene_overrides import shader_hash, shader_shape_hash
        digest, shape = digest or shader_hash(text), shape or shader_shape_hash(text)
    if member == "vertexshader":
        return "%s:" % digest, (shape, "")
    return ":%s" % digest, ("", shape)


class _Slot:
    __slots__ = ("shape_key", "good_key", "tried_key", "last_try")

    def __init__(self, shape_key: Tuple[str, str]) -> None:
        self.shape_key = shape_key
        self.good_key: Optional[str] = None     # cache key of the last program that compiled for this object
        self.tried_key: Optional[str] = None    # the text key tried last (compiled or refused)
        self.last_try = float("-inf")


class ObjectShaders:
    def __init__(self, cache: ShaderCache, clock: Callable[[], float] = time.monotonic,
                 min_interval: float = MIN_RECOMPILE_INTERVAL_S, per_second: Optional[int] = None) -> None:
        self.cache = cache
        self.clock = clock
        self.min_interval = min_interval
        if per_second is not None:
            cache.compiles_per_second = per_second
        self.slots: "OrderedDict[int, _Slot]" = OrderedDict()

    def program(self, index: int, ov: Any) -> Optional[ServerProgram]:
        """The program object ``index`` draws with now: None for the native draw. ``ov`` is its override."""
        keys = shader_keys(ov)
        if keys is None:
            self.slots.pop(index, None)
            return None
        text_key, shape_key = keys
        cache = self.cache
        slot = self.slots.get(index)
        if slot is None or slot.shape_key != shape_key:
            slot = self.slots[index] = _Slot(shape_key)         # another shape: the old program does not apply
            while len(self.slots) > MAX_SLOTS:
                self.slots.popitem(last=False)
        else:
            self.slots.move_to_end(index)
        good = cache.peek(slot.good_key) if slot.good_key is not None else None
        if good is not None and slot.good_key == text_key:
            return good
        if good is None and slot.good_key == text_key:
            slot.good_key = slot.tried_key = None               # the cache dropped it: compile it again
        shared = cache.peek(text_key)                           # another object already compiled this text
        if shared is not None:
            slot.good_key = text_key
            return shared
        if slot.tried_key == text_key:
            return good                                         # tried and refused: keep what drew before
        now = self.clock()
        if now - slot.last_try < self.min_interval:
            return good
        shaders = ov.shaders
        result = cache.get_keyed(text_key, shaders.get("vertexshader", ""), shaders.get("pixelshader", ""))
        if result is None:
            return good                                         # no budget now: the next frame asks again
        slot.last_try, slot.tried_key = now, text_key
        if isinstance(result, ServerProgram):
            slot.good_key = text_key
            return result
        return good

    def forget(self, index: int) -> None:
        self.slots.pop(index, None)

    def release(self) -> None:
        self.slots.clear()
