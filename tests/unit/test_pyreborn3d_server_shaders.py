"""Server-assigned GLSL (pyreborn3d.render.server_shaders): translate, validate, compile, draw.

Every shader text in this file was written for this test in the legacy dialect the 3D scripts
use. The translator and validator tests need nothing but Python; the draw tests need numpy,
moderngl and an EGL context and skip without them. The last test is LOCAL ONLY: it runs the
hosted test server's captured scripts from the session scratch directory (never copied here)
and skips when that directory does not exist.
"""
import math
import os
import random
import time
from types import SimpleNamespace

import pytest

from pyreborn3d.render import server_shaders as S

DEADLINE_S = 1.0


# -- shaders written for these tests (legacy dialect) ------------------------------------------------

#: Selects one block of the s texture coordinate (4 units per block) by the index the object's
#: scale carries (scale.x = 1 + index / 128, read back from the model-view matrix as the captured
#: character shader does), undoes the stretch, and throws every other block outside the clip box.
POSE_VS = """
#version 120
// pose selection by texture-coordinate block
varying vec3 worldPos;
varying vec3 worldNormal;
const float blockWidth = 4.0;
float blockOf(float s) { return floor(s / blockWidth); }
void main()
{
    float scaleX = length(gl_ModelViewMatrix[0].xyz);
    float selected = floor((scaleX - 1.0) * 128.0 + 0.5);
    float block = blockOf(gl_MultiTexCoord0.s);
    vec4 v = gl_Vertex;
    v.x /= scaleX;
    worldPos = v.xyz;
    worldNormal = gl_Normal;
    gl_Position = gl_ModelViewProjectionMatrix * v;
    if (abs(block - selected) > 0.5)
        gl_Position = vec4(3.0, 3.0, 3.0, 1.0);   /* outside the clip box: dropped */
    gl_TexCoord[0] = vec4(gl_MultiTexCoord0.s - block * blockWidth, gl_MultiTexCoord0.t, 0.0, 1.0);
    gl_FrontColor = gl_Color;
}
"""

#: Sun, ambient and distance fog; the colours are baked in as the scene scripts do, the fog
#: distance is measured from the client's camPos uniform.
LIGHT_PS_TEMPLATE = """
uniform sampler2D tex;
uniform vec3 camPos;
varying vec3 worldPos;
varying vec3 worldNormal;
const vec3 towardSun = vec3(0.0, 0.0, 1.0);
const vec3 sunColour = vec3(%(sun)s);
const vec3 ambientColour = vec3(%(ambient)s);
const vec3 fogColour = vec3(0.0, 0.0, 1.0);
vec3 lighting(vec3 n)
{
    return ambientColour + sunColour * max(dot(normalize(n), towardSun), 0.0);
}
void main()
{
    vec4 base = texture2D(tex, gl_TexCoord[0].st) * gl_Color;
    vec3 colour = base.rgb * lighting(worldNormal);
    float haze = clamp((distance(worldPos, camPos) - 4.0) / 10.0, 0.0, 1.0);
    for (int i = 0; i < 4; i++) { colour += vec3(0.0); }
    gl_FragColor = vec4(mix(colour, fogColour, haze), 1.0);
}
"""


def light_ps(sun="0.5, 0.5, 0.5", ambient="0.2, 0.2, 0.2"):
    return LIGHT_PS_TEMPLATE % {"sun": sun, "ambient": ambient}


SIMPLE_VS = "void main() { gl_Position = ftransform(); gl_TexCoord[0] = gl_MultiTexCoord0; }"
SIMPLE_PS = "uniform sampler2D tex; void main() { gl_FragColor = texture2D(tex, gl_TexCoord[0].st); }"


class NoDriver:
    """A context that fails the test if any source reaches it."""

    def program(self, **_kw):
        raise AssertionError("source reached the driver")


class FakeProgram:
    def __init__(self):
        self.released = False

    def release(self):
        self.released = True

    def get(self, _name, default=None):
        return default


class FakeCtx:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail
        self.programs = []

    def program(self, vertex_shader, fragment_shader):
        self.calls += 1
        if self.fail:
            raise RuntimeError("GLSL Compiler failed\n0(1) : error C0000: nope")
        p = FakeProgram()
        self.programs.append(p)
        return p


# -- translation ------------------------------------------------------------------------------------

def test_translation_rewrites_the_legacy_names():
    t = S.translate_pair(POSE_VS, light_ps())
    assert isinstance(t, S.Translation), t
    vs, ps = t.vertex, t.pixel
    assert vs.startswith("#version 330 core\n") and ps.startswith("#version 330 core\n")
    for text in (vs, ps):
        assert "gl_Vertex" not in text and "gl_TexCoord" not in text and "varying" not in text
        assert "texture2D" not in text and "gl_FragColor" not in text and "//" not in text
        assert "/*" not in text and "#version 120" not in text
    assert "in vec4 rb_Vertex;" in vs and "in vec3 rb_Normal;" in vs and "in vec4 rb_MultiTexCoord0;" in vs
    assert "uniform mat4 rb_ModelViewMatrix;" in vs and "uniform vec4 rb_Color;" in vs
    assert "out vec4 rb_TexCoord[1];" in vs and "in vec4 rb_TexCoord[1];" in ps
    assert "out vec4 rb_FrontColor;" in vs and "in vec4 rb_FrontColor;" in ps
    assert "out vec3 s_worldPos" in vs and "in vec3 s_worldPos" in ps
    assert "out vec4 rb_FragColor;" in ps and "texture ( tex ," in ps and "camPos" in ps
    assert "s_blockOf" in vs and "void main" in vs
    assert "rb_MultiTexCoord0 . s -" in vs and ". s_" not in vs     # swizzles are never renamed


def test_ftransform_and_fragdata_are_expanded():
    t = S.translate_pair(SIMPLE_VS, "void main() { gl_FragData[0] = vec4(1.0); }")
    assert isinstance(t, S.Translation), t
    assert "(rb_ModelViewProjectionMatrix * rb_Vertex)" in t.vertex and "ftransform" not in t.vertex
    assert "rb_FragColor = vec4" in t.pixel and "gl_FragData" not in t.pixel


def test_version_line_without_newlines_is_accepted():
    vs = "#version 120 " + SIMPLE_VS
    assert isinstance(S.translate_pair(vs, SIMPLE_PS), S.Translation)


def test_names_that_are_330_keywords_are_prefixed():
    vs = ("varying float texture; varying float smooth_; float sample(float x) { return x; } "
          "void main() { texture = sample(1.0); smooth_ = 0.0; gl_Position = ftransform(); }")
    # 'sample' is reserved in GLSL; refused by name rather than compiled into a clash
    assert isinstance(S.translate_pair(vs, SIMPLE_PS), S.Refusal)
    vs = "varying float texture; void main() { texture = 1.0; gl_Position = ftransform(); }"
    t = S.translate_pair(vs, "varying float texture; void main() { gl_FragColor = vec4(texture); }")
    assert isinstance(t, S.Translation), t
    assert "out float s_texture" in t.vertex and "vec4 ( s_texture )" in t.pixel


# -- hostile sources are refused before the driver ----------------------------------------------------

def _main(body, decls=""):
    return decls + " void main() { " + body + " gl_FragColor = vec4(1.0); }"


NESTED = _main("float x = " + "(" * 15000 + "1.0" + ")" * 15000 + ";")
CHAIN = " ".join("float f%d(float x) { return f%d(x) + f%d(x); }" % (i, i - 1, i - 1) for i in range(1, 16))

HOSTILE = {
    "define": "#define gl_FragColor x\n" + SIMPLE_PS,
    "extension": "#extension GL_ARB_gpu_shader5 : enable\n" + SIMPLE_PS,
    "pragma": "#pragma optimize(off)\n" + SIMPLE_PS,
    "include": "#include <x>\n" + SIMPLE_PS,
    "line": "#line 1\n" + SIMPLE_PS,
    "if": "#if 0\n#endif\n" + SIMPLE_PS,
    "version_450": "#version 450\n" + SIMPLE_PS,
    "two_versions": "#version 120\n#version 120\n" + SIMPLE_PS,
    "directive_mid_source": SIMPLE_PS + "\n#define A 1\n",
    "glued_version": "#version 120void main(){}",
    "continuation": "#version 120 \\\n" + SIMPLE_PS,
    "non_ascii": SIMPLE_PS + " // café",
    "nul": SIMPLE_PS + "\x00",
    "while": _main("while (true) { }"),
    "do": _main("do { } while (true);"),
    "for_variable_bound": _main("int n = 5; for (int i = 0; i < n; i++) { }"),
    "for_too_long": _main("for (int i = 0; i < 100000; i++) { }"),
    "for_never_ends": _main("for (int i = 0; i != 5; i += 2) { }"),
    "for_writes_variable": _main("for (int i = 0; i < 4; i++) { i = 0; }"),
    "for_float": _main("for (float i = 0.0; i < 4.0; i += 1.0) { }"),
    "nested_loops_over_work": _main("for (int a = 0; a < 64; a++) for (int b = 0; b < 64; b++)"
                                    " for (int c = 0; c < 64; c++) { }"),
    "recursion": "float f(float x) { return f(x); } " + _main("float y = f(1.0);"),
    "mutual_recursion": "float g(float x); float f(float x) { return g(x); } "
                        "float g(float x) { return f(x); } " + _main("float y = f(1.0);"),
    "exponential_calls": "float f0(float x) { return x; } " + CHAIN + _main("float y = f15(1.0);"),
    "frag_depth": _main("gl_FragDepth = 0.0;"),
    "light_source": _main("vec4 a = gl_LightSource[0].diffuse;"),
    "front_material": _main("vec4 a = gl_FrontMaterial.diffuse;"),
    "texture_matrix": _main("mat4 a = gl_TextureMatrix[0];"),
    "unknown_gl": _main("float a = gl_Sneaky;"),
    "nested_expression_30k": NESTED,
    "oversize": SIMPLE_PS + " " * (40 * 1024),
    "huge_uniform_array": _main("", "uniform vec4 big[100000];"),
    "huge_local_array": _main("float a[100000];"),
    "array_constructor": _main("float a[3]; a = float[3](1.0, 2.0, 3.0);"),
    "other_sampler": _main("vec4 a = texture2D(other, vec2(0.0));", "uniform sampler2D other;"),
    "sampler_3d": _main("", "uniform sampler3D volume;"),
    "sampler_parameter": "vec4 f(sampler2D s) { return texture2D(s, vec2(0.0)); } " + _main(""),
    "struct": _main("", "struct A { float x; };"),
    "layout": _main("", "layout(location = 0) out vec4 c;"),
    "switch": _main("switch (1) { default: break; }"),
    "bitwise": _main("int a = 3 & 1;"),
    "modulo": _main("int a = 3 % 2;"),
    "comma": _main("float a; float b; a = 1.0, b = 2.0;"),
    "out_parameter": "void f(out float x) { x = 1.0; } " + _main(""),
    "no_main": "void other() { }",
    "too_many_functions": " ".join("void f%d() { }" % i for i in range(20)) + _main(""),
    "too_many_statements": _main("float a = 0.0; " + "a = a + 1.0; " * 600),
    "noise": _main("float a = noise1(1.0);"),
    "quote": _main('float a = 1.0; "x";'),
    "unterminated_comment": _main("") + " /* open",
    "octal_bound": _main("for (int i = 0; i < 0100; i++) { }"),
    "undeclared": _main("float a = nothing;"),
    "reserved_prefix": _main("float rb_Vertex = 1.0;"),
    "double_underscore": _main("float a__b = 1.0;"),
    "uniform_initialiser": _main("", "uniform float k = 1.0;"),
    "geometry_builtin": _main("EmitVertex();"),
    "barrier": _main("barrier();"),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_pixel_sources_are_refused_before_the_driver(name):
    started = time.perf_counter()
    result = S.compile_pair(SIMPLE_VS, HOSTILE[name], NoDriver())
    elapsed = time.perf_counter() - started
    assert isinstance(result, S.Refusal), name
    assert result.kind not in ("internal", "compile"), result
    assert elapsed < DEADLINE_S, (name, elapsed)


HOSTILE_VERTEX = {
    "discard_in_vertex": "void main() { gl_Position = ftransform(); discard; }",
    "fragcolor_in_vertex": "void main() { gl_Position = ftransform(); gl_FragColor = vec4(1.0); }",
    "attribute": "attribute vec4 extra; void main() { gl_Position = extra; }",
    "no_position": "void main() { }",
    "dfdx_in_vertex": "void main() { gl_Position = vec4(dFdx(1.0)); }",
    "texcoord_out_of_range": "void main() { gl_Position = ftransform(); gl_TexCoord[7] = vec4(0.0); }",
    "texcoord_variable_index": "void main() { int i = 0; gl_Position = ftransform(); gl_TexCoord[i] = vec4(0.0); }",
    "clip_vertex": "void main() { gl_Position = ftransform(); gl_ClipVertex = gl_Vertex; }",
}


@pytest.mark.parametrize("name", sorted(HOSTILE_VERTEX))
def test_hostile_vertex_sources_are_refused_before_the_driver(name):
    started = time.perf_counter()
    result = S.compile_pair(HOSTILE_VERTEX[name], SIMPLE_PS, NoDriver())
    assert isinstance(result, S.Refusal) and result.stage == S.VERTEX, (name, result)
    assert time.perf_counter() - started < DEADLINE_S


def test_pair_level_refusals():
    assert S.translate_pair("", SIMPLE_PS).kind == "structure"
    assert S.translate_pair(SIMPLE_VS, None).kind == "structure"
    r = S.translate_pair(SIMPLE_VS, "varying vec3 never; void main() { gl_FragColor = vec4(never, 1.0); }")
    assert r.kind == "varying"
    r = S.translate_pair("varying vec2 x; void main() { x = vec2(0.0); gl_Position = ftransform(); }",
                         "varying vec3 x; void main() { gl_FragColor = vec4(x, 1.0); }")
    assert r.kind == "varying"
    assert S.translate_pair(SIMPLE_VS, "uniform vec4 camPos; void main() { }").kind == "uniform"
    assert S.translate_pair(12, SIMPLE_PS).kind == "type"


def test_the_unknown_gl_name_is_named():
    r = S.translate_pair(SIMPLE_VS, _main("float a = gl_FogFragCoord;"))
    assert isinstance(r, S.Refusal) and "gl_FogFragCoord" in r.reason


def test_token_soup_never_raises():
    vocab = ["void", "main", "(", ")", "{", "}", ";", "float", "vec4", "x", "y", "=", "+", "-", "*", "/",
             "for", "if", "else", "while", "int", "i", "<", "++", "1", "0.5", "1e9", "gl_FragColor",
             "gl_Vertex", "gl_TexCoord", "[", "]", "0", ".", "xyz", "texture2D", "tex", ",", "uniform",
             "sampler2D", "varying", "#", "version", "120", "define", "\n", "//", "/*", "*/", "?", ":",
             "return", "discard", "struct", "&&", "||", "!", "ftransform", "const", "\\", "ÿ", "\t",
             "camPos", "vec3", "length", "max", "true", "out", "in", "%", "&"]
    rng = random.Random(20261129)
    ctx = FakeCtx(fail=True)
    for case in range(600):
        n = rng.randrange(0, 200)
        soup = " ".join(rng.choice(vocab) for _ in range(n))
        if case % 3 == 0:
            soup = "void main() { " + soup + " }"
        started = time.perf_counter()
        vs_side = S.translate_pair(SIMPLE_VS, soup)
        ps_side = S.compile_pair(soup, SIMPLE_PS, ctx)
        assert isinstance(vs_side, (S.Translation, S.Refusal))
        assert isinstance(ps_side, (S.ServerProgram, S.Refusal))
        assert getattr(vs_side, "kind", "") != "internal", (soup, vs_side)
        assert getattr(ps_side, "kind", "") != "internal", (soup, ps_side)
        assert time.perf_counter() - started < DEADLINE_S


# -- compile guard and cache ----------------------------------------------------------------------------

def test_driver_errors_become_refusals():
    r = S.compile_pair(SIMPLE_VS, SIMPLE_PS, FakeCtx(fail=True))
    assert isinstance(r, S.Refusal) and r.kind == "compile" and "C0000" in r.reason


def test_slow_compile_is_refused_released_and_remembered():
    ticks = iter([0.0, 5.0] + [10.0] * 10)
    ctx = FakeCtx()
    cache = S.ShaderCache(ctx, clock=lambda: next(ticks))
    r = cache.get(SIMPLE_VS, SIMPLE_PS)
    assert isinstance(r, S.Refusal) and r.kind == "slow"
    assert ctx.programs[0].released
    cache.begin_frame()
    assert cache.get(SIMPLE_VS, SIMPLE_PS) is r and ctx.calls == 1
    assert cache.stats["refused:slow"] == 1


def test_cache_is_bounded_releases_on_eviction_and_budgets_compiles():
    ctx = FakeCtx()
    cache = S.ShaderCache(ctx, max_programs=2, compiles_per_frame=1)
    sources = [light_ps(sun="0.%d, 0.5, 0.5" % k) for k in range(3)]
    first = cache.get(POSE_VS, sources[0])
    assert isinstance(first, S.ServerProgram)
    assert cache.get(POSE_VS, sources[1]) is None          # budget spent this frame
    cache.begin_frame()
    assert isinstance(cache.get(POSE_VS, sources[1]), S.ServerProgram)
    cache.begin_frame()
    assert cache.get(POSE_VS, sources[0]) is first          # a hit costs no budget and refreshes it
    assert isinstance(cache.get(POSE_VS, sources[2]), S.ServerProgram)
    assert len(cache.programs) == 2 and ctx.programs[1].released and not ctx.programs[0].released
    cache.begin_frame()
    refused = cache.get(SIMPLE_VS, HOSTILE["while"])
    assert isinstance(refused, S.Refusal)
    cache.begin_frame()
    assert cache.get(SIMPLE_VS, HOSTILE["while"]) is refused
    cache.release()
    assert all(p.released for p in ctx.programs) and not cache.programs


def test_broken_program_turns_into_a_refusal():
    ctx = FakeCtx()
    cache = S.ShaderCache(ctx)
    prog = cache.get(SIMPLE_VS, SIMPLE_PS)
    part = SimpleNamespace(vbo=None, ibo=None, count=3)
    for _ in range(S.DRAW_FAILURES_MAX):
        assert prog.draw_part(part, S.DrawState(model=None, view=None, projection=None)) is False
    assert prog.broken
    r = cache.get(SIMPLE_VS, SIMPLE_PS)
    assert isinstance(r, S.Refusal) and r.kind == "draw"


# -- native fallback --------------------------------------------------------------------------------------

def test_native_scale_drops_the_pose_index_only_when_the_shader_is_not_used():
    assert S.native_scale((1.5234375, 1.0, 1.0), POSE_VS, server_shading=False) == (1.0, 1.0, 1.0)
    assert S.native_scale((1.5234375, 2.0, 3.0), POSE_VS, server_shading=True) == (1.5234375, 2.0, 3.0)
    assert S.native_scale((2.0, 1.0, 1.0), "", server_shading=False) == (2.0, 1.0, 1.0)
    assert S.native_scale((0.0, 0.0, 0.0), POSE_VS, server_shading=False) == (0.0, 0.0, 0.0)
    assert S.pose_from_scale(1.0 + 67 / 128) == 67
    assert S.pose_from_scale(float("nan")) == 0 and S.pose_from_scale(0.5) == 0


# -- drawn offscreen --------------------------------------------------------------------------------------

def _egl_context():
    moderngl = pytest.importorskip("moderngl")
    pytest.importorskip("numpy")
    try:
        return moderngl.create_standalone_context(backend="egl", require=330)
    except Exception as exc:
        pytest.skip("no EGL context: %s" % exc)


SIZE = 64
EYE = (0.0, -2.5, 0.0)


def _three_blocks(ctx, np):
    """Three unit quads side by side at x = -1, 0, 1 in the y = 0 plane, s in blocks 0, 1, 2."""
    rows, idx = [], []
    for k in range(3):
        x0 = -1.5 + k
        s = 4.0 * k + 0.5
        base = len(rows)
        for x, z in ((x0, -0.4), (x0 + 1.0, -0.4), (x0 + 1.0, 0.4), (x0, 0.4)):
            rows.append((x, 0.0, z, 0.0, 0.0, 1.0, s, 0.5))
        idx += [base, base + 1, base + 2, base, base + 2, base + 3]
    vbo = ctx.buffer(np.asarray(rows, dtype=np.float32).tobytes())
    ibo = ctx.buffer(np.asarray(idx, dtype=np.uint32).tobytes())
    return SimpleNamespace(vbo=vbo, ibo=ibo, count=len(idx))


def _draw(ctx, prog, part, pose, cam=EYE, color=(1.0, 1.0, 1.0, 1.0)):
    import numpy as np
    from pyreborn3d.render import space
    fbo = ctx.simple_framebuffer((SIZE, SIZE))
    fbo.use()
    fbo.clear(0.0, 0.0, 0.0, 1.0)
    model = space.model_matrix((0.0, 0.0, 0.0), (0.0, 0.0, 1.0), 0.0, (1.0 + pose / 128.0, 1.0, 1.0))
    state = S.DrawState(model=model, view=space.look_at(EYE, (0.0, 0.0, 0.0)),
                        projection=space.perspective(math.radians(90.0), 1.0, 0.1, 100.0),
                        camera_position=cam, color=color)
    ok = prog.draw_part(part, state)
    px = np.frombuffer(fbo.read(components=3), dtype=np.uint8).reshape(SIZE, SIZE, 3)
    fbo.release()
    return ok, px


def _block_pixel(px, k):
    x = int(round(SIZE / 2 + (k - 1) * 0.4 * SIZE / 2))
    return px[SIZE // 2, x].astype(int)


def test_pose_block_selection_light_and_fog_on_the_gpu():
    np = pytest.importorskip("numpy")
    ctx = _egl_context()
    ctx.disable(0x0B44)          # GL_CULL_FACE: the quads face away from nothing in particular
    cache = S.ShaderCache(ctx)
    prog = cache.get(POSE_VS, light_ps())
    assert isinstance(prog, S.ServerProgram), prog
    part = _three_blocks(ctx, np)
    for pose in range(3):
        ok, px = _draw(ctx, prog, part, pose)
        assert ok, prog.last_error
        for k in range(3):
            colour = _block_pixel(px, k)
            if k == pose:
                assert all(abs(c - 0.7 * 255) <= 3 for c in colour), (pose, k, colour)   # ambient + sun
            else:
                assert colour.max() == 0, (pose, k, colour)                            # dropped
    # the material colour reaches gl_Color
    ok, px = _draw(ctx, prog, part, 1, color=(1.0, 0.0, 0.0, 1.0))
    assert ok and _block_pixel(px, 1)[0] > 150 and _block_pixel(px, 1)[1] == 0
    # camPos is the client's: far away, the same geometry is fully fogged
    ok, px = _draw(ctx, prog, part, 1, cam=(0.0, -50.0, 0.0))
    assert ok and tuple(_block_pixel(px, 1)) == (0, 0, 255)
    # a different baked sun is a different program and a different light
    cache.begin_frame()
    brighter = cache.get(POSE_VS, light_ps(sun="0.8, 0.8, 0.8"))
    assert isinstance(brighter, S.ServerProgram) and brighter is not prog
    ok, px = _draw(ctx, brighter, part, 1)
    assert ok and all(c >= 250 for c in _block_pixel(px, 1))
    assert all(t < S.COMPILE_TIME_MAX_S for t in cache.compile_times)
    for buf in (part.vbo, part.ibo):
        buf.release()
    cache.release()


# -- LOCAL ONLY: the hosted test server's captured shaders ------------------------------------------------

_WORKSPACE = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
CAPTURE = os.environ.get(
    "PYREBORN3D_CAPTURED_SCRIPTS",
    os.path.join("/tmp", "claude-%d" % os.getuid(), _WORKSPACE.replace("/", "-"),
                 "1abf93a9-f17a-4b7d-8392-354c6d810840", "scratchpad", "sharpscripts", "bin"))


def _captured_shader_pairs():
    from reborn_protocol.link3d.bigdata import TextMessage
    from reborn_protocol.link3d.objects import SkyState, SunState
    from pyreborn.clock import Clock
    from pyreborn3d.scripts.input3d import VK_UP, InputSnapshot
    from pyreborn3d.scripts.runtime3d import ScriptRuntime3D
    from pyreborn3d.world import World, WorldObject

    w = World()
    w.connected = True
    objects = [(1, "GameObject", "KokiriForest", (0.0, 0.0, 0.0)),
               (2, "GameObject", "PathLantern0", (-1.2, -2.4, 1.17)),
               (3, "GameObject", "PathLantern1", (3.3, -2.3, 1.17)),
               (4, "GameObject", "PathLantern2", (6.1, -4.5, 1.17)),
               (5, "GameObject", "ChildLink", (2.0, -2.0, 0.01)),
               (6, "Camera", "TestCamera", (-3.0, 4.0, 2.8))]
    for index, cls, name, pos in objects:
        w.objects[index] = WorldObject(index, cls, name=name, position=pos)
        w.class_by_ghost[index] = cls
    w.class_by_ghost[7], w.sky = "Sky", SkyState(name="Sky")
    w.class_by_ghost[8], w.sun = "Sun", SunState(name="Sun")
    w.control_index = w.camera_index = 6
    pairs = {}
    for hour in ("12", "23"):
        t = [1_800_000_000.0]
        clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
        rt = ScriptRuntime3D(SimpleNamespace(world=w, client=None), clock=clock, monotonic=lambda: t[0])
        rt.gs1._shared["server"].recv("serverr.g3dclock", "1793345887,%s,0.01" % hour)
        for stem in ("-gr_movement", "-G3D_FreeCamera", "-G3D_Atmosphere", "-G3D_Player"):
            name = stem.replace("_", "/", 1) if stem.startswith("-G3D_") else stem
            with open(os.path.join(CAPTURE, stem + ".gs2bc"), "rb") as f:
                data = f.read()
            rt.on_text_message(TextMessage("", "addweapon", name, b"\x20" * 5))
            rt.on_text_message(TextMessage("", "weaponscript", name, data))
        for step in range(120):
            t[0] += 1 / 60
            rt.step(t[0], 1 / 60, InputSnapshot(keys=[VK_UP] if step > 60 else []))
        for index, ov in rt.overrides.objects.items():
            vs, ps = ov.shaders.get("vertexshader", ""), ov.shaders.get("pixelshader", "")
            if vs or ps:
                pairs.setdefault(S.pair_key(vs, ps), ("%s@%s" % (index, hour), vs, ps))
    return list(pairs.values())


@pytest.mark.skipif(not os.path.isdir(CAPTURE), reason="captured 3D scripts not present (local-only check)")
def test_captured_server_shaders_translate_validate_and_compile():
    pairs = _captured_shader_pairs()
    assert pairs, "the captured scripts assigned no shaders"
    report = []
    translated = []
    for label, vs, ps in pairs:
        t = S.translate_pair(vs, ps)
        report.append((label, len(vs), len(ps), str(t) if isinstance(t, S.Refusal) else "valid"))
        translated.append((label, vs, ps, t))
    try:
        import moderngl
        ctx = moderngl.create_standalone_context(backend="egl", require=330)
    except Exception:
        ctx = None
    if ctx is not None:
        cache = S.ShaderCache(ctx, compiles_per_frame=len(pairs))
        for i, (label, vs, ps, t) in enumerate(translated):
            r = cache.get(vs, ps)
            seconds = "%.1f ms" % (r.compile_seconds * 1000) if isinstance(r, S.ServerProgram) else str(r)
            report[i] = report[i] + (seconds,)
        cache.release()
    print("\ncaptured shader pairs:")
    for row in report:
        print("  ", row)
    assert all(row[3] == "valid" for row in report), report
    if ctx is not None:
        assert all(row[4].endswith("ms") for row in report), report
