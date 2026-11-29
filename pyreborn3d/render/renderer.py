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
from .gpu_assets import GpuAssets
from .sky_box import SKY_FACES, build_sky_faces
from ..content.assets import AssetStore
from ..sanitize import clamp_floats, clean_text, finite
from .shapes import FLAG_HIDDEN, OWN_COLOR, BOX_EXTENT, box_mesh, shape_color
from .terrain_mesh import TEXTURE_SQUARES, build_chunk_mesh, textured_groups, with_neighbours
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
MAX_DRAW_CALLS = 2048     # shape parts plus boxes per frame, nearest objects first
MAX_CHUNK_REBUILDS = 8
LABEL_NAME_CHARS = 64
MAX_VISIBLE_DISTANCE = 100000.0
MAX_MATERIALS = 32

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
_TERRAIN_VERT = """
#version 330
uniform mat4 u_vp;
in vec3 in_pos; in vec3 in_normal; in float in_w;
out vec3 v_normal; out vec3 v_world; out float v_w;
void main() { v_world = in_pos; v_normal = in_normal; v_w = in_w; gl_Position = u_vp * vec4(in_pos, 1.0); }
"""
_TERRAIN_FRAG = """
#version 330
uniform vec3 u_light; uniform float u_ambient; uniform vec3 u_cam; uniform float u_uv_scale;
uniform sampler2D u_tex_a; uniform sampler2D u_tex_b;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec3 v_world; in float v_w; out vec4 f_color;
void main() {
    vec2 uv = v_world.xy * u_uv_scale;       // image rows run toward +y
    vec3 rgb = mix(texture(u_tex_b, uv).rgb, texture(u_tex_a, uv).rgb, v_w);
    float d = max(dot(normalize(v_normal), u_light), 0.0);
    rgb *= u_ambient + (1.0 - u_ambient) * d;
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), 1.0);
}
"""
_SHAPE_VERT = """
#version 330
uniform mat4 u_vp; uniform mat4 u_model; uniform mat3 u_normal;
in vec3 in_pos; in vec3 in_normal; in vec2 in_uv;
out vec3 v_normal; out vec2 v_uv; out vec3 v_world;
void main() {
    vec4 w = u_model * vec4(in_pos, 1.0);
    v_world = w.xyz; v_normal = u_normal * in_normal; v_uv = in_uv;
    gl_Position = u_vp * w;
}
"""
_SHAPE_FRAG = """
#version 330
uniform vec3 u_light; uniform float u_ambient; uniform float u_lit; uniform vec3 u_cam;
uniform vec3 u_color; uniform float u_use_tex; uniform sampler2D u_tex;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec2 v_uv; in vec3 v_world;
out vec4 f_color;
void main() {
    vec4 base = vec4(u_color, 1.0);
    if (u_use_tex > 0.5) {
        vec4 t = texture(u_tex, v_uv);
        if (t.a < 0.5) discard;          // alpha is a cut-out only (0 = hole), never blended
        base = vec4(t.rgb, 1.0);   // a textured material draws its image, not its colour
    }
    vec3 n = normalize(v_normal);
    if (!gl_FrontFacing) n = -n;         // shapes are drawn two-sided
    float d = max(dot(n, u_light), 0.0);
    float shade = u_lit > 0.5 ? (u_ambient + (1.0 - u_ambient) * d) : 0.25;
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(base.rgb * shade, u_fog_color, f), 1.0);
}
"""
_SKYBOX_VERT = """
#version 330
uniform mat4 u_vp;
in vec3 in_pos; in vec2 in_uv; in float in_fog;
out vec2 v_uv; out float v_fog;
void main() { v_uv = in_uv; v_fog = in_fog; gl_Position = u_vp * vec4(in_pos, 1.0); }
"""
_SKYBOX_FRAG = """
#version 330
uniform sampler2D u_tex; uniform vec3 u_fog_color;
in vec2 v_uv; in float v_fog; out vec4 f_color;
void main() { f_color = vec4(mix(texture(u_tex, v_uv).rgb, u_fog_color, v_fog), 1.0); }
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
    def __init__(self, ctx: moderngl.Context, prog: moderngl.Program, vertices: np.ndarray, indices: np.ndarray,
                 layout: Tuple[str, Tuple[str, ...]] = ("3f 3f 3f", ("in_pos", "in_normal", "in_color"))):
        self.count = len(indices)
        self.vbo = ctx.buffer(vertices.tobytes())
        self.ibo = ctx.buffer(indices.tobytes())
        self.vao = ctx.vertex_array(prog, [(self.vbo, layout[0], *layout[1])],
                                    self.ibo, index_element_size=2)

    def release(self) -> None:
        for r in (self.vao, self.ibo, self.vbo):
            r.release()


class Renderer:
    def __init__(self, ctx: moderngl.Context, assets: Optional[AssetStore] = None) -> None:
        self.ctx = ctx
        self.lit = ctx.program(vertex_shader=_LIT_VERT, fragment_shader=_LIT_FRAG)
        self.label = ctx.program(vertex_shader=_LABEL_VERT, fragment_shader=_TEXT_FRAG)
        self.overlay = ctx.program(vertex_shader=_OVERLAY_VERT, fragment_shader=_TEXT_FRAG)
        self.sky = ctx.program(vertex_shader=_SKY_VERT, fragment_shader=_SKY_FRAG)
        self.shape_prog = ctx.program(vertex_shader=_SHAPE_VERT, fragment_shader=_SHAPE_FRAG)
        self.terrain_prog = ctx.program(vertex_shader=_TERRAIN_VERT, fragment_shader=_TERRAIN_FRAG)
        self.skybox = ctx.program(vertex_shader=_SKYBOX_VERT, fragment_shader=_SKYBOX_FRAG)
        self.gpu = GpuAssets(ctx, self.shape_prog, assets)
        self._sky_vaos = [ctx.vertex_array(self.skybox, [(ctx.buffer(data.tobytes()), "3f 2f 1f", "in_pos", "in_uv",
                                                          "in_fog")]) for data in build_sky_faces()]
        self.shapes_drawn = 0
        corners = np.array([0, 0, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1], dtype="f4")
        self._corner_vbo = ctx.buffer(corners.tobytes())
        self.label_vao = ctx.vertex_array(self.label, [(self._corner_vbo, "2f", "in_corner")])
        self.overlay_vao = ctx.vertex_array(self.overlay, [(self._corner_vbo, "2f", "in_corner")])
        self._tri_vbo = ctx.buffer(np.array([-1, -1, 3, -1, -1, 3], dtype="f4").tobytes())
        self.sky_vao = ctx.vertex_array(self.sky, [(self._tri_vbo, "2f", "in_pos")])
        verts, idx = box_mesh()
        self.box = _Mesh(ctx, self.lit, verts, idx)
        self.chunks: Dict[Tuple[int, int], _Mesh] = {}
        self.chunk_groups: Dict[Tuple[int, int], List[Tuple[int, int, _Mesh]]] = {}
        self._terrain_textures: frozenset = frozenset()
        self._material_names: List[str] = []
        self._square_size = 0
        self._text: Dict[Tuple[str, int, Tuple[int, ...]], Tuple[moderngl.Texture, int, int]] = {}
        self._hud_key: Optional[Tuple[str, ...]] = None
        self._hud: Optional[Tuple[moderngl.Texture, int, int]] = None
        self._eye_xy = (0.0, 0.0)
        self.triangles = 0
        self.labels_drawn = 0
        self.objects_drawn = 0
        self.draw_calls = 0

    # -- terrain upload -------------------------------------------------------

    def update_terrain(self, terrain: Any, eye_xy: Optional[Tuple[float, float]] = None,
                       budget: int = MAX_CHUNK_REBUILDS, materials: Sequence[str] = ()) -> int:
        """Rebuild the meshes of up to ``budget`` dirty chunks (nearest to ``eye_xy`` first, world
        x, y); the rest stay dirty for the next frame. Returns how many meshes were rebuilt.

        ``materials`` are the server's material names (index = material id). Squares whose material
        has a loaded texture are drawn textured and blended; the others keep the height/slope colours.
        """
        if terrain.square_size <= 0:
            return 0
        loaded = frozenset(i for i, name in enumerate(materials[:MAX_MATERIALS]) if name and self.gpu.texture(name) is not None)
        if loaded != self._terrain_textures:
            self._terrain_textures = loaded
            terrain.dirty.update(terrain.chunks)    # a texture arrived or went: redraw, a few chunks a frame
        self._material_names = list(materials[:MAX_MATERIALS])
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
        usable = loaded.__contains__
        rebuilt = 0
        for key in with_neighbours(dirty, terrain.chunks):
            old = self.chunks.pop(key, None)
            if old is not None:
                old.release()
            for _a, _b, grp in self.chunk_groups.pop(key, []):
                grp.release()
            mesh = build_chunk_mesh(terrain, *key, usable=usable if loaded else None)
            if len(mesh.indices):
                self.chunks[key] = _Mesh(self.ctx, self.lit, mesh.vertices, mesh.indices)
            if loaded:
                groups = textured_groups(terrain.chunks[key], mesh, usable)
                self.chunk_groups[key] = [
                    (pa, pb, _Mesh(self.ctx, self.terrain_prog, verts, idx, ("3f 3f 1f", ("in_pos", "in_normal", "in_w"))))
                    for (pa, pb), (verts, idx) in groups.items()]
            rebuilt += 1
        self.triangles = (sum(m.count for m in self.chunks.values())
                          + sum(g.count for gs in self.chunk_groups.values() for _a, _b, g in gs)) // 3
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
        self.gpu.update()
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
        self._draw_sky_box(world.sky, camera, aspect, horizon)

        ctx.enable(moderngl.DEPTH_TEST | moderngl.CULL_FACE)
        fog_end = distance * FOG_END_SHARE
        for name, val in (("u_light", tuple(space.normalize(np.array(LIGHT_TO)))), ("u_ambient", AMBIENT),
                          ("u_cam", tuple(float(v) for v in eye)), ("u_fog_color", horizon),
                          ("u_fog_range", (fog_end * FOG_START_SHARE, fog_end))):
            _set(self.lit, name, val)
        for name, val in (("u_light", tuple(space.normalize(np.array(LIGHT_TO)))), ("u_ambient", AMBIENT),
                          ("u_cam", tuple(float(v) for v in eye)), ("u_fog_color", horizon),
                          ("u_fog_range", (fog_end * FOG_START_SHARE, fog_end))):
            _set(self.shape_prog, name, val)
        _set(self.shape_prog, "u_vp", space.gl_bytes(vp))
        _set(self.shape_prog, "u_tex", 0)
        _set(self.skybox, "u_tex", 0)
        _set(self.lit, "u_vp", space.gl_bytes(vp))
        ident = np.identity(4)
        _set(self.lit, "u_model", space.gl_bytes(ident))
        _set(self.lit, "u_normal", space.gl_bytes(np.identity(3).reshape(3, 3)))
        _set(self.lit, "u_tint", (1.0, 1.0, 1.0))
        for mesh in self.chunks.values():
            mesh.vao.render(moderngl.TRIANGLES)
        self._draw_textured_terrain(world, eye, horizon, fog_end, vp)

        objects = self._visible_objects(world, eye)
        self._draw_objects(world, objects)

        ctx.enable(moderngl.BLEND)
        ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        ctx.depth_mask = False
        self._draw_labels(objects, vp, eye, size, camera.near)
        ctx.disable(moderngl.DEPTH_TEST)
        self._draw_hud(hud_lines, size)
        ctx.depth_mask = True

    def _draw_textured_terrain(self, world: Any, eye: np.ndarray, fog: Tuple[float, float, float], fog_end: float,
                               vp: np.ndarray) -> None:
        if not self.chunk_groups:
            return
        prog = self.terrain_prog
        sq = float(world.terrain.square_size or 1)
        for name, val in (("u_light", tuple(space.normalize(np.array(LIGHT_TO)))), ("u_ambient", AMBIENT),
                          ("u_cam", tuple(float(v) for v in eye)), ("u_fog_color", fog),
                          ("u_fog_range", (fog_end * FOG_START_SHARE, fog_end)),
                          ("u_uv_scale", 1.0 / (TEXTURE_SQUARES * sq)), ("u_tex_a", 0), ("u_tex_b", 1)):
            _set(prog, name, val)
        _set(prog, "u_vp", space.gl_bytes(vp))
        names = self._material_names
        for groups in self.chunk_groups.values():
            for pa, pb, mesh in groups:
                ta = self.gpu.texture(names[pa]) if pa < len(names) else None
                tb = self.gpu.texture(names[pb]) if pb < len(names) else None
                if ta is None or tb is None:
                    continue    # evicted since the chunk was built; the next rebuild recolours it
                for tex, unit in ((ta, 0), (tb, 1)):
                    tex.repeat_x = tex.repeat_y = True
                    tex.use(unit)
                mesh.vao.render(moderngl.TRIANGLES)

    def _draw_sky_box(self, sky: Any, camera: space.Camera, aspect: float, fog: Tuple[float, float, float]) -> None:
        """The textured box faces whose images are loaded; a face without its image stays the gradient."""
        if sky is None or not sky.init or not sky.options[0]:
            return
        names = [n.strip() for n in sky.textures.split(",")][:SKY_FACES]
        faces = [(i, self.gpu.texture(n)) for i, n in enumerate(names) if n and n != "-"]
        faces = [(i, t) for i, t in faces if t is not None]
        if not faces:
            return
        view = camera.view_matrix()
        view[:3, 3] = 0.0
        half = float(camera.far) * 0.5
        vp = camera.projection(aspect) @ view @ np.diag([half, half, half, 1.0])
        _set(self.skybox, "u_vp", space.gl_bytes(vp))
        _set(self.skybox, "u_fog_color", fog)
        self.ctx.disable(moderngl.DEPTH_TEST | moderngl.CULL_FACE | moderngl.BLEND)
        for i, tex in faces:
            tex.repeat_x = tex.repeat_y = False
            tex.use(0)
            self._sky_vaos[i].render(moderngl.TRIANGLES)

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
        self.shapes_drawn = 0
        self.draw_calls = 0
        lit = 1.0 if world.sun is not None else 0.0
        for obj in objects:
            model = space.model_matrix(obj.position, obj.axis, obj.angle, obj.scale)
            normal = space.normal_matrix(obj.axis, obj.angle, obj.scale)
            if not (np.isfinite(model).all() and np.isfinite(normal).all()):
                continue    # never let a non-finite value reach a matrix
            shape = self.gpu.shape(obj.shape) if obj.shape else None
            if shape is not None and self.draw_calls + len(shape.parts) <= MAX_DRAW_CALLS:
                self._draw_shape(shape, model, normal, lit)
                self.draw_calls += len(shape.parts)
                self.shapes_drawn += 1
                self.objects_drawn += 1
                continue
            own = obj.index == world.control_index
            color = OWN_COLOR if own else shape_color(obj.shape or obj.name)
            _set(self.lit, "u_model", space.gl_bytes(model))
            _set(self.lit, "u_normal", space.gl_bytes(normal))
            _set(self.lit, "u_tint", color)
            self.box.vao.render(moderngl.TRIANGLES)
            self.draw_calls += 1
            self.objects_drawn += 1

    def _draw_shape(self, shape: Any, model: np.ndarray, normal: np.ndarray, lit: float) -> None:
        prog = self.shape_prog
        _set(prog, "u_model", space.gl_bytes(model))
        _set(prog, "u_normal", space.gl_bytes(normal))
        _set(prog, "u_lit", lit)
        self.ctx.disable(moderngl.CULL_FACE)
        for part in shape.parts:
            tex = self.gpu.texture(part.texture) if part.texture else None
            _set(prog, "u_color", part.color)
            _set(prog, "u_use_tex", 1.0 if tex is not None else 0.0)
            if tex is not None:
                tex.repeat_x = tex.repeat_y = True
                tex.use(0)
            part.vao.render(moderngl.TRIANGLES)
        self.ctx.enable(moderngl.CULL_FACE)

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
        self.gpu.release()
        for mesh in list(self.chunks.values()) + [self.box] + [g for gs in self.chunk_groups.values() for _a, _b, g in gs]:
            mesh.release()
        self.chunks.clear()
        self.chunk_groups.clear()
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
