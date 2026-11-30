"""Server-assigned GLSL for scene objects: translate, validate, compile, cache and draw.

A 3D server's client scripts write ``vertexshader`` and ``pixelshader`` on scene objects
(:mod:`pyreborn3d.scripts.scene_overrides` stores them). The text is GLSL for the OLD
compatibility profile (``gl_Vertex``, ``ftransform()``, ``varying``, ``texture2D``,
``gl_FragColor``). The real 5.12 client hands it straight to the driver; this module never does.
Every source is tokenised, parsed and checked against a small subset first, rewritten to
``#version 330 core`` (identifiers and declarations are rewritten, nothing is ``#define``-d), and
only then compiled. Anything outside the subset is a :class:`Refusal` with a reason, and the
object keeps the client's own shading.

API (all of it is safe to call from the frame loop: nothing here raises)
-----------------------------------------------------------------------
``translate_pair(vertex_source, pixel_source) -> Translation | Refusal``
    Pure Python, no GL: validate both stages and produce the two core-profile sources. One stage may be
    missing (empty or None): the client's default stands in for it, as the real client's old pipeline ran a
    lone vertex shader with fixed-function texturing (texture unit 0 times the colour) and a lone pixel
    shader after fixed-function transform (``DEFAULT_PIXEL_*``, ``_default_vertex_source``). There is no
    default fog: the scripts bake their own into their pixel shaders.
``stage_metrics(stage, source) -> StageMetrics | Refusal``
    The static costs of one stage (work, compile size, nodes, largest expression), or why it is refused.
``compile_pair(vertex_source, pixel_source, ctx) -> ServerProgram | Refusal``
    ``translate_pair`` and then one compile and link with moderngl, timed. A pair whose compile
    and link take longer than ``COMPILE_TIME_MAX_S`` is released and refused.
``ShaderCache(ctx)``
    ``get(vertex_source, pixel_source)`` keyed by the SHA-256 of the pair, ``get_keyed(key, ...)`` by the
    caller's key, both ``-> ServerProgram | Refusal | None``. ``None`` means "not compiled yet" (at most
    ``COMPILES_PER_FRAME`` compiles between two ``begin_frame()`` calls and ``COMPILES_PER_SECOND``, for every
    entry point together): draw the fallback this frame. Programs are kept in a bounded LRU
    (``CACHE_PROGRAMS``; GL objects are released at the next ``begin_frame()`` after eviction), refusals in a
    bounded memo (``CACHE_REFUSALS``) so a refused or slow text is never compiled again. The session budget:
    ``SESSION_SLOW_MAX`` slow pairs, or more than ``SESSION_COMPILE_SECONDS_MAX`` of driver time inside any
    ``SESSION_COMPILE_WINDOW_S``, turns server shading off for the session (``disabled``, one log line, the
    renderer's HUD line says so). ``stats`` counts refusals by reason class. ``release()`` frees everything.
``ServerProgram.draw_part(part, state, texture=None, texture2=None, mode=TRIANGLES) -> bool``
    Draw one mesh part: ``part`` has ``vbo`` (interleaved ``3f position, 3f normal, 2f uv``, the
    :class:`pyreborn3d.render.gpu_assets.ShapePart` layout), ``ibo`` (uint32 indices) and
    ``count``. False when it could not draw (the renderer then draws the part natively); after
    ``DRAW_FAILURES_MAX`` failures the program reports ``broken`` and the cache refuses it.
``native_scale(scale, vertex_source, server_shading)`` / ``pose_from_scale(scale_x)``
    The fallback rule: an object with a server vertex shader that is NOT drawn with it is drawn
    with ``scale.x`` forced to 1, because those scripts smuggle a pose index through
    ``scale.x = 1 + pose / 128`` and the native draw would stretch the model by it.

What the renderer must supply at draw time (:class:`DrawState`)
-----------------------------------------------------------------
* ``model``: the object's 4x4 model matrix in the column-vector form of
  :func:`pyreborn3d.render.space.model_matrix`, INCLUDING the object's scale. This is how the
  real client passes the scale to the shader: ``gl_ModelViewMatrix`` carries it, and the
  character shader reads its pose index back as ``length(gl_ModelViewMatrix[0].xyz)``. So the
  view matrix must be rigid (rotation and translation only), as ``space.look_at`` is.
* ``view``, ``projection``: the camera's matrices (same form).
* ``camera_position``: world-space eye, fed to the ``camPos`` uniform (the real client sets
  ``camPos``, ``tex`` and ``tex2`` on every draw; notes T3D-039). There is no time uniform.
* ``color``: the material colour (RGBA), fed where a shader reads ``gl_Color``.
* textures: ``texture`` goes on unit 0 (sampler ``tex``), ``texture2`` on unit 1 (``tex2``);
  a missing one is a 1x1 white texture. Wrapping and filtering are the caller's.

Inside the translated program the built-ins become: attributes ``rb_Vertex`` (vec4 from the 3f
position, w = 1), ``rb_Normal`` (vec3), ``rb_MultiTexCoord0`` (vec4 from the 2f uv, z = 0, w = 1);
uniforms ``rb_ModelViewMatrix``, ``rb_ProjectionMatrix``, ``rb_ModelViewProjectionMatrix``,
``rb_ModelViewMatrixInverse``, ``rb_NormalMatrix`` (mat3, inverse transpose of the model-view
3x3), ``rb_Color``; ``ftransform()`` is ``rb_ModelViewProjectionMatrix * rb_Vertex``;
``gl_TexCoord[n]`` and ``gl_FrontColor``/``gl_Color`` (fragment) are the shared varyings
``rb_TexCoord[]`` and ``rb_FrontColor``; ``gl_FragColor``/``gl_FragData[0]`` is ``rb_FragColor``.
Every user identifier gets an ``s_`` prefix (so no 1.20 name can collide with a 3.30 keyword or a
name of ours), except ``main`` and the three client uniforms.

The accepted subset (everything else is refused, before the driver sees any text)
-----------------------------------------------------------------------------------
* Size: at most ``SOURCE_MAX`` bytes per stage, ``TOKENS_MAX`` tokens, ASCII only, no control
  characters but tab, CR and LF, no backslash, quote or other stray character.
* Preprocessor: only one leading ``#version N`` (N in 100..150, optional ``core`` or
  ``compatibility``), which is replaced by ours. ``#define``, ``#extension``, ``#pragma``,
  ``#include``, ``#line``, ``#if`` and every other ``#`` are refused. Comments are dropped.
* Global declarations: ``uniform`` (``sampler2D`` only as ``tex``/``tex2``; ``camPos`` only as
  ``vec3``; other non-sampler uniforms keep their default 0, no initialisers, at most
  ``UNIFORMS_MAX``), ``varying`` (float or vecN, no arrays, at most ``VARYINGS_MAX``; every
  fragment varying must be declared with the same type by the vertex stage), ``const`` with an
  initialiser, plain globals, ``precision`` statements, function prototypes and definitions.
  No ``attribute`` of the script's own (nothing would feed it), no ``struct``, no ``layout``,
  ``in``/``out`` storage, ``invariant``, ``centroid``, interface blocks or other qualifiers.
* Types: void, bool, int, float, vec2-4, bvec2-4, ivec2-4, mat2-4, matNxM, sampler2D (global
  uniforms only). Array sizes are integer literals up to ``ARRAY_SIZE_MAX``; no array
  constructors.
* Functions: at most ``FUNCTIONS_MAX``, parameters ``in``/``const`` only (no ``out``/``inout``,
  no sampler parameters), a ``void main()`` is required, no recursion (static call graph), no
  user function named like a built-in.
* Statements: blocks, declarations, expressions, ``if``/``else``, ``return``, ``break``,
  ``continue``, ``discard`` (fragment only) and ``for`` in the one form
  ``for (int i = A; i <op> B; i++ | ++i | i-- | --i | i += C | i -= C)`` with integer literals,
  at most ``LOOP_ITERATIONS_MAX`` iterations (counted by running the header), the loop variable
  never written in the body. No ``while``, ``do``, ``switch``, ``goto``. At most
  ``STATEMENTS_MAX`` statements, block nesting ``BLOCK_DEPTH_MAX``, expression nesting
  ``EXPR_DEPTH_MAX``.
* Names: declared before use, by scope (a global after the function that reads it, a local of
  another function or of a closed block, a redeclaration in one scope are refused); functions
  declared (prototype or definition) before their first call; no name starting with ``_`` or
  holding ``__`` (``s__x`` is reserved in GLSL).
* Global initialisers: no function calls, built-in or user (they would run per invocation
  without being charged to any function); constructors, names and operators only.
* Cost (below): the runtime work of one invocation and the compile size, both static.
* Expressions: literals (decimal, octal or hex int; float with optional ``f``), names, calls of
  built-in functions on an allowlist, type constructors, ``[]``, swizzles (``xyzw``, ``rgba``,
  ``stpq``), ``.length()``, ``+ - * /``, comparisons, ``&& || ^^ !``, ``?:``, ``= += -= *= /=``,
  ``++``/``--``. No bitwise or modulo operators, no comma operator. Texture lookups
  (``texture2D``, ``texture2DProj``, ``texture2DLod``) only on ``tex``/``tex2``; ``texture`` is
  an ordinary name in this dialect, as in GLSL 1.20.
* Built-in names: exactly the ``gl_`` names above, by stage, plus ``gl_Position``,
  ``gl_PointSize`` (vertex), ``gl_FragCoord``, ``gl_FrontFacing``, ``gl_PointCoord``
  (fragment). Any other ``gl_`` name (``gl_FragDepth``, ``gl_LightSource``, ``gl_FrontMaterial``,
  ``gl_Fog``, ``gl_TextureMatrix``, ...) is refused by name; the captured shaders use none of the
  light or material state, so it is not mapped.

The cost model (the validator's static bounds, so no source can stall the driver or the GPU)
---------------------------------------------------------------------------------------------
Every expression node is typed (only as far as the costs need) and charged, times the product of
the counts of the loops around it, to its function; a call adds the callee's inlined totals, a
global initialiser is charged to main. Units of WORK: one scalar ``+ - *`` per component of the
wider operand; ``/`` ``COST_DIVIDE``; a matrix-matrix product its multiply-adds (mat4 * mat4: 64),
matrix-vector 16; constructors one per component of the result; built-ins ``_BUILTIN_COST`` per
component (sin/cos/exp/sqrt 8, pow 16, tan/asin/acos 20, atan 32, normalize 3 + 10, dFdx 3, ...);
a texture lookup ``COST_TEXTURE`` (448); a statement 1, a loop header ``COST_LOOP`` per iteration.
COMPILE SIZE: one per node plus work / ``SIZE_PER_WORK``, plus ``_COMPILE_EXTRA`` per component of
atan/asin/acos, a matrix-matrix product's multiply-adds / 2, and ``SIZE_PER_BRANCH`` per ``if``,
times the loop counts (the drivers unroll literal loops), calls inlined, over every function.

Caps: ``WORK_MAX_PIXEL`` 8000 and ``WORK_MAX_VERTEX`` 64000 per invocation, ``UNROLLED_MAX`` 1500,
``NODES_MAX`` 1024 nodes per stage, ``EXPR_NODES_MAX`` 256 per expression. Calibrated 2026-11-29 on
an RTX 4080 Laptop GPU (NVIDIA 595.104, EGL) and the Iris Xe iGPU (Mesa 26.1.8, EGL), shader disk
caches off, a 1024x1024 random texture, a full 1280x720 quad. Draw cost per work unit (ps per
pixel): ALU and built-ins 0.03-0.2 on NVIDIA, 0.15-0.8 on Intel after weighting; random-access
texture lookups 0.49 and 4.2 at weight 64 before the weight went to 448. Compile cost per size
unit: 3-25 us (textures, statements, sin, matrix products), 60 us for a vec4 atan before its extra
weight, Intel 1.3 ms per ``if`` before its weight. The worst ACCEPTED shader of each family in the
tests (``WORST_FAMILIES``, largest n the validator accepts, both stages):

=========================  ==============  =================  ==============  =================
family (worst n)           NVIDIA compile  NVIDIA draw 720p   Intel compile   Intel draw 720p
=========================  ==============  =================  ==============  =================
matrix statements (16)     26.7 ms (vs)    0.06 ms            11.8 ms         0.54 ms
branches (20)              16.2 ms         0.10 ms            25.4 ms         0.89 ms
statements (101)           17.8 ms         0.19 ms            11.6 ms         0.84 ms
inverse trig (2-5)         15.8 ms         0.08 ms             9.0 ms         0.92 ms
matrix flat (30)           14.4 ms         0.07 ms             9.2 ms         0.72 ms
mixed ALU loop (5)         10.7 ms         0.25 ms             7.9 ms         2.36 ms
transcendental loop (10)    9.9 ms         0.46 ms            10.2 ms         2.53 ms
texture flat (17)           5.9 ms         0.65 ms             6.0 ms         5.40 ms
texture loop (2)            4.0 ms         0.59 ms             4.4 ms         4.83 ms
=========================  ==============  =================  ==============  =================

So every accepted pair compiles in under 50 ms and the worst accepted pixel stage draws a 720p quad
in under 2 ms (NVIDIA) and 8 ms (Intel). The six captured pairs of the hosted server use at most
work 731, size 278, 115 nodes and a 26-node expression, and compile in 3-8 ms.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

_log = logging.getLogger(__name__)

# -- limits ----------------------------------------------------------------------------------------
SOURCE_MAX = 32 * 1024          # bytes per stage (scene_overrides.SHADER_TEXT_MAX, enforced again)
TOKENS_MAX = 8192
IDENT_MAX = 64
NUMBER_MAX = 32
FUNCTIONS_MAX = 16
STATEMENTS_MAX = 512
GLOBALS_MAX = 64
EXPR_DEPTH_MAX = 24
BLOCK_DEPTH_MAX = 16
LOOP_ITERATIONS_MAX = 64
ARRAY_SIZE_MAX = 64
VARYINGS_MAX = 8
UNIFORMS_MAX = 16
TEXCOORD_SETS = 4

# Static cost bounds, checked before any text reaches the driver (calibration table in the module docstring).
#: Runtime work of one invocation (one vertex, one fragment), in the cost units of ``_BUILTIN_COST`` and friends:
#: every operation weighted by its kind and operand size, times its enclosing loop counts, calls inlined.
WORK_MAX_VERTEX = 64000
WORK_MAX_PIXEL = 8000
#: Compile size: expression nodes times their enclosing loop counts, calls inlined (what the driver's
#: compiler sees after it unrolls the literal loops and inlines every call), summed over every function.
UNROLLED_MAX = 1500
#: Expression nodes in one stage, counted once each (no loop multiplier).
NODES_MAX = 1024
#: Nodes of one full expression.
EXPR_NODES_MAX = 256

COMPILE_TIME_MAX_S = 0.1
CACHE_PROGRAMS = 32
CACHE_REFUSALS = 512
COMPILES_PER_FRAME = 1
COMPILES_PER_SECOND = 8
DRAW_FAILURES_MAX = 3
REASON_MAX = 160
#: The session budget: this many pairs over ``COMPILE_TIME_MAX_S``, or more than
#: ``SESSION_COMPILE_SECONDS_MAX`` of compiling inside any ``SESSION_COMPILE_WINDOW_S``, and the cache turns server
#: shading off for the rest of the session.
SESSION_SLOW_MAX = 3
SESSION_COMPILE_WINDOW_S = 10.0
SESSION_COMPILE_SECONDS_MAX = 1.0

GL_TRIANGLES = 4                 # moderngl.TRIANGLES, without importing moderngl here

VERTEX, PIXEL = "vertex", "pixel"

#: The client uniforms the real client sets on every draw, with the type a shader must give them.
CLIENT_UNIFORMS = {"tex": "sampler2D", "tex2": "sampler2D", "camPos": "vec3"}
TEXTURE_UNITS = {"tex": 0, "tex2": 1}


# -- results ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Refusal:
    """Why a pair is not used. ``kind`` is a short class for counting, ``reason`` the detail.
    ``seconds`` is the driver time it cost (0 when the validator refused it)."""

    kind: str
    reason: str
    stage: str = ""
    seconds: float = 0.0

    def __str__(self) -> str:
        where = (self.stage + ": ") if self.stage else ""
        return "%s%s (%s)" % (where, self.reason, self.kind)


class _Refuse(Exception):
    def __init__(self, kind: str, reason: str) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason[:REASON_MAX]


@dataclass
class Translation:
    vertex: str
    pixel: str
    uses: Set[str] = field(default_factory=set)       # rb_ names the program may read


@dataclass(frozen=True)
class StageMetrics:
    """The static costs of one validated stage (see :func:`stage_metrics`)."""

    stage: str
    work: int          # runtime work of one invocation
    size: int          # compile size: nodes times loop counts, calls inlined
    nodes: int         # expression nodes, each counted once
    largest_expression: int


# -- tokeniser -------------------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"""
 (?P<ws>[ \t\r\n]+)
|(?P<lc>//[^\n]*)
|(?P<bc>/\*.*?\*/)
|(?P<num>0[xX][0-9a-fA-F]+|(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?[fF]?|\d+[eE][+-]?\d+[fF]?|\d+)
|(?P<id>[A-Za-z_][A-Za-z0-9_]*)
|(?P<op><<=|>>=|\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||\^\^|\+=|-=|\*=|/=|%=|&=|\|=|\^=|[-+*/%<>=!~&|^?:;,.(){}\[\]])
|(?P<pp>\#)
""", re.X | re.S)

_PP_VERSIONS = {"100", "110", "120", "130", "140", "150"}
_ALLOWED_CHARS = frozenset(chr(c) for c in range(32, 127)) | {"\t", "\r", "\n"}


@dataclass(frozen=True)
class _Tok:
    kind: str        # "id", "num", "op", "eof"
    text: str


_EOF = _Tok("eof", "")


def tokenize(source: str) -> List[_Tok]:
    """Tokens of one stage, comments and the leading ``#version`` dropped. Raises :class:`_Refuse`."""
    if not isinstance(source, str):
        raise _Refuse("type", "source is not text")
    if len(source.encode("utf-8", "replace")) > SOURCE_MAX:
        raise _Refuse("size", "source over %d bytes" % SOURCE_MAX)
    for ch in source:
        if ch not in _ALLOWED_CHARS:
            if ord(ch) > 126:
                raise _Refuse("charset", "non-ASCII character U+%04X" % ord(ch))
            raise _Refuse("charset", "control character 0x%02X" % ord(ch))
    for ch in "\\\"'`$@":
        if ch in source:
            raise _Refuse("charset", "character %r" % ch)
    out: List[_Tok] = []
    pos, n = 0, len(source)
    seen_code = False
    while pos < n:
        if source.startswith("/*", pos) and source.find("*/", pos + 2) < 0:
            raise _Refuse("syntax", "unterminated comment")
        m = _TOKEN_RE.match(source, pos)
        if m is None:
            raise _Refuse("charset", "unexpected character %r" % source[pos])
        kind = m.lastgroup
        text = m.group(kind)
        pos = m.end()
        if kind in ("ws", "lc", "bc"):
            continue
        if kind == "pp":
            if seen_code:
                raise _Refuse("preprocessor", "preprocessor directive after code")
            pos = _version_directive(source, pos)
            seen_code = True
            continue
        if kind == "num":
            if len(text) > NUMBER_MAX:
                raise _Refuse("limit", "number literal too long")
            if pos < n and (source[pos].isalnum() or source[pos] in "_."):
                raise _Refuse("syntax", "malformed number near %r" % source[max(0, pos - len(text)):pos + 1])
        elif kind == "id" and len(text) > IDENT_MAX:
            raise _Refuse("limit", "identifier longer than %d" % IDENT_MAX)
        seen_code = True
        out.append(_Tok(kind, text))
        if len(out) > TOKENS_MAX:
            raise _Refuse("limit", "more than %d tokens" % TOKENS_MAX)
    return out


def _version_directive(source: str, pos: int) -> int:
    """Consume ``version N [profile]`` after a ``#``; anything else is refused. Returns the new pos."""
    m = re.compile(r"[ \t]*([A-Za-z_]\w*)").match(source, pos)
    name = m.group(1) if m else ""
    if name != "version":
        raise _Refuse("preprocessor", "directive #%s" % (name[:24] or "(empty)"))
    pos = m.end()
    m = re.compile(r"[ \t]*(\d+)").match(source, pos)
    if m is None or m.group(1) not in _PP_VERSIONS:
        raise _Refuse("preprocessor", "#version %s" % (m.group(1) if m else "(none)"))
    pos = m.end()
    m = re.compile(r"[ \t]+(core|compatibility)\b").match(source, pos)
    if m is not None:
        pos = m.end()
    rest = re.compile(r"[ \t]*(\r?\n|$)").match(source, pos)
    if rest is None and source[pos:pos + 1] not in (" ", "\t"):
        raise _Refuse("preprocessor", "text glued to #version")
    return pos


# -- vocabulary ------------------------------------------------------------------------------------

_SCALAR_VEC = {"float", "vec2", "vec3", "vec4"}
TYPES = frozenset({
    "void", "bool", "int", "float",
    "vec2", "vec3", "vec4", "bvec2", "bvec3", "bvec4", "ivec2", "ivec3", "ivec4",
    "mat2", "mat3", "mat4", "mat2x2", "mat2x3", "mat2x4", "mat3x2", "mat3x3", "mat3x4",
    "mat4x2", "mat4x3", "mat4x4", "sampler2D",
})
_PRECISION = {"lowp", "mediump", "highp"}
_STATEMENT_WORDS = {"if", "else", "for", "return", "break", "continue", "discard", "true", "false",
                    "const", "uniform", "varying", "attribute", "in", "precision"}
#: GLSL 1.20 keywords and reserved words we do not accept anywhere.
_REFUSED_WORDS = frozenset({
    "while", "do", "switch", "case", "default", "goto", "struct", "out", "inout", "invariant",
    "centroid", "flat", "smooth", "noperspective", "layout", "uint", "buffer", "shared",
    "coherent", "volatile", "restrict", "readonly", "writeonly", "patch", "sample", "subroutine",
    "asm", "class", "union", "enum", "typedef", "template", "this", "packed", "inline",
    "noinline", "public", "static", "extern", "external", "interface", "long", "short", "double",
    "half", "fixed", "unsigned", "superp", "input", "output", "hvec2", "hvec3", "hvec4", "dvec2",
    "dvec3", "dvec4", "fvec2", "fvec3", "fvec4", "sampler1D", "sampler3D", "samplerCube",
    "sampler1DShadow", "sampler2DShadow", "sampler2DRect", "sampler3DRect", "sampler2DRectShadow",
    "sizeof", "cast", "namespace", "using", "lowp_", "precise", "isampler2D", "usampler2D",
})

#: Allowed built-in functions: name -> stage restriction ("" = both).
BUILTIN_FUNCTIONS = {
    **{n: "" for n in (
        "radians", "degrees", "sin", "cos", "tan", "asin", "acos", "atan", "pow", "exp", "log",
        "exp2", "log2", "sqrt", "inversesqrt", "abs", "sign", "floor", "ceil", "fract", "mod",
        "min", "max", "clamp", "mix", "step", "smoothstep", "length", "distance", "dot", "cross",
        "normalize", "faceforward", "reflect", "refract", "matrixCompMult", "outerProduct",
        "transpose", "lessThan", "lessThanEqual", "greaterThan", "greaterThanEqual", "equal",
        "notEqual", "any", "all", "not")},
    "dFdx": PIXEL, "dFdy": PIXEL, "fwidth": PIXEL,
    "ftransform": VERTEX,
    "texture2D": "", "texture2DProj": "", "texture2DLod": VERTEX,
}
_TEXTURE_FUNCTIONS = {"texture2D": "texture", "texture2DProj": "textureProj",
                      "texture2DLod": "textureLod"}

# -- cost model (units: one scalar add; the calibration table is in the module docstring) ----------------------
#: Built-in functions: (cost per component, fixed cost). The component count is the largest of the arguments'
#: and the result's, so ``sin(vec4)`` costs four ``sin(float)`` and ``outerProduct(vec4, vec4)`` sixteen.
_BUILTIN_COST: Dict[str, Tuple[int, int]] = {
    "radians": (1, 0), "degrees": (1, 0),
    "sin": (8, 0), "cos": (8, 0), "tan": (20, 0), "asin": (20, 0), "acos": (20, 0), "atan": (32, 0),
    "pow": (16, 0), "exp": (8, 0), "log": (8, 0), "exp2": (8, 0), "log2": (8, 0),
    "sqrt": (8, 0), "inversesqrt": (8, 0),
    "abs": (1, 0), "sign": (1, 0), "floor": (1, 0), "ceil": (1, 0), "fract": (1, 0), "mod": (6, 0),
    "min": (1, 0), "max": (1, 0), "clamp": (2, 0), "mix": (3, 0), "step": (1, 0), "smoothstep": (8, 0),
    "length": (2, 8), "distance": (3, 8), "dot": (1, 0), "cross": (0, 6), "normalize": (3, 10),
    "faceforward": (2, 0), "reflect": (3, 0), "refract": (4, 16),
    "matrixCompMult": (1, 0), "outerProduct": (1, 0), "transpose": (1, 0),
    "lessThan": (1, 0), "lessThanEqual": (1, 0), "greaterThan": (1, 0), "greaterThanEqual": (1, 0),
    "equal": (1, 0), "notEqual": (1, 0), "any": (1, 0), "all": (1, 0), "not": (1, 0),
    "dFdx": (3, 0), "dFdy": (3, 0), "fwidth": (6, 0),
}
COST_TEXTURE = 448      # one texture lookup, whatever the texture (dependent reads miss the cache)
COST_FTRANSFORM = 16    # a mat4 times a vec4
COST_CALL = 2           # a user call, on top of the callee's own work (inlined)
COST_LOOP = 2           # one iteration of a loop header (compare, increment)
COST_DIVIDE = 4         # per component; + - * cost 1 per component of the wider operand
COST_SELECT = 2         # ?: per component
#: Extra compile size per component of the built-ins the NVIDIA compiler expands slowly (about 2 ms for one
#: scalar atan, against well under 0.1 ms for a sin).
_COMPILE_EXTRA = {"atan": 128, "asin": 128, "acos": 128}
#: Compile size of a node: 1, plus its work over this (a built-in the driver expands inline, a matrix
#: product, a texture lookup compile to many instructions).
SIZE_PER_WORK = 8
#: A matrix-matrix product adds its multiply-adds over this to the compile size (mat4 * mat4: 32).
SIZE_PER_MATRIX_PRODUCT = 2
#: Compile size of one ``if`` (Mesa's compiler takes about 1.3 ms per branch on the Intel iGPU).
SIZE_PER_BRANCH = 48

#: gl_ names: name -> {stage: (replacement, rb names used, writable)}.
_GL_NAMES: Dict[str, Dict[str, Tuple[str, Tuple[str, ...]]]] = {
    "gl_Vertex": {VERTEX: ("rb_Vertex", ("rb_Vertex",))},
    "gl_Normal": {VERTEX: ("rb_Normal", ("rb_Normal",))},
    "gl_MultiTexCoord0": {VERTEX: ("rb_MultiTexCoord0", ("rb_MultiTexCoord0",))},
    "gl_Position": {VERTEX: ("gl_Position", ())},
    "gl_PointSize": {VERTEX: ("gl_PointSize", ())},
    "gl_FrontColor": {VERTEX: ("rb_FrontColor", ("rb_FrontColor",))},
    "gl_Color": {VERTEX: ("rb_Color", ("rb_Color",)), PIXEL: ("rb_FrontColor", ("rb_FrontColor",))},
    "gl_TexCoord": {VERTEX: ("rb_TexCoord", ("rb_TexCoord",)), PIXEL: ("rb_TexCoord", ("rb_TexCoord",))},
    "gl_FragColor": {PIXEL: ("rb_FragColor", ("rb_FragColor",))},
    "gl_FragData": {PIXEL: ("rb_FragColor", ("rb_FragColor",))},
    "gl_FragCoord": {PIXEL: ("gl_FragCoord", ())},
    "gl_FrontFacing": {PIXEL: ("gl_FrontFacing", ())},
    "gl_PointCoord": {PIXEL: ("gl_PointCoord", ())},
    **{n: {VERTEX: ("rb_" + n[3:], ("rb_" + n[3:],)), PIXEL: ("rb_" + n[3:], ("rb_" + n[3:],))}
       for n in ("gl_ModelViewMatrix", "gl_ProjectionMatrix", "gl_ModelViewProjectionMatrix",
                 "gl_ModelViewMatrixInverse", "gl_NormalMatrix")},
}
#: The GLSL type of each gl_ name (gl_TexCoord and gl_FragData: of one element).
_GL_TYPES = {
    "gl_Vertex": "vec4", "gl_Normal": "vec3", "gl_MultiTexCoord0": "vec4", "gl_Position": "vec4",
    "gl_PointSize": "float", "gl_FrontColor": "vec4", "gl_Color": "vec4", "gl_TexCoord": "vec4",
    "gl_FragColor": "vec4", "gl_FragData": "vec4", "gl_FragCoord": "vec4", "gl_FrontFacing": "bool",
    "gl_PointCoord": "vec2", "gl_ModelViewMatrix": "mat4", "gl_ProjectionMatrix": "mat4",
    "gl_ModelViewProjectionMatrix": "mat4", "gl_ModelViewMatrixInverse": "mat4", "gl_NormalMatrix": "mat3",
}

_MATRIX_UNIFORMS = {"rb_ModelViewMatrix": "mat4", "rb_ProjectionMatrix": "mat4",
                    "rb_ModelViewProjectionMatrix": "mat4", "rb_ModelViewMatrixInverse": "mat4",
                    "rb_NormalMatrix": "mat3", "rb_Color": "vec4"}
_VERTEX_INPUTS = {"rb_Vertex": "vec4", "rb_Normal": "vec3", "rb_MultiTexCoord0": "vec4"}

_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/="}
_BINARY_LEVELS = [{"||"}, {"^^"}, {"&&"}, {"==", "!="}, {"<", ">", "<=", ">="}, {"+", "-"}, {"*", "/"}]
_REFUSED_OPS = {"%", "&", "|", "^", "<<", ">>", "~", "%=", "&=", "|=", "^=", "<<=", ">>="}
_SWIZZLE_RE = re.compile(r"^(?:[xyzw]{1,4}|[rgba]{1,4}|[stpq]{1,4})$")
_RELOPS = {"<", "<=", ">", ">=", "!="}


# -- types (only as far as the cost model needs them) ----------------------------------------------------------

def _dims(t: Optional[str]) -> Tuple[str, int, int]:
    """(scalar kind, columns, rows) of a type; arrays by their element. Unknown counts as a vec4."""
    if not t:
        return "float", 1, 4
    t = t.split("[", 1)[0]
    if t in ("float", "int", "bool"):
        return t, 1, 1
    if t.startswith(("vec", "ivec", "bvec")):
        kind = {"v": "float", "i": "int", "b": "bool"}[t[0]]
        return kind, 1, int(t[-1])
    if t.startswith("mat"):
        if "x" in t:
            return "float", int(t[3]), int(t[5])
        return "float", int(t[3]), int(t[3])
    return "float", 1, 1


def _make_type(kind: str, cols: int, rows: int) -> str:
    if cols > 1:
        return "mat%d" % cols if cols == rows else "mat%dx%d" % (cols, rows)
    if rows == 1:
        return kind
    return {"float": "vec", "int": "ivec", "bool": "bvec"}[kind] + str(rows)


def _components(t: Optional[str]) -> int:
    _, cols, rows = _dims(t)
    return cols * rows


def _wider(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return b if _components(b) > _components(a) else a


def _arith(op: str, a: Optional[str], b: Optional[str]) -> Tuple[Optional[str], int, int]:
    """Result type, cost and extra compile size of ``a op b`` for ``+ - * /``: matrix products by their
    multiply-adds (a matrix-matrix product also compiles slowly: ``SIZE_PER_MATRIX_PRODUCT``)."""
    ka, ca, ra = _dims(a)
    kb, cb, rb = _dims(b)
    if op == "*":
        if ca > 1 and cb > 1:                         # mat * mat: (ca x ra) * (cb x rb), ca == rb
            return _make_type("float", cb, ra), ca * ra * cb, ca * ra * cb // SIZE_PER_MATRIX_PRODUCT
        if ca > 1 and cb == 1 and rb > 1:             # mat * vec
            return _make_type("float", 1, ra), ca * ra, 0
        if ca == 1 and ra > 1 and cb > 1:             # vec * mat
            return _make_type("float", 1, cb), cb * rb, 0
    wide = _wider(a, b)
    return wide, _components(wide) * (COST_DIVIDE if op == "/" else 1), 0


def _index_type(t: Optional[str]) -> Optional[str]:
    if t and t.endswith("]"):
        return t.split("[", 1)[0]
    kind, cols, rows = _dims(t)
    if cols > 1:
        return _make_type("float", 1, rows)
    return kind


def _builtin_result(word: str, args: List[Optional[str]]) -> Optional[str]:
    first = args[0] if args else "float"
    widest = first
    for a in args[1:]:
        widest = _wider(widest, a)
    if word in ("length", "distance", "dot"):
        return "float"
    if word == "cross":
        return "vec3"
    if word in ("any", "all"):
        return "bool"
    if word in ("lessThan", "lessThanEqual", "greaterThan", "greaterThanEqual", "equal", "notEqual"):
        return _make_type("bool", 1, _dims(first)[2])
    if word == "outerProduct" and len(args) == 2:
        return _make_type("float", _components(args[1]), _components(args[0]))
    if word == "transpose":
        _, cols, rows = _dims(first)
        return _make_type("float", rows, cols)
    if word in ("step", "smoothstep") and args:
        return args[-1]
    if word in ("not", "matrixCompMult", "normalize", "faceforward", "reflect", "refract"):
        return first
    return widest


def _builtin_cost(word: str, args: List[Optional[str]], result: Optional[str]) -> int:
    per, fixed = _BUILTIN_COST[word]
    size = max([_components(a) for a in args] + [_components(result)])
    return per * size + fixed


def _literal_type(text: str) -> str:
    if text[:2] in ("0x", "0X"):
        return "int"
    return "float" if any(ch in text for ch in ".eEfF") else "int"


# -- parser and validator --------------------------------------------------------------------------

@dataclass
class _Function:
    name: str
    ret: str = "void"
    work: int = 0                                   # own work, loop counts applied, callees not included
    size: int = 0                                   # own compile size, loop counts applied
    calls: List[Tuple[str, int]] = field(default_factory=list)     # (callee, loop multiplier)
    defined: bool = False


@dataclass(frozen=True)
class _Sym:
    type: str
    array: int = 0


@dataclass
class _StageInfo:
    stage: str
    tokens: List[_Tok]
    varyings: Dict[str, str] = field(default_factory=dict)
    uniforms: Dict[str, str] = field(default_factory=dict)
    functions: Dict[str, _Function] = field(default_factory=dict)
    names: Set[str] = field(default_factory=set)        # user-declared names
    uses: Set[str] = field(default_factory=set)         # rb_ names read or written
    texcoord_sets: int = 0
    writes_front_color: bool = False
    work: int = 0
    size: int = 0
    nodes: int = 0
    largest_expression: int = 0


class _Parser:
    def __init__(self, stage: str, tokens: List[_Tok]) -> None:
        self.info = _StageInfo(stage, tokens)
        self.stage = stage
        self.toks = tokens
        self.i = 0
        self.statements = 0
        self.globals = 0
        self.depth = 0
        self.mult = 1
        self.fn: Optional[_Function] = None
        self.prologue = _Function("(global initialisers)", defined=True)   # runs before main, per invocation
        self.global_syms: Dict[str, _Sym] = {}
        self.scopes: List[Dict[str, _Sym]] = []          # the current function's scopes, innermost last
        self.in_global_init = False
        self.expr_nodes = 0
        self.work_max = WORK_MAX_PIXEL if stage == PIXEL else WORK_MAX_VERTEX

    # token helpers
    def peek(self, k: int = 0) -> _Tok:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else _EOF

    def next(self) -> _Tok:
        t = self.peek()
        self.i += 1
        return t

    def accept(self, text: str) -> bool:
        if self.peek().text == text and self.peek().kind != "eof":
            self.i += 1
            return True
        return False

    def expect(self, text: str) -> None:
        t = self.next()
        if t.text != text or t.kind == "eof":
            raise _Refuse("syntax", "expected %r, got %r" % (text, t.text or "end of source"))

    def refuse_word(self, t: _Tok) -> None:
        if t.kind == "id" and t.text in _REFUSED_WORDS:
            raise _Refuse("construct", "%r is not supported" % t.text)
        if t.kind == "op" and t.text in _REFUSED_OPS:
            raise _Refuse("construct", "operator %r is not supported" % t.text)

    # cost
    def charge(self, work: int, nodes: int = 1, size: int = 0) -> None:
        """Charge one node of ``work`` (times the loop counts around it) to the function being parsed;
        ``size`` is compile size beyond the node's own."""
        fn = self.fn if self.fn is not None else self.prologue
        fn.work += work * self.mult
        fn.size += (nodes + size + work // SIZE_PER_WORK) * self.mult
        if fn.work > self.work_max:
            raise _Refuse("work", "static work over %d per %s invocation" % (self.work_max, self.stage))
        if fn.size > UNROLLED_MAX:
            raise _Refuse("complexity", "unrolled size over %d (loops times expression nodes)" % UNROLLED_MAX)
        if nodes:
            self.info.nodes += nodes
            if self.info.nodes > NODES_MAX:
                raise _Refuse("complexity", "more than %d expression nodes" % NODES_MAX)
            self.expr_nodes += nodes
            if self.expr_nodes > self.info.largest_expression:
                self.info.largest_expression = self.expr_nodes
                if self.expr_nodes > EXPR_NODES_MAX:
                    raise _Refuse("complexity", "one expression has more than %d nodes" % EXPR_NODES_MAX)

    # names and scopes
    def declare(self, name: _Tok, what: str, type_name: str = "", array: int = 0) -> None:
        text = name.text
        if name.kind != "id":
            raise _Refuse("syntax", "expected a name for the %s, got %r" % (what, text))
        self.refuse_word(name)
        if text.startswith("gl_"):
            raise _Refuse("builtin", "declaring %s" % text)
        if (text in TYPES or text in BUILTIN_FUNCTIONS or text in _STATEMENT_WORDS or text in _PRECISION
                or text.startswith("rb_") or text.startswith("_") or "__" in text):
            raise _Refuse("name", "reserved name %r" % text)     # s__x would be reserved by the driver
        if text in CLIENT_UNIFORMS and what != "uniform":
            raise _Refuse("name", "%r is a client uniform" % text)
        if text == "main" and what != "function":
            raise _Refuse("name", "'main' declared as a %s" % what)
        self.info.names.add(text)
        if what == "function":
            if text in self.global_syms:
                raise _Refuse("name", "%r redeclared as a function" % text)
            return
        scope = self.scopes[-1] if self.scopes else self.global_syms
        if text in scope and what != "varying":
            raise _Refuse("name", "%r redeclared in the same scope" % text)
        if not self.scopes and text in self.info.functions:
            raise _Refuse("name", "%r redeclared as a variable" % text)
        scope[text] = _Sym(type_name, array)

    def lookup(self, name: str) -> Optional[_Sym]:
        for scope in reversed(self.scopes):
            hit = scope.get(name)
            if hit is not None:
                return hit
        return self.global_syms.get(name)

    def statement_counted(self) -> None:
        self.statements += 1
        if self.statements > STATEMENTS_MAX:
            raise _Refuse("limit", "more than %d statements" % STATEMENTS_MAX)
        self.charge(1, 0)

    # top level
    def parse(self) -> _StageInfo:
        while self.peek().kind != "eof":
            self.external()
        info = self.info
        if "main" not in info.functions or not info.functions["main"].defined:
            raise _Refuse("structure", "no main()")
        info.work, info.size = _call_graph_cost(info.functions, self.prologue, self.work_max)
        return info

    def external(self) -> None:
        self.globals += 1
        if self.globals > GLOBALS_MAX:
            raise _Refuse("limit", "more than %d global declarations" % GLOBALS_MAX)
        t = self.peek()
        if t.text == ";":
            self.next()
            return
        if t.text == "precision":
            self.precision_statement()
            return
        storage = ""
        is_const = False
        while True:
            t = self.peek()
            self.refuse_word(t)
            if t.text in ("uniform", "varying", "attribute"):
                if storage:
                    raise _Refuse("syntax", "two storage qualifiers")
                storage = self.next().text
            elif t.text == "const":
                is_const = True
                self.next()
            elif t.text in _PRECISION:
                self.next()
            elif t.text == "in":
                raise _Refuse("construct", "global 'in' declarations (use attribute/varying)")
            else:
                break
        if storage == "attribute":
            raise _Refuse("construct", "script-defined attributes (nothing feeds them)")
        type_name = self.type_name()
        name = self.peek()
        if self.peek(1).text == "(" and not storage and not is_const:
            self.function(type_name, name)
            return
        if storage == "uniform":
            self.uniform_declaration(type_name)
        elif storage == "varying":
            self.varying_declaration(type_name)
        else:
            if type_name == "sampler2D":
                raise _Refuse("construct", "sampler outside a uniform")
            if type_name == "void":
                raise _Refuse("syntax", "void variable")
            self.in_global_init = True
            self.declarators(type_name, "global", is_const, require_init=is_const)
            self.in_global_init = False
        self.expect(";")

    def precision_statement(self) -> None:
        self.expect("precision")
        if self.next().text not in _PRECISION:
            raise _Refuse("syntax", "bad precision statement")
        self.type_name()
        self.expect(";")

    def type_name(self) -> str:
        t = self.next()
        self.refuse_word(t)
        if t.kind != "id" or t.text not in TYPES:
            raise _Refuse("syntax", "expected a type, got %r" % (t.text or "end of source"))
        return t.text

    def array_size(self) -> int:
        size = _int_value(self.next())
        if not 1 <= size <= ARRAY_SIZE_MAX:
            raise _Refuse("limit", "array size %d outside 1..%d" % (size, ARRAY_SIZE_MAX))
        self.expect("]")
        return size

    def uniform_declaration(self, type_name: str) -> None:
        while True:
            name = self.next()
            if name.text in CLIENT_UNIFORMS:
                if CLIENT_UNIFORMS[name.text] != type_name:
                    raise _Refuse("uniform", "%s must be a %s" % (name.text, CLIENT_UNIFORMS[name.text]))
            elif type_name == "sampler2D":
                raise _Refuse("sampler", "sampler %r (only tex and tex2 are bound)" % name.text)
            array = 0
            if self.peek().text == "[":
                if type_name == "sampler2D" or name.text in CLIENT_UNIFORMS:
                    raise _Refuse("uniform", "array of %s" % name.text)
                self.next()
                array = self.array_size()
            if self.peek().text == "=":
                raise _Refuse("construct", "uniform initialiser")
            self.declare(name, "uniform", type_name, array)
            self.info.uniforms[name.text] = type_name
            if len(self.info.uniforms) > UNIFORMS_MAX:
                raise _Refuse("limit", "more than %d uniforms" % UNIFORMS_MAX)
            if not self.accept(","):
                return

    def varying_declaration(self, type_name: str) -> None:
        if type_name not in _SCALAR_VEC:
            raise _Refuse("varying", "varying of type %s" % type_name)
        while True:
            name = self.next()
            if name.text in self.info.varyings and self.info.varyings[name.text] != type_name:
                raise _Refuse("varying", "varying %r redeclared" % name.text)
            self.declare(name, "varying", type_name)
            if self.peek().text in ("[", "="):
                raise _Refuse("varying", "varying array or initialiser")
            self.info.varyings[name.text] = type_name
            if len(self.info.varyings) > VARYINGS_MAX:
                raise _Refuse("limit", "more than %d varyings" % VARYINGS_MAX)
            if not self.accept(","):
                return

    def declarators(self, type_name: str, what: str, is_const: bool, require_init: bool) -> None:
        while True:
            name = self.next()
            if name.kind != "id":
                raise _Refuse("syntax", "expected a name for the %s, got %r" % (what, name.text or "end of source"))
            array = 0
            if self.accept("["):
                array = self.array_size()
                if self.peek().text == "=":
                    raise _Refuse("construct", "array initialiser")
            if self.accept("="):
                self.assignment()                   # the name's scope starts after its initialiser
            elif require_init:
                raise _Refuse("syntax", "const %r without a value" % name.text)
            self.declare(name, what, type_name, array)
            if not self.accept(","):
                return

    # functions
    def function(self, ret: str, name: _Tok) -> None:
        self.next()
        if ret == "sampler2D":
            raise _Refuse("construct", "function returning a sampler")
        if name.text != "main":
            self.declare(name, "function")
        fn = self.info.functions.get(name.text)
        if fn is None:
            fn = _Function(name.text, ret)
            self.info.functions[name.text] = fn
            if len(self.info.functions) > FUNCTIONS_MAX:
                raise _Refuse("limit", "more than %d functions" % FUNCTIONS_MAX)
        else:
            fn.ret = _wider(fn.ret, ret) or ret                   # overloads: cost by the widest result
        self.expect("(")
        params = 0
        self.scopes = [{}]
        if self.peek().text == "void" and self.peek(1).text == ")":
            self.next()
        if self.peek().text != ")":
            while True:
                while self.peek().text in ("const", "in") or self.peek().text in _PRECISION:
                    self.next()
                self.refuse_word(self.peek())
                ptype = self.type_name()
                if ptype in ("sampler2D", "void"):
                    raise _Refuse("construct", "%s parameter" % ptype)
                params += 1
                pname = self.next() if self.peek().kind == "id" else None
                array = 0
                if self.accept("["):
                    array = self.array_size()
                if pname is not None:
                    self.declare(pname, "parameter", ptype, array)
                if not self.accept(","):
                    break
        self.expect(")")
        if name.text == "main" and (ret != "void" or params):
            raise _Refuse("structure", "main must be void main()")
        if self.accept(";"):
            self.scopes = []
            return
        if fn.defined and name.text == "main":
            raise _Refuse("structure", "main defined twice")
        fn.defined = True
        outer = self.fn
        self.fn, self.mult = fn, 1
        self.block(0, new_scope=False)              # the body shares the parameters' scope
        self.fn = outer
        self.scopes = []

    def block(self, depth: int, new_scope: bool = True) -> None:
        if depth >= BLOCK_DEPTH_MAX:
            raise _Refuse("limit", "blocks nested deeper than %d" % BLOCK_DEPTH_MAX)
        self.expect("{")
        if new_scope:
            self.scopes.append({})
        while not self.accept("}"):
            if self.peek().kind == "eof":
                raise _Refuse("syntax", "unterminated block")
            self.statement(depth + 1)
        if new_scope:
            self.scopes.pop()

    def statement(self, depth: int) -> None:
        t = self.peek()
        self.refuse_word(t)
        if t.text == "{":
            self.block(depth)
            return
        self.statement_counted()
        if t.kind == "id":
            word = t.text
            if word == "if":
                self.next()
                self.charge(0, 0, SIZE_PER_BRANCH)
                self.expect("(")
                self.expression()
                self.expect(")")
                self.sub_statement(depth)
                if self.accept("else"):
                    self.sub_statement(depth)
                return
            if word == "for":
                self.for_loop(depth)
                return
            if word in ("break", "continue"):
                self.next()
                self.expect(";")
                return
            if word == "return":
                self.next()
                if not self.accept(";"):
                    self.expression()
                    self.expect(";")
                return
            if word == "discard":
                if self.stage != PIXEL:
                    raise _Refuse("construct", "discard outside the pixel shader")
                self.next()
                self.expect(";")
                return
            if word in ("uniform", "varying", "attribute", "precision"):
                raise _Refuse("construct", "%r inside a function" % word)
            if word == "const" or word in _PRECISION or (word in TYPES and self.peek(1).kind == "id") \
                    or (word in TYPES and self.peek(1).text == "["):
                self.local_declaration()
                return
        if self.accept(";"):
            return
        self.expression()
        self.expect(";")

    def sub_statement(self, depth: int) -> None:
        if depth >= BLOCK_DEPTH_MAX:
            raise _Refuse("limit", "blocks nested deeper than %d" % BLOCK_DEPTH_MAX)
        self.scopes.append({})
        self.statement(depth + 1)
        self.scopes.pop()

    def local_declaration(self) -> None:
        is_const = False
        while self.peek().text == "const" or self.peek().text in _PRECISION:
            is_const = is_const or self.next().text == "const"
        type_name = self.type_name()
        if type_name in ("sampler2D", "void"):
            raise _Refuse("construct", "local %s" % type_name)
        if self.peek().text == "[":
            raise _Refuse("construct", "array type syntax")
        self.declarators(type_name, "local", is_const, require_init=is_const)
        self.expect(";")

    def for_loop(self, depth: int) -> None:
        self.next()
        self.expect("(")
        if self.next().text != "int":
            raise _Refuse("loop", "loop variable must be a fresh int")
        var = self.next()
        self.scopes.append({})
        self.declare(var, "loop variable", "int")
        self.expect("=")
        start = self.int_literal()
        self.expect(";")
        if self.next().text != var.text:
            raise _Refuse("loop", "loop condition must test the loop variable")
        op = self.next().text
        if op not in _RELOPS:
            raise _Refuse("loop", "loop condition operator %r" % op)
        bound = self.int_literal()
        self.expect(";")
        step = self.loop_step(var.text)
        self.expect(")")
        count = _loop_count(start, op, bound, step)
        if count is None:
            raise _Refuse("loop", "loop runs more than %d times" % LOOP_ITERATIONS_MAX)
        self.charge(COST_LOOP * count, 0)               # the header, once per iteration
        body_start = self.i
        outer = self.mult
        self.mult = outer * max(count, 1)
        self.sub_statement(depth)
        self.mult = outer
        self.scopes.pop()
        _check_not_written(self.toks[body_start:self.i], var.text)

    def int_literal(self) -> int:
        neg = self.accept("-")
        value = _int_value(self.next())
        if value > 1 << 20:
            raise _Refuse("loop", "loop bound too large")
        return -value if neg else value

    def loop_step(self, var: str) -> int:
        a, b = self.next(), self.peek()
        if a.text in ("++", "--") and b.text == var:
            self.next()
            return 1 if a.text == "++" else -1
        if a.text == var and b.text in ("++", "--"):
            self.next()
            return 1 if b.text == "++" else -1
        if a.text == var and b.text in ("+=", "-="):
            self.next()
            amount = self.int_literal()
            return amount if b.text == "+=" else -amount
        raise _Refuse("loop", "loop step must be ++, --, += or -= a literal")

    # expressions: each returns the GLSL type of its value (None when unknown, costed as a vec4)
    def enter(self) -> None:
        self.depth += 1
        if self.depth == 1:
            self.expr_nodes = 0                         # a new full expression
        if self.depth > EXPR_DEPTH_MAX:
            raise _Refuse("limit", "expression nested deeper than %d" % EXPR_DEPTH_MAX)

    def expression(self) -> Optional[str]:
        value = self.assignment()
        if self.peek().text == ",":
            raise _Refuse("construct", "comma operator")
        return value

    def assignment(self) -> Optional[str]:
        self.enter()
        target = self.ternary()
        t = self.peek()
        self.refuse_word(t)
        if t.text in _ASSIGN_OPS:
            self.next()
            value = self.assignment()
            if t.text == "=":
                self.charge(0)
            else:
                _, cost, extra = _arith(t.text[0], target, value)
                self.charge(cost, 1, extra)
        self.depth -= 1
        return target

    def ternary(self) -> Optional[str]:
        value = self.binary(0)
        if self.accept("?"):
            self.enter()
            first = self.assignment()
            self.expect(":")
            second = self.assignment()
            self.depth -= 1
            value = _wider(first, second)
            self.charge(COST_SELECT * _components(value))
        return value

    def binary(self, level: int) -> Optional[str]:
        if level == len(_BINARY_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while True:
            t = self.peek()
            self.refuse_word(t)
            if t.kind == "op" and t.text in _BINARY_LEVELS[level]:
                self.next()
                right = self.binary(level + 1)
                extra = 0
                if t.text in ("+", "-", "*", "/"):
                    left, cost, extra = _arith(t.text, left, right)
                elif t.text in ("==", "!="):
                    left, cost = "bool", max(_components(left), _components(right))
                else:
                    left, cost = "bool", 1
                self.charge(cost, 1, extra)
            else:
                return left

    def unary(self) -> Optional[str]:
        t = self.peek()
        self.refuse_word(t)
        if t.kind == "op" and t.text in ("+", "-", "!", "++", "--"):
            self.next()
            self.enter()
            value = self.unary()
            self.depth -= 1
            if t.text == "!":
                self.charge(1)
                return "bool"
            self.charge(0 if t.text == "+" else _components(value))
            return value
        return self.postfix()

    def postfix(self) -> Optional[str]:
        value = self.primary()
        while True:
            t = self.peek()
            self.refuse_word(t)
            if t.text == "[":
                self.next()
                self.expression()
                self.expect("]")
                value = _index_type(value)
                self.charge(1)
            elif t.text == ".":
                self.next()
                f = self.next()
                if f.kind != "id":
                    raise _Refuse("syntax", "expected a field after '.'")
                if f.text == "length":
                    self.expect("(")
                    self.expect(")")
                    value = "int"
                elif not _SWIZZLE_RE.match(f.text):
                    raise _Refuse("construct", "field %r (no structs)" % f.text)
                else:
                    value = _make_type(_dims(value)[0], 1, len(f.text))
                self.charge(0)
            elif t.text in ("++", "--"):
                self.next()
                self.charge(_components(value))
            else:
                return value

    def arguments(self) -> List[Optional[str]]:
        self.expect("(")
        args: List[Optional[str]] = []
        if self.accept(")"):
            return args
        if self.peek().text == "void" and self.peek(1).text == ")":
            self.next()
            self.next()
            return args
        while True:
            args.append(self.assignment())
            if len(args) > 16:
                raise _Refuse("limit", "too many arguments")
            if self.accept(")"):
                return args
            self.expect(",")

    def texture_call(self, word: str) -> None:
        """``word(tex|tex2, ...)``: the sampler is taken here, the rest are ordinary arguments."""
        self.expect("(")
        sampler = self.next()
        if sampler.text not in TEXTURE_UNITS or self.peek().text != ",":
            raise _Refuse("sampler", "%s() on something other than tex or tex2" % word)
        if sampler.text not in self.info.uniforms:
            raise _Refuse("name", "undeclared sampler %r" % sampler.text)
        self.expect(",")
        count = 1
        while True:
            self.assignment()
            count += 1
            if count > 4:
                raise _Refuse("limit", "too many arguments")
            if self.accept(")"):
                return
            self.expect(",")

    def no_call_here(self, word: str) -> None:
        if self.in_global_init:
            raise _Refuse("global", "function call %r in a global initialiser (it would run per invocation)"
                          % word)

    def primary(self) -> Optional[str]:
        t = self.next()
        self.refuse_word(t)
        if t.kind == "num":
            self.charge(0)
            return _literal_type(t.text)
        if t.text == "(":
            value = self.expression()
            self.expect(")")
            return value
        if t.kind != "id":
            raise _Refuse("syntax", "unexpected %r" % (t.text or "end of source"))
        word = t.text
        if word in ("true", "false"):
            self.charge(0)
            return "bool"
        if word in TYPES:
            if word in ("void", "sampler2D"):
                raise _Refuse("syntax", "%s in an expression" % word)
            if self.peek().text == "[":
                raise _Refuse("construct", "array constructor")
            self.arguments()
            self.charge(_components(word))                  # constructors by size
            return word
        if word in BUILTIN_FUNCTIONS:
            only = BUILTIN_FUNCTIONS[word]
            if only and only != self.stage:
                raise _Refuse("builtin", "%s() in the %s shader" % (word, self.stage))
            if self.peek().text != "(":
                raise _Refuse("syntax", "%s used as a value" % word)
            self.no_call_here(word)
            if word == "ftransform":
                if self.peek(1).text != ")":
                    raise _Refuse("syntax", "ftransform takes no arguments: only ftransform() is accepted")
                self.next()
                self.next()
                self.info.uses.update(("rb_ModelViewProjectionMatrix", "rb_Vertex"))
                self.charge(COST_FTRANSFORM)
                return "vec4"
            if word in _TEXTURE_FUNCTIONS:
                self.texture_call(word)
                self.charge(COST_TEXTURE)
                return "vec4"
            args = self.arguments()
            result = _builtin_result(word, args)
            extra = _COMPILE_EXTRA.get(word, 0) * max([_components(a) for a in args] + [1])
            self.charge(_builtin_cost(word, args, result), 1, extra)
            return result
        if word.startswith("gl_"):
            value = self.gl_name(word)
            self.charge(0)
            return value
        if word in _STATEMENT_WORDS or word in _PRECISION:
            raise _Refuse("syntax", "unexpected %r" % word)
        if word.startswith("rb_") or word.startswith("_") or "__" in word:
            raise _Refuse("name", "reserved name %r" % word)
        if self.peek().text == "(":
            if word == "main":
                raise _Refuse("structure", "call to main")
            self.no_call_here(word)
            fn = self.info.functions.get(word)
            if fn is None:
                raise _Refuse("builtin", "unknown function %r (not declared before this call)" % word)
            if self.fn is not None:
                self.fn.calls.append((word, self.mult))
            self.arguments()
            self.charge(COST_CALL)
            return fn.ret
        sym = self.lookup(word)
        if sym is None:
            raise _Refuse("name", "undeclared identifier %r" % word)
        if sym.type == "sampler2D":
            raise _Refuse("sampler", "sampler %s used outside a texture lookup" % word)
        self.charge(0)
        return sym.type + ("[%d]" % sym.array if sym.array else "")

    def gl_name(self, word: str) -> str:
        entry = _GL_NAMES.get(word)
        if entry is None:
            raise _Refuse("builtin", "unknown built-in %s" % word)
        if self.stage not in entry:
            raise _Refuse("builtin", "%s in the %s shader" % (word, self.stage))
        self.info.uses.update(entry[self.stage][1])
        if word == "gl_FrontColor":
            self.info.writes_front_color = True
        if word in ("gl_TexCoord", "gl_FragData"):
            self.expect("[")
            index = _int_value(self.next())
            limit = TEXCOORD_SETS if word == "gl_TexCoord" else 1
            if index >= limit:
                raise _Refuse("builtin", "%s[%d]" % (word, index))
            self.expect("]")
            if word == "gl_TexCoord":
                self.info.texcoord_sets = max(self.info.texcoord_sets, index + 1)
        return _GL_TYPES[word]


def _int_value(t: _Tok) -> int:
    """A decimal integer literal; octal and hex are refused where a count or index is read."""
    if t.kind != "num" or not t.text.isdigit() or (len(t.text) > 1 and t.text[0] == "0"):
        raise _Refuse("construct", "expected a decimal integer literal, got %r" % t.text)
    return int(t.text)


def _loop_count(start: int, op: str, bound: int, step: int) -> Optional[int]:
    """Iterations of ``for (i = start; i op bound; i += step)``; None past the cap (or never ending)."""
    if step == 0:
        return None
    i, count = start, 0
    while _compare(i, op, bound):
        count += 1
        if count > LOOP_ITERATIONS_MAX:
            return None
        i += step
    return count


def _compare(a: int, op: str, b: int) -> bool:
    return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b, "!=": a != b}[op]


def _check_not_written(body: Sequence[_Tok], var: str) -> None:
    for k, t in enumerate(body):
        if t.text != var or t.kind != "id":
            continue
        prev = body[k - 1].text if k else ""
        nxt = body[k + 1].text if k + 1 < len(body) else ""
        if prev == ".":
            continue
        if nxt in _ASSIGN_OPS or nxt in ("++", "--") or prev in ("++", "--"):
            raise _Refuse("loop", "loop variable %r written in the loop body" % var)
        if prev in ("int", "float", "bool", ",") and k >= 1 and nxt in ("=", ";", ","):
            raise _Refuse("loop", "loop variable %r redeclared in the body" % var)


def _call_graph_cost(functions: Dict[str, _Function], prologue: _Function, work_max: int) -> Tuple[int, int]:
    """(work of one invocation, compile size) with every call inlined; refuses recursion and either bound.

    The work is main's (with the global initialisers, which run before it); the compile size is the sum over
    every defined function, called or not (the driver compiles them all)."""
    done: Dict[str, Tuple[int, int]] = {}
    state: Dict[str, int] = {}

    def visit(name: str, depth: int) -> Tuple[int, int]:
        hit = done.get(name)
        if hit is not None:
            return hit
        if state.get(name) == 1:
            raise _Refuse("recursion", "recursion through %r" % name)
        if depth > FUNCTIONS_MAX + 1:
            raise _Refuse("recursion", "call chain too deep")
        fn = functions[name]
        if not fn.defined:
            raise _Refuse("structure", "function %r declared but never defined" % name)
        state[name] = 1
        work, size = fn.work, fn.size
        for callee, mult in fn.calls:
            callee_work, callee_size = visit(callee, depth + 1)
            work += mult * callee_work
            size += mult * callee_size
            if work > work_max:
                raise _Refuse("work", "static work over %d per invocation (calls inlined)" % work_max)
            if size > UNROLLED_MAX:
                raise _Refuse("complexity", "unrolled size over %d (calls inlined)" % UNROLLED_MAX)
        state[name] = 2
        done[name] = (work, size)
        return work, size

    total_size = prologue.size
    for name in sorted(functions):          # every function, so recursion outside main is refused too
        if functions[name].defined:
            total_size += visit(name, 0)[1]
            if total_size > UNROLLED_MAX:
                raise _Refuse("complexity", "unrolled size over %d (all functions)" % UNROLLED_MAX)
    work = done["main"][0] + prologue.work
    if work > work_max:
        raise _Refuse("work", "static work over %d per invocation (with the global initialisers)" % work_max)
    return work, total_size


# -- translation -----------------------------------------------------------------------------------

def _main_body_start(toks: List[_Tok]) -> int:
    """Index of the '{' that opens main's definition (-1 when there is none)."""
    for k, t in enumerate(toks):
        if t.text == "main" and t.kind == "id" and k + 1 < len(toks) and toks[k + 1].text == "(":
            j = k + 2
            while j < len(toks) and toks[j].text != ")":
                j += 1
            if j + 1 < len(toks) and toks[j + 1].text == "{":
                return j + 1
    return -1


def _emit(info: _StageInfo, shared: Dict[str, Any]) -> str:
    stage = info.stage
    head: List[str] = ["#version 330 core"]
    uses = shared["uses"]
    # a pixel stage that reads the colour of a vertex stage that never writes it gets the material colour,
    # as the fixed-function vertex stage would have passed it
    pass_colour = stage == VERTEX and "rb_FrontColor" in uses and not info.writes_front_color
    own = info.uses | ({"rb_Color"} if pass_colour else set())
    if stage == VERTEX:
        for name, typ in _VERTEX_INPUTS.items():
            if name in own:
                head.append("in %s %s;" % (typ, name))
    for name, typ in _MATRIX_UNIFORMS.items():
        if name in own:
            head.append("uniform %s %s;" % (typ, name))
    direction = "out" if stage == VERTEX else "in"
    if shared["texcoord_sets"]:
        head.append("%s vec4 rb_TexCoord[%d];" % (direction, shared["texcoord_sets"]))
    if "rb_FrontColor" in uses:
        head.append("%s vec4 rb_FrontColor;" % direction)
    if stage == PIXEL:
        head.append("out vec4 rb_FragColor;")
    body: List[str] = []
    toks = info.tokens
    inject_at = _main_body_start(toks) if pass_colour else -1
    k = 0
    while k < len(toks):
        t = toks[k]
        text = t.text
        prev = toks[k - 1].text if k else ""
        if t.kind == "id" and prev != ".":
            if text == "varying":
                text = direction
            elif text == "ftransform":
                body.append("(rb_ModelViewProjectionMatrix * rb_Vertex)")
                k += 3                       # ftransform ( ), the only form the parser accepts
                continue
            elif text in _TEXTURE_FUNCTIONS:
                text = _TEXTURE_FUNCTIONS[text]
            elif text == "gl_FragData":
                body.append("rb_FragColor")
                k += 4                       # gl_FragData [ 0 ]
                continue
            elif text.startswith("gl_"):
                text = _GL_NAMES[text][stage][0]
            elif text in info.names and text != "main" and text not in CLIENT_UNIFORMS:
                text = "s_" + text
        body.append(text)
        if k == inject_at:
            body.append("rb_FrontColor = rb_Color ;")
        k += 1
    return "\n".join(head) + "\n" + " ".join(body) + "\n"


def _analyse(stage: str, source: str) -> _StageInfo:
    info = _Parser(stage, tokenize(source)).parse()
    if stage == VERTEX and "gl_Position" not in {t.text for t in info.tokens} and \
            "ftransform" not in {t.text for t in info.tokens}:
        raise _Refuse("structure", "vertex shader never writes gl_Position")
    return info


def stage_metrics(stage: str, source: Any) -> Union[StageMetrics, Refusal]:
    """The static costs of one stage, or why it is refused. Never raises."""
    try:
        info = _analyse(stage, source)
        return StageMetrics(stage, info.work, info.size, info.nodes, info.largest_expression)
    except _Refuse as exc:
        return Refusal(exc.kind, exc.reason, stage)
    except RecursionError:
        return Refusal("limit", "nesting too deep", stage)
    except Exception as exc:  # a parser bug must not reach the frame loop
        return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]), stage)


# The client's stage for an object that has a script shader for only the other one. The real client's old
# pipeline ran a lone vertex shader with fixed-function texturing (texture unit 0 times the interpolated colour)
# and a lone pixel shader after fixed-function transform; these are those, in the same dialect, validated and
# translated like a script's own text. The fixed-function fog has no counterpart: the 3D scripts bake their own
# fog into their pixel shaders, and gl_Fog is not mapped.
DEFAULT_PIXEL_TEXTURED = "uniform sampler2D tex; void main() { gl_FragColor = texture2D(tex, gl_TexCoord[0].st) * " \
                         "gl_Color; }"
DEFAULT_PIXEL_COLOUR = "void main() { gl_FragColor = gl_Color; }"


def _default_vertex_source(pixel: _StageInfo) -> str:
    decls = " ".join("varying %s %s;" % (typ, name) for name, typ in sorted(pixel.varyings.items()))
    writes = ["gl_Position = ftransform();", "gl_FrontColor = gl_Color;"]
    for n in range(pixel.texcoord_sets):
        writes.append("gl_TexCoord[%d] = %s;" % (n, "gl_MultiTexCoord0" if n == 0 else "vec4(0.0, 0.0, 0.0, 1.0)"))
    writes += ["%s = %s(0.0);" % (name, typ) for name, typ in sorted(pixel.varyings.items())]
    return decls + " void main() { " + " ".join(writes) + " }"


def _present(source: Any) -> bool:
    return not (source is None or (isinstance(source, str) and not source.strip()))


def translate_pair(vertex_source: Any, pixel_source: Any) -> Union[Translation, Refusal]:
    """Validate both stages and return the core-profile sources, or a Refusal. Never raises. A missing
    (empty or None) stage is the client's default for it (``DEFAULT_PIXEL_*``, :func:`_default_vertex_source`);
    both missing is a refusal."""
    stage = VERTEX
    try:
        has_vertex, has_pixel = _present(vertex_source), _present(pixel_source)
        if not has_vertex and not has_pixel:
            return Refusal("structure", "no shader stage")
        if has_vertex:
            vs = _analyse(VERTEX, vertex_source)
            stage = PIXEL
            ps = _analyse(PIXEL, pixel_source if has_pixel else
                          DEFAULT_PIXEL_TEXTURED if vs.texcoord_sets else DEFAULT_PIXEL_COLOUR)
        else:
            stage = PIXEL
            ps = _analyse(PIXEL, pixel_source)
            stage = VERTEX
            vs = _analyse(VERTEX, _default_vertex_source(ps))
        stage = ""
        for name, typ in ps.varyings.items():
            if vs.varyings.get(name) != typ:
                return Refusal("varying", "pixel varying %r is not a %s varying of the vertex shader"
                               % (name, typ), PIXEL)
        uses = vs.uses | ps.uses
        if "rb_FrontColor" in uses and not vs.writes_front_color:
            uses.add("rb_Color")
        shared = {"uses": uses, "texcoord_sets": max(vs.texcoord_sets, ps.texcoord_sets)}
        uniforms = {n for n in CLIENT_UNIFORMS if n in vs.uniforms or n in ps.uniforms}
        for name in uniforms:
            if vs.uniforms.get(name, ps.uniforms.get(name)) != ps.uniforms.get(name, vs.uniforms.get(name)):
                return Refusal("uniform", "%s declared with two types" % name)
        return Translation(_emit(vs, shared), _emit(ps, shared), uses | uniforms)
    except _Refuse as exc:
        return Refusal(exc.kind, exc.reason, stage)
    except RecursionError:
        return Refusal("limit", "nesting too deep", stage)
    except Exception as exc:  # a parser bug must not reach the frame loop
        return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]), stage)


# -- compile, draw ---------------------------------------------------------------------------------

@dataclass
class DrawState:
    """Per-draw inputs; matrices are 4x4 in the column-vector form of :mod:`.space`."""

    model: Any
    view: Any
    projection: Any
    camera_position: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    color: Tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0)


class ServerProgram:
    """A linked, validated server shader pair."""

    def __init__(self, ctx: Any, program: Any, translation: Translation, compile_seconds: float) -> None:
        self.ctx = ctx
        self.program = program
        self.translation = translation
        self.compile_seconds = compile_seconds
        self.failures = 0
        self.last_error = ""
        self._white: Any = None

    @property
    def broken(self) -> bool:
        return self.failures >= DRAW_FAILURES_MAX

    def _uniform(self, name: str, data: bytes) -> None:
        member = self.program.get(name, None)
        if member is not None:
            member.write(data)

    def draw_part(self, part: Any, state: DrawState, texture: Any = None, texture2: Any = None,
                  mode: int = GL_TRIANGLES) -> bool:
        """Draw one mesh part with this program. False (and nothing raised) when it could not."""
        if self.broken or self.program is None:
            return False
        vao = None
        try:
            import numpy as np
            model = np.asarray(state.model, dtype=np.float64).reshape(4, 4)
            view = np.asarray(state.view, dtype=np.float64).reshape(4, 4)
            proj = np.asarray(state.projection, dtype=np.float64).reshape(4, 4)
            mv = view @ model
            if not (np.isfinite(mv).all() and np.isfinite(proj).all()):
                return False
            try:
                mv_inv = np.linalg.inv(mv)
                normal = np.linalg.inv(mv[:3, :3]).T
            except np.linalg.LinAlgError:
                mv_inv, normal = np.identity(4), np.identity(3)
            if not (np.isfinite(mv_inv).all() and np.isfinite(normal).all()):
                mv_inv, normal = np.identity(4), np.identity(3)

            def gl(m: Any) -> bytes:
                return np.ascontiguousarray(m.T, dtype=np.float32).tobytes()

            self._uniform("rb_ModelViewMatrix", gl(mv))
            self._uniform("rb_ProjectionMatrix", gl(proj))
            self._uniform("rb_ModelViewProjectionMatrix", gl(proj @ mv))
            self._uniform("rb_ModelViewMatrixInverse", gl(mv_inv))
            self._uniform("rb_NormalMatrix", gl(normal))
            colour = [float(c) for c in tuple(state.color)[:4]] + [1.0] * max(0, 4 - len(tuple(state.color)))
            cam = [float(c) for c in tuple(state.camera_position)[:3]]
            if not all(np.isfinite(colour + cam)):
                return False
            self._uniform("rb_Color", np.asarray(colour, dtype=np.float32).tobytes())
            self._uniform("camPos", np.asarray(cam, dtype=np.float32).tobytes())
            for name, tex in (("tex", texture), ("tex2", texture2)):
                member = self.program.get(name, None)
                if member is None:
                    continue
                unit = TEXTURE_UNITS[name]
                member.value = unit
                (tex if tex is not None else self._white_texture()).use(location=unit)
            names = []
            fmt = []
            for name, width in (("rb_Vertex", 3), ("rb_Normal", 3), ("rb_MultiTexCoord0", 2)):
                if self.program.get(name, None) is not None:
                    names.append(name)
                    fmt.append("%df" % width)
                else:
                    fmt.append("%dx4" % width)
            content = [(part.vbo, " ".join(fmt), *names)] if names else []
            vao = self.ctx.vertex_array(self.program, content, part.ibo, index_element_size=4)
            vao.render(mode, vertices=int(part.count))
            return True
        except Exception as exc:  # a driver or binding error must not reach the frame loop
            self.failures += 1
            self.last_error = "%s: %s" % (type(exc).__name__, str(exc)[:REASON_MAX])
            return False
        finally:
            if vao is not None:
                try:
                    vao.release()
                except Exception:
                    pass

    def _white_texture(self) -> Any:
        if self._white is None:
            self._white = self.ctx.texture((1, 1), 4, b"\xff\xff\xff\xff")
        return self._white

    def release(self) -> None:
        for obj in (self.program, self._white):
            if obj is not None:
                try:
                    obj.release()
                except Exception:
                    pass
        self.program = None
        self._white = None


def compile_pair(vertex_source: Any, pixel_source: Any, ctx: Any,
                 time_limit: float = COMPILE_TIME_MAX_S,
                 clock: Any = time.perf_counter) -> Union[ServerProgram, Refusal]:
    """Translate, validate, then compile and link once. Never raises. A refusal by the driver carries the
    seconds it took (``Refusal.seconds``)."""
    translated = translate_pair(vertex_source, pixel_source)
    if isinstance(translated, Refusal):
        return translated
    started = clock()
    try:
        program = ctx.program(vertex_shader=translated.vertex, fragment_shader=translated.pixel)
    except Exception as exc:
        elapsed = clock() - started
        first = " ".join(line.strip() for line in str(exc).splitlines() if "error" in line.lower())
        return Refusal("compile", (first or type(exc).__name__)[:REASON_MAX], seconds=elapsed)
    elapsed = clock() - started
    if elapsed > time_limit:
        try:
            program.release()
        except Exception:
            pass
        return Refusal("slow", "compile and link took %.3f s (limit %.3f s)" % (elapsed, time_limit),
                       seconds=elapsed)
    return ServerProgram(ctx, program, translated, elapsed)


def pair_key(vertex_source: Any, pixel_source: Any) -> str:
    h = hashlib.sha256()
    for part in (vertex_source, pixel_source):
        text = part if isinstance(part, str) else repr(type(part))
        h.update(text[:SOURCE_MAX + 1].encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


class ShaderCache:
    """Programs by pair key: bounded LRU of programs, bounded memo of refusals, and the session's backstops.

    Every compile, whichever entry point asks, counts against ``compiles_per_frame`` and ``compiles_per_second``.
    A refused text (by the validator or the driver) is remembered and never compiled again. The session budget:
    ``SESSION_SLOW_MAX`` pairs that took longer than ``time_limit``, or more than
    ``SESSION_COMPILE_SECONDS_MAX`` of driver time inside any ``SESSION_COMPILE_WINDOW_S``, turn server shading
    off for the rest of the session (``disabled`` holds why; one log line): every lookup is then a refusal and
    the programs are released at the next :meth:`begin_frame`, so every object goes back to the client's own
    shading."""

    def __init__(self, ctx: Any, max_programs: int = CACHE_PROGRAMS, max_refusals: int = CACHE_REFUSALS,
                 compiles_per_frame: int = COMPILES_PER_FRAME, time_limit: float = COMPILE_TIME_MAX_S,
                 clock: Any = time.perf_counter, compiles_per_second: int = COMPILES_PER_SECOND) -> None:
        self.ctx = ctx
        self.max_programs = max(1, max_programs)
        self.max_refusals = max(1, max_refusals)
        self.compiles_per_frame = compiles_per_frame
        self.time_limit = time_limit
        self.clock = clock
        self.programs: "OrderedDict[str, ServerProgram]" = OrderedDict()
        self.refusals: "OrderedDict[str, Refusal]" = OrderedDict()
        self.stats: Counter = Counter()
        self.compile_times: List[float] = []
        self._budget = compiles_per_frame
        self.compiles_per_second = compiles_per_second
        self._window_start = float("-inf")      # the one-second rate window and its count
        self._window_count = 0
        self._retired: List[ServerProgram] = []
        self.disabled: Optional[str] = None      # why server shading is off for the session
        self.slow_pairs = 0
        self._spent: "deque[Tuple[float, float]]" = deque()     # (when, driver seconds) inside the window

    def begin_frame(self) -> None:
        self._budget = self.compiles_per_frame
        retired, self._retired = self._retired, []
        for old in retired:                      # nothing drew with these in the frame that just ended
            old.release()

    def get(self, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        """The program for this text pair (keyed by its hash); None while the compile budget is spent."""
        try:
            return self._lookup(pair_key(vertex_source, pixel_source), vertex_source, pixel_source)
        except Exception as exc:  # never into the frame loop
            self.stats["internal"] += 1
            return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]))

    def get_keyed(self, key: str, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        """Like :meth:`get` with the caller's ``key`` (the hashes the override store computed) instead of a hash
        of the text, so no shader text is hashed per frame. A program pushed out of the LRU (or found broken)
        is released at the next :meth:`begin_frame`, so one the frame already drew with stays valid until the
        frame ends."""
        try:
            return self._lookup(key, vertex_source, pixel_source)
        except Exception as exc:  # never into the frame loop
            self.stats["internal"] += 1
            return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]))

    def peek(self, key: str) -> Optional[ServerProgram]:
        """The program held under ``key`` (refreshed in the LRU order), None when absent, broken or disabled."""
        if self.disabled is not None:
            return None
        prog = self.programs.get(key)
        if prog is None:
            return None
        if prog.broken:
            self.programs.pop(key)
            self._retired.append(prog)
            self._refuse(key, Refusal("draw", "draw failed: " + prog.last_error))
            return None
        self.programs.move_to_end(key)
        return prog

    def _lookup(self, key: str, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        if self.disabled is not None:
            return Refusal("disabled", self.disabled)
        prog = self.peek(key)
        if prog is not None:
            return prog
        refused = self.refusals.get(key)
        if refused is not None:
            self.refusals.move_to_end(key)
            return refused
        if self._budget <= 0:
            return None
        now = self.clock()
        if now - self._window_start >= 1.0:
            self._window_start, self._window_count = now, 0
        if self._window_count >= self.compiles_per_second:
            return None
        self._budget -= 1
        self._window_count += 1
        result = compile_pair(vertex_source, pixel_source, self.ctx, self.time_limit, self.clock)
        seconds = result.compile_seconds if isinstance(result, ServerProgram) else result.seconds
        if isinstance(result, Refusal):
            self._refuse(key, result)
        else:
            self.stats["compiled"] += 1
            self.compile_times.append(seconds)
            del self.compile_times[:-64]
            self.programs[key] = result
            while len(self.programs) > self.max_programs:
                _, old = self.programs.popitem(last=False)
                self._retired.append(old)
                self.stats["evicted"] += 1
        self._account(now, seconds)
        return result

    def _account(self, now: float, seconds: float) -> None:
        """The session budget: slow pairs and driver time inside the window."""
        if seconds > self.time_limit:
            self.slow_pairs += 1
        if seconds > 0.0:
            self._spent.append((now, seconds))
        while self._spent and now - self._spent[0][0] > SESSION_COMPILE_WINDOW_S:
            self._spent.popleft()
        spent = sum(s for _, s in self._spent)
        if self.slow_pairs >= SESSION_SLOW_MAX:
            self.disable("%d shader pairs were slow to compile" % self.slow_pairs)
        elif spent > SESSION_COMPILE_SECONDS_MAX:
            self.disable("%.1f s of shader compiling within %.0f s" % (spent, SESSION_COMPILE_WINDOW_S))

    def disable(self, reason: str) -> None:
        """Turn server shading off for the rest of the session (once; logged once)."""
        if self.disabled is not None:
            return
        self.disabled = reason
        self.stats["disabled"] = 1
        _log.warning("server shaders off for this session: %s", reason)
        self._retired.extend(self.programs.values())
        self.programs.clear()

    def _refuse(self, key: str, refusal: Refusal) -> Refusal:
        self.stats["refused"] += 1
        self.stats["refused:" + refusal.kind] += 1
        self.refusals[key] = refusal
        while len(self.refusals) > self.max_refusals:
            self.refusals.popitem(last=False)
        return refusal

    def release(self) -> None:
        for prog in list(self.programs.values()) + self._retired:
            prog.release()
        self.programs.clear()
        self.refusals.clear()
        self._retired = []


# -- native fallback -------------------------------------------------------------------------------

POSE_SCALE_STEP = 128.0


def native_scale(scale: Sequence[float], vertex_source: Any, server_shading: bool) -> Tuple[float, float, float]:
    """The scale to draw an object with. With a server vertex shader assigned but not in use
    (disabled or refused), ``scale.x`` is forced to 1: the scripts pass a pose index through it.
    A (0, 0, 0) scale (the wire's "unset") is left alone."""
    sx, sy, sz = (float(v) for v in tuple(scale)[:3])
    if server_shading or not vertex_source:
        return sx, sy, sz
    if sx == 0.0 and sy == 0.0 and sz == 0.0:
        return sx, sy, sz
    return 1.0, sy, sz


def pose_from_scale(scale_x: float) -> int:
    """The pose index a ``scale.x = 1 + pose / 128`` encodes (what the captured vertex shader reads)."""
    try:
        value = (float(scale_x) - 1.0) * POSE_SCALE_STEP
    except (TypeError, ValueError):
        return 0
    if value != value or value in (float("inf"), float("-inf")):
        return 0
    return max(0, min(4095, int(value + 0.5) if value >= 0 else 0))
