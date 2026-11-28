"""PLI_SHOOT / PLI_SHOOT2 builders and the PLO_SHOOT / PLO_SHOOT2 parser.

Reader mirrors GServer-v2 PlayerClientPackets.cpp msgPLI_SHOOT (:1329) and
msgPLI_SHOOT2 (origin/beta4 player/packets/PlayerClientPackets.cpp:1389-1415,
upstream 85cb534c): x/y/z and gravity are X2-form gshorts (|v|<<1 | sign) in
level-local pixels / tiles*256, then gmapx/gmapy, sangle 0..220 = 0..2*pi,
sanglez 110 = flat.
"""
import math

import pytest

from pyreborn.packets import PacketID
from pyreborn.packets import PacketReader
from pyreborn.packet_codec.gameplay import build_shoot, build_shoot_v1
from pyreborn.packet_codec.player import parse_shoot


def decode_v2(data):
    r = PacketReader(data)
    x, y, z = (round(r.read_position2() * 16) for _ in range(3))
    ox, oy = r.read_byte() - 32, r.read_byte() - 32
    sangle, sanglez, power = (r.read_gchar() for _ in range(3))
    gravity = round(r.read_position2() * 16)
    gani = r.read_gstring_short()
    r.read_gchar()
    return dict(x=x, y=y, z=z, ox=ox, oy=oy, sangle=sangle, sanglez=sanglez,
                power=power, gravity=gravity, gani=gani, params=r.remaining())


def decode_v1(data):
    r = PacketReader(data)
    r.read_gint3()
    x, y, z = r.read_gchar(), r.read_gchar(), r.read_gchar()
    sangle, sanglez, power = (r.read_gchar() for _ in range(3))
    gani = r.read_gstring()
    return dict(x=x, y=y, z=z, sangle=sangle, sanglez=sanglez, power=power,
                gani=gani)


# pi/2 up, pi left, -pi/2 down, 0 right on the 220-step circle
ANGLES = [(math.pi / 2, 55), (math.pi, 110), (-math.pi / 2, 165), (0, 0)]


@pytest.mark.parametrize("angle,byte", ANGLES)
def test_v2_angle_bytes(angle, byte):
    assert decode_v2(build_shoot(5, 6, 0, angle, 20))['sangle'] == byte


@pytest.mark.parametrize("angle,byte", ANGLES)
def test_v1_angle_bytes(angle, byte):
    assert decode_v1(build_shoot_v1(5, 6, 0, angle, 20))['sangle'] == byte


def test_flat_shot_zangle_is_110():
    assert decode_v2(build_shoot(5, 6, 0, 0, 20))['sanglez'] == 110
    assert decode_v1(build_shoot_v1(5, 6, 0, 0, 20))['sanglez'] == 110


def test_zangle_extremes():
    assert decode_v2(build_shoot(0, 0, 0, 0, 1, zangle=math.pi / 2))['sanglez'] == 220
    assert decode_v2(build_shoot(0, 0, 0, 0, 1, zangle=-math.pi / 2))['sanglez'] == 0


def test_power_clamp_220():
    assert decode_v2(build_shoot(0, 0, 0, 0, 500))['power'] == 220
    assert decode_v2(build_shoot(0, 0, 0, 0, 150))['power'] == 150
    assert decode_v2(build_shoot(0, 0, 0, 0, -4))['power'] == 0
    assert decode_v1(build_shoot_v1(0, 0, 0, 0, 500))['power'] == 220


def test_v2_fields_roundtrip():
    d = decode_v2(build_shoot(3, 4, 0, 0, 7, gani="fireball", params="a,b", gravity=2))
    assert (d['x'], d['y'], d['z']) == (48, 64, 0)
    assert (d['ox'], d['oy'], d['gravity']) == (0, 0, 512)
    assert d['gani'] == b"fireball" or d['gani'] == "fireball"


def test_v2_exact_bytes():
    """Hand-built layout: x=3 tiles -> 48px -> 96 -> bytes 32+0,32+96; negative
    y sets the low bit; gravity 2 tiles -> 512 -> 1024 -> (8, 0)."""
    data = build_shoot(3, -1, 0, 0, 7, gani="ab", params="p", gravity=2,
                       map_x=2, map_y=5)
    assert data == (bytes([32, 32 + 96]) + bytes([32, 32 + 33]) + bytes([32, 32])
                    + bytes([34, 37]) + bytes([32, 142, 39])
                    + bytes([32 + 8, 32]) + bytes([32, 34]) + b"ab"
                    + bytes([33]) + b"p")


def test_v2_negative_and_map_roundtrip():
    d = decode_v2(build_shoot(-2.5, 10, 0, 0, 1, map_x=3, map_y=4))
    assert d['x'] == -40 and d['y'] == 160 and (d['ox'], d['oy']) == (3, 4)


def test_client_shoot_sends_local_pixels_and_segment(make_client):
    client = make_client(player_xy=(70.0, 10.0))
    client.player.x, client.player.y, client.player.direction = 70.0, 10.0, 3
    before = len(client._protocol.sent)
    assert client.shoot(3)
    data = [d for pid, d in client._protocol.sent[before:]
            if pid == PacketID.PLI_SHOOT2][0]
    d = decode_v2(data)
    assert (d['x'], d['y']) == (6 * 16, 160) and (d['ox'], d['oy']) == (1, 0)


@pytest.mark.parametrize("direction,byte", [(0, 55), (1, 110), (2, 165), (3, 0)])
def test_client_direction_mapping(make_client, direction, byte):
    client = make_client(player_xy=(10.0, 10.0))
    client.player.x, client.player.y, client.player.direction = 10.0, 10.0, 2
    before = len(client._protocol.sent)

    assert client.shoot(direction)

    shots = [data for pid, data in client._protocol.sent[before:]
             if pid == PacketID.PLI_SHOOT2]
    assert len(shots) == 1
    assert decode_v2(shots[0])['sangle'] == byte


def _relay_v2(x, y, angle, power, gani, params, gravity, mx, my):
    """PLO_SHOOT2 body after the shooter id, as constructShootV2 writes it
    (Player.cpp:259-282): gani and params lengths are ONE gchar each."""
    from pyreborn.packet_codec.gameplay import _pixel_x2, _shoot_angle_byte
    return (_pixel_x2(x * 16) + _pixel_x2(y * 16) + _pixel_x2(0)
            + bytes([32 + mx, 32 + my, 32 + _shoot_angle_byte(angle), 32 + 110,
                     32 + power]) + _pixel_x2(gravity * 256)
            + bytes([32 + len(gani)]) + gani.encode() + bytes([32 + len(params)])
            + params.encode())


def test_parse_shoot_v2_fields():
    body = b"\x20\x21" + _relay_v2(3, 4, math.pi / 2, 44, "arrow", "p", 2, 1, 0)
    info = parse_shoot(body, v2=True)
    assert info['shooter'] == 1
    assert (info['map_x'], info['map_y'], info['gravity']) == (1, 0, 2.0)
    assert (info['sangle'], info['sanglez'], info['power']) == (55, 110, 44)
    assert info['gani'] == "arrow" and info['params'] == "p"
    assert (info['x'], info['y']) == (3.0, 4.0)


def test_parse_shoot_v1_fields():
    body = b"\x20\x21" + build_shoot_v1(3, 4, 0, math.pi, 44, gani="arrow", params="p")
    info = parse_shoot(body, v2=False)
    assert (info['sangle'], info['sanglez'], info['power']) == (110, 110, 44)
    assert info['gani'] == "arrow" and (info['x'], info['y']) == (3.0, 4.0)


def test_packetid_alias_names_resolve():
    from pyreborn.packet_codec.common import PacketID
    assert PacketID.PLO_SHOWIMG == PacketID.PLO_SHOWIMGPLAYER == 32
    assert PacketID.PLO_SHOWIMGNPC == 166


def _v1_xyz(**kw):
    d = build_shoot_v1(kw.pop('x', 0), kw.pop('y', 0), kw.pop('z', 0), 0, 1)
    return d[3], d[4], d[5]


def test_v1_negative_position_is_a_signed_byte_not_a_wrap():
    # the server reads 8 * (signed char)(byte - 32): -2 tiles = -4 units = byte 28
    assert _v1_xyz(x=-2)[0] == 28
    assert _v1_xyz(y=-2)[1] == 28


def test_v1_zero_and_maximum_and_clamps():
    assert _v1_xyz() == (32, 32, 32 + 50)            # z biased +50
    assert _v1_xyz(x=47.5)[0] == 32 + 95             # +95 units, the top
    assert _v1_xyz(x=200)[0] == 32 + 95              # clamped, no wrap
    assert _v1_xyz(x=-100)[0] == 0                   # -32 units, the bottom
    assert _v1_xyz(x=-11)[0] == 32 - 21              # -22 would be a newline
    assert _v1_xyz(z=-100)[2] == 0 and _v1_xyz(z=100)[2] == 32 + 95


def test_parse_shoot_v1_reads_server_clamped_negatives_as_zero():
    body = (b"\x20\x21" + bytes([32, 32, 32]) + bytes([32 + 40, 255, 32 + 50])
            + bytes([32, 32 + 110, 32 + 1, 32, 32]))
    info = parse_shoot(body, v2=False)
    assert (info['x'], info['y']) == (20.0, 0.0)
