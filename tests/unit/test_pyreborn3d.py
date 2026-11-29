"""pyreborn3d: the world model, the UDP transport and the session.

The wire bytes are the recorded vectors of reborn-protocol
(tests/fixtures/link3d_vectors.json); the server side is a scripted fake on a
loopback UDP socket. No network beyond 127.0.0.1, no third-party checkout.
"""
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import (CameraSelected, ControlObject, Disconnected, FieldOfView, GhostCreated,  # noqa: E402
                                    GhostDeleted, GhostUpdated, Link3D, LinkState, LoginStep,
                                    TerrainChunkReceived, TextChannelMessage)
from reborn_protocol.link3d.bigdata import TextMessage  # noqa: E402
from reborn_protocol.link3d.objects import (CameraState, GameObjectState, SkyState, SunState,  # noqa: E402
                                            TerrainBlockState)
from reborn_protocol.link3d.terrain import TerrainChunk  # noqa: E402

from pyreborn3d import Session3D, UdpTransport, World  # noqa: E402
from pyreborn3d.bot import report  # noqa: E402

from .sibling_repos import PROTOCOL_FIXTURES  # noqa: E402

VECTOR_FILE = PROTOCOL_FIXTURES / "link3d_vectors.json"
if not VECTOR_FILE.is_file():
    pytest.skip("reborn-protocol test fixtures are not on disk (installed, not checked out)",
                allow_module_level=True)
VECTORS = {v["name"]: bytes.fromhex(v["hex"]) for v in json.loads(VECTOR_FILE.read_text())["vectors"]}
SERVER_SESSION = ["server_seq1_142B_phase1_and_ghosts", "server_seq2_28B_phase2",
                  "server_seq3_13B_control_object", "server_seq4_6B_keepalive", "server_seq5_6B_keepalive"]


# -- world model ---------------------------------------------------------------------

def _object(name="n", shape="s.dts", pos=(1.0, 2.0, 3.0), **kw):
    st = GameObjectState(name=name, shape=shape, position=pos, has_transform=True, **kw)
    return st


def test_object_lifecycle_and_listener():
    w = World()
    seen = []
    remove = w.add_listener(lambda c: seen.append((c.kind, c.key)))
    w.apply(GhostCreated(5, 4, "GameObject", _object(nickname="bob", chat="hi", flags=72)))
    o = w.objects[5]
    assert (o.name, o.shape, o.position, o.nickname, o.chat, o.flags) == ("n", "s.dts", (1.0, 2.0, 3.0), "bob", "hi", 72)
    w.apply(GhostUpdated(5, 4, "GameObject", _object(pos=(4.0, 5.0, 6.0))))
    assert w.objects[5].position == (4.0, 5.0, 6.0)
    w.apply(GhostDeleted(5))
    assert 5 not in w.objects and w.counts_by_class() == {}
    assert seen == [("object_created", 5), ("object_updated", 5), ("object_deleted", 5)]
    remove()
    remove()   # idempotent
    w.apply(GhostCreated(6, 4, "GameObject", _object()))
    assert len(seen) == 3


def test_state_is_copied_not_shared():
    w = World()
    sun = SunState(init=True, name="Sun")
    w.apply(GhostCreated(0, 6, "Sun", sun))
    sun.name = "changed"
    assert w.sun.name == "Sun"
    sky = SkyState(init=True, name="Sky", textures="a,b,c,d,e,f")
    w.apply(GhostUpdated(1, 7, "Sky", sky))
    sky.textures = ""
    assert w.sky.textures == "a,b,c,d,e,f"


def test_control_camera_and_fov_without_mission_phases():
    w = World()
    w.apply(GhostCreated(3, 0, "Camera", CameraState(object=_object(pos=(0.0, -6.0, 3.0)), mode=1, follow_ghost=2)))
    w.apply(ControlObject(3, 1234, "Camera"))
    w.apply(CameraSelected(3))
    w.apply(FieldOfView(90))
    assert w.control_object.class_name == "Camera" and w.control_object.camera_mode == 1
    assert w.own_position == (0.0, -6.0, 3.0)
    assert (w.camera_index, w.field_of_view, w.server_time_ms, w.login_step) == (3, 90, 1234, 0)
    w.apply(GhostDeleted(3))
    assert w.control_index == -1 and w.camera_index == -1 and w.own_position is None


def test_terrain_chunks_dirty_set_and_lookup():
    w = World()
    w.apply(GhostCreated(2, 8, "TerrainBlock", TerrainBlockState(init=True, name="T", square_size=8)))
    t = w.terrain
    assert t.present and t.square_size == 8 and t.origin == (-1024.0, -1024.0)
    chunk = TerrainChunk()
    chunk.heights[17] = 40          # row 1, column 1 of the chunk
    chunk.materials[17] = 3
    chunk.holes[17] = 1
    w.apply(TerrainChunkReceived(2, 3, chunk))
    assert t.chunk_count == 1 and t.take_dirty() == [(2, 3)] and t.take_dirty() == []
    assert t.height(2 * 16 + 1, 3 * 16 + 1) == 5.0       # 8 wire units per metre
    assert t.material(33, 49) == 3 and t.is_hole(33, 49) is True
    assert t.height(0, 0) is None and t.height(256, 0) is None and t.height(-1, 0) is None


def test_text_materials_and_close():
    w = World()
    w.apply(TextChannelMessage(TextMessage("", "setmaterials", "", b"grass,rock,,sand")))
    assert w.materials == ["grass", "rock", "sand"]
    w.apply(Disconnected("bye"))
    assert w.closed_reason == "bye" and not w.connected


def _fresh_link():
    link = Link3D("guest", password="pw")
    link.start(0.0)
    link.poll(0.0)
    link.datagram_received(VECTORS["challenge_response_digest_00_0f"], 0.01)
    link.poll(0.01)
    link.datagram_received(VECTORS["connect_accept_full_276B"], 0.02)
    return link


def test_recorded_session_fills_the_world():
    link = _fresh_link()
    for n, name in enumerate(SERVER_SESSION):
        link.datagram_received(VECTORS[name], 1.0 + n)
    w = World()
    for ev in link.drain_events():
        w.apply(ev)
    assert w.connected and w.login_step == 6
    assert w.counts_by_class() == {"GameObject": 1, "Sun": 1}
    assert w.sun.name == "Sun" and w.sun.init
    assert w.control_index == 1 and w.control_class == "GameObject"
    assert w.control_object.name == "G3DPlayer_lab" and w.own_position == (0.0, 0.0, 1.0)
    assert w.server_time_ms == 1180


# -- scripted fake server ------------------------------------------------------------

class FakeServer:
    """The server side of the recorded session on a loopback socket, driven by poll()."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.client = None
        self.sent_session = False
        self.log = []

    def poll(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except BlockingIOError:
                return
            self.client = addr
            first = data[0]
            if first & 1 == 0 and first == 0x1A:
                self.log.append("challenge")
                self.sock.sendto(VECTORS["challenge_response_digest_00_0f"], addr)
            elif first & 1 == 0 and first == 0x20:
                self.log.append("connect")
                self.sock.sendto(VECTORS["connect_accept_full_276B"], addr)
            elif first & 1 and not self.sent_session:  # the client's first data packet
                self.log.append("data")
                self.sent_session = True
                for name in SERVER_SESSION:
                    self.sock.sendto(VECTORS[name], addr)

    def close(self):
        self.sock.close()


class Ticker:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.01
        return self.t


def _drive(server, step, done, rounds=3000):
    for _ in range(rounds):
        step()
        server.poll()
        if done():
            return True
        time.sleep(0.0005)
    return False


def test_transport_drives_the_recorded_handshake_and_ignores_strangers():
    server = FakeServer()
    stranger = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    link = Link3D("guest", password="pw")
    tr = UdpTransport(link, "127.0.0.1", server.port, clock=Ticker())
    try:
        tr.start()
        tr.step()                  # sends the challenge; the OS binds the socket now
        stranger.sendto(VECTORS["challenge_response_digest_00_0f"], ("127.0.0.1", tr.sock.getsockname()[1]))
        time.sleep(0.01)
        tr.step()
        assert tr.foreign == 1 and link.state is LinkState.CHALLENGING
        ok = _drive(server, tr.step, lambda: link.control_index == 1)
        assert ok, (server.log, link.state, link.stats)
        assert server.log[:3] == ["challenge", "connect", "data"]
        assert link.state is LinkState.CONNECTED and link.stats.internal_errors == 0
        assert tr.received >= 6 and tr.sent >= 4
    finally:
        tr.close()
        server.close()
        stranger.close()


def test_transport_resolves_once_and_filters_by_server_address():
    server = FakeServer()
    link = Link3D("guest")
    tr = UdpTransport(link, "127.0.0.1", server.port, clock=Ticker())
    try:
        assert tr.server == ("127.0.0.1", server.port)
        assert tr.step() == 0 and not tr.started
    finally:
        tr.close()
        server.close()


# -- session -------------------------------------------------------------------------

def test_udp_only_session_reaches_the_control_object():
    server = FakeServer()
    s = Session3D("127.0.0.1", server.port, udp_only=True, clock=Ticker())
    try:
        assert s.open() and s.udp_port == server.port and s.client is None
        assert _drive(server, s.step, lambda: s.control_seen)
        assert s.world.control_object.name == "G3DPlayer_lab"
        assert any("control object" in line for line in s.log)
        s.move_to((9.0, 8.0, 7.0))
        assert s.world.own_position == (9.0, 8.0, 7.0) and s.link.ghosts.get(1).state.position == (9.0, 8.0, 7.0)
        text = report(s)
        assert "terrain chunks: 0/256" in text and "ghost 1 GameObject" in text
    finally:
        s.close()
        server.close()


class FakeClient:
    """Just the parts of pyreborn.Client the session touches."""

    def __init__(self, host, port, version="2.22"):
        self.host, self.port, self.version = host, port, version
        self.connected = False
        self.login_args = None
        self.listeners = {}
        self.requested = []
        self.pending = set()
        self.disconnect_reason = ""

    def connect(self):
        self.connected = True
        return True

    def login(self, account, password, timeout=5.0):
        self.login_args = (account, password)
        return True

    def add_packet_listener(self, packet_id, fn):
        self.listeners[packet_id] = fn

    def update(self, timeout=0.0):
        return []

    def has_file(self, name):
        return False

    def is_file_pending(self, name):
        return name in self.pending

    def request_file(self, name):
        self.requested.append(name)
        self.pending.add(name)
        return True

    def disconnect(self):
        self.connected = False


def test_full_session_logs_in_as_5_12_links_on_port_plus_one_and_queues_assets():
    from pyreborn.versions import VERSIONS
    assert "5.12" in VERSIONS
    server = FakeServer()
    made = []

    def factory(host, port, version):
        made.append(FakeClient(host, port, version))
        return made[0]

    s = Session3D("127.0.0.1", server.port - 1, account="alice", password="pw", client_factory=factory,
                  clock=Ticker())
    try:
        assert s.open()
        c = made[0]
        assert (c.version, c.port, c.login_args) == ("5.12", server.port - 1, ("alice", "pw"))
        assert s.udp_port == server.port and 190 in c.listeners
        c.listeners[190](b"")
        assert s.serverlist_connected
        s._want_asset("sky_fr.png")
        for n in range(8):
            s._want_asset("tex%d.png" % n)
        s._want_asset("../etc/passwd")
        s._want_asset("tex0.png")             # duplicate
        s._pump_assets()
        assert len(c.requested) == 4          # at most four on the wire at once
        c.pending.clear()
        s._pump_assets()
        assert len(c.requested) == 8 and "../etc/passwd" not in s.assets_wanted
        assert _drive(server, s.step, lambda: s.control_seen)
        assert s.tcp_logged_in and s.world.login_step == 6
    finally:
        s.close()
        server.close()


def test_failed_tcp_login_stops_before_any_udp():
    class Refusing(FakeClient):
        def login(self, *a, **k):
            self.disconnect_reason = "bad password"
            return False

    s = Session3D("127.0.0.1", 1, client_factory=lambda h, p, version: Refusing(h, p, version))
    assert not s.open() and "bad password" in s.failure and s.transport is None


def test_import_does_not_pull_in_pygame():
    out = subprocess.run([sys.executable, "-c",
                          "import sys, pyreborn3d, pyreborn3d.bot; print('pygame' in sys.modules)"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


def test_headless_package_imports_no_graphics_libraries():
    code = ("import sys; sys.path.insert(0, %r); import pyreborn3d, pyreborn3d.bot, pyreborn3d.session; "
            "bad = [m for m in ('numpy', 'moderngl', 'glfw', 'pygame') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)" % str(Path(__file__).resolve().parents[2]))
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
