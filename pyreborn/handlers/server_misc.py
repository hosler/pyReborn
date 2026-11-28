"""Server packets that need state or a reply but belong to no bigger domain.

Each id here was unhandled before. The reference enum (gs2lib IEnums.h) gives
the layouts quoted below. GServer-v2 origin/beta4 builds PLO 35 for game
clients (Player.cpp:1858,1868, PlayerClientPackets.cpp:878); none of the other
ids is sent by it or by pygserver, so the handlers are exercised by hand-built
packets only.

Requests that would make the client act on a server's say-so (download a URL,
write a screenshot, decrypt a file) are recorded and surfaced as events, and
the client itself does nothing with them.
"""

from ..client_callbacks import emit
from ..packets import PacketID, PacketReader
from .registry import handles

MAX_ADMIN_MESSAGES = 50
MAX_DECRYPT_KEYS = 50
MAX_TEXT = 512
# GServer-v2 separates the title from the body with 0xA7 (Player.cpp:1858).
ADMIN_SEPARATOR = "\xa7"


def _text(data: bytes) -> str:
    return data.decode('latin-1', errors='replace').rstrip('\n')[:MAX_TEXT]


def _gshort(value: int) -> bytes:
    value &= 0x3FFF
    return bytes([(value >> 7) + 32, (value & 0x7F) + 32])


@handles(PacketID.PLO_RC_ADMINMESSAGE)
def handle_admin_message(client, data):
    # PLO 35 {title}\xa7{text}: a server notice shown as a message window.
    raw = _text(data)
    title, sep, text = raw.partition(ADMIN_SEPARATOR)
    if not sep:
        title, text = "", raw
    client.admin_messages.append((title, text))
    del client.admin_messages[:-MAX_ADMIN_MESSAGES]
    emit(client, 'on_admin_message', title, text)


@handles(PacketID.PLO_UPGRADEURL)
def handle_upgrade_url(client, data):
    # PLO 169 {text}: with PLO_DISCMESSAGE the reconnect button becomes
    # "Upgrade" and opens the URL. Stored as text; never opened here.
    client.upgrade_url = _text(data)
    emit(client, 'on_upgrade_url', client.upgrade_url)


@handles(PacketID.PLO_GHOSTTEXT)
def handle_ghost_text(client, data):
    # PLO 173 {text}: static text for the lower-right corner, only in ghost mode.
    client.ghost_text = _text(data)
    emit(client, 'on_ghost_text', client.ghost_text)


@handles(PacketID.PLO_PLAYERNOUDP)
def handle_player_no_udp(client, data):
    # PLO 181 {GSHORT playerId}{GCHAR toggle}: drops the player from (or
    # returns it to) the "nearby" list the original client's UDP peer-to-peer
    # used. We have no UDP path, so only the set is kept.
    reader = PacketReader(data)
    player_id = reader.read_gshort()
    toggle = reader.read_gchar()
    if toggle:
        client.no_udp_players.add(player_id)
    else:
        client.no_udp_players.discard(player_id)


@handles(PacketID.PLO_HASPROCESSRUNNING)
def handle_has_process_running(client, data):
    # PLO 183 {GSTRINGLIST names}: does a process matching the list run? The
    # reference client answers PLI_PROCESSRUNNING {GCHAR flag}. This client
    # inspects no processes, so the true answer is 0.
    client._protocol.send_packet(PacketID.PLI_PROCESSRUNNING, bytes([32]))


@handles(PacketID.PLO_TAKESCREENSHOT)
def handle_take_screenshot(client, data):
    # PLO 184 {STR filename}: the reference client saves a screenshot under
    # that name. Writing a file a server names is not done here: the request is
    # surfaced and the embedder decides.
    emit(client, 'on_screenshot_request', _text(data))


@handles(PacketID.PLO_SERVEROPTIONS)
def handle_server_options(client, data):
    # PLO 198 {GINT5 serverOptions} (TClient.cpp:5054-5056: ignored unless more
    # than 4 bytes).
    if len(data) >= 5:
        client.server_options = PacketReader(data).read_gint5()


@handles(PacketID.PLO_FILEDECRYPTKEY)
def handle_file_decrypt_key(client, data):
    # PLO 104 {GSTRING file}{GCHAR purpose}{GINT5 x1}{GINT5 x2}: x1/x2 make an
    # 8-byte DES key; purpose 0 = .gpake, 1 = .enc. Kept for a consumer; no
    # decryption happens in this client.
    reader = PacketReader(data)
    name = reader.read_gstring()
    purpose = reader.read_gchar()
    x1 = reader.read_gint5()
    x2 = reader.read_gint5()
    keys = client.file_decrypt_keys
    keys.pop(name, None)
    keys[name] = (purpose, x1, x2)
    while len(keys) > MAX_DECRYPT_KEYS:
        del keys[next(iter(keys))]
    emit(client, 'on_file_decrypt_key', name, purpose, x1, x2)


@handles(PacketID.PLO_PING)
def handle_ping(client, data):
    # PLO 108 {GCHAR type}{GSHORT value}: type 0 is answered by PLI_PONG
    # {GCHAR 1}{GSHORT value}; type 1 stores the value (latency display).
    reader = PacketReader(data)
    kind = reader.read_gchar()
    value = reader.read_gshort()
    if kind == 0:
        client._protocol.send_packet(PacketID.PLI_PONG,
                                     bytes([33]) + _gshort(value))
    elif kind == 1:
        client.ping_value = value


@handles(PacketID.PLO_HTTPDOWNLOAD)
def handle_http_download(client, data):
    # PLO 109 {GINT5 modTime?}{GSTRING localfile}{GSTRING url}: download a URL
    # to a local file. A server must not make this client fetch URLs or write
    # files, so the request is only surfaced.
    reader = PacketReader(data)
    reader.read_gint5()
    local_file = reader.read_gstring()
    url = reader.read_gstring()
    emit(client, 'on_http_download', local_file, url)


@handles(PacketID.PLO_RC_FILEBROWSER_MESSAGE, PacketID.PLO_RC_CHAT)
def ignore_rc_only(client, data):
    # PLO 67 and PLO 74 go to RC/NC logins only (PlayerRCPackets.cpp:1114,
    # Server.h:612); a game-client connection never receives them. Named
    # ignore, so they do not count as unknown packets.
    return None
