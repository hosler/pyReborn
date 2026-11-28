"""Regression tests for client-side GS1 gaps vs GServer-v2's docs
(scripting-gs1-events.md, scripting-gs1-flags.md, npcserver.md "Emulating
sword hits"):

1. `hitobjects power,x,y` command (previously silently ignored) hitting local
   NPCs/baddies, respecting hidden/dontblock NPCs.
2. `keypressed` event + the keydown() control-function indices it relies on.
3. `washit` reacting to both the sword-hit path and `hitobjects`.
4. `#L` resolving to the PLAYER's level, not the source NPC's.
5. The `visible` flag being readable (not just written by hide/show/destroy).
6. New builtin flags backed by real client state: carrying/carriesbush/
   carriesstone/carriesvase, playerswimming, playeronhorse, weaponsenabled,
   playerfreezetime.
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../../../reborn-protocol'))

from pyreborn import Client
from pyreborn.gs1_client import ClientGS1
from pyreborn.gs2_client import ClientGS2
from pyreborn.game.callbacks.client_callbacks import Gs2SourceRouter
from pyreborn.game.setup import SetupMixin
from pyreborn.packets import PacketID, build_baddy_hurt
from reborn_protocol import PacketBuilder
from reborn_protocol import PLPROP
from pyreborn.tiletypes import TILE_TYPES, TileType


class _SentRecorder:
    """Stub protocol capturing send_packet calls (Client.connected proxies
    to this object's .connected)."""

    connected = True

    def __init__(self):
        self.sent = []

    def send_packet(self, packet_id, data=b""):
        self.sent.append((int(packet_id), bytes(data)))
        return True


def _fake_connected_client():
    c = Client("localhost", 14900)
    c._authenticated = True
    c._protocol = _SentRecorder()
    return c


class TestScriptPlayerStats:
    @staticmethod
    def _assign(client, engine, member, expression):
        if engine == "gs1":
            runtime = ClientGS1(client)
            runtime.load_weapon("reward", f"player{member} = {expression};")
            runtime.trigger_event("created", name="weapon_reward")
        else:
            surface = ClientGS2(client).player_object
            value = surface.get(member) + 50 if expression == "add50" else float(expression)
            surface.set(member, value)

    @pytest.mark.parametrize("engine", ["gs1", "gs2"])
    def test_rupees_reward_sends_exactly_one_playerprops(self, engine):
        client = _fake_connected_client()
        client.player.rupees = 10
        if engine == "gs1":
            runtime = ClientGS1(client)
            runtime.load_weapon("reward", "playerrupees += 50;")
            runtime.trigger_event("created", name="weapon_reward")
        else:
            self._assign(client, engine, "rupees", "add50")
        assert client.player.rupees == 60
        expected = PacketBuilder().write_gchar(PLPROP.RUPEESCOUNT).write_gint3(60).build()
        assert client._protocol.sent == [(int(PacketID.PLI_PLAYERPROPS), expected)]
        client._protocol.sent.clear()
        self._assign(client, engine, "rupees", "60")
        assert client._protocol.sent == []

    @pytest.mark.parametrize("engine", ["gs1", "gs2"])
    @pytest.mark.parametrize("member,value,attr,prop,wire_value", [
        ("gralats", 25, "rupees", PLPROP.RUPEESCOUNT, 25),
        ("hearts", 1.5, "hearts", PLPROP.CURPOWER, 3),
        ("hp", 2.5, "hearts", PLPROP.CURPOWER, 5),
        ("arrows", 12, "arrows", PLPROP.ARROWSCOUNT, 12),
        ("darts", 7, "arrows", PLPROP.ARROWSCOUNT, 7),
        ("bombs", 9, "bombs", PLPROP.BOMBSCOUNT, 9),
        ("glovepower", 2, "glove_power", PLPROP.GLOVEPOWER, None),
        ("ap", 60, "ap", PLPROP.ALIGNMENT, 60),
        ("mp", 40, "mp", PLPROP.MAGICPOINTS, 40),
        ("magicpoints", 45, "mp", PLPROP.MAGICPOINTS, 45),
    ])
    def test_stat_assignment_and_unchanged_value(self, engine, member, value, attr, prop, wire_value):
        if engine == "gs1" and member in ("hp", "magicpoints"):
            pytest.skip("GS2 member alias")
        client = _fake_connected_client()
        self._assign(client, engine, member, str(value))
        if member == "glovepower":
            wire_value = value - 1 if engine == "gs1" else value
        assert getattr(client.player, attr) == (wire_value if member == "glovepower" else value)
        builder = PacketBuilder().write_gchar(prop)
        expected = (builder.write_gint3(wire_value) if prop == PLPROP.RUPEESCOUNT
                    else builder.write_gchar(wire_value)).build()
        assert client._protocol.sent == [(int(PacketID.PLI_PLAYERPROPS), expected)]
        client._protocol.sent.clear()
        self._assign(client, engine, member, str(value))
        assert client._protocol.sent == []

    @pytest.mark.parametrize("engine", ["gs1", "gs2"])
    @pytest.mark.parametrize("member,value", [
        ("x", 12), ("y", 15), ("account", 5), ("fullhearts", 5),
        ("swordpower", 3), ("shieldpower", 2),
    ])
    def test_non_synced_builtin_sends_nothing(self, engine, member, value):
        client = _fake_connected_client()
        self._assign(client, engine, member, str(value))
        assert client._protocol.sent == []

    @pytest.mark.parametrize("engine", ["gs1", "gs2"])
    def test_remote_player_write_sends_nothing(self, engine):
        client = _fake_connected_client()
        client.players[2] = {"account": "other", "rupees": 10}
        if engine == "gs1":
            runtime = ClientGS1(client)
            runtime.load_weapon(
                "reward", 'players[1].rupees += 50; '
                'with (findplayer("other")) { rupees += 50; }')
            runtime.trigger_event("created", name="weapon_reward")
        else:
            remote = ClientGS2(client).script_player_object(2, client.players[2])
            remote.set("rupees", 60)
        assert client.player.rupees == 0
        assert client._protocol.sent == []

    @pytest.mark.parametrize("engine", ["gs1", "gs2"])
    def test_glove_clamp_to_existing_value_sends_nothing(self, engine):
        client = _fake_connected_client()
        self._assign(client, engine, "glovepower", "-5")
        assert client.player.glove_power == 0
        assert client._protocol.sent == []


def _this(gs1, key):
    """The `this.` scope dict for a loaded script/weapon prog."""
    return gs1._progs[key]["scopes"]["this"]


def test_level_npc_toweapons_copies_runs_and_notifies_server():
    client = _fake_connected_client()
    npc_id = 321
    script = (
        "if (created) { setstring client.weaponcreated,yes; }\n"
        "if (playerenters) { this.entered = 1; }\n"
        "toweapons *Bomb Bag;"
    )
    client.npcs[npc_id] = {
        "x": 4.0, "y": 5.0, "image": "bombbag.png", "script": script.encode("latin-1"),
    }
    gs1 = ClientGS1(client)
    game = type("_Game", (SetupMixin,), {})()
    game.client = client
    game.gs1 = gs1
    game.gs2_sources = Gs2SourceRouter()
    game.player_anim = type("_Animation", (), {})()
    game.sprite_mgr = None
    game.npc_handler = None
    game._setup_gs1_callbacks()

    gs1.load_script("npc_321", script, npc_id=npc_id, x=4, y=5)
    gs1.trigger_npc_event(npc_id, "created")

    assert client.weapons["*Bomb Bag"] == {
        "name": "*Bomb Bag", "image": "bombbag.png", "script": script,
    }
    assert gs1._shared["client"]["weaponcreated"] == "yes"
    payload = PacketBuilder().write_gchar(1).write_gint3(npc_id).build()
    assert (int(PacketID.PLI_WEAPONADD), payload) in client._protocol.sent


class TestHitObjects:
    def test_hits_visible_npc_and_fires_washit(self):
        c = Client("localhost", 14900)
        c.npcs[1] = {'x': 10.0, 'y': 10.0}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (washit) { hide; }", npc_id=1, x=10, y=10)
        gs1.hit_objects_at(10, 10, power=1.0)
        assert c.npcs[1].get('visible') is False

    def test_ignores_hidden_npc(self):
        c = Client("localhost", 14900)
        c.npcs[1] = {'x': 10.0, 'y': 10.0, 'visible': False}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (washit) { this.hit = 1; }", npc_id=1, x=10, y=10)
        gs1.hit_objects_at(10, 10)
        assert 'hit' not in _this(gs1, 'npc_1')

    def test_ignores_dontblock_npc(self):
        c = Client("localhost", 14900)
        c.npcs[1] = {'x': 10.0, 'y': 10.0, 'dontblock': True}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (washit) { this.hit = 1; }", npc_id=1, x=10, y=10)
        gs1.hit_objects_at(10, 10)
        assert 'hit' not in _this(gs1, 'npc_1')

    def test_ignores_npc_out_of_range(self):
        c = Client("localhost", 14900)
        c.npcs[1] = {'x': 10.0, 'y': 10.0}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (washit) { this.hit = 1; }", npc_id=1, x=10, y=10)
        gs1.hit_objects_at(20, 20)
        assert 'hit' not in _this(gs1, 'npc_1')

    def test_hurts_baddy_in_range(self):
        c = _fake_connected_client()
        c.baddies[3] = {'x': 10.0, 'y': 10.0}
        gs1 = ClientGS1(c)
        gs1.hit_objects_at(10, 10, power=1.5)
        assert (int(PacketID.PLI_BADDYHURT), build_baddy_hurt(3, 1.5)) in c._protocol.sent

    def test_command_dispatched_from_script(self):
        # End-to-end: a weapon script calling `hitobjects` (npcserver.md's
        # sword-emulation pattern) must reach hit_objects_at via _dispatch.
        c = Client("localhost", 14900)
        c.npcs[9] = {'x': 5.0, 'y': 5.0}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_9', "if (washit) { hide; }", npc_id=9, x=5, y=5)
        gs1.load_weapon('swordemu', "hitobjects 1,5,5;")
        gs1.trigger_event('created', name='weapon_swordemu')
        assert c.npcs[9].get('visible') is False


class TestKeypressed:
    def test_fires_with_p_params_and_keydown_state(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script(
            'npc_1',
            "if (keypressed) { this.code = #p(0); setstring this.ch,#p(1); "
            "this.down5 = keydown(5); this.down0 = keydown(0); }",
            npc_id=1)
        gs1.keys_dir = {5}   # sword (S) held this frame
        gs1.fire_keypress(83, 's')
        this = _this(gs1, 'npc_1')
        assert this['code'] == 83.0
        assert this['ch'] == 's'
        assert this['down5'] == 1.0
        assert this['down0'] == 0.0

    def test_p_params_cleared_after_event(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.fire_keypress(65, 'a')
        assert gs1._proj_params == []


class TestVisibleFlag:
    def test_defaults_true_and_tracks_hide(self):
        c = Client("localhost", 14900)
        c.npcs[1] = {'x': 0.0, 'y': 0.0}
        gs1 = ClientGS1(c)
        gs1.load_script(
            'npc_1',
            "if (created) { this.before = visible; hide; this.after = visible; }",
            npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        this = _this(gs1, 'npc_1')
        assert this['before'] == 1.0
        assert this['after'] == 0.0


class TestLevelMessageCode:
    # parseMessageCodes case 'L' is player->levelname (quattroplay/src/
    # unsorted.cpp:309-311): the NPC's own level never enters into it.
    def test_uses_player_level_not_npc_level(self):
        c = Client("localhost", 14900)
        c._current_level_name = "playerseg.nw"
        c.player.level = "playerseg.nw"
        # An NPC on the neighbouring gmap segment.
        c.npcs[1] = {'x': 0.0, 'y': 0.0, '_level': 'neighbourseg.nw'}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { setstring this.lvl,#L; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['lvl'] == 'playerseg.nw'

    def test_player_level_without_npc_level(self):
        c = Client("localhost", 14900)
        c.player.level = "playerlevel.nw"
        c.npcs[1] = {'x': 0.0, 'y': 0.0}
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { setstring this.lvl,#L; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['lvl'] == 'playerlevel.nw'


class TestNewBuiltinFlags:
    def test_carrying_and_carriesbush(self):
        c = Client("localhost", 14900)
        c.player.pickup_object("bush", (1, 2, 3, 4), (5, 5))
        gs1 = ClientGS1(c)
        gs1.load_script(
            'npc_1',
            "if (created) { this.carrying = carrying; this.bush = carriesbush; "
            "this.stone = carriesstone; this.vase = carriesvase; }",
            npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        this = _this(gs1, 'npc_1')
        assert this['carrying'] == 1.0
        assert this['bush'] == 1.0
        assert this['stone'] == 0.0
        assert this['vase'] == 0.0

    def test_carriesstone_for_rock_and_carriesvase_for_pot(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script(
            'npc_1',
            "if (created) { this.stone = carriesstone; this.vase = carriesvase; }",
            npc_id=1)

        c.player.pickup_object("rock", (1, 2, 3, 4), (5, 5))
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['stone'] == 1.0
        assert _this(gs1, 'npc_1')['vase'] == 0.0

        c.player.pickup_object("pot", (1, 2, 3, 4), (5, 5))
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['stone'] == 0.0
        assert _this(gs1, 'npc_1')['vase'] == 1.0

    def test_not_carrying_is_false(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { this.c = carrying; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['c'] == 0.0

    def test_playeronhorse(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { this.h = playeronhorse; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['h'] == 0.0

        c.player.horse_image = "horse.png"
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['h'] == 1.0

    def test_playerswimming(self):
        water_id = next(i for i, t in enumerate(TILE_TYPES) if t == TileType.WATER)
        dry_id = next(i for i, t in enumerate(TILE_TYPES) if t == TileType.NONBLOCK)
        c = Client("localhost", 14900)
        c.tiles = [dry_id] * 4096
        c.player.x, c.player.y = 5.0, 5.0
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { this.s = playerswimming; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['s'] == 0.0

        c.tiles[5 * 64 + 5] = water_id
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['s'] == 1.0

    def test_weaponsenabled_defaults_true_and_toggles(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        assert gs1.weapons_enabled is True
        gs1.load_script('npc_1', "if (created) { this.w = weaponsenabled; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['w'] == 1.0

        gs1.load_weapon('w', "disableweapons;")
        gs1.trigger_event('created', name='weapon_w')
        assert gs1.weapons_enabled is False
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['w'] == 0.0

        gs1.load_weapon('w', "enableweapons;")
        gs1.trigger_event('created', name='weapon_w')
        assert gs1.weapons_enabled is True

    def test_playerfreezetime_counts_down_from_freezeplayer(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script('npc_1', "if (created) { this.ft = playerfreezetime; }", npc_id=1)
        gs1.trigger_npc_event(1, 'created')
        assert _this(gs1, 'npc_1')['ft'] == -1.0

        gs1.load_weapon('w', "freezeplayer 2;")
        gs1.trigger_event('created', name='weapon_w')
        gs1.trigger_npc_event(1, 'created')
        ft = _this(gs1, 'npc_1')['ft']
        assert 0.0 < ft <= 2.0

    def test_weapon_message_codes_selected_index_image_and_oob(self):
        c = Client("localhost", 14900)
        c.weapons = {
            "bomb": {"name": "bomb", "image": "bomb.png"},
            "bow": {"name": "bow", "image": "bow.png"},
        }
        gs1 = ClientGS1(c)
        gs1.selected_weapon_index = lambda: 1
        gs1.load_script(
            "npc_1",
            "if (created) { setstring this.n,#w; setstring this.i,#W; "
            "setstring this.n0,#w(0); setstring this.i0,#W(0); "
            "setstring this.bad,#w(9); }",
            npc_id=1,
        )
        gs1.trigger_npc_event(1, "created")
        values = _this(gs1, "npc_1")
        assert (values["n"], values["i"]) == ("bow", "bow.png")
        assert (values["n0"], values["i0"]) == ("bomb", "bomb.png")
        assert values["bad"] == ""

    def test_timevar2_is_live_monotonic_milliseconds(self):
        c = Client("localhost", 14900)
        gs1 = ClientGS1(c)
        gs1.load_script("npc_1", "if (created) { this.t=timevar2; }", npc_id=1)
        gs1.trigger_npc_event(1, "created")
        first = _this(gs1, "npc_1")["t"]
        time.sleep(0.002)
        gs1.trigger_npc_event(1, "created")
        second = _this(gs1, "npc_1")["t"]
        assert isinstance(first, float)
        assert second > first

    def test_player_and_npc_glovepower_scales_are_asymmetric(self):
        c = Client("localhost", 14900)
        c.player.glove_power = 2
        gs1 = ClientGS1(c)
        gs1.load_script(
            "npc_1",
            "if (created) { this.glovepower=1; this.pg=playerglovepower; "
            "this.ng=this.glovepower; }",
            npc_id=1,
        )
        gs1.trigger_npc_event(1, "created")
        values = _this(gs1, "npc_1")
        assert values["pg"] == 3.0
        assert values["ng"] == 1.0


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
