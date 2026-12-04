"""One 3D session: the TCP login through pyReborn's Client plus the UDP link.

Two modes:

* UDP-only (``udp_only=True``): links straight to ``host:port``. For a server
  with no TCP side, such as the loopback test server.
* Full: TCP login to ``host:port`` as a 5.12 client, then the UDP link on
  ``port + 1`` with the account name as the first connect argument. The
  server may hold its connect accept until the TCP login is done, so the link
  starts after the login.

The session answers only what the server asks: the link library answers the
mission-start commands itself; the TCP side answers nothing beyond the login
and the file requests this session queues for assets the world names. Those
requests are queued and sent a few at a time; nothing here blocks.

Scripts: :meth:`Session3D.start_scripts` (after a successful :meth:`open`) builds the
:class:`~pyreborn3d.scripts.runtime3d.ScriptRuntime3D` on this session (imported only then, so
``import pyreborn3d`` stays light). From then on every text-channel message reaches the runtime
before the world model trims it, the server flags reach its GS1/GS2 flag scopes (the 2D client
does the same in game/callbacks/client_callbacks.py ``on_flag``), :meth:`step_scripts` runs it
once per frame, and :meth:`close` detaches it.
"""
from __future__ import annotations

import math
import time
from collections import deque
from itertools import islice
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from reborn_protocol.link3d import (CameraSelected, Connected, ControlObject, Disconnected, GhostCreated, GhostUpdated,
                                    Link3D, LinkState, LoginStep, Rejected, TextChannelMessage)
from reborn_protocol.link3d.link_events import TerrainChunkReceived
from reborn_protocol.link3d.objects import CameraState, GameObjectState, ReplicatorState, SkyState, WaterBlockState

from .sanitize import FOV_MAX_DEGREES, MAX_TEXTURES_PER_SHAPE, clean_text, parse_materials, texture_request_name, usable_asset_name
from .chat import compose_line
from .cover import GRASS_CLASSES, MAX_NAMES, SHAPEFILES_MAX
from reborn_protocol.link3d.replicate import split_names
from .terrain_cache import TerrainCache
from .transport import UdpTransport
from .world import Vec3, World

#: The 3D server's TCP side is the normal game protocol, logged in as this build.
CLIENT_VERSION = "5.12"
#: Asset requests on the wire at once, and names remembered in total.
MAX_ASSETS_IN_FLIGHT = 4
MAX_ASSET_NAMES = 512
#: A request that nothing answered for this long stops counting as on the wire.
ASSET_TIMEOUT_S = 20.0
PACKET_SERVERLIST_CONNECTED = 190
MAX_OWN_STATES = 64


_usable_asset_name = usable_asset_name


def script_flags(name: Any, value: Any) -> List[Tuple[str, str]]:
    """The (name, value) pairs a received server flag gives the scripts' flag scopes.

    The flag itself, as the wire named it. Nothing is renamed: the hosted 3D test server sends its clock as
    ``serverr.serverr.=<epoch>,<hour>,<1200>,0`` (raw PLO_FLAGSET bytes, 2026-11-29) while its lighting
    script reads ``serverr.g3dclock``; that is the server's naming, not a parse error here, and guessing
    the intended name would be a server-specific hack."""
    return [(str(name), str(value))]


class Session3D:
    def __init__(self, host: str, port: int, *, udp_only: bool = False, account: str = "guest",
                 password: str = "", nickname: str = "", version: str = CLIENT_VERSION,
                 clock: Callable[[], float] = time.monotonic, client_factory: Optional[Callable[..., Any]] = None,
                 on_log: Optional[Callable[[str], None]] = None, login_timeout: float = 15.0,
                 terrain_cache_dir: Optional[Any] = None) -> None:
        self.host = host
        self.port = port
        self.udp_only = udp_only
        self.account = account
        self.password = password
        self.nickname = nickname
        self.version = version
        self.clock = clock
        self.login_timeout = login_timeout
        self._client_factory = client_factory
        self._on_log = on_log
        self.log: List[str] = []
        self.world = World()
        #: the terrain chunk cache (None: no cache, every chunk is asked for)
        self.terrain_cache = TerrainCache(terrain_cache_dir)
        self._cached_chunks: Dict[Tuple[int, int], Any] = {}
        self.terrain_from_cache = 0            # chunks taken from the cache when the TerrainBlock arrived
        self.terrain_received = 0              # chunk events the server sent this session
        self.opened_at = 0.0
        self.control_after: Optional[float] = None       # seconds from open() to the control object
        self.terrain_done_after: Optional[float] = None  # ... to all 256 chunks (cache and server together)
        self.client: Any = None
        self.link: Optional[Link3D] = None
        self.transport: Optional[UdpTransport] = None
        self.tcp_logged_in = False
        self.tcp_lost = False
        self.control_seen = False
        self.serverlist_connected = False      # packet 190 arrived
        self.failure = ""
        self._camera_noted = -2
        self.camera_seen = False               # the server selected a Camera ghost
        self.event_counts: Dict[str, int] = {}  # link events applied, by type name
        # Assets the world names, in the order seen; requested a few at a time.
        self.assets_wanted: List[str] = []
        self.assets_requested: List[str] = []
        self._asset_seen: Set[str] = set()
        self._asset_queue: Deque[str] = deque()
        self._asset_inflight: Set[str] = set()
        #: Called with the name of every file the TCP side stores in the cache (the app points it at the asset
        #: store, which then looks for that file at once).
        self.file_listener: Optional[Callable[[str], None]] = None
        self._inflight_since: Dict[str, float] = {}
        # Textures that downloaded shapes name (bare lower-cased stems), by outcome.
        self._texture_names: Set[str] = set()
        self.textures_requested: List[str] = []
        self.textures_received: Set[str] = set()
        self.textures_refused: Set[str] = set()
        # Server scripts (see the module docstring).
        self.scripts: Any = None
        self.scripts_error = ""
        self.script_out: Any = None            # the last StepOutput
        self.uplink_lines = 0                  # script uplink calls (sendtext, ...) produced
        self.uplink_undelivered = 0            # ... of them with no TCP session to carry them
        self.state_lines = 0                   # ... of them "g3dplayer" state lines
        self.control_sends = 0                 # script poses sent as the control object's transform
        self.flag_aliases = 0
        self._reported_fov: Optional[int] = None    # the field of view last given to the link
        self._flag_removers: List[Callable[[], None]] = []
        self._shape_version = -1
        #: Positions the server gave the own control object, oldest first, since the last
        #: :meth:`take_own_states` (bounded): what the play loop checks its prediction against.
        self._own_states: Deque[Vec3] = deque(maxlen=MAX_OWN_STATES)

    # -- lifecycle ------------------------------------------------------------

    @property
    def udp_port(self) -> int:
        return self.port if self.udp_only else self.port + 1

    def note(self, text: str) -> None:
        self.log.append(text)
        if self._on_log:
            self._on_log(text)

    def open(self) -> bool:
        """Log in (full mode) and start the UDP link. False, with ``failure`` set, when the login fails."""
        try:
            if not self.udp_only and not self._tcp_login():
                self.close()
                return False
            self._cached_chunks = self.terrain_cache.load()
            if self.terrain_cache.root is not None:
                self.note("terrain cache: %d chunks on disk, %d files refused" % (
                    len(self._cached_chunks), self.terrain_cache.discarded))
            self.opened_at = self.clock()
            self.link = Link3D(self.account, nickname=self.nickname, password=self.password,
                               terrain_stamps=self.terrain_cache.request_stamps() if self._cached_chunks else None)
            self.transport = UdpTransport(self.link, self.host, self.udp_port, clock=self.clock)
            self.transport.start()
        except Exception as exc:  # resolution, socket or login errors: release everything, say why
            self.failure = "udp link to %s:%d failed: %s" % (self.host, self.udp_port, clean_text(exc, 200))
            self.note(self.failure)
            self.close()
            return False
        self.note("udp link to %s:%d started" % (self.transport.server[0], self.udp_port))
        return True

    def _tcp_login(self) -> bool:
        factory = self._client_factory
        if factory is None:
            from pyreborn.client import Client
            factory = Client
        self.client = factory(self.host, self.port, version=self.version)
        self.note("tcp connect %s:%d as %s" % (self.host, self.port, self.version))
        if not self.client.connect():
            self.failure = "tcp connect failed"
            self.note(self.failure)
            return False
        self.note("tcp connected; login as %s" % self.account)
        self.client.add_packet_listener(PACKET_SERVERLIST_CONNECTED, self._on_serverlist_connected)
        try:
            self.client.add_listener("on_file", self._on_file_stored)
        except Exception as exc:     # a client without listener slots: the store falls back to its retry pause
            self.note("file listener unavailable: %s" % clean_text(exc, 100))
        if not self.client.login(self.account, self.password, timeout=self.login_timeout):
            self.failure = "tcp login failed: %s" % (getattr(self.client, "disconnect_reason", "") or "no answer")
            self.note(self.failure)
            return False
        self.tcp_logged_in = True
        self.note("tcp login accepted")
        return True

    def _on_file_stored(self, name: Any, _data: Any = None) -> None:
        listener = self.file_listener
        if listener is not None and isinstance(name, str):
            try:
                listener(name)
            except Exception as exc:       # a broken listener must not stop the TCP pump
                self.note("file listener failed: %s" % clean_text(exc, 100))

    def _on_serverlist_connected(self, data: bytes) -> None:
        self.serverlist_connected = True
        self.note("tcp packet 190 (serverlist connected), %d bytes" % len(data))

    def close(self) -> None:
        """Release the UDP socket and the TCP client (and the script runtime). Safe to call twice."""
        self.stop_scripts()
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
        if self.client is not None:
            try:
                self.client.disconnect()
            except Exception:  # a dropped socket on the way out is not worth raising
                pass

    # -- the loop -------------------------------------------------------------

    @property
    def round_trip(self) -> Optional[float]:
        """The link's measured round trip in seconds (:class:`pyreborn3d.transport.RoundTrip`), None before one."""
        return None if self.transport is None else self.transport.round_trip.value

    @property
    def link_state(self) -> Optional[LinkState]:
        return None if self.link is None else self.link.state

    @property
    def finished(self) -> bool:
        return self.link is not None and self.link.state is LinkState.CLOSED

    @property
    def closed_reason(self) -> str:
        """Why the link ended (sanitised), "" while it is up."""
        return (self.world.closed_reason or self.failure) if self.finished else ""

    def step(self, now: Optional[float] = None) -> List[Any]:
        """Pump TCP and UDP once, apply link events to the world; returns the events."""
        if self.transport is None or self.link is None:
            return []
        if self.client is not None and self.tcp_logged_in and not self.tcp_lost:
            self.client.update(0.0)
            if not self.client.connected:
                self.tcp_lost = True
                self.note("tcp connection lost: %s" % (getattr(self.client, "disconnect_reason", "") or "closed"))
        self.transport.step(now)
        events = self.link.drain_events()
        for ev in events:
            kind = type(ev).__name__
            self.event_counts[kind] = self.event_counts.get(kind, 0) + 1
            if self.scripts is not None and isinstance(ev, TextChannelMessage):
                self._feed_scripts(ev)                  # untrimmed, before the world trims it
            self.world.apply(ev)
            if isinstance(ev, (GhostCreated, GhostUpdated)) and ev.index == self.world.control_index:
                own = self.world.control_object
                if own is not None:
                    self._own_states.append(own.position)
            self._note_event(ev)
        self._apply_terrain_cache()
        self._pump_assets()
        return events

    def run(self, seconds: float, *, until: Optional[Callable[["Session3D"], bool]] = None,
            interval: float = 0.005) -> None:
        """Step until ``seconds`` pass on the injected clock, the link closes, or ``until`` is true."""
        end = self.clock() + seconds
        while self.clock() < end and not self.finished:
            self.step()
            if until is not None and until(self):
                return
            time.sleep(interval)

    def _apply_terrain_cache(self) -> None:
        """Once the TerrainBlock exists, put the cached chunks in the world (never over one the server already
        sent: that one is newer). The server sends the rest; the stamps in the request said which."""
        terrain = self.world.terrain
        if self._cached_chunks and terrain.present:
            for (x, y), chunk in self._cached_chunks.items():
                if (x, y) not in terrain.chunks:
                    terrain.set_chunk(x, y, chunk)
                    self.terrain_from_cache += 1
            self._cached_chunks = {}
            self.note("terrain cache: %d chunks applied" % self.terrain_from_cache)
        if self.terrain_done_after is None and terrain.present and terrain.chunk_count >= 256:
            self.terrain_done_after = self.clock() - self.opened_at

    def _note_event(self, ev: Any) -> None:
        if isinstance(ev, TerrainChunkReceived):
            self.terrain_received += 1
            if not ev.corrupt:                      # a corrupt chunk is applied as zeros but never saved
                self.terrain_cache.store(ev.x, ev.y, ev.chunk)
        if isinstance(ev, ControlObject):
            if self.control_after is None:
                self.control_after = self.clock() - self.opened_at
            self.control_seen = True
            self.note("control object: ghost %d (%s)" % (ev.index, clean_text(ev.class_name, 64)))
        elif isinstance(ev, Rejected):
            self.failure = "link rejected: %s" % clean_text(ev.reason, 200)
            self.note(self.failure)
        elif isinstance(ev, Disconnected):
            self.note("link closed: %s" % clean_text(ev.reason, 200))
        elif isinstance(ev, CameraSelected):
            if ev.index != self._camera_noted:
                self._camera_noted = ev.index
                self.note("camera selected: ghost %d" % ev.index)
            self.camera_seen = True
        elif isinstance(ev, LoginStep):
            self.note("login step %d" % ev.step)
        elif isinstance(ev, Connected):
            self.note("link connected (protocol %d, %d object classes)" % (ev.protocol, len(ev.object_classes)))
        if isinstance(ev, (GhostCreated, GhostUpdated)):
            self._note_state_assets(ev.state, ev.class_name)
        elif isinstance(ev, TextChannelMessage) and ev.message.s2 == "setmaterials":
            for name in parse_materials(ev.message):
                if len(self._asset_seen) >= MAX_ASSET_NAMES:
                    break
                self._want_asset(name)

    # -- scripts --------------------------------------------------------------

    def start_scripts(self) -> bool:
        """Build the script runtime on this session (after :meth:`open`). False, with ``scripts_error``
        set, when it could not be built; the session goes on without scripts."""
        if self.scripts is not None:
            return True
        try:
            from .scripts.runtime3d import ScriptRuntime3D
            rt = ScriptRuntime3D(self)
        except Exception as exc:       # a broken engine must not cost the session
            self.scripts_error = clean_text("%s: %s" % (type(exc).__name__, exc), 200)
            self.note("scripts unavailable: %s" % self.scripts_error)
            return False
        self.scripts = rt
        self.world.overrides = rt.overrides
        client = self.client
        if client is not None:
            for slot, fn in (("on_flag", self._on_flag), ("on_flag_del", self._on_flag_del)):
                try:
                    self._flag_removers.append(client.add_listener(slot, fn))
                except Exception as exc:
                    self.note("script flag listener %s failed: %s" % (slot, clean_text(exc, 100)))
            for name, value in list((getattr(client, "global_flags", None) or {}).items()):
                self._on_flag(name, value)              # flags that arrived during the login
        self.note("scripts: %d weapon scripts loaded" % self.scripts_loaded)
        return True

    def stop_scripts(self) -> None:
        rt, self.scripts = self.scripts, None
        for remove in self._flag_removers:
            try:
                remove()
            except Exception:
                pass
        self._flag_removers.clear()
        self.world.overrides = None
        if rt is not None:
            try:
                rt.close()
            except Exception as exc:
                self.note("script runtime close failed: %s" % clean_text(exc, 100))

    @property
    def scripts_loaded(self) -> int:
        rt = self.scripts
        if rt is None:
            return 0
        try:
            return sum(len(v) for v in rt.gs2.vms.values())
        except Exception:
            return 0

    def _on_flag(self, name: Any, value: Any) -> None:
        rt = self.scripts
        if rt is None:
            return
        for wire_name, wire_value in script_flags(name, value):
            if wire_name != name:
                self.flag_aliases += 1
            rt.receive_flag(wire_name, wire_value)

    def _on_flag_del(self, name: Any) -> None:
        rt = self.scripts
        if rt is not None:
            for wire_name, _v in script_flags(name, ""):
                rt.receive_flag_del(wire_name)

    def _feed_scripts(self, ev: Any) -> None:
        try:
            self.scripts.on_text_message(ev)
        except Exception as exc:       # one bad message must not stop the link pump
            self.note("script text message failed: %s" % clean_text(exc, 200))

    def step_scripts(self, now: float, dt: float, snapshot: Any = None) -> Any:
        """One frame of the script runtime: returns its StepOutput (None without scripts). Shapes the scripts
        name are queued like any server-named asset; uplink lines are counted."""
        rt = self.scripts
        if rt is None:
            return None
        out = rt.step(now, dt, snapshot)
        self.script_out = out
        ov = out.overrides
        if ov.version != self._shape_version:
            self._shape_version = ov.version
            for entry in list(ov.objects.values()):
                if entry.shape and len(self._asset_seen) < MAX_ASSET_NAMES:
                    self._want_asset(entry.shape)
        for line in out.uplink:
            self.uplink_lines += 1
            if not line.delivered:
                self.uplink_undelivered += 1
            if line.call == "sendtext" and len(line.fields) > 1 and line.fields[1].lower() == "g3dplayer":
                self.state_lines += 1
        return out

    def send_script_control(self, out: Any) -> Optional[Tuple[Vec3, Vec3, float]]:
        """Report the pose the scripts gave the control object: a Camera control object takes the committed
        camera pose (``set_camera_transform``), a GameObject the position/rotation scripts wrote to it
        (``set_transform``). Returns the (position, axis, angle) sent, None when there was nothing to send."""
        link = self.link
        world = self.world
        if link is None or out is None:
            return None
        g = link.ghosts.get(link.control_index)
        cls = g.class_name if g is not None else world.control_class
        if cls == "Camera" and out.camera is not None:
            axis, angle = out.camera.axis_angle()
            pos = tuple(out.camera.position)
            link.set_camera_transform(pos, tuple(axis), float(angle))
        elif cls == "GameObject":
            ov = out.overrides.object(world.control_index)
            obj = world.control_object
            if ov is None or obj is None or (ov.position is None and ov.euler is None):
                return None
            pos = ov.position if ov.position is not None else obj.position
            axis, angle = ov.axis_angle() if ov.euler is not None else (obj.axis, obj.angle)
            link.set_transform(tuple(pos), tuple(axis), float(angle))
        else:
            return None
        self.control_sends += 1
        world.set_own_transform(pos, tuple(axis), float(angle))  # type: ignore[arg-type]
        return pos, tuple(axis), float(angle)  # type: ignore[return-value]

    # -- moving ---------------------------------------------------------------

    def take_own_states(self) -> List[Vec3]:
        """The positions the server sent for the own control object since the last call, oldest first."""
        out = list(self._own_states)
        self._own_states.clear()
        return out

    def move_to(self, position: Vec3) -> None:
        """Move the client's own control object; sent in the link's next data packet."""
        if self.link is not None:
            self.link.set_position(position)
        self.world.set_own_position(position)

    def set_own_transform(self, position: Vec3, yaw: float) -> None:
        """Report the own object's position and facing (yaw about +z, the engine's own sense of turning).

        A GameObject control object goes out through ``set_transform``, a Camera control object through
        ``set_camera_transform``.
        """
        link = self.link
        if link is not None:
            g = link.ghosts.get(link.control_index)
            if g is not None and g.class_name == "GameObject":
                link.set_transform(position, (0.0, 0.0, 1.0), float(yaw))
            elif g is not None and g.class_name == "Camera":
                link.set_camera_transform(position, (0.0, 0.0, 1.0), float(yaw))
        self.world.set_own_transform(position, (0.0, 0.0, 1.0), float(yaw))

    def report_field_of_view(self, degrees: float) -> bool:
        """Tell the server the (horizontal) field of view the client renders with, once per change.
        True when a new value went to the link; the link keeps sending it until it is acknowledged."""
        link = self.link
        if link is None or not isinstance(degrees, (int, float)) or isinstance(degrees, bool):
            return False
        if not math.isfinite(degrees):
            return False
        value = max(1, min(FOV_MAX_DEGREES, round(degrees)))
        if value == self._reported_fov or not link.set_field_of_view(value):
            return False
        self._reported_fov = value
        return True

    def say(self, text: object) -> str:
        """Send a typed chat line: sanitised and capped, in the own object's update (UDP) and, when a TCP
        session is up, as ordinary chat (the guide's "typed chat: the TCP side, as in 2D"). Returns the line sent
        ("" when there was nothing to send)."""
        line = compose_line(text)
        if not line:
            return ""
        if self.link is not None:
            self.link.set_chat(line)
        if self.client is not None and self.tcp_logged_in and not self.tcp_lost:
            try:
                self.client.say(line)
            except Exception as exc:     # a dropped socket must not end the frame loop
                self.note("tcp chat failed: %s" % clean_text(exc, 100))
        obj = self.world.control_object
        if obj is not None:
            obj.chat = line
        return line

    def clear_chat(self) -> None:
        """Blank the own object's chat field (the bubble times out)."""
        if self.link is not None:
            self.link.set_chat("")
        obj = self.world.control_object
        if obj is not None:
            obj.chat = ""

    # -- assets ---------------------------------------------------------------

    def _note_state_assets(self, state: Any, class_name: str = "") -> None:
        obj = state.object if isinstance(state, CameraState) else state
        if isinstance(obj, GameObjectState):
            self._want_asset(obj.shape)
            # A skin is never requested for a .3ds shape and draws nothing on a static GameObject
            # (third-party/Graal_analysis/torque/live-512-gameobject-fields-2026-11-25.md).
            if not obj.shape.strip().lower().endswith(".3ds"):
                self._want_asset(obj.skin)
        elif isinstance(state, SkyState):
            for name in state.textures.split(","):
                self._want_asset(name)
            for cloud in state.clouds:
                self._want_asset(cloud.texture)
        elif isinstance(state, WaterBlockState):
            for name in state.textures + state.submerge_textures:
                self._want_asset(name)
        elif isinstance(state, ReplicatorState):
            # grass names its textures in shapefiles; a shape replicator's .3ds files are not drawn, so not asked for
            if class_name in GRASS_CLASSES:
                for name in split_names(clean_text(state.shape_files, SHAPEFILES_MAX))[:MAX_NAMES]:
                    self._want_asset(name)

    def _want_asset(self, name: str) -> None:
        name = name.strip()
        if (not _usable_asset_name(name) or name in self._asset_seen
                or len(self._asset_seen) >= MAX_ASSET_NAMES):
            return
        self._asset_seen.add(name)
        self.assets_wanted.append(name)
        if self.client is not None:
            self._asset_queue.append(name)

    def want_asset(self, name: str) -> None:
        """Queue a file a script or layer names (the usual name checks and caps apply)."""
        if isinstance(name, str):
            self._want_asset(clean_text(name, 128))

    def want_textures(self, names: Iterable[str]) -> None:
        """Queue the textures a loaded shape names. The names come from inside a downloaded file, so
        only the first MAX_TEXTURES_PER_SHAPE entries are looked at, each is cleaned like a server-named
        asset and reduced to the bare lower-cased stem the real client asks for, duplicates and names
        already asked for are skipped, and the session-wide name cap applies."""
        for raw in islice(names, MAX_TEXTURES_PER_SHAPE):
            key = texture_request_name(raw)
            if not key or key in self._asset_seen:
                continue
            if len(self._asset_seen) >= MAX_ASSET_NAMES:
                return
            self._texture_names.add(key)
            self._want_asset(key)

    def _settle_inflight(self, now: float) -> None:
        for name in list(self._asset_inflight):
            if self.client.is_file_pending(name) and now - self._inflight_since.get(name, now) < ASSET_TIMEOUT_S:
                continue
            self._asset_inflight.discard(name)
            self._inflight_since.pop(name, None)
            if name in self._texture_names and not self.client.is_file_pending(name):
                if self.client.has_file(name):
                    self.textures_received.add(name)
                elif self.client.server_refused(name):
                    self.textures_refused.add(name)     # asked once, never again this session

    def _pump_assets(self) -> None:
        if self.client is None or not self.tcp_logged_in or self.tcp_lost:
            return
        self._settle_inflight(self.clock())
        while self._asset_queue and len(self._asset_inflight) < MAX_ASSETS_IN_FLIGHT:
            name = self._asset_queue.popleft()
            if self.client.has_file(name):
                continue
            if self.client.request_file(name):
                self.assets_requested.append(name)
                self._asset_inflight.add(name)
                self._inflight_since[name] = self.clock()
                if name in self._texture_names:
                    self.textures_requested.append(name)

    @property
    def assets_idle(self) -> bool:
        """No asset request is queued or on the wire."""
        return not self._asset_queue and not self._asset_inflight

    def stats(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"assets_wanted": len(self.assets_wanted),
                               "assets_requested": len(self.assets_requested),
                               "textures_requested": len(self.textures_requested),
                               "textures_received": len(self.textures_received),
                               "textures_refused": len(self.textures_refused)}
        if self.link is not None:
            out["link"] = dict(vars(self.link.stats))
        if self.transport is not None:
            out.update(udp_sent=self.transport.sent, udp_received=self.transport.received,
                       udp_foreign=self.transport.foreign)
        return out
