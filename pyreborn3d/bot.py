"""Headless 3D bot: ``python -m pyreborn3d.bot --host H --port P [--udp-only] [--seconds N] [--walk]``.

Full mode: ``--port`` is the TCP port (the link uses port + 1). ``--udp-only``:
``--port`` is the UDP port. Exit code 0 when a control object or a camera selection arrived.
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import List, Optional

from .session import Session3D
from .terrain_cache import terrain_cache_dir

#: Offsets of the --walk square, metres, and the time spent at each corner.
WALK_SQUARE = ((2.0, 0.0), (2.0, 2.0), (0.0, 2.0), (0.0, 0.0))
WALK_DWELL_S = 1.0
MAX_LISTED_OBJECTS = 100


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pyreborn3d.bot", description=__doc__.splitlines()[0])
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--udp-only", action="store_true", help="link to host:port by UDP only (no TCP login)")
    p.add_argument("--seconds", type=float, default=20.0, help="how long to stay linked (default 20)")
    p.add_argument("--no-terrain-cache", action="store_true", help="ask for every terrain chunk; keep no cache")
    p.add_argument("--walk", action="store_true", help="walk the own object in a small square")
    p.add_argument("--account", default=None)
    p.add_argument("--password", default=None)
    p.add_argument("--saved-credentials", action="store_true",
                   help="take account and password from the saved pyReborn prefs")
    return p


def _credentials(args: argparse.Namespace):
    account, password = args.account, args.password
    if args.saved_credentials:
        from pyreborn.prefs import Prefs
        prefs = Prefs.load()
        account = account or prefs.username
        password = prefs.password if password is None else password
    return account or "guest", password or ""


def report(session: Session3D) -> str:
    w = session.world
    ctl = w.control_object
    objs = sorted(w.objects.values(), key=lambda o: o.index)
    lines = ["camera selected: %s" % (("ghost %d" % w.camera_index) if w.camera_index >= 0 else
                                      ("yes (since deleted)" if session.camera_seen else "none")),
             "link events applied: %s" % (dict(sorted(session.event_counts.items())) or "none"),
             "objects (index, class, name, shape, position):"]
    lines += ["  %d %s '%s' '%s' (%.2f, %.2f, %.2f)" % ((o.index, o.class_name, o.name, o.shape) + tuple(o.position))
              for o in objs[:MAX_LISTED_OBJECTS]]
    if len(objs) > MAX_LISTED_OBJECTS:
        lines.append("  ... %d more" % (len(objs) - MAX_LISTED_OBJECTS))
    lines += ["ghosts by class: %s" % (dict(w.counts_by_class()) or "none"),
              "terrain chunks: %d/256 (square size %d)" % (w.terrain.chunk_count, w.terrain.square_size),
              "control object: %s" % (("ghost %d %s '%s'" % (ctl.index, ctl.class_name, ctl.name))
                                      if ctl else "none"),
              "own position: %s" % (w.own_position,),
              "login step: %d, link: %s, sun: %s, sky: %s, water: %d" % (
                  w.login_step, session.link_state.value if session.link_state else "-",
                  w.sun is not None, w.sky is not None, len(w.water)),
              "terrain: %d chunks from the cache, %d sent by the server; control object after %s s, all 256 after %s s" % (
                  session.terrain_from_cache, session.terrain_received,
                  "-" if session.control_after is None else "%.2f" % session.control_after,
                  "-" if session.terrain_done_after is None else "%.2f" % session.terrain_done_after),
              "assets wanted/requested: %d/%d" % (len(session.assets_wanted), len(session.assets_requested)),
              "stats: %s" % session.stats()]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    account, password = _credentials(args)
    session = Session3D(args.host, args.port, udp_only=args.udp_only, account=account, password=password,
                        on_log=lambda t: print("[%6.2f] %s" % (time.monotonic() - t0, t), flush=True),
                        terrain_cache_dir=None if args.no_terrain_cache else terrain_cache_dir(args.host, args.port))
    t0 = time.monotonic()
    if not session.open():
        print("open failed: %s" % session.failure)
        return 1
    try:
        end = t0 + args.seconds
        walk_at = None
        corner = 0
        base = None
        while time.monotonic() < end and not session.finished:
            session.step()
            if args.walk and session.control_seen:
                now = time.monotonic()
                if base is None:
                    base = session.world.own_position
                    walk_at = now
                if base is not None and now >= walk_at:
                    dx, dy = WALK_SQUARE[corner % len(WALK_SQUARE)]
                    session.move_to((base[0] + dx, base[1] + dy, base[2]))
                    corner += 1
                    walk_at = now + WALK_DWELL_S
            time.sleep(0.005)
        print(report(session))
    finally:
        session.close()
    return 0 if (session.control_seen or session.camera_seen) else 2


if __name__ == "__main__":
    sys.exit(main())
