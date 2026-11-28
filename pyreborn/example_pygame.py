#!/usr/bin/env python3
"""
pyreborn - Enhanced Pygame Client

A full-featured pygame game client with proper animations, sounds, and inventory.

Usage:
    # Launch with graphical login screen (recommended)
    python -m pyreborn.example_pygame

    # Direct connection to a server (skip login screen)
    python -m pyreborn.example_pygame <username> <password> [host] [port]

    # Via listserver with command line credentials
    python -m pyreborn.example_pygame <username> <password> --listserver [listserver_host]

Examples:
    python -m pyreborn.example_pygame
    python -m pyreborn.example_pygame myuser mypass localhost 14900
    python -m pyreborn.example_pygame myuser mypass --listserver listserver.example.com

Login Screen Controls:
    Tab         - Next field
    Shift+Tab   - Previous field
    F1          - Toggle Listserver/Direct mode
    Enter       - Connect
    Escape      - Quit

Game Controls:
    Arrow Keys  - Move
    A           - Grab/interact
    A + Arrow   - Pickup objects (bushes/pots/rocks based on glove power)
    S or Space  - Swing sword
    D           - Use equipped weapon
    Q           - Toggle inventory
    S + A       - Cycle through weapons
    Enter       - Chat
    Escape      - Quit
"""

import sys
import os
import re
import logging
from pathlib import Path

try:
    import pygame
except ImportError:
    print("pygame not installed. Install with: pip install pygame")
    sys.exit(1)

from . import Client
from .listserver import ListServerClient
from .pygame_screens import LoginScreen, ServerSelectScreen, show_loading_screen
from .pygame_game import GameClient
from .prefs import Prefs
from . import asset_paths


def version_for(server, default):
    """Map a listserver entry's reported version to a client protocol version.
    "G3D*" -> 6.037, "2.*" -> 2.22. Otherwise keep the default."""
    v = getattr(server, "version", "") or ""
    if v.startswith("G3D"):
        return "6.037"
    if v.startswith("2."):
        return "2.22"
    return default


def session_client(host, port, version, frame_tick=None) -> Client:
    """The Client for the next server session. Its clock starts at the
    50 ms frame tick, as a server-list login sets it (TServerList.cpp:376);
    a script's serverwarp keeps the frame tick the last server's scripts set
    (TServerList::handleServerWarp, TServerList.cpp:132-167, hands the move
    to the StartScript_Connector script and does not touch it), so the
    caller passes that value as ``frame_tick``."""
    # A user picked this server, so a version refusal may retry as an allowed build.
    client = Client(host, port, version=version, auto_version=True)
    if frame_tick is not None:
        client.clock.set_frame_tick(frame_tick)
    return client


def main():
    """Main entry point."""
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    # Preferences (last username/server/window size etc, see prefs.py) seed the
    # defaults below; CLI args always override them when given explicitly.
    prefs = Prefs.load()
    launch_args = sys.argv[1:]

    content_values = []
    remaining_args = []
    clear_content_dirs = False
    index = 0
    while index < len(launch_args):
        argument = launch_args[index]
        if argument == "--clear-content-dirs":
            clear_content_dirs = True
            index += 1
            continue
        if argument == "--content-dir":
            if index + 1 >= len(launch_args):
                print("Error: --content-dir requires a PATH.")
                sys.exit(2)
            content_values.append(launch_args[index + 1])
            index += 2
            continue
        remaining_args.append(argument)
        index += 1

    changed_content_dirs = clear_content_dirs
    if clear_content_dirs:
        prefs.content_dirs = []
    for value in content_values:
        content_path = Path(value).expanduser()
        if not content_path.is_dir():
            print(f"Warning: content directory does not exist: {content_path}")
            continue
        if not asset_paths.looks_like_client_install(content_path):
            print(
                "Warning: content directory does not look like a client "
                f"installation: {content_path}"
            )
        text_path = str(content_path)
        if text_path not in prefs.content_dirs:
            prefs.content_dirs.append(text_path)
            changed_content_dirs = True
    if changed_content_dirs:
        prefs.save()

    # Check for command line arguments
    username = None
    password = None
    use_listserver = False
    listserver_host = prefs.listserver_host
    listserver_port = prefs.listserver_port
    host = prefs.host
    port = prefs.port
    version = "6.037"  # Default version, can be overridden with --version
    servers = []        # listserver result, passed to the game for the F8 switcher

    if len(remaining_args) >= 2:
        # Credentials provided via command line
        username = remaining_args[0]
        password = remaining_args[1]

        args = remaining_args[2:]

        # Parse --version flag
        if "--version" in args or "-v" in args:
            flag_idx = args.index("--version") if "--version" in args else args.index("-v")
            if flag_idx + 1 < len(args) and not args[flag_idx + 1].startswith("-"):
                version = args[flag_idx + 1]
                args = args[:flag_idx] + args[flag_idx + 2:]  # Remove flag and value from args

        if "--listserver" in args or "-l" in args:
            use_listserver = True
            flag_idx = args.index("--listserver") if "--listserver" in args else args.index("-l")
            if flag_idx + 1 < len(args) and not args[flag_idx + 1].startswith("-"):
                listserver_host = args[flag_idx + 1]
        else:
            if len(args) >= 1:
                host = args[0]
            if len(args) >= 2:
                port = int(args[1])
    # No credentials on the command line: the login window stays up until a
    # login works. Every failure reopens it with the reason shown and the
    # typed fields kept; only Esc / closing the window quits. Credentials
    # given on the command line keep the old fail-fast exit.
    interactive = len(remaining_args) < 2
    if interactive:
        print("Starting login screen...")
        print("Usage (optional): python -m pyreborn.example_pygame [user] [pass] [host] [port] [--version VER] [--listserver [host]] [--content-dir PATH] [--clear-content-dirs]")
    login_fields = None

    def fail(message, shown=None, code=1):
        """Report a failed login. Returns the text to reopen the login window
        with (`shown`, kept short enough for its panel, else `message`);
        non-interactive runs exit instead."""
        print(message)
        pygame.quit()
        if not interactive:
            sys.exit(code)
        return shown or message

    def authenticate(error=""):
        """Ask for credentials (interactive) and, in listserver mode, log in
        and pick a server, retrying until it works or the player quits."""
        nonlocal username, password, use_listserver, host, port, version
        nonlocal listserver_host, servers, login_fields
        while True:
            if interactive:
                login_result = LoginScreen(prefs=prefs, error=error,
                                           fields=login_fields).run()
                if not login_result:
                    print("Login cancelled.")
                    pygame.quit()
                    sys.exit(0)
                login_fields = login_result
                username = login_result["username"]
                password = login_result["password"]
                use_listserver = login_result["use_listserver"]
                host = login_result["host"]
                port = login_result["port"]
                listserver_host = login_result["listserver_host"]
                # Clean up pygame for re-init
                pygame.quit()

            if not use_listserver:
                servers = []
                return

            # Listserver mode - authenticate and show server selection
            print(f"Connecting to listserver at {listserver_host}:{listserver_port}...")
            show_loading_screen(f"Connecting to {listserver_host}...",
                                size=(prefs.window_w, prefs.window_h))

            ls = ListServerClient(listserver_host, listserver_port)
            response = ls.login(username, password)

            if not response.success:
                error = fail(f"Listserver login failed: {response.error}",
                             response.error or "Listserver login failed")
                continue

            print(f"Login successful! {response.status}")
            print(f"Found {len(response.servers)} servers")
            servers = response.servers  # keep for the in-game F8 server switcher

            # Successful listserver auth: remember it for next launch.
            prefs.remember_login(username, password, use_listserver=True,
                                 listserver_host=listserver_host)

            if not response.servers:
                error = fail("No servers available!")
                continue

            # Show server selection screen
            select_screen = ServerSelectScreen(response.servers, username, prefs=prefs)
            selected_server = select_screen.run()

            if not selected_server:
                print("No server selected, exiting.")
                pygame.quit()
                sys.exit(0)

            print(f"Selected: {selected_server.display_name}")
            host = selected_server.ip
            port = selected_server.port

            # Use server's reported version to determine client version.
            version = version_for(selected_server, version)
            if selected_server.version:
                print(f"Using version {version} (server reports: {selected_server.version})")

            # Clean up pygame for re-init by GameClient
            pygame.quit()
            return

    authenticate()

    # Connect to game server. The listserver reports the SERVER software build
    # (e.g. "Beta 4.0.0"), not the client protocol it accepts, so our guessed
    # `version` may be wrong. When the server rejects it, it tells us what it
    # wants ("Allowed: 2.22") — parse that and retry once with the right version.
    def server_name_for(h, p):
        """The serverlist name for host:port (listserver entry, else the
        remembered last server). GS2 scripts read it as the bare global
        `servername` (the Login GUI gates its taskbar layout on it)."""
        for s in servers:
            if s.ip == h and s.port == p:
                return s.name
        last = prefs.last_server
        if last and last.ip == h and last.port == p:
            return last.name
        return ""

    def connect_and_login(ver):
        print(f"Connecting to {host}:{port} (version {ver})...")
        cl = session_client(host, port, ver, frame_tick)
        cl.server_name = server_name_for(host, port)
        if not cl.connect():
            # Don't hard-exit: an unreachable host (e.g. a listserver entry with
            # a "$AUTO" placeholder IP) must let the caller recover, not kill the
            # whole session mid server-switch.
            return None, "could not connect"
        print(f"Logging in as {username}...")
        if cl.login(username, password, timeout=30.0):
            return cl, None
        reason = cl.disconnect_reason
        cl.disconnect()
        return None, reason

    # Connect → play → maybe switch servers (F8) → reconnect, until quit.
    # A script serverwarp carries the frame tick into the next session; a
    # login or a server the player picks starts at 50 ms (session_client).
    frame_tick = None
    while True:
        client, reason = connect_and_login(version)
        if client is None and reason and "version" in reason.lower():
            m = re.search(r'(\d+\.\d+\d*)', reason)
            if m and m.group(1) != version:
                version = m.group(1)
                print(f"Server requires client version {version}; retrying...")
                client, reason = connect_and_login(version)

        if client is None:
            print(f"Login failed: {reason}" if reason else
                  "Login failed! (no response — wrong password or server unreachable)")
            # Recover: if we came in via the listserver, let the player pick a
            # different server instead of crashing. Otherwise there's nowhere to
            # fall back to, so exit.
            if servers:
                pick = ServerSelectScreen(servers, username, prefs=prefs).run()
                pygame.quit()
                if not pick:
                    break
                host, port = pick.ip, pick.port
                version = version_for(pick, version)
                frame_tick = None
                print(f"Trying {pick.display_name} ({host}:{port}, version {version})...")
                continue
            # Direct connect: back to the login window with the reason.
            frame_tick = None
            authenticate(fail(f"Login failed: {reason}" if reason else
                              "Login failed! (no response — wrong password or server unreachable)",
                              reason or "No response from server"))
            continue

        print(f"Logged in! Level: {client.level}, Position: ({client.x:.1f}, {client.y:.1f})")

        # Successful game-server login: remember it for next launch (only
        # touches host/port when not using the listserver; see remember_login).
        prefs.remember_login(username, password, use_listserver=use_listserver,
                             host=host, port=port, listserver_host=listserver_host)

        # Load GMAP if available
        gmap_name = client.level if client.level.endswith('.gmap') else None
        if gmap_name:
            cache_path = f"cache/levels/{host}_{port}/{gmap_name}"
            if os.path.exists(cache_path):
                with open(cache_path) as f:
                    client.load_gmap(f.read())
                print(f"Loaded GMAP: {client.gmap_width}x{client.gmap_height} grid")

                # Request adjacent levels
                count = client.request_adjacent_levels()
                print(f"Requesting {count} adjacent levels...")
                for _ in range(30):
                    client.update(timeout=0.1)
                print(f"Loaded {len(client.levels)} levels")

        # Create and run game client
        print("\nStarting game client...")
        print("Controls: Arrows=Move, A=Grab, S/Space=Sword, D=Weapon, Q=Inventory, "
              "F7=Players, F8=Servers, F10=RC tools")
        try:
            game = GameClient(client, password=password)
        except BaseException:
            client.disconnect()
            raise
        game.servers = servers      # populate the in-game F8 server switcher
        try:
            # run() ends through game.shutdown() however the loop exits; the
            # second call here is a no-op, and covers anything that escapes
            # before run() gets its own try (shutdown is idempotent).
            switch = game.run()
        finally:
            game.shutdown()

        if not switch:
            break  # normal quit

        # F8 or a script serverwarp: reconnect to the chosen server.
        frame_tick = game.switch_frame_tick
        host, port = switch.ip, switch.port
        version = version_for(switch, version)
        print(f"\nSwitching to {switch.display_name} ({host}:{port}, version {version})...")

    print("Disconnected.")


if __name__ == "__main__":
    main()
