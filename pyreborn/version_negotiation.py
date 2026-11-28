"""Re-login under another version profile when the server refuses ours.

GServer-v2 answers a refused client version with PLO_DISCMESSAGE
(PlayerClient.cpp, origin/beta4, ~:419):

    "Your client version is not allowed on this server.\\rAllowed: " + list

where `list` is `Server::loadAllowedVersions` (Server.cpp:685-752): the entries
of config/allowedversions.txt as display names (`clientVersionString[]`, e.g.
"2.22", "6.037 (Linux)", "6.034/6.035"), joined with ", "; a range entry reads
"A - B". The match is by table order, so a range covers every build between.
"""

import re
from typing import Iterable, Optional, Tuple

from .versions import VERSIONS, VersionConfig, display_label_range, profile_for

REFUSAL_PREFIX = "Your client version is not allowed on this server."
_ALLOWED = re.compile(r"Allowed:\s*(.*)", re.S | re.I)

# Tried first among the allowed profiles: the best-supported ones.
PREFERRED = ("6.037", "6.037_linux", "6.034", "6.015", "2.31", "2.22")


def parse_allowed_versions(message: str) -> Optional[Tuple[str, ...]]:
    """Profile keys named by a version-refusal message, or None when the
    message is not one. An entry that names no profile is skipped."""
    if REFUSAL_PREFIX.lower() not in message.lower():
        return None
    match = _ALLOWED.search(message)
    if match is None:
        return None
    keys = []
    for entry in match.group(1).replace("\r", "\n").split("\n")[0].split(","):
        entry = entry.strip()
        if not entry:
            continue
        if " - " in entry:
            first, _, last = entry.partition(" - ")
            found = display_label_range(first.strip(), last.strip())
        else:
            profile = profile_for(entry)
            found = (_key_of(profile),) if profile is not None else ()
        for key in found:
            if key not in keys:
                keys.append(key)
    return tuple(keys)


def _key_of(profile: VersionConfig) -> str:
    return next(k for k, v in VERSIONS.items() if v is profile)


def choose_profile(allowed: Iterable[str], current: str) -> Optional[str]:
    """The best allowed profile other than `current`, or None.

    PREFERRED order first, then the newest build by table order. The mobile and
    Worlds tokens (`reference_only`) are chosen only when nothing else is
    allowed."""
    pool = [k for k in allowed if k in VERSIONS and k != current]
    for key in PREFERRED:
        if key in pool:
            return key
    pool.sort(key=lambda k: (VERSIONS[k].reference_only, -VERSIONS[k].order))
    return pool[0] if pool else None
