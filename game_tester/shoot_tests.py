"""
shoot_tests - live multi-bot projectile (PLI_SHOOT / PLI_SHOOT2) scenarios.

Bot A sends a shot through ``Client.shoot``; bot B, on the same level, must
receive a projectile event (``on_projectile``) whose fields match what was
sent, within the precision of the format the RECEIVER is relayed:

  * modern receiver (PLO_SHOOT2): pixel precision (1/16 tile), gmap segment and
    gravity on the wire.
  * 2.22 receiver (PLO_SHOOT): half-tile precision (position truncated to
    8-pixel units), no gravity, no segment.
  * 2.22 shooter (PLI_SHOOT): the server fills gravity with its default
    (2 tiles while power > 0).

Cases (a case that cannot run reports a skip with its reason):
  shoot_modern_to_modern          default 6.037 on both, positive coordinates
  shoot_gmap_segment              modern to modern on a segment other than 0,0
                                  (needs a gmap world, so only under --gmap)
  shoot_legacy_to_modern          2.22 shooter, 6.037 receiver
  shoot_modern_to_legacy          6.037 shooter, 2.22 receiver
  shoot_legacy_negative_coord     skipped: a bot cannot stand at a negative
                                  level-local coordinate

Run: python -m game_tester --shoot   (also part of the default run;
the gmap case runs with --gmap)
"""

from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Tuple

from pyreborn.packet_codec.gameplay import _shoot_angle_byte
from reborn_protocol.coords import local_coord, segment_at

from .game_bot import GameBot, Issue
from .reporter import TestResult
from .test_scenarios import reset_account_position

SHOOT_DEADLINE = 5.0

# A shot with every field distinct and non-default.
GANI = "fireball"
PARAMS = "a1,b2,c3"
POWER = 40
GRAVITY = 3
DIRECTION = 1                       # left: angle pi, wire byte 110
ANGLE_BYTE = _shoot_angle_byte(math.pi)
ZANGLE_BYTE = 110                   # flat


def _issue(desc: str) -> Issue:
    return Issue(timestamp=time.time(), severity="HIGH", category="shoot",
                 description=desc)


def _pump(bots: List[GameBot], seconds: float):
    deadline = time.time() + seconds
    while time.time() < deadline:
        for b in bots:
            b.update(0.05)


def _local(client) -> Tuple[float, float]:
    return local_coord(client.player.x), local_coord(client.player.y)


def _expected(shooter, shooter_modern: bool, receiver_modern: bool,
              start: Tuple[float, float], seg: Tuple[int, int]) -> Dict:
    """What the receiver must see, derived from the shooter's local position."""
    x, y = start
    if shooter_modern:
        px, py = round(x * 16), round(y * 16)         # pixels sent
    else:
        px, py = int(x * 2) * 8, int(y * 2) * 8       # half tiles sent
    if receiver_modern:
        ex, ey = px / 16.0, py / 16.0
    else:
        ex, ey = (px // 8) / 2.0, (py // 8) / 2.0     # gchar of 8-pixel units
    exp = {"x": ex, "y": ey, "sangle": ANGLE_BYTE, "sanglez": ZANGLE_BYTE,
           "power": POWER, "gani": GANI, "params": PARAMS}
    if receiver_modern:
        exp["gravity"] = float(GRAVITY) if shooter_modern else 2.0
        exp["map_x"], exp["map_y"] = seg
    return exp


def _compare(got: Dict, exp: Dict) -> List[str]:
    bad = []
    for field, want in exp.items():
        have = got.get(field)
        if isinstance(want, float):
            ok = have is not None and abs(have - want) < 1e-6
        else:
            ok = have == want
        if not ok:
            bad.append(f"{field}: sent/expected {want!r}, received {have!r}")
    return bad


def _shoot_case(name: str, shooter: GameBot, receiver: GameBot,
                shooter_modern: bool, receiver_modern: bool,
                seg: Tuple[int, int] = (0, 0)) -> TestResult:
    start = time.time()
    direction = f"{'6.037' if shooter_modern else '2.22'} shooter -> " \
                f"{'6.037' if receiver_modern else '2.22'} receiver"
    got: List[Dict] = []
    shooter_id = -1
    receiver.client.on_projectile = got.append
    try:
        _pump([shooter, receiver], 0.5)
        # A position with a sub-half-tile fraction, so the legacy format's
        # truncation is exercised (the level start is on a half tile).
        shooter.client.warp_to_level(shooter.client._current_level_name,
                                     21.3125, 40.6875)
        _pump([shooter, receiver], 1.0)
        pos = _local(shooter.client)
        shooter_id = next(
            (pid for pid, pd in receiver.client.players.items()
             if pd.get('account', '').lower() == shooter.name.lower()
             or pd.get('nickname', '').lower() == shooter.name.lower()), -1)
        if not shooter.client.shoot(direction=DIRECTION, speed=POWER, gani=GANI,
                                    gravity=GRAVITY, params=PARAMS):
            return TestResult(name, False, time.time() - start,
                              f"{direction}: shoot() refused to send",
                              [_issue(f"{direction}: shoot() returned False")])
        deadline = time.time() + SHOOT_DEADLINE
        while time.time() < deadline and not got:
            _pump([shooter, receiver], 0.1)
    finally:
        receiver.client.on_projectile = None
    if not got:
        msg = (f"{direction}: no projectile event reached the receiver within "
               f"{SHOOT_DEADLINE:.0f}s (shooter id {shooter_id}, "
               f"sent at local {pos})")
        return TestResult(name, False, time.time() - start, msg, [_issue(msg)])
    info = got[0]
    exp = _expected(shooter, shooter_modern, receiver_modern, pos, seg)
    exp["shooter"] = shooter_id
    bad = _compare(info, exp)
    if bad:
        msg = f"{direction}: field mismatch: " + "; ".join(bad)
        return TestResult(name, False, time.time() - start, msg, [_issue(msg)])
    return TestResult(name, True, time.time() - start,
                      f"{direction}: all {len(exp)} fields match "
                      f"(x={info['x']}, y={info['y']})")


def _skip(name: str, reason: str) -> TestResult:
    return TestResult(name, True, 0.0, f"SKIPPED: {reason}", skipped=True)


def _pair(host: str, port: int, accounts: Tuple[str, str],
          shooter_version: str, receiver_version: str
          ) -> Tuple[Optional[GameBot], Optional[GameBot], str]:
    a = GameBot(accounts[0], host, port, version=shooter_version)
    b = GameBot(accounts[1], host, port, version=receiver_version)
    if not a.connect():
        b.disconnect(); a.disconnect()
        return None, None, f"{accounts[0]} ({shooter_version}) failed to connect"
    if not b.connect():
        a.disconnect(); b.disconnect()
        return None, None, f"{accounts[1]} ({receiver_version}) failed to connect"
    _pump([a, b], 1.0)
    if a.client._current_level_name != b.client._current_level_name:
        names = (a.client._current_level_name, b.client._current_level_name)
        a.disconnect(); b.disconnect()
        return None, None, f"bots not on the same level: {names}"
    return a, b, ""


def _run_pair(name: str, host: str, port: int, accounts, sv: str, rv: str,
              **kw) -> TestResult:
    a, b, err = _pair(host, port, accounts, sv, rv)
    if a is None:
        return TestResult(name, False, 0.0, err, [_issue(err)])
    try:
        return _shoot_case(name, a, b, sv != "2.22", rv != "2.22", **kw)
    except Exception as e:  # noqa: BLE001
        return TestResult(name, False, 0.0, f"Exception: {e}", [_issue(str(e))])
    finally:
        a.disconnect(); b.disconnect()
        time.sleep(0.3)


def _run_gmap_case(host: str, port: int, accounts) -> TestResult:
    from .gmap_tests import CENTER_SEG, EAST_SEG, _enter_gmap
    name = "shoot_gmap_segment"
    a, b, err = _pair(host, port, accounts, "6.037", "6.037")
    if a is None:
        return TestResult(name, False, 0.0, err, [_issue(err)])
    try:
        _enter_gmap(a, CENTER_SEG, 32, 32)
        if not a.client.is_gmap:
            return _skip(name, "server has no gmap loaded (default QA world); "
                               "run with --gmap against ../funtimes-pygserver")
        _enter_gmap(b, CENTER_SEG, 20, 32)
        _pump([a, b], 1.0)
        # Shooter on the east segment (2,1): the receiver on the centre
        # segment lies within the 3x3 range the server relays to.
        a.client.warp_to_level(EAST_SEG, 12.5, 30.25)
        _pump([a, b], 2.0)
        seg = segment_at(a.client.player.x, a.client.player.y)
        if seg == (0, 0):
            msg = (f"shooter did not reach a segment other than (0,0) "
                   f"(at {seg})")
            return TestResult(name, False, 0.0, msg, [_issue(msg)])
        return _shoot_case(name, a, b, True, True, seg=seg)
    except Exception as e:  # noqa: BLE001
        return TestResult(name, False, 0.0, f"Exception: {e}", [_issue(str(e))])
    finally:
        a.disconnect(); b.disconnect()
        time.sleep(0.5)
        for acct in accounts:
            reset_account_position(acct)


def run_shoot_tests(host: str = "localhost", port: int = 14900,
                    gmap: bool = False,
                    accounts: Tuple[str, str] = ("testbot1", "testbot2")
                    ) -> List[TestResult]:
    """Run the shoot scenarios. ``gmap=True`` runs only the gmap-segment case."""
    if gmap:
        return [_run_gmap_case(host, port, accounts)]
    results = [
        _run_pair("shoot_modern_to_modern", host, port, accounts,
                  "6.037", "6.037"),
        _skip("shoot_gmap_segment",
              "needs a gmap world; the default QA world has none "
              "(covered by --gmap)"),
        _run_pair("shoot_legacy_to_modern", host, port, accounts,
                  "2.22", "6.037"),
        _run_pair("shoot_modern_to_legacy", host, port, accounts,
                  "6.037", "2.22"),
        _skip("shoot_legacy_negative_coord",
              "a bot cannot stand at a negative level-local coordinate; "
              "the level clamps movement to 0..63, so the legacy negative "
              "path is only reachable by a hand-built packet"),
    ]
    return results
