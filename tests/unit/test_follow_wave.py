"""Feature mask hooks, level-entry packet, wide rupee prop, sparring flag and
the rest of the follow-up batch. References sit next to each check."""

from types import SimpleNamespace

import pytest

from pyreborn import features
from pyreborn.client import Client
from pyreborn.gs1_client import ClientGS1
from pyreborn.gs2_client import ClientGS2
from pyreborn.packet_codec.common import parse_player_props
from pyreborn.packets import PacketID
from pyreborn.sparring import is_sparring_script, level_is_sparring
from pyreborn.versions import VERSIONS, profile_for
from reborn_protocol import PLPROP, PLSTATUS
from reborn_protocol.props import PLAYER_PROPS, encode_value


class _Out:
    connected = True

    def __init__(self):
        self.sent = []

    def send_packet(self, pid, data=b"", append_newline=True):
        self.sent.append((int(pid), bytes(data)))
        return True


def _client():
    client = Client("h", 1, "6.037")
    client._protocol = _Out()
    client._authenticated = True
    return client


def _run_gs1(client, source):
    gs1 = ClientGS1(client)
    client.npcs[1] = {'x': 0.0, 'y': 0.0}
    gs1.load_script('npc_1', source, npc_id=1)
    gs1.trigger_npc_event(1, 'created')


# -- feature mask (TInitStatics.cpp:3225-3290) -----------------------------

def test_gs1_enablefeatures_replaces_the_mask():
    c = _client()
    _run_gs1(c, "if (created) { enablefeatures 0x10C0+0x200+0x10; }")
    assert c.session.enabled_features == 0x10C0 + 0x200 + 0x10
    assert c.can_lay_items() is True
    _run_gs1(c, "if (created) { enablefeatures 0x20; }")
    assert c.can_lay_items() is False and c.feature_enabled(features.FEATURE_CYCLE_WEAPONS)


@pytest.mark.parametrize("off,on,bit", [
    ("disablemap", "enablemap", 1),
    ("disablepause", "enablepause", 2),
    ("disableselectweapons", "enableselectweapons", 4),
])
def test_gs1_bit_helpers(off, on, bit):
    c = _client()
    _run_gs1(c, f"if (created) {{ {off}; }}")
    assert c.session.enabled_features == 0xFFFF & ~bit
    _run_gs1(c, f"if (created) {{ {on}; }}")
    assert c.session.enabled_features == 0xFFFF


def test_disablepause_ends_a_pause_in_progress():
    c = _client()
    c.player.status |= PLSTATUS.PAUSED
    _run_gs1(c, "if (created) { disablepause; }")
    assert not c.player.status & PLSTATUS.PAUSED
    assert c._protocol.sent and c._protocol.sent[-1][0] == int(PacketID.PLI_PLAYERPROPS)


def test_gs2_builtins_reach_the_same_mask():
    c = _client()
    rt = ClientGS2(c)
    rt.host.call_builtin(None, "enablefeatures", [0x30], obj=None)
    assert c.session.enabled_features == 0x30
    rt.host.call_builtin(None, "enableselectweapons", [], obj=None)
    assert c.session.enabled_features == 0x34
    rt.host.call_builtin(None, "disableselectweapons", [], obj=None)
    assert c.session.enabled_features == 0x30


def test_giveaway_select_needs_the_lay_item_bit(make_game):
    game = make_game(player_xy=(10.0, 10.0))
    game.player_rupees = 40
    game.client.player.rupees = 40
    game.client.enable_features(0xFFFF & ~features.FEATURE_LAY_ITEM)
    game._giveaway_select()
    assert game._giveaway_item is None
    game.client.enable_features(0xFFFF)
    game._giveaway_select()
    assert game._giveaway_item == 0


def test_cycle_weapon_and_pause_gates(make_game):
    from pyreborn.pausing import toggle_pause
    game = make_game(player_xy=(10.0, 10.0))
    game.client.update_features(features.FEATURE_PAUSE, 0)
    toggle_pause(game)
    assert not game.client.player.status & PLSTATUS.PAUSED
    game.client.update_features(0, features.FEATURE_PAUSE)
    toggle_pause(game)
    assert game.client.player.status & PLSTATUS.PAUSED
    # Leaving a pause is never gated.
    game.client.update_features(features.FEATURE_PAUSE, 0)
    toggle_pause(game)
    assert not game.client.player.status & PLSTATUS.PAUSED
    calls = []
    game.inventory_ui.cycle_weapon = lambda weapons, direction=1: calls.append(1)
    game.client.update_features(features.FEATURE_CYCLE_WEAPONS, 0)
    game._cycle_weapon()
    assert calls == []
    game.client.update_features(0, features.FEATURE_CYCLE_WEAPONS)
    game._cycle_weapon()
    assert calls == [1]


# -- version flags ---------------------------------------------------------

def test_classic_tileset_flag_follows_the_2d_line():
    assert profile_for("2.22").classic_tileset is True
    assert profile_for("1.411").classic_tileset is True
    assert profile_for("6.037").classic_tileset is False
    assert profile_for("3.0").classic_tileset is False
    assert profile_for("nw_2.02").classic_tileset is False
    assert [k for k, v in VERSIONS.items() if v.classic_tileset][-1] == "2.31"


# -- admin message in the game ----------------------------------------------

def test_admin_message_lands_in_chat(make_game):
    game = make_game(player_xy=(10.0, 10.0))
    before = len(game.chat.messages)
    game.client._handle_packet(PacketID.PLO_RC_ADMINMESSAGE, b"Notice\xa7Restart soon\n")
    assert game.chat.messages[before:] == ["[server] Notice: Restart soon"]


# -- PLI_ENTERLEVEL (TClient.cpp:4209) -------------------------------------

def test_enter_level_is_sent_once_per_level_after_the_board_arrives():
    c = _client()
    c._current_level_name = "a.nw"
    c._announce_level_entry()
    assert c._protocol.sent == []          # no board yet
    c.levels["a.nw"] = [0] * 4096
    c._announce_level_entry()
    c._announce_level_entry()
    assert c._protocol.sent == [(int(PacketID.PLI_ENTERLEVEL), bytes([33]))]
    c._current_level_name = "b.nw"
    c._awaiting_warp_confirm = "b.nw"
    c.levels["b.nw"] = [0] * 4096
    c._announce_level_entry()              # warp not confirmed yet
    assert len(c._protocol.sent) == 1
    c._awaiting_warp_confirm = ""
    c._announce_level_entry()
    assert len(c._protocol.sent) == 2


# -- GRALATS2 (prop 83) ------------------------------------------------------

def test_prop_83_overrides_prop_3():
    data = (bytes([3 + 32]) + encode_value(PLAYER_PROPS[3], 2097151)
            + bytes([83 + 32]) + encode_value(PLAYER_PROPS[83], 123456789))
    assert parse_player_props(data)['rupees'] == 123456789


def test_wide_rupee_count_is_sent_with_prop_83():
    c = _client()
    assert c._send_appearance_prop(PLPROP.RUPEESCOUNT, 5000)
    small = c._protocol.sent[-1][1]
    assert small[0] == 3 + 32 and len(small) == 4
    assert c._send_appearance_prop(PLPROP.RUPEESCOUNT, 1_500_000_000)
    wide = c._protocol.sent[-1][1]
    assert wide[0] == 3 + 32 and wide[4] == PLPROP.GRALATS2 + 32
    parsed = parse_player_props(wide)
    assert parsed['rupees'] == 999_999_999


# -- WARPFAILED, LOADGANI, headered bytecode ---------------------------------

def test_warp_failed_matches_the_requested_name_in_any_case():
    c = _client()
    c._awaiting_warp_confirm = "House.nw"
    c._warp_fallback = ("old.nw", 5.0, 6.0)
    c._current_level_name = "House.nw"
    c._handle_packet(PacketID.PLO_WARPFAILED, b"house.nw")
    assert c._awaiting_warp_confirm == "" and c._current_level_name == "old.nw"


def test_bare_loadgani_reply_is_accepted():
    c = _client()
    c._handle_packet(PacketID.PLO_LOADGANI, bytes([32 + 4]) + b"idle")
    assert c.gani_setbackto["idle"] == ""


def test_headered_bytecode_layout():
    # {140}{GSHORT header_len}{CSV header}{bytecode} (Weapon.cpp:212-213).
    from pyreborn.packet_codec.files import parse_npcweaponscript
    header = b"weapon,Bomber,1,key"
    body = bytes([0, 1, 2, 250])
    packet = bytes([(len(header) >> 7) + 32, (len(header) & 127) + 32]) + header + body
    info = parse_npcweaponscript(packet)
    assert (info['type'], info['name'], info['des_key']) == ("weapon", "Bomber", "key")
    assert info['bytecode'] == body


# -- sparring zone (NPC.cpp:779-781) -----------------------------------------

def test_sparring_script_is_an_exact_match():
    assert is_sparring_script("sparringzone")
    assert is_sparring_script("//#CLIENTSIDE\xa7sparringzone")
    assert not is_sparring_script("sparringzone;")
    assert not is_sparring_script("//#CLIENTSIDE\nsparringzone")


def test_level_is_sparring_and_blocks_pause(make_game):
    from pyreborn.pausing import toggle_pause
    game = make_game(player_xy=(10.0, 10.0))
    c = game.client
    level = c._current_level_name
    c.npcs[7] = {'script': 'sparringzone', '_level': 'elsewhere.nw'}
    assert not level_is_sparring(c)
    c.npcs[7]['_level'] = level
    assert level_is_sparring(c)
    toggle_pause(game)
    assert not c.player.status & PLSTATUS.PAUSED
    rt = ClientGS2(c)
    assert rt.level_object.get("issparringzone") == 1.0


# -- knockback bytes of a server hurt packet (TClient.cpp:5303-5304) ----------

def test_hurt_knockback_reads_byte_minus_0x60():
    from pyreborn.packet_codec.gameplay import parse_hurt_player
    # Server.cpp:1997-2001: dx = 4 tiles right -> 64 + 64, dy = 4 tiles up
    # -> 64 - 64 = 0; sent as gchars (+32), so the bytes are 0xA0 and 0x20.
    packet = (bytes([32, 32 + 7]) + bytes([128 + 32, 0 + 32, 32 + 3])
              + bytes([32, 32, 32 + 9]))
    info = parse_hurt_player(packet)
    assert (info['knockback_x'], info['knockback_y']) == (64, -64)
    assert info['damage'] == 1.5 and info['npc_id'] == 9
    # No knockback: encoded 64 -> byte 0x60 -> 0.
    zero = bytes([32, 33, 96, 96, 32 + 2, 32, 32, 32])
    assert parse_hurt_player(zero)['knockback_x'] == 0


@pytest.mark.parametrize("dx,dy", [(16, 0), (-16, 0), (0, 16), (0, -16), (0, 0), (64, -64)])
def test_attack_player_knockback_round_trips_through_the_server_relay(dx, dy):
    from pyreborn.packet_codec.gameplay import build_attack_player, parse_hurt_player
    sent = build_attack_player(5, dx, dy, 1.0)
    # msgPLI_HURTPLAYER (PlayerClientPackets.cpp:829-845): the victim id is
    # replaced by the sender's, the knock bytes pass through unchanged.
    relayed = bytes([32, 32 + 9]) + sent[2:]
    info = parse_hurt_player(relayed)
    assert (info['knockback_x'], info['knockback_y']) == (dx, dy)
    assert sent[2] == (dx + 64) + 32          # (d + 4) * 16 + 0x20


# -- warp to a level we hold (TClient.cpp:1346-1362) --------------------------

def _gmap_client():
    c = _client()
    c.gmap_grid = {(0, 0): "a.nw", (1, 0): "b.nw"}
    c.gmap_width, c.gmap_height = 2, 1
    c.gmap_name = "w.gmap"
    c._current_level_name = "a.nw"
    c.levels["a.nw"] = [0] * 4096
    c.levels["house.nw"] = [0] * 4096
    return c


def test_warp_to_a_held_level_leaves_the_gmap_without_a_server_answer():
    c = _gmap_client()
    assert c.warp_to_level("house.nw", 30, 30)
    assert c._protocol.sent[-1][0] == int(PacketID.PLI_LEVELWARPMOD)
    assert c.gmap_width == 0 and c._current_level_name == "house.nw"


def test_an_unanswered_held_warp_expires_and_a_later_server_warp_is_not_a_rejection():
    c = _gmap_client()
    c.warp_to_level("house.nw", 30, 30)
    assert c._awaiting_warp_confirm == "house.nw"
    c._warp_echo = ("house.nw", c.clock.frame_now() - c.WARP_ECHO_MAX_AGE_S - 1)
    c.expire_stale_warp()
    assert c._awaiting_warp_confirm == ""


def test_warp_failed_still_rolls_back_a_held_level_warp():
    c = _gmap_client()
    c.player.x, c.player.y = 10.0, 11.0
    c.warp_to_level("house.nw", 30, 30)
    c._handle_packet(PacketID.PLO_WARPFAILED, b"house.nw")
    assert c._current_level_name == "a.nw"
    assert (c.player.x, c.player.y) == (10.0, 11.0)


def test_gani_parses_the_same_with_and_without_the_header():
    # The reference client has no GANI0001 check (quattroplay/src has none);
    # the reference server requires it (GameAni.cpp:34-37).
    from pyreborn.gani import GaniParser
    body = ("SPRITE 0 sprites.png 0 0 24 12 shadow\n"
            "ANI\n0 0 0\n0 0 0\n0 0 0\n0 0 0\nANIEND\n")
    parser = GaniParser([])
    plain = parser.parse_content(body, "x")
    headed = parser.parse_content("GANI0001\n" + body, "x")
    assert plain.sprites == headed.sprites and len(plain.sprites) == 1
    assert plain.get_frame_count(0) == headed.get_frame_count(0)
