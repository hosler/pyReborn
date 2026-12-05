"""GL 3.3 core drawing of a :class:`pyreborn3d.world.World` with moderngl.

The renderer owns GPU objects only; the world is read, never written. Per frame it uploads the
chunks the world marked dirty, then draws sky, terrain, objects, labels, the script overlay and the HUD.

Script overrides (``world.overrides``) are applied through :func:`pyreborn3d.world.effective_object` and
:func:`pyreborn3d.world.effective_environment`, which validate every value again here.

Server shaders (``Renderer(server_shaders=True)``, the app's ``--server-shaders``, off by default because it
compiles server-supplied code with the user's GPU driver): an object whose overrides carry a vertex and a
pixel shader (or only one of them: the client's default stands in for the other) is drawn through
:class:`.server_shaders.ServerProgram` once :class:`.server_shaders.ShaderCache`
has compiled the pair, with a model matrix that INCLUDES the object's scale (the character's shader reads its
pose index from it). Off, refused or still compiling: the client's own shading, and
:func:`.server_shaders.native_scale` draws ``scale.x`` as 1 (the scripts smuggle a pose index through it,
hosted-server-scripts.md section 2.5), counted in ``pose_scales_ignored``, so the model is not stretched.
"""
from __future__ import annotations

import dataclasses
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import moderngl
import numpy as np

from . import space
from . import water as water_mod
from .. import figure
from ..controls import HOLE, MISSING, OUTSIDE, sample_terrain
from .gpu_assets import GpuAssets
from .grass import GrassDraw
from .object_shaders import ObjectShaders
from .server_shaders import DrawState, ServerProgram, ShaderCache, native_scale
from .sky_box import BOTTOM_FACE, SKY_FACES, build_sky_faces
from ..content.assets import AssetStore
from ..sanitize import clamp_floats, clean_text, finite
from ..world import (DEFAULT_AMBIENT, DEFAULT_LIGHT_TO, DEFAULT_SKY_RGB, DEFAULT_VISIBLE_DISTANCE,
                     EffectiveEnvironment, EffectiveObject, effective_environment, effective_object,
                     resolved_override)
from .shapes import FLAG_HIDDEN, OWN_COLOR, BOX_EXTENT, box_mesh, label_lines, part_appearance, shape_color
from .terrain_mesh import TEXTURE_SQUARES, build_chunk_mesh, textured_groups, with_neighbours
from .text import render_block, render_text

#: The blob shadow under a player: radius in character heights, its colour, and the lift above the ground.
SHADOW_RADIUS = 0.38
SHADOW_RGBA = (0.0, 0.0, 0.0, 0.42)
SHADOW_LIFT = 0.03
SHADOW_SEGMENTS = 24
#: Sky, fog and light defaults live in pyreborn3d.world (effective_environment); the names stay here too.
DEFAULT_SKY = DEFAULT_SKY_RGB
#: Direction TOWARD the one fixed light (south-west, well above the horizon), and the ambient share.
LIGHT_TO = DEFAULT_LIGHT_TO
AMBIENT = DEFAULT_AMBIENT
LABEL_MAX_DISTANCE = 700.0
#: Labels fade out with distance (metres from the camera to the anchor): sign text and object display text are
#: gone at LABEL_TEXT_RANGE, player names and chat lines at LABEL_PLAYER_RANGE; the last LABEL_FADE_BAND metres
#: ramp the opacity down. A label also hides behind opaque geometry: the depth test runs with the anchor pulled
#: LABEL_DEPTH_BIAS toward the camera (a wall nearer than that to the anchor does not hide it).
LABEL_TEXT_RANGE = 40.0
LABEL_PLAYER_RANGE = 120.0
LABEL_FADE_BAND = 6.0
LABEL_DEPTH_BIAS = 0.6
LABEL_TEXT_SIZE = 24
CHAT_TEXT_SIZE = 22
TEXT_CACHE_LIMIT = 256
#: Per-frame work bounds (a ghost table can hold 4096 objects; terrain can be resent in a flood).
MAX_LABELS = 64
MAX_OBJECTS = 1024
MAX_DRAW_CALLS = 2048     # shape parts plus boxes per frame, nearest objects first
FIGURES_FULL = 64         # nearest players drawn as the full figure; the rest are one slim box each
OBJECT_TIME_BUDGET_S = 0.012   # wall time one frame's object pass may spend before it stops drawing more
MAX_CHUNK_REBUILDS = 8
MAX_REPLICA_DRAWS = 512     # replicator shape copies drawn per frame, nearest first (they share MAX_DRAW_CALLS and the object time budget)
REPLICA_MATRIX_LIMIT = 8192  # copy transforms kept between frames (the cover holds at most MAX_SHAPE_ROWS)
MATRIX_CACHE_LIMIT = 4096   # object transforms whose matrices are kept between frames
MAX_VISIBLE_DISTANCE = 100000.0
MAX_MATERIALS = 32
#: The real client stops drawing an object whose centre is more than about 1000-1050 units from the camera, all
#: at once, no fade, whatever the Sky's visible distance says (3d-scoping-interiors-limits-512, lab). The low end
#: of that band; applied to GameObjects (terrain, water and the sky are not cut by it).
OBJECT_CUT_DISTANCE = 1000.0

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
uniform vec3 u_light; uniform vec3 u_ambient_rgb; uniform vec3 u_sun_rgb; uniform vec3 u_cam; uniform vec3 u_tint;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec3 v_color; in vec3 v_world;
out vec4 f_color;
void main() {
    float d = max(dot(normalize(v_normal), u_light), 0.0);
    vec3 rgb = v_color * u_tint * (u_ambient_rgb + u_sun_rgb * d);
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), 1.0);
}
"""
_FIG_VERT = """
#version 330
uniform mat4 u_vp;
in vec3 in_pos; in vec3 in_normal; in vec3 in_color; in float in_role;
in vec3 in_origin; in float in_angle; in vec3 in_tint;
out vec3 v_normal; out vec3 v_color; out vec3 v_world;
void main() {
    float c = cos(in_angle), s = -sin(in_angle);
    mat2 r = mat2(c, s, -s, c);
    vec3 p = vec3(r * in_pos.xy, in_pos.z) + in_origin;
    v_world = p;
    v_normal = vec3(r * in_normal.xy, in_normal.z);
    v_color = in_color * mix(vec3(1.0), in_tint, in_role);
    gl_Position = u_vp * vec4(p, 1.0);
}
"""
_FLAT_VERT = """
#version 330
uniform mat4 u_vp; uniform vec3 u_origin; uniform float u_radius;
in vec3 in_pos;
void main() { gl_Position = u_vp * vec4(u_origin + in_pos * vec3(u_radius, u_radius, 1.0), 1.0); }
"""
_FLAT_FRAG = """
#version 330
uniform vec4 u_rgba;
out vec4 f_color;
void main() { f_color = u_rgba; }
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
uniform vec3 u_light; uniform vec3 u_ambient_rgb; uniform vec3 u_sun_rgb; uniform vec3 u_cam; uniform float u_uv_scale;
uniform sampler2D u_tex_a; uniform sampler2D u_tex_b;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec3 v_world; in float v_w; out vec4 f_color;
void main() {
    vec2 uv = v_world.xy * u_uv_scale;       // image rows run toward +y
    vec3 rgb = mix(texture(u_tex_b, uv).rgb, texture(u_tex_a, uv).rgb, v_w);
    float d = max(dot(normalize(v_normal), u_light), 0.0);
    rgb *= u_ambient_rgb + u_sun_rgb * d;
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), 1.0);
}
"""
_WATER_VERT = """
#version 330
uniform mat4 u_vp; uniform float u_time; uniform float u_wave; uniform float u_bias_m; uniform float u_bias_step;
uniform vec3 u_cam;
in vec3 in_pos;
out vec3 v_world;
void main() {
    // the lab fit: 0.25 * m * (sin(w t + k x) + sin(w t + k y)), x and y in world units
    float h = 0.25 * u_wave * (sin(0.983 * u_time + 0.050 * in_pos.x) + sin(0.983 * u_time + 0.050 * in_pos.y));
    vec3 p = vec3(in_pos.xy, in_pos.z + h);
    v_world = p;
    // The pull toward the camera is a move of the vertex along its own ray to the eye, so it stays on the
    // screen position and interpolates linearly over a triangle (a bias added to clip z per vertex does not:
    // a vertex near the eye carries a huge one and the whole triangle inherits it).
    vec3 to_eye = u_cam - p;
    float len = length(to_eye);
    vec3 q = len > 1e-4 ? p + to_eye * (min(u_bias_m, len) / len) : p;
    gl_Position = u_vp * vec4(q, 1.0);
    gl_Position.z -= u_bias_step * gl_Position.w;   // depth steps (the far field, where one step is wider than the metres)
}
"""
_WATER_FRAG = """
#version 330
uniform sampler2D u_tex; uniform float u_has_tex; uniform float u_alpha; uniform vec3 u_tint; uniform float u_repeat;
uniform vec3 u_cam; uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_world; out vec4 f_color;
void main() {
    vec3 rgb = mix(u_tint, texture(u_tex, v_world.xy / u_repeat).rgb, u_has_tex);
    float f = clamp((length(v_world - u_cam) - u_fog_range.x) / (u_fog_range.y - u_fog_range.x), 0.0, 1.0);
    f_color = vec4(mix(rgb, u_fog_color, f), u_alpha);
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
uniform vec3 u_light; uniform vec3 u_ambient_rgb; uniform vec3 u_sun_rgb; uniform float u_lit; uniform vec3 u_cam;
uniform vec3 u_color; uniform float u_use_tex; uniform sampler2D u_tex;
uniform vec3 u_fog_color; uniform vec2 u_fog_range;
in vec3 v_normal; in vec2 v_uv; in vec3 v_world;
out vec4 f_color;
void main() {
    vec4 base = vec4(u_color, 1.0);
    if (u_use_tex > 0.5) {
        vec4 t = texture(u_tex, v_uv);
        base = vec4(t.rgb, 1.0);   // a textured material draws its image, not its colour; alpha is ignored (lab)
    }
    vec3 n = normalize(v_normal);
    if (!gl_FrontFacing) n = -n;         // shapes are drawn two-sided
    float d = max(dot(n, u_light), 0.0);
    vec3 shade = u_lit > 0.5 ? (u_ambient_rgb + u_sun_rgb * d) : vec3(0.25);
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
uniform float u_bias;
in vec2 in_corner; out vec2 v_uv;
void main() {
    vec4 c = u_vp * vec4(u_anchor, 1.0);
    vec2 px = u_offset + (in_corner - vec2(0.5, 0.0)) * u_size;
    c.xy += px * 2.0 / u_viewport * c.w;
    c.z = max(c.z - u_bias, -c.w + 0.01);   // a small pull toward the camera, so the label is not cut by its own anchor
    gl_Position = c;
    v_uv = vec2(in_corner.x, 1.0 - in_corner.y);
}
"""
_LABEL_FRAG = """
#version 330
uniform sampler2D u_tex; uniform float u_alpha;
in vec2 v_uv; out vec4 f_color;
void main() { vec4 t = texture(u_tex, v_uv); f_color = vec4(t.rgb, t.a * u_alpha); }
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


def label_fade(dist: float, limit: float) -> float:
    """Opacity of a label ``dist`` metres from the camera: 1 up to ``limit - LABEL_FADE_BAND``, linear down to 0
    at ``limit``, 0 beyond it (and for NaN)."""
    if not dist < limit:
        return 0.0
    return min(1.0, (limit - dist) / LABEL_FADE_BAND)


@dataclass
class SceneView:
    """What the app adds to one frame: drawn poses, the object to hide, the box unit, and the chat panels.

    ``poses`` maps ghost index to the ``(position, angle)`` to draw instead of the world's received transform
    (the glide of other objects, the walker's own pose). ``hide_index`` is not drawn (the own avatar in first
    person). ``box_unit`` is the edge of a box for a shape-less object with no scale (the character height).
    """

    poses: Dict[int, Tuple[Tuple[float, float, float], float]] = field(default_factory=dict)
    hide_index: int = -1
    own_index: int = -1      # no name label or chat bubble over the own avatar (the real client draws none)
    box_unit: float = 0.0
    show_all_names: bool = False    # the debugging key: a label over every object
    labels_visible: bool = True     # False with the HUD off
    chat_lines: Sequence[str] = ()
    entry_line: str = ""


def select_visible(objects: Any, poses: Dict[int, Any], overrides: Dict[int, Any], hide_index: int,
                   eye: Sequence[float], limit: int, max_distance: float = OBJECT_CUT_DISTANCE) -> List[Any]:
    """The nearest ``limit`` visible GameObjects with finite positions within ``max_distance`` of the eye
    (centre distance, a hard cut), nearest first.

    ``poses`` are the app's drawn poses, ``overrides`` the script overrides by ghost index. Per object only
    the script's ``visible`` flag and position are read, from the override's resolved values (cached per
    version, :func:`pyreborn3d.world.resolved_override`); nothing else of an override is resolved for an object
    that does not survive the cut."""
    objs: List[Any] = []
    where: List[Any] = []
    for o in objects:
        if o.class_name != "GameObject" or o.index == hide_index:
            continue
        ov = overrides.get(o.index)
        shown = pos = None
        if ov is not None:
            r = resolved_override(ov)
            shown, pos = r.visible, r.position
        if shown is False or (shown is None and o.flags & FLAG_HIDDEN):
            continue
        if pos is None:
            pose = poses.get(o.index)
            pos = pose[0] if pose is not None else o.position
        objs.append(o)
        where.append(pos)
    if not objs:
        return objs
    arr = np.asarray(where, dtype=np.float64)
    d2 = ((arr - eye) ** 2).sum(axis=1)
    d2[~np.isfinite(d2)] = np.inf
    d2[d2 > max_distance * max_distance] = np.inf
    order = np.argsort(d2, kind="stable")[:limit]
    return [objs[i] for i in order if np.isfinite(d2[i])]


_NO_UNIFORM = object()


def _set(prog: moderngl.Program, name: str, value: Any) -> None:
    """Write a uniform the program has (one that was optimised out is skipped). The uniform objects are looked up
    once per program and name: the object pass sets a few of them per part per object per frame."""
    cache = getattr(prog, "_uniform_cache", None)
    if cache is None:
        cache = {}
        try:
            prog._uniform_cache = cache          # type: ignore[attr-defined]
        except AttributeError:
            pass
    uniform = cache.get(name, _NO_UNIFORM)
    if uniform is _NO_UNIFORM:
        uniform = cache[name] = prog[name] if name in prog else None
    if uniform is None:
        return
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


class _Instanced:
    """One mesh drawn for many instances in one call: per instance (x, y, z, angle, r, g, b) as float32."""

    ROW_FLOATS = 7

    def __init__(self, ctx: moderngl.Context, prog: moderngl.Program, mesh: np.ndarray, indices: np.ndarray,
                 capacity: int) -> None:
        self.capacity = capacity
        self.count = len(indices)
        self.vbo = ctx.buffer(mesh.tobytes())
        self.ibo = ctx.buffer(indices.tobytes())
        self.inst = ctx.buffer(reserve=capacity * self.ROW_FLOATS * 4)
        self.vao = ctx.vertex_array(prog, [(self.vbo, "3f 3f 3f 1f", "in_pos", "in_normal", "in_color", "in_role"),
                                           (self.inst, "3f 1f 3f/i", "in_origin", "in_angle", "in_tint")],
                                    self.ibo, index_element_size=2)

    def draw(self, rows: List[Tuple[float, ...]]) -> None:
        rows = rows[:self.capacity]
        if not rows:
            return
        self.inst.write(np.asarray(rows, dtype=np.float32).tobytes())
        self.vao.render(moderngl.TRIANGLES, instances=len(rows))

    def release(self) -> None:
        for r in (self.vao, self.inst, self.ibo, self.vbo):
            r.release()


def _parts_mesh(parts: Sequence[Any]) -> Tuple[np.ndarray, np.ndarray]:
    """Vertices (pos, normal, colour, role: 1 takes the instance tint) and indices of boxes joined into one mesh."""
    unit, uidx = box_mesh(1.0)
    verts, idx = [], []
    for part in parts:
        base = len(verts)
        own = part.role == "body"
        colour = (1.0, 1.0, 1.0) if own else figure.ROLE_COLORS[part.role]
        for v in unit:
            verts.append([v[0] * part.size[0] + part.center[0], v[1] * part.size[1] + part.center[1],
                          v[2] * part.size[2] + part.center[2], v[3], v[4], v[5], *colour, 1.0 if own else 0.0])
        idx.extend(int(i) + base for i in uidx)
    return np.array(verts, dtype=np.float32), np.array(idx, dtype=np.uint16)


class _OnePart:
    """A shape of one part (the native fallback for a part a server program could not draw)."""

    def __init__(self, part: Any) -> None:
        self.parts = (part,)


class Renderer:
    def __init__(self, ctx: moderngl.Context, assets: Optional[AssetStore] = None,
                 server_shaders: bool = False) -> None:
        self.ctx = ctx
        #: compiled server shader pairs; None while server shaders are off (the default)
        self.shader_cache: Optional[ShaderCache] = ShaderCache(ctx) if server_shaders else None
        self.object_shaders: Optional[ObjectShaders] = ObjectShaders(self.shader_cache) if server_shaders else None
        self.lit = ctx.program(vertex_shader=_LIT_VERT, fragment_shader=_LIT_FRAG)
        self.label = ctx.program(vertex_shader=_LABEL_VERT, fragment_shader=_LABEL_FRAG)
        self.overlay = ctx.program(vertex_shader=_OVERLAY_VERT, fragment_shader=_TEXT_FRAG)
        self.sky = ctx.program(vertex_shader=_SKY_VERT, fragment_shader=_SKY_FRAG)
        self.shape_prog = ctx.program(vertex_shader=_SHAPE_VERT, fragment_shader=_SHAPE_FRAG)
        self.terrain_prog = ctx.program(vertex_shader=_TERRAIN_VERT, fragment_shader=_TERRAIN_FRAG)
        self.water_prog = ctx.program(vertex_shader=_WATER_VERT, fragment_shader=_WATER_FRAG)
        self.skybox = ctx.program(vertex_shader=_SKYBOX_VERT, fragment_shader=_SKYBOX_FRAG)
        self.flat = ctx.program(vertex_shader=_FLAT_VERT, fragment_shader=_FLAT_FRAG)
        self.fig = ctx.program(vertex_shader=_FIG_VERT, fragment_shader=_LIT_FRAG)
        self.gpu = GpuAssets(ctx, self.shape_prog, assets)
        self._sky_vaos = [ctx.vertex_array(self.skybox, [(ctx.buffer(data.tobytes()), "3f 2f 1f", "in_pos", "in_uv",
                                                          "in_fog")]) for data in build_sky_faces()]
        self.shapes_drawn = 0
        self.grass = GrassDraw(ctx)
        corners = np.array([0, 0, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1], dtype="f4")
        self._corner_vbo = ctx.buffer(corners.tobytes())
        self.label_vao = ctx.vertex_array(self.label, [(self._corner_vbo, "2f", "in_corner")])
        self.overlay_vao = ctx.vertex_array(self.overlay, [(self._corner_vbo, "2f", "in_corner")])
        self._tri_vbo = ctx.buffer(np.array([-1, -1, 3, -1, -1, 3], dtype="f4").tobytes())
        self.sky_vao = ctx.vertex_array(self.sky, [(self._tri_vbo, "2f", "in_pos")])
        verts, idx = box_mesh()
        self.box = _Mesh(ctx, self.lit, verts, idx)
        ring = [(0.0, 0.0, 0.0)] + [(math.cos(math.tau * k / SHADOW_SEGMENTS), math.sin(math.tau * k / SHADOW_SEGMENTS), 0.0)
                                    for k in range(SHADOW_SEGMENTS)]
        disc = [i for k in range(SHADOW_SEGMENTS) for i in (0, 1 + k, 1 + (k + 1) % SHADOW_SEGMENTS)]
        self.disc = _Mesh(ctx, self.flat, np.array(ring, dtype=np.float32), np.array(disc, dtype=np.uint16),
                          layout=("3f", ("in_pos",)))
        self._figures: Dict[float, Tuple[_Instanced, _Instanced]] = {}
        self.chunks: Dict[Tuple[int, int], _Mesh] = {}
        self.chunk_groups: Dict[Tuple[int, int], List[Tuple[int, int, _Mesh]]] = {}
        self._terrain_textures: frozenset = frozenset()
        self._material_names: List[str] = []
        self._square_size = 0
        self._text: Dict[Tuple[str, int, Tuple[int, ...]], Tuple[moderngl.Texture, int, int]] = {}
        self._hud_key: Optional[Tuple[str, ...]] = None
        self._hud: Optional[Tuple[moderngl.Texture, int, int]] = None
        #: world index -> (mesh key, mesh) of the water blocks drawn last frame
        self._water: Dict[int, Tuple[Any, _Mesh]] = {}
        self._water_built: Dict[int, int] = {}       # frame number each block's mesh was last built in
        self._water_frame = 0
        self.water_rebuilds_per_frame = water_mod.REBUILDS_PER_FRAME
        self.water_rebuilt = 0                       # meshes built in the last frame
        self.water_drawn = 0
        #: seconds for the wave phase; replaceable (tests pin it)
        self.water_clock = time.monotonic
        self._eye_xy = (0.0, 0.0)
        self._vp_bytes = space.gl_bytes(np.identity(4))
        self._view = SceneView()
        self._panel: Dict[str, Tuple[Tuple[str, ...], Any]] = {}
        self.triangles = 0
        self._matrix_cache: Dict[Tuple[float, ...], Any] = {}
        self._replica_cache: Dict[Tuple[Any, ...], Any] = {}
        self._objects_started = 0.0
        self.replicas_drawn = 0
        self._part_look: Any = None            # the colour and texture flag last written to the shape program
        self.labels_drawn = 0
        self.depth_near = space.NEAR_PLANE      # the near plane of the last frame (see _depth_camera)
        self.objects_drawn = 0
        self.draw_calls = 0
        self._effs: Dict[int, Tuple[Any, EffectiveObject]] = {}
        self._overrides: Any = None
        self.environment: Optional[EffectiveEnvironment] = None
        self._programs: Dict[int, ServerProgram] = {}     # this frame: objects drawn by a server program
        self._view_m = np.identity(4)
        self._proj_m = np.identity(4)
        self._eye = (0.0, 0.0, 0.0)
        self.pose_scales_ignored = 0
        #: objects whose script gave a shader that was not run because server shaders are off (cumulative; the
        #: app's one-time hint reads it)
        self.shader_pairs_skipped = 0
        self.server_draws = 0
        self.overrides_applied = 0
        # the script overlay: one RGBA texture, uploaded only when it changed
        self._overlay_tex: Optional[moderngl.Texture] = None
        self._overlay_size = (0, 0)
        self.overlay_visible = False
        self.overlay_uploads = 0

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

    # -- replicator cover -----------------------------------------------------

    def update_cover(self, world: Any, eye_xy: Tuple[float, float]) -> int:
        """One frame of grass: step the world's cover around the control object (the eye when there is none)
        and upload the instance arrays when they were rebuilt. A texture counts as loaded once it is on the GPU
        (asking for it here queues the file). Returns the placement work done."""
        own = world.own_position
        control = own if own is not None else (eye_xy[0], eye_xy[1], 0.0)
        self.gpu.replica_keys = world.cover.shape_keys
        work = world.cover.step(control, world.terrain, lambda name: self.gpu.texture(name) is not None,
                                shape_loaded=lambda name: self.gpu.shape(name) is not None)
        self.grass.upload(world.cover)
        return work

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
               hud_lines: Sequence[str] = (), view: Optional[SceneView] = None) -> None:
        self._view = view if view is not None else SceneView()
        ctx = self.ctx
        width, height = size
        aspect = width / max(height, 1)
        camera.fov_degrees = float(max(0, min(179, world.field_of_view)))
        self.gpu.update()
        self._effs = {}
        self._overrides = getattr(world, "overrides", None)
        objects = self._visible_objects(world, camera.eye)
        camera = self._depth_camera(world, camera, objects)
        self.pose_scales_ignored = 0
        self.overrides_applied = 0
        self.server_draws = 0
        self._part_look = None
        self._programs = {}
        if self.shader_cache is not None:
            self.shader_cache.begin_frame()
        env = self.environment = effective_environment(world.sky, world.sun, self._overrides)
        horizon, zenith = env.horizon, env.zenith
        vp = camera.view_projection(aspect)
        eye = camera.eye
        self._view_m, self._proj_m = camera.view_matrix(), camera.projection(aspect)
        self._eye = tuple(float(v) for v in eye)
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
        if env.sky_textures:
            self._draw_sky_box(world.sky, camera, aspect, horizon)

        ctx.enable(moderngl.DEPTH_TEST | moderngl.CULL_FACE)
        for prog in (self.lit, self.shape_prog):
            for name, val in self._light_uniforms(env, eye):
                _set(prog, name, val)
        _set(self.shape_prog, "u_vp", space.gl_bytes(vp))
        _set(self.shape_prog, "u_tex", 0)
        _set(self.skybox, "u_tex", 0)
        _set(self.lit, "u_vp", space.gl_bytes(vp))
        self._vp_bytes = space.gl_bytes(vp)
        ident = np.identity(4)
        _set(self.lit, "u_model", space.gl_bytes(ident))
        _set(self.lit, "u_normal", space.gl_bytes(np.identity(3).reshape(3, 3)))
        _set(self.lit, "u_tint", (1.0, 1.0, 1.0))
        for mesh in self.chunks.values():
            mesh.vao.render(moderngl.TRIANGLES)
        self._draw_textured_terrain(world, eye, env, vp)

        self._draw_shadows(world, objects, vp)
        self._draw_objects(world, objects)
        self._draw_replicas(world, eye)
        own = world.own_position
        self.grass.draw(world.cover, self.gpu.texture, self._light_uniforms(env, eye), space.gl_bytes(vp),
                        (own[0], own[1]) if own is not None else (float(eye[0]), float(eye[1])))
        self._draw_water(world, eye, env, vp, camera.near, camera.far)

        ctx.enable(moderngl.BLEND)
        ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        ctx.depth_mask = False
        self._draw_labels(objects, vp, eye, size, camera.near)
        ctx.disable(moderngl.DEPTH_TEST)
        self._draw_overlay(size)
        self._draw_hud(hud_lines, size)
        self._draw_chat_panels(self._view, size)
        ctx.depth_mask = True

    def _depth_camera(self, world: Any, camera: space.Camera, objects: List[Any]) -> space.Camera:
        """The camera with this frame's near plane: grown with the clearance above the terrain under the eye
        (:func:`space.depth_near`), so a high camera over a large scene keeps its depth resolution. The caller's
        camera is not changed; with no terrain under the eye (none yet, a hole, an unarrived chunk) the base
        plane stands."""
        self.depth_near = camera.near
        if not world.terrain.chunk_count:
            return camera
        eye = camera.eye
        sample = sample_terrain(world.terrain, eye[0], eye[1])
        ground = sample.height if sample.height is not None else (0.0 if sample.status == OUTSIDE else None)
        if ground is None:
            return camera
        nearest = math.inf
        if objects:
            nearest = float(np.linalg.norm(np.asarray(objects[0].position, dtype=np.float64) - eye))
        near = space.depth_near(camera.near, float(eye[2]) - ground, nearest)
        if near == camera.near or near >= camera.far * 0.5:
            return camera
        self.depth_near = near
        return dataclasses.replace(camera, near=near)

    @staticmethod
    def _light_uniforms(env: EffectiveEnvironment, eye: np.ndarray) -> List[Tuple[str, Any]]:
        """The lighting and fog uniforms every lit program shares, from the frame's environment."""
        return [("u_light", tuple(float(v) for v in env.light_to)),
                ("u_ambient_rgb", tuple(float(v) for v in env.ambient_rgb)),
                ("u_sun_rgb", tuple(float(v) for v in env.sun_rgb)),
                ("u_cam", tuple(float(v) for v in eye)), ("u_fog_color", tuple(float(v) for v in env.horizon)),
                ("u_fog_range", (float(env.fog_start), float(env.fog_end)))]

    def _draw_textured_terrain(self, world: Any, eye: np.ndarray, env: EffectiveEnvironment, vp: np.ndarray) -> None:
        if not self.chunk_groups:
            return
        prog = self.terrain_prog
        sq = float(world.terrain.square_size or 1)
        extra = [("u_uv_scale", 1.0 / (TEXTURE_SQUARES * sq)), ("u_tex_a", 0), ("u_tex_b", 1)]
        for name, val in self._light_uniforms(env, eye) + extra:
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

    def _draw_water(self, world: Any, eye: np.ndarray, env: EffectiveEnvironment, vp: np.ndarray,
                    near: float, far: float) -> None:
        """Water blocks: translucent surfaces after every opaque pass (terrain, shapes, shadows), before labels
        and overlays. Depth-tested but not depth-writing, so terrain and objects below show through and a later
        surface is not hidden by an earlier one; blocks are drawn far to near. The surface is biased toward the
        camera (water.bias_terms: centimetres along the ray to the eye, not a depth fraction) so it wins a tie with the terrain at the shoreline."""
        surfs = water_mod.surfaces(getattr(world, "water", None) or {})
        self.water_drawn = 0
        live = {s.index for s in surfs}
        for index in [i for i in self._water if i not in live]:
            self._water.pop(index)[1].release()
            self._water_built.pop(index, None)
        if not surfs:
            return
        ctx, prog = self.ctx, self.water_prog
        ex, ey = float(eye[0]), float(eye[1])
        surfs.sort(key=lambda s: -((s.centre[0] - ex) ** 2 + (s.centre[1] - ey) ** 2))
        for name, val in self._light_uniforms(env, eye):
            if name in ("u_cam", "u_fog_color", "u_fog_range"):
                _set(prog, name, val)
        _set(prog, "u_vp", space.gl_bytes(vp))
        bias_m, bias_step = water_mod.bias_terms(near, far)
        _set(prog, "u_bias_m", bias_m)
        _set(prog, "u_bias_step", bias_step)
        _set(prog, "u_repeat", water_mod.TEXTURE_METRES)
        _set(prog, "u_time", float(self.water_clock() % water_mod.WAVE_PERIOD))
        _set(prog, "u_tex", 0)
        ctx.enable(moderngl.DEPTH_TEST | moderngl.BLEND)
        ctx.disable(moderngl.CULL_FACE)               # seen from below as well
        ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        ctx.depth_mask = False
        self._water_frame += 1
        stale = [(s.index, self._water_built.get(s.index, -1)) for s in surfs
                 if self._water.get(s.index) is None or self._water[s.index][0] != s.key()]
        may_build = water_mod.pick_rebuilds(stale, self.water_rebuilds_per_frame)
        self.water_rebuilt = 0
        for surf in surfs:
            hit = self._water.get(surf.index)
            if hit is None or hit[0] != surf.key():
                if surf.index in may_build:
                    if hit is not None:
                        hit[1].release()
                    verts, idx = water_mod.surface_mesh(surf)
                    hit = (surf.key(), _Mesh(ctx, prog, verts, idx, layout=("3f", ("in_pos",))))
                    self._water[surf.index] = hit
                    self._water_built[surf.index] = self._water_frame
                    self.water_rebuilt += 1
                elif hit is None:
                    continue                  # nothing to draw for it yet; its turn comes
            tex = self.gpu.texture(surf.texture) if surf.texture else None
            if tex is not None:
                tex.repeat_x = tex.repeat_y = True
                tex.use(0)
            _set(prog, "u_has_tex", 1.0 if tex is not None else 0.0)
            _set(prog, "u_alpha", float(surf.alpha))
            _set(prog, "u_tint", water_mod.TINT)
            _set(prog, "u_wave", float(surf.wave))
            hit[1].vao.render(moderngl.TRIANGLES)
            self.water_drawn += 1
        ctx.depth_mask = True
        ctx.enable(moderngl.CULL_FACE)

    def _draw_sky_box(self, sky: Any, camera: space.Camera, aspect: float, fog: Tuple[float, float, float]) -> None:
        """The textured box faces whose images are loaded; a face without its image stays the gradient."""
        if sky is None or not sky.init or not sky.options[0]:
            return
        names = [n.strip() for n in sky.textures.split(",")][:SKY_FACES]
        # entry 5 is the bottom face, drawn as a floor only when the second sky flag asks for it
        draw_bottom = bool(sky.options[1])
        faces = [(i, self.gpu.texture(n)) for i, n in enumerate(names)
                 if n and n != "-" and (i != BOTTOM_FACE or draw_bottom)]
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
        """The nearest MAX_OBJECTS visible GameObjects with finite positions, nearest first. A script's
        ``visible`` wins over the ghost's hidden flag while it is set. Only the values the cut needs are
        resolved here (:func:`select_visible`); the full override is resolved later, for the survivors."""
        store = self._overrides
        overrides = store.objects if store is not None and getattr(store, "objects", None) else {}
        return select_visible(world.objects.values(), self._view.poses, overrides, self._view.hide_index, eye,
                              MAX_OBJECTS)

    def _eff(self, obj: Any) -> EffectiveObject:
        """``obj`` as drawn this frame: the app's pose (glide) with the script overrides on top, validated."""
        hit = self._effs.get(obj.index)
        if hit is not None and hit[0] is obj:
            return hit[1]
        pos, angle = self._view.poses.get(obj.index, (obj.position, obj.angle))
        store = self._overrides
        ov = store.objects.get(obj.index) if store is not None and getattr(store, "objects", None) else None
        eff = effective_object(obj, ov, pos, angle)
        if eff.overridden:
            self.overrides_applied += 1
        if eff.pose_in_scale or (ov is not None and getattr(ov, "shaders", None)):
            program = self._server_program(obj.index, ov)       # a pair, or one stage with the client's default
            if program is not None:
                self._programs[obj.index] = program
            elif eff.pose_in_scale:
                scale = native_scale(eff.scale, "vertex shader", False)
                if scale != tuple(eff.scale):
                    eff.scale = scale
                    self.pose_scales_ignored += 1
        self._effs[obj.index] = (obj, eff)
        return eff

    def _server_program(self, index: int, ov: Any) -> Optional[ServerProgram]:
        """The compiled program for an object's shader pair; None when off, refused, or not compiled yet. The
        keys are the override's stored hashes (no shader text is hashed per frame) and the object keeps its
        last good program while newer text of the same shape waits (:class:`.object_shaders.ObjectShaders`)."""
        slots = self.object_shaders
        if slots is None:
            if any((getattr(ov, "shaders", None) or {}).values()):
                self.shader_pairs_skipped += 1
            return None
        return slots.program(index, ov)

    def enable_server_shaders(self) -> None:
        """Turn server shaders on for the rest of the session (the user's key). Every program still goes through
        the validator and the cache's compile path as it arrives; the effective-object cache is dropped so the
        next frame asks for programs."""
        if self.shader_cache is None:
            self.shader_cache = ShaderCache(self.ctx)
            self.object_shaders = ObjectShaders(self.shader_cache)
            self._effs = {}

    @property
    def shader_status(self) -> str:
        """One HUD line: are server shaders on, how many programs are compiled and refused."""
        cache = self.shader_cache
        if cache is None:
            return "server shaders off"
        if cache.disabled is not None:
            return "server shaders off for this session (%s)" % cache.disabled
        return "server shaders on: %d compiled, %d refused, %d objects drawn" % (
            cache.stats.get("compiled", 0), cache.stats.get("refused", 0), self.server_draws)

    def _pose(self, obj: Any) -> Tuple[Tuple[float, float, float], float]:
        eff = self._eff(obj)
        return eff.position, eff.angle

    def _box_geometry(self, obj: Any) -> Tuple[Tuple[float, float, float], float, float]:
        """(scale, z lift, half height) of the box drawn for ``obj`` when it has no shape."""
        unit = self._view.box_unit
        scale = self._eff(obj).scale
        if any(scale) or unit <= 0:
            sz = scale[2] if any(scale) else 1.0
            return scale, 0.0, BOX_EXTENT * sz / 2.0
        k = unit / BOX_EXTENT
        lift = unit / 2.0 if obj.nickname else 0.0    # a player's origin is at its feet
        return (k, k, k), lift, lift + unit / 2.0

    def _is_player(self, obj: Any) -> bool:
        return bool(obj.nickname) or obj.index == self._view.own_index

    def _draw_shadows(self, world: Any, objects: List[Any], vp: np.ndarray) -> None:
        """A dark translucent disc on the ground under every player, so feet contact and movement read."""
        unit = self._view.box_unit
        players = [o for o in objects if self._eff(o).shadow is not False
                   and (self._is_player(o) or self._eff(o).shadow)] if unit > 0 else []
        if not players:
            return
        ctx = self.ctx
        ctx.enable(moderngl.BLEND)
        ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        ctx.disable(moderngl.CULL_FACE)
        ctx.depth_mask = False
        _set(self.flat, "u_vp", space.gl_bytes(vp))
        _set(self.flat, "u_rgba", SHADOW_RGBA)
        radius = SHADOW_RADIUS * unit
        for obj in players[:MAX_LABELS]:
            x, y, z = self._pose(obj)[0]
            centre = sample_terrain(world.terrain, x, y)
            if centre.status in (HOLE, OUTSIDE, MISSING):
                continue                  # no ground under the feet: a disc here would follow a fall
            heights = [sample_terrain(world.terrain, x + dx, y + dy).height
                       for dx, dy in ((0.0, 0.0), (radius, 0.0), (-radius, 0.0), (0.0, radius), (0.0, -radius))]
            heights = [h for h in heights if h is not None]
            ground = max(heights) if heights else z          # no terrain under it: the plane of its feet
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(ground)):
                continue
            _set(self.flat, "u_origin", (float(x), float(y), float(ground + SHADOW_LIFT * unit)))
            _set(self.flat, "u_radius", float(radius))
            self.disc.vao.render(moderngl.TRIANGLES)
        ctx.depth_mask = True
        ctx.enable(moderngl.CULL_FACE)
        ctx.disable(moderngl.BLEND)

    def _figure_meshes(self, unit: float) -> Tuple[_Instanced, _Instanced]:
        """(full figure, slim stand-in) instanced meshes for a character ``unit`` tall, built once per unit."""
        pair = self._figures.get(unit)
        if pair is None:
            full_v, full_i = _parts_mesh(figure.figure_parts(unit))
            far = [figure.Part((0.0, 0.0, 0.5 * unit), (0.45 * unit, 0.3 * unit, unit), "body")]
            far_v, far_i = _parts_mesh(far)
            pair = self._figures[unit] = (_Instanced(self.ctx, self.fig, full_v, full_i, FIGURES_FULL),
                                          _Instanced(self.ctx, self.fig, far_v, far_i, MAX_OBJECTS))
            if len(self._figures) > 8:
                for old in self._figures.pop(next(iter(self._figures))):
                    old.release()
        return pair

    def _draw_figures(self, rows: List[Tuple[float, ...]]) -> None:
        """Draw the collected player rows: the nearest FIGURES_FULL as full figures, the rest as stand-ins, in
        two instanced calls (rows are nearest first)."""
        full, far = self._figure_meshes(self._view.box_unit)
        self.ctx.disable(moderngl.BLEND)
        _set(self.fig, "u_vp", self._vp_bytes)
        for name in ("u_light", "u_ambient_rgb", "u_sun_rgb", "u_cam", "u_fog_color", "u_fog_range"):
            if name in self.lit:
                _set(self.fig, name, self.lit[name].value)
        _set(self.fig, "u_tint", (1.0, 1.0, 1.0))
        full.draw(rows[:FIGURES_FULL])
        far.draw(rows[FIGURES_FULL:])
        self.draw_calls += (1 if rows else 0) + (1 if len(rows) > FIGURES_FULL else 0)

    def _draw_objects(self, world: Any, objects: List[Any]) -> None:
        self.objects_drawn = 0
        self.shapes_drawn = 0
        self.draw_calls = 0
        env = self.environment
        lit = 1.0 if (env.lit if env is not None else world.sun is not None) else 0.0
        started = self._objects_started = time.perf_counter()
        rows: List[Tuple[float, ...]] = []
        figures_ok = self._view.box_unit > 0 and MAX_DRAW_CALLS >= 2
        for obj in objects:
            if time.perf_counter() - started > OBJECT_TIME_BUDGET_S or self.draw_calls >= MAX_DRAW_CALLS:
                break                 # the nearest objects are first: the rest wait for a cheaper frame
            eff = self._eff(obj)
            pos, angle, axis, scale, shape_name = eff.position, eff.angle, eff.axis, eff.scale, eff.shape
            own = obj.index == world.control_index
            if figures_ok and self._is_player(obj) and not any(scale) and not shape_name:
                if not (all(math.isfinite(v) for v in pos) and math.isfinite(angle)):
                    continue
                rows.append((*pos, angle, *(OWN_COLOR if own else shape_color(shape_name or obj.name))))
                self.objects_drawn += 1
                continue
            mats = self._matrices(pos, axis, angle, scale)
            if mats is None:
                continue    # never let a non-finite value reach a matrix
            model, normal, model_b, normal_b = mats
            shape = self.gpu.shape(shape_name) if shape_name else None
            program = self._programs.get(obj.index)
            if shape is not None and program is not None and self.draw_calls + len(shape.parts) <= MAX_DRAW_CALLS:
                self._draw_shape_server(shape, program, model, normal, lit)
                self.draw_calls += len(shape.parts)
                self.shapes_drawn += 1
                self.objects_drawn += 1
                self.server_draws += 1
                continue
            if shape is not None and self.draw_calls + len(shape.parts) <= MAX_DRAW_CALLS:
                self._draw_shape(shape, model, normal, lit, model_b, normal_b)
                self.draw_calls += len(shape.parts)
                self.shapes_drawn += 1
                self.objects_drawn += 1
                continue
            color = OWN_COLOR if own else shape_color(shape_name or obj.name)
            if (self._is_player(obj) and figures_ok and not any(scale)
                    and self.draw_calls + 2 <= MAX_DRAW_CALLS):
                rows.append((*pos, angle, *color))       # a shape that is not ready or too big: the stand-in
                self.objects_drawn += 1
                continue
            if self.draw_calls + 1 > MAX_DRAW_CALLS:
                continue
            bscale, lift, _half = self._box_geometry(obj)
            model = space.model_matrix((pos[0], pos[1], pos[2] + lift), axis, angle, bscale)
            normal = space.normal_matrix(axis, angle, bscale)
            _set(self.lit, "u_model", space.gl_bytes(model))
            _set(self.lit, "u_normal", space.gl_bytes(normal))
            _set(self.lit, "u_tint", color)
            self.box.vao.render(moderngl.TRIANGLES)
            self.draw_calls += 1
            self.objects_drawn += 1
        if rows:
            self._draw_figures(rows)

    def _draw_replicas(self, world: Any, eye: np.ndarray) -> None:
        """The shape replicators' copies: the nearest MAX_REPLICA_DRAWS within OBJECT_CUT_DISTANCE of the eye,
        through the ordinary shape draw, after the objects. They count in ``draw_calls`` and stop when the
        object pass's call or time budget is spent, so the objects always win."""
        self.replicas_drawn = 0
        cover = world.cover
        if not cover.shape_copies:
            return
        if time.perf_counter() - self._objects_started > OBJECT_TIME_BUDGET_S or self.draw_calls >= MAX_DRAW_CALLS:
            return                    # the objects used the budget: no scan of the copies this frame
        env = self.environment
        lit = 1.0 if (env.lit if env is not None else world.sun is not None) else 0.0
        for row in cover.nearest_shapes((float(eye[0]), float(eye[1])), MAX_REPLICA_DRAWS, OBJECT_CUT_DISTANCE):
            if time.perf_counter() - self._objects_started > OBJECT_TIME_BUDGET_S or self.draw_calls >= MAX_DRAW_CALLS:
                break
            shape = self.gpu.shape(row[0])
            if shape is None or self.draw_calls + len(shape.parts) > MAX_DRAW_CALLS:
                continue
            mats = self._replica_matrices(row)
            self._draw_shape(shape, mats[0], mats[1], lit, mats[2], mats[3])
            self.draw_calls += len(shape.parts)
            self.shapes_drawn += 1
            self.replicas_drawn += 1

    def _replica_matrices(self, row: Tuple[Any, ...]) -> Tuple[np.ndarray, np.ndarray, bytes, bytes]:
        """(model, normal matrix, their GL bytes) of one copy row; kept by row (rows are immutable and static)."""
        hit = self._replica_cache.get(row)
        if hit is None:
            model, normal = space.replica_matrices(row[1:4], row[4:7], row[7:10])
            hit = (model, normal, space.gl_bytes(model), space.gl_bytes(normal))
            if len(self._replica_cache) >= REPLICA_MATRIX_LIMIT:
                self._replica_cache.clear()
            self._replica_cache[row] = hit
        return hit

    def _draw_shape_server(self, shape: Any, program: ServerProgram, model: np.ndarray, normal: np.ndarray,
                           lit: float) -> None:
        """Every part through the server program (model includes the scale); a part it cannot draw goes the
        native way with ``scale.x`` as 1."""
        state = DrawState(model=model, view=self._view_m, projection=self._proj_m, camera_position=self._eye)
        native = None
        self.ctx.disable(moderngl.CULL_FACE)
        for part in shape.parts:
            tex = self.gpu.texture(part.texture) if part.texture else None
            if tex is not None:
                tex.repeat_x = tex.repeat_y = True
            state.color = (*part.color[:3], 1.0)
            if program.draw_part(part, state, tex, None):
                continue
            if native is None:
                fixed = model.copy()
                col = fixed[:3, 0]
                length = float(np.linalg.norm(col))
                if length > 1e-9:
                    fixed[:3, 0] = col / length        # scale.x 1, like native_scale
                native = fixed
            self._draw_shape(_OnePart(part), native, normal, lit)
        self.ctx.enable(moderngl.CULL_FACE)

    def _matrices(self, pos: Any, axis: Any, angle: float, scale: Any) -> Optional[Tuple[np.ndarray, np.ndarray, bytes, bytes]]:
        """(model, normal matrix, their GL bytes) for a transform, None when any value is non-finite. Objects
        mostly stand still, so the result is kept by transform (bounded; cleared when full)."""
        key = (*pos, *axis, angle, *scale)
        hit = self._matrix_cache.get(key)
        if hit is None:
            model = space.model_matrix(pos, axis, angle, scale)
            normal = space.normal_matrix(axis, angle, scale)
            hit = (model, normal, space.gl_bytes(model), space.gl_bytes(normal)) \
                if np.isfinite(model).all() and np.isfinite(normal).all() else False
            if len(self._matrix_cache) >= MATRIX_CACHE_LIMIT:
                self._matrix_cache.clear()
            self._matrix_cache[key] = hit
        return hit or None

    def _draw_shape(self, shape: Any, model: np.ndarray, normal: np.ndarray, lit: float,
                    model_b: Optional[bytes] = None, normal_b: Optional[bytes] = None) -> None:
        prog = self.shape_prog
        _set(prog, "u_model", model_b if model_b is not None else space.gl_bytes(model))
        _set(prog, "u_normal", normal_b if normal_b is not None else space.gl_bytes(normal))
        _set(prog, "u_lit", lit)
        self.ctx.disable(moderngl.CULL_FACE)
        for part in shape.parts:
            tex = self.gpu.texture(part.texture) if part.texture else None
            colour, use_tex = part_appearance(part.color, part.texture, tex.size if tex is not None else None)
            tex = tex if use_tex else None
            look = (colour, tex is not None)
            if look != self._part_look:               # most parts of most objects repeat the previous look
                self._part_look = look
                _set(prog, "u_color", colour)
                _set(prog, "u_use_tex", 1.0 if tex is not None else 0.0)
            if tex is not None:
                if not tex.repeat_x:
                    tex.repeat_x = tex.repeat_y = True
                tex.use(0)
            part.vao.render(moderngl.TRIANGLES)
        self.ctx.enable(moderngl.CULL_FACE)

    def _draw_labels(self, objects: List[Any], vp: np.ndarray, eye: np.ndarray, size: Tuple[int, int],
                     near: float = space.NEAR_PLANE) -> None:
        """Labels for the nearest objects (``objects`` is sorted nearest first), at most MAX_LABELS."""
        self.labels_drawn = 0
        if not self._view.labels_visible:
            return
        _set(self.label, "u_vp", space.gl_bytes(vp))
        _set(self.label, "u_viewport", (float(size[0]), float(size[1])))
        _set(self.label, "u_bias", LABEL_DEPTH_BIAS)
        show_all = self._view.show_all_names
        for obj in objects:
            if self.labels_drawn >= MAX_LABELS:
                break
            if obj.index == self._view.own_index:
                continue
            name, chat = label_lines(obj.name, obj.nickname, obj.chat, show_all)
            if not name and not chat:
                continue
            pos = self._pose(obj)[0]
            _bs, _lift, half = self._box_geometry(obj)
            gap = 0.2 * self._view.box_unit if self._view.box_unit > 0 else 0.4
            anchor = (pos[0], pos[1], pos[2] + half + gap)
            dist = float(np.linalg.norm(np.asarray(anchor) - eye))
            if not dist <= LABEL_MAX_DISTANCE:    # also false for NaN
                continue
            hit = space.project_point(vp, anchor, near)
            if hit is None or abs(hit[0]) > hit[2] * 1.5 or abs(hit[1]) > hit[2] * 1.5:
                continue
            y = 4.0
            if name:
                color = tuple(obj.nick_color[:3]) if obj.nickname else (255, 255, 255)
                limit = LABEL_PLAYER_RANGE if obj.nickname else LABEL_TEXT_RANGE
                y = self._draw_label(anchor, name, LABEL_TEXT_SIZE, color, y, label_fade(dist, limit))
            if chat:
                self._draw_label(anchor, chat, CHAT_TEXT_SIZE, (255, 235, 120), y + 2.0,
                                 label_fade(dist, LABEL_PLAYER_RANGE))

    def _draw_label(self, anchor: Tuple[float, float, float], text: str, size: int, color: Sequence[int],
                    y_offset: float, alpha: float = 1.0) -> float:
        if self.labels_drawn >= MAX_LABELS or alpha <= 0.0:
            return y_offset
        tex, w, h = self._text_texture(text, size, color)
        tex.use(0)
        _set(self.label, "u_anchor", anchor)
        _set(self.label, "u_size", (float(w), float(h)))
        _set(self.label, "u_offset", (0.0, y_offset))
        _set(self.label, "u_alpha", float(alpha))
        self.label_vao.render(moderngl.TRIANGLES)
        self.labels_drawn += 1
        return y_offset + h

    # -- the script overlay -----------------------------------------------------

    def update_overlay(self, frame: Any, size: Tuple[int, int]) -> bool:
        """Take one :class:`~pyreborn3d.scripts.overlay.OverlayFrame`. The texture is (re)uploaded only when
        ``frame.changed`` carries pixels of exactly ``size`` (RGBA, top row first); an invisible frame hides
        the quad. Returns True when it uploaded."""
        if frame is None:
            return False
        self.overlay_visible = bool(getattr(frame, "visible", False))
        pixels = getattr(frame, "pixels", None)
        if not (getattr(frame, "changed", False) and self.overlay_visible and pixels):
            return False
        w, h = int(size[0]), int(size[1])
        if w <= 0 or h <= 0 or len(pixels) != w * h * 4:
            self.overlay_visible = False         # a size mismatch (a resize in flight) shows nothing this frame
            return False
        if self._overlay_tex is None or self._overlay_size != (w, h):
            if self._overlay_tex is not None:
                self._overlay_tex.release()
            self._overlay_tex = self.ctx.texture((w, h), 4, pixels)
            self._overlay_tex.filter = (moderngl.NEAREST, moderngl.NEAREST)
            self._overlay_size = (w, h)
        else:
            self._overlay_tex.write(pixels)
        self.overlay_uploads += 1
        return True

    def _draw_overlay(self, size: Tuple[int, int]) -> None:
        """One blended full-window quad, after the scene and before the HUD; nothing when not visible."""
        if not self.overlay_visible or self._overlay_tex is None:
            return
        self.ctx.enable(moderngl.BLEND)
        self.ctx.blend_func = moderngl.SRC_ALPHA, moderngl.ONE_MINUS_SRC_ALPHA
        w, h = self._overlay_size
        self._blit_panel(self._overlay_tex, w, h, 0.0, 0.0, size)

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

    def _panel_texture(self, slot: str, lines: Sequence[str], **style: Any) -> Tuple[Any, int, int]:
        key = tuple(lines)
        cached = self._panel.get(slot)
        if cached is None or cached[0] != key:
            if cached is not None:
                cached[1][0].release()
            w, h, data = render_block(lines, **style)
            tex = self.ctx.texture((w, h), 4, data)
            tex.filter = (moderngl.LINEAR, moderngl.LINEAR)
            cached = self._panel[slot] = (key, (tex, w, h))
        return cached[1]

    def _blit_panel(self, tex: Any, w: int, h: int, x: float, y: float, size: Tuple[int, int]) -> None:
        tex.use(0)
        _set(self.overlay, "u_viewport", (float(size[0]), float(size[1])))
        _set(self.overlay, "u_rect", (x, y, float(w), float(h)))
        self.overlay_vao.render(moderngl.TRIANGLES)

    def _draw_chat_panels(self, view: SceneView, size: Tuple[int, int]) -> None:
        """The chat scrollback in the bottom-left corner and, while typing, the entry line along the bottom."""
        width, height = size
        entry_h = 0
        if view.entry_line:
            tex, w, h = self._panel_texture("entry", [view.entry_line], size=24, background=(0, 0, 0, 200))
            entry_h = h + 8
            self._blit_panel(tex, min(max(w, 320), width - 16), h, 8.0, float(height - entry_h), size)
        elif "entry" in self._panel:
            self._panel.pop("entry")[1][0].release()
        if view.chat_lines:
            tex, w, h = self._panel_texture("chat", list(view.chat_lines), size=22, color=(255, 240, 170))
            self._blit_panel(tex, w, h, 8.0, float(height - entry_h - h - 8), size)
        elif "chat" in self._panel:
            self._panel.pop("chat")[1][0].release()

    def release(self) -> None:
        if self.shader_cache is not None:
            self.shader_cache.release()
            self.shader_cache = None
            self.object_shaders = None
        if self._overlay_tex is not None:
            self._overlay_tex.release()
            self._overlay_tex = None
        for _key, (tex, _w, _h) in self._panel.values():
            tex.release()
        self._panel.clear()
        self.gpu.release()
        self.grass.release()
        for mesh in list(self.chunks.values()) + [self.box, self.disc] + [g for gs in self.chunk_groups.values() for _a, _b, g in gs]:
            mesh.release()
        self.chunks.clear()
        self.chunk_groups.clear()
        for _key, mesh in self._water.values():
            mesh.release()
        self._water.clear()
        for pair in self._figures.values():
            for inst in pair:
                inst.release()
        self._figures.clear()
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

    def release(self) -> None:
        for fbo in (self.msaa, self.plain):
            if fbo is not None:
                for attachment in list(fbo.color_attachments) + ([fbo.depth_attachment] if fbo.depth_attachment else []):
                    attachment.release()
                fbo.release()
        self.msaa = None

    def read_rgb(self) -> bytes:
        """Pixels, bottom row first (GL order)."""
        if self.msaa is not None:
            self.ctx.copy_framebuffer(self.plain, self.msaa)
        return self.plain.read(components=3)
