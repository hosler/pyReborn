"""Version profiles, auto-version re-login, account-in-use retry, the packets
that were unhandled, and the feature mask.

References are quoted next to each check: gs2lib IUtil.cpp (token table),
GServer-v2 origin/beta4 PlayerClient.cpp handleLogin, PlayerLogin.cpp
isOriginalClient, Server.cpp loadAllowedVersions, Player.cpp sendLogin, and
FourPlay TPlayer.cpp / TClient.cpp for the client side.
"""
import re
import struct
import zlib

import pytest

from pyreborn import features
from pyreborn.client import Client
from pyreborn.packet_codec.gameplay import (parse_server_warp,
                                            validate_server_warp_target)
from pyreborn.packets import PacketID
from pyreborn.protocol import Protocol
from pyreborn.version_negotiation import (choose_profile,
                                          parse_allowed_versions)
from pyreborn.versions import (VERSIONS, ClientType, profile_for,
                               resolve_version_key)

from .sibling_repos import WORKSPACE

# gs2lib IUtil.cpp clientVersions[] (non-empty rows), in table order.
REFERENCE_TOKENS = (
    "G2N15041",
    "GSERV007", "GSERV009", "GSERV011", "GSERV013", "GSERV014", "GSERV016",
    "GSERV018", "GNW20020", "GNW22030", "GNW13040", "GNW10050", "GNW21050",
    "GNW22060", "GNW02070", "GNW07080", "GNW12080", "GNW13110",
    "GNW24011", "GNW23021", "GNW15041", "GNW20041", "GNW06051", "GNW24061",
    "GNW03081", "GNW31101", "GNW01012", "GNW23012", "GNW30042", "GNW19052",
    "GNW20052", "GNW12102", "GNW22122", "GNW21033", "GNW15053", "GNW28063",
    "GNW01113", "GNW03014", "GNW14015", "GNW28015",
    "G3D16053", "G3D27063", "G3D03014",
    "G3D28095", "G3D09125", "G3D17026", "G3D26076", "G3D20126",
    "G3D22067", "G3D14097", "G3D26090",
    "G3D3007A", "G3D2505C", "G3D0311C", "G3D0511C",
    "G3D04048", "G3D18010", "G3D29090", "G3D2504D", "G3D2204D",
)


def test_one_profile_per_reference_token_in_order():
    tokens = [v.protocol_string for v in VERSIONS.values()]
    assert tuple(tokens) == REFERENCE_TOKENS
    assert [v.order for v in VERSIONS.values()] == list(range(len(VERSIONS)))
    assert all(len(t) == 8 for t in tokens)


def test_tokens_match_the_reference_source_when_present():
    source = (WORKSPACE / "GServer-v2/build/dependencies/fc/gs2lib-src/src/IUtil.cpp")
    if not source.is_file():
        pytest.skip("gs2lib source not checked out")
    text = source.read_text()
    block = text[text.index("clientVersions[]"):text.index("// CLVER_WORLDS")]
    found = re.findall(r'^\s*"([A-Z0-9]{8})",', block, re.M)
    assert tuple(found) == REFERENCE_TOKENS


@pytest.mark.parametrize("key,ctype,gen", [
    ("1.21", ClientType.TYPE_CLIENT, 2),
    ("1.391", ClientType.TYPE_CLIENT, 2),
    ("1.411", ClientType.TYPE_CLIENT, 3),
    ("2.17", ClientType.TYPE_CLIENT, 3),
    ("2.18", ClientType.TYPE_CLIENT, 3),
    ("2.19", ClientType.TYPE_CLIENT2, 4),
    ("2.21", ClientType.TYPE_CLIENT2, 4),
    ("2.22", ClientType.TYPE_CLIENT3, 5),
    ("3.041", ClientType.TYPE_CLIENT3, 5),
    ("4.208", ClientType.TYPE_CLIENT3, 5),
    ("6.037", ClientType.TYPE_CLIENT3, 5),
])
def test_type_and_cipher_follow_handle_login(key, ctype, gen):
    cfg = VERSIONS[key]
    assert (cfg.client_type, cfg.encryption_gen) == (ctype, gen)


OFF_BUILDS = ["4.0211", "4.034", "4.042", "4.110", "4.208", "5.07", "5.12"]


def test_partial_iteration_flag_marks_4_0211_to_5_12():
    marked = [k for k, v in VERSIONS.items() if not v.gen5_out_partial_iteration]
    assert marked == OFF_BUILDS


@pytest.mark.parametrize("key", [k for k, v in VERSIONS.items() if v.encryption_gen == 5])
def test_outbound_codec_flag_follows_the_profile(key):
    from pyreborn.protocol import Protocol as P
    p = P("h", 1, key)
    assert p.gen == 5
    assert p.codec.out_codec.allow_partial_iteration is (key not in OFF_BUILDS)
    assert p.codec.in_codec.allow_partial_iteration is True


def test_rc_and_nc_connections_keep_partial_iteration_on():
    from pyreborn.protocol import _gen5_codec
    for override in (ClientType.TYPE_RC, ClientType.TYPE_NC):
        codec = _gen5_codec(1, VERSIONS["5.12"], rc_nc=True)
        assert codec.out_codec.allow_partial_iteration is True
    assert _gen5_codec(1, VERSIONS["5.12"]).out_codec.allow_partial_iteration is False
    from pyreborn.protocol import Protocol as P
    p = P("h", 1, "5.12")
    p.client_type_override = ClientType.TYPE_NC
    p.gen = 5
    p.connected = False
    # connect() builds the codec from the override; exercise the same call
    assert _gen5_codec(1, p.version, p.client_type_override is not None
                       ).out_codec.allow_partial_iteration is True


def test_compressed_five_byte_frame_leaves_the_tail_clear_on_5_12():
    from pyreborn.protocol import _gen5_codec
    from reborn_protocol.encryption import CompressionType
    body = bytes([1, 2, 3, 4, 5])
    # Fixed cipher keys: Protocol() draws a random key, and for 1 key in 128
    # (108 on 6.037) the fifth keystream byte is 0, which leaves the tail
    # byte equal to the plaintext even when it is enciphered.
    for cipher_key in (1, 2, 77):
        for key, clear in (("5.12", True), ("6.037", False)):
            codec = _gen5_codec(cipher_key, VERSIONS[key]).out_codec
            codec.limit_from_type(CompressionType.ZLIB)
            out = codec.encrypt(body)
            assert out[:4] != body[:4]
            assert (out[4:] == body[4:]) is clear


def test_flags_by_build():
    assert [k for k, v in VERSIONS.items() if v.original_client][-1] == "1.411"
    assert not VERSIONS["2.17"].original_client      # isOriginalClient: <= 1.41
    assert not VERSIONS["2.052"].file_modtime and VERSIONS["2.1"].file_modtime
    assert VERSIONS["2.31"].shoot_version == 1 and VERSIONS["5.07"].shoot_version == 2
    assert VERSIONS["2.3"].precise_pos and not VERSIONS["2.22"].precise_pos
    assert not VERSIONS["3.041"].precise_pos and VERSIONS["4.0211"].precise_pos
    assert VERSIONS["nw_2.02"].colors_width == 8
    assert VERSIONS["6.037"].colors_width == 5


def test_resolution_by_alias_and_token():
    assert resolve_version_key("2.02r2") == "2.022"
    assert resolve_version_key("G3D0511C") == "6.037_linux"
    assert resolve_version_key("6.034/6.035") == "6.034"
    assert resolve_version_key("9.99") is None
    assert profile_for("1.41r1") is VERSIONS["1.411"]


class _Sock:
    def __init__(self):
        self.sent = b""

    def setblocking(self, _):
        pass

    def sendall(self, data):
        self.sent += data


def _login_bytes(version):
    proto = Protocol("h", 1, version)
    proto.socket = _Sock()
    assert proto.send_login("ab", "pw")
    raw = proto.socket.sent
    (length,) = struct.unpack(">H", raw[:2])
    return proto, zlib.decompress(raw[2:2 + length])


@pytest.mark.parametrize("key", list(VERSIONS))
def test_every_profile_builds_its_login_packet(key):
    cfg = VERSIONS[key]
    proto, body = _login_bytes(key)
    assert body[0] - 32 == cfg.client_type.value
    token = cfg.protocol_string.encode()
    if cfg.encryption_gen >= 3:
        # key byte first: how the server tells a GEN_3 login (handleLogin).
        assert body[2:10] == token
    else:
        assert body[1:9] == token
    assert proto.last_handshake_gen == cfg.encryption_gen
    assert proto.gen == cfg.encryption_gen
    assert type(proto.codec).__name__ == f"Gen{cfg.encryption_gen}Codec"


def test_session_state_follows_the_profile():
    from pyreborn.client_state import SessionState
    nw = SessionState("nw_2.02")
    assert nw.colors_len == 8 and nw.file_no_modtime is True   # table id 2, below 2.1
    old = SessionState("2.0")
    assert old.file_no_modtime is True and old.original_flow is False
    assert SessionState("1.33").original_flow is True
    assert SessionState("3.041").use_pixel_props is False
    assert SessionState("6.037").shoot_version == 2


# -- auto-version ------------------------------------------------------------

MSG = ("Your client version is not allowed on this server.\r"
       "Allowed: 2.22, 6.037 (Linux), 2.17 - 2.21, 6.034/6.035")


def test_parse_allowed_versions():
    keys = parse_allowed_versions(MSG)
    assert keys == ("2.22", "6.037_linux", "2.17", "2.18", "2.19", "2.2",
                    "2.21", "6.034")
    assert parse_allowed_versions("You have been banned.") is None
    assert parse_allowed_versions(
        "Your client version is not allowed on this server.\rAllowed: ") == ()


def test_choose_profile_prefers_supported_builds():
    assert choose_profile(("2.22", "6.037_linux"), "2.17") == "6.037_linux"
    assert choose_profile(("2.22", "2.17"), "2.22") == "2.17"
    assert choose_profile(("worlds", "5.12"), "2.22") == "5.12"
    assert choose_profile((), "2.22") is None
    assert choose_profile(("2.22",), "2.22") is None


def _stub_connection(client, replies):
    """connect() succeeds; each _login_wait pops one scripted outcome:
    (ok, reason)."""
    versions = []

    def connect():
        client._protocol.connected = True
        versions.append(client.version)
        return True

    def login_wait(user, pw, timeout):
        ok, reason = replies.pop(0)
        client.disconnect_reason = reason
        client._authenticated = ok
        if not ok:
            client._protocol.connected = False
        return ok

    client.connect = connect
    client._login_wait = login_wait
    client._protocol.connected = True
    return versions


def test_login_retries_once_under_an_allowed_profile():
    client = Client("h", 1, "2.17", auto_version=True)
    seen = _stub_connection(client, [(False, MSG), (True, "")])
    assert client.login("a", "b") is True
    assert client.version == "6.037_linux"
    assert client._protocol.version is VERSIONS["6.037_linux"]
    assert client.session.use_pixel_props is True and seen == ["6.037_linux"]


def test_version_retry_is_single_shot():
    client = Client("h", 1, "2.17", auto_version=True)
    _stub_connection(client, [(False, MSG), (False, MSG)])
    assert client.login("a", "b") is False
    assert client.version == "6.037_linux"       # no third attempt


def test_auto_version_is_off_by_default():
    client = Client("h", 1, "2.17")
    seen = _stub_connection(client, [(False, MSG)])
    assert client.login("a", "b") is False
    assert client.version == "2.17" and seen == []


def test_auto_version_never_lowers_the_cipher_generation_unless_allowed():
    msg = "Your client version is not allowed on this server.\rAllowed: 1.21"
    client = Client("h", 1, "6.037", auto_version=True)
    seen = _stub_connection(client, [(False, msg)])
    assert client.login("a", "b") is False and seen == []
    client = Client("h", 1, "6.037", auto_version=True, allow_cipher_downgrade=True)
    seen = _stub_connection(client, [(False, msg), (True, "")])
    assert client.login("a", "b") is True and client.version == "1.21"


def test_auto_version_skips_rc_and_nc():
    client = Client("h", 1, "2.17", auto_version=True)
    client._protocol.client_type_override = ClientType.TYPE_NC
    seen = _stub_connection(client, [(False, MSG)])
    assert client.login("a", "b") is False and seen == []
    assert client.version == "2.17"


def test_disconnect_during_the_in_use_wait_stops_the_retry():
    client = Client("h", 1, "6.037")
    client.retry_account_in_use = True
    seen = _stub_connection(client, [(False, IN_USE), (True, "")])
    client._account_retry_sleep = lambda delay: client.disconnect()
    assert client.login("a", "b") is False
    assert seen == []                    # no fresh connect after the cancel


def test_decrypt_keys_are_capped():
    from pyreborn.handlers.server_misc import MAX_DECRYPT_KEYS
    c = _client()
    for i in range(MAX_DECRYPT_KEYS + 20):
        name = f"f{i}".encode()
        c._handle_packet(PacketID.PLO_FILEDECRYPTKEY,
                         bytes([len(name) + 32]) + name + bytes([32])
                         + b"\x20\x20\x20\x20\x21" * 2)
    assert len(c.file_decrypt_keys) == MAX_DECRYPT_KEYS
    assert f"f{MAX_DECRYPT_KEYS + 19}" in c.file_decrypt_keys


def test_refusal_does_not_report_a_lost_session():
    client = Client("h", 1, "2.17", auto_version=True)
    lost = []
    client.on_disconnect = lost.append
    client._logging_in = True
    client._protocol.disconnect = lambda: None
    from pyreborn.handlers.session import handle_disc_message
    handle_disc_message(client, MSG.encode("latin-1"))
    assert lost == []


# -- account already in use -------------------------------------------------

IN_USE = "Account is already in use."


def test_account_in_use_retry_is_opt_in():
    client = Client("h", 1, "6.037")
    sleeps = []
    client._account_retry_sleep = sleeps.append
    _stub_connection(client, [(False, IN_USE)])
    assert client.login("a", "b") is False and sleeps == []


def test_account_in_use_backoff_is_bounded():
    client = Client("h", 1, "6.037")
    client.retry_account_in_use = True
    sleeps = []
    client._account_retry_sleep = sleeps.append
    _stub_connection(client, [(False, IN_USE)] * 6)
    assert client.login("a", "b") is False
    assert sleeps == [1, 2, 4, 8, 16]


def test_account_in_use_recovers():
    client = Client("h", 1, "6.037")
    client.retry_account_in_use = True
    sleeps = []
    client._account_retry_sleep = sleeps.append
    _stub_connection(client, [(False, IN_USE), (False, IN_USE), (True, "")])
    assert client.login("a", "b") is True and sleeps == [1, 2]


# -- previously unhandled packets ---------------------------------------------

class _Out:
    def __init__(self):
        self.sent = []

    def send_packet(self, pid, data=b"", append_newline=True):
        self.sent.append((int(pid), bytes(data)))
        return True


def _client():
    client = Client("h", 1, "6.037")
    client._protocol = _Out()
    return client


def _g(n):
    return bytes([n + 32])


def test_admin_message():
    c = _client()
    got = []
    c.on_admin_message = lambda t, x: got.append((t, x))
    c._handle_packet(PacketID.PLO_RC_ADMINMESSAGE,
                     b"Server message:\xa7Too long\n")
    assert got == [("Server message:", "Too long")]
    assert c.admin_messages == got


def test_text_and_flag_packets():
    c = _client()
    c._handle_packet(PacketID.PLO_UPGRADEURL, b"https://x.example/up\n")
    c._handle_packet(PacketID.PLO_GHOSTTEXT, b"ghost")
    assert (c.upgrade_url, c.ghost_text) == ("https://x.example/up", "ghost")
    c._handle_packet(PacketID.PLO_PLAYERNOUDP, bytes([32, 37]) + _g(1))
    assert c.no_udp_players == {5}
    c._handle_packet(PacketID.PLO_PLAYERNOUDP, bytes([32, 37]) + _g(0))
    assert c.no_udp_players == set()
    c._handle_packet(PacketID.PLO_SERVEROPTIONS, bytes([32, 32, 32, 32, 37]))
    assert c.server_options == 5


def test_ping_and_process_query_replies():
    c = _client()
    c._handle_packet(PacketID.PLO_PING, _g(0) + bytes([32 + 1, 32 + 5]))
    assert c._protocol.sent == [(PacketID.PLI_PONG, _g(1) + bytes([33, 37]))]
    c._handle_packet(PacketID.PLO_PING, _g(1) + bytes([32, 32 + 9]))
    assert c.ping_value == 9
    c._protocol.sent.clear()
    c._handle_packet(PacketID.PLO_HASPROCESSRUNNING, b"\x20notepad\n")
    assert c._protocol.sent == [(PacketID.PLI_PROCESSRUNNING, _g(0))]


def test_request_packets_are_surfaced_not_acted_on():
    c = _client()
    shots, dls, keys = [], [], []
    c.on_screenshot_request = shots.append
    c.on_http_download = lambda f, u: dls.append((f, u))
    c.on_file_decrypt_key = lambda *a: keys.append(a)
    c._handle_packet(PacketID.PLO_TAKESCREENSHOT, b"shot.png")
    name, url = b"a.png", b"http://h/a.png"
    c._handle_packet(PacketID.PLO_HTTPDOWNLOAD,
                     bytes([32] * 5) + _g(len(name)) + name
                     + _g(len(url)) + url)
    f = b"x.gpake"
    c._handle_packet(PacketID.PLO_FILEDECRYPTKEY,
                     _g(len(f)) + f + _g(0) + bytes([32, 32, 32, 32, 33])
                     + bytes([32, 32, 32, 32, 34]))
    assert shots == ["shot.png"] and dls == [("a.png", "http://h/a.png")]
    assert keys == [("x.gpake", 0, 1, 2)]
    assert c.file_decrypt_keys == {"x.gpake": (0, 1, 2)}
    assert c._protocol.sent == []


def test_rc_only_ids_are_named_ignores():
    from pyreborn.handlers import PACKET_HANDLERS
    for pid in (67, 74):
        assert pid in PACKET_HANDLERS
    _client()._handle_packet(67, b"Welcome")


# -- feature mask -------------------------------------------------------------

def test_feature_mask_default_and_lay_predicate():
    c = _client()
    assert c.enabled_features == features.ALL_FEATURES == 0xFFFF
    assert c.can_lay_items() is True
    c.update_features(0x10, 0)
    assert c.can_lay_items() is False
    c.enable_features(0x10)
    assert c.can_lay_items() is True
    c.enable_features(0xFFEF)
    assert c.can_lay_items() is False


def test_feature_mask_resets_per_session():
    c = _client()
    c.enable_features(0)
    c._protocol.connect = lambda: True
    c.connect()
    assert c.enabled_features == 0xFFFF


# -- server warp ----------------------------------------------------------------

def test_server_warp_needs_four_fields():
    full = parse_server_warp(b'"Srv","Srv Display","10.0.0.2","14902"')
    assert full['field_count'] == 4
    assert validate_server_warp_target(full)['port'] == 14902
    short = parse_server_warp(b'"Srv","Srv Display","10.0.0.2"')
    assert validate_server_warp_target(short) is None
