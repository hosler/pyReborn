"""GS1 hidesword and spyfire in the client engine.

hidesword: TInitStatics.cpp:3441-3445 (clamp 0..10 s, x60 ticks, +0.5),
TPlayer.cpp:7305-7306 (countdown), :2717-2718 (STATUS bit 0x20), :3945 (sword
drawn hidden). spyfire: TInitStatics.cpp:3934-3952, TServerLevel.cpp:1654-1673,
TClient.cpp:763-776 (PLI_FIRESPY byte).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from reborn_protocol import PLSTATUS
from pyreborn.explosions import spy_cells, spy_origin
from pyreborn.packets import PacketID
from test_gs1_combat_family import _fake_connected_client, _npc_gs1, _sent


def test_hidesword_sets_bit_0x20_and_tells_the_server():
    client = _fake_connected_client()
    client.player.status = 0
    gs1 = _npc_gs1(client, 5, "if (playertouchsme) { hidesword 2; }")
    gs1.trigger_npc_event(5, "playertouchsme")
    assert client.player.status & PLSTATUS.HIDESWORD == 0x20
    (payload,) = _sent(client, PacketID.PLI_PLAYERPROPS)
    assert payload[0] == 18 + 32 and payload[1] - 32 == 0x20


def test_hidesword_clamps_and_converts_like_the_reference():
    client = _fake_connected_client()
    now = client.clock.sim_now()
    client.hide_sword(99.0)
    assert 10.0 < client.hide_sword_until - now <= 10.1
    client.player.status = 0
    client.hide_sword(-1.0)
    assert 0.0 < client.hide_sword_until - client.clock.sim_now() <= 2 / 60.0
    assert client.hide_sword("junk") is False


def test_hidesword_expires_and_damage_does_not_end_it():
    client = _fake_connected_client()
    client.player.status = 0
    client.player.hearts = 3.0
    client.hide_sword(5.0)
    client.player.hearts = 1.0
    client._tick_hide_sword()
    assert client.player.status & PLSTATUS.HIDESWORD
    client.hide_sword_until = client.clock.sim_now() - 1.0
    client._tick_hide_sword()
    assert not client.player.status & PLSTATUS.HIDESWORD
    assert client.hide_sword_until == 0.0


def test_hidesword_is_independent_of_hideplayer():
    client = _fake_connected_client()
    client.player.status = 0
    client.hide_player(5.0)
    client.hide_sword(5.0)
    assert client.player.status == PLSTATUS.HIDDEN | PLSTATUS.HIDESWORD
    client.hide_sword_until = client.clock.sim_now() - 1.0
    client._tick_hide_sword()
    assert client.player.status == PLSTATUS.HIDDEN


@pytest.mark.parametrize("direction,origin", [
    (0, (10.5, 8.5 + 0.0)), (1, (8.0, 10.2)), (2, (10.5, 12.2)), (3, (13.0, 10.2))])
def test_spy_origin_is_spyd_ahead_of_the_player(direction, origin):
    # (x + 0.5 + spyd.x, y + 1.0 + spyd.y), spyd from TInitStatics.cpp:1153
    got = spy_origin(10.0, 10.0, direction)
    assert got == pytest.approx(origin)


def test_spy_cells_are_one_arm_with_the_etypes_rows():
    # TServerLevel.cpp:73-78 etypes[direction] = start, middle, tip
    cells = spy_cells(10.0, 20.0, 3, 3)
    assert [(c.x, c.y, c.sprite_row) for c in cells] == [
        (10.0, 20.0, 2), (12.0, 20.0, 7), (14.0, 20.0, 7), (16.0, 20.0, 8)]
    up = spy_cells(10.0, 20.0, 0, 1)
    assert [(c.x, c.y, c.sprite_row) for c in up] == [
        (10.0, 20.0, 6), (10.0, 18.0, 0)]


def test_spyfire_places_cells_sends_firespy_and_reports_radius_and_kind():
    client = _fake_connected_client()
    client.player.x, client.player.y, client.player.direction = 30.0, 30.0, 3
    gs1 = _npc_gs1(client, 5, "if (playertouchsme) { spyfire 2,1; }")
    gs1.trigger_npc_event(5, "playertouchsme")
    (payload,) = _sent(client, PacketID.PLI_FIRESPY)
    assert payload == bytes([32 + 1 + 2 * 8])      # kind + radius*8
    x0, y0 = spy_origin(30.0, 30.0, 3)
    assert [(e['x'], e['y'], e['sprite_row']) for e in client.active_explosions] == [
        (x0, y0, 2), (x0 + 2, y0, 7), (x0 + 4, y0, 8)]
    assert all(e['type'] == 1 for e in client.active_explosions)


def test_spyfire_wire_byte_matches_the_server_split():
    """GServer msgPLI_FIRESPY: power = low 3 bits, length = the rest."""
    client = _fake_connected_client()
    client.spy_fire(5, 6)
    (payload,) = _sent(client, PacketID.PLI_FIRESPY)
    value = payload[0] - 32
    assert (value & 7, value >> 3) == (6, 5)


# -- incoming PLO_FIRESPY ----------------------------------------------------

from .test_lift_oracle import game  # noqa: F401,E402


def test_incoming_firespy_makes_the_spy_explosion_cells_not_a_projectile(game):
    """TClient.cpp:3753-3772: the other player's position + facing, radius =
    power >> 3, type = power % 8; the old fireball projectile is gone."""
    game.client.players[8] = {'x': 20.0, 'y': 12.0, 'direction': 3}
    game.active_projectiles.clear()
    game.client.on_firespy({'owner_id': 8, 'power': 1, 'length': 2})
    x0, y0 = spy_origin(20.0, 12.0, 3)
    assert [(e['x'], e['y'], e['sprite_row']) for e in game.client.active_explosions] == [
        (x0, y0, 2), (x0 + 2, y0, 7), (x0 + 4, y0, 8)]
    assert all(e['type'] == 1 for e in game.client.active_explosions)
    assert game.active_projectiles == []


def test_incoming_firespy_from_an_unknown_player_is_ignored(game):
    game.client.on_firespy({'owner_id': 99, 'power': 1, 'length': 2})
    assert not game.client.active_explosions


def test_incoming_firespy_facing_up_is_not_defaulted_to_down(game):
    game.client.players[8] = {'x': 20.0, 'y': 12.0, 'direction': 0}
    game.client.on_firespy({'owner_id': 8, 'power': 0, 'length': 1})
    x0, y0 = spy_origin(20.0, 12.0, 0)
    assert (game.client.active_explosions[0]['x'],
            game.client.active_explosions[0]['y']) == (x0, y0)
