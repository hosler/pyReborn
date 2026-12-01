"""A requested warp on the original-client flow is confirmed by its PLAYERWARP.

The original flow (login type PLTYPE_CLIENT with a token at or below 1.41: PlayerLogin.cpp isOriginalClient) sends PLO_LEVELNAME
only for the first level (GServer-v2 server/src/player/PlayerClientOriginal.cpp:158-160),
so the warp packet is the only confirmation of a warp the client requested.
"""
from pyreborn import Client
from pyreborn.packets import PacketID


def _g(*values):
    return bytes(32 + v for v in values)


def _warp(level):
    return _g(20, 20) + level.encode()


class _Stub:
    connected = True

    def send_packet(self, packet_id, data):
        return True


def _client():
    client = Client("localhost", 14900, version="1.411")
    client._protocol = _Stub()
    client._authenticated = True
    client._handle_packet(PacketID.PLO_LEVELNAME, b"a.nw")
    client._current_level_name = "a.nw"
    client.player.level = "a.nw"
    client.player.x, client.player.y = 30.0, 30.0
    client.tiles = [1] * 4096
    client.levels["a.nw"] = client.tiles
    client._tiles_level_name = "a.nw"
    return client


def test_the_warp_names_the_pending_destination_and_confirms_it():
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    assert client._awaiting_warp_confirm == "b.nw"
    # old-level props that were in transit, stamped with the flipped name
    client.items["b.nw"] = {(1.0, 1.0): 1}
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("b.nw"))
    assert client._awaiting_warp_confirm == ""
    assert client._warp_fallback is None
    assert client.items == {}
    assert client._current_level_name == "b.nw"
    assert client._level_scope == "b.nw"

    # a later server-pushed warp is a plain server warp, not a rollback
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("c.nw"))
    assert client._current_level_name == "c.nw"
    assert client._level_scope == "c.nw"
    assert client.player.level == "c.nw"
    assert client._warp_fallback is None


def test_a_refused_requested_warp_still_rolls_back():
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_WARPFAILED, b"b.nw")
    assert client._awaiting_warp_confirm == ""
    assert client._current_level_name == "a.nw"
    assert client._level_scope == "a.nw"
    assert (client.player.x, client.player.y) == (30.0, 30.0)
    assert client.tiles is client.levels["a.nw"]


def test_a_warp_naming_another_level_still_rolls_back_first():
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("c.nw"))
    assert client._awaiting_warp_confirm == ""
    assert client._current_level_name == "c.nw"


def _gint3(v):
    return bytes([((v >> 14) & 0x7F) + 32, ((v >> 7) & 0x7F) + 32,
                  (v & 0x7F) + 32])


def _npc(client, npc_id, x):
    """PLO_NPCPROPS carrying X2, encoded by the NPC_PROPS table."""
    from reborn_protocol.props import NPC_PROPS, encode_value
    desc = next(d for d in NPC_PROPS.values() if d.name == "X2")
    client._handle_packet(PacketID.PLO_NPCPROPS,
                          _gint3(npc_id) + bytes([desc.id + 32])
                          + encode_value(desc, x))


def test_a_revisited_level_restores_its_cached_npcs_once():
    client = _client()
    client._npc_level = "a.nw"
    _npc(client, 41, 10.0)
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("b.nw"))
    assert 41 not in client.npcs
    # back: the warp is confirmed and a.nw's NPC returns from the cache
    assert client.warp_to_level("a.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("a.nw"))
    assert list(client.npcs) == [41]
    assert client.npcs[41]['x'] == 10.0
    # a second PLAYERWARP naming the same level restores nothing twice
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("a.nw"))
    assert list(client.npcs) == [41]
    # the re-streamed props overwrite the cached copy by id
    client._npc_level = "a.nw"
    _npc(client, 41, 20.0)
    assert list(client.npcs) == [41]
    assert client.npcs[41]['x'] == 20.0


def test_a_second_requested_warp_confirms_after_the_first_cleared_pending():
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("b.nw"))
    assert client._awaiting_warp_confirm == ""
    assert client.warp_to_level("c.nw", 8.0, 9.0)
    assert client._awaiting_warp_confirm == "c.nw"
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("c.nw"))
    assert client._awaiting_warp_confirm == ""
    assert client._warp_fallback is None
    assert client._current_level_name == "c.nw"
    assert client._level_scope == "c.nw"
    # and the second one can still be refused and rolled back
    assert client.warp_to_level("d.nw", 8.0, 9.0)
    client._handle_packet(PacketID.PLO_WARPFAILED, b"d.nw")
    assert client._awaiting_warp_confirm == ""
    assert client._current_level_name == "c.nw"


def _board(tile):
    return bytes((tile & 0x7F, tile >> 7)) * 4096


def test_a_requested_warp_without_a_warp_packet_files_the_board_under_its_destination():
    """The server sends a requested warp's stream with no PLAYERWARP and, on this flow, no PLO_LEVELNAME: the
    board belongs to the destination the client sent (TClient.cpp:1321, TPlayer.cpp:929), and an empty
    PLO_LEVELBOARD for a level already held leaves the cached board active (TClient.cpp:3811-3831)."""
    client = _client()
    client.levels["a.nw"] = client.tiles = [5] * 4096
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(9))
    assert set(client.levels["a.nw"]) == {5}                    # the level we left keeps its own board
    assert set(client.levels["b.nw"]) == {9} and set(client.tiles) == {9}
    assert client._tiles_level_name == "b.nw"
    assert client.warp_to_level("a.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_LEVELBOARD, b"")          # nothing to send: the client holds it
    assert client._level_scope == "a.nw"
    assert client._tiles_level_name == "a.nw" and set(client.tiles) == {5}
    assert set(client.levels["b.nw"]) == {9}


def test_a_rejected_requested_warp_leaves_the_scope_on_the_level_we_never_left():
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    assert client._level_scope == "a.nw"                 # the destination's stream has not started
    client._handle_packet(PacketID.PLO_WARPFAILED, b"b.nw")
    assert client._level_scope == "a.nw" and client._npc_level == "a.nw"
    assert client._pending_scope_warps == []
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(7))       # a.nw's own refresh stays a.nw's
    assert set(client.levels["a.nw"]) == {7} and "b.nw" not in client.levels


# -- the level scope follows the destination's stream, not the warp packet we send ---------------------------------

def test_data_of_the_level_being_left_still_arrives_after_the_send_and_stays_its_own():
    """The reference records the requested destination when it sends (TClient.cpp:1321) but enters the level when
    the destination's board arrives (TClient.cpp:3811-3831). Props of the old level still in flight must not be
    filed under the destination."""
    client = _client()
    client._npc_level = "a.nw"
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    _npc(client, 51, 7.0)                                  # still level a's, sent before the server saw the warp
    assert client._npc_level == "a.nw"
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(9))
    assert client._level_scope == "b.nw" and client._npc_level == "b.nw"
    assert set(client.levels["a.nw"]) == {1} and set(client.levels["b.nw"]) == {9}
    assert client._pending_scope_warps == []


def test_a_server_that_ignores_the_warp_never_moves_the_scope():
    client = _client()
    client._npc_level = "a.nw"
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_NPCPROPS, b"")      # traffic that says nothing about the warp
    client._handle_packet(PacketID.PLO_LEVELLINK, b"")
    assert client._level_scope == "a.nw" and client._npc_level == "a.nw"
    assert "b.nw" not in client.levels


def test_back_to_back_warps_file_each_stream_under_its_own_destination_in_order():
    """A to B to C sent before either answer: B's board is B's, then C's board is C's (the old code filed B's
    under C)."""
    client = _client()
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    assert client.warp_to_level("c.nw", 8.0, 9.0)
    assert [level for level, _t in client._pending_scope_warps] == ["b.nw", "c.nw"]
    assert client._level_scope == "a.nw"
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(9))              # B's stream
    assert client._level_scope == "b.nw" and set(client.levels["b.nw"]) == {9}
    assert "c.nw" not in client.levels
    assert set(client.tiles) == {1}                                         # c is where we are heading, not b
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(11))             # C's stream
    assert client._level_scope == "c.nw" and set(client.levels["c.nw"]) == {11}
    assert set(client.tiles) == {11} and set(client.levels["b.nw"]) == {9} and set(client.levels["a.nw"]) == {1}
    assert client._pending_scope_warps == []


def test_an_empty_board_for_a_held_level_also_starts_the_destination_stream():
    client = _client()
    client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(9))
    client.warp_to_level("a.nw", 12.0, 14.0)
    assert client._level_scope == "b.nw"
    client._handle_packet(PacketID.PLO_LEVELBOARD, b"")
    assert client._level_scope == "a.nw" and client._npc_level == "a.nw"
    assert client._tiles_level_name == "a.nw" and set(client.tiles) == {1}


def test_a_stale_pending_destination_expires():
    client = _client()
    client.warp_to_level("b.nw", 12.0, 14.0)
    client._pending_scope_warps = [(lvl, t - 60.0) for lvl, t in client._pending_scope_warps]
    client._handle_packet(PacketID.PLO_BOARDPACKET, _board(7))             # a late refresh of the level we are in
    assert client._level_scope == "a.nw" and set(client.levels["a.nw"]) == {7} and "b.nw" not in client.levels


def test_a_server_warp_naming_the_destination_consumes_its_pending_entry():
    client = _client()
    client.warp_to_level("b.nw", 12.0, 14.0)
    client._handle_packet(PacketID.PLO_PLAYERWARP, _warp("b.nw"))
    assert client._level_scope == "b.nw" and client._pending_scope_warps == []


def test_a_refusal_drops_only_its_own_pending_destination():
    client = _client()
    client.warp_to_level("b.nw", 12.0, 14.0)
    client.warp_to_level("c.nw", 8.0, 9.0)
    client._handle_packet(PacketID.PLO_WARPFAILED, b"c.nw")
    assert [level for level, _t in client._pending_scope_warps] == ["b.nw"]


def test_the_modern_flow_is_untouched_by_the_pending_queue():
    client = Client("localhost", 14900, version="6.037")
    client._protocol = _Stub()
    client._authenticated = True
    client._handle_packet(PacketID.PLO_LEVELNAME, b"a.nw")
    client._current_level_name = "a.nw"
    client.player.level = "a.nw"
    client.tiles = [1] * 4096
    client.levels["a.nw"] = client.tiles
    client._tiles_level_name = "a.nw"
    assert client.warp_to_level("b.nw", 12.0, 14.0)
    assert client._pending_scope_warps == [] and client._level_scope == "a.nw"
    client._handle_packet(PacketID.PLO_LEVELNAME, b"b.nw")
    assert client._level_scope == "b.nw"
