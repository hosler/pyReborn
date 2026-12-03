"""The 3D launcher's own small preferences file: the last few servers joined and the direct-connect fields.

``$XDG_CONFIG_HOME/pyreborn3d/launcher.json`` (else ``~/.config/pyreborn3d/launcher.json``), mode 0600. It never holds
a password or an account name (it does hold the per-server "server shaders on" choices, keyed by the address the
user connected to): credentials stay in pyReborn's own prefs (``pyreborn.prefs``), which the launcher
reads and, when the user ticks "remember", writes through that module's own API. Pure Python; the file's
contents are untrusted (it is user-editable) and are re-validated on load.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .sanitize import NAME_MAX, clean_text

RECENT_MAX = 5
DIRECT_DEFAULT_HOST = "127.0.0.1"
DIRECT_DEFAULT_PORT = 14950
FILE_LIMIT = 65536
SHADERS_MAX = 64             # servers remembered with server shaders on (the oldest choice goes first)


def server_key(host: str, port: int) -> str:
    """The key of one server in the shader choices: the address the user connected to, never a name a server sent."""
    return "%s:%d" % (host.lower(), port)


def prefs_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "pyreborn3d"


def prefs_path() -> Path:
    return prefs_dir() / "launcher.json"


@dataclass(frozen=True)
class Recent:
    name: str
    host: str
    port: int
    udp_only: bool = False


@dataclass
class LauncherPrefs:
    recent: List[Recent] = field(default_factory=list)
    direct_host: str = DIRECT_DEFAULT_HOST
    direct_port: int = DIRECT_DEFAULT_PORT
    direct_udp_only: bool = False
    shaders_on: List[str] = field(default_factory=list)     # server_key()s with server shaders allowed; default off

    def shaders_for(self, host: str, port: int) -> bool:
        return server_key(host, port) in self.shaders_on

    def set_shaders(self, host: str, port: int, on: bool) -> None:
        key = server_key(host, port)
        rest = [k for k in self.shaders_on if k != key]
        self.shaders_on = (rest + [key])[-SHADERS_MAX:] if on else rest

    def remember(self, entry: Recent) -> None:
        """Put ``entry`` first; an older row for the same address goes; at most RECENT_MAX are kept."""
        rest = [r for r in self.recent if (r.host.lower(), r.port, r.udp_only) != (entry.host.lower(), entry.port,
                                                                                   entry.udp_only)]
        self.recent = [entry] + rest[:RECENT_MAX - 1]

    def to_json(self) -> Dict[str, Any]:
        return {"recent": [{"name": r.name, "host": r.host, "port": r.port, "udp_only": r.udp_only}
                           for r in self.recent[:RECENT_MAX]],
                "direct": {"host": self.direct_host, "port": self.direct_port, "udp_only": self.direct_udp_only},
                "shaders_on": self.shaders_on[-SHADERS_MAX:]}


def from_json(data: Any) -> LauncherPrefs:
    """A LauncherPrefs from parsed JSON; anything that does not validate is dropped (never raises)."""
    from .launcher import valid_host, valid_port
    prefs = LauncherPrefs()
    if not isinstance(data, dict):
        return prefs
    rows = data.get("recent")
    for row in (rows if isinstance(rows, list) else [])[:RECENT_MAX]:
        if not isinstance(row, dict):
            continue
        host, port = row.get("host"), row.get("port")
        if not (isinstance(host, str) and valid_host(host) and isinstance(port, int) and not isinstance(port, bool)
                and valid_port(port)):
            continue
        name = clean_text(row.get("name", ""), NAME_MAX) or "%s:%d" % (host, port)
        prefs.recent.append(Recent(name, host, port, row.get("udp_only") is True))
    direct = data.get("direct")
    if isinstance(direct, dict):
        host, port = direct.get("host"), direct.get("port")
        if isinstance(host, str) and valid_host(host):
            prefs.direct_host = host
        if isinstance(port, int) and not isinstance(port, bool) and valid_port(port):
            prefs.direct_port = port
        prefs.direct_udp_only = direct.get("udp_only") is True
    keys = data.get("shaders_on")
    for key in (keys if isinstance(keys, list) else [])[-SHADERS_MAX:]:
        host, _sep, port = key.rpartition(":") if isinstance(key, str) else ("", "", "")
        # str.isdigit() accepts superscripts and any length; int() of 5000 digits raises: check before converting
        if host and port.isascii() and port.isdigit() and len(port) <= 5 and valid_host(host) and valid_port(int(port)):
            prefs.set_shaders(host, int(port), True)
    return prefs


def resolve_server_shaders(cli: Optional[bool], prefs: LauncherPrefs, host: str, port: int) -> bool:
    """Run the server's shaders? The command line (``--server-shaders`` True, ``--no-server-shaders`` False) first,
    then the stored choice for this address, then off."""
    if cli is not None:
        return bool(cli)
    return prefs.shaders_for(host, port)


def store_shaders(host: str, port: int, on: bool, path: Optional[Path] = None) -> bool:
    """Read the file, set one server's choice, write it back (what an in-game key does). False when not written."""
    prefs = load(path)
    prefs.set_shaders(host, port, on)
    return save(prefs, path)


def load(path: Optional[Path] = None) -> LauncherPrefs:
    path = path or prefs_path()
    try:
        with open(path, "rb") as fh:
            raw = fh.read(FILE_LIMIT + 1)
        if len(raw) > FILE_LIMIT:
            return LauncherPrefs()
        return from_json(json.loads(raw.decode("utf-8")))
    except (OSError, ValueError):
        return LauncherPrefs()


def save(prefs: LauncherPrefs, path: Optional[Path] = None) -> bool:
    """Write the file atomically with mode 0600. False (nothing raised) when the write failed."""
    path = path or prefs_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(prefs.to_json(), indent=2, sort_keys=True))
        os.chmod(str(tmp), 0o600)
        tmp.replace(path)
        return True
    except OSError:
        return False
