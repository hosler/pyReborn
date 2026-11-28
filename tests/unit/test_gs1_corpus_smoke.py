"""Smoke corpus: a third-party collection of classic GS1 level-NPC scripts run
through the CLIENT GS1 engine (pyreborn.gs1_client on reborn_protocol.gs1).

The corpus is untrusted DATA. Every script is read as text and fed to our own
interpreter; nothing in that tree is executed, imported or copied here. The
test skips cleanly when the checkout has no `third-party/` tree. Set
REBORN_GS1_CORPUS to the corpus directory to point it elsewhere.

Per script (parametrized, so a failure names the file):

  test_parses                 lexes and parses with no parser error
  test_halves_split           the //#CLIENTSIDE split the client applies loses
                              no statement text
  test_lifecycle_events       created, playerenters, timeout ticks,
                              playertouchsme, playerchats run with no escaped
                              exception, inside a wall-clock deadline and the
                              engine's own step/loop budget
  test_no_unknown_names       no command, function or built-in variable the
                              script uses is unknown to the engine

The engine does not report unknown names (an unclaimed command is a silent
no-op, an unclaimed function reads 0, an unclaimed variable falls through to
the flag store), so the test derives them from the parsed script: every
command/function/variable node is evaluated through the engine's own
interpreter against a recording proxy of its host, and a name the host was
asked for but declined is unknown. A bare variable that some script in the
corpus writes is a script-defined flag, not a built-in.
"""
import dataclasses
import functools
import logging
import os
import re
import signal
import time
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

import pytest

from pyreborn import Client
from pyreborn.gs1_client import ClientGS1
from pyreborn.gs1_client import runtime as _runtime
from pyreborn.gs1_client.objects import (
    _ClientScopeVarStore, _RefNamespaceInterpreter)
from pyreborn.gs1_client.registry import (
    _GS1_LAYER_COMMANDS, _GS1_MAIN_COMMANDS, _GS1_NPC_COMMANDS,
    _GS1_NPC_TAIL_COMMANDS, _GS1_PRE_COMMANDS)
from reborn_protocol.gs1 import ast as gs1_ast
from reborn_protocol.gs1.lexer import tokenize
from reborn_protocol.gs1.parser import Parser
from reborn_protocol.gs1.runtime import UNSET, Context

# ---------------------------------------------------------------------------
# Corpus discovery
# ---------------------------------------------------------------------------
_WORKSPACE = Path(__file__).resolve().parents[3]
_ENV = "REBORN_GS1_CORPUS"
_LIBRARY = "npc-library"
# Hard wall-clock limit per script and per phase; the engine's own statement
# and loop budgets must cut a runaway script off long before this.
_DEADLINE_S = 20
# Frames pumped after each event so preempted slices and sleeps can finish.
_PUMP_FRAMES = 40
_NPC_ID = 7
_KNOWN_COMMANDS = (set(_GS1_PRE_COMMANDS) | set(_GS1_LAYER_COMMANDS)
                   | set(_GS1_NPC_COMMANDS) | set(_GS1_MAIN_COMMANDS)
                   | set(_GS1_NPC_TAIL_COMMANDS))


def _find_corpus():
    override = os.environ.get(_ENV)
    if override:
        return Path(override) if Path(override).is_dir() else None
    third_party = _WORKSPACE / "third-party"
    if not third_party.is_dir():
        return None
    for child in sorted(third_party.iterdir()):
        if (child / _LIBRARY).is_dir():
            return child / _LIBRARY
    return None


def _discover():
    root = _find_corpus()
    if root is None:
        return []
    found = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            if name.endswith(".gs1"):
                found.append(Path(base) / name)
    return found


_ROOT = _find_corpus()
_SCRIPTS = _discover()
_IDS = [str(p.relative_to(_ROOT)) for p in _SCRIPTS]
_PARAMS = _SCRIPTS or [pytest.param(None, marks=pytest.mark.skip(
    reason=f"GS1 corpus not present (no third-party/*/{_LIBRARY}; "
           f"set {_ENV} to override)"))]


def _text(path):
    return path.read_bytes().decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Known findings. Each entry is a script whose result is a real engine (or
# corpus) finding; xfail(strict) so a fix makes the test XPASS and fail loudly.
# ---------------------------------------------------------------------------
_SECTION_SIGN = (
    "the script cites a manual section with U+00A7 inside a // comment; "
    "reborn_protocol/gs1/lexer.py:146 turns every U+00A7 into a newline (the "
    "wire's line separator) before lexing, so the comment tail lexes as code. "
    "Corpus text vs wire convention, not a missing command")
_SECTION_SIGN_FILES = frozenset({
    "talker-signs.gs1", "blocker.gs1", "one-shot-trap.gs1", "shovel.gs1",
    "block-dropper.gs1", "day-night.gs1", "follower.gs1", "spawner-npc.gs1",
})

# Names verified NOT to be engine built-ins: flags a script only reads, which
# the level designer or another quest script sets (nothing in the corpus writes
# them). Anything else the engine declines is a finding, not an allow-list row.
_ALLOWED_UNKNOWN = {
    "village_safe": "player flag read by baddy-reset.gs1 (header: 'Flag read'); "
                    "set by level logic outside the corpus",
    "quest_shrine_needed": "player flag read by flag-stone.gs1 (header: read); "
                           "set by quest content outside the corpus",
    "quest_sage_done": "player flag read by talker-signs.gs1; set by quest "
                       "content outside the corpus",
    "pass_mountain": "player flag read by warp-guarded.gs1 (header: 'Flag "
                     "read ... rename to suit'); set by the level designer",
}

_XFAIL = {}  # (file name, test name) -> reason


def _register_xfails():
    for name in _SECTION_SIGN_FILES:
        _XFAIL[(name, "test_parses")] = _SECTION_SIGN
    # statements dropped by that parse recovery take a function definition
    # with them, so its call is then an undefined command
    for name in _SECTION_SIGN_FILES:
        _XFAIL[(name, "test_lifecycle_events")] = (
            "the engine logs the statements parse recovery dropped "
            "(runtime.py:283) because of the U+00A7 comment finding "
            "(lexer.py:146)")
    for name in ("one-shot-trap.gs1", "day-night.gs1"):
        _XFAIL[(name, "test_no_unknown_names")] = (
            "consequence of the U+00A7 comment finding (lexer.py:146): parse "
            "recovery drops the `function` definition, so its call site is an "
            "undefined command")


    _XFAIL[("pressure-plate.gs1", "test_no_unknown_names")] = (
        "bare `id` (the NPC's own id, read as `npcs[i].id != id`) is declined "
        "by the client host: registry.py:54 NPC_ATTR (from host_shared.py:27 "
        "A_CLASS_NPC_ATTR) has no 'id' entry. The reference variable list documents only "
        "npcs[].id, so the script relies on a bare name the reference lacks")


_register_xfails()


def _params(test):
    if not _SCRIPTS:
        return _PARAMS
    out = []
    for path, ident in zip(_SCRIPTS, _IDS):
        reason = _XFAIL.get((path.name, test))
        marks = [pytest.mark.xfail(strict=True, reason=reason)] if reason else []
        out.append(pytest.param(path, id=ident, marks=marks))
    return out


# ---------------------------------------------------------------------------
# Deadline guard (SIGALRM; the suite runs on the main thread)
# ---------------------------------------------------------------------------
class _Deadline:
    def __init__(self, seconds):
        self.seconds = seconds

    def __enter__(self):
        self._old = None
        if hasattr(signal, "setitimer"):
            try:
                self._old = signal.signal(signal.SIGALRM, self._fire)
            except ValueError:   # not the main thread
                self._old = None
                return self
            signal.setitimer(signal.ITIMER_REAL, self.seconds)
        return self

    def _fire(self, *_):
        raise TimeoutError(f"script exceeded the {self.seconds}s wall clock")

    def __exit__(self, *exc):
        if self._old is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._old)
        return False


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------
def _walk(node):
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk(item)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        yield node
        for f in dataclasses.fields(node):
            yield from _walk(getattr(node, f.name))


_SCOPES = frozenset({"this", "thiso", "local", "temp", "client", "clientr",
                     "server", "serverr", "level", "global"})
_VAR_COMMANDS = frozenset({"set", "unset", "setstring", "setarray",
                           "addstring", "deletestring", "insertstring",
                           "removestring", "replacestring"})


def _bare_name(ref):
    first = ref.parts[0]
    if first.name.lower() in _SCOPES or not first.name:
        return None
    return first.name


def _written_names(program):
    names = set()
    for n in _walk(program.body):
        if isinstance(n, gs1_ast.Assign) and isinstance(n.target, gs1_ast.VarRef):
            names.add(_bare_name(n.target))
        elif isinstance(n, gs1_ast.Command) and n.name in _VAR_COMMANDS and n.args:
            if isinstance(n.args[0], gs1_ast.VarRef):
                names.add(_bare_name(n.args[0]))
    names.discard(None)
    return {n.lower() for n in names}


def _event_names(program):
    """Names a script gates top-level blocks on: `if (created)` etc."""
    names = set()
    for stmt in program.body:
        if isinstance(stmt, gs1_ast.If):
            for m in _walk(stmt.cond):
                if isinstance(m, gs1_ast.VarRef) and _bare_name(m) \
                        and len(m.parts) == 1:
                    names.add(m.parts[0].name.lower())
                    break
    return names


def _parse_all(source):
    parser = Parser(tokenize(source))
    program = parser.parse_program()
    return program, parser.errors


@functools.lru_cache(maxsize=1)
def _corpus_written_and_events():
    written, events = set(), set()
    for path in _SCRIPTS:
        # Analysis of what the corpus defines, not the engine under test: read
        # U+00A7 in a comment as plain text so a lexer finding on one script
        # cannot hide the flags it sets for the others.
        program, _ = _parse_all(_text(path).replace("\xa7", " "))
        written |= _written_names(program)
        events |= _event_names(program)
    return frozenset(written), frozenset(events)


_CLIENTSIDE = re.compile(r"(?m)^\s*//#CLIENTSIDE[^\n]*(?:\n|$)")


def _client_half(source):
    # Same split the client applies to a streamed script
    # (pyreborn/game/callbacks/client_callbacks.py Gs2SourceRouter.route):
    # everything after the marker line, or the whole text without a marker.
    return _CLIENTSIDE.split(source.replace("\xa7", "\n"), maxsplit=1)[-1]


# ---------------------------------------------------------------------------
# One level NPC in a headless client
# ---------------------------------------------------------------------------
def _engine(source):
    client = Client("localhost", 14900)
    client._current_level_name = "corpus.nw"
    client.tiles = [0] * 4096
    client._tiles_level_name = "corpus.nw"
    client.player.chat = "hello"
    client.npcs[_NPC_ID] = {"x": 20.0, "y": 20.0, "image": "-",
                            "script": source, "_level": "corpus.nw"}
    client.npcs[_NPC_ID + 1] = {"x": 24.0, "y": 20.0, "image": "-",
                                "script": "", "_level": "corpus.nw"}
    gs1 = ClientGS1(client)
    gs1.load_script(f"npc_{_NPC_ID}", source, npc_id=_NPC_ID, x=20.0, y=20.0)
    return client, gs1


def _pump(gs1, frames=_PUMP_FRAMES, dt=0.05):
    for _ in range(frames):
        gs1.process_timeouts(dt)
        gs1.process_coroutines(dt)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", _params("test_parses"))
def test_parses(path):
    _, errors = _parse_all(_text(path))
    assert not errors, f"{len(errors)} parser error(s); first: {errors[0]}"


@pytest.mark.parametrize("path", _params("test_halves_split"))
def test_halves_split(path):
    source = _text(path)
    client = _client_half(source)
    squeeze = re.compile(r"[\s\xa7]+")
    marker = source.find("//#CLIENTSIDE")
    if marker < 0:
        assert squeeze.sub("", client) == squeeze.sub("", source)
        return
    # the marker's line is the cut: the client keeps only what follows it
    line_end = source.find("\n", marker)
    after = source[line_end + 1:] if line_end >= 0 else ""
    assert squeeze.sub("", client) == squeeze.sub("", after)
    assert "//#CLIENTSIDE" not in client


@pytest.mark.parametrize("path", _params("test_lifecycle_events"))
def test_lifecycle_events(path, caplog):
    source = _client_half(_text(path))
    client, gs1 = _engine(source)
    entry = gs1._progs[f"npc_{_NPC_ID}"]
    if entry["prog"] is None:
        pytest.fail("client half did not parse at all")
    caplog.set_level(logging.WARNING)
    started = time.monotonic()
    with _Deadline(_DEADLINE_S):
        for event in (["created", "playerenters"] + ["timeout"] * 5
                      + ["playertouchsme", "playerchats"]):
            gs1.trigger_npc_event(_NPC_ID, event)
            _pump(gs1)
    assert time.monotonic() - started < _DEADLINE_S
    bad = [r.getMessage() for r in caplog.records
           if r.name.startswith(("pyreborn.gs1_client", "reborn_protocol.gs1"))
           and r.levelno >= logging.WARNING]
    assert not bad, f"engine reported errors: {bad[:3]}"


class _RecordingHost:
    """Delegates to the engine host and notes every name it declines."""

    def __init__(self, host):
        self._host = host
        self.declined_builtins = set()
        self.declined_functions = set()
        self.commands = set()

    def __getattr__(self, name):
        return getattr(self._host, name)

    def get_builtin(self, name, indices, ctx):
        value = self._host.get_builtin(name, indices, ctx)
        if value is UNSET:
            self.declined_builtins.add(name)
        return value

    def call_function(self, name, args, ctx):
        value = self._host.call_function(name, args, ctx)
        if value is UNSET:
            self.declined_functions.add(name)
        return value

    def call_command(self, name, args, ctx):
        self.commands.add(name)
        return self._host.call_command(name, args, ctx)


def _unknown_names(source):
    client, gs1 = _engine(source)
    program = gs1._progs[f"npc_{_NPC_ID}"]["prog"]
    assert program is not None
    npc = client.npcs[_NPC_ID]
    host = _RecordingHost(gs1._host)
    scopes = {"this": {}, "thiso": {}, "local": {}, "temp": {},
              "client": gs1._shared["client"], "server": gs1._shared["server"],
              "level": gs1._shared["level"], "global": gs1._shared["global"]}
    vs = _ClientScopeVarStore(scopes=scopes, player_flags=gs1._flags)
    ctx = Context(host, vs, this_obj=npc, player=client.player)
    ctx._npc_id = _NPC_ID
    ctx._is_weapon = False
    ctx._prog_key = f"npc_{_NPC_ID}"
    ctx.functions = {n.name: n for n in program.body
                     if isinstance(n, gs1_ast.FuncDef)}
    interp = _RefNamespaceInterpreter(ctx)
    written, events = _corpus_written_and_events()
    script_written = written | _written_names(program)
    events = events | _event_names(program)
    unknown_commands, unknown_functions, unknown_vars = set(), set(), set()

    for node in _walk(program.body):
        if isinstance(node, gs1_ast.Command) and node.name not in _VAR_COMMANDS:
            host.commands.clear()
            try:
                with _Deadline(_DEADLINE_S):
                    interp.exec(gs1_ast.Command(node.name, [
                        gs1_ast.Num(0.0) for _ in node.args]))
            except Exception:
                pass
            # a command that never reaches the host is the interpreter's own
            if node.name in host.commands and node.name not in _KNOWN_COMMANDS:
                unknown_commands.add(node.name)
        elif isinstance(node, gs1_ast.Call) and node.name not in ctx.functions:
            host.declined_functions.clear()
            try:
                with _Deadline(_DEADLINE_S):
                    interp.eval(gs1_ast.Call(node.name, [
                        gs1_ast.Num(0.0) for _ in node.args]))
            except Exception:
                pass
            unknown_functions |= host.declined_functions
        elif isinstance(node, gs1_ast.UserCall) and node.name not in ctx.functions:
            unknown_commands.add(node.name)
        elif isinstance(node, gs1_ast.VarRef):
            name = _bare_name(node)
            if (name is None or name.lower() in script_written
                    or name.lower() in events):
                continue
            host.declined_builtins.clear()
            try:
                with _Deadline(_DEADLINE_S):
                    interp.eval(node)
            except Exception:
                pass
            unknown_vars |= {n for n in host.declined_builtins
                             if n.lower() == name.lower()}
    return unknown_commands, unknown_functions, unknown_vars


@pytest.mark.parametrize("path", _params("test_no_unknown_names"))
def test_no_unknown_names(path):
    cmds, funcs, variables = _unknown_names(_client_half(_text(path)))
    found = {f"command {c}" for c in cmds} | {f"function {f}" for f in funcs} \
        | {f"variable {v}" for v in variables}
    found -= {n for n in found if n.split(" ", 1)[1] in _ALLOWED_UNKNOWN}
    assert not found, f"unknown to the client engine: {sorted(found)}"
