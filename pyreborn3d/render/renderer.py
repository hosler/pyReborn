"""GL 3.3 core drawing of a :class:`pyreborn3d.world.World` with moderngl.

The renderer owns GPU objects only; the world is read, never written. Per frame it uploads the
chunks the world marked dirty, then draws sky, terrain, objects, labels and the HUD.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import moderngl
import numpy as np

from . import space
from ..sanitize import clamp_floats, clean_text, finite
from .shapes import FLAG_HIDDEN, OWN_COLOR, BOX_EXTENT, box_mesh, shape_color
from .terrain_mesh import build_chunk_mesh, with_neighbours
from .text import render_block, render_text

DEFAULT_SKY = (0.55, 0.70, 0.90)
DEFAULT_VISIBLE_DISTANCE = 1000.0
#: The real client starts fog at this share of the visible distance; ours begins gradually.
FOG_END_SHARE = 0.85
FOG_START_SHARE = 0.35
#: Direction TOWARD the one fixed light (south-west, well above the horizon).
LIGHT_TO = (-0.62, -0.48, 0.42)
AMBIENT = 0.30
LABEL_MAX_DISTANCE = 700.0
LABEL_TEXT_SIZE = 24
CHAT_TEXT_SIZE = 22
CHAT_MAX_CHARS = 90
TEXT_CACHE_LIMIT = 256
#: Per-frame work bounds (a ghost table can hold 4096 objects; terrain can be resent in a flood).
MAX_LABELS = 64
MAX_OBJECTS = 1024
MAX_CHUNK_REBUILDS = 8
LABEL_NAME_CHARS = 64
MAX_VISIBLE_DISTANCE = 100000.0

_LIT_VERT = """
#version 330
uniform mat4 u_vp; uniform mat4 u_model; uniform mat3 u_normal;
in vec3 in_pos; in vec3 in_normal; in vec3 in_color;
out vec3 v_normal; out vec3 v_color; out vec3 v_world;
void main() {
    vec4 w = u_model * vec4(in_pos, 1.0);
    v_world = w.xyz; v_normal = u_normal * in_normal; v_color = in_color;
    gl_Position = u_vp * w;
}
"""
_LIT_FRAG = """
#version 330
uniform vec3 u_light; uniform float u_ambient; uniform vec3 u_cam; uniform vec3 u_tint;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec3 v_color; in vec3 v_world;
out vec4 f_color;
void main() {
    float d = max(dot(normalize(v_normal), u_light), 0.0);
    vec3 rgb = v_color * u_tint * (u_ambient + (1.0 - u_ambient) * d);
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), 1.0);
}
"""
_LABEL_VERT = """
#version 330
uniform mat4 u_vp; uniform vec3 u_anchor; uniform vec2 u_size; uniform vec2 u_offset; uniform vec2 u_viewport;
in vec2 in_corner; out vec2 v_uv;
void main() {
    vec4 c = u_vp * vec4(u_anchor, 1.0);
    vec2 px = u_offset + (in_corner - vec2(0.5, 0.0)) * u_size;
    c.xy += px * 2.0 / u_viewport * c.w;
    c.z = max(c.z - 40.0, -c.w + 0.01);   // pull toward the camera: near terrain must not clip a label
    gl_Position = c;
    v_uv = vec2(in_corner.x, 1.0 - in_corner.y);
}
"""
_OVERLAY_VERT = """
#version 330
uniform vec4 u_rect; uniform vec2 u_viewport;
in vec2 in_corner; out vec2 v_uv;
void main() {
    vec2 p = u_rect.xy + vec2(in_corner.x, 1.0 - in_corner.y) * u_rect.zw;
    gl_Position = vec4(p.x / u_viewport.x * 2.0 - 1.0, 1.0 - p.y / u_viewport.y * 2.0, 0.0, 1.0);
    v_uv = vec2(in_corner.x, 1.0 - in_corner.y);
}
"""
_TEXT_FRAG = """
#version 330
uniform sampler2D u_tex;
in vec2 v_uv; out vec4 f_color;
void main() { f_color = texture(u_tex, v_uv); }
"""
_SKY_VERT = """
#version 330
in vec2 in_pos; out vec2 v_ndc;
void main() { v_ndc = in_pos; gl_Position = vec4(in_pos, 0.0, 1.0); }
"""
_SKY_FRAG = """
#version 330
uniform vec3 u_fwd; uniform vec3 u_right; uniform vec3 u_up; uniform vec2 u_tan;
uniform vec3 u_horizon; uniform vec3 u_zenith;
in vec2 v_ndc; out vec4 f_color;
void main() {
    vec3 d = normalize(u_fwd + v_ndc.x * u_tan.x * u_right + v_ndc.y * u_tan.y * u_up);
    float t = pow(clamp(d.z, 0.0, 1.0), 0.55);
    f_color = vec4(mix(u_horizon, u_zenith, t), 1.0);
}
"""


def _set(prog: moderngl.Program, name: str, value: Any) -> None:
    if name in prog:
        uniform = prog[name]
        uniform.write(value) if isinstance(value, (bytes, bytearray)) else setattr(uniform, "value", value)


def sky_colors(sky: Any) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], float]:
    """(horizon/fog colour, zenith colour, visible distance) from a SkyState or None."""
    horizon, distance = DEFAULT_SKY, DEFAULT_VISIBLE_DISTANCE
    if sky is not None:
        def colour(c):
            return clamp_floats(c, 0.0, 1.0) if len(c) == 3 and all(finite(v) for v in c) else (0.0, 0.0, 0.0)
        fog, solid = colour(sky.fog_color), colour(sky.solid_color)
        if any(c > 0.0 for c in fog):
            horizon = fog
        elif any(c > 0.0 for c in solid):
            horizon = solid
        if finite(sky.visible_distance) and sky.visible_distance > 1.0:
            distance = min(float(sky.visible_distance), MAX_VISIBLE_DISTANCE)
    zenith = tuple(0.25 * h + 0.75 * z for h, z in zip(horizon, (0.18, 0.38, 0.80)))
    return horizon, zenith, distance  # type: ignore[return-value]


def pick_dirty(dirty, centre: Tuple[float, float], count: int) -> List[Tuple[int, int]]:
    """The ``count`` dirty chunks nearest to ``centre`` (in chunk units), nearest first."""
    cx, cy = centre
    return sorted(dirty, key=lambda k: ((k[0] + 0.5 - cx) ** 2 + (k[1] + 0.5 - cy) ** 2, k))[:count]


class _Mesh:
    def __init__(self, ctx: moderngl.Context, prog: moderngl.Program, vertices: np.ndarray, indices: np.ndarray):
        self.count = len(indices)
        self.vbo = ctx.buffer(vertices.tobytes())
        self.ibo = ctx.buffer(indices.tobytes())
        self.vao = ctx.vertex_array(prog, [(self.vbo, "3f 3f 3f", "in_pos", "in_normal", "in_color")],
                                    self.ibo, index_element_size=2)

    def release(self) -> None:
        for r in (self.vao, self.ibo, self.vbo):
            r.release()


class Renderer:
    def __init__(self, ctx: moderngl.Context) -> None:
        self.ctx = ctx
        self.lit = ctx.program(vertex_shader=_LIT_VERT, fragment_shader=_LIT_FRAG)
        self.label = ctx.program(vertex_shader=_LABEL_VERT, fragment_shader=_TEXT_FRAG)
        self.overlay = ctx.program(vertex_shader=_OVERLAY_VERT, fragment_shader=_TEXT_FRAG)
        self.sky = ctx.program(vertex_shader=_SKY_VERT, fragment_shader=_SKY_FRAG)
        corners = np.array([0, 0, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1], dtype="f4")
        self._corner_vbo = ctx.buffer(corners.tobytes())
        self.label_vao = ctx.vertex_array(self.label, [(self._corner_vbo, "2f", "in_corner")])
        self.overlay_vao = ctx.vertex_array(self.overlay, [(self._corner_vbo, "2f", "in_corner")])
        self._tri_vbo = ctx.buffer(np.array([-1, -1, 3, -1, -1, 3], dtype="f4").tobytes())
        self.sky_vao = ctx.vertex_array(self.sky, [(self._tri_vbo, "2f", "in_pos")])
        verts, idx = box_mesh()
        self.box = _Mesh(ctx, self.lit, verts, idx)
        self.chunks: Dict[Tuple[int, int], _Mesh] = {}
        self._square_size = 0
        self._text: Dict[Tuple[str, int, Tuple[int, ...]], Tuple[moderngl.Texture, int, int]] = {}
        self._hud_key: Optional[Tuple[str, ...]] = None
        self._hud: Optional[Tuple[moderngl.Texture, int, int]] = None
        self._eye_xy = (0.0, 0.0)
        self.triangles = 0
        self.labels_drawn = 0
        self.objects_drawn = 0

    # -- terrain upload -------------------------------------------------------

    def update_terrain(self, terrain: Any, eye_xy: Optional[Tuple[float, float]] = None,
                       budget: int = MAX_CHUNK_REBUILDS) -> int:
        """Rebuild the meshes of up to ``budget`` dirty chunks (nearest to ``eye_xy`` first, world
        x, y); the rest stay dirty for the next frame. Returns how many meshes were rebuilt."""
        if terrain.square_size <= 0:
            return 0
        if terrain.square_size != self._square_size:
            self._square_size = terrain.square_size
            terrain.dirty.update(terrain.chunks)
        if not terrain.dirty:
            return 0
        side = terrain.square_size * 16.0
        origin = terrain.origin
        centre = ((eye_xy[0] - origin[0]) / side, (eye_xy[1] - origin[1]) / side) if eye_xy else (8.0, 8.0)
        dirty = pick_dirty(terrain.dirty, centre, max(budget, 1))
        terrain.dirty.difference_update(dirty)
        rebuilt = 0
        for key in with_neighbours(dirty, terrain.chunks):
            old = self.chunks.pop(key, None)
            if old is not None:
                old.release()
            mesh = build_chunk_mesh(terrain, *key)
            if len(mesh.indices):
                self.chunks[key] = _Mesh(self.ctx, self.lit, mesh.vertices, mesh.indices)
            rebuilt += 1
        self.triangles = sum(m.count for m in self.chunks.values()) // 3
        return rebuilt

    # -- text textures --------------------------------------------------------

    def _text_texture(self, text: str, size: int, color: Sequence[int]) -> Tuple[moderngl.Texture, int, int]:
        text = clean_text(text, 256) or "?"
        key = (text, size, tuple(color[:3]))
        hit = self._text.get(key)
        if hit is None:
            if len(self._text) >= TEXT_CACHE_LIMIT:
                oldest = next(iter(self._text))
                self._text.pop(oldest)[0].release()
            w, h, data = render_text(text, size, color)
            tex = self.ctx.texture((w, h), 4, data)
            tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            hit = self._text[key] = (tex, w, h)
        return hit

    # -- drawing --------------------------------------------------------------

    def render(self, world: Any, camera: space.Camera, size: Tuple[int, int], fbo: moderngl.Framebuffer,
               hud_lines: Sequence[str] = ()) -> None:
        ctx = self.ctx
        width, height = size
        aspect = width / max(height, 1)
        camera.fov_degrees = float(max(0, min(179, world.field_of_view)))
        horizon, zenith, distance = sky_colors(world.sky)
        vp = camera.view_projection(aspect)
        eye = camera.eye
        self._eye_xy = (float(eye[0]), float(eye[1]))

        fbo.use()
        ctx.viewport = (0, 0, width, height)
        ctx.clear(*horizon, 1.0, depth=1.0)

        ctx.disable(moderngl.DEPTH_TEST | moderngl.CULL_FACE | moderngl.BLEND)
        tan_x = math.tan(math.radians(camera.horizontal_fov) / 2.0)
        for name, val in (("u_fwd", camera.forward), ("u_right", camera.right),
                          ("u_up", np.cross(camera.right, camera.forward)),
                          ("u_horizon", horizon), ("u_zenith", zenith), ("u_tan", (tan_x, tan_x / aspect))):
            _set(self.sky, name, tuple(float(v) for v in val))
        self.sky_vao.render(moderngl.TRIANGLES)

        ctx.enable(moderngl.DEPTH_TEST | moderngl.CULL_FACE)
        fog_end = distance * FOG_END_SHARE
        for name, val in (("u_light", tuple(space.normalize(np.array(LIGHT_TO)))), ("u_ambient", AMBIENT),
                          ("u_cam", tuple(float(v) for v in eye)), ("u_fog_color", horizon),
                          ("u_fog_range", (fog_end * FOG_START_SHARE, fog_end))):
            _set(self.lit, name, val)
        _set(self.lit, "u_vp", space.gl_bytes(vp))
        ident = np.identity(4)
        _set(self.lit, "u_model", space.gl_bytes(ident))
        _set(self.lit, "u_normal", space.gl_bytes(np.identity(3).reshape(3, 3)))
        _set(self.lit, "u_tint", (1.0, 1.0, 1.0))
        for mesh in self.chunks.values():
            mesh.vao.render(moderngl.TRIANGLES)

        objects = self._visible_objects(world, eye)
        self._draw_objects(world, objects)

        ctx.enable(moderngl.BLEND)
        ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        ctx.depth_mask = False
        self._draw_labels(objects, vp, eye, size, camera.near)
        ctx.disable(moderngl.DEPTH_TEST)
        self._draw_hud(hud_lines, size)
        ctx.depth_mask = True

    def _visible_objects(self, world: Any, eye: np.ndarray) -> List[Any]:
        """The nearest MAX_OBJECTS visible GameObjects with finite positions, nearest first."""
        objs = [o for o in world.objects.values() if o.class_name == "GameObject" and not o.flags & FLAG_HIDDEN]
        if not objs:
            return objs
        pos = np.asarray([o.position for o in objs], dtype=np.float64)
        d2 = ((pos - eye) ** 2).sum(axis=1)
        d2[~np.isfinite(d2)] = np.inf
        order = np.argsort(d2, kind="stable")[:MAX_OBJECTS]
        return [objs[i] for i in order if np.isfinite(d2[i])]

    def _draw_objects(self, world: Any, objects: List[Any]) -> None:
        self.objects_drawn = 0
        for obj in objects:
            model = space.model_matrix(obj.position, obj.axis, obj.angle, obj.scale)
            normal = space.normal_matrix(obj.axis, obj.angle, obj.scale)
            if not (np.isfinite(model).all() and np.isfinite(normal).all()):
                continue    # never let a non-finite value reach a matrix
            own = obj.index == world.control_index
            color = OWN_COLOR if own else shape_color(obj.shape or obj.name)
            _set(self.lit, "u_model", space.gl_bytes(model))
            _set(self.lit, "u_normal", space.gl_bytes(normal))
            _set(self.lit, "u_tint", color)
            self.box.vao.render(moderngl.TRIANGLES)
            self.objects_drawn += 1

    def _draw_labels(self, objects: List[Any], vp: np.ndarray, eye: np.ndarray, size: Tuple[int, int],
                     near: float = space.NEAR_PLANE) -> None:
        """Labels for the nearest objects (``objects`` is sorted nearest first), at most MAX_LABELS."""
        self.labels_drawn = 0
        _set(self.label, "u_vp", space.gl_bytes(vp))
        _set(self.label, "u_viewport", (float(size[0]), float(size[1])))
        for obj in objects:
            if self.labels_drawn >= MAX_LABELS:
                break
            sx, sy, sz = obj.scale if any(obj.scale) else (1.0, 1.0, 1.0)
            anchor = (obj.position[0], obj.position[1], obj.position[2] + BOX_EXTENT * sz / 2.0 + 0.4)
            dist = float(np.linalg.norm(np.asarray(anchor) - eye))
            if not dist <= LABEL_MAX_DISTANCE:    # also false for NaN
                continue
            hit = space.project_point(vp, anchor, near)
            if hit is None or abs(hit[0]) > hit[2] * 1.5 or abs(hit[1]) > hit[2] * 1.5:
                continue
            name = (obj.nickname or obj.name)[:LABEL_NAME_CHARS]
            if not name and not obj.chat:
                continue
            y = 4.0
            if name:
                color = tuple(obj.nick_color[:3]) if obj.nickname else (255, 255, 255)
                y = self._draw_label(anchor, name, LABEL_TEXT_SIZE, color, y)
            if obj.chat:
                chat = obj.chat if len(obj.chat) <= CHAT_MAX_CHARS else obj.chat[:CHAT_MAX_CHARS - 1] + "..."
                self._draw_label(anchor, chat, CHAT_TEXT_SIZE, (255, 235, 120), y + 2.0)

    def _draw_label(self, anchor: Tuple[float, float, float], text: str, size: int, color: Sequence[int],
                    y_offset: float) -> float:
        if self.labels_drawn >= MAX_LABELS:
            return y_offset
        tex, w, h = self._text_texture(text, size, color)
        tex.use(0)
        _set(self.label, "u_anchor", anchor)
        _set(self.label, "u_size", (float(w), float(h)))
        _set(self.label, "u_offset", (0.0, y_offset))
        self.label_vao.render(moderngl.TRIANGLES)
        self.labels_drawn += 1
        return y_offset + h

    def _draw_hud(self, lines: Sequence[str], size: Tuple[int, int]) -> None:
        if not lines:
            return
        key = tuple(lines)
        if key != self._hud_key:
            if self._hud is not None:
                self._hud[0].release()
            w, h, data = render_block(lines)
            tex = self.ctx.texture((w, h), 4, data)
            tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            self._hud, self._hud_key = (tex, w, h), key
        tex, w, h = self._hud  # type: ignore[misc]
        tex.use(0)
        _set(self.overlay, "u_viewport", (float(size[0]), float(size[1])))
        _set(self.overlay, "u_rect", (8.0, 8.0, float(w), float(h)))
        self.overlay_vao.render(moderngl.TRIANGLES)

    def release(self) -> None:
        for mesh in list(self.chunks.values()) + [self.box]:
            mesh.release()
        self.chunks.clear()
        for tex, _w, _h in self._text.values():
            tex.release()
        self._text.clear()
        if self._hud is not None:
            self._hud[0].release()
            self._hud = None


class OffscreenTarget:
    """A multisampled colour+depth framebuffer that resolves into a plain one for readback."""

    def __init__(self, ctx: moderngl.Context, size: Tuple[int, int], samples: int = 4) -> None:
        self.ctx, self.size = ctx, size
        try:
            self.msaa = ctx.framebuffer(ctx.renderbuffer(size, samples=samples),
                                        ctx.depth_renderbuffer(size, samples=samples))
        except moderngl.Error:
            self.msaa = None
        self.plain = ctx.framebuffer(ctx.renderbuffer(size), ctx.depth_renderbuffer(size))

    @property
    def draw_target(self) -> moderngl.Framebuffer:
        return self.msaa if self.msaa is not None else self.plain

    def read_rgb(self) -> bytes:
        """Pixels, bottom row first (GL order)."""
        if self.msaa is not None:
            self.ctx.copy_framebuffer(self.plain, self.msaa)
        return self.plain.read(components=3)
