"""The client feature mask and the lay-item predicate.

The mask is the engine's per-player `enabledFeatures`. It is NOT a field of any
packet: a new player starts with every bit set (TPlayer.cpp:5572,
TServerPlayer.cpp:238 `setEnabledFeatures(0xffff)`) and scripts change it
(TInitStatics.cpp:3225-3290: enablefeatures(mask), disablemap/pause/
selectweapons, enablemap/pause/selectweapons). The separate PLO_SERVEROPTIONS
mask (198) is `Client.server_options`.

Bits the reference client tests: PAUSE 2 (TPlayer.cpp:2182 entering pause,
:2683 status, :3036, :7233), RATING 8 (TServerPlayer.cpp:1343), LAY_ITEM 0x10
(TPlayer.cpp:2064 and :2278: the lay/select key does nothing without it; :4004
the held-item icon), CYCLE_WEAPONS 0x20 (:2094, :2290), CHAT 0x80
(TServerPlayer.cpp:1384, TServerNPC.cpp:1918), DAMAGE_TEXT 0x100
(TServerPlayer.cpp:1359), NICK 0x200 (TServerPlayer.cpp:1416, TPlayer.cpp:3962),
SAVELOG 0x8000 (TInitStatics.cpp:3780). 0x4000 is read at :3264. MAP 1 and
SELECT_WEAPONS 4 are only ever SET by the disable/enable helpers; no code in
the reference client tests them.
"""

ALL_FEATURES = 0xFFFF
FEATURE_MAP = 0x1
FEATURE_PAUSE = 0x2
FEATURE_SELECT_WEAPONS = 0x4
FEATURE_LAY_ITEM = 0x10
FEATURE_CYCLE_WEAPONS = 0x20
FEATURE_RATING = 0x8
FEATURE_CHAT = 0x80
FEATURE_DAMAGE_TEXT = 0x100
FEATURE_NICK = 0x200
FEATURE_SAVELOG = 0x8000


def feature_enabled(mask: int, bit: int) -> bool:
    """True when `bit` is set in the feature mask."""
    return bool(int(mask) & bit)


FEATURE_COMMANDS = ("enablefeatures", "disablemap", "enablemap",
                    "disablepause", "enablepause", "disableselectweapons",
                    "enableselectweapons")
_COMMAND_BITS = {"map": FEATURE_MAP, "pause": FEATURE_PAUSE,
                 "selectweapons": FEATURE_SELECT_WEAPONS}


def apply_feature_command(client, name: str, mask=0) -> None:
    """Run one script command on the feature mask (GS1 command or GS2 builtin,
    TInitStatics.cpp:3225-3290). `enablefeatures` replaces the mask; the
    others clear (disable*) or set (enable*) one bit. disablepause also ends a
    pause in progress (endPause, :3246)."""
    if client is None:
        return
    if name == "enablefeatures":
        client.enable_features(int(mask))
        return
    bit = _COMMAND_BITS[name.replace("enable", "").replace("disable", "")]
    if name.startswith("enable"):
        client.update_features(0, bit)
        return
    client.update_features(bit, 0)
    if bit == FEATURE_PAUSE:
        from reborn_protocol import PLPROP, PLSTATUS
        player = client.player
        if player.status & PLSTATUS.PAUSED:
            player.status &= ~PLSTATUS.PAUSED
            client.send_appearance_prop(PLPROP.STATUS, player.status)


def can_lay_items(mask: int) -> bool:
    """True when the feature mask allows laying items (bit 0x10)."""
    return bool(int(mask) & FEATURE_LAY_ITEM)
