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
#: A doubling chain short enough to pass the function-count cap, around a texture lookup (much work for its
#: compile size): only the work bound stops it.
SHORT_CHAIN = "uniform sampler2D tex; vec4 f0(vec4 x) { return texture2D(tex, x.xy); } " + " ".join(
    "vec4 f%d(vec4 x) { return f%d(x) + f%d(x); }" % (i, i - 1, i - 1) for i in range(1, 13))


def _loops(counts, body):
    return "".join("for (int i%d = 0; i%d < %d; i%d++) " % (d, d, c, d) for d, c in enumerate(counts)) + \
        "{ " + body + " }"


def _terms(n, fmt):
    return " + ".join(fmt % {"k": k, "c": 1.0 + k / 1000.0} for k in range(n))


#: The reviewer's two accepted-then-slow shapes (HIGH 1: matrix products, HIGH 2: transcendental terms), both
#: inside 64 x 64 x 3 literal loops around ONE statement, each term with its own constant.
MATRIX_STATEMENT = _main("mat4 m = mat4(gl_FragCoord.x); " + _loops(
    (64, 64, 3), "m = " + _terms(400, "m * mat4(%(c).4f)") + ";") + " gl_FragColor = m[0];")
TRANSCENDENTAL_STATEMENT = _main("float x = gl_FragCoord.x; " + _loops(
    (64, 64, 3), "x = x * 0.5 + " + _terms(480, "sin(x + %(k)d.0) * cos(x * %(c).4f)") + ";") +
    " gl_FragColor = vec4(x);")
#: The reviewer's global-initialiser bypass: sixty globals each calling a function (light enough on its own to
#: pass the work bound, so only the global-initialiser rule can refuse the sixty calls).
GLOBAL_CALLS = ("uniform float u; float h(float x) { " + _loops((4,), "x = sin(x * 1.5) + cos(x * 2.5);") +
                " return x; } " + " ".join("float g%d = h(u * %d.5);" % (n, n) for n in range(60)) +
                " void main() { gl_FragColor = vec4(g0 + g59); }")

#: name -> (pixel source, refusal kind, text the reason must contain)
HOSTILE = {
    "define": ("#define gl_FragColor x\n" + SIMPLE_PS, "preprocessor", "#define"),
    "extension": ("#extension GL_ARB_gpu_shader5 : enable\n" + SIMPLE_PS, "preprocessor", "#extension"),
    "pragma": ("#pragma optimize(off)\n" + SIMPLE_PS, "preprocessor", "#pragma"),
    "include": ("#include <x>\n" + SIMPLE_PS, "preprocessor", "#include"),
    "line": ("#line 1\n" + SIMPLE_PS, "preprocessor", "#line"),
    "if": ("#if 0\n#endif\n" + SIMPLE_PS, "preprocessor", "#if"),
    "version_450": ("#version 450\n" + SIMPLE_PS, "preprocessor", "#version 450"),
    "two_versions": ("#version 120\n#version 120\n" + SIMPLE_PS, "preprocessor", "after code"),
    "directive_mid_source": (SIMPLE_PS + "\n#define A 1\n", "preprocessor", "after code"),
    "glued_version": ("#version 120void main(){}", "preprocessor", "glued"),
    "continuation": ("#version 120 \\\n" + SIMPLE_PS, "charset", "'\\\\'"),
    "non_ascii": (SIMPLE_PS + " // café", "charset", "U+00E9"),
    "nul": (SIMPLE_PS + "\x00", "charset", "0x00"),
    "while": (_main("while (true) { }"), "construct", "'while'"),
    "do": (_main("do { } while (true);"), "construct", "'do'"),
    "for_variable_bound": (_main("int n = 5; for (int i = 0; i < n; i++) { }"), "construct", "got 'n'"),
    "for_too_long": (_main("for (int i = 0; i < 100000; i++) { }"), "loop", "more than 64 times"),
    "for_never_ends": (_main("for (int i = 0; i != 5; i += 2) { }"), "loop", "more than 64 times"),
    "for_writes_variable": (_main("for (int i = 0; i < 4; i++) { i = 0; }"), "loop", "written"),
    "for_float": (_main("for (float i = 0.0; i < 4.0; i += 1.0) { }"), "loop", "fresh int"),
    "nested_loops_over_work": (_main(_loops((64, 64, 64), "")), "work", "work"),
    "recursion": ("float f(float x) { return f(x); } " + _main("float y = f(1.0);"), "recursion", "'f'"),
    "mutual_recursion": ("float g(float x); float f(float x) { return g(x); } "
                         "float g(float x) { return f(x); } " + _main("float y = f(1.0);"), "recursion", "'f'"),
    "exponential_calls": ("float f0(float x) { return x; } " + CHAIN + _main("float y = f15(1.0);"),
                          "limit", "functions"),
    # the same explosion under the function-count cap: the work bound refuses it
    "exponential_calls_short": (SHORT_CHAIN + _main("vec4 y = f12(vec4(1.0));"), "work", "work"),
    "frag_depth": (_main("gl_FragDepth = 0.0;"), "builtin", "gl_FragDepth"),
    "light_source": (_main("vec4 a = gl_LightSource[0].diffuse;"), "builtin", "gl_LightSource"),
    "front_material": (_main("vec4 a = gl_FrontMaterial.diffuse;"), "builtin", "gl_FrontMaterial"),
    "texture_matrix": (_main("mat4 a = gl_TextureMatrix[0];"), "builtin", "gl_TextureMatrix"),
    "unknown_gl": (_main("float a = gl_Sneaky;"), "builtin", "gl_Sneaky"),
    "nested_expression_30k": (NESTED, "limit", "tokens"),
    # nesting alone, far under the token cap
    "nested_expression_deep": (_main("float x = " + "(" * 40 + "1.0" + ")" * 40 + ";"), "limit", "nested deeper"),
    "oversize": (SIMPLE_PS + " " * (40 * 1024), "size", "bytes"),
    "huge_uniform_array": (_main("", "uniform vec4 big[100000];"), "limit", "array size"),
    "huge_local_array": (_main("float a[100000];"), "limit", "array size"),
    "array_constructor": (_main("float a[3]; a = float[3](1.0, 2.0, 3.0);"), "construct", "array constructor"),
    "other_sampler": (_main("vec4 a = texture2D(other, vec2(0.0));", "uniform sampler2D other;"), "sampler",
                      "'other'"),
    "sampler_3d": (_main("", "uniform sampler3D volume;"), "construct", "sampler3D"),
    "sampler_parameter": ("vec4 f(sampler2D s) { return texture2D(s, vec2(0.0)); } " + _main(""), "construct",
                          "sampler2D parameter"),
    "struct": (_main("", "struct A { float x; };"), "construct", "'struct'"),
    "layout": (_main("", "layout(location = 0) out vec4 c;"), "construct", "'layout'"),
    "switch": (_main("switch (1) { default: break; }"), "construct", "'switch'"),
    "bitwise": (_main("int a = 3 & 1;"), "construct", "'&'"),
    "modulo": (_main("int a = 3 % 2;"), "construct", "'%'"),
    "comma": (_main("float a; float b; a = 1.0, b = 2.0;"), "construct", "comma"),
    "out_parameter": ("void f(out float x) { x = 1.0; } " + _main(""), "construct", "'out'"),
    "no_main": ("void other() { }", "structure", "no main"),
    "too_many_functions": (" ".join("void f%d() { }" % i for i in range(20)) + _main(""), "limit", "functions"),
    "too_many_statements": (_main("float a = 0.0; " + "; " * 600), "limit", "statements"),
    "too_many_nodes": (_main("float a = 0.0; " + "a = a + 1.0; " * 230), "complexity", "expression nodes"),
    "noise": (_main("float a = noise1(1.0);"), "builtin", "noise1"),
    "quote": (_main('float a = 1.0; "x";'), "charset", "'\"'"),
    "unterminated_comment": (_main("") + " /* open", "syntax", "unterminated comment"),
    "octal_bound": (_main("for (int i = 0; i < 0100; i++) { }"), "construct", "'0100'"),
    "undeclared": (_main("float a = nothing;"), "name", "'nothing'"),
    "reserved_prefix": (_main("float rb_Vertex = 1.0;"), "name", "'rb_Vertex'"),
    "double_underscore": (_main("float a__b = 1.0;"), "name", "'a__b'"),
    # s__a would be reserved by the driver
    "leading_underscore": (_main("float _a = 1.0;"), "name", "'_a'"),
    "leading_underscore_global": ("float _a = 1.0; " + _main(""), "name", "'_a'"),
    "leading_underscore_parameter": ("float f(float _x) { return _x; } " + _main(""), "name", "'_x'"),
    "uniform_initialiser": (_main("", "uniform float k = 1.0;"), "construct", "uniform initialiser"),
    "geometry_builtin": (_main("EmitVertex();"), "builtin", "EmitVertex"),
    "barrier": (_main("barrier();"), "builtin", "barrier"),
    # function calls in global initialisers would run per fragment without being charged to any function
    "global_initialiser_user_call": ("float f(float x) { return x; } float g = f(1.0); " + _main("float y = g;"),
                                     "global", "'f'"),
    "global_initialiser_builtin": ("float g = sin(1.0); " + _main("float y = g;"), "global", "sin"),
    "global_initialiser_texture": ("uniform sampler2D tex; vec4 g = texture2D(tex, vec2(0.5)); " +
                                   _main("vec4 y = g;"), "global", "texture2D"),
    "global_initialiser_calls_heavy": (GLOBAL_CALLS, "global", "'h'"),
    # scopes: what only the driver noticed before
    "global_before_declaration": ("void main() { gl_FragColor = vec4(g); } float g = 1.0;", "name", "'g'"),
    "local_of_another_function": ("float f() { float q = 1.0; return q; } "
                                  "void main() { gl_FragColor = vec4(q + f()); }", "name", "'q'"),
    "local_out_of_its_block": (_main("{ float q = 1.0; } float y = q;"), "name", "'q'"),
    "loop_variable_after_the_loop": (_main("for (int i = 0; i < 4; i++) { } float y = float(i);"), "name", "'i'"),
    "redeclared_local": (_main("float a = 1.0; float a = 2.0;"), "name", "redeclared"),
    "redeclared_global": ("float a = 1.0; float a = 2.0; " + _main(""), "name", "redeclared"),
    "call_before_declaration": ("void main() { gl_FragColor = vec4(f(1.0)); } float f(float x) { return x; }",
                                "builtin", "'f'"),
    # cost: the expression, not the statement count, decides
    "matrix_statement": (MATRIX_STATEMENT, "work", "work"),
    "transcendental_statement": (TRANSCENDENTAL_STATEMENT, "work", "work"),
    # a matrix product compiles slowly for its work: the compile-size bound refuses sixty of them first
    "matrix_products_no_loop": (_main("mat4 m = mat4(gl_FragCoord.x); m = " +
                                      _terms(60, "m * mat4(%(c).4f)") + "; gl_FragColor = m[0];"), "complexity",
                                "unrolled size"),
    "texture_lookups": (_main("vec4 c = vec4(gl_FragCoord.x); c = " + _terms(20, "texture2D(tex, c.yx * %(c).4f)") +
                              "; gl_FragColor = c;", "uniform sampler2D tex;"), "work", "work"),
    "texture_lookups_in_loops": (_main("vec4 c = vec4(gl_FragCoord.x); " + _loops(
        (64, 8), "c += texture2D(tex, c.xy);") + " gl_FragColor = c;", "uniform sampler2D tex;"), "complexity",
        "unrolled size"),
    # compile size: one huge cheap expression, and many cheap expressions unrolled
    "one_huge_expression": (_main("float x = gl_FragCoord.x; x = " + _terms(1500, "%(c).4f") + ";"
                                  " gl_FragColor = vec4(x);"), "complexity", "expression"),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_pixel_sources_are_refused_before_the_driver(name):
    source, kind, reason = HOSTILE[name]
    started = time.perf_counter()
    result = S.compile_pair(SIMPLE_VS, source, NoDriver())
    elapsed = time.perf_counter() - started
    assert isinstance(result, S.Refusal), name
    assert (result.kind, result.stage) == (kind, S.PIXEL), (name, result)
    assert reason in result.reason, (name, result)
    assert elapsed < DEADLINE_S, (name, elapsed)


#: name -> (vertex source, refusal kind, text the reason must contain)
HOSTILE_VERTEX = {
    "discard_in_vertex": ("void main() { gl_Position = ftransform(); discard; }", "construct", "discard"),
    "fragcolor_in_vertex": ("void main() { gl_Position = ftransform(); gl_FragColor = vec4(1.0); }", "builtin",
                            "gl_FragColor"),
    "attribute": ("attribute vec4 extra; void main() { gl_Position = extra; }", "construct", "attributes"),
    "no_position": ("void main() { }", "structure", "gl_Position"),
    "dfdx_in_vertex": ("void main() { gl_Position = vec4(dFdx(1.0)); }", "builtin", "dFdx"),
    "texcoord_out_of_range": ("void main() { gl_Position = ftransform(); gl_TexCoord[7] = vec4(0.0); }", "builtin",
                              "gl_TexCoord[7]"),
    "texcoord_variable_index": ("void main() { int i = 0; gl_Position = ftransform(); gl_TexCoord[i] = vec4(0.0); }",
                                "construct", "got 'i'"),
    "clip_vertex": ("void main() { gl_Position = ftransform(); gl_ClipVertex = gl_Vertex; }", "builtin",
                    "gl_ClipVertex"),
    # the emitter replaced exactly 'ftransform ( )': anything else must not reach it
    "ftransform_void": ("void main() { gl_Position = ftransform(void); }", "syntax", "ftransform()"),
    "ftransform_argument": ("void main() { gl_Position = ftransform(gl_Vertex); }", "syntax", "ftransform()"),
    "ftransform_as_value": ("void main() { gl_Position = ftransform; }", "syntax", "ftransform"),
}


@pytest.mark.parametrize("name", sorted(HOSTILE_VERTEX))
def test_hostile_vertex_sources_are_refused_before_the_driver(name):
    source, kind, reason = HOSTILE_VERTEX[name]
    started = time.perf_counter()
    result = S.compile_pair(source, SIMPLE_PS, NoDriver())
    assert isinstance(result, S.Refusal) and result.stage == S.VERTEX, (name, result)
    assert result.kind == kind and reason in result.reason, (name, result)
    assert time.perf_counter() - started < DEADLINE_S


def test_pair_level_refusals():
    assert S.translate_pair("", "").kind == "structure"
    assert S.translate_pair(None, None).kind == "structure"
    r = S.translate_pair(SIMPLE_VS, "varying vec3 never; void main() { gl_FragColor = vec4(never, 1.0); }")
    assert r.kind == "varying"
    r = S.translate_pair("varying vec2 x; void main() { x = vec2(0.0); gl_Position = ftransform(); }",
                         "varying vec3 x; void main() { gl_FragColor = vec4(x, 1.0); }")
    assert r.kind == "varying"
    assert S.translate_pair(SIMPLE_VS, "uniform vec4 camPos; void main() { }").kind == "uniform"
    assert S.translate_pair(12, SIMPLE_PS).kind == "type"


def _work(stage, source):
    m = S.stage_metrics(stage, source)
    assert isinstance(m, S.StageMetrics), m
    return m.work


def test_work_is_weighted_by_the_expression_not_counted_per_statement():
    def ps(body, decls=""):
        return decls + " void main() { float x = gl_FragCoord.x; vec4 v = gl_FragCoord; mat4 m = mat4(x); " + \
            body + " gl_FragColor = v + m[0] + vec4(x); }"
    base = _work(S.PIXEL, ps(""))
    add = _work(S.PIXEL, ps("x = x + 1.0;")) - base
    sine = _work(S.PIXEL, ps("x = sin(x);")) - base
    atan_ = _work(S.PIXEL, ps("x = atan(x);")) - base
    vec_sine = _work(S.PIXEL, ps("v = sin(v);")) - base
    mat_vec = _work(S.PIXEL, ps("v = m * v;")) - base
    mat_mat = _work(S.PIXEL, ps("m = m * m;")) - base
    tex = _work(S.PIXEL, ps("v = texture2D(tex, v.xy);", "uniform sampler2D tex;")) - base
    ctor4 = _work(S.PIXEL, ps("v = vec4(x);")) - base
    ctor16 = _work(S.PIXEL, ps("m = mat4(x);")) - base
    assert 1 <= add < sine < atan_
    assert vec_sine == 4 * sine - 3 * (add - 1) or vec_sine >= 3 * sine      # per component
    assert mat_vec >= 16 and mat_mat >= 64 and mat_mat >= 4 * mat_vec - 4
    assert tex >= 4 * sine
    assert ctor16 >= 4 * ctor4 - 4 and ctor4 >= 4
    # a loop multiplies, and so does every call of a function
    looped = _work(S.PIXEL, ps(_loops((8,), "x = sin(x);"))) - base
    assert looped >= 8 * sine
    called = _work(S.PIXEL, ps("x = f(x) + f(x) + f(x);", "float f(float y) { return sin(y); }")) - base
    assert called >= 3 * sine


def test_work_caps_are_per_stage_and_the_pixel_cap_is_much_lower():
    assert S.WORK_MAX_PIXEL * 4 <= S.WORK_MAX_VERTEX
    lookups = S.WORK_MAX_PIXEL // S.COST_TEXTURE + 2               # just over the pixel cap in lookups alone
    body = "vec4 c = vec4(1.0); c = " + _terms(lookups, "texture2D(tex, c.yx * %(c).4f)") + ";"
    vs = "uniform sampler2D tex; void main() { " + body + " gl_Position = ftransform() * c.x; }"
    ps = "uniform sampler2D tex; void main() { " + body + " gl_FragColor = c; }"
    assert isinstance(S.stage_metrics(S.VERTEX, vs), S.StageMetrics)
    r = S.stage_metrics(S.PIXEL, ps)
    assert isinstance(r, S.Refusal) and r.kind == "work", r


def test_compile_size_counts_unrolled_loops_and_inlined_calls():
    once = S.stage_metrics(S.VERTEX, "void main() { float x = 1.0; x = x + 1.0; gl_Position = vec4(x); }")
    looped = S.stage_metrics(S.VERTEX, "void main() { float x = 1.0; " + _loops((8, 8), "x = x + 1.0;") +
                             " gl_Position = vec4(x); }")
    called = S.stage_metrics(S.VERTEX, "float f(float y) { return y + 1.0; } void main() { float x = 1.0; " +
                             _loops((8, 8), "x = f(x);") + " gl_Position = vec4(x); }")
    assert looped.size >= once.size + 64 * 3 and called.size >= looped.size
    assert once.nodes <= looped.nodes < once.nodes + 20            # the static count is not multiplied


def test_unrolled_size_cap_refuses_a_cheap_body_in_big_loops():
    # zero-work swizzles: only the compile-size bound sees them
    body = "v = v" + ".wzyx" * 40 + ";"
    vs = "void main() { vec4 v = gl_Vertex; " + _loops((64, 64), body) + " gl_Position = v; }"
    r = S.stage_metrics(S.VERTEX, vs)
    assert isinstance(r, S.Refusal) and r.kind == "complexity" and "unrolled" in r.reason, r


def test_global_initialisers_are_charged_to_main_and_constructors_stay_allowed():
    plain = S.stage_metrics(S.PIXEL, "void main() { gl_FragColor = vec4(1.0); }")
    consts = S.stage_metrics(S.PIXEL, "const vec3 a = vec3(1.0, 2.0, 3.0); const float c = float(-1.0); "
                                      "vec4 g = vec4(a * c, 1.0); void main() { gl_FragColor = g; }")
    assert isinstance(consts, S.StageMetrics), consts
    assert consts.work > plain.work


def test_the_reviewer_sources_are_refused_by_the_named_bound():
    assert S.translate_pair(SIMPLE_VS, MATRIX_STATEMENT).kind == "work"
    assert S.translate_pair(SIMPLE_VS, TRANSCENDENTAL_STATEMENT).kind == "work"
    assert S.translate_pair(SIMPLE_VS, GLOBAL_CALLS).kind == "global"
    assert S.translate_pair("float _a = 1.0; " + SIMPLE_VS, SIMPLE_PS).kind == "name"


# -- one stage alone: the other is the client's default --------------------------------------------------------

def test_a_vertex_shader_alone_gets_the_default_pixel_stage():
    t = S.translate_pair(POSE_VS, "")
    assert isinstance(t, S.Translation), t
    assert "texture ( tex , rb_TexCoord [ 0 ] . st ) * rb_FrontColor" in t.pixel
    assert "out vec4 rb_FragColor;" in t.pixel and "in vec4 rb_TexCoord[1];" in t.pixel
    # the pose vertex shader writes gl_FrontColor itself: nothing is injected
    assert t.vertex.count("rb_FrontColor = rb_Color") == 1
    assert S.translate_pair(POSE_VS, None).vertex == t.vertex


def test_a_vertex_shader_that_never_writes_the_colour_passes_the_material_colour():
    vs = "void main() { gl_Position = ftransform(); gl_TexCoord[0] = gl_MultiTexCoord0; }"
    t = S.translate_pair(vs, "")
    assert isinstance(t, S.Translation), t
    assert "uniform vec4 rb_Color;" in t.vertex and "rb_FrontColor = rb_Color ;" in t.vertex
    # without texture coordinates the default pixel stage is the colour alone
    t = S.translate_pair("void main() { gl_Position = ftransform(); }", "")
    assert isinstance(t, S.Translation), t
    assert "rb_FragColor = rb_FrontColor" in t.pixel and "texture" not in t.pixel


def test_a_pixel_shader_alone_gets_the_default_vertex_stage():
    t = S.translate_pair("", light_ps())
    assert isinstance(t, S.Translation), t
    assert "(rb_ModelViewProjectionMatrix * rb_Vertex)" in t.vertex
    assert "out vec3 s_worldPos" in t.vertex and "out vec3 s_worldNormal" in t.vertex
    assert "rb_TexCoord [ 0 ] = rb_MultiTexCoord0" in t.vertex and "rb_FrontColor = rb_Color" in t.vertex


def test_a_single_stage_is_validated_like_a_pair():
    assert S.translate_pair(HOSTILE_VERTEX["ftransform_void"][0], "").stage == S.VERTEX
    r = S.translate_pair("", HOSTILE["transcendental_statement"][0])
    assert isinstance(r, S.Refusal) and r.kind == "work" and r.stage == S.PIXEL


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
    ticks = iter([0.0, 0.0, 0.5] + [0.5] * 10)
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
    assert len(cache.programs) == 2 and not ctx.programs[1].released      # drawable until the frame ends
    cache.begin_frame()
    assert ctx.programs[1].released and not ctx.programs[0].released
    cache.begin_frame()
    refused = cache.get(SIMPLE_VS, HOSTILE["while"][0])
    assert isinstance(refused, S.Refusal)
    cache.begin_frame()
    assert cache.get(SIMPLE_VS, HOSTILE["while"][0]) is refused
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


class TimedCtx(FakeCtx):
    """Every compile advances the shared fake clock by ``seconds``."""

    def __init__(self, now, seconds, fail=False):
        super().__init__(fail=fail)
        self.now = now
        self.seconds = seconds

    def program(self, vertex_shader, fragment_shader):
        self.now[0] += self.seconds
        return super().program(vertex_shader, fragment_shader)


def _variant(k):
    return light_ps(sun="0.%03d, 0.5, 0.5" % k)


def test_slow_pairs_turn_server_shading_off_for_the_session(caplog):
    now = [0.0]
    ctx = TimedCtx(now, 0.0)
    cache = S.ShaderCache(ctx, clock=lambda: now[0], compiles_per_frame=100, compiles_per_second=100)
    good = cache.get_keyed("good", POSE_VS, _variant(999))
    assert isinstance(good, S.ServerProgram)
    ctx.seconds = S.COMPILE_TIME_MAX_S * 2
    for k in range(S.SESSION_SLOW_MAX):
        assert cache.disabled is None
        now[0] += 5.0
        r = cache.get_keyed("slow%d" % k, POSE_VS, _variant(k))
        assert isinstance(r, S.Refusal) and r.kind == "slow", r
    assert cache.disabled and "slow" in cache.disabled
    calls = ctx.calls
    now[0] += 5.0
    r = cache.get_keyed("fresh", POSE_VS, _variant(500))
    assert isinstance(r, S.Refusal) and r.kind == "disabled" and ctx.calls == calls
    assert isinstance(cache.get(POSE_VS, _variant(501)), S.Refusal) and ctx.calls == calls
    assert cache.peek("good") is None                          # nothing draws with a server program any more
    cache.begin_frame()
    assert good.program is None                                # released once the frame ended
    assert sum("server shaders off" in rec.getMessage() for rec in caplog.records) == 1


def test_compile_time_over_the_window_budget_turns_server_shading_off():
    now = [0.0]
    seconds = S.COMPILE_TIME_MAX_S * 0.8                       # each one under the per-pair limit
    ctx = TimedCtx(now, seconds)
    cache = S.ShaderCache(ctx, clock=lambda: now[0], compiles_per_frame=100, compiles_per_second=100)
    for k in range(int(S.SESSION_COMPILE_SECONDS_MAX / seconds) + 2):
        if cache.disabled:
            break
        now[0] += 0.05
        cache.get_keyed("k%d" % k, POSE_VS, _variant(k))
    assert cache.disabled and "compil" in cache.disabled


def test_the_hosted_servers_steady_recompiles_never_trip_the_session_budget():
    # five shaded objects whose baked sun changes every tick, each recompiled twice a second, 5 ms per compile
    now = [0.0]
    ctx = TimedCtx(now, 0.005)
    cache = S.ShaderCache(ctx, clock=lambda: now[0], compiles_per_frame=1)
    for frame in range(60 * 600):                              # ten minutes at 60 frames a second
        now[0] = frame / 60.0
        cache.begin_frame()
        if frame % 6 == 0:
            cache.get_keyed("f%d" % frame, POSE_VS, _variant(frame % 1000))
    assert cache.disabled is None and cache.stats["compiled"] > 4000


def test_a_refused_text_is_never_compiled_again():
    now = [0.0]
    ctx = FakeCtx(fail=True)
    cache = S.ShaderCache(ctx, clock=lambda: now[0])
    first = cache.get_keyed("k", SIMPLE_VS, SIMPLE_PS)
    assert isinstance(first, S.Refusal) and first.kind == "compile" and ctx.calls == 1
    for step in range(5):
        now[0] += 30.0
        cache.begin_frame()
        assert cache.get_keyed("k", SIMPLE_VS, SIMPLE_PS) is first
        assert cache.get(SIMPLE_VS, SIMPLE_PS).kind == "compile"
    assert ctx.calls == 2                                      # once per key: the keyed one and the hashed one
    validator = cache.get_keyed("v", SIMPLE_VS, HOSTILE["while"][0])
    assert cache.get_keyed("v", SIMPLE_VS, HOSTILE["while"][0]) is validator


def test_the_compile_rate_cap_covers_every_entry_point():
    now = [0.0]
    cache = S.ShaderCache(FakeCtx(), compiles_per_frame=100, compiles_per_second=2, clock=lambda: now[0])
    got = [cache.get(POSE_VS, _variant(k)) for k in range(2)] + [cache.get_keyed("x", POSE_VS, _variant(7))]
    assert [r is None for r in got] == [False, False, True]
    now[0] = 1.5
    assert cache.get(POSE_VS, _variant(8)) is not None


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


def test_single_stage_programs_draw_on_the_gpu():
    np = pytest.importorskip("numpy")
    ctx = _egl_context()
    ctx.disable(0x0B44)
    cache = S.ShaderCache(ctx, compiles_per_frame=10)
    part = _three_blocks(ctx, np)
    # the pose vertex shader alone: one block, drawn with the default texture-times-colour stage
    prog = cache.get(POSE_VS, "")
    assert isinstance(prog, S.ServerProgram), prog
    for pose in range(3):
        ok, px = _draw(ctx, prog, part, pose, color=(1.0, 0.5, 0.0, 1.0))
        assert ok, prog.last_error
        for k in range(3):
            colour = tuple(_block_pixel(px, k))
            assert colour == ((255, 128, 0) if k == pose else (0, 0, 0)) or \
                (k == pose and abs(colour[1] - 128) <= 1 and colour[0] == 255 and colour[2] == 0), (pose, k, colour)
    # a vertex shader that never writes the colour: the material colour still arrives
    plain = cache.get("void main() { gl_Position = ftransform(); gl_TexCoord[0] = gl_MultiTexCoord0; }", "")
    assert isinstance(plain, S.ServerProgram), plain
    ok, px = _draw(ctx, plain, part, 0, color=(0.0, 0.0, 1.0, 1.0))
    assert ok and all(tuple(_block_pixel(px, k)) == (0, 0, 255) for k in range(3))
    # a pixel shader alone: every block, the default vertex stage transforms them
    green = cache.get("", "void main() { gl_FragColor = vec4(0.0, 1.0, 0.0, 1.0); }")
    assert isinstance(green, S.ServerProgram), green
    ok, px = _draw(ctx, green, part, 0)
    assert ok and all(tuple(_block_pixel(px, k)) == (0, 255, 0) for k in range(3))
    for buf in (part.vbo, part.ibo):
        buf.release()
    cache.release()


# -- the worst ACCEPTED shaders: compile time and full-screen draw time -----------------------------------------

#: Construct families, each scaled by ``n`` (terms or statements). For each, the largest ``n`` the validator accepts
#: is the worst shader of that family a server can make the client compile and draw. ``c`` keeps every term's
#: constant distinct (a server changes them per tick, and equal terms would fold), ``seed`` makes the text new on
#: every run so no shader disk cache answers for the driver.
WORST_FAMILIES = {
    "matrix_flat": ("", "mat4 m = mat4(v.x); m = %(terms)s; gl_FragColor = m[0] + v;", "m * mat4(%(c)s)"),
    "matrix_statements": ("", "mat4 m = mat4(v.x); %(statements)s gl_FragColor = m[0] + v;",
                          "m = m * mat4(%(c)s) * m;"),
    "matrix_loop": ("", "mat4 m = mat4(v.x); for (int i = 0; i < 8; i++) { m = %(terms)s; } gl_FragColor = m[0];",
                    "m * mat4(%(c)s)"),
    "transcendental_flat": ("", "float x = v.x; x = %(terms)s; gl_FragColor = vec4(x);",
                            "sin(x + %(c)s) * cos(x * %(c)s)"),
    "transcendental_loop": ("", "vec4 x = v; for (int i = 0; i < 8; i++) { x = x * 0.5 + %(terms)s; } "
                                "gl_FragColor = x;", "sin(x + %(c)s) * cos(x * %(c)s)"),
    "inverse_trig_flat": ("", "vec4 x = v; x = %(terms)s; gl_FragColor = x;",
                          "atan(x * %(c)s, x.wzyx) + pow(abs(x), vec4(%(c)s))"),
    "inverse_trig_statements": ("", "float x = v.x; %(statements)s gl_FragColor = vec4(x);",
                                "x = atan(x * %(c)s, x + 1.0) + asin(fract(x));"),
    "mixed_alu_loop": ("", "vec4 x = v; for (int i = 0; i < 8; i++) { x = %(terms)s; } gl_FragColor = x;",
                       "mod(x, vec4(%(c)s)) + smoothstep(vec4(0.0), x, vec4(%(c)s)) + dFdx(x) + "
                       "(x.x > %(c)s ? x : x.wzyx)"),
    "texture_flat": ("uniform sampler2D tex;", "vec4 c = v; c = %(terms)s; gl_FragColor = c;",
                     "texture2D(tex, c.yx * %(c)s)"),
    "texture_loop": ("uniform sampler2D tex;", "vec4 c = v; for (int i = 0; i < 8; i++) { c = %(terms)s; } "
                                               "gl_FragColor = c;", "texture2D(tex, c.yx * %(c)s)"),
    "cheap_loops": ("", "float x = v.x; for (int i = 0; i < 8; i++) { for (int j = 0; j < 8; j++) "
                        "{ x = %(terms)s; } } gl_FragColor = vec4(x);", "x * %(c)s"),
    "statements": ("", "float x = v.x; %(statements)s gl_FragColor = vec4(x);",
                   "x = x * %(c)s + sin(x * %(c)s);"),
    "branches": ("", "vec4 x = v; %(statements)s gl_FragColor = x;",
                 "if (x.x > %(c)s) { x = sin(x * %(c)s); } else { x = normalize(x + %(c)s) * x.wzyx; }"),
    "calls": ("float f(float y) { return sin(y * 1.5) + cos(y * 2.5); }",
              "float x = v.x; for (int i = 0; i < 8; i++) { x = %(terms)s; } gl_FragColor = vec4(x);",
              "f(x + %(c)s)"),
}


def worst_family_source(name, n, seed=0):
    decls, body, term = WORST_FAMILIES[name]
    rng = random.Random(seed * 7919 + n)

    def piece(_k):
        return term % {"c": "%d.%04d" % (rng.randint(1, 9), rng.randint(0, 9999))}
    parts = [piece(k) for k in range(n)]
    text = body % {"terms": " + ".join(parts), "statements": " ".join(parts)}
    return decls + " void main() { vec4 v = gl_FragCoord * %d.0e-5; %s }" % (seed % 997 + 1, text)


def largest_accepted(name, high=4096):
    """The largest ``n`` whose source the validator accepts (0 when not even one term is)."""
    lo, hi = 0, high
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if isinstance(S.translate_pair(SIMPLE_VS, worst_family_source(name, mid)), S.Translation):
            lo = mid
        else:
            hi = mid - 1
    return lo


#: The calibration targets (table in the server_shaders docstring): every accepted pair compiles in under 50 ms;
#: the worst accepted pixel stage draws a 1280x720 quad in under 2 ms on a discrete GPU and under 8 ms on an
#: integrated one. The draw bounds here carry a 2x margin for a machine that is busy with something else.
COMPILE_BOUND_S = 0.050


def _draw_bound(renderer):
    if "llvmpipe" in renderer or "softpipe" in renderer:
        return None                                            # a CPU rasteriser: no draw bound
    return 0.016 if ("Intel" in renderer or "AMD Radeon(TM)" in renderer) else 0.004


def _full_screen(ctx, np):
    rows = [(-1.0, -1.0, 0.0, 0, 0, 1, 0.0, 0.0), (3.0, -1.0, 0.0, 0, 0, 1, 2.0, 0.0),
            (-1.0, 3.0, 0.0, 0, 0, 1, 0.0, 2.0)]
    return SimpleNamespace(vbo=ctx.buffer(np.asarray(rows, dtype=np.float32).tobytes()),
                           ibo=ctx.buffer(np.asarray([0, 1, 2], dtype=np.uint32).tobytes()), count=3)


def test_the_worst_accepted_shaders_compile_and_draw_within_the_bounds():
    np = pytest.importorskip("numpy")
    ctx = _egl_context()
    ctx.disable(0x0B44 | 0x0B71)                               # cull face, depth test
    seed = int(time.time() * 1000) % 100000
    warm = S.compile_pair(SIMPLE_VS, SIMPLE_PS, ctx)           # the driver's first compile in a process is slow
    assert isinstance(warm, S.ServerProgram)
    fbo = ctx.simple_framebuffer((1280, 720))
    fbo.use()
    quad = _full_screen(ctx, np)
    noise = np.random.default_rng(1).integers(0, 255, 1024 * 1024 * 4, dtype=np.uint8)
    texture = ctx.texture((1024, 1024), 4, noise.tobytes())         # random reads: the worst cache case
    identity = np.identity(4)
    report = []
    for name in sorted(WORST_FAMILIES):
        n = largest_accepted(name)
        assert n >= 1, name
        compile_s, draw_s = [], []
        for attempt in range(2):
            prog = S.compile_pair(SIMPLE_VS, worst_family_source(name, n, seed + attempt), ctx, time_limit=10.0)
            assert isinstance(prog, S.ServerProgram), (name, n, prog)
            compile_s.append(prog.compile_seconds)
            for _ in range(3):
                ctx.finish()
                started = time.perf_counter()
                assert prog.draw_part(quad, S.DrawState(identity, identity, identity), texture), prog.last_error
                ctx.finish()
                draw_s.append(time.perf_counter() - started)
            prog.release()
        report.append((name, n, min(compile_s), min(draw_s)))
    print("\nworst accepted (family, n, compile s, draw s at 1280x720):")
    for row in report:
        print("   %-20s %5d %.4f %.5f" % row)
    bound = _draw_bound(ctx.info.get("GL_RENDERER", ""))
    for name, n, compiled, drawn in report:
        assert compiled < COMPILE_BOUND_S, (name, n, compiled)
        assert bound is None or drawn < bound, (name, n, drawn, bound)
    for obj in (quad.vbo, quad.ibo, texture, fbo, warm):
        obj.release()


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
