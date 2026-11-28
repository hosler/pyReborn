"""The level's sparring-zone flag, read from the level's NPC scripts.

A reference server marks an NPC as a sparring zone when its clientside script
is exactly `sparringzone` or `//#CLIENTSIDE` + 0xA7 + `sparringzone`
(GServer-v2 NPC.cpp:779-781; since 3acbeda7 that script is sent raw on every
generation, so 6.037 clients get it too). The client engine's own flag is
TServerLevel `isSparringZone` (TServerLevelProperties.cpp:28): while it is set
the player may not pause (TPlayer.cpp:2184) and its pause lock does not apply
(:7234). The decompiled client has no code that sets the flag, so it is taken
from the NPC script the way the server marks it.
"""

from .gmap_coords import same_level

SPARRING_SCRIPTS = ("sparringzone", "//#CLIENTSIDE\xa7sparringzone")


def is_sparring_script(script) -> bool:
    """True for the exact scripts a server treats as a sparring zone."""
    return isinstance(script, str) and script in SPARRING_SCRIPTS


def level_is_sparring(client, level_name: str = "") -> bool:
    """True when an NPC of `level_name` (default: the current level) carries
    the sparring-zone script."""
    level_name = level_name or client._current_level_name
    for npc in client.npcs.values():
        if is_sparring_script(npc.get('script')):
            owner = npc.get('_level')
            if not owner or not level_name or same_level(owner, level_name):
                return True
    return False
