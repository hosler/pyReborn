# CLAUDE.md - PyReborn Developer Guide

## Project Overview

**PyReborn** is a Python client library for Reborn game servers. The core has no
external dependencies. The graphical client needs pygame.

## Directory Structure

```
pyreborn/
├── __init__.py           # Exports: Client, Player, ListServerClient, RCClient, NCClient
├── client.py             # Client facade - session, state components, dispatch
├── client_actions.py     # Outbound action mixin
├── client_appearance.py  # Chat and player-appearance mixin
├── client_callbacks.py   # emit() + add_listener(): many subscribers per on_* slot
├── client_combat.py      # Sword and arrow simulation mixin
├── client_files.py       # File-transfer and board-modification mixin
├── client_gmap.py        # Multi-level map loading and adjacency mixin
├── client_movement.py    # Movement and position synchronization mixin
├── client_warp.py        # Warp and level-link transition mixin
├── client_state.py       # Client's state components (level/gmap/entities/...)
├── clock.py              # Clock: frame tick (50 ms default), sim_now() / script_now() / frame_now() / wall()
├── constants.py          # Simulation constants shared by library and game layers
├── gmap_coords.py        # Gmap grid lookups and wire-to-world conversion
├── palette.py            # Pygame-free player-colour palette (PLPROP_COLORS indices)
├── handlers/             # Packet handlers, one module per domain
│   ├── registry.py       # @handles(<PLO id>) table. Grep it to find a handler
│   ├── level.py          # level/board/warp        session.py  # handshake/auth
│   ├── entities.py       # players/NPCs            combat.py   # combat relay
│   ├── chat.py           # chat/RC                 files.py    # downloads
│   ├── scripts.py        # GS1/GS2 transport
│   └── server_misc.py    # admin message, ping, upgrade URL, option mask, request-only packets
├── protocol.py           # Socket connection + encryption
├── versions.py           # Version profiles: one per reference build token (type, cipher gen, per-build flags)
├── version_negotiation.py # Parse the server's allowed-versions refusal, pick a profile for the one re-login
├── features.py           # Client feature mask (enabled_features) + can_lay_items
├── sparring.py           # Level sparring-zone flag from the NPC script (blocks pause)
├── packets.py            # Packet parsing/building - CRITICAL for debugging
├── player.py             # Player dataclass
├── listserver.py         # Listserver authentication
├── rc_client.py          # Remote Control client
├── rc_link.py            # RCClient on a worker thread, for the F10 RC tools
├── nc_client.py          # NPC Control client
├── npc_handler.py        # NPC state tracking
├── gani.py               # GANI animation parser
├── update_packages.py    # .gupd update-package progress/events (PLO 105/106/187)
├── gs1_client/           # GS1 script transport/state package
│   ├── __init__.py       # Compatibility exports (see packets.py for the idiom)
│   ├── registry.py       # Handler tables + @_gs1_builtin/@_gs1_command
│   ├── board.py          # Board access helpers
│   ├── objects.py        # Object references and flag scopes
│   ├── host.py           # GS1ClientHost composition + core dispatch
│   ├── host_builtins.py  # get/set_builtin handlers
│   ├── host_commands_pre.py    # _GS1_PRE_COMMANDS stage
│   ├── host_commands_layer.py  # _GS1_LAYER_COMMANDS stage
│   ├── host_commands_npc.py    # _GS1_NPC_COMMANDS + _NPC_TAIL stages
│   ├── host_commands_main.py   # _GS1_MAIN_COMMANDS stage
│   ├── host_functions.py       # call_function + message_code
│   └── runtime.py        # ClientGS1
├── gs2_client/           # GS2 bytecode transport/state package
│   ├── __init__.py       # Compatibility exports. Re-exports BY VALUE, so
│   │                     #   monkeypatch the owning submodule, not this
│   ├── registry.py       # Builtin tables + @_gs2_builtin/@_gs2_object
│   ├── helpers.py        # CSV/image/admin-guild helpers
│   ├── objects.py        # Level/NPC/layer object wrappers
│   ├── objects_player.py # Engine/name/player object wrappers
│   ├── host.py           # GS2ClientHost composition + call_builtin/get_object
│   ├── host_objects.py   # @_gs2_object factories
│   ├── host_*.py         # One mixin per builtin table
│   ├── game_shell.py     # GameShell protocol: what GS2 reads from the hosting game
│   └── runtime.py        # ClientGS2
├── tiletypes.py          # Tile collision data
├── liftobjects.py        # Liftable/cuttable 2x2 tile patterns
├── sprites.py            # Sprite/tileset managers
├── sounds.py             # Sound manager
├── inventory_ui.py       # Inventory UI overlay
├── prefs.py              # ~/.config/pyreborn preferences (0600)
├── example_pygame.py     # Entry point
├── pygame_game.py        # GameClient - composes game/ mixins
├── pygame_screens.py     # Login/ServerSelect/browser screens
├── assets/
└── game/                 # GameClient mixins (rendering, input, world logic)
    ├── actions.py        # Player actions (grab/sword/attack/etc.)
    ├── assets.py         # Asset loading
    ├── callbacks/        # on_* wiring pulled out of setup.py
    │   ├── client_callbacks.py  # Client (network) callbacks
    │   └── gs1_callbacks.py     # GS1 engine callbacks
    ├── camera.py         # Camera/viewport tracking
    ├── chat_state.py     # ChatState: chat log, input, scrollback, PM composer (self.chat)
    ├── clocked.py        # ClockedMixin: game mixins read self.clock (the client's)
    ├── collision.py      # Tile/entity collision
    ├── combat_presentation.py # Hurt/death/respawn presentation timing
    ├── constants.py      # Screen/tile size constants
    ├── dev_ui.py         # F12 dev playground panel
    ├── flying.py         # Script-fired flying objects (shootfireblast/shootnuke)
    ├── frame_context.py  # FrameContext - per-frame state shared across passes
    ├── host.py           # GameHost: every GameClient attribute declared once, plus method stubs
    ├── hud.py            # HUD rendering
    ├── input.py          # Keyboard/input handling (edges latched until a tick)
    ├── interpolation.py  # Draw positions between the last two ticks
    ├── keymap.py         # Gameplay keys in one table (help rows, dispatch, GS1 keydown)
    ├── level_arrival.py  # LevelArrival: arrival/link-warp bookkeeping (self.arrival)
    ├── minimap.py        # GMAP minimap
    ├── overlays.py       # Ordered overlay stack (input priority, topmost first)
    ├── particles_state.py # Particles: presentation particle lists (self.particles)
    ├── push_grab.py      # PushGrab: push/grab/pull hold state (self.push)
    ├── rc_ui.py          # F10 RC tools overlay (staff admin panel)
    ├── render.py         # Core render loop
    ├── render_cache.py   # RenderCache: derived render state only (self.render_cache)
    ├── render_collect.py # Entity collection, sorting, and interpolation
    ├── render_effects.py # Particle/effect rendering
    ├── render_entities.py # Player/NPC/baddy rendering
    ├── render_gani.py    # Animated-entity rendering
    ├── render_layers.py  # Scripted-layer rendering
    ├── render_objects.py # Item/object rendering
    ├── render_shared.py  # Shared entity-rendering definitions
    ├── render_text.py    # Entity text and speech-bubble rendering
    ├── render_world.py   # Tile/level rendering
    ├── settings_ui.py    # F9 settings overlay
    ├── setup.py          # GameClient init/setup
    ├── theme.py          # UI palette + emblem/panel helpers (reskin here)
    ├── transition.py     # TransitionState: level-transition slide/hold (self.transition)
    ├── ui.py             # Menus/dialogs
    └── viewport.py       # Viewport sizing/scaling

game_tester/              # Automated QA framework
├── __init__.py           # Exports all modules
├── login.py              # login_client/login_session - the ONE connect+login
│                         #   path, with guaranteed cleanup. Use it. Do not
│                         #   hand-roll connect/login (that leaked sockets).
├── game_bot.py           # Headless bot wrapper for Client (GameBot.ACTIONS)
├── bug_detector.py       # Anomaly detection utilities
├── multi_bot.py          # Multi-bot coordination (PvP, visibility)
├── test_scenarios.py     # Scripted test cases
├── explorer.py           # Autonomous AI exploration
├── reporter.py           # JSON/HTML report generation
├── screenshots.py        # Level capture (PNG/ASCII)
├── packet_coverage.py    # RC/NC packet coverage harness
├── version_probe.py      # Live login probe across client versions
├── gmap_tests.py         # GMAP coordinate-crossing suite
├── shoot_tests.py        # Live multi-bot PLI_SHOOT/SHOOT2 relay (default run, --shoot; gmap case under --gmap)
├── gs2_tests.py          # GS2 bytecode transport suite
├── fixtures.py           # FixtureFile/provisioned_file: QA files that are removed again
├── tier1_tests.py        # Board modify / large files
├── tier2_tests.py        # Bomb/arrow/horse/flagdel relay
├── tier3_tests.py        # Freeze/say2/triggeraction/serverwarp
├── tier5_tests.py        # GS2 bytecode transport integrity
├── render_smoke.py       # Render smoke test
├── exercise.py           # Ad-hoc exercise script
├── exercise_nc.py        # NC exercise script
├── exercise_rc.py        # RC exercise script
└── __main__.py           # CLI entry point
```

## Quick Start

```bash
# Run pygame client
python -m pyreborn.example_pygame <username> <password> localhost 14900

# Run automated QA tests
python -m game_tester --host localhost --port 14900
```

**Controls:** Arrows=Move, A=Grab, S/Space=Sword, D=Weapon, Q=Inventory,
Enter=Chat, F1=Debug, F2=Warp, F10=RC tools, F11=Level edit, F12=Dev playground

---

## In-game RC tools (F10)

A staff account gets the admin surface inside the game client. F10 opens a
five-tab panel: Chat (RC chat + broadcast), Players (props, kick, warp-to-me,
ban/unban, comments, rights), Accounts (list, details, create, delete, ban),
Server (flags, options, folder config, reload levels) and Files (the RC file
browser: browse, download, upload, rename, move, delete).

**RC is a SECOND connection, not a mode of the game one.** The reference
server hands RC logins to its own player class (GServer-v2 `PlayerRC`). A
game-client connection never handles RC packets. It bubbles them to the base
handler, which drops them. So `rc_link.RCLink` logs in again as client type
RC2, on a worker thread. The panel talks to it through a command queue and an
immutable `snapshot`, so no RC work touches the frame loop's socket.

Know these consequences before you change any of it:

- The first F10 press opens that connection. Before then no second login
  exists, so a player without rights never makes one. `GameClient(client,
  password=...)` carries the credentials (`example_pygame.py` passes them).
- **Authenticating is not proof of RC access.** A server that ignores the
  client type logs the account in as an ordinary player, then silently drops
  every RC packet. `RCLink` therefore waits for a packet only an RC is ever
  sent (`_EVIDENCE_IDS`: the login chat lines, the upload ceiling, or a
  probe's answer) before it reports `ready`. Without one it says "no RC
  access".
- An RC connection must NOT enter the world. pygserver skips the start-level
  warp for it, exactly as `PlayerRC::sendLogin` does. A staff player holding
  both connections would otherwise spawn a visible duplicate of themselves.
- Every destructive action confirms first (Y/N). A single-flag edit sends the
  whole flag set back, because `PLI_RC_SERVERFLAGSSET` replaces all of them
  server-side.
- RC downloads land in `~/.local/share/pyreborn/rc_downloads/{host}_{port}/`
  (`$PYREBORN_RC_DOWNLOAD_DIR`), deliberately NOT the asset download cache.
  That cache is keyed by normalized basename and revalidated every login, so
  an arbitrary admin download written into it would poison it.

## The dev playground: level editor (F11) and script tools (F12)

Staff get a live world-building environment on top of the RC session.

**F11 — level edit mode.** Not modal. The world stays live and the player
keeps walking while the grid is up. Tools are `1` paint, `2` rectangle, `3`
pick, `4` select and `5` object. `P` opens the tileset palette, `G` the grid,
`[`/`]` size the brush, and right-click always picks. Ctrl+Z/Y undo and redo,
Ctrl+C/V copy and paste a selection, Ctrl+S saves the level, Ctrl+R reloads
it. `game/editor/state.py` holds the pure rules (brush geometry, undo,
selection) and needs no display to test. `game/editor/editor.py` owns the
wire.

**F12 — dev playground.** Tabs for NPCs, weapons, classes, a script console
and the level list. It owns the NC (NPC Control) connection through
`nc_link.NCLink`, a THIRD login next to the game and RC ones, on the same
worker-thread contract as `RCLink`. Scripts open in `game/text_editor.py` and
reach the server only on an explicit Ctrl+S.

**On a gmap, only the segment you stand in is editable.**
`PLI_BOARDMODIFY` carries no level name. The server resolves the tiles against
the SENDER's own sub-level origin (GServer-v2 PlayerClientPackets.cpp:122).
Painting the segment next door paints the same local square of your own
segment instead. That is a mirrored edit to a level you never looked at.
`LevelEditor._reject_other_segment` refuses those clicks and names the segment
to walk into. The inbound delta follows the same rule.
`handle_board_modify` applies it to the level scope (`_level_scope`), which a
`.gmap` scope resolves to the segment the receiver stands in. An adjacent
preload holds the scope only for the length of its own block, which ends with
the player's own PLO_LEVELNAME.

**F10 and F12 stop movement. F11 does not, on purpose.** The panels are modal
for events, but `_handle_input` polls `key.get_pressed()` every frame. The
arrow keys that scroll a row also walked the player around under the open
panel. `InputMixin._admin_overlay_captures_keys` gates the held-key path. Edit
mode stays walkable, because that is how a builder reaches the tile to paint.

Panel key hints are (key, label) pairs that `theme.draw_key_hints` renders as
key caps. They are not a "K kick · B ban" string. A run of dim same-size text
reads as noise, and no split rule fits every hint ("Ctrl+S save",
"F10/Esc close" and prose all start differently). Use only glyphs pygame's
default font has. "↑↓" draws as tofu boxes, so the hints say "Up/Dn".

### What works against a non-pygserver server

Verified live against GServer-v2 (the `xtjoeytx/gserver-v2:latest` image, driven
through `game_tester/fake_listserver.py` — GServer defers EVERY login, including
RC and NC, to a list server, so testing it offline needs one):

| Feature | GServer-v2 | Why |
|---|---|---|
| game login, RC login, NC login | works | RC needs `isStaff()` AND an account `IPRANGE` the connecting IP matches; NC needs the same |
| RC panel reads: options, accounts, player props, rights, comments, bans | works | reference packet shapes |
| RC file browser: rights, cd, listing, download | works | needs `FOLDERRIGHT` lines on the account |
| tile painting + undo | works | `PLI_BOARDMODIFY` is gameplay |
| NC weapon list, weapon scripts, level list, NPC scripts | works | `PlayerNC.cpp` handles the whole set |
| `/updatelevel <level>` | works | GServer's own RC command (Server.cpp:2370) |
| level export (serialize + file-browser upload) | works | the upload is ordinary protocol. See "What the export used to lose" below |
| `/savelevel`, `/eval`, `/sign`, `/chest`, `/link` | pygserver only | invented here; GServer ignores unknown RC commands |

Two facts the reference server taught us, both now handled in the client:

- Its file browser answers `FILEBROWSER_START` with the account's folder
  RIGHTS and no listing. It then accepts a `CD` only for a name that matches
  one of them, trailing slash included (`world/`, not `world`). The Files tab
  therefore lists those rights as its rows until a directory is open.
  `folder_targets()` derives them.
- The `localhost = true` option skips list-server verification. Only a build
  newer than the published image has it.

#### Running the QA suites against GServer-v2

The whole suite passes against the reference server, but four environment facts
have to hold first. Each one fails as a plausible-looking client bug:

```bash
../.venv/bin/python -m game_tester.fake_listserver      # 127.0.0.1:14922
docker restart opengraal2-reborn-server-1               # it links on startup
GSERVER_ACCOUNTS_DIR=<world>/accounts ../.venv/bin/python -m game_tester
```

- The container writes its account files as **root**, so the QA fixture cannot
  rewrite them and `reset_account_position` reports nothing. render_smoke's
  `[ENV WARNING]` block names the checks that then fail. Take ownership of the
  `testbot*.txt` files once, and GServer keeps writing them in place.
- The fixture must also **restock ammo**. GServer persists the count after a
  shot, so the run that fires leaves `ARROWS 0` and the next run sees no
  `PLO_ARROWADD` at all.
- `level_parsing` needs the `qa_testlevel.nw` fixture in the served world
  directory. It ships in `GServer-v2/bin/servers/default/world/`.
- GServer indexes its file system at **startup**. A level file copied in while
  it runs stays invisible until a restart.

Which transport carries which edit, and why it matters:

| Edit | Transport | Live for others? |
|---|---|---|
| tiles | `PLI_BOARDMODIFY` | immediately |
| NPC add/move/delete/script | NC | immediately |
| signs, chests, links | RC chat commands (`/sign`, `/chest`, `/link`) | after the server resends the level |
| the level file | `/savelevel` over RC | on `/reloadlevel` |

Board editing is deliberately NOT staff-gated. `PLI_BOARDMODIFY` is ordinary
gameplay (cutting bushes, lifting pots, GS1 `updateboard`), so a rights check
there would break the game for everyone. Only the SAVE is gated, on
`PLPERM.UPDATELEVEL`.

**The client never writes a level file.** `/savelevel` asks the SERVER to
serialize the level it holds, because that copy is the only one that knows
every NPC's script. A client that serialized its own view would drop the
scripts it never fetched and overwrite a working level with the loss.

Three wire bugs this work uncovered, all of which had been invisible because
nothing ever read the state back:

- pygserver decoded board-modify tile ids as raw little-endian bytes instead
  of GSHORT (the encoding `Level::alterBoard` reads, Level.cpp:1494). It
  relayed the sender's bytes verbatim, so the QA relay test passed while the
  server's own board filled with garbage ids — tile 314 stored as 23074. It
  surfaced only when a save refused to write an id above 4095.
- `Client.modify_board` patched the level named by the old single stream
  field (now `_level_scope`), which is stream-routing state: preloading an adjacent gmap segment moves it
  without moving the player. The edit went to the server correctly and then
  patched the wrong cached board, so the painter's own view never changed.
- NC logins could not work at all. pygserver's login parser always consumed an
  encryption-key byte, but gen-2 client types (RC and NC) never send one, so
  every NC login desynced by one byte and was refused as an unknown protocol.

### What the export used to lose

The export was first tested end to end against GServer-v2 on 2026-08-02. It
uploaded a level, the server wrote the file, and the server read it back. The
proof is a diff of the exported file against the reference server's own copy of
the same level. That diff found three losses. All three were silent, and all
three destroyed content the client already held:

- **Every baddy vanished.** `serialize_level` wrote no `BADDY` block at all.
  Position, type and all three verses ride `PLO_BADDYPROPS` (`BADDY_PROPS`
  8-10), so the client always had them. The writer now emits the reference
  server's own format (Level.cpp:900-908): `BADDY x y type`, then exactly
  three verse lines, then `BADDYEND`. An unset verse must still write an EMPTY
  line, because the reader counts lines (LevelLoader.cpp:804). The type goes
  out as the numeric id, which is what the reference writer emits and what its
  reader takes beside a name (LevelBaddy.cpp:44-62).
- **Every chest lost its sign index.** `_chest_records` hard-coded -1. The
  index is the last byte of `PLO_LEVELCHEST` for an unopened chest
  (Level.cpp:153), and the parser already decoded it, but the handler threw it
  away. `client.chest_signs` now keeps it. -1 stays the fallback for a chest
  this session only ever saw already open, because the 3-byte form carries no
  index.
- **Every sign grew a blank line per round trip.** A sign arrives with a
  trailing newline, and `SIGNEND` goes on the line below it. Writing that
  newline put a blank line INSIDE the block, which reads back as part of the
  sign. `_block_text` strips it now.

A level with a baddy is the common case, so the first one turned any export
into content destruction. Nothing caught it, because no test ever read an
exported level back.

`tests/unit/test_level_editor.py` and `tests/unit/test_dev_playground.py`
cover the editing rules offline. `game_tester/render_smoke.py`'s `tier5a`/
`tier5b` checks draw every tool and paint a tile through a live server, which
is the only place the overlay's rects and the wire round trip are exercised
together.

`tests/unit/test_rc_tools.py` pins the panel's gating and the link's threading
contract offline. RC packet SHAPES are pinned by
`tests/unit/test_rc_filebrowser_wire.py` here and
`pygserver/tests/test_rc_reference_packets.py` on the server. Both build their
fixtures from hand-written reference bytes, so the two sides cannot drift
together again. They had: pygserver's flags, file-browser, player-props, ban
and account responses all crashed or sent the wrong layout until 2026-08-01.
Nothing noticed, because no client had ever asked for them.

---

## Automated QA Testing (game_tester)

The `game_tester` module runs headless automated tests against the game client
and server.

### Running Tests

```bash
# Run all tests (single-bot + multi-bot)
python -m game_tester

# Run with specific server
python -m game_tester --host localhost --port 14900

# Multi-bot tests with 3 bots
python -m game_tester --bots 3

# Single-bot tests only
python -m game_tester --single

# Explorer AI mode (autonomous wandering for N seconds)
python -m game_tester --explore 60

# Save reports (JSON + HTML)
python -m game_tester --report my_report

# Behavioural fingerprints against live servers (see below)
python -m game_tester --behaviour
python -m game_tester --behaviour --behaviour-server "Login"
python -m game_tester --behaviour --behaviour-server "Login" --rebaseline
```

### Behavioural fingerprints (`--behaviour`)

**Run this after ANY change to the GS2 VM or client host.** The other suites
cannot detect a *branch flip* in real server content. If a semantic change makes
a server's own scripts take the wrong path, you get no error, no warning and no
failing test. The client silently builds nothing. That is how a
`gs2_compare(<object>, null)` change broke the public Login server on 2026-07-24
while all 754 tests passed.

`--behaviour` logs into each known server with a real `GameClient`. It pumps a
fixed window of frames. It then asserts ~34 invariants against
`game_tester/behaviour_baselines.json`, in four families:

- **structure** — GUI root, named-control and control-class counts. Also which
  weapons load and which must *never* load, event and host-call volumes, no new
  missing builtins, and no new warning templates.
- **content** — `tree_nodes`, `list_rows`, `text_controls` and the
  `required_filled_controls` pin. **Structure alone is not enough.** On
  2026-07-25 the Login server list came up completely EMPTY. Every structural
  count stayed inside its band, so the harness reported 25/25 over a broken UI.
  A control that exists is not a control that has anything in it.

  Do NOT pin a control whose population depends on which row the listserver
  returns first. That is why `serverlist_description0`, `serverlist_eventnews`
  and `serverlist_tablestab` left Login and Login DEV on 2026-07-26. They belong
  to the Account Info pane. `Rescripted_Serverlist`'s `showLoginInfo()` builds
  that pane only when the first listed server is a `"P "` or `"3 "` entry. A
  `"U "` server first yields a blank-named root folder, because
  `serverlistcats[4]` is unset. Its auto-select instead runs
  `showServerListEntry(serverlistentries[0])`. The unset `id` reads 0.0, so
  `node.id >= 0` HOLDS, and the faithful engine builds the MAP pane for that
  first row. That pane is `Serverlist_Map`, with unfetchable
  `login_servermap_*` art and therefore a 0×0 size, plus per-tick
  `updateServerMapIcons` host calls. Login was re-baselined for this on
  2026-07-26.

  Under the pre-lattice `to_num` compare, the `this.selectedserver == entry`
  guard at weapon-Rescripted_Serverlist.txt:559 was spuriously TRUE
  (`<unset> == "<row string>"`). It returned early and built neither pane. The
  earlier claim that `node.id >= 0` fails was a mis-attribution of that masking.
  Either way, pane choice depends on payload order, so the pruned pins stay
  pruned. `serverlist_serverlist` is the real list-is-populated signal. Keep
  that one.
- **geometry** — `within_parent`, `nonzero_area`, `window_layout`. These catch a
  layout that collapses without changing any count. An unimplemented
  `GuiFrameSetCtrl` left Global Chat's cells at their constructor defaults, with
  *identical* roots, named controls, controls, tree_nodes and list_rows to the
  healthy capture.
- **assets** — `assets_refused`, a ceiling rather than a band. It counts the
  files the server declined to send. A refusal is a fact about the SERVER's
  content, not about our engine. The login serverlist asks for a per-server icon
  that most servers never published. Counting those as engine warnings pinned
  `no_new_warnings` red on four servers, for something no client change could
  fix. The harness counts them separately instead, and only a *jump* fails.
  Asking for art nobody has is a client bug even though each refusal is not.
  Fewer refusals always passes.

A server's most interesting UI often exists only after someone opens it. A
target may therefore list `open_ui` entries (`"<weapon vm>:<function>"`) that
the harness invokes after the observation window. Login opens
`-Serverlist_Chat.openChat`. **Only ever list openers that build UI locally.** A
function that sends is a live action on someone else's server.

Bands are loose enough to survive normal content churn and tight enough to catch
a branch flip. When a real content or engine change moves a metric legitimately,
re-baseline **that server** with `--rebaseline` and say why in the commit. That
flag keeps the curated pins, and it seeds pin kinds added since the baseline was
recorded. `--rebaseline-pins` resets them.

`tests/fixtures/fingerprint_login_{good,broken,emptylist,layout}.json` are real
captures of the healthy server and of three different outages.
`tests/unit/test_behaviour_fingerprint.py` replays them offline. "Does this
still catch THE outage?" therefore stays answerable with no network, even after
a re-baseline. The `emptylist` and `layout` fixtures also assert the *converse*.
The structural invariants alone would NOT have caught either one.

### GS1 client-engine conformance (`--gs1-client`)

`python -m game_tester --gs1-client` pins the CLIENT-side GS1 engine against the
decompiled reference client. It runs `pyreborn/gs1_client.py` inside the real
Client, GameClient and NPCHandler stack, with the SDL dummy driver.

Each of the 79 rows in `game_tester/gs1_client_conformance.py` is an executable
transcription of one FourPlay citation. The row carries that citation as a
`Preagonal/FourPlay/quattroplay/src/...` file:line reference. The rows cover
footprint blocking and dontblock, touchtestd touch, timeout=0 cancel,
setani-vs-setcharani, say/say2/message/sign ordering, tiles[]/updateboard, hurt
half-hearts, putbomb/putexplosion wire+local pairs, hideimg(s),
hidelocal/showlocal, selectedweapon, an NPC's whole-map x/y on a 3x3 gmap, a queued `move` and a write on `npcs[i]`.
A semantic change that breaks a row therefore contradicts a cited reference
line, not a guess.

The suite starts its own throwaway pygserver and never targets `--host`. If that
server fails to start, the suite skips wholesale. A full run takes about 12
seconds.

Two delivery gotchas are baked in, and the module docstring records both.
Weapon-channel scripts must be ONE line, because pygserver's weapon-text builder
skips the newline→0xa7 GS1 wire mangling. The `weapon_multiline_truncation`
divergence row pins that. Every fixture weapon also ships an empty `.gs2bc`
cache. Without it, a gs2test binary in the checkout compiles GS1-style bodies as
GS2, and the cases silently run in the GS2 VM instead of the engine under test.

Rows marked `[PINNED DIVERGENCE]` assert the current known-divergent shipping
state: stacked-sign collapse and weapon truncation. They go red when someone
fixes the server side.

### Test Categories

| Category | Tests | What It Checks |
|----------|-------|----------------|
| **Connection** | `connection_stability` | 5s stable connection, no disconnects |
| **Level Data** | `level_data` | Tiles loaded, valid tile values |
| **Movement** | `movement_all_directions`, `collision_detection`, `walk_to_target` | 4-direction movement, wall collision, pathfinding |
| **Combat** | `sword_attack`, `multi_pvp_combat` | Sword in 4 directions, PvP damage application |
| **Chat** | `chat_roundtrip`, `multi_chat` | Own message echo, message relay between players |
| **Visibility** | `multi_visibility` | Players can see each other |
| **Items/NPCs** | `item_detection`, `npc_visibility` | Ground items detected, NPCs received |

### Using GameBot Programmatically

```python
from game_tester import GameBot, BugDetector

bot = GameBot("testbot", "localhost", 14900)
bot.connect()

# High-level actions
bot.walk_to(35, 35, timeout=10.0)
bot.sword_attack(direction=2)  # 0=up, 1=left, 2=down, 3=right
bot.say("Hello world")
bot.pickup_item(x, y)
bot.warp_to("othermap.nw", 30, 30)

# Check for bugs
result = BugDetector.check_position_sync(bot.client, expected_x, expected_y)
if not result.passed:
    print(f"Bug: {result.message}")

# Get detected issues
for issue in bot.get_issues():
    print(f"[{issue.severity}] {issue.description}")

bot.disconnect()
```

### Multi-Bot Testing

```python
from game_tester import MultiBotTest

test = MultiBotTest(num_bots=2, host="localhost", port=14900)
test.connect_all()

# Test player visibility
result = test.run_visibility_test()
print(f"Visibility: {'PASS' if result.passed else 'FAIL'}")

# Test PvP combat
result = test.run_pvp_test()
print(f"PvP: {'PASS' if result.passed else 'FAIL'}")

# Test chat between players
result = test.run_chat_test()
print(f"Chat: {'PASS' if result.passed else 'FAIL'}")

test.disconnect_all()
```

### Explorer AI Mode

```python
from game_tester import GameBot, ExplorerBot

bot = GameBot("explorer", "localhost", 14900)
bot.connect()

explorer = ExplorerBot(bot)
result = explorer.explore(duration=60.0, verbose=True)

print(f"Tiles visited: {result.tiles_visited}/4096")
print(f"Actions: {result.actions_performed}")
print(f"Anomalies: {result.anomalies_detected}")

explorer.print_coverage_map()  # ASCII coverage visualization
bot.disconnect()
```

### Screenshots

```python
from game_tester import GameBot, ScreenshotCapture

bot = GameBot("screenshot", "localhost", 14900)
bot.connect()

capture = ScreenshotCapture()

# PNG screenshot (requires PIL)
png_data = capture.capture_level(bot.client, scale=8)
with open("level.png", "wb") as f:
    f.write(png_data)

# ASCII fallback (no dependencies)
ascii_map = capture.get_ascii_level(bot.client)
print(ascii_map)

bot.disconnect()
```

### Known Detectable Bugs

The framework detects:
- **Position desync** - Client and server positions do not match
- **Stuck detection** - The bot cannot move for an extended period
- **Out of bounds** - The player is outside the level boundaries
- **Position discontinuity** - A sudden teleport or jump
- **PvP damage not applied** - Attacks do not reduce hearts
- **Chat not relayed** - Messages do not reach other players
- **Level data missing** - Tiles did not load
- **Invalid tile values** - Corrupted tile data

---

## Critical: Player Property IDs

Each player prop has a specific byte size. A wrong size misaligns the parser.

```python
# Single byte props (value = byte - 32)
PLPROP_NICKNAME      = 0   # STRING: 1 byte len + chars
PLPROP_MAXPOWER      = 1   # 1 byte
PLPROP_CURPOWER      = 2   # 1 byte
PLPROP_RUPEESCOUNT   = 3   # 3 bytes (gInt)
PLPROP_ARROWSCOUNT   = 4   # 1 byte
PLPROP_BOMBSCOUNT    = 5   # 1 byte
PLPROP_GLOVEPOWER    = 6   # 1 byte
PLPROP_BOMBPOWER     = 7   # 1 byte
PLPROP_SWORDPOWER    = 8   # 1 byte, or 1 + string if raw >= 30  (see below)
PLPROP_SHIELDPOWER   = 9   # 1 byte, or 1 + string if raw >= 10  (see below)
PLPROP_GANI          = 10  # STRING: 1 byte len + chars
PLPROP_HEADIMAGE     = 11  # STRING: 1 byte len + chars
PLPROP_BODYIMAGE     = 13  # STRING: 1 byte len + chars
PLPROP_X             = 15  # 1 byte (tiles * 2, half-tile precision)
PLPROP_Y             = 16  # 1 byte (tiles * 2, half-tile precision)
PLPROP_SPRITE        = 17  # 1 byte (direction in lower 2 bits)
PLPROP_STATUS        = 18  # 1 byte
PLPROP_CURLEVEL      = 20  # STRING: 1 byte len + chars
PLPROP_ACCOUNTNAME   = 34  # STRING: 1 byte len + chars

# CRITICAL: These are NOT position props!
PLPROP_OSTYPE        = 75  # STRING: 1 byte len + chars (NOT X2!)
PLPROP_TEXTCODEPAGE  = 76  # 3 bytes gInt (NOT Y2!)

# High-precision position (2 bytes each)
PLPROP_X2            = 78  # 2 bytes (gShort, pixels/16 = tiles)
PLPROP_Y2            = 79  # 2 bytes (gShort, pixels/16 = tiles)
PLPROP_Z2            = 80  # 2 bytes (gShort)

# GATTRIBs are strings -- but the block is NOT contiguous. Ids 42-45 and
# 50-53 sit inside the apparent range and are NOT gattribs (ATTACHNPC,
# GMAPLEVELX, GMAPLEVELY, Z, ...). A naive `GATTRIB1 <= id <= GATTRIB30`
# range test reads those as length-prefixed strings and corrupts the rest
# of the packet -- that was a live pygserver bug, fixed 2026-07-25. Derive
# the real ids from reborn_protocol.props.PLAYER_PROPS, never from a range.
PLPROP_GATTRIB1-30            # STRING: 1 byte len + chars
```

### Sword/shield power: the bias forms

Oracle: `GServer-v2/server/src/utilities/PropertySerializers.cpp`
(`PropertySwordPower::serialize` / `::deserialize`, and the shield pair).

```
sword:  power 0             -> single byte 0
        power 1..4, no image -> bare byte = power
        otherwise            -> byte = power + 30, then a length-prefixed image
shield: same, with bias 10 and bare range 1..3
```

When you receive a value, `raw < bias` is a bare power. `raw >= bias` means
`power = raw - bias`, followed by the image. **A branch on `power > 4` instead
reads an image string that is not on the wire, and desyncs every following
property in the packet.** Bare powers 1..4 get a synthesized default name
(`sword{N}.png`, or `.gif` on classic servers).

Do not hand-roll any of this. `reborn_protocol.props` owns the descriptor tables
(`PLAYER_PROPS`, `NPC_PROPS`, `BADDY_PROPS`) plus `decode_value`, `encode_value`
and `parse_prop_stream`. It replaced six independent parsers across this client
and pygserver, which is what let them drift apart.

Two more traps from the same fix:
- `PLPROP_COLORS` is 5 bytes unless the server runs `servermode = newworld`
  (then 8, announced by PLO 177). The server picks the width from that
  server-wide mode, NOT from the client version. `pyreborn/colors_width.py`
  owns the rule for BOTH directions: 177 -> 8; else the session's parse
  evidence (`colors_seen_5/8`); else 5. Send paths (`send_colors`,
  `RCClient.encode_player_props`) use `colors_len_in_force()`. The client
  never sends NPC colors (the reference reads those at 5 regardless).
- Property streams arrive in ASCENDING id order. A strict parser STOPS at the
  first descending id instead of raising an error, so an out-of-order writer
  makes entities silently arrive half-populated.

### X2/Y2 Decoding (High Precision Position)

```python
def decode_position(b1, b2):
    """Decode 2-byte high-precision position."""
    b1 = b1 - 32
    b2 = b2 - 32
    value = (b1 << 7) | b2
    pixels = value >> 1
    if value & 0x0001:  # Sign bit
        pixels = -pixels
    return pixels / 16.0  # Convert to tiles
```

## Critical: Packet Parsing Rules

### Parser Alignment
**Every prop must consume the correct number of bytes.** If one prop consumes
the wrong count, every later prop is misaligned and you read garbage.

Common symptoms of misalignment:
- Y position jumps randomly (e.g., smooth movement then sudden jump to 39.5)
- Properties appearing with wrong values
- Parser reading string data as prop IDs

### Other Player Movement

Other player positions come via **PLO_OTHERPLPROPS (packet 8)**, NOT PLO_TOALL (packet 13).

```python
# In client.py _handle_packet:
elif packet_id == PacketID.PLO_OTHERPLPROPS:
    props = parse_other_player(data)
    # props contains: id, x, y, ani, sprite, level, etc.
```

### parse_other_player Must Handle All Props

The `parse_other_player` function in packets.py needs a handler for EVERY prop
type that can appear. Watch these:
- Props 78, 79, 80 (X2, Y2, Z2) - 2 bytes each
- Props 75, 76 (OSTYPE, CODEPAGE) - string and 3-byte gInt
- All GATTRIB props (46-74) - strings

A prop that falls through to the default `else` clause skips only 1 byte. That
misaligns every multi-byte prop after it.

## Sprite Positioning Rules

**All sprites use top-left positioning with NO offsets.**

```python
# Correct - sprites render at entity position
self.screen.blit(sprite, (x, y))

# WRONG - do not center sprites
self.screen.blit(sprite, (x - w//2, y - h//2))  # NO!
```

## Liftable objects are tile PATTERNS, not a tile type

A bush, a sign, a pot and a stone are not tile types. The reference client
carries a table of five 2x2 TILE-ID PATTERNS, the tiles that replace each one
when it comes off the ground, and the sprite to draw over the player's head:
`liftobj` / `liftobjreplace` / `liftsprites`, at
`Preagonal/FourPlay/quattroplay/src/TInitStatics.cpp:1510-1523`, driven by
`TPlayer::liftObjects` (TPlayer.cpp:1926). `bushobj` / `bushobjreplace`
(TInitStatics.cpp:1502) are the separate set a SWORD cuts, used by
`TPlayer::slayBushes`. `pyreborn/liftobjects.py` transcribes all of it.

Three rules fall out of the table, and this client used to break all three:

- **Glove power is an index ceiling, not a per-object cost.** The loop is
  `for (i = 0; i <= getGlovePower() + 1; ++i)`, so a bare hand reaches rows 0
  and 1, and each glove adds one row. There is no "a rock costs power 1"
  attribute anywhere. A row out of reach simply never matches, so there is
  also no "you need a better glove" message to print.
- **An object is all four tiles**, matched at whichever of the four alignments
  puts the touched tile inside it. Three matching tiles are not an object.
- **Lifting writes that row's own replacement tiles**, not the level's grass
  tile. The stump under a bush is not the ground under a pot. The reference
  sends the change (`modifyBoard(..., true)`), so other players see it.

This replaced `assets/tile_corrections.json`, a hand-tagged overlay of invented
tile types (BUSH/POT/ROCK/SIGN) that a person authored through an in-client
editor. It was gitignored, so a fresh clone had NO liftable objects at all and
grab silently did nothing. The five-row table needs no per-install data and
finds every bush in a level on the first run.

Tile types themselves still come from `tiletypes1.dat` / `tiletypesnw.dat`
(see tiletypes.py), and nothing overrides them per client any more. Tests that
need a blocking or water tile derive the id from the loaded table rather than
inventing one.

## Draw layers and depth sort

Every drawable object has a layer index. The layer decides the stage at which
the engine draws it. Depth sorting happens WITHIN a layer, never across layers.
An object on a lower layer is always behind an object on a higher layer, whatever
their Y values are.

| Layer | Set by | What sits there |
|---|---|---|
| -1 | (not reachable by script) | the tile board. NPCs never draw here |
| 0 | `drawunderplayer` | walkable ground: rugs, shadows, floor decals |
| 1 | default; `blockagain` restores it | the player, NPCs, laid items, baddies, chests |
| 2 | `drawoverplayer` | door frames, banners, tree canopy - anything that hangs above a head |
| — | `seteffect` | the day/night tint. A screen-wide translucent rectangle |
| 3 | `drawaslight` | light effects. Above the tint, so the tint does not dim them |
| 4 | `changeimgvis <n>` with n >= 4 | the GUI band. X/Y are SCREEN PIXELS, not tiles |

`drawovertrees` was probably meant to return an NPC to layer 1, and scripts cite
it often, but the reference client does nothing with it. Do not implement it as
a layer change. `blockagain` is the real way back. Oracle for the table:
`GServer-v2/bin/docs/scripting-gs1-variables.md` "Draw layers".

Within one layer, objects sort by the Y of their bottom-center point,
`(x + 0.5 * width, y + height)`. If A's bottom-center is above B's, A draws
first. Only the Y term decides the order; the X term defines the point.
`_depth_sort_key(world_y, height_tiles)` in `game/render_collect.py` is that Y
term, and every collector must pass a height in the same world-tile frame.

What the client does today: `_render_scene` in `game/render.py` runs board, then
entities, then the `seteffect` tint, then deferred additive lights, then the
vis>=4 GUI band. `_Entity` carries a `band`, and the entity pass sorts on
`(band, depth)`, so `drawunderplayer` and `drawoverplayer` move a whole NPC body
between layers. Chests and ground items are entity-pass rows too, first in
`_ENTITY_PASSES` so a tie keeps them under a character.

Bombs, projectiles, thrown objects and server explosions are entity-pass rows
too, through the `world_draws` queue on `FrameContext`. So are world `showimg`
layers at `vis == 1`, through `_collect_showimg_layers`, which reads the NPC
`imgs` stores and the weapon stores and emits one row per layer.

The reference client is the oracle for that last one. A layer object inherits
the level-object base (`TShowImg.cpp:49`), and NPC collection appends each one
to the SAME list the player, the NPC bodies and the baddies live in
(`TServerNPC.cpp:1949-1955`, `TShowImg.cpp:710`, `TPlayer.cpp:3550`). That list
is sorted once, whole (`TPlayer.cpp:3640-3642`), and walked in that order
(`TPlayer.cpp:3651-3670`). There is no nested per-NPC draw. `setLayer` maps vis
0 to layer -1, vis 1 to layer 0, vis 2 to layer 1, vis 3 to layer 8, and vis
n >= 4 to layer n + 6 (`TShowImg.cpp:321-344`). Players, NPC bodies and baddies
are all layer 0 (`TLevelObject.cpp:17`, `TServerPlayer.cpp:524`,
`TServerNPC.cpp:1110`), and a layer's order point is its own bottom edge
(`TShowImg.cpp:124-125`). A `vis == 1` layer therefore competes with the player
by its own Y. Everything else keeps riding its owner's slot: `vis == 0` draws
before the owner's body, `vis == 2` and `vis == 3` after it.

An idle context has no entity pass to flush the row, so `_render_npc_layers`
draws a `vis == 1` layer itself when `FrameContext.sorts_world_layers()` is
false. That is what keeps `render_smoke` (which calls the renderers directly)
drawing the same scene the live client does.

## GMAP Coordinate System

**Do not re-derive this math inline.** `reborn_protocol.coords` owns it for both
this client and pygserver. Independently-written copies caused the repeated
coordinate-frame bugs: props frame, door frame, edge-warp frame, gani anchor,
and cross-seam collision.

```python
from reborn_protocol.coords import (
    segment_index, segment_at, world_to_local, local_to_world,
    segment_origin, level_index, in_level_bounds,
    camera_origin, world_to_screen, screen_to_world, visible_tile_range,
)
```

Local coords are 0-63 within a segment. The world coordinate is
`local + grid * 64`.

### Per-level stores

Signs, chests and ground items use the level name as their first key. Their wire
coordinates are level-local, and two segments can hold the same local position.
Items stayed flat until 2026-07-31, so every item off the origin segment drew in
segment zero.

Baddies and horses follow the same rule. Their wire coordinates are level-local,
so both stores use the level name as their first key. A `PLO_BADDYPROPS` update
carries an id but no level; it searches for the bucket already holding that id,
and uses the pending-or-current level only when the id is new.

**Segment selection must use `math.floor(world / 64)`.** `int(world / 64)`
truncates toward zero and disagrees for negative coordinates. World `-1.5` is
segment -1 and local 62 under floor, but segment 0 and local 63 under `int()`.
That mismatch made the debug tile-editor's hover readout name a different tile
than the one it edited. It was fixed on 2026-07-25.

Known limitation, deliberately not "fixed": for a negative magnitude below one
ULP of 64 (for example `-1e-16`), `world % 64` returns exactly `64.0` instead of
a value in `[0, 64)`. Real coordinates never reach that case, because they are
all multiples of 1/16 tile.

## Key Packet IDs

```python
# Server -> Client
PLO_LEVELBOARD = 0       # Level metadata
PLO_LEVELLINK = 1        # Door/warp definitions
PLO_NPCPROPS = 3         # NPC properties
PLO_PLAYERLEFT = 4       # Player left level
PLO_LEVELNAME = 6        # Level name
PLO_OTHERPLPROPS = 8     # Other player properties/movement
PLO_PLAYERPROPS = 9      # Our player properties
PLO_TOALL = 13           # Chat messages
PLO_BOARDPACKET = 101    # Tile data

# Client -> Server
PLI_PLAYERPROPS = 2      # Send movement/props (constants.py PacketID.PLAYERPROPS)
PLI_TOALL = 24           # Send chat
PLI_LEVELWARP = 29       # Warp request
```

A move between two levels of the loaded gmap sends NO warp (the reference
client tests the target against the map's level-name grid, TClient.cpp:1354-1358):
`Client._send_gmap_hop` sends one PLI_PLAYERPROPS with the position in the new
level's frame and the changed GMAPLEVELX/Y (43/44), ascending by id. The cell
is the level name's FIRST grid match, not the position (TPlayer.cpp:465-490,
TServerLevel.cpp:930-960). A hop needs the target's board in `levels`: the
reference falls back to a plain warp for a level it does not hold
(TClient.cpp:1323-1347), for a walked seam and a door or script alike. A warp
also stays for entering a gmap from outside, leaving it, a level that is no cell
of the grid and a warp to the level we stand in. A hop records no warp echo,
resets no level state (items and baddies stay, TPlayer::enterServerLevel keeps
them) and ends in `_arrive_in_gmap_segment` (board re-point, adjacent levels)
whether walked or by door.

## Client callbacks

`client.on_x = fn` is still how an app installs its hook (a slot holds one
function). To subscribe beside it, call `client.add_listener('on_x', fn)`; it
returns a remover and rejects names that are not slots. Every emission goes
through `emit` (`pyreborn/client_callbacks.py`): the slot first, then
listeners in registration order, the slot's return value comes back, and
exceptions propagate (the per-packet guard logs them). Library code that fires a
callback calls `emit(client, 'on_x', ...)`, never `client.on_x(...)`, or
listeners are skipped. `add_packet_listener(packet_id, fn)` is the same for
`on_packet`: it runs after the built-in handler, before `on_packet[id]`.
`ClientGS2.attach()` subscribes this way (`detach()` undoes it), so assigning or
clearing `on_gs2_bytecode` / `on_server_text` no longer unhooks the engine.
RC/NC-specific slots (`on_rc_chat`, `on_weapon_list`, ...) are plain attributes
and not covered.

## Debugging Tips

### Run Automated Tests First

Before you debug by hand, run game_tester to find the issue:

```bash
python -m game_tester --report debug_report
# Check debug_report.html for detailed results
```

### Add Prop Debug Output

```python
# In parse_other_player, add after reading prop_id:
print(f"prop={prop_id} pos={pos} remaining={len(data)-pos}")
```

### Check for Parser Misalignment

Unexpected prop IDs mean the parser is misaligned. Prop 0 more than once in a
single packet is the usual sign. Check that every preceding prop consumed the
correct byte count.

### Use BugDetector for Specific Checks

```python
from game_tester import BugDetector

# Check position sync
result = BugDetector.check_position_sync(client, expected_x, expected_y)

# Check if stuck
result = BugDetector.check_stuck_detection(position_history)

# Check level loaded
result = BugDetector.check_level_loaded(client)

# Check tiles valid
result = BugDetector.check_tiles_valid(client)
```

## Test Credentials

- **Server:** localhost:14900
- **Account:** Use your server account credentials
- **Version:** 6.037 (or 2.22 for older protocol)

## Which server the tier suites need

The QA suites do NOT all run against the same server world. A suite run against
the wrong world gives misleading results instead of an error.

```bash
python -m game_tester.qa_server run --port 14900 -- python -m game_tester  # base bot QA
# Add --tier1 / --tier2 / --tier3 / --tier5 / --gs2 to the inner game_tester command.

python -m game_tester.qa_server start --name gmap --port 14902 --world ../funtimes-pygserver
python -m game_tester.qa_server run --name gmap --port 14902 -- python -m game_tester --port 14902 --gmap
python -m game_tester.qa_server list
python -m game_tester.qa_server stop --all
```

QA scripts must use `qa_server run`, which checks source freshness and stops
the server when the command finishes; `--keep` retains it for inspection.
Hand-backgrounded servers can survive for hours with old code, and killing a
backgrounded subshell leaves its Python child holding the port. The manager
tracks the Python PID, reports orphans, and prevents shared account writers;
`--world` stages a private server directory with its own accounts.

RC and NC coverage need a staff account, which a plain private server does not
have (pygserver admits RC/NC only for an account in the `staff` option whose
admin IP matches the peer, `player_login.py` `control_login_allowed`). `--staff`
stages a private root (also for the default world: `<name>.world` in the state
directory, never the checkout's `accounts/`) with that account at every right
and admin IP `127.0.0.1`; `stop` removes the account file. The coverage runs log
in as `qastaff` (`qa_staff.QA_STAFF_ACCOUNT`) and end with live checks (NC
delete notice, RC player entry; the gmap-hop one skips without a gmap):

Coverage commands default to `qastaff`; a server started without `--staff qastaff` needs `--account <staff account>`.

```bash
python -m game_tester.qa_server run --name rcnc --port 14960 --staff qastaff -- \
    python -m game_tester --host 127.0.0.1 --port 14960 --coverage-rc   # then --coverage-nc
```

The instance listens on 0.0.0.0 (pygserver has no bind option), so only the
`127.0.0.1` admin-IP match keeps the staff login local. pygserver has no packet
trace, so PLO rows are what the client received.

`--gmap` refuses to run when the server has no gmap loaded, because it used to
pass *vacuously*. With `gmaps =` unset, every warp onto a segment fails silently
and both bots stay on the start level. "Can they see each other" and "does chat
arrive" are then trivially true. Three of six tests passed while they tested
nothing, which hid two real cross-segment failures. If `gmap_world_loaded`
fails, you started the wrong world.

`--tier1` writes its own large-file fixture into the local server's served
directory (`$PYGSERVER_LEVELS_DIR`, else `pygserver/levels`, `pygserver/world`
and the reference server's `world/` when they exist), and it generates that
fixture from a fixed seed. It removes what it wrote when the run ends
(`game_tester/fixtures.py`); an identical copy that was already there is never
touched. `qa_server start` records the spar arena it provisions the same way,
and `qa_server stop`/`prune` remove it, plus any empty directory pygserver
created in the checkout at startup (`world/`, ...).

## Where assets live

**Game art is not committed to this repo.** `pyreborn/assets/` is gitignored, so
a fresh clone has almost nothing in it. The client must work with that directory
empty. `pyreborn/asset_paths.py` owns the three tiers. Do not hand-roll paths or
lowercase names anywhere else.

| Tier | Location | What |
|---|---|---|
| download cache | `~/.cache/pyreborn/servers/{host}_{port}/` (`$PYREBORN_CACHE_DIR`) | everything the server sends, + `index.json` of modtime/size/SHA-256 metadata |
| user content | any directory you point at (below), else `~/.local/share/pyreborn/content/` | base art a server assumes you already have |
| bundled | `pyreborn/assets/` | last resort, nearly empty in a clone |

The client searches the tiers in that order, so a server's own art wins over
your stock copy of the same filename.

The middle tier exists because the original client shipped base art **built
in**. Servers therefore publish only their own custom content. No server has to
serve `pics1.png`, the player ganis, `sprites.png`, `body.png`, `head0.png` or
the `COMMON_SOUNDS`. If those files are missing, the client renders an invisible
player and reports no error.

### Pointing at an existing client installation

The quickest way to fill that tier is to point pyReborn at an installed game
client. The client saves the path to prefs, so you give it once:

```bash
python -m pyreborn.example_pygame --content-dir /path/to/client-install
python -m pyreborn.example_pygame --content-dir /path/a --content-dir /path/b
python -m pyreborn.example_pygame --clear-content-dirs
```

`$PYREBORN_CONTENT_DIR` takes an `os.pathsep`-separated list for one-off runs.

`asset_paths.looks_like_client_install` detects an install from its layout,
never from its name, so any directory laid out like a client works. The install
root and its `levels/` subdirectory both resolve to the same pair of roots. Each
manager then probes its `subdirs` and finds `levels/ganis`, `levels/heads`,
`sounds/` and the rest. A real install supplies the entire tier-2 set: all 12
base player ganis, `sprites.png`, `pics1.png`, the body/head/sword/shield
defaults and about 110 sounds.

Every resolved root logs one INFO line with what it found
(`Content root /path: ganis=114, images=19, sounds=110`). A wrong directory
reports zeros. That is the whole point, because every other asset failure in
this client is silent.

The download cache is **advisory**. Any IO error degrades it to memory-only. The
client revalidates each entry with `PLI_UPDATEFILE` and `PLO_FILEUPTODATE`
instead of trusting the mtime. It also checks every disk read against the
recorded byte length and SHA-256 digest before it serves or revalidates that
entry. `PLO_UPDATEPACKAGEISUPDATED` (187) drops a stale entry mid-session.

Three traps this replaced, all of which cost a real outage:
- A `cache/` directory once sat *inside the checkout*, and nothing in the client
  ever wrote to it. Someone populated it out of band. `rm -rf cache/` therefore
  took the tileset with it, and a fresh clone never had one at all.
- `normalize_asset_name()` keys every asset name by basename and lowercase.
  Servers descend from a Windows client and send mixed casing. On Linux,
  `Body.png` and `body.png` became two cache entries, two downloads and two
  surfaces. The requested and failed bookkeeping split as well, so neither
  entry deduped.
- A truncated large-file transfer left a zero-byte `pics1.png` that kept its
  recorded modtime, so the server declared it current every time. The client
  searches the download tier first, so that poisoned entry also shadowed a good
  user copy. The whole world stayed placeholder-colored across restarts.

**A revalidated file still has to be ACTED ON, not just resolved.** A `.gmap`
answered by `PLO_FILEUPTODATE` carries no bytes, so the two transfer branches
never run. Only the first run against a gmap server built the world grid. Every
later run left `gmap_width == 0`, requested no neighbouring segment, and
trapped the player on one segment with nothing stitched to it. Every path that
resolves a `.gmap` now goes through `handlers/files.adopt_gmap`, including the
uptodate one. `test_uptodate_gmap_still_builds_the_world_grid` pins it.

## Local world playtests

`python -m game_tester --world ../Preagonal/graal-bomber-gs1`
`python -m game_tester --world ../funtimes/world --gmap chicken.gmap --start onlinestartlocal.nw 30 30.5`
`python -m game_tester.playtest_daemon 14990 --world ../funtimes/world --gmap chicken.gmap --start onlinestartlocal.nw 30 30.5`
Import `LocalWorld` from `game_tester.local_world`; use `with LocalWorld(DIR, start_level=LEVEL, start_xy=(X, Y)) as world:`.
Connect `GameBot("testbot1", world.host, world.port)` or `HeadlessGameClient(world.host, world.port, "testbot1", "testpass")` from `game_tester.headless_client`.
Accounts start fresh with 3 hearts and default inventory; the world is symlinked and the launcher only reads it.
Server directories supply weapon/NPC sources and startlevel (falling back to unstickmelevel)/gmaps defaults; explicit arguments override them. Weapons are copied for private .gs2bc caches; NPCs are symlinked with Python bytecode writes disabled. Both CLIs accept --weapons DIR / --npcs DIR with --world.
Both CLIs default to 120 seconds for startup; use `--startup-timeout SECONDS` with `--world` to override. `LocalWorld(startup_timeout=SECONDS, ...)` keeps a 20-second default. Exited server processes fail immediately.
Logout every client before `world.snapshot("start")` / `world.restore("start")`; registered connected bots are rejected.
Snapshots copy account JSON; restore restarts a running server to clear caches. Server flags and transient world state are not persisted.
`world.stop()` retains `server_dir`/`log_path`; `world.close()` and context exit remove them. Bare `--gmap` keeps the existing QA suite.

## Offline game fixture

`make_game(**knobs)` (conftest.py over `tests/offline_game.py`) is the one
supported way to get a pygame `GameClient` with no socket. The knobs become a
pygserver world held in-process (level files, NPCs, items, other players); a
real pygserver `Player` logs in through `complete_login` and is warped by
`Player.warp`, and its bytes reach `Client._handle_packet` through the
client's own framing. Client replies (gmap file, adjacent segments) go back to
that player. So the stream is what pygserver sends, in its order, and cannot
drift from it. `game.server.run(coro_fn)` / `.send(builder_bytes)` drive the
server afterwards (a warp, a say2, an explosion); `game.feed(id, data)` is only
for packets pygserver never builds (the relayed PLO_SERVERWARP, raw minimap
data). `make_client` is the same world without a window.

Knobs: `level`, `player_xy`, `hearts`, `me` (our pygserver Character
attributes), `tiles(tx, ty)`, `extra_levels`, `npcs` (NPC_PROPS-name dicts
applied by pygserver's own prop rules; `script` is the clientside half,
`level` another segment), `chests`, `items`, `players`, `baddies`, `bombs`,
`arrows`, `flying`, `signs`, `links`, `gmap`/`gmap_segment`, `server_options`.

A frame is identical on every machine:
- **Clock.** `client.clock` (pyreborn/clock.py) is handed a per-game fixture
  frame-time source; `frames(n, dt)` advances it, a `clock.sleep` or a
  `recv_packets(timeout)` wait advances it instead of blocking. Simulation
  time is the tick count: at the default `dt=1/60` a tick runs on every third
  frame. `game.ticks(n)` runs exactly n ticks (n frames of one tick length).
  `time.time/monotonic` are NOT patched: pyreborn/ reads time only through the
  clock (tests/unit/test_clock_discipline.py enforces it and classifies every
  `frame_now()` read). Only `pygame.time.get_ticks` is patched, for the
  allowlisted caret-blink widgets. `random` is seeded per game. A unit test of
  one simulation function at chosen times pins `Clock.sim_now` with the
  `sim_time` fixture (conftest.py); a test of tick counts runs real ticks.
- **Assets.** Synthetic art (tileset, pics1, body/body2/body3, head0/1/2,
  sword, shield, sprites, player ganis) is drawn at runtime into the content
  tier; the bundled tier is pinned to the git-tracked files. Every `$HOME` path
  variable is pinned too (`HERMETIC_DIRS` in conftest.py). **Every cell of every
  sheet has its own colour** (`cell_color`; `tile_color(id)` for the tileset), so
  a pixel on screen says which tile id or sprite cell was blitted there. Own
  player, other players (`OTHER_LOOK`) and NPC characters use different
  body/head sheets.

**Assert content with a probe, never "the frame is not flat".** Build the scene
twice, with and without the thing, run the same frames, and compare:
`region_differs(subject, baseline, world=(x, y, w, h))` (or `screen=Rect`).
`tests/unit/test_offline_render.py` holds the `SCENES` table and
`PASS_SCENES`: each render pass mapped to the check that must go blind when
that pass is a no-op (`test_probe_goes_blind_without_its_pass`). A new pass
gets a row there. `pass_contributes(game, target, name)` re-renders one frame
with one pass suppressed, for a pass no scene pair can isolate.

**Where, what, in which order: colour at a position.** A probe only says
"something changed here". `tests/offline_checks.py` (run by
`tests/unit/test_offline_positions.py`) asserts the exact colour at the exact
pixel: tiles across the viewport (centre and outline pixel), the own player
and the camera (unclamped, clamped at a level edge, gmap x clamps), image NPC,
gani NPC and other player, sprite cells for four directions and walk/sword
frames, z-order of overlapping entities in both orders and against
over/under-player NPCs, hearts (full/half/empty cells), nameplate text pixels,
the F1 tile tint. Expected pixels come from `tests/offline_expect.py`, which
uses the canvas size, 16 px tiles and the documented camera rule, never
`world_to_screen` or an entity's own blit math. The mutation self-check in
test_offline_render.py (`MUTATIONS`) breaks the renderer on purpose (NPC / other-player blit +16 px, camera +16 px, tile id +1,
sprite rect x+8, nameplate text, heart count -1, negated depth key, no-op debug
overlay) and requires the named checks to fail: a new position check gets a
mutation row.

**Overlay scenes compare their own rect**, worked out from the overlay's
layout constants (`list_overlay_rect`, `rc_panel_rect`, ...), never the whole
frame. `Scene.outside="same"` demands nothing else changes (`allow` lists the
legitimate extras, e.g. the editor grid and cursor); `"dim"` is for the big
map (outside it is the baseline under the theme's shade); `verify` adds
colour assertions (palette cells, big-map frame).

**Adding a scene**: a `Scene(...)` row in `SCENES` (knobs, baseline, inputs,
region as a world rect, a screen `Rect` or `fn(game) -> Rect`, `outside`), a
`PASS_SCENES` row for any new render pass, and an `OVERLAYS` entry for a keyed
overlay. A position check is a `check_x(make_game)` in offline_checks.py
registered in `POSITION_CHECKS`; call `settle(game)` (or `capture(game,
label)`) so the frame baseline sees it.

**Frame baselines for refactors** (off by default, nothing committed):
`pytest --frame-baseline-record=DIR tests/unit/test_offline_*.py` before a
behaviour-preserving refactor, `--frame-baseline-check=DIR` after. Record
hashes (sha256 of the RGB bytes) every frame captured at `capture(game,
label)` points (every scene's first/input/mid/end frames, the position checks,
level change, the gmap seam walk, death/respawn, resize) into
`DIR/manifest.json` plus a PNG each. Check fails the test with the capture key,
the bounding box of the differing pixels and writes `<key>.actual/.expected/
.diff.png` into DIR. The hashes depend on the machine's SDL/pygame/font
versions, so the manifest holds them and a check from another environment
refuses to run; record again there. Record replaces the manifest (about 360
frames, 21 s); check costs nothing extra. See tests/frame_baseline.py.

## GameClient state

Where state lives, and the rules `tests/unit/test_game_state_declared.py`
enforces (it fails with the fix named):

- A cluster of state is an owned object: `push`, `arrival`, `transition`,
  `render_cache` (derived state only), `particles`, `chat`, `gs2_sources`.
  Everything else is a plain attribute assigned in `GameClient.__init__` and
  annotated once in `game/host.py` (`GameHost`). A new attribute needs both.
- No `getattr`/`hasattr` guard on a declared attribute, and no lazily created
  attribute: a value that fills later starts as `None` or empty in
  `__init__`. A test double that lacks an attribute is replaced by
  `make_game`, never accommodated with a guard in the game layer. The test has
  no allowlist and no ceiling.
- Methods one mixin calls on another get a stub in `host.py` under
  `TYPE_CHECKING`; `tests/unit/test_game_host_stubs.py` compares each stub's
  signature to the real method.
- The GS2 runtime attaches LAST in `__init__`: on attach it runs the bytecode
  of every weapon granted at login against the game, so every attribute must
  exist first and what a script sets must not be reset by a later line
  (`tests/unit/test_game_init_order.py`).
- The fixture's `weapons=` knob streams GS1/GS2 weapons at login, before the
  `GameClient` exists, so a test of load-time script code uses it instead of
  loading the script afterwards.

## Timing model

The simulation runs in ticks of the frame tick, like the reference client
(pyreborn/clock.py; spec and citations in
scratchpad/pygame-framework-1111/timing-spec.md, implementation notes in
timing-impl.md there). `GameClient.step(dt)` is one display frame: events
(key and click edges are latched until a tick consumes them), network
(packets apply as they arrive), then at most `Clock.MAX_TICKS_PER_FRAME` (1)
`_simulation_tick`s, then the render. Time beyond one tick is dropped, never
caught up, so a stall cannot burst movement packets. A tick runs in the
reference's order (TPlayer::timer, TPlayer.cpp:7211-7379): the Client's own
`run_tick` (NPC moves, items, sword, arrows, bombs, emoticon, explosions),
death state, one gani step and the combat objects; then held-key movement
(0.5 tile); then GS1/GS2 with one step of the script clock
(`clock.script_dt`; timeouts fire below 0.0001 left); then a script's warp,
the link checks and level change. It sends at most ONE position packet
(`Client.movement_batch`): `move()`/`send_position()` build their packet when
called (frame, seam crossing and its hop props, attachment), the batch
only holds the finished props and merges them, any other packet sends them
first, and a warp ends the tick's movement. Never make a flush re-read the
player.

A script timer counts from the script pass after the one it belongs to
(`clock.script_pass`/`timer_counts`): the reference queues every event into
the tick's script pass and stamps setTimeout with that pass's time
(TScriptSpace.cpp:134-135, :459), so `timeout = 0.05` armed while walking,
by a packet or by a script fires on the next pass. A key or click edge is
latched only when it reaches gameplay; an overlay opening or closing, focus
loss, a level change or a death drops the latches.

The frame tick (`clock.frame_tick_ms`, TTime::frametick) is session state:
50 ms when a Client is built (the reference sets it at server-list login,
TServerList.cpp:376), and any script may change it with
`adventure_setframetick(ms)` (TTime.cpp:23-26; read back with
`adventure_getframetick`/`getFrameTick`). The argument is floor(v + 0.0001)
as an int32 stored unsigned, no clamp: 1000/60 gives 16, -1 gives
4294967295 (no ticks at all), 0 gives one tick per frame. It changes how
often ticks run, never what a tick does: every per-tick mechanic (walking,
arrows, fuses, gani steps, death, NPC moves) runs faster in real time with
a shorter tick, as in the reference. A bare `setframetick` is not a
reference builtin and stays inert. A login, a server picked from a list
or F8 gets a new clock at 50 ms; a script serverwarp carries the frame tick
into the next session (`GameClient.switch_frame_tick`,
`example_pygame.session_client`; TServerList.cpp:132-167 does not reset it).

Three reads: `clock.sim_now()` (tick count in fixed 0.05 s units,
`Clock.TICK_SECONDS`; anything that affects state or packets),
`clock.script_now()` (the script universe's clock, TScriptUniverse.cpp:
226-231: +frametick/1000 per tick at 50 ms or more, real time below that,
never backwards) and `clock.frame_now()` (monotonic; presentation and
real-world waits only). There is no timer floor: a self-rearming
`setTimer(0.01)` fires once per tick, 20 times a second at the default and
about 60 after `Adventure_setFrameTick(1000/60)` on a 60 Hz display (the v6
bomber cogs and -Test/Movement). The render interpolates moving things between the last two
ticks with `clock.alpha` (game/interpolation.py); that never writes state.
Without a GameClient, `Client.update()` runs the due ticks itself from frame
time, waiting in slices that end on tick boundaries, so bots keep a real-time
simulation. Compare simulation time with a duration or deadline only through
`clock.passed(stamp, seconds)` / `clock.sim_passed(now, stamp, seconds)`
(exact in ticks) or count with `clock.ticks_since`, never a bare `<`/`>=` on
sim_now() values (tests/unit/test_clock_discipline.py refuses it). The
offline fixture's frame time starts far from simulation time, so a stamp
mixed between the two fails a test. Per-tick amounts use
`Clock.TICK_SECONDS`, never `clock.tick_length` (that is the real pacing
length and changes with the frame tick).

## Running the tests

Use the repo-root venv **`../.venv/bin/python`** (Python 3.14, created
2026-11-01 after Gentoo dropped python3.13; it has pygame-ce, Pillow, hypothesis,
pytest and editable installs of reborn-protocol, pyReborn and pygserver). The system
`python3` has no `pygame` or `hypothesis`. Under it, `reborn-protocol`'s
property suite silently fails to *collect* and you get a false green. Rebuild
the venv with:

```bash
cd .. && /usr/bin/python3.14 -m venv .venv && . .venv/bin/activate
pip install pytest hypothesis pygame-ce Pillow   # plain pygame has no 3.14 wheel and builds without the font module
for r in reborn-protocol pyReborn pygserver; do (cd $r && pip install -e ".[dev]"); done
```

Do **not** pass `-q`. The `addopts` in `pyproject.toml` already includes it. A
second `-q` gives `-qq`, which suppresses the pass/fail summary line entirely.

```bash
PY=../.venv/bin/python
$PY -m pytest                          # unit + integration
$PY -m game_tester.qa_server run --port 14900 -- $PY -m game_tester  # live bot QA
$PY -m game_tester.qa_server list       # managed servers and orphans
# For interactive sessions: qa_server start --name dev; qa_server stop dev
# render_smoke logs in the test accounts and paints tiles: always give it a
# private server's port (it refuses :14900 without --shared)
SDL_VIDEODRIVER=dummy $PY -m game_tester.render_smoke --port 14932
```

`qa_server run` defaults to port 14901 and exports `PYREBORN_TEST_PORT` and
`PYREBORN_QA_PORT` to its command. Commands with a fixed default port should
use `run --port 14900` or pass a matching `--port` to the command.

**`pytest` does not cover the render loop.** On 2026-07-25 the pygame client
crashed on its first rendered frame while all 1295 unit tests and the 16/16 bot
QA passed. Neither suite drives `_render()`. After you touch anything under
`pyreborn/game/`, run `render_smoke`. Without it you have not tested your
change.

## Common Pitfalls

1. **Props 75/76 are NOT position** - They are OSTYPE (string) and TEXTCODEPAGE (3 bytes)
2. **Missing prop handlers** - The parser skips 1 byte instead of the correct size
3. **Centering sprites** - Reborn uses top-left positioning
4. **PLO_TOALL for movement** - Use PLO_OTHERPLPROPS instead
5. **Boundary check failures** - Advance `pos` or break, or the loop never ends
6. **Not running QA tests** - Always run `python -m game_tester` after changes
7. **Green pytest != working client** - see "Running the tests" above
8. **Hand-rolling prop or coordinate math** - use `reborn_protocol.props` and
   `reborn_protocol.coords`. Duplicating either is how they drifted before
