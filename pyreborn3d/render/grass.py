"""Instanced grass cards: the GL side of :class:`pyreborn3d.cover.Cover`.

One static mesh (two crossed upright quads), one instance buffer and one draw call per texture slot. The
buffer mirrors the cover's slot store: only the chunks the store marked dirty are written (a partial write,
adjacent chunks together), the whole store when it is new or grew (it doubles), so nothing allocates per
frame and a walking player pays for the few cells that came and went. Free chunks hold zero-scale rows, which
draw nothing. A card is alpha-tested
(``discard``, no sorting, depth-tested and depth-writing), lit like flat terrain (up-facing normal, the
frame's ambient and sun), fogged like the terrain, and shrinks to nothing between 60 % and 100 % of its
replicator's radius around the control position (computed in the vertex shader from a uniform, so the
instance data never depends on where the player stands), so the cover has no hard edge.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

import moderngl
import numpy as np

from ..cover import CHUNK, CHUNK_FLOATS

#: Width and height of a card at scale 1, world units (the reference's piece is about 0.6 across).
CARD = 0.6
#: A card sinks this far into the ground, so the bottom edge never shows a gap on a slope.
SINK = 0.05
FADE_FROM = 0.6

_GRASS_VERT = """
#version 330
uniform mat4 u_vp; uniform vec2 u_centre; uniform float u_card; uniform float u_sink; uniform float u_fade_from;
uniform vec3 u_cam;
in vec2 in_corner; in vec2 in_uv; in float in_plane;
in vec3 in_origin; in vec2 in_scale; in float in_yaw; in float in_fade_end;
out vec2 v_uv; out vec3 v_world; out float v_tint;
void main() {
    float yaw = in_yaw + in_plane * 1.5707963;
    vec2 dir = vec2(cos(yaw), sin(yaw));
    float d = length(in_origin.xy - u_centre);
    float fade = 1.0 - smoothstep(u_fade_from * in_fade_end, in_fade_end, d);
    // A card seen nearly edge-on would show one stretched column of its texture (a thin dark stripe): its width
    // goes to nothing as it turns edge-on, and the crossed card, then face-on, carries the tuft.
    vec2 to_cam = u_cam.xy - in_origin.xy;
    float facing = abs(dot(vec2(-dir.y, dir.x), to_cam)) / max(length(to_cam), 1e-4);
    float w = in_corner.x * u_card * in_scale.x * fade * smoothstep(0.08, 0.35, facing);
    float h = in_corner.y * u_card * in_scale.y * fade;
    vec3 p = vec3(in_origin.xy + dir * w, in_origin.z + h - u_sink);
    v_world = p; v_uv = in_uv;
    v_tint = 0.85 + 0.3 * fract(sin(dot(in_origin.xy, vec2(12.9898, 78.233))) * 43758.5453);
    gl_Position = u_vp * vec4(p, 1.0);
}
"""
_GRASS_FRAG = """
#version 330
uniform vec3 u_light; uniform vec3 u_ambient_rgb; uniform vec3 u_sun_rgb; uniform vec3 u_cam;
uniform vec3 u_fog_color; uniform vec2 u_fog_range; uniform sampler2D u_tex;
in vec2 v_uv; in vec3 v_world; in float v_tint; out vec4 f_color;
void main() {
    vec4 t = texture(u_tex, v_uv);
    if (t.a < 0.5) discard;
    float d = max(u_light.z, 0.0);                         // the card is lit as the ground under it
    vec3 rgb = t.rgb * v_tint * (u_ambient_rgb + u_sun_rgb * d);
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), 1.0);
}
"""


def card_mesh() -> Tuple[np.ndarray, np.ndarray]:
    """Two crossed upright quads: per vertex (lateral -0.5..0.5, height 0..1, u, v, plane 0 or 1)."""
    rows: List[Tuple[float, ...]] = []
    for plane in (0.0, 1.0):
        for lat, h in ((-0.5, 0.0), (0.5, 0.0), (0.5, 1.0), (-0.5, 1.0)):
            rows.append((lat, h, lat + 0.5, 1.0 - h, plane))     # image row 0 is the top of the card
    idx = []
    for q in (0, 4):
        idx += [q, q + 1, q + 2, q, q + 2, q + 3]
    return np.array(rows, dtype=np.float32), np.array(idx, dtype=np.uint16)


class _Slot:
    def __init__(self, ctx: moderngl.Context, prog: moderngl.Program, mesh: moderngl.Buffer, ibo: moderngl.Buffer,
                 chunks: int) -> None:
        self.chunks = chunks
        self.inst = ctx.buffer(reserve=chunks * CHUNK_FLOATS * 4)
        self.vao = ctx.vertex_array(prog, [(mesh, "2f 2f 1f", "in_corner", "in_uv", "in_plane"),
                                           (self.inst, "3f 2f 1f 1f/i", "in_origin", "in_scale", "in_yaw", "in_fade_end")],
                                    ibo, index_element_size=2)

    def release(self) -> None:
        self.vao.release()
        self.inst.release()


class GrassDraw:
    def __init__(self, ctx: moderngl.Context) -> None:
        self.ctx = ctx
        self.prog = ctx.program(vertex_shader=_GRASS_VERT, fragment_shader=_GRASS_FRAG)
        verts, idx = card_mesh()
        self._vbo = ctx.buffer(verts.tobytes())
        self._ibo = ctx.buffer(idx.tobytes())
        self._slots: Dict[int, _Slot] = {}
        self.draw_calls = 0
        self.pieces_drawn = 0
        self.uploads = 0                 # frames that wrote anything
        self.bytes_written = 0           # cumulative

    def upload(self, cover: Any) -> bool:
        """Write what changed in the cover's slot stores: the whole store for a new or grown one, else only the
        chunks marked dirty (adjacent ones in one write). True when anything was written."""
        wrote = False
        for slot in list(self._slots):
            if slot not in cover.slots:
                self._slots.pop(slot).release()
        for slot, store in cover.slots.items():
            cur = self._slots.get(slot)
            if cur is None or cur.chunks != store.capacity:
                if cur is not None:
                    cur.release()
                cur = self._slots[slot] = _Slot(self.ctx, self.prog, self._vbo, self._ibo, store.capacity)
                store.resized = True
            if store.resized:
                cur.inst.write(memoryview(store.data).cast("B"))
                self.bytes_written += len(store.data) * 4
                store.resized = False
                store.dirty.clear()
                wrote = True
            elif store.dirty:
                self._write_dirty(cur, store)
                wrote = True
        if wrote:
            self.uploads += 1
        return wrote

    def _write_dirty(self, cur: _Slot, store: Any) -> None:
        raw = memoryview(store.data).cast("B")
        run_start = run_end = -1
        for c in sorted(c for c in store.dirty if c < store.high) + [-2]:
            if c == run_end + 1 and run_start >= 0:
                run_end = c
                continue
            if run_start >= 0:
                a, b = run_start * CHUNK_FLOATS * 4, (run_end + 1) * CHUNK_FLOATS * 4
                cur.inst.write(raw[a:b], offset=a)
                self.bytes_written += b - a
            run_start = run_end = c
        store.dirty.clear()

    def draw(self, cover: Any, texture: Callable[[str], Optional[moderngl.Texture]], uniforms: List[Tuple[str, Any]],
             vp_bytes: bytes, centre: Tuple[float, float]) -> None:
        """One draw per texture slot whose texture is loaded; ``uniforms`` are the frame's light and fog values."""
        self.draw_calls = self.pieces_drawn = 0
        if not self._slots:
            return
        prog = self.prog
        for name, val in uniforms:
            if name in prog:
                prog[name].value = val
        prog["u_vp"].write(vp_bytes)
        prog["u_centre"].value = (float(centre[0]), float(centre[1]))
        prog["u_card"].value = CARD
        prog["u_sink"].value = SINK
        prog["u_fade_from"].value = FADE_FROM
        prog["u_tex"].value = 0
        self.ctx.disable(moderngl.CULL_FACE)
        for slot, cur in self._slots.items():
            store = cover.slots.get(slot)
            name = cover.name_of(slot)
            if store is None or name is None or not store.used:
                continue
            tex = texture(name)
            if tex is None:
                continue
            tex.repeat_x = tex.repeat_y = False
            tex.use(0)
            cur.vao.render(moderngl.TRIANGLES, instances=store.high * CHUNK)
            self.draw_calls += 1
            self.pieces_drawn += store.used
        self.ctx.enable(moderngl.CULL_FACE)

    def release(self) -> None:
        for s in self._slots.values():
            s.release()
        self._slots.clear()
        self._vbo.release()
        self._ibo.release()
        self.prog.release()
