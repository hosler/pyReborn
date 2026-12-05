"""The 3D client app: ``python -m pyreborn3d`` opens the launcher (a server browser, see launcher.py), and
``python -m pyreborn3d --host H --port P [--udp-only] [--account A]`` joins that server directly.

Launcher: arrows or D-pad/left stick move, Enter or Cross joins, Esc or Circle goes back, F2/H or Triangle shows
the servers that are not 3D (greyed, they cannot be joined), F5/R or Square asks the list server again, S or
Left/Right on the first row toggles server shaders for the next connection (off by default). In a game, Ctrl+L
or Options held for a second leaves it and returns to the launcher without restarting the process.

A window (glfw, moderngl) showing the world the session receives, and a way to play in it.

Keys: W/S/A/D move (relative to the camera heading), mouse (click to capture, Esc releases; Esc again closes
when no server scripts are loaded, else Esc belongs to the scripts and Ctrl+Q or the close button quits)
or Q/E and the arrow keys orbit the camera around the character in third person and turn the character in first
person (look in the free camera), the scroll wheel or [ and ] zoom the third-person camera, Space jumps (flies up
in the free camera), Left Ctrl goes down (free camera), Left Shift runs (boosts the free camera), Tab cycles
third person / free camera / first person, Enter opens the chat line (Enter sends, Esc cancels), F1 shows or hides
the HUD and the labels, F3 labels every object (by default only players and objects with display text), [ and ] halve and double the free-flight speed in the free camera. With no control object
the free camera starts at the selected Camera ghost (else the first, else back from the centroid of the
objects). With a Camera as the control object the camera IS the control object and flies. When the link closes
the HUD says why and the window stays open, still responsive, until it is closed.

``--demo walk|orbit|chat`` drives the same controls from a script for ``--demo-seconds``; offscreen it saves a PNG
every ``--screenshot-every`` frames into ``--screenshot-dir`` and exits when the demo ends. ``--demo script-walk``
holds "up" (then "up" and "right") through the server scripts' input path once they drive the control object.

Server scripts (the weapons a 3D server sends) run unless ``--no-scripts``: see :mod:`pyreborn3d.scripts.runtime3d`.
While they drive the control object the built-in controller stands down, the view is their camera, and as
conveniences of this client W/A/S/D also count as the arrow keys and a gamepad is translated
(:func:`pyreborn3d.controls.script_input`): left stick = arrow keys (a partial tilt also holds Shift, slow walk),
right stick = a right-button drag, Triangle = F8 (once per press), L2/R2 = Page Down/Page Up. A chat entry or a focused GUI text
field takes all of it. Script GUI and image layers draw as one overlay above the scene. ``--server-shaders``
(off unless the user allowed that server; ``--no-server-shaders`` forces off) draws objects with the shaders scripts assign (render/server_shaders.py).

``--grass-layout natural|reference`` (default natural): replicator grass is placed by the library exactly as the
reference client documents it, on a regular grid per cell, with its dead spot (no cover while the control object has
|x| < 8 and |y| < 8 m, library replicate.py centre_cell); ``natural`` moves each piece by a small deterministic offset when it is drawn so
the rows do not show, and grows cover at the origin too (a deliberate visual departure, see :mod:`pyreborn3d.cover`),
``reference`` draws the exact grid and keeps the dead spot.

``--screenshot PATH --frames N [--camera x,y,z,yaw,pitch]`` renders offscreen (EGL, no
window), saves a PNG after N frames and exits non-zero if neither a control object nor any ghost arrived
(a server that selects no control object is settled after ``--settle`` seconds and its ghosts are drawn).
Shapes and textures come from the session's download cache for the host and port, or ``--assets DIR``.
Angles of ``--camera`` are degrees: yaw 0 looks north (+y), positive turns east; positive pitch
looks up.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .controls import InputState, script_input
from .terrain_cache import terrain_cache_dir
from .demo import DEMOS, DemoScript, DemoStats
from .gamepad import PAD_HINTS, GamepadMapper, GamepadSelector, merge_into
from .launcher import LEAVE_BUTTON, HoldButton, is_leave_chord
from .play import Frame, Play
from .sanitize import clean_text
from .session import Session3D

MOUSE_SENSITIVITY = 0.0025  # radians per pixel
TITLE = "pyreborn3d"
HUD_REFRESH_S = 0.25
FRAME_TARGET_S = 1.0 / 60.0
AUTO_VIEW_REFRESH_S = 0.5
ASSET_WAIT_S = 12.0        # screenshot: how long to wait for the session's file requests
TEXTURE_SETTLE_S = 3.5      # screenshot: keep rendering this long after the last request or load (a file that
                           # arrives is found by the store's next listing and retry, up to ~3 s)
WAIT_ASSETS_CAP_S = 60.0     # screenshot --wait-assets: the longest wait
SETTLE_QUIET_S = 1.0         # ... and how long everything must stay unchanged
MAX_EXTRA_FRAMES = 600     # screenshot: frames added while the store still has files to load
SCRIPT_NEAR_MAX = 0.05     # a script camera's near plane at most (the hosted scripts' character is 0.35 tall)
LAYER_IMAGE_CACHE = 64


class FrameGuard:
    """Runs one draw step; an exception is logged once per distinct message and the frame goes on."""

    def __init__(self, log: Callable[[str], None] = lambda t: print(t, flush=True)) -> None:
        self._log = log
        self._seen: set = set()

    def run(self, what: str, fn: Callable, *args) -> bool:
        return self._guarded(what, fn, args)[0]

    def call(self, what: str, fn: Callable, args: tuple, default):
        """Like :meth:`run` for a step with a result: ``default`` comes back when the step raised."""
        ok, value = self._guarded(what, fn, args)
        return value if ok else default

    def _guarded(self, what: str, fn: Callable, args: tuple):
        try:
            return True, fn(*args)
        except Exception as exc:
            key = (what, type(exc).__name__, str(exc)[:80])
            if key not in self._seen and len(self._seen) < 50:
                self._seen.add(key)
                self._log("%s failed (frame skipped): %s: %s" % (what, type(exc).__name__, clean_text(exc, 200)))
            return False, None


class AutoView:
    """Places the free camera for a session with no control object, and fits its speed and clip planes.

    Placement repeats (twice a second) until the user moves the camera or a control object arrives,
    so a Camera selection that lands after the first ghosts still wins.
    """

    def __init__(self, place: bool) -> None:
        self.place = place
        self.touched = False
        self._at = -1e9

    def update(self, session: Session3D, camera, now: float) -> None:
        if now - self._at < AUTO_VIEW_REFRESH_S:
            return
        self._at = now
        from .render import space
        world = session.world
        _centre, radius = space.scene_extent(world)
        camera.fit_scene(radius, terrain=world.terrain.chunk_count > 0)
        free_view = world.own_position is None or world.control_class == "Camera"   # a Camera control object IS the eye
        if self.place and not self.touched and free_view and world.objects:
            camera.position, camera.yaw, camera.pitch = space.initial_view(world)
            camera.mode = space.MODE_FREE


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pyreborn3d", description=__doc__.splitlines()[0])
    p.add_argument("--host", default=None, help="server host; with --port skips the launcher (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=None,
                   help="TCP port; with --udp-only the UDP port. Without --host and --port the launcher opens")
    p.add_argument("--udp-only", action="store_true", help="link to host:port by UDP only (no TCP login)")
    p.add_argument("--account", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--saved-credentials", action="store_true",
                   help="take account and password from the saved pyReborn prefs")
    p.add_argument("--size", default="1280x720", help="window or screenshot size, WxH")
    p.add_argument("--seconds", type=float, default=0.0, help="windowed: exit after this long (0 = until closed)")
    p.add_argument("--screenshot", metavar="PATH", help="render offscreen, save a PNG, exit")
    p.add_argument("--frames", type=int, default=30, help="screenshot: frames to render after the control object")
    p.add_argument("--camera", metavar="x,y,z,yaw,pitch", help="start (and, offscreen, stay) at a free camera")
    p.add_argument("--timeout", type=float, default=30.0, help="how long to wait for the control object")
    p.add_argument("--no-hud", action="store_true", help="no HUD and no object labels")
    p.add_argument("--show-names", action="store_true",
                   help="a label over every object (the window's F3 key); by default only players and display text")
    p.add_argument("--no-terrain-cache", action="store_true", help="ask for every terrain chunk; keep no cache")
    p.add_argument("--assets", metavar="DIR", help="directory to load shapes and textures from "
                   "(default: the session's download cache for this host and port)")
    p.add_argument("--no-gamepad", action="store_true", help="ignore game controllers")
    p.add_argument("--gamepad-invert-y", action="store_true", help="controller: right stick up looks down")
    p.add_argument("--demo", choices=DEMOS, help="drive the controls from a script (see the module help)")
    p.add_argument("--demo-seconds", type=float, default=8.0, help="how long the demo runs")
    p.add_argument("--screenshot-every", type=int, default=0, metavar="N",
                   help="offscreen demo: save a PNG every N frames into --screenshot-dir")
    p.add_argument("--screenshot-dir", metavar="DIR", help="where --screenshot-every writes (must exist)")
    p.add_argument("--no-scripts", action="store_true", help="do not run the scripts the server sends")
    p.add_argument("--collision", choices=("auto", "on", "off"), default="auto",
                   help="predict walls: auto (like the 5.12 client, none, until the server refuses a step), on, off")
    shaders = p.add_mutually_exclusive_group()
    shaders.add_argument("--server-shaders", dest="server_shaders", action="store_true", default=None,
                         help="draw objects with the GLSL shaders server scripts assign (translated and validated "
                              "first, then compiled by your GPU driver) for this run; without either flag the "
                              "launcher's stored per-server choice applies (Ctrl+F4 in a game, or S in the launcher), "
                              "and the default is off")
    shaders.add_argument("--no-server-shaders", dest="server_shaders", action="store_false",
                         help="never run server shaders in this run, whatever is stored for the server")
    p.add_argument("--grass-layout", choices=("natural", "reference"), default="natural",
                   help="replicator grass: natural (default) moves each piece a little when drawn so the "
                        "reference's regular rows do not show, and grows cover at the world origin too; "
                        "reference draws the documented grid exactly and keeps the reference's dead spot "
                        "(no cover while |x| < 8 and |y| < 8 m around the origin)")
    p.add_argument("--no-listserver", action="store_true", help="launcher: do not ask the list server at start")
    p.add_argument("--local-port", type=int, default=None, help="launcher: the Local row's port (default 14950)")
    p.add_argument("--launcher-steps", metavar="STEPS", help="offscreen: script the launcher (see launcher_app.py)")
    p.add_argument("--launcher-prefs-file", metavar="PATH", help="launcher: use this file for recent servers")
    p.add_argument("--wait-assets", type=float, nargs="?", const=WAIT_ASSETS_CAP_S, default=0.0, metavar="SECONDS",
                   help="screenshot: keep rendering until every shape and picture the scene names has loaded or "
                        "failed and nothing changed for a second, at most SECONDS (default %g) after the "
                        "control object; replaces a guessed --frames" % WAIT_ASSETS_CAP_S)
    p.add_argument("--settle", type=float, default=4.0,
                   help="screenshot: with ghosts but no control object, wait this long after the last new ghost")
    return p


def server_shaders_enabled(args: argparse.Namespace) -> bool:
    """Command line, then the stored choice for the address connected to (``args.host``/``args.port``, never a
    name the server sent), then off."""
    from . import launcher_prefs
    cli = getattr(args, "server_shaders", None)
    if cli is not None:
        return bool(cli)
    if getattr(args, "shaders_choice", None) is not None:      # the launcher's answer (its file write may have failed)
        return bool(args.shaders_choice)
    return launcher_prefs.resolve_server_shaders(
        None, launcher_prefs.load(getattr(args, "launcher_prefs_file", None)), args.host or "127.0.0.1",
        args.port)


SHADER_KEY = "Ctrl+F4"
SHADER_HINT_S = 10.0
SHADER_CONFIRM_S = 5.0


class ShaderHint:
    """Tells the user once per session that the server sent shaders the client did not run (server shaders off):
    a line on stderr, and a HUD line for SHADER_HINT_S seconds. ``update`` is called each frame.

    It also owns the two-press approval: :meth:`press` (the Ctrl+F4 chord) does nothing until the hint has fired,
    the first press shows a client-drawn prompt naming the dialled address for SHADER_CONFIRM_S seconds, and only a
    second press inside that window returns True."""

    def __init__(self, host: str, port: int, forced_off: bool = False, err=None) -> None:
        self.host, self.port, self.forced_off = clean_text(host, 80), port, forced_off
        self._err = err
        self._shown_at: Optional[float] = None
        self._asked_at: Optional[float] = None

    @property
    def armed(self) -> bool:
        """A shader was really skipped in this session."""
        return self._shown_at is not None

    def _say(self, text: str) -> None:
        print(text, file=self._err or sys.stderr, flush=True)

    def update(self, skipped: int, now: float) -> List[str]:
        """The hint's HUD lines (stderr is printed here, whatever the HUD settings)."""
        if self._shown_at is None:
            if skipped <= 0:
                return []
            self._shown_at = now
            how = ("start without --no-server-shaders" if self.forced_off else
                   "press %s twice to allow them for this server (remembered), start with --server-shaders for one "
                   "run, or switch it on in the launcher with S" % SHADER_KEY)
            self._say("pyreborn3d: %s:%d sends shaders (they drive the character's poses) and server shaders are "
                      "off, so the character keeps its default pose; %s" % (self.host, self.port, how))
        if now - self._shown_at >= SHADER_HINT_S:
            return []
        return ["server sends shaders, they are off: " + (
            "--no-server-shaders is set" if self.forced_off else "%s twice turns them on for this server" % SHADER_KEY)]

    def press(self, now: float) -> bool:
        """The approval chord was pressed (and is allowed: no flag, no chat, no text field, shaders off). True
        when this press confirms."""
        if not self.armed or self.forced_off:
            return False
        if self._asked_at is not None and now - self._asked_at <= SHADER_CONFIRM_S:
            self._asked_at = None
            return True
        self._asked_at = now
        self._say("pyreborn3d: allow server shaders from %s:%d? press %s again within %d s to confirm" % (
            self.host, self.port, SHADER_KEY, SHADER_CONFIRM_S))
        return False

    def prompt(self, now: float) -> List[str]:
        """The client-drawn confirmation line while it is open (drawn after the script GUI)."""
        if self._asked_at is None or now - self._asked_at > SHADER_CONFIRM_S:
            return []
        return ["Allow shaders from %s:%d? %s again to confirm" % (self.host, self.port, SHADER_KEY)]


class ApprovalChord:
    """Ctrl+F4 as the window loop sees it. ``key`` says whether the event is part of the chord (swallow it: no
    held-key tracking, no script input, no GUI) and whether it confirmed the approval.

    One rule keeps press and release paired: an F4 press decides what the whole press is. Pressed with Ctrl it is
    the chord, and every repeat and the release are swallowed whatever Ctrl does afterwards; pressed plain it is
    delivered whole (repeats and release too, even if Ctrl went down in between) and never counts as the chord.
    The chord is inert (swallowed, never approving) with a flag set, chat or a GUI text field focused."""

    def __init__(self, hint: ShaderHint, flag_set: bool) -> None:
        self.hint, self.flag_set = hint, flag_set
        self._mode: Optional[str] = None     # "chord" or "plain" while an F4 press is down

    def key(self, is_f4: bool, ctrl: bool, action: int, press: int, release: int, text_focus: bool,
            now: float) -> Tuple[bool, bool]:
        if not is_f4:
            return False, False
        if action == press:
            self._mode = "chord" if ctrl else "plain"
        elif self._mode is None:             # a repeat or release with no press seen: Ctrl decides
            self._mode = "chord" if ctrl and action != release else "plain"
        mode = self._mode
        if action == release:
            self._mode = None
        if mode != "chord":
            return False, False
        if action != press or text_focus or self.flag_set:
            return True, False
        return True, self.hint.press(now)


def route_key_event(chord: ApprovalChord, held: set, key: int, action: int, mods: int, glfw: Any,
                    blocked: bool, now: float) -> Tuple[bool, bool]:
    """The head of the window's key handler: the approval chord, then the held-key set the scripts poll.
    Returns (swallowed, confirmed). A swallowed event never reaches ``held``, the scripts or the GUI; a swallowed
    release also clears the key from ``held``."""
    swallow, confirmed = chord.key(key == glfw.KEY_F4, bool(mods & glfw.MOD_CONTROL), action, glfw.PRESS,
                                   glfw.RELEASE, blocked, now)
    if swallow:
        if action == glfw.RELEASE:
            held.discard(key)
        return True, confirmed
    if action == glfw.RELEASE:
        held.discard(key)
    elif len(held) < 64:
        held.add(key)
    return False, False


def allow_server_shaders(renderer, args: argparse.Namespace) -> None:
    """The user confirmed the shaders chord: allow this server (the address connected to) from now on, and now."""
    from . import launcher_prefs
    host = args.host or "127.0.0.1"
    stored = launcher_prefs.store_shaders(host, args.port, True, getattr(args, "launcher_prefs_file", None))
    renderer.enable_server_shaders()
    print("server shaders on for %s:%d%s" % (host, args.port, "" if stored else " (could not store the choice)"),
          flush=True)


def make_asset_store(args: argparse.Namespace):
    """The store the renderer reads shapes and textures from: ``--assets`` or the download cache."""
    from pathlib import Path
    from pyreborn.asset_paths import server_cache_dir
    from .content.assets import AssetStore
    return AssetStore(Path(args.assets) if args.assets else server_cache_dir(args.host, args.port))


def attach_textures(renderer, session: Session3D) -> None:
    """Texture names a loaded shape holds go to the session as file requests; refusals stay refused; a file the
    session stores is looked for by the asset store at once (not after its retry pause)."""
    renderer.gpu.texture_sink = session.want_textures
    renderer.gpu.refused_textures = session.textures_refused
    if renderer.gpu.store is not None:
        session.file_listener = renderer.gpu.store.file_arrived


def attach_obstacles(renderer, play: Play) -> None:
    """The walker collides with the shapes the renderer draws: an obstacle's shape is asked for through the
    renderer's asset store (the same request a drawn object makes) and its bounds are used once it is there."""
    gpu = renderer.gpu
    obstacles = play.obstacles

    def want(key: str) -> None:
        shape = gpu.shape(key)
        if shape is not None:
            obstacles.add_bounds(key, shape.bounds)
    obstacles.want = want


class SettleWatch:
    """True once nothing has changed for ``quiet`` seconds: no pending asset work and the same number of ghosts.
    Any pending work or a changed ghost count restarts the window; the first look is never settled."""

    def __init__(self, quiet: float = 1.0) -> None:
        self.quiet = quiet
        self._since: Optional[float] = None
        self._ghosts = -1

    def update(self, now: float, ghosts: int, pending: int) -> bool:
        if self._since is None or ghosts != self._ghosts or pending > 0:
            self._since, self._ghosts = now, ghosts
            return False
        return now - self._since >= self.quiet


def parse_size(text: str) -> Tuple[int, int]:
    w, h = text.lower().split("x")
    return int(w), int(h)


def _num_or_zero(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v if v == v and abs(v) != float("inf") else 0.0


#: The one-line key hint under the HUD, per camera mode.
KEY_HINTS = {
    "script": "arrows/WASD walk   Shift slow   right-drag orbit   F8 walk/free camera   PgUp/PgDn up/down   "
              "Enter: chat   F1: hide   F3: names",
    "third": "WASD move   mouse/Q/E/arrows orbit   wheel or [ ] zoom   Tab: camera   Enter: chat   F1: hide   F3: names",
    "first": "WASD move   mouse/Q/E turn   Tab: camera   Enter: chat   F1: hide   F3: names",
    "free": "WASD fly   mouse/Q/E look   Space/Ctrl up/down   [ ] speed   Tab: camera   Enter: chat   F1: hide   F3: names",
}


SCRIPT_PAD_HINT = "left stick walk (tilt less: slow)   right stick orbit   Triangle walk/free camera   L2/R2 down/up"


QUIT_HINT = "Ctrl+Q: quit"


def esc_action(scripts: bool, captured: bool) -> str:
    """What Esc does: "release" the captured mouse, "quit", or "none". With scripts loaded Esc belongs to them
    (the hosted server's free camera uses it) and never closes the client by itself."""
    if captured:
        return "release"
    return "none" if scripts else "quit"


def is_quit_chord(key: int, mods: int, key_q: int, mod_control: int) -> bool:
    """Ctrl+Q (glfw key, modifier bits and the two constants)."""
    return key == key_q and bool(mods & mod_control)


def apply_polled_keys(inp: InputState, held: Callable[..., bool], text_focus: bool) -> None:
    """The polled movement keys into the input state: ``held(*names)`` says whether any glfw key named
    (``"W"``, ``"LEFT_SHIFT"``) is down. While a text entry (the chat line or a script GUI field) has the
    keyboard every axis and the jump and run flags are zero, so typing never walks the character."""
    if text_focus:
        inp.set_move(forward=0.0, strafe=0.0, turn=0.0, look_keys=0.0, vertical=0.0)
        inp.jump = inp.run = False
        return

    def axis(pos: Tuple[str, ...], neg: Tuple[str, ...]) -> float:
        return (1.0 if held(*pos) else 0.0) - (1.0 if held(*neg) else 0.0)

    inp.set_move(forward=axis(("W",), ("S",)), strafe=axis(("D",), ("A",)),
                 turn=axis(("E", "RIGHT"), ("Q", "LEFT")), look_keys=axis(("UP",), ("DOWN",)),
                 vertical=axis(("SPACE",), ("LEFT_CONTROL",)))
    inp.jump = held("SPACE")
    inp.run = held("LEFT_SHIFT")


def script_status(session: Session3D, frame: Optional[Frame] = None) -> str:
    """The HUD's script line: how many scripts are loaded and whether they drive the control object."""
    if session.scripts is None:
        return "scripts off" + (" (%s)" % session.scripts_error if session.scripts_error else "")
    drives = frame is not None and frame.scripted
    return "scripts %d loaded   %s" % (session.scripts_loaded,
                                       "scripts drive control" if drives else "scripts not driving")


def hud_lines(session: Session3D, camera, fps: float, frame: Optional[Frame] = None, pad_name: str = "",
              source: str = "kb", renderer=None) -> List[str]:
    w = session.world
    pos = w.own_position
    state = session.link_state.value if session.link_state is not None else "-"
    head = ["link %s   login step %d   fps %.0f" % (state, w.login_step, fps)]
    if session.finished:
        why = clean_text(session.closed_reason, 120) or "no reason given"
        head.insert(0, "LINK CLOSED: %s (close the window to exit)" % why)
    mode = frame.mode if frame is not None and frame.controlled else "free (no control object)"
    hints = dict(PAD_HINTS, script=SCRIPT_PAD_HINT) if pad_name and source == "pad" else KEY_HINTS
    lines = ["chunks %d/256   objects %d" % (w.terrain.chunk_count, len(w.objects)),
             ("own %.2f, %.2f, %.2f" % pos) if pos else "own -",
             "camera %s" % mode, script_status(session, frame)]
    if renderer is not None and session.scripts is not None:
        lines.append(renderer.shader_status)
    if w.cover.replicators:
        lines.append(w.cover.hud_line())
    if pad_name:
        lines.append("controller: %s" % pad_name)
    hint = hints.get(mode, hints["free"])
    return head + lines + [hint + "   " + QUIT_HINT if session.scripts is not None else hint]


def _make_camera(args: argparse.Namespace):
    from .render import space
    cam = space.Camera()
    cam.mode = space.MODE_FREE
    if args.camera:
        cam.position, cam.yaw, cam.pitch = space.parse_camera_spec(args.camera)
    return cam


def drive_free_camera(camera, inp: InputState, dt: float) -> bool:
    """The legacy free camera (no control object): look and fly from the input state. True when it moved."""
    d = inp.drive()                      # zero while a chat entry is open, like the controller's path
    camera.look(d.d_yaw + d.turn * 2.0 * dt, d.d_pitch + d.look_keys * 2.0 * dt)
    step = camera.speed * camera.speed_scale * dt * (4.0 if d.run else 1.0)
    fwd, side, vert = d.forward * step, d.strafe * step, d.vertical * step
    if fwd or side or vert:
        camera.move_free(fwd, side, vert)
        return True
    return False


def apply_frame(camera, frame: Frame, fixed: bool) -> None:
    """Put the camera where the play frame says (a ``--camera`` placement without a demo stays put). While
    scripts drive, their committed pose is the view, exactly (space.apply_script_pose is the one conversion);
    before they commit one the camera stays where it was."""
    if fixed or not frame.controlled:
        return
    if frame.scripted:
        if frame.script_pose is not None:
            from .render import space
            position, pitch, roll, yaw = frame.script_pose
            space.apply_script_pose(camera, position, pitch, roll, yaw)
        return
    camera.mode = "free"
    camera.roll = 0.0
    camera.position, camera.yaw, camera.pitch = frame.eye, frame.yaw, frame.pitch


def fit_script_camera(session: Session3D, camera) -> None:
    """Clip planes for a script camera: fitted to the scene, the near plane close enough for a small character."""
    from .render import space
    world = session.world
    _centre, radius = space.scene_extent(world)
    camera.fit_scene(radius, terrain=world.terrain.chunk_count > 0)
    camera.near = min(camera.near, SCRIPT_NEAR_MAX)


def step_scripts(guard: "FrameGuard", session: Session3D, play: Play, now: float, dt: float, keys,
                 offset, size: Tuple[int, int], *, pad=None, cursor=(0.0, 0.0), buttons=(False, False, False),
                 text_focus: bool = False, invert_y: bool = False):
    """One frame of the script runtime under the frame guard. ``keys`` are the held VK codes (keyboard or
    demo). Returns (StepOutput or None, the new pad drag offset)."""
    if session.scripts is None:
        return None, offset
    from .scripts.input3d import InputSnapshot
    sk = script_input(keys, getattr(pad, "axes", None), getattr(pad, "buttons", None), dt, offset,
                      drives=play.script_driving, suppressed=text_focus, invert_y=invert_y,
                      edges=play.script_edges)
    snap = InputSnapshot(keys=sk.keys, mouse_x=cursor[0] + sk.offset[0], mouse_y=cursor[1] + sk.offset[1],
                         left=bool(buttons[0]) and not text_focus, middle=bool(buttons[1]) and not text_focus,
                         right=(bool(buttons[2]) or sk.right) and not text_focus, text_focus=text_focus,
                         window_width=int(size[0]), window_height=int(size[1]))
    out = guard.call("scripts", session.step_scripts, (now, dt, snap), None)
    if out is not None and getattr(out, "ran_pass", False):
        play.script_edges.consumed()          # a toggle button's press has now reached a script pass
    return out, sk.offset


def script_summary(session: Session3D) -> str:
    """One log line: script state, the objects scripts moved, the camera pose, the uplink."""
    rt = session.scripts
    if rt is None:
        return "scripts off"
    out = session.script_out
    parts = ["scripts %d loaded, %d passes" % (session.scripts_loaded, rt.passes),
             "drives %s" % (bool(out.drives_control) if out is not None else False)]
    cam = out.camera if out is not None else None
    if cam is not None:
        parts.append("camera (%.3f, %.3f, %.3f) pitch %.3f yaw %.3f mode %r" % (
            cam.position[0], cam.position[1], cam.position[2], cam.pitch, cam.yaw, cam.mode))
    world = session.world
    moved = [(i, ov) for i, ov in sorted(rt.overrides.objects.items()) if ov.position is not None]
    for index, ov in moved[:4]:
        obj = world.objects.get(index)
        parts.append("%s at (%.3f, %.3f, %.3f)" % (getattr(obj, "name", "") or index, *ov.position))
    parts.append("uplink %d lines (%d state, %d undelivered), control sends %d" % (
        session.uplink_lines, session.state_lines, session.uplink_undelivered, session.control_sends))
    return "; ".join(parts)


def script_overlay_visible(rt) -> Tuple[Any, bool, bool]:
    """(gui manager or None, a GUI root is visible, any layer table holds a record)."""
    gui = getattr(rt.gs2, "gui", None)
    roots = getattr(gui, "roots", None) or []
    gui_visible = any(getattr(r, "visible", False) for r in roots)
    layers = any(bool(t) for t in rt.gs1.weapon_imgs.values())
    return gui, gui_visible, layers


class LayerImages:
    """Images for script layers: from the download cache directory, asked for through the session once."""

    def __init__(self, session: Session3D, directory) -> None:
        self.session = session
        self.directory = directory
        self._cache: Dict[str, Any] = {}

    def __call__(self, name: str):
        from .sanitize import usable_asset_name
        if name in self._cache:
            return self._cache[name]
        image = None
        if usable_asset_name(name) and self.directory is not None:
            import pygame
            for candidate in (name, name.lower()):
                path = os.path.join(str(self.directory), candidate)
                if os.path.isfile(path):
                    try:
                        image = pygame.image.load(path)
                    except Exception:
                        image = None
                    break
            if image is None:
                self.session.want_asset(name)
        if len(self._cache) >= LAYER_IMAGE_CACHE:
            self._cache.pop(next(iter(self._cache)))
        if image is not None:
            self._cache[name] = image
        return image


def scene_view(frame: Frame, labels_visible: bool = True, show_all_names: bool = False):
    from .render.renderer import SceneView
    return SceneView(poses=frame.poses, hide_index=frame.own_index if not frame.avatar_visible else -1,
                     own_index=frame.own_index, box_unit=frame.box_unit, chat_lines=frame.chat_lines,
                     entry_line=frame.entry_line, labels_visible=labels_visible, show_all_names=show_all_names)


def save_png(target, size: Tuple[int, int], path: str) -> None:
    import pygame
    pygame.image.save(pygame.image.frombytes(target.read_rgb(), size, "RGB", True), path)


def standalone_context():
    import moderngl
    ctx = moderngl.create_standalone_context(backend="egl", require=330)
    print("GL renderer: %s | %s" % (ctx.info["GL_RENDERER"], ctx.info["GL_VERSION"]), flush=True)
    return ctx


def run_offscreen(args: argparse.Namespace, session: Session3D) -> int:
    return offscreen_play(args, session, standalone_context())


def offscreen_play(args: argparse.Namespace, session: Session3D, ctx: Any) -> int:
    """The offscreen game run on an existing context; the renderer, target and asset worker are released at the end."""
    from .render.gpu_assets import unresolved_assets
    from .render.renderer import OffscreenTarget, Renderer

    size = parse_size(args.size)
    store = make_asset_store(args)
    renderer = target = None
    try:
        renderer = Renderer(ctx, store, server_shaders=server_shaders_enabled(args))
        attach_textures(renderer, session)
        shader_hint = ShaderHint(args.host or "127.0.0.1", args.port, forced_off=getattr(args, "server_shaders", None) is False)
        target = OffscreenTarget(ctx, size)
        camera = _make_camera(args)
        guard, auto = FrameGuard(), AutoView(place=not args.camera)
        t0 = time.monotonic()
        last_n, last_change = 0, t0
        while time.monotonic() - t0 < args.timeout and not session.control_seen and not session.finished:
            session.step()
            now = time.monotonic()
            if len(session.world.objects) != last_n:
                last_n, last_change = len(session.world.objects), now
            if last_n and now - last_change >= args.settle:
                break    # ghosts but no control object (a server that selects none): settled
            time.sleep(0.005)
        got_control = session.control_seen
        ghosts_only = not got_control and len(session.world.objects) > 0
        if got_control:   # the rest of the terrain follows the control object by a moment
            until = time.monotonic() + 10.0
            while (time.monotonic() < until and session.world.terrain.present and session.world.terrain.chunk_count < 256
                   and not session.finished):
                session.step()
                time.sleep(0.005)
        elif ghosts_only:
            print("no control object; rendering the %d ghosts that arrived" % len(session.world.objects), flush=True)
        else:
            print("no control object arrived", flush=True)
        until = time.monotonic() + ASSET_WAIT_S    # let the file requests finish before the pictures are taken
        while time.monotonic() < until and not session.assets_idle and not session.finished:
            session.step()
            time.sleep(0.01)
        play = Play(session, DemoScript(args.demo, args.demo_seconds) if args.demo else None,
                    collision=getattr(args, "collision", "auto"))
        attach_obstacles(renderer, play)
        fixed = bool(args.camera) and (not args.demo or args.demo == "gui-click")   # gui-click stands still
        pad_offset = (0.0, 0.0)
        script_fit_at = -1e9
        frames_left, extra = max(args.frames, 1), MAX_EXTRA_FRAMES
        settle_until = 0.0
        watch = SettleWatch(SETTLE_QUIET_S)
        wait_until = time.monotonic() + args.wait_assets if args.wait_assets > 0 else 0.0
        settled_after: Optional[float] = None
        wait_began = time.monotonic()
        shots, drawn, last = 0, 0, time.monotonic()
        ui = WindowScriptUI(session, args) if session.scripts is not None else None   # the same overlay as the window
        demo_stats = DemoStats()
        frame = Frame()
        demo_end = time.monotonic() + args.demo_seconds + 30.0     # the hard stop if the control object never comes
        while True:
            now = time.monotonic()
            dt, last = min(now - last, 0.1), now
            if args.demo:
                if play.demo_done or now > demo_end:
                    break
            elif wait_until:
                pending = (len(session._asset_queue) + len(session._asset_inflight) + store.pending
                           + unresolved_assets(session.world, renderer.gpu))
                settled = watch.update(now, len(session.world.objects), pending)
                if frames_left <= 0 and (settled or now >= wait_until):
                    settled_after = now - wait_began
                    if not settled:
                        print("--wait-assets: gave up after %.1f s with %d assets unresolved" % (
                            settled_after, pending), flush=True)
                    break
                frames_left -= 1
            else:
                if store.busy or not session.assets_idle:
                    settle_until = now + TEXTURE_SETTLE_S    # a shape's textures are asked for once it has loaded
                if frames_left <= 0 and not (extra > 0 and now < settle_until):
                    break
                frames_left -= 1
                if frames_left < 0:
                    extra -= 1
            if not session.finished:
                session.step()
            t_script = time.perf_counter()
            out, pad_offset = step_scripts(guard, session, play, now, dt, play.demo_script_keys(now), pad_offset, size)
            script_s = time.perf_counter() - t_script
            frame = guard.call("simulation", play.tick, (dt, now, out), frame)
            if args.demo and frame.controlled:
                ov = session.scripts.overrides.objects.get(frame.own_index) if session.scripts is not None else None
                placed = session.world.own_position
                demo_stats.frame(now, script_s, placed, ov.position if ov is not None and ov.position is not None
                                 else placed)
            if frame.controlled:
                apply_frame(camera, frame, fixed)
                if frame.scripted and now - script_fit_at >= AUTO_VIEW_REFRESH_S:
                    script_fit_at = now
                    fit_script_camera(session, camera)
            else:
                auto.update(session, camera, now)
                drive_free_camera(camera, play.input, dt)
            if ui is not None:
                if play.demo is not None and play.demo.mode == "gui-click" and play.demo_started is not None:
                    if play.demo.click_due(now - play.demo_started):
                        centre = ui.first_button_centre()
                        print("gui-click: %s" % ("no button to click" if centre is None else
                                                 "clicked at %s (consumed %s)" % (centre, ui.click(centre))), flush=True)
                guard.run("overlay", ui.update_overlay, renderer, size)
            guard.run("terrain upload", renderer.update_terrain, session.world.terrain,
                      (float(camera.eye[0]), float(camera.eye[1])), 8, session.world.materials)
            guard.run("cover", renderer.update_cover, session.world, (float(camera.eye[0]), float(camera.eye[1])))
            hint = shader_hint.update(renderer.shader_pairs_skipped, now)
            if args.no_hud:
                hint = []
            guard.run("render", renderer.render, session.world, camera, size, target.draw_target,
                      [] if args.no_hud else hint + hud_lines(session, camera, 0.0, frame, renderer=renderer),
                      scene_view(frame, not args.no_hud, args.show_names))
            session.report_field_of_view(camera.horizontal_fov)         # what was just drawn with
            drawn += 1
            if args.screenshot_every > 0 and args.screenshot_dir and drawn % args.screenshot_every == 0:
                shots += 1
                path = os.path.join(args.screenshot_dir, "%s_%03d.png" % (args.demo or "frame", shots))
                save_png(target, size, path)
                print("demo shot %s (frame %d, mode %s, own %s)" % (path, drawn, frame.mode,
                                                                   session.world.own_position), flush=True)
                if session.scripts is not None:
                    print("  %s; overrides drawn %d, pose scales ignored %d; %s" % (
                        script_summary(session), renderer.overrides_applied, renderer.pose_scales_ignored,
                        renderer.shader_status), flush=True)
            spare = FRAME_TARGET_S - (time.monotonic() - now)      # paced like the window loop: 60 frames a second
            time.sleep(max(spare, 0.001))
        if args.demo:
            print("demo %s done: %d frames, chat sent %r, own %s" % (args.demo, drawn, play.chat_sent,
                                                                    session.world.own_position), flush=True)
            print("demo stats: %s" % demo_stats.summary(), flush=True)
        if renderer.shader_cache is not None:
            print("%s; refusals: %s" % (renderer.shader_status, "; ".join(
                str(r) for r in list(renderer.shader_cache.refusals.values())[:6]) or "none"), flush=True)
        if session.scripts is not None:
            print("scripts: %s; link %s" % (script_summary(session),
                                            session.link_state.value if session.link_state else "-"), flush=True)
        if args.screenshot:
            save_png(target, size, args.screenshot)
        if settled_after is not None:
            print("assets settled after %.2f s of rendering (%d frames)" % (settled_after, drawn), flush=True)
        print("saved %s (%dx%d); chunks %d, triangles %d, objects drawn %d, labels %d" % (
            args.screenshot or "-", size[0], size[1], session.world.terrain.chunk_count, renderer.triangles,
            renderer.objects_drawn, renderer.labels_drawn), flush=True)
        print("terrain: %d chunks from the cache, %d sent by the server; control object after %s s, all 256 after %s s" % (
            session.terrain_from_cache, session.terrain_received,
            "-" if session.control_after is None else "%.2f" % session.control_after,
            "-" if session.terrain_done_after is None else "%.2f" % session.terrain_done_after), flush=True)
        print("assets: shapes %d loaded %d failed, images %d loaded %d failed; shapes drawn %d" % (
            store.shapes_loaded, store.shapes_failed, store.images_loaded, store.images_failed, renderer.shapes_drawn),
            flush=True)
        print("textures: %d requested, %d received, %d refused of %d names; files requested %d" % (
            len(session.textures_requested), len(session.textures_received), len(session.textures_refused),
            len(session._texture_names), len(session.assets_requested)), flush=True)
        return 0 if got_control or ghosts_only else 2
    finally:
        store.close()      # stops the asset worker
        if renderer is not None:
            renderer.release()
        if target is not None:
            target.release()


class WindowScriptUI:
    """The script GUI and layers of the window client: one offscreen overlay surface (uploaded by the renderer
    only when it changed) and the routing of glfw input to the GUI (glfw_input.route_input)."""

    def __init__(self, session: Session3D, args: argparse.Namespace) -> None:
        from .scripts import glfw_input
        from .scripts.layers import DefaultFonts, LayerDrawer
        from .scripts.overlay import Overlay
        self.session = session
        self.gi = glfw_input
        size = parse_size(args.size)
        self.overlay = Overlay(size[0], size[1], flip_for_gl=False)
        self.fonts = DefaultFonts()
        directory = None
        try:
            from pyreborn.asset_paths import server_cache_dir
            directory = args.assets or server_cache_dir(args.host, args.port)
        except Exception:
            directory = args.assets
        self.drawer = LayerDrawer(LayerImages(session, directory), self.fonts)
        self.scroll = glfw_input.ScrollAccumulator()
        self._fb = (size[0], size[1])
        self._last_pos = (0.0, 0.0)

    def _state(self):
        rt = self.session.scripts
        if rt is None:
            return None, False, False
        return script_overlay_visible(rt)

    @property
    def keyboard_captured(self) -> bool:
        gui, visible, _layers = self._state()
        return bool(visible and gui is not None and gui.keyboard_captured)

    def route(self, kind: str, chat_active: bool, captured: bool) -> str:
        gui, visible, _layers = self._state()
        return self.gi.route_input(kind, chat_active, visible and gui is not None,
                                   bool(gui is not None and gui.keyboard_captured), not captured)

    def _send(self, event) -> bool:
        gui = self._state()[0]
        if event is None or gui is None:
            return False
        consumed = bool(gui.handle_event(event))
        self.overlay.mark_dirty("input")
        return consumed

    def _fb_pos(self, window, x: float, y: float) -> Tuple[float, float]:
        import glfw
        ww, wh = glfw.get_window_size(window)
        fw, fh = self._fb
        return (x * fw / ww if ww > 0 else x, y * fh / wh if wh > 0 else y)

    def gui_key(self, key: int, action: int, mods: int) -> bool:
        return self._send(self.gi.key_event(key, action, mods))

    def gui_char(self, codepoint: int) -> bool:
        return self._send(self.gi.char_event(codepoint))

    def gui_mouse_button(self, window, button: int, action: int) -> bool:
        import glfw
        return self.press(button, action, self._fb_pos(window, *glfw.get_cursor_pos(window)))

    def gui_motion(self, window, x: float, y: float) -> bool:
        return self.move(self._fb_pos(window, x, y))

    def press(self, button: int, action: int, pos: Tuple[float, float]) -> bool:
        """A mouse button event at overlay pixel ``pos`` (glfw button and action numbers)."""
        return self._send(self.gi.mouse_button_event(button, action, pos))

    def move(self, pos: Tuple[float, float]) -> bool:
        rel = (pos[0] - self._last_pos[0], pos[1] - self._last_pos[1])
        self._last_pos = pos
        return self._send(self.gi.mouse_motion_event(pos, rel))

    def click(self, pos: Tuple[float, float]) -> bool:
        """Move to ``pos``, press and release the left button: what the window's mouse callbacks produce."""
        self.move(pos)
        consumed = self.press(0, self.gi.PRESS, pos)
        return self.press(0, self.gi.RELEASE, pos) or consumed

    def first_button_centre(self) -> Optional[Tuple[int, int]]:
        """Overlay pixel at the centre of the first visible button of the first visible GUI root, else None."""
        gui = self._state()[0]
        return first_button_centre(gui) if gui is not None else None

    def update_overlay(self, renderer, size: Tuple[int, int]) -> None:
        """Redraw the overlay when something asked for it and hand the frame to the renderer; when nothing is
        visible this costs one call that returns at once."""
        self._fb = size
        gui, gui_visible, layers = self._state()
        rt = self.session.scripts
        if gui_visible or layers:
            self.overlay.resize(*size)
        stores = list(rt.gs1.weapon_imgs.values()) if rt is not None and layers else None
        frame = self.overlay.update(gui_visible or layers, gui if gui_visible else None,
                                    self.drawer if layers else None, stores, self.fonts)
        renderer.update_overlay(frame, (self.overlay.width, self.overlay.height))


def first_button_centre(gui: Any) -> Optional[Tuple[int, int]]:
    """Centre (canvas pixels) of the first visible button found walking the GUI roots in order, depth first."""
    from pyreborn.game.gs2_gui.basic_controls import GuiButtonBaseCtrl

    def walk(node, depth=0):
        if depth > 32 or not getattr(node, "visible", False):
            return None
        if isinstance(node, GuiButtonBaseCtrl):
            r = node.rect()
            return (r.centerx, r.centery) if r.width > 0 and r.height > 0 else None
        for child in list(node.children)[:256]:
            hit = walk(child, depth + 1)
            if hit is not None:
                return hit
        return None

    for root in list(getattr(gui, "roots", None) or [])[:64]:
        hit = walk(root)
        if hit is not None:
            return hit
    return None


def open_window(args: argparse.Namespace):
    """Init glfw, create the window and its GL context. (glfw, window, ctx), or None (reason printed)."""
    if os.environ.get("WAYLAND_DISPLAY") and "PYGLFW_LIBRARY_VARIANT" not in os.environ:
        os.environ["PYGLFW_LIBRARY_VARIANT"] = "wayland"
    import glfw
    import moderngl

    if not glfw.init():
        print("glfw init failed", flush=True)
        return None
    glfw.window_hint(glfw.CONTEXT_VERSION_MAJOR, 3)
    glfw.window_hint(glfw.CONTEXT_VERSION_MINOR, 3)
    glfw.window_hint(glfw.OPENGL_PROFILE, glfw.OPENGL_CORE_PROFILE)
    glfw.window_hint(glfw.OPENGL_FORWARD_COMPAT, glfw.TRUE)
    glfw.window_hint(glfw.SAMPLES, 4)
    size = parse_size(args.size)
    window = glfw.create_window(size[0], size[1], TITLE, None, None)
    if not window:
        glfw.terminate()
        print("could not create a window", flush=True)
        return None
    glfw.make_context_current(window)
    glfw.swap_interval(0)   # a hidden Wayland window never gets frame callbacks: vsync would block forever
    ctx = moderngl.create_context(require=330)
    print("window opened %dx%d; GL renderer: %s | %s"
          % (size[0], size[1], ctx.info["GL_RENDERER"], ctx.info["GL_VERSION"]), flush=True)
    return glfw, window, ctx


def close_window(glfw: Any, window: Any) -> None:
    glfw.destroy_window(window)
    glfw.terminate()


def run_window(args: argparse.Namespace, session: Session3D) -> int:
    opened = open_window(args)
    if opened is None:
        return 1
    glfw, window, ctx = opened
    try:
        return play_in_window(glfw, window, ctx, args, session)[0]
    finally:
        close_window(glfw, window)


def play_in_window(glfw: Any, window: Any, ctx: Any, args: argparse.Namespace, session: Session3D) -> Tuple[int, str]:
    """The game loop in an open window. Returns (exit code, why it ended): "closed" (window closed, Esc or
    Ctrl+Q, ``--seconds`` or the demo ended) or "leave" (Ctrl+L, or Options held on the gamepad). The window and
    its context stay open; the renderer, its asset worker and GL objects are released here."""
    from .render.renderer import Renderer
    size = parse_size(args.size)
    renderer = Renderer(ctx, make_asset_store(args), server_shaders=server_shaders_enabled(args))
    shader_hint = ShaderHint(args.host or "127.0.0.1", args.port, forced_off=getattr(args, "server_shaders", None) is False)
    chord = ApprovalChord(shader_hint, flag_set=getattr(args, "server_shaders", None) is not None)
    attach_textures(renderer, session)
    camera = _make_camera(args)
    guard, auto = FrameGuard(), AutoView(place=not args.camera)
    play = Play(session, DemoScript(args.demo, args.demo_seconds) if args.demo else None,
                collision=getattr(args, "collision", "auto"))
    attach_obstacles(renderer, play)
    inp = play.input
    pad = None if args.no_gamepad or args.demo else GamepadSelector.for_glfw(glfw)
    pad_map = GamepadMapper(invert_y=args.gamepad_invert_y)
    pad_name = ""
    source = ["kb"]                  # which device was used last: picks the key-hint glyphs
    captured = False
    last_cursor: Optional[Tuple[float, float]] = None
    started = last = time.monotonic()
    frames = 0
    fps = 0.0
    fps_frames, fps_at = 0, started
    hud_at, hud = 0.0, []
    frame = Frame()
    quit_requested = False
    leave_requested = False
    leave_hold = HoldButton()
    held_glfw: set = set()            # glfw keys held now (for the scripts' keydown2)
    pad_offset = (0.0, 0.0)
    script_fit_at = -1e9
    ui: Optional[WindowScriptUI] = None      # built inside the try below: a failure there still releases the window

    def gui_route(kind: str) -> str:
        if ui is None:
            return "chat" if inp.chat.active and kind != "mouse" else "controls"
        return ui.route(kind, inp.chat.active, captured)

    def set_capture(on: bool) -> None:
        nonlocal captured, last_cursor
        captured = on
        last_cursor = None
        glfw.set_input_mode(window, glfw.CURSOR, glfw.CURSOR_DISABLED if on else glfw.CURSOR_NORMAL)

    def on_key(_win, key, _scancode, action, mods) -> None:
        """Edges only: the chat line, the mode and HUD keys. Held keys are polled each frame (and tracked here
        for the scripts)."""
        nonlocal quit_requested, leave_requested
        swallow, confirmed = route_key_event(
            chord, held_glfw, key, action, mods, glfw,
            inp.chat.active or (ui is not None and ui.keyboard_captured) or renderer.shader_cache is not None,
            time.monotonic())
        if swallow:                          # the approval chord belongs to the client: scripts and GUI never see it
            if confirmed and renderer.shader_cache is None:
                allow_server_shaders(renderer, args)
            return
        if action == glfw.PRESS and is_quit_chord(key, mods, glfw.KEY_Q, glfw.MOD_CONTROL):
            quit_requested = True
            return
        if action == glfw.PRESS and is_leave_chord(key, mods, glfw.KEY_L, glfw.MOD_CONTROL):
            leave_requested = True
            return
        if not inp.chat.active and gui_route("key") == "gui" and ui.gui_key(key, action, mods):
            return                                   # the script GUI took it
        if action == glfw.RELEASE:
            return
        source[0] = "kb"
        if inp.chat.active:
            if key == glfw.KEY_ENTER or key == glfw.KEY_KP_ENTER:
                play.submit_chat(time.monotonic())
            elif key == glfw.KEY_ESCAPE:
                inp.chat.cancel()
            elif key == glfw.KEY_BACKSPACE:
                inp.chat.backspace()
            return
        if action != glfw.PRESS:
            return
        if key == glfw.KEY_ENTER or key == glfw.KEY_KP_ENTER:
            if not session.finished:
                play.open_chat()
                set_capture(False)
        elif key == glfw.KEY_ESCAPE:
            act = esc_action(session.scripts is not None, captured)
            if act == "release":
                set_capture(False)
            elif act == "quit":
                quit_requested = True
        elif key == glfw.KEY_TAB:
            auto.touched = True
            inp.request_cycle_camera()
        elif key == glfw.KEY_F1:
            inp.toggle_hud()
        elif key == glfw.KEY_F3:
            inp.toggle_names()
        elif key in (glfw.KEY_LEFT_BRACKET, glfw.KEY_RIGHT_BRACKET) and frame.mode == "third" and frame.controlled:
            inp.add_zoom(-2.0 if key == glfw.KEY_LEFT_BRACKET else 2.0)       # third person: [ closer, ] farther
        elif key == glfw.KEY_LEFT_BRACKET:
            camera.speed_scale = max(camera.speed_scale * 0.5, 1.0 / 1024)
            if play.controller is not None:
                play.controller.speed_scale = max(play.controller.speed_scale * 0.5, 1.0 / 1024)
        elif key == glfw.KEY_RIGHT_BRACKET:
            camera.speed_scale = min(camera.speed_scale * 2.0, 1024.0)
            if play.controller is not None:
                play.controller.speed_scale = min(play.controller.speed_scale * 2.0, 1024.0)

    def on_char(_win, codepoint) -> None:
        if inp.chat.active:
            inp.chat.insert(chr(codepoint))
        elif gui_route("char") == "gui":
            ui.gui_char(codepoint)

    def on_mouse_button(_win, button, action, _mods) -> None:
        if gui_route("mouse") == "gui":
            ui.gui_mouse_button(window, button, action)

    def on_cursor(_win, x, y) -> None:
        if gui_route("mouse") == "gui":
            ui.gui_motion(window, x, y)

    def on_focus(_win, focused) -> None:
        if not focused:
            held_glfw.clear()                         # a key released in another window never reports here

    def on_scroll(_win, _dx, dy) -> None:
        if not inp.chat.active:
            inp.add_zoom(-_num_or_zero(dy))          # wheel up: closer

    glfw.set_key_callback(window, on_key)
    glfw.set_char_callback(window, on_char)
    glfw.set_scroll_callback(window, on_scroll)
    glfw.set_mouse_button_callback(window, on_mouse_button)
    glfw.set_cursor_pos_callback(window, on_cursor)
    glfw.set_window_focus_callback(window, on_focus)
    try:
        if session.scripts is not None:
            ui = WindowScriptUI(session, args)
        while not glfw.window_should_close(window) and not quit_requested and not leave_requested:
            now = time.monotonic()
            dt = min(now - last, 0.1)
            last = now
            glfw.poll_events()
            if args.seconds and now - started >= args.seconds:
                break
            if not session.finished:
                session.step()
            if not captured and not inp.chat.active and not args.demo and gui_route("mouse") != "gui" \
                    and glfw.get_mouse_button(window, glfw.MOUSE_BUTTON_LEFT) == glfw.PRESS:
                set_capture(True)
            if captured:
                cx, cy = glfw.get_cursor_pos(window)
                if last_cursor is not None and (cx, cy) != last_cursor:
                    auto.touched = True
                    source[0] = "kb"
                    inp.add_look((cx - last_cursor[0]) * MOUSE_SENSITIVITY, -(cy - last_cursor[1]) * MOUSE_SENSITIVITY)
                last_cursor = (cx, cy)
            text_focus = inp.chat.active or (ui is not None and ui.keyboard_captured)
            if not args.demo:
                apply_polled_keys(inp, lambda *names: any(
                    glfw.get_key(window, getattr(glfw, "KEY_" + n)) == glfw.PRESS for n in names), text_focus)
                if inp.forward or inp.strafe or inp.vertical:
                    auto.touched = True
                    source[0] = "kb"
            reading = None
            if pad is not None:
                reading = pad.poll(now)
                pad_name = pad.device_name if reading is not None else ""
                if leave_hold.update(reading is not None and reading.pressed(LEAVE_BUTTON), dt):
                    leave_requested = True       # Options held (a tap still toggles the HUD)
                pad_frame = pad_map.map(reading, dt, free_camera=frame.mode == "free")
                if pad_frame.active:
                    auto.touched = True
                    source[0] = "pad"
                for act in merge_into(inp, pad_frame):
                    if act == "cancel":
                        if inp.chat.active:
                            inp.chat.cancel()
                        elif captured:
                            set_capture(False)
                    elif act == "open_chat" and not session.finished:
                        play.open_chat()
                        set_capture(False)
            out = None
            if session.scripts is not None:
                from .scripts.input3d import vk_from_glfw
                keys = {vk_from_glfw(k) for k in held_glfw} | set(play.demo_script_keys(now))
                buttons = tuple(glfw.get_mouse_button(window, b) == glfw.PRESS for b in
                                (glfw.MOUSE_BUTTON_LEFT, glfw.MOUSE_BUTTON_MIDDLE, glfw.MOUSE_BUTTON_RIGHT))
                if ui is not None and gui_route("mouse") == "gui":
                    buttons = (False, False, False)   # the GUI has the mouse
                out, pad_offset = step_scripts(guard, session, play, now, dt, keys, pad_offset,
                                               glfw.get_window_size(window), pad=reading,
                                               cursor=glfw.get_cursor_pos(window), buttons=buttons,
                                               text_focus=text_focus, invert_y=args.gamepad_invert_y)
            frame = guard.call("simulation", play.tick, (dt, now, out), frame)
            if frame.controlled:
                apply_frame(camera, frame, fixed=False)
                if frame.scripted and now - script_fit_at >= AUTO_VIEW_REFRESH_S:
                    script_fit_at = now
                    fit_script_camera(session, camera)
            else:
                auto.update(session, camera, now)
                drive_free_camera(camera, inp, dt)
            fbw, fbh = glfw.get_framebuffer_size(window)
            if fbw > 0 and fbh > 0:
                if ui is not None:
                    guard.run("overlay", ui.update_overlay, renderer, (fbw, fbh))
                guard.run("terrain upload", renderer.update_terrain, session.world.terrain,
                          (float(camera.eye[0]), float(camera.eye[1])), 8, session.world.materials)
                guard.run("cover", renderer.update_cover, session.world, (float(camera.eye[0]), float(camera.eye[1])))
                if now - hud_at >= HUD_REFRESH_S:
                    hud, hud_at = ([] if args.no_hud else hud_lines(session, camera, fps, frame, pad_name, source[0], renderer)), now
                hint = shader_hint.update(renderer.shader_pairs_skipped, now)       # prints its stderr line either way
                hint = [] if args.no_hud else hint
                guard.run("render", renderer.render, session.world, camera, (fbw, fbh), ctx.screen,
                          shader_hint.prompt(now) + hint + (hud if inp.hud_visible else []), scene_view(frame, inp.hud_visible, inp.names_visible))
                session.report_field_of_view(camera.horizontal_fov)     # what was just drawn with
            glfw.swap_buffers(window)
            spare = FRAME_TARGET_S - (time.monotonic() - now)
            if spare > 0:
                time.sleep(spare)
            frames += 1
            fps_frames += 1
            if now - fps_at >= 1.0:
                fps, fps_frames, fps_at = fps_frames / (now - fps_at), 0, now
            if play.demo_done:
                break
        elapsed = time.monotonic() - started
        print("window closed after %.1f s, %d frames (%.0f fps); chunks %d, triangles %d, objects %d, link %s; "
              "own %s, chat sent %r" % (
                  elapsed, frames, frames / max(elapsed, 1e-6), session.world.terrain.chunk_count, renderer.triangles,
                  len(session.world.objects), session.link_state.value if session.link_state else "-",
                  session.world.own_position, play.chat_sent), flush=True)
    finally:
        renderer.release()      # also stops the asset worker
        glfw.set_input_mode(window, glfw.CURSOR, glfw.CURSOR_NORMAL)
    return (0 if session.control_seen else 2), ("leave" if leave_requested else "closed")


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.port is None and args.host is not None:
        parser.error("--host needs --port (or give neither to open the launcher)")
    if args.port is None:                                  # no server named: the launcher
        if args.launcher_steps:
            if not args.screenshot_dir:
                parser.error("--launcher-steps needs --screenshot-dir")
            from .launcher_app import run_offscreen_script
            return run_offscreen_script(args)
        from .launcher_app import run_window_app
        return run_window_app(args)
    args.host = args.host or "127.0.0.1"
    t0 = time.monotonic()
    from .bot import _credentials
    account, password = _credentials(args)
    session = Session3D(args.host, args.port, udp_only=args.udp_only, account=account, password=password,
                        on_log=lambda t: print("[%6.2f] %s" % (time.monotonic() - t0, t), flush=True),
                        terrain_cache_dir=None if args.no_terrain_cache else terrain_cache_dir(args.host, args.port))
    session.world.cover.natural_layout = args.grass_layout == "natural"
    if not session.open():
        print("open failed: %s" % session.failure, flush=True)
        return 1
    if not args.no_scripts:
        session.start_scripts()
    try:
        if args.screenshot or args.screenshot_dir:
            return run_offscreen(args, session)
        from .launcher_app import run_window_app
        return run_window_app(args, first=session)         # Ctrl+L in this game opens the launcher
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
