"""The launcher's app layer: carries out the :class:`~pyreborn3d.launcher.Launcher`'s effects (list-server request,
connection on a worker thread, preference writes), draws it, and hands a connected session to the game loop and
takes it back when the user leaves.

``run_window_app`` is the interactive path (one glfw window for the launcher and every game after it).
``run_offscreen_script`` is the scripted offscreen path used to look at the screens and to check that a second
connection in the same process starts clean (``--launcher-steps``, see :func:`parse_steps`).

Only the user's selection starts a game connection; the list-server request runs once at start (when an account is
known) and on refresh.
"""
from __future__ import annotations

import argparse
import gc
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import launcher_prefs
from .launcher import (BACK, CHAR, KEYBOARD_BINDINGS, Cancel, Connect, Enter, Fetch, Key, Launcher, Mode, PadNavigator,
                       Progress, Quit, SaveCredentials, SavePrefs, Target)
from .sanitize import clean_text
from .session import Session3D
from .terrain_cache import terrain_cache_dir

FRAME_S = 1.0 / 60.0
LISTSERVER_TIMEOUT_S = 12.0


def connection_args(base: argparse.Namespace, target: Target) -> argparse.Namespace:
    """The command-line namespace for one connection: ``base`` with the host, port and transport of ``target``.
    ``server_shaders`` stays the command-line value (None unless a flag was given). ``shaders_choice`` is the
    launcher's own answer for the address (command line, then its in-memory choice, then off): the game uses it
    when no flag is set, so "off" on the launcher screen means off in the game even if the file write failed."""
    ns = argparse.Namespace(**vars(base))
    ns.host, ns.port, ns.udp_only, ns.shaders_choice = target.host, target.port, target.udp_only, target.shaders
    return ns


def make_session(args: argparse.Namespace, account: str, password: str, t0: float) -> Session3D:
    session = Session3D(args.host, args.port, udp_only=args.udp_only, account=account, password=password,
                        on_log=lambda t: print("[%6.2f] %s" % (time.monotonic() - t0, t), flush=True),
                        terrain_cache_dir=None if args.no_terrain_cache else terrain_cache_dir(args.host, args.port))
    session.world.cover.natural_layout = getattr(args, "grass_layout", "natural") == "natural"
    return session


class ConnectionJob:
    """``session.open()`` (the blocking TCP login and the link start) on a worker thread."""

    def __init__(self, session: Session3D, target: Target) -> None:
        self.session, self.target = session, target
        self.started = time.monotonic()
        self.ok: Optional[bool] = None
        self.cancelled = False
        self._thread = threading.Thread(target=self._run, name="pyreborn3d-connect", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.ok = bool(self.session.open())
        except Exception as exc:         # open() reports its own failures; this is a last guard
            self.session.failure = "connection failed: %s" % clean_text(exc, 150)
            self.ok = False

    @property
    def done(self) -> bool:
        return self.ok is not None

    def join(self, timeout: float) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()


def default_fetch(host: str, port: int, account: str, password: str) -> Tuple[List[Any], str]:
    """(entries, error): one list-server login and list request with pyReborn's list-server client."""
    try:
        from pyreborn.listserver import ListServerClient
        client = ListServerClient(host, port)
        try:
            response = client.login(account, password, timeout=LISTSERVER_TIMEOUT_S)
        finally:
            client.disconnect()
        if not response.success:
            return [], response.error or "no list in the answer"
        return list(response.servers), ""
    except Exception as exc:
        return [], "%s: %s" % (type(exc).__name__, clean_text(exc, 100))


class ListFetch:
    def __init__(self, fetch: Callable[..., Tuple[List[Any], str]], host: str, port: int, account: str,
                 password: str) -> None:
        self.result: Optional[Tuple[List[Any], str]] = None
        self._thread = threading.Thread(target=self._run, args=(fetch, host, port, account, password), daemon=True,
                                        name="pyreborn3d-listserver")
        self._thread.start()

    def _run(self, fetch, host, port, account, password) -> None:
        try:
            self.result = fetch(host, port, account, password)
        except Exception as exc:
            self.result = ([], clean_text(exc, 100))


def save_credentials(account: str, password: str) -> None:
    """Remember the account in pyReborn's own preferences (the one place a password is ever stored)."""
    from pyreborn.prefs import Prefs
    prefs = Prefs.load()
    prefs.remember_login(account, password, use_listserver=prefs.use_listserver)


def initial_credentials(args: argparse.Namespace) -> Tuple[str, str, str, int]:
    """(account, password, list server host, port): command line first, else pyReborn's saved prefs."""
    from pyreborn.prefs import Prefs
    prefs = Prefs.load()
    account = args.account or (prefs.username or "")
    password = args.password if args.password is not None else (prefs.password if not args.account else "")
    return account, password or "", prefs.listserver_host, int(prefs.listserver_port)


class LauncherCore:
    """The launcher plus what carries out its effects. Drive it with :meth:`feed` and :meth:`tick`."""

    def __init__(self, args: argparse.Namespace, launcher: Launcher, list_host: str, list_port: int, *,
                 fetch: Callable[..., Tuple[List[Any], str]] = default_fetch, store_path: Any = None,
                 credential_saver: Callable[[str, str], None] = save_credentials,
                 session_factory: Optional[Callable[..., Session3D]] = None) -> None:
        self.args, self.launcher = args, launcher
        self.list_host, self.list_port = list_host, list_port
        self._fetch = fetch
        self._store_path = store_path
        self._save_credentials = credential_saver
        self._session_factory = session_factory or make_session
        self.listing: Optional[ListFetch] = None
        self.job: Optional[ConnectionJob] = None
        self.orphans: List[ConnectionJob] = []
        self.quit = False
        self.entered: Optional[Tuple[Target, Session3D]] = None
        self._objects = (0, 0.0)           # object count and when it last changed
        self.started = time.monotonic()

    def start(self) -> None:
        self._run(self.launcher.start())

    def feed(self, key: Key) -> None:
        self._run(self.launcher.handle(key))

    def _run(self, effects: List[Any]) -> None:
        for e in effects:
            if isinstance(e, Fetch):
                if self.listing is not None:
                    continue             # one request at a time: a hung list server must not collect threads
                self.listing = ListFetch(self._fetch, self.list_host, self.list_port, e.account, e.password)
            elif isinstance(e, Connect):
                self._connect(e)
            elif isinstance(e, Cancel):
                if self.job is not None:
                    self.job.cancelled = True
                    self.orphans.append(self.job)
                    self.job = None
            elif isinstance(e, SaveCredentials):
                try:
                    self._save_credentials(e.account, e.password)
                except Exception as exc:
                    print("could not save the account: %s" % clean_text(exc, 100), flush=True)
            elif isinstance(e, SavePrefs):
                if not launcher_prefs.save(e.prefs, self._store_path):
                    self.launcher.note = "Could not save the preferences file; this choice lasts until you quit."
                    print("could not save the launcher preferences", flush=True)
            elif isinstance(e, Quit):
                self.quit = True
            elif isinstance(e, Enter):
                self._enter(e.target)

    def _connect(self, e: Connect) -> None:
        t0 = time.monotonic()
        ns = connection_args(self.args, e.target)
        session = self._session_factory(ns, e.account, e.password, t0)
        self.job = ConnectionJob(session, e.target)
        self._objects = (0, t0)
        print("connecting to %s:%d (%s)" % (e.target.host, e.target.port, "UDP only" if e.target.udp_only else "TCP and UDP"),
              flush=True)

    def _enter(self, target: Target) -> None:
        job, self.job = self.job, None
        if job is not None:
            self.entered = (target, job.session)

    def progress(self, now: float) -> Optional[Progress]:
        job = self.job
        if job is None:
            return None
        s = job.session
        count = len(s.world.objects)
        if count != self._objects[0]:
            self._objects = (count, now)
        t = job.target
        failed = job.done and not job.ok
        return Progress(
            elapsed=now - job.started, udp_only=t.udp_only,
            tcp="failed" if failed else ("ok" if job.done else "running"), failure=s.failure,
            link_connected=bool(s.event_counts.get("Connected")), link_closed=bool(job.done and job.ok and s.finished),
            closed_reason=s.closed_reason, chunks=s.world.terrain.chunk_count, objects=count,
            control=s.control_seen, camera=s.camera_seen, settled_for=now - self._objects[1], udp_port=s.udp_port,
            timeout=float(getattr(self.args, "timeout", 30.0)))

    def tick(self, now: float) -> None:
        if self.listing is not None and self.listing.result is not None:
            entries, error = self.listing.result
            self.listing = None
            if error:
                self.launcher.set_fetch_error(error)
            else:
                self.launcher.set_servers(entries)
        for orphan in list(self.orphans):
            if orphan.done:
                orphan.session.close()
                self.orphans.remove(orphan)
        job = self.job
        if job is not None and job.done and job.ok and not job.session.finished:
            job.session.step()
        p = self.progress(now)
        if p is not None and self.launcher.mode == Mode.CONNECTING:
            self._run(self.launcher.update_progress(p))
            if self.launcher.mode == Mode.ERROR and self.job is not None:
                self.orphans.append(self.job)         # closed by the reaper once its thread is done
                self.job = None

    def reload_shader_choices(self) -> None:
        """A game may have stored a server-shaders choice (the in-game key): take it before the launcher saves its
        own copy of the file."""
        self.launcher.prefs.shaders_on = launcher_prefs.load(self._store_path).shaders_on

    def take_entered(self) -> Optional[Tuple[Target, Session3D]]:
        e, self.entered = self.entered, None
        return e

    def close(self) -> None:
        for job in ([self.job] if self.job is not None else []) + self.orphans:
            job.join(2.0)
            job.session.close()
        self.job, self.orphans = None, []


def start_game_session(core: LauncherCore, args: argparse.Namespace, target: Target, session: Session3D) -> argparse.Namespace:
    """The session is connected: remember the server, start the scripts. Returns the connection's namespace."""
    core._run(core.launcher.joined(target))
    ns = connection_args(args, target)
    if not args.no_scripts:
        session.start_scripts()
    return ns


# -- the interactive path ---------------------------------------------------------------------------------------

def build_core(args: argparse.Namespace, **kw: Any) -> LauncherCore:
    account, password, list_host, list_port = initial_credentials(args)
    prefs = launcher_prefs.load(kw.pop("store_path", None))
    la = Launcher(prefs, account, password, local_port=getattr(args, "local_port", None) or 14950,
                  local_udp_only=bool(args.udp_only), list_server=list_host,
                  fetch_list=not getattr(args, "no_listserver", False),
                  shaders_cli=getattr(args, "server_shaders", None))
    return LauncherCore(args, la, list_host, list_port, **kw)


def run_window_app(args: argparse.Namespace, first: Optional[Session3D] = None) -> int:
    """The window client: the launcher, and after it every game the user joins, in one window. With ``first`` (a
    session from ``--host``/``--port``) that game runs first and Ctrl+L then opens the launcher."""
    from .app import close_window, open_window, play_in_window
    from .gamepad import GamepadSelector
    from .launcher_view import Painter, max_rows

    opened = open_window(args)
    if opened is None:
        return 1
    glfw, window, ctx = opened
    code = 0
    core = build_core(args)
    painter = Painter(ctx)
    try:
        if first is not None:
            code, why = play_in_window(glfw, window, ctx, args, first)
            first.close()
            core.reload_shader_choices()
            if why != "leave":
                return code
        key_names = {getattr(glfw, "KEY_" + n): v for n, v in KEYBOARD_BINDINGS.items() if hasattr(glfw, "KEY_" + n)}
        pad = None if args.no_gamepad else GamepadSelector.for_glfw(glfw)
        nav = PadNavigator()
        quit_flag = [False]
        source = ["kb"]

        def on_key(_w, key, _sc, action, mods):
            if action == glfw.RELEASE:
                return
            if key == glfw.KEY_Q and mods & glfw.MOD_CONTROL:
                quit_flag[0] = True
            elif key in key_names:
                source[0] = "kb"
                core.feed(Key(key_names[key]))

        def on_char(_w, cp):
            if 32 <= cp < 127:
                core.feed(Key(CHAR, chr(cp)))

        def install():
            glfw.set_key_callback(window, on_key)
            glfw.set_char_callback(window, on_char)
            glfw.set_scroll_callback(window, None)
            glfw.set_mouse_button_callback(window, None)
            glfw.set_cursor_pos_callback(window, None)

        install()
        core.start()
        last = time.monotonic()
        pad_name = ""
        while not glfw.window_should_close(window) and not quit_flag[0] and not core.quit:
            now = time.monotonic()
            last = now
            glfw.poll_events()
            reading = pad.poll(now) if pad is not None else None
            pad_name = pad.device_name if reading is not None else ""
            for k in nav.poll(reading, now):
                source[0] = "pad"
                core.feed(k)
            core.tick(now)
            entered = core.take_entered()
            if entered is not None:
                target, session = entered
                ns = start_game_session(core, args, target, session)
                try:
                    code, why = play_in_window(glfw, window, ctx, ns, session)
                finally:
                    session.close()
                core.reload_shader_choices()
                core.launcher.returned("left %s" % target.name)
                install()
                nav.reset()
                if why != "leave":
                    break
                continue
            fbw, fbh = glfw.get_framebuffer_size(window)
            if fbw > 0 and fbh > 0:
                painter.paint(core.launcher.view(max_rows((fbw, fbh)), source[0] == "pad"), (fbw, fbh), ctx.screen,
                              pad_name)
            glfw.swap_buffers(window)
            spare = FRAME_S - (time.monotonic() - now)
            if spare > 0:
                time.sleep(spare)
            if args.seconds and now - core.started >= args.seconds:
                break
        return code
    finally:
        core.close()
        painter.release()
        close_window(glfw, window)


# -- the scripted offscreen path --------------------------------------------------------------------------------

def parse_steps(text: str) -> List[Tuple[str, str]]:
    """``"shot list; row Local; key select; wait-game 40"`` into (verb, argument) pairs."""
    steps = []
    for part in text.split(";"):
        part = part.strip()
        if part:
            verb, _sp, arg = part.partition(" ")
            steps.append((verb, arg.strip()))
    return steps


CENSUS_CLASSES = ("Session3D", "AssetStore", "ScriptRuntime3D", "Renderer", "ShaderCache", "GpuAssets", "UdpTransport",
                  "Client", "Texture", "Buffer", "Program", "VertexArray", "Framebuffer", "Renderbuffer", "Overlay")


def census() -> Dict[str, int]:
    """Live objects by class (after a collection), thread count and open file descriptors: what a clean leave
    must not grow."""
    gc.collect()
    counts: Dict[str, int] = {}
    for obj in gc.get_objects():
        name = type(obj).__name__
        if name in CENSUS_CLASSES:
            counts[name] = counts.get(name, 0) + 1
    counts["threads"] = threading.active_count()
    try:
        counts["fds"] = len(os.listdir("/proc/self/fd"))
    except OSError:
        pass
    return counts


def run_offscreen_script(args: argparse.Namespace) -> int:
    """Play ``--launcher-steps`` against the launcher drawn offscreen. Verbs: ``shot NAME`` (m7_NAME.png into
    ``--screenshot-dir``), ``key NAME`` (up down left right select back backspace next show_all refresh), ``text STR``,
    ``row LABEL`` (move the selection to that row), ``wait-list SECS``, ``wait-mode MODE SECS``, ``wait-game SECS``
    (wait for the hand-off, run the game for ``--demo-seconds``, leave), ``census LABEL``, ``pause SECS``."""
    from .app import offscreen_play, parse_size, save_png, standalone_context
    from .launcher_view import Painter, max_rows
    from .render.renderer import OffscreenTarget

    steps = parse_steps(args.launcher_steps)
    size = parse_size(args.size)
    ctx = standalone_context()
    target_fb = OffscreenTarget(ctx, size)
    painter = Painter(ctx)
    core = build_core(args, store_path=getattr(args, "launcher_prefs_file", None))
    la = core.launcher
    core.start()
    codes: List[int] = []

    def frame(seconds: float, until: Optional[Callable[[], bool]] = None) -> bool:
        end = time.monotonic() + seconds
        while True:
            now = time.monotonic()
            core.tick(now)
            entered = core.take_entered()
            if entered is not None:
                run_game(*entered)
            painter.paint(la.view(max_rows(size)), size, target_fb.draw_target)
            if until is not None and until():
                return True
            if now >= end:
                return until is None
            time.sleep(0.03)

    def run_game(target: Target, session: Session3D) -> None:
        ns = start_game_session(core, args, target, session)
        ns.demo = args.demo or "walk"
        ns.screenshot = None
        try:
            codes.append(offscreen_play(ns, session, ctx))
        finally:
            session.close()
        la.returned("left %s" % target.name)
        print("left %s: game exit code %d" % (target.name, codes[-1]), flush=True)

    try:
        for verb, arg in steps:
            if verb == "shot":
                frame(0.2)
                path = os.path.join(args.screenshot_dir, "m7_%s.png" % arg)
                save_png(target_fb, size, path)
                print("shot %s (mode %s): %s" % (path, la.mode, " | ".join(
                    ("*" if r.selected else "") + r.label + (": " + r.detail if r.detail else "") for r in la.view(40).rows)),
                    flush=True)
            elif verb == "key":
                core.feed(Key(arg))
                frame(0.1)
            elif verb == "text":
                for c in arg:
                    core.feed(Key(CHAR, c))
                frame(0.1)
            elif verb == "row":
                for _ in range(80):
                    if any(r.selected and r.label == arg for r in la.view(80).rows):
                        break
                    core.feed(Key("down"))
                else:
                    print("row %r not found" % arg, flush=True)
                    return 3
                frame(0.1)
            elif verb == "wait-list":
                frame(float(arg or 15), until=lambda: core.listing is None and la.list_status != "not fetched"
                      and not la.list_status.startswith("asking"))
                print("list: %s" % la.list_status, flush=True)
            elif verb == "wait-mode":
                mode, _sp, secs = arg.partition(" ")
                if not frame(float(secs or 20), until=lambda: la.mode == mode):
                    print("mode %s not reached (now %s)" % (mode, la.mode), flush=True)
                    return 4
            elif verb == "wait-game":
                before = len(codes)
                frame(float(arg or 60), until=lambda: len(codes) > before or la.mode in (Mode.ERROR, Mode.LIST))
                if len(codes) == before:
                    print("no game ran (mode %s): %s" % (la.mode, la.error), flush=True)
                    return 5
            elif verb == "pause":
                frame(float(arg or 1))
            elif verb == "census":
                print("census %s: %s" % (arg, census()), flush=True)
            else:
                print("unknown step %r" % verb, flush=True)
                return 6
        return 0 if all(c == 0 for c in codes) else 2
    finally:
        core.close()
        painter.release()
        target_fb.release()
