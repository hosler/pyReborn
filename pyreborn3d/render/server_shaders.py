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
    Pure Python, no GL: validate both stages and produce the two core-profile sources.
``compile_pair(vertex_source, pixel_source, ctx) -> ServerProgram | Refusal``
    ``translate_pair`` and then one compile and link with moderngl, timed. A pair whose compile
    and link take longer than ``COMPILE_TIME_MAX_S`` is released and refused.
``ShaderCache(ctx)``
    ``get(vertex_source, pixel_source) -> ServerProgram | Refusal | None`` keyed by the SHA-256
    of the pair. ``None`` means "not compiled yet" (at most ``COMPILES_PER_FRAME`` compiles
    happen between two ``begin_frame()`` calls): draw the fallback this frame. Programs are kept
    in a bounded LRU (``CACHE_PROGRAMS``; GL objects are released on eviction), refusals in a
    bounded memo (``CACHE_REFUSALS``) so a refused or slow pair is never compiled again.
    ``stats`` counts refusals by reason class. ``release()`` frees everything.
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
  ``EXPR_DEPTH_MAX``, and a static work bound ``WORK_MAX`` (statements weighted by loop counts,
  calls inlined) so a chain of functions that call each other twice cannot explode.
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
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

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
WORK_MAX = 20000
ARRAY_SIZE_MAX = 64
VARYINGS_MAX = 8
UNIFORMS_MAX = 16
TEXCOORD_SETS = 4
COMPILE_TIME_MAX_S = 0.25
CACHE_PROGRAMS = 32
CACHE_REFUSALS = 512
COMPILES_PER_FRAME = 1
COMPILES_PER_SECOND = 8
DRAW_FAILURES_MAX = 3
REASON_MAX = 160

GL_TRIANGLES = 4                 # moderngl.TRIANGLES, without importing moderngl here

VERTEX, PIXEL = "vertex", "pixel"

#: The client uniforms the real client sets on every draw, with the type a shader must give them.
CLIENT_UNIFORMS = {"tex": "sampler2D", "tex2": "sampler2D", "camPos": "vec3"}
TEXTURE_UNITS = {"tex": 0, "tex2": 1}


# -- results ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Refusal:
    """Why a pair is not used. ``kind`` is a short class for counting, ``reason`` the detail."""

    kind: str
    reason: str
    stage: str = ""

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

_MATRIX_UNIFORMS = {"rb_ModelViewMatrix": "mat4", "rb_ProjectionMatrix": "mat4",
                    "rb_ModelViewProjectionMatrix": "mat4", "rb_ModelViewMatrixInverse": "mat4",
                    "rb_NormalMatrix": "mat3", "rb_Color": "vec4"}
_VERTEX_INPUTS = {"rb_Vertex": "vec4", "rb_Normal": "vec3", "rb_MultiTexCoord0": "vec4"}

_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/="}
_BINARY_LEVELS = [{"||"}, {"^^"}, {"&&"}, {"==", "!="}, {"<", ">", "<=", ">="}, {"+", "-"}, {"*", "/"}]
_REFUSED_OPS = {"%", "&", "|", "^", "<<", ">>", "~", "%=", "&=", "|=", "^=", "<<=", ">>="}
_SWIZZLE_RE = re.compile(r"^(?:[xyzw]{1,4}|[rgba]{1,4}|[stpq]{1,4})$")
_RELOPS = {"<", "<=", ">", ">=", "!="}


# -- parser and validator --------------------------------------------------------------------------

@dataclass
class _Function:
    name: str
    base: int = 0
    calls: List[Tuple[str, int]] = field(default_factory=list)     # (callee, loop multiplier)
    defined: bool = False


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
    work: int = 0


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
        self.referenced: List[str] = []     # user names referenced (checked after the parse)
        self.called: List[str] = []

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

    # names
    def declare(self, name: _Tok, what: str) -> None:
        text = name.text
        if name.kind != "id":
            raise _Refuse("syntax", "expected a name for the %s, got %r" % (what, text))
        self.refuse_word(name)
        if text.startswith("gl_"):
            raise _Refuse("builtin", "declaring %s" % text)
        if (text in TYPES or text in BUILTIN_FUNCTIONS or text in _STATEMENT_WORDS or text in _PRECISION
                or text.startswith("rb_") or "__" in text):
            raise _Refuse("name", "reserved name %r" % text)
        if text in CLIENT_UNIFORMS and what != "uniform":
            raise _Refuse("name", "%r is a client uniform" % text)
        if text == "main" and what != "function":
            raise _Refuse("name", "'main' declared as a %s" % what)
        self.info.names.add(text)

    def statement_counted(self) -> None:
        self.statements += 1
        if self.statements > STATEMENTS_MAX:
            raise _Refuse("limit", "more than %d statements" % STATEMENTS_MAX)
        if self.fn is not None:
            self.fn.base += self.mult

    # top level
    def parse(self) -> _StageInfo:
        while self.peek().kind != "eof":
            self.external()
        info = self.info
        if "main" not in info.functions or not info.functions["main"].defined:
            raise _Refuse("structure", "no main()")
        for name in self.referenced:
            if name not in info.names:
                raise _Refuse("name", "undeclared identifier %r" % name)
        for name in self.called:
            if name not in info.functions:
                raise _Refuse("builtin", "unknown function %r" % name)
        info.work = _call_graph_work(info.functions)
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
            self.declarators(type_name, "global", is_const, require_init=is_const)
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
            self.declare(name, "uniform")
            if self.peek().text == "[":
                if type_name == "sampler2D" or name.text in CLIENT_UNIFORMS:
                    raise _Refuse("uniform", "array of %s" % name.text)
                self.next()
                self.array_size()
            if self.peek().text == "=":
                raise _Refuse("construct", "uniform initialiser")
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
            self.declare(name, "varying")
            if self.peek().text in ("[", "="):
                raise _Refuse("varying", "varying array or initialiser")
            if name.text in self.info.varyings and self.info.varyings[name.text] != type_name:
                raise _Refuse("varying", "varying %r redeclared" % name.text)
            self.info.varyings[name.text] = type_name
            if len(self.info.varyings) > VARYINGS_MAX:
                raise _Refuse("limit", "more than %d varyings" % VARYINGS_MAX)
            if not self.accept(","):
                return

    def declarators(self, type_name: str, what: str, is_const: bool, require_init: bool) -> None:
        while True:
            name = self.next()
            self.declare(name, what)
            if self.accept("["):
                self.array_size()
                if self.peek().text == "=":
                    raise _Refuse("construct", "array initialiser")
            if self.accept("="):
                self.assignment()
            elif require_init:
                raise _Refuse("syntax", "const %r without a value" % name.text)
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
            fn = _Function(name.text)
            self.info.functions[name.text] = fn
            if len(self.info.functions) > FUNCTIONS_MAX:
                raise _Refuse("limit", "more than %d functions" % FUNCTIONS_MAX)
        self.expect("(")
        params = 0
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
                if self.peek().kind == "id":
                    self.declare(self.next(), "parameter")
                if self.accept("["):
                    self.array_size()
                if not self.accept(","):
                    break
        self.expect(")")
        if name.text == "main" and (ret != "void" or params):
            raise _Refuse("structure", "main must be void main()")
        if self.accept(";"):
            return
        if fn.defined and name.text == "main":
            raise _Refuse("structure", "main defined twice")
        fn.defined = True
        outer = self.fn
        self.fn, self.mult = fn, 1
        self.block(0)
        self.fn = outer

    def block(self, depth: int) -> None:
        if depth >= BLOCK_DEPTH_MAX:
            raise _Refuse("limit", "blocks nested deeper than %d" % BLOCK_DEPTH_MAX)
        self.expect("{")
        while not self.accept("}"):
            if self.peek().kind == "eof":
                raise _Refuse("syntax", "unterminated block")
            self.statement(depth + 1)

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
        self.statement(depth + 1)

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
        self.declare(var, "loop variable")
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
        body_start = self.i
        outer = self.mult
        self.mult = outer * max(count, 1)
        if self.mult > WORK_MAX:
            raise _Refuse("work", "nested loops over the work bound")
        self.sub_statement(depth)
        self.mult = outer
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

    # expressions
    def enter(self) -> None:
        self.depth += 1
        if self.depth > EXPR_DEPTH_MAX:
            raise _Refuse("limit", "expression nested deeper than %d" % EXPR_DEPTH_MAX)

    def expression(self) -> None:
        self.assignment()
        if self.peek().text == ",":
            raise _Refuse("construct", "comma operator")

    def assignment(self) -> None:
        self.enter()
        self.ternary()
        t = self.peek()
        self.refuse_word(t)
        if t.text in _ASSIGN_OPS:
            self.next()
            self.assignment()
        self.depth -= 1

    def ternary(self) -> None:
        self.binary(0)
        if self.accept("?"):
            self.enter()
            self.assignment()
            self.expect(":")
            self.assignment()
            self.depth -= 1

    def binary(self, level: int) -> None:
        if level == len(_BINARY_LEVELS):
            self.unary()
            return
        self.binary(level + 1)
        while True:
            t = self.peek()
            self.refuse_word(t)
            if t.kind == "op" and t.text in _BINARY_LEVELS[level]:
                self.next()
                self.binary(level + 1)
            else:
                return

    def unary(self) -> None:
        t = self.peek()
        self.refuse_word(t)
        if t.kind == "op" and t.text in ("+", "-", "!", "++", "--"):
            self.next()
            self.enter()
            self.unary()
            self.depth -= 1
            return
        self.postfix()

    def postfix(self) -> None:
        self.primary()
        while True:
            t = self.peek()
            self.refuse_word(t)
            if t.text == "[":
                self.next()
                self.expression()
                self.expect("]")
            elif t.text == ".":
                self.next()
                f = self.next()
                if f.kind != "id":
                    raise _Refuse("syntax", "expected a field after '.'")
                if f.text == "length":
                    self.expect("(")
                    self.expect(")")
                elif not _SWIZZLE_RE.match(f.text):
                    raise _Refuse("construct", "field %r (no structs)" % f.text)
            elif t.text in ("++", "--"):
                self.next()
            else:
                return

    def arguments(self) -> int:
        self.expect("(")
        count = 0
        if self.accept(")"):
            return 0
        if self.peek().text == "void" and self.peek(1).text == ")":
            self.next()
            self.next()
            return 0
        while True:
            self.assignment()
            count += 1
            if count > 16:
                raise _Refuse("limit", "too many arguments")
            if self.accept(")"):
                return count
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

    def primary(self) -> None:
        t = self.next()
        self.refuse_word(t)
        if t.kind == "num":
            return
        if t.text == "(":
            self.expression()
            self.expect(")")
            return
        if t.kind != "id":
            raise _Refuse("syntax", "unexpected %r" % (t.text or "end of source"))
        word = t.text
        if word in ("true", "false"):
            return
        if word in TYPES:
            if word in ("void", "sampler2D"):
                raise _Refuse("syntax", "%s in an expression" % word)
            if self.peek().text == "[":
                raise _Refuse("construct", "array constructor")
            self.arguments()
            return
        if word in BUILTIN_FUNCTIONS:
            only = BUILTIN_FUNCTIONS[word]
            if only and only != self.stage:
                raise _Refuse("builtin", "%s() in the %s shader" % (word, self.stage))
            if self.peek().text != "(":
                raise _Refuse("syntax", "%s used as a value" % word)
            if word in _TEXTURE_FUNCTIONS:
                self.texture_call(word)
            else:
                if word == "ftransform":
                    self.info.uses.update(("rb_ModelViewProjectionMatrix", "rb_Vertex"))
                self.arguments()
            if self.fn is not None:
                self.fn.base += self.mult if word in _TEXTURE_FUNCTIONS else 0
            return
        if word.startswith("gl_"):
            self.gl_name(word)
            return
        if word in _STATEMENT_WORDS or word in _PRECISION:
            raise _Refuse("syntax", "unexpected %r" % word)
        if word.startswith("rb_") or "__" in word:
            raise _Refuse("name", "reserved name %r" % word)
        if self.peek().text == "(":
            if word == "main":
                raise _Refuse("structure", "call to main")
            self.called.append(word)
            if self.fn is not None:
                self.fn.calls.append((word, self.mult))
            self.arguments()
            return
        if word in CLIENT_UNIFORMS and word not in self.info.uniforms:
            raise _Refuse("name", "undeclared identifier %r" % word)
        if word in CLIENT_UNIFORMS and CLIENT_UNIFORMS[word] == "sampler2D":
            raise _Refuse("sampler", "sampler %s used outside a texture lookup" % word)
        self.referenced.append(word)

    def gl_name(self, word: str) -> None:
        entry = _GL_NAMES.get(word)
        if entry is None:
            raise _Refuse("builtin", "unknown built-in %s" % word)
        if self.stage not in entry:
            raise _Refuse("builtin", "%s in the %s shader" % (word, self.stage))
        self.info.uses.update(entry[self.stage][1])
        if word in ("gl_TexCoord", "gl_FragData"):
            self.expect("[")
            index = _int_value(self.next())
            limit = TEXCOORD_SETS if word == "gl_TexCoord" else 1
            if index >= limit:
                raise _Refuse("builtin", "%s[%d]" % (word, index))
            self.expect("]")
            if word == "gl_TexCoord":
                self.info.texcoord_sets = max(self.info.texcoord_sets, index + 1)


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


def _call_graph_work(functions: Dict[str, _Function]) -> int:
    """Static work of main: statements times loop counts, calls inlined. Refuses recursion."""
    done: Dict[str, int] = {}
    state: Dict[str, int] = {}

    def visit(name: str, depth: int) -> int:
        if done.get(name) is not None:
            return done[name]
        if state.get(name) == 1:
            raise _Refuse("recursion", "recursion through %r" % name)
        if depth > FUNCTIONS_MAX + 1:
            raise _Refuse("recursion", "call chain too deep")
        fn = functions[name]
        if not fn.defined:
            raise _Refuse("structure", "function %r declared but never defined" % name)
        state[name] = 1
        total = fn.base
        for callee, mult in fn.calls:
            total += mult * (1 + visit(callee, depth + 1))
            if total > WORK_MAX:
                raise _Refuse("work", "static work over %d" % WORK_MAX)
        state[name] = 2
        done[name] = total
        return total

    for name in sorted(functions):          # every function, so recursion outside main is refused too
        if functions[name].defined:
            visit(name, 0)
    return done.get("main", 0)


# -- translation -----------------------------------------------------------------------------------

def _emit(info: _StageInfo, shared: Dict[str, Any]) -> str:
    stage = info.stage
    head: List[str] = ["#version 330 core"]
    uses = shared["uses"]
    if stage == VERTEX:
        for name, typ in _VERTEX_INPUTS.items():
            if name in info.uses:
                head.append("in %s %s;" % (typ, name))
    for name, typ in _MATRIX_UNIFORMS.items():
        if name in info.uses:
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
                k += 3                       # ftransform ( )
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
        k += 1
    return "\n".join(head) + "\n" + " ".join(body) + "\n"


def _analyse(stage: str, source: str) -> _StageInfo:
    info = _Parser(stage, tokenize(source)).parse()
    if stage == VERTEX and "gl_Position" not in {t.text for t in info.tokens} and \
            "ftransform" not in {t.text for t in info.tokens}:
        raise _Refuse("structure", "vertex shader never writes gl_Position")
    return info


def translate_pair(vertex_source: Any, pixel_source: Any) -> Union[Translation, Refusal]:
    """Validate both stages and return the core-profile sources, or a Refusal. Never raises."""
    stage = VERTEX
    try:
        if not vertex_source or not pixel_source:
            return Refusal("structure", "both stages are needed", "" if not vertex_source else PIXEL)
        vs = _analyse(VERTEX, vertex_source)
        stage = PIXEL
        ps = _analyse(PIXEL, pixel_source)
        stage = ""
        for name, typ in ps.varyings.items():
            if vs.varyings.get(name) != typ:
                return Refusal("varying", "pixel varying %r is not a %s varying of the vertex shader"
                               % (name, typ), PIXEL)
        work = vs.work + ps.work
        if work > WORK_MAX:
            return Refusal("work", "static work %d over %d" % (work, WORK_MAX))
        uses = vs.uses | ps.uses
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
    """Translate, validate, then compile and link once. Never raises."""
    translated = translate_pair(vertex_source, pixel_source)
    if isinstance(translated, Refusal):
        return translated
    started = clock()
    try:
        program = ctx.program(vertex_shader=translated.vertex, fragment_shader=translated.pixel)
    except Exception as exc:
        first = " ".join(line.strip() for line in str(exc).splitlines() if "error" in line.lower())
        return Refusal("compile", (first or type(exc).__name__)[:REASON_MAX])
    elapsed = clock() - started
    if elapsed > time_limit:
        try:
            program.release()
        except Exception:
            pass
        return Refusal("slow", "compile and link took %.3f s (limit %.3f s)" % (elapsed, time_limit))
    return ServerProgram(ctx, program, translated, elapsed)


def pair_key(vertex_source: Any, pixel_source: Any) -> str:
    h = hashlib.sha256()
    for part in (vertex_source, pixel_source):
        text = part if isinstance(part, str) else repr(type(part))
        h.update(text[:SOURCE_MAX + 1].encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


class ShaderCache:
    """Programs by pair hash: bounded LRU of programs, bounded memo of refusals."""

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
        self._window_start = float("-inf")      # keyed compiles: the one-second window and its count
        self._window_count = 0
        self._retired: List[ServerProgram] = []

    def begin_frame(self) -> None:
        self._budget = self.compiles_per_frame
        retired, self._retired = self._retired, []
        for old in retired:                      # nothing drew with these in the frame that just ended
            old.release()

    def get(self, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        try:
            return self._get(vertex_source, pixel_source)
        except Exception as exc:  # never into the frame loop
            self.stats["internal"] += 1
            return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]))

    def _get(self, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        key = pair_key(vertex_source, pixel_source)
        prog = self.programs.get(key)
        if prog is not None:
            if prog.broken:
                self.programs.pop(key)
                prog.release()
                return self._refuse(key, Refusal("draw", "draw failed: " + prog.last_error))
            self.programs.move_to_end(key)
            return prog
        refused = self.refusals.get(key)
        if refused is not None:
            self.refusals.move_to_end(key)
            return refused
        if self._budget <= 0:
            return None
        self._budget -= 1
        result = compile_pair(vertex_source, pixel_source, self.ctx, self.time_limit, self.clock)
        if isinstance(result, Refusal):
            return self._refuse(key, result)
        self.stats["compiled"] += 1
        self.compile_times.append(result.compile_seconds)
        del self.compile_times[:-64]
        self.programs[key] = result
        while len(self.programs) > self.max_programs:
            _, old = self.programs.popitem(last=False)
            old.release()
            self.stats["evicted"] += 1
        return result

    # -- programs under a caller-supplied key (the renderer keys them by the override's stored hashes, so
    # no shader text is hashed per frame) ------------------------------------------------------------------

    def peek(self, key: str) -> Optional[ServerProgram]:
        """The program held under ``key`` (refreshed in the LRU order), None when absent or broken."""
        prog = self.programs.get(key)
        if prog is None:
            return None
        if prog.broken:
            self.programs.pop(key)
            self._retired.append(prog)
            return None
        self.programs.move_to_end(key)
        return prog

    def get_keyed(self, key: str, vertex_source: Any, pixel_source: Any) -> Union[ServerProgram, Refusal, None]:
        """Like :meth:`get` with the caller's ``key`` instead of a hash of the text. A new program counts
        against the per-frame budget and ``compiles_per_second`` (None when either is spent). A refusal is
        returned but not memoized: the caller decides when to try a text again. A program pushed out of the
        LRU (or found broken) is released at the next :meth:`begin_frame`, so one the frame already drew
        with stays valid until the frame ends."""
        try:
            prog = self.peek(key)
            if prog is not None:
                return prog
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
            if isinstance(result, Refusal):
                self.stats["refused"] += 1
                self.stats["refused:" + result.kind] += 1
                return result
            self.stats["compiled"] += 1
            self.compile_times.append(result.compile_seconds)
            del self.compile_times[:-64]
            self.programs[key] = result
            while len(self.programs) > self.max_programs:
                _, old = self.programs.popitem(last=False)
                self._retired.append(old)
                self.stats["evicted"] += 1
            return result
        except Exception as exc:  # never into the frame loop
            self.stats["internal"] += 1
            return Refusal("internal", "%s: %s" % (type(exc).__name__, str(exc)[:80]))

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
