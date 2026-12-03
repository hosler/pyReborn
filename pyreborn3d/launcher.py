"""The 3D client's launcher: a server browser, a direct-connect form and the connection progress, as pure data.

Nothing here touches pygame, GL, glfw, sockets or threads. A :class:`Launcher` takes input as data
(:class:`Key`), answers with effects (:class:`Fetch`, :class:`Connect`, ...) that the app layer carries out, and
describes what to draw as a :class:`View`. The app layer (launcher_app.py) feeds it keys from the keyboard
(:data:`KEYBOARD_BINDINGS`) and the gamepad (:class:`PadNavigator`), runs the list-server request and the
connection on a worker thread, and draws the view (launcher_view.py).

Everything a list server returns is untrusted: :func:`rows_from_servers` cleans names and descriptions with
the rules of :mod:`pyreborn3d.sanitize`, validates host and port, drops rows that do not validate and keeps at
most :data:`MAX_SERVERS`. A game server is only ever connected to after the user picked it: a :class:`Connect`
effect is produced by a select on a row, never by the list arriving.

Screens: the LIST (shader toggle, local row, direct-connect row, recent servers, the 3D servers of the list
server), the direct-connect FORM, the CREDENTIALS entry (only when pyReborn has no saved account), CONNECTING
(four progress steps) and ERROR (readable message, a way back).
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import launcher_prefs
from .launcher_prefs import LauncherPrefs, Recent, resolve_server_shaders
from .sanitize import NAME_MAX, clean_text

MAX_SERVERS = 200
DESCRIPTION_MAX = 120
PLAYERS_MAX = 99999
LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 14950
HOST_MAX = 253
ACCOUNT_MAX = 40
PASSWORD_MAX = 64
CONNECT_TIMEOUT_S = 30.0
SETTLE_S = 4.0                    # ghosts but no control object, quiet this long: the world is as complete as it gets
SHADER_WARNING = "Server shaders compile shader code the server supplies. Leave this off unless you trust the server."

# Input as data ------------------------------------------------------------------------------------------------

UP, DOWN, LEFT, RIGHT = "up", "down", "left", "right"
SELECT, BACK, BACKSPACE, NEXT = "select", "back", "backspace", "next"
SHOW_ALL, REFRESH, CHAR = "show_all", "refresh", "char"

#: glfw key names (without the ``KEY_`` prefix) to launcher keys. Letters arrive as characters instead.
KEYBOARD_BINDINGS: Dict[str, str] = {
    "UP": UP, "DOWN": DOWN, "LEFT": LEFT, "RIGHT": RIGHT, "ENTER": SELECT, "KP_ENTER": SELECT, "ESCAPE": BACK,
    "BACKSPACE": BACKSPACE, "TAB": NEXT, "F2": SHOW_ALL, "F5": REFRESH,
}

#: Gamepad button (glfw standard layout index) to launcher key: D-pad, Cross select, Circle back, Triangle show
#: or hide the servers this client cannot join, Square refresh, right bumper the selected server's shaders choice
#: (a button: one press, one key, never repeated, unlike the D-pad and stick).
TOGGLE_SHADERS = "toggle_shaders"
PAD_BINDINGS: Dict[int, str] = {11: UP, 12: RIGHT, 13: DOWN, 14: LEFT, 0: SELECT, 1: BACK, 3: SHOW_ALL, 2: REFRESH,
                                5: TOGGLE_SHADERS}
PAD_STICK_AXES = (0, 1)           # the left stick
STICK_PRESS = 0.55
STICK_RELEASE = 0.35
REPEAT_FIRST_S = 0.4
REPEAT_EVERY_S = 0.12
LEAVE_HOLD_S = 1.0                # Options held this long leaves a server
LEAVE_BUTTON = 7


@dataclass(frozen=True)
class Key:
    name: str
    text: str = ""


class PadNavigator:
    """Gamepad readings into :class:`Key` values: a button press once, the D-pad and left stick with auto-repeat."""

    def __init__(self) -> None:
        self._held: Dict[str, float] = {}      # direction key -> time of the next repeat
        self._buttons: Tuple[int, ...] = ()

    def reset(self) -> None:
        self._held.clear()
        self._buttons = ()

    def poll(self, state: Any, now: float) -> List[Key]:
        """``state`` is a GamepadState (``axes``, ``buttons``) or None."""
        if state is None:
            self.reset()
            return []
        out: List[Key] = []
        buttons = tuple(state.buttons)
        first = not self._buttons
        direction: set = set()
        for index, name in PAD_BINDINGS.items():
            down = index < len(buttons) and bool(buttons[index])
            was = (not first) and index < len(self._buttons) and bool(self._buttons[index])
            if name in (UP, DOWN, LEFT, RIGHT):
                if down:
                    direction.add(name)
            elif down and not was and not first:
                out.append(Key(name))
        axes = tuple(state.axes)
        ax = axes[PAD_STICK_AXES[0]] if len(axes) > PAD_STICK_AXES[0] else 0.0
        ay = axes[PAD_STICK_AXES[1]] if len(axes) > PAD_STICK_AXES[1] else 0.0
        for name, value, sign in ((LEFT, ax, -1), (RIGHT, ax, 1), (UP, ay, -1), (DOWN, ay, 1)):
            threshold = STICK_RELEASE if name in self._held else STICK_PRESS
            if value * sign >= threshold:
                direction.add(name)
        for name in list(self._held):
            if name not in direction:
                del self._held[name]
        for name in sorted(direction):
            due = self._held.get(name)
            if due is None:
                self._held[name] = now + REPEAT_FIRST_S
                if not first:
                    out.append(Key(name))
            elif now >= due:
                self._held[name] = now + REPEAT_EVERY_S
                out.append(Key(name))
        self._buttons = buttons
        return out


class HoldButton:
    """True once when a button has been held for ``seconds`` (and not again until it is released)."""

    def __init__(self, seconds: float = LEAVE_HOLD_S) -> None:
        self.seconds = seconds
        self.held = 0.0
        self.fired = False

    def update(self, pressed: bool, dt: float) -> bool:
        if not pressed:
            self.held, self.fired = 0.0, False
            return False
        self.held += max(dt, 0.0)
        if self.held >= self.seconds and not self.fired:
            self.fired = True
            return True
        return False

    @property
    def fraction(self) -> float:
        return 0.0 if self.fired else min(self.held / self.seconds, 1.0)


def is_leave_chord(key: int, mods: int, key_l: int, mod_control: int) -> bool:
    """Ctrl+L (glfw key, modifier bits and the two constants): leave the server, back to the launcher."""
    return key == key_l and bool(mods & mod_control)


# Validation and cleaning -------------------------------------------------------------------------------------

_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def valid_host(host: Any) -> bool:
    """A host name or an IP literal, printable ASCII, no scheme, path, port, space or leading dash."""
    if not isinstance(host, str) or not 0 < len(host) <= HOST_MAX or not host.isascii():
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    labels = host[:-1].split(".") if host.endswith(".") else host.split(".")
    return all(_LABEL.match(label) for label in labels)


def valid_port(port: Any) -> bool:
    return isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535


def row_text(value: Any, limit: int) -> str:
    """List-server text for a row: printable (:func:`clean_text`), runs of white space (non-breaking spaces
    included) collapsed and the ends trimmed, so a name of spaces cannot make a row that looks empty."""
    return " ".join(clean_text(value, limit * 2).split())[:limit]


@dataclass(frozen=True)
class ServerRow:
    name: str
    players: int
    host: str
    port: int
    description: str
    is_3d: bool


def rows_from_servers(entries: Any) -> List[ServerRow]:
    """Clean rows from list-server entries (``ServerEntry``-like objects): at most MAX_SERVERS, sorted by player
    count, rows with an invalid host or port dropped."""
    rows: List[ServerRow] = []
    try:
        seq = list(entries)[:MAX_SERVERS * 2]
    except TypeError:
        return rows
    for e in seq:
        try:
            prefix = e.type_prefix if isinstance(e.type_prefix, str) else ""
            host, port = e.ip, e.port
            if not (valid_host(host) and valid_port(port)):
                continue
            players = e.player_count if isinstance(e.player_count, int) and not isinstance(e.player_count, bool) else 0
            rows.append(ServerRow(
                name=row_text(e.name, NAME_MAX) or "(unnamed)", players=max(0, min(players, PLAYERS_MAX)),
                host=host, port=port, description=row_text(e.description, DESCRIPTION_MAX),
                is_3d=prefix == "3 " or clean_text(getattr(e, "display_name", ""), 4).startswith("3 ")))
        except (AttributeError, TypeError):
            continue
        if len(rows) >= MAX_SERVERS:
            break
    rows.sort(key=lambda r: -r.players)
    return rows


# Connection progress ------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Progress:
    """What the app layer knows about a connection under way (plain values, so the rules are testable)."""
    elapsed: float = 0.0
    udp_only: bool = False
    tcp: str = "running"             # running | ok | failed (ignored when udp_only)
    failure: str = ""                # the session's failure text
    link_connected: bool = False
    link_closed: bool = False
    closed_reason: str = ""
    chunks: int = 0
    objects: int = 0
    control: bool = False
    camera: bool = False
    settled_for: float = 0.0         # seconds the object count has stood still
    udp_port: int = 0
    timeout: float = CONNECT_TIMEOUT_S


STEPS = ("Login (TCP)", "Link (UDP)", "World loading", "Control object")
DONE, ACTIVE, TODO, FAILED = "done", "active", "todo", "failed"


def describe_failure(text: str, host: str = "", port: int = 0) -> str:
    """A readable sentence for a session failure text."""
    t = clean_text(text, 200)
    low = t.lower()
    where = "%s:%d" % (host, port) if host else "the server"
    if "tcp connect failed" in low or "refused" in low and "link" not in low:
        return "Could not reach %s. Nothing is listening there, or the address is wrong." % where
    if "in use" in low or "already" in low or "logged in" in low:
        return "The account is already in use on this server. Log out the other session and try again."
    if "version" in low or "upgrade" in low or "protocol" in low and "reject" in low:
        return "The server refused this client's version. %s" % t
    if "password" in low or "invalid" in low or "banned" in low or "wrong" in low:
        return "The server refused the account: %s" % t
    if "no answer" in low or "timed out" in low or "timeout" in low:
        return "%s did not answer the login in time. %s" % (where[:1].upper() + where[1:], t)
    if "link rejected" in low:
        return "The server rejected the link: %s" % t.partition(":")[2].strip()
    return t or "The connection failed for an unknown reason."


def evaluate(progress: Progress, timeout: Optional[float] = None) -> Tuple[List[str], str, str]:
    """(status of each of the four STEPS, verdict, message). The verdict is "wait", "enter" (the world is
    usable: go to the game) or "error" (the message says what happened)."""
    p = progress
    timeout = p.timeout if timeout is None else timeout
    tcp = DONE if p.udp_only else {"ok": DONE, "failed": FAILED}.get(p.tcp, ACTIVE)
    link = DONE if p.link_connected else (ACTIVE if tcp == DONE else TODO)
    world = DONE if p.objects > 0 or p.chunks > 0 else (ACTIVE if link == DONE else TODO)
    control = DONE if (p.control or p.camera) else (ACTIVE if world == DONE else TODO)
    steps = [tcp, link, world, control]
    if tcp == FAILED:
        return steps, "error", "login"
    if p.link_closed:
        steps[next(i for i, s in enumerate(steps) if s != DONE)] = FAILED
        return steps, "error", "closed"
    if p.control or p.camera or (p.objects > 0 and p.settled_for >= SETTLE_S):
        return steps, "enter", ""
    if p.elapsed >= timeout:
        steps[next(i for i, s in enumerate(steps) if s != DONE)] = FAILED
        return steps, "error", "timeout"
    return steps, "wait", ""


# Effects ------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    name: str
    host: str
    port: int
    udp_only: bool = False
    shaders: bool = False


@dataclass(frozen=True)
class Fetch:
    """Ask the list server for its list (account and password given)."""
    account: str
    password: str


@dataclass(frozen=True)
class Connect:
    target: Target
    account: str
    password: str


@dataclass(frozen=True)
class Cancel:
    """Stop the connection under way."""


@dataclass(frozen=True)
class Enter:
    """The world is usable: hand the session to the game loop."""
    target: Target


@dataclass(frozen=True)
class SaveCredentials:
    account: str
    password: str


@dataclass(frozen=True)
class SavePrefs:
    prefs: LauncherPrefs


@dataclass(frozen=True)
class Quit:
    pass


# Views --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ViewRow:
    label: str
    detail: str = ""
    selected: bool = False
    dim: bool = False
    kind: str = "row"                # row | header | hint | ok | bad | active


@dataclass(frozen=True)
class View:
    title: str
    rows: Tuple[ViewRow, ...]
    footer: str
    note: str = ""
    warning: str = ""
    more_above: int = 0
    more_below: int = 0


class Mode:
    LIST, FORM, CREDENTIALS, CONNECTING, ERROR = "list", "form", "credentials", "connecting", "error"


@dataclass
class _Field:
    key: str
    label: str
    value: str = ""
    kind: str = "text"               # text | secret | digits | check | button
    limit: int = 64


def _printable(c: str) -> bool:
    return len(c) == 1 and 32 <= ord(c) < 127


class Launcher:
    def __init__(self, prefs: Optional[LauncherPrefs] = None, account: str = "", password: str = "", *,
                 local_host: str = LOCAL_HOST, local_port: int = LOCAL_PORT, local_udp_only: bool = False,
                 list_server: str = "", fetch_list: bool = True, shaders_cli: Optional[bool] = None) -> None:
        self.prefs = prefs or LauncherPrefs()
        self.account, self.password = account, password
        self.local = (local_host, local_port)
        self.local_udp_only = local_udp_only
        self.list_server = list_server
        self.fetch_list = fetch_list
        self.servers: List[ServerRow] = []
        self.list_status = "not fetched"
        self.show_all = False
        self.shaders_cli = shaders_cli   # --server-shaders / --no-server-shaders: wins over the stored choice
        self.mode = Mode.LIST
        self.index = 0
        self.note = ""
        self.target: Optional[Target] = None
        self.error = ""
        self.steps: List[str] = [TODO] * len(STEPS)
        self.progress_note = ""
        self._pending: Any = None        # what the credentials entry was opened for: Target or "list"
        self._fields: List[_Field] = []
        self._focus = 0
        self._form_origin = Mode.LIST
        self.remember_credentials = False

    # -- starting -----------------------------------------------------------------------------------------------

    @property
    def has_credentials(self) -> bool:
        return bool(self.account)

    def start(self) -> List[Any]:
        """The effects to run when the launcher opens: the list request when an account is known; with none the
        credentials entry opens first (Esc skips the list)."""
        if not self.fetch_list:
            self.list_status = "list server not asked (started without it)"
            return []
        if self.has_credentials:
            return self._begin_fetch()
        self._open_credentials("list")
        return []

    def _begin_fetch(self) -> List[Any]:
        self.list_status = "asking %s ..." % (self.list_server or "the list server")
        return [Fetch(self.account, self.password)]

    def set_servers(self, entries: Any) -> None:
        self.servers = rows_from_servers(entries)
        self._recount()
        self.index = min(self.index, max(len(self._selectable()) - 1, 0))

    def shader_on(self, host: str, port: int) -> bool:
        """Command line, then the stored choice for this address, then off."""
        return resolve_server_shaders(self.shaders_cli, self.prefs, host, port)

    def _address_of(self, kind: str, payload: Any) -> Optional[Tuple[str, int]]:
        if kind == "local":
            return self.local
        if kind == "direct":
            return self.prefs.direct_host, self.prefs.direct_port
        if kind in ("recent", "server"):
            return payload.host, payload.port
        return None

    def _recount(self) -> None:
        hidden = sum(1 for r in self.servers if not r.is_3d)
        shown = len(self.servers) - hidden
        self.list_status = "%d 3D servers" % shown + (
            "; %d other servers %s (F2 or Triangle)" % (hidden, "shown greyed" if self.show_all else "hidden")
            if hidden else "")

    def set_fetch_error(self, text: str) -> None:
        self.list_status = "list server: %s" % (clean_text(text, 100) or "no answer")

    # -- the list -----------------------------------------------------------------------------------------------

    def _shader_tag(self, host: str, port: int) -> str:
        return "  shaders ON" if self.shader_on(host, port) else ""

    def _list_rows(self) -> List[Tuple[str, Any, ViewRow]]:
        """(kind, payload, row) for the list screen, headers and hints included."""
        rows: List[Tuple[str, Any, ViewRow]] = []
        rows.append(("header", None, ViewRow("Quick connect", kind="header")))
        lh, lp = self.local
        rows.append(("local", None, ViewRow("Local", "%s:%d%s%s" % (
            lh, lp, "  UDP only" if self.local_udp_only else "", self._shader_tag(lh, lp)))))
        rows.append(("direct", None, ViewRow("Direct connect...", "%s:%d%s%s" % (
            self.prefs.direct_host, self.prefs.direct_port, "  UDP only" if self.prefs.direct_udp_only else "",
            self._shader_tag(self.prefs.direct_host, self.prefs.direct_port)))))
        if self.prefs.recent:
            rows.append(("header", None, ViewRow("Recent", kind="header")))
            for r in self.prefs.recent:
                rows.append(("recent", r, ViewRow(r.name, "%s:%d%s%s" % (
                    r.host, r.port, "  UDP only" if r.udp_only else "", self._shader_tag(r.host, r.port)))))
        rows.append(("header", None, ViewRow("List server: " + self.list_status, kind="header")))
        listed = [r for r in self.servers if r.is_3d or self.show_all]
        for r in listed:
            detail = "%d player%s   %s:%d%s" % (r.players, "" if r.players == 1 else "s", r.host, r.port,
                                                self._shader_tag(r.host, r.port))
            rows.append(("server", r, ViewRow(r.name, detail, dim=not r.is_3d)))
        if not listed:
            rows.append(("hint", None, ViewRow("no servers listed (R or Square asks again)", kind="hint")))
        return rows

    def _selectable(self) -> List[Tuple[str, Any, ViewRow]]:
        return [row for row in self._list_rows() if row[0] not in ("header", "hint")]

    def _move(self, delta: int, count: int) -> None:
        if count:
            self.index = (self.index + delta) % count

    def handle(self, key: Key) -> List[Any]:
        """One input. Returns the effects to carry out."""
        if self.mode == Mode.LIST:
            return self._handle_list(key)
        if self.mode in (Mode.FORM, Mode.CREDENTIALS):
            return self._handle_form(key)
        if self.mode == Mode.CONNECTING:
            if key.name == BACK:
                self.mode, self.note = Mode.LIST, "connection cancelled"
                return [Cancel()]
            return []
        if key.name in (BACK, SELECT):      # ERROR: back to the list
            self.mode = Mode.LIST
            return []
        return []

    def _handle_list(self, key: Key) -> List[Any]:
        items = self._selectable()
        self.index = min(self.index, max(len(items) - 1, 0))
        name = key.name
        if name == CHAR:                    # letters stand for the function keys on the list
            name = {"h": SHOW_ALL, "r": REFRESH, "s": TOGGLE_SHADERS}.get(key.text.lower(), "")
        if name == UP:
            self._move(-1, len(items))
        elif name == DOWN:
            self._move(1, len(items))
        elif name == SHOW_ALL:
            self.show_all = not self.show_all
            if self.servers:
                self._recount()
                self.index = min(self.index, max(len(self._selectable()) - 1, 0))
        elif name == REFRESH:
            self.note = ""
            return self._begin_fetch() if self.has_credentials else self._open_credentials("list")
        elif name == TOGGLE_SHADERS:
            return self._toggle_shaders(items)
        elif name == BACK:
            return [Quit()]
        elif name == SELECT and items:
            kind, payload, _row = items[self.index]
            if kind == "local":
                lh, lp = self.local
                return self._request(Target("Local %s:%d" % (lh, lp), lh, lp, self.local_udp_only, self.shader_on(lh, lp)))
            elif kind == "direct":
                self._open_direct_form()
            elif kind == "recent":
                return self._request(Target(payload.name, payload.host, payload.port, payload.udp_only,
                                             self.shader_on(payload.host, payload.port)))
            elif kind == "server":
                if not payload.is_3d:
                    self.note = "%s is not a 3D server: this client cannot join it." % payload.name
                    return []
                return self._request(Target(payload.name, payload.host, payload.port, False, self.shader_on(payload.host, payload.port)))
        return []

    def _toggle_shaders(self, items: List[Tuple[str, Any, ViewRow]]) -> List[Any]:
        """Flip the stored server-shaders choice of the selected server (keyed by its address) and save it."""
        addr = self._address_of(items[self.index][0], items[self.index][1]) if items else None
        if addr is None:
            self.note = "Select a server row to change its server shaders."
            return []
        self.prefs.set_shaders(addr[0], addr[1], not self.prefs.shaders_for(*addr))
        if self.shaders_cli is not None:
            self.note = "The command line forces server shaders %s for this run." % ("on" if self.shaders_cli else "off")
        return [SavePrefs(self.prefs)]

    # -- connecting ---------------------------------------------------------------------------------------------

    def _request(self, target: Target) -> List[Any]:
        if not (valid_host(target.host) and valid_port(target.port)):
            self.note = "That address is not valid."
            return []
        if not target.udp_only and not self.has_credentials:
            return self._open_credentials(target)
        self.target = target
        self.mode, self.note, self.steps, self.progress_note = Mode.CONNECTING, "", [TODO] * len(STEPS), ""
        self.steps[0 if not target.udp_only else 1] = ACTIVE
        return [Connect(target, self.account or "guest", self.password)]

    def update_progress(self, progress: Progress) -> List[Any]:
        if self.mode != Mode.CONNECTING or self.target is None:
            return []
        steps, verdict, why = evaluate(progress)
        self.steps = steps
        t = self.target
        if verdict == "wait":
            self.progress_note = "%.0f s" % progress.elapsed
            return []
        if verdict == "enter":
            return [Enter(t)]
        if why == "login":
            self.fail(describe_failure(progress.failure, t.host, t.port))
        elif why == "closed":
            reason = clean_text(progress.closed_reason or progress.failure, 160)
            self.fail(describe_failure(reason, t.host, t.port) if "rejected" in reason.lower() or not reason else
                      "The server closed the link: %s" % reason)
        else:
            if not progress.link_connected:
                self.fail("Link timeout: no answer from UDP port %d on %s after %.0f s. The server may be down, or "
                          "a firewall blocks UDP." % (progress.udp_port or (t.port if t.udp_only else t.port + 1),
                                                      t.host, progress.elapsed))
            else:
                self.fail("The world did not finish loading after %.0f s: no control object arrived." % progress.elapsed)
        return []

    def fail(self, message: str) -> None:
        self.mode, self.error = Mode.ERROR, clean_text(message, 400)

    def joined(self, target: Target) -> List[Any]:
        """The game took over: remember the server. Returns the SavePrefs effect."""
        self.prefs.remember(Recent(target.name, target.host, target.port, target.udp_only))
        return [SavePrefs(self.prefs)]

    def returned(self, note: str = "") -> None:
        """The game ended and the launcher is back on screen."""
        self.mode, self.note = Mode.LIST, note

    # -- forms --------------------------------------------------------------------------------------------------

    def _open_direct_form(self) -> None:
        self._fields = [_Field("host", "Host", self.prefs.direct_host, "text", HOST_MAX),
                        _Field("port", "Port", str(self.prefs.direct_port), "digits", 5),
                        _Field("udp", "UDP only (a server with no TCP side)", "1" if self.prefs.direct_udp_only else "",
                               "check"),
                        _Field("go", "Connect", kind="button")]
        self._focus, self.mode, self.note, self._form_origin = 0, Mode.FORM, "", Mode.LIST

    def _open_credentials(self, pending: Any) -> List[Any]:
        self._pending = pending
        self._fields = [_Field("account", "Account", self.account, "text", ACCOUNT_MAX),
                        _Field("password", "Password", self.password, "secret", PASSWORD_MAX),
                        _Field("remember", "Remember (saved in pyReborn's preferences)",
                               "1" if self.remember_credentials else "", "check"),
                        _Field("go", "Continue", kind="button")]
        self._focus, self.mode, self.note = 0, Mode.CREDENTIALS, ""
        return []

    def _handle_form(self, key: Key) -> List[Any]:
        fields = self._fields
        f = fields[self._focus]
        name = key.name
        if name == BACK:
            self.mode = Mode.LIST
            if self._pending == "list":
                self.list_status = "no account: list server not asked (R asks)"
            self._pending = None
            return []
        if name == UP:
            self._focus = (self._focus - 1) % len(fields)
        elif name in (DOWN, NEXT):
            self._focus = (self._focus + 1) % len(fields)
        elif name == BACKSPACE and f.kind in ("text", "secret", "digits"):
            f.value = f.value[:-1]
        elif name == CHAR and f.kind in ("text", "secret", "digits") and _printable(key.text):
            ok = key.text.isdigit() if f.kind == "digits" else (key.text != " " or f.kind == "secret")
            if ok and len(f.value) < f.limit:
                f.value += key.text
        elif name in (LEFT, RIGHT) and f.kind == "check":
            f.value = "" if f.value else "1"
        elif name == SELECT:
            if f.kind == "check":
                f.value = "" if f.value else "1"
            elif f.kind == "button":
                return self._submit_form()
            else:
                self._focus = (self._focus + 1) % len(fields)
        return []

    def _value(self, key: str) -> str:
        return next(f.value for f in self._fields if f.key == key)

    def _submit_form(self) -> List[Any]:
        if self.mode == Mode.FORM:
            host, port_text, udp = self._value("host").strip(), self._value("port"), bool(self._value("udp"))
            port = int(port_text) if port_text.isdigit() else 0
            if not valid_host(host):
                self.note = "The host is not valid (a name or an IP address)."
                return []
            if not valid_port(port):
                self.note = "The port must be 1 to 65535."
                return []
            self.prefs.direct_host, self.prefs.direct_port, self.prefs.direct_udp_only = host, port, udp
            self.mode = Mode.LIST
            return [SavePrefs(self.prefs)] + self._request(Target("%s:%d" % (host, port), host, port, udp, self.shader_on(host, port)))
        account = self._value("account").strip()
        if not account:
            self.note = "Enter an account name."
            return []
        self.account, self.password = account, self._value("password")
        self.remember_credentials = bool(self._value("remember"))
        effects: List[Any] = [SaveCredentials(self.account, self.password)] if self.remember_credentials else []
        pending, self._pending = self._pending, None
        self.mode = Mode.LIST
        if pending == "list":
            return effects + self._begin_fetch()
        if isinstance(pending, Target):
            return effects + self._request(pending)
        return effects

    # -- what to draw -------------------------------------------------------------------------------------------

    def view(self, max_rows: int = 14, pad: bool = False) -> View:
        sel, back, nav = ("Cross", "Circle", "D-pad") if pad else ("Enter", "Esc", "Up/Down")
        if self.mode == Mode.LIST:
            items = self._list_rows()
            selectable = [i for i, row in enumerate(items) if row[0] not in ("header", "hint")]
            cur = selectable[min(self.index, len(selectable) - 1)] if selectable else -1
            rows = [replace(row, selected=(i == cur)) for i, (_k, _p, row) in enumerate(items)]
            top = max(0, min(cur - max_rows // 2, len(rows) - max_rows)) if len(rows) > max_rows else 0
            shown = rows[top:top + max_rows]
            foot = ("%s move   %s join   %s quit   Triangle show non-3D   Square refresh   R1 shaders" % (nav, sel, back)
                    if pad else "Up/Down move   Enter join   F2/H show non-3D   F5/R refresh   S server shaders   Esc quit")
            addr = self._address_of(*items[selectable[min(self.index, len(selectable) - 1)]][:2]) if selectable else None
            on = addr is not None and self.shader_on(*addr)
            return View("pyreborn3d", tuple(shown), foot, self.note, SHADER_WARNING if on else
                        "Server shaders are off for every server unless you turn them on. "
                        "(S, or R1 on a pad, toggles the selected server; ON compiles server-supplied shader code)",
                        top, max(len(rows) - top - len(shown), 0))
        if self.mode in (Mode.FORM, Mode.CREDENTIALS):
            rows = []
            for i, f in enumerate(self._fields):
                if f.kind == "check":
                    rows.append(ViewRow(f.label, "[x]" if f.value else "[ ]", i == self._focus))
                elif f.kind == "button":
                    rows.append(ViewRow("[ %s ]" % f.label, "", i == self._focus))
                else:
                    shown_value = "*" * len(f.value) if f.kind == "secret" else f.value
                    rows.append(ViewRow(f.label, shown_value + ("_" if i == self._focus else ""), i == self._focus))
            title = "Direct connect" if self.mode == Mode.FORM else "Account for the list server and the game"
            foot = "%s/Tab next field   type to edit   Backspace   %s select   %s back" % (nav, sel, back)
            return View(title, tuple(rows), foot, self.note)
        if self.mode == Mode.CONNECTING:
            t = self.target
            rows = []
            for label, st in zip(STEPS, self.steps):
                if t is not None and t.udp_only and label.startswith("Login"):
                    rows.append(ViewRow(label, "not used (UDP only)", dim=True, kind=DONE))
                    continue
                rows.append(ViewRow(label, {DONE: "done", ACTIVE: "...", TODO: "", FAILED: "failed"}[st],
                                    kind={DONE: "ok", ACTIVE: "active", TODO: "row", FAILED: "bad"}[st]))
            return View("Connecting to %s" % (t.name if t else ""), tuple(rows), "%s cancel" % back, self.progress_note)
        return View("Could not join", (ViewRow(self.error, kind="bad"),), "%s or %s back to the list" % (sel, back), "")


def configured(account: str = "", password: str = "", prefs: Optional[LauncherPrefs] = None, **kwargs: Any) -> Launcher:
    """A launcher over ``prefs`` (default: loaded from the user's file)."""
    return Launcher(prefs if prefs is not None else launcher_prefs.load(), account, password, **kwargs)
