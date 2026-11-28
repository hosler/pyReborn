"""Client version profiles: one per build token the reference version table knows.

Reference: GServer-v2 gs2lib `IUtil.cpp` `clientVersions[]` (the login tokens,
in CLVER_* order) and `clientVersionString[]` (their display names); the login
handling is `PlayerClient.cpp` `handleLogin` and `PlayerLogin.cpp`
`isOriginalClient` on origin/beta4. A profile carries what a real client of that
build sends at login and the per-build flags the library gates on.

Cipher generation and client type
---------------------------------
The server never derives the cipher from the version token. It reads the login
type byte (PlayerClient.cpp handleLogin):

    PLTYPE_CLIENT   known 8-char token right after the type byte -> GEN_2
                    (no encryption key in the packet); an unknown 8 chars there
                    means a key byte sits first -> GEN_3 ("1.41 registers itself
                    as PLTYPE_CLIENT, but does include an encryption key")
    PLTYPE_CLIENT2  -> GEN_4 (the server's own log text lists "2.19 - 2.21,
                    3 - 3.01" for it)
    PLTYPE_CLIENT3  -> GEN_5, and so does every other type (the `default:` arm)

So 3.x is GEN_5 for a client that sends type 5, and GEN_4 only for one that
sends type 4. The 3.04 client sends type 5 (third-party binary read, lab-run on
GServer-v2); 3.0 and 3.01 are listed under type 4 here only because the
reference log text says so, which no binary read backs.

`PlayerLogin.cpp` isOriginalClient routes a type-0 login with a token at or
below 1.41 to PlayerClientOriginal (the 1.x flow, level name sent only for the
first level); every later token goes to PlayerClient.

Flags
-----
precise_pos     the client reports X2/Y2 pixel props. Not monotone: the 2.3 build
                started it, the 3.0 - 3.04 Linux builds do not send it, 3.153 and
                everything after does (third-party chain rows, read from the
                binaries; the reference server accepts either form on any
                version, PlayerProps.cpp "in 2.30+ clients").
colors_width    PLPROP_COLORS prior (5; the reference's NewWorld builds read and
                send 8). The width in force still follows the server mode and
                the parse evidence (colors_width.py); this is only the prior.
shoot_version   1 = PLI_SHOOT / PLO_SHOOT, 2 = PLI_SHOOT2 / PLO_SHOOT2. The
                reference sends the v1 packet to versions below 5.07 and the v2
                packet to 5.07 and above (PlayerClientPackets.cpp msgPLI_SHOOT).
file_modtime    PLO_FILE carries the 5-byte mod time from 2.1 on (Player.cpp
                sendFile: "Older client versions didn't send the modTime").
classic_tileset the 2D classic line (1.x - 2.31): a session starts on the
                built-in pics1.png tileset instead of the modern default. The
                3D line (3.0 on) and the NewWorld beta use the modern one.
original_client the login goes to the server's 1.x "original client" flow.
gen5_out_partial_iteration
                False for the builds whose cipher leaves a 1-3 byte tail of a
                compressed frame clear: GEN_5 clients 4.0211 through 5.12 (the
                reference turns the flag off on its receive cipher for exactly
                these, PlayerClient.cpp:348-350). Protocol builds the outbound
                codec with it (`out_codec.allow_partial_iteration`); the
                inbound side stays True, the reference server sends with it
                on. Uncompressed frames always round up (inside the codec).
"""

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional, Tuple


class ClientType(Enum):
    TYPE_CLIENT = 0
    TYPE_RC = 1       # Remote Control
    TYPE_NC = 3       # NPC Control
    TYPE_CLIENT2 = 4
    TYPE_CLIENT3 = 5
    TYPE_RC2 = 6      # Alt RC version


@dataclass
class VersionConfig:
    name: str
    protocol_string: str  # 8-byte protocol version
    build_string: Optional[str]
    client_type: ClientType
    sends_build: bool = False
    # Encryption generation this client-type/version pair negotiates (see the
    # module docstring for the handleLogin rule).
    encryption_gen: int = 5
    # Reference display name (`clientVersionString[]`), e.g. "2.02r2".
    label: str = ""
    # Position in the reference table. Orders versions the way the server's
    # `getVersion() >= CLVER_x` gates do.
    order: int = 0
    precise_pos: bool = True
    colors_width: int = 5
    shoot_version: int = 2
    file_modtime: bool = True
    original_client: bool = False
    classic_tileset: bool = False
    gen5_out_partial_iteration: bool = True
    # Table token whose real client behaviour is not established (the mobile and
    # Worlds builds); the profile only applies the reference's default login arm.
    reference_only: bool = False
    note: str = ""


_C = ClientType.TYPE_CLIENT
_C2 = ClientType.TYPE_CLIENT2
_C3 = ClientType.TYPE_CLIENT3

# (key, display label, token, client type, cipher generation, extra fields).
# Reference order (IUtil.cpp clientVersions[]); tokens the reference leaves empty
# (1.20, 1.32r2-r4, 1.33r1, 1.34r1, 1.37r1, 1.39r2, 1.40, 1.41) have no row.
_ROWS = (
    ("nw_2.02", "NW 2.02", "G2N15041", _C, 3,
     dict(colors_width=8, note="NewWorld beta. The third-party chain branches "
          "it from the 2.05 row, so the 2.x login type and cipher are "
          "inherited, not read")),
    ("1.21", "1.21", "GSERV007", _C, 2, {}),
    ("1.25", "1.25", "GSERV009", _C, 2, {}),
    ("1.27", "1.27", "GSERV011", _C, 2, {}),
    ("1.28", "1.28", "GSERV013", _C, 2, {}),
    ("1.30", "1.30", "GSERV014", _C, 2, {}),
    ("1.31", "1.31", "GSERV016", _C, 2, {}),
    ("1.32", "1.32", "GSERV018", _C, 2, {}),
    ("1.33", "1.33", "GNW20020", _C, 2, {}),
    ("1.34", "1.34", "GNW22030", _C, 2, {}),
    ("1.35", "1.35", "GNW13040", _C, 2, {}),
    ("1.36", "1.36", "GNW10050", _C, 2, {}),
    ("1.37", "1.37", "GNW21050", _C, 2, {}),
    ("1.38", "1.38", "GNW22060", _C, 2, {}),
    ("1.381", "1.38r1", "GNW02070", _C, 2, {}),
    ("1.39", "1.39", "GNW07080", _C, 2, {}),
    ("1.391", "1.39r1", "GNW12080", _C, 2, {}),
    ("1.411", "1.41r1", "GNW13110", _C, 3, {}),
    ("2.0", "2.0", "GNW24011", _C, 3, {}),
    ("2.01", "2.01", "GNW23021", _C, 3, {}),
    ("2.02", "2.02", "GNW15041", _C, 3, {}),
    ("2.022", "2.02r2", "GNW20041", _C, 3, {}),
    ("2.03", "2.03", "GNW06051", _C, 3, {}),
    ("2.04", "2.04", "GNW24061", _C, 3, {}),
    ("2.052", "2.05r2", "GNW03081", _C, 3, {}),
    ("2.1", "2.1", "GNW31101", _C, 3, {}),
    ("2.12", "2.12", "GNW01012", _C, 3, {}),
    ("2.13", "2.13", "GNW23012", _C, 3, {}),
    ("2.14", "2.14", "GNW30042", _C, 3, {}),
    ("2.15", "2.15", "GNW19052", _C, 3, {}),
    ("2.151", "2.151", "GNW20052", _C, 3, {}),
    ("2.16", "2.16", "GNW12102", _C, 3, {}),
    ("2.17", "2.17", "GNW22122", _C, 3, {}),
    ("2.18", "2.18", "GNW21033", _C, 3,
     dict(note="outside the reference's CLIENT2 range, so a type-0 login")),
    ("2.19", "2.19", "GNW15053", _C2, 4,
     dict(note="CLIENT2 per the reference log text; not read from a binary")),
    ("2.2", "2.2", "GNW28063", _C2, 4,
     dict(note="CLIENT2 per the reference log text; not read from a binary")),
    ("2.21", "2.21", "GNW01113", _C2, 4, {}),
    ("2.22", "2.22", "GNW03014", _C3, 5, dict(build_string="356", sends_build=True)),
    ("2.3", "2.3", "GNW14015", _C3, 5, {}),
    ("2.31", "2.31", "GNW28015", _C3, 5, {}),
    ("3.0", "3.0", "G3D16053", _C2, 4,
     dict(note="CLIENT2 per the reference log text (3 - 3.01); no binary read")),
    ("3.01", "3.01", "G3D27063", _C2, 4,
     dict(note="CLIENT2 per the reference log text (3 - 3.01); no binary read")),
    ("3.041", "3.041", "G3D03014", _C3, 5, {}),
    ("4.0211", "4.0211", "G3D28095", _C3, 5, {}),
    ("4.034", "4.034", "G3D09125", _C3, 5, {}),
    ("4.042", "4.042", "G3D17026", _C3, 5, {}),
    ("4.110", "4.110", "G3D26076", _C3, 5, {}),
    ("4.208", "4.208", "G3D20126", _C3, 5, {}),
    ("5.07", "5.07", "G3D22067", _C3, 5, {}),
    ("5.12", "5.12", "G3D14097", _C3, 5, {}),
    ("5.31x", "5.31x", "G3D26090", _C3, 5, {}),
    ("6.015", "6.015", "G3D3007A", _C3, 5, {}),
    ("6.034", "6.034/6.035", "G3D2505C", _C3, 5, {}),
    ("6.037", "6.037", "G3D0311C", _C3, 5, {}),
    ("6.037_linux", "6.037 (Linux)", "G3D0511C", _C3, 5,
     dict(name="6.037 (Linux)")),
    ("iphone_1.1", "iPhone 1.1", "G3D04048", _C3, 5, dict(reference_only=True)),
    ("iphone_1.5", "iPhone 1.5", "G3D18010", _C3, 5, dict(reference_only=True)),
    ("iphone_1.11", "iPhone 1.11", "G3D29090", _C3, 5, dict(reference_only=True)),
    ("iphone_belote_1.5", "iPhone Belote 1.5", "G3D2504D", _C3, 5,
     dict(reference_only=True)),
    ("worlds", "Worlds", "G3D2204D", _C3, 5, dict(reference_only=True)),
)

# Builds whose X2/Y2 pixel props are NOT sent although a later 2.x build sends
# them (third-party chain rows, binary reads).
_NO_PIXEL_POS = frozenset({"3.0", "3.01", "3.041"})


def _build() -> Dict[str, VersionConfig]:
    order = {row[0]: index for index, row in enumerate(_ROWS)}
    first_pixel = order["2.3"]
    first_shoot2 = order["5.07"]
    first_modtime = order["2.1"]
    last_original = order["1.411"]
    first_3d = order["3.0"]
    first_off, last_off = order["4.0211"], order["5.12"]
    table: Dict[str, VersionConfig] = {}
    for key, label, token, ctype, gen, extra in _ROWS:
        index = order[key]
        fields = dict(extra)
        build_string = fields.pop("build_string", None)
        table[key] = VersionConfig(
            name=fields.pop("name", key),
            protocol_string=token,
            build_string=build_string,
            client_type=ctype,
            encryption_gen=gen,
            label=label,
            order=index,
            precise_pos=index >= first_pixel and key not in _NO_PIXEL_POS,
            shoot_version=2 if index >= first_shoot2 else 1,
            file_modtime=index >= first_modtime,
            original_client=ctype is _C and index <= last_original,
            classic_tileset=index < first_3d and key != "nw_2.02",
            gen5_out_partial_iteration=not (
                gen == 5 and first_off <= index <= last_off),
            **fields)
    return table


VERSIONS: Dict[str, VersionConfig] = _build()

# Reference display names that differ from a profile key ("2.02r2" for "2.022").
VERSION_ALIASES: Dict[str, str] = {
    cfg.label: key for key, cfg in VERSIONS.items() if cfg.label != key}
VERSION_ALIASES.update({"6.034/6.035": "6.034", "6.035": "6.034",
                        "NW 2.02": "nw_2.02"})

_BY_TOKEN: Dict[str, str] = {cfg.protocol_string: key
                             for key, cfg in VERSIONS.items()}


def resolve_version_key(version: str) -> Optional[str]:
    """The VERSIONS key for a key, a reference display name or a login token;
    None when it names no profile."""
    version = str(version)
    if version in VERSIONS:
        return version
    if version in VERSION_ALIASES:
        return VERSION_ALIASES[version]
    return _BY_TOKEN.get(version)


def profile_for(version: str) -> Optional[VersionConfig]:
    """The profile for a key, display name or login token, else None."""
    key = resolve_version_key(version)
    return VERSIONS[key] if key is not None else None


def display_label_range(first: str, last: str) -> Tuple[str, ...]:
    """Keys whose reference order lies between two display names, inclusive.
    Empty when either end names no profile."""
    low, high = profile_for(first), profile_for(last)
    if low is None or high is None:
        return ()
    return tuple(key for key, cfg in VERSIONS.items()
                 if low.order <= cfg.order <= high.order)
