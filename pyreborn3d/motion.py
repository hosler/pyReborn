"""Where another object is drawn between server updates, pure logic.

Ported from third-party/graal-client-repro/common/cpp/graal3dengine/render/motion.cpp (Apache-2.0; see NOTICE):
each time a new target arrives the object glides in a straight line from where it is drawn to the target over
the time since the previous target, clamped to [MIN_GLIDE_S, MAX_GLIDE_S]. The lab behind that file (real 5.12,
movetype interpolate or rigid) saw the real client glide the same way and run a quarter to half a unit behind a
target that steps 0.5 units a second.

Changes from the port: the C++ reads the target from a movement record and a serial; here the target is the
object's received transform and a change of it is the serial. Rotation glides too, the short way round. A jump
farther than ``snap_distance`` (a teleport, or a re-seat by the server), or after a silence longer than
``STALE_S``, snaps. When an update is late the object keeps going at the last velocity for
``MAX_EXTRAPOLATE_S``, then eases back onto the last target over ``SETTLE_S``; the C++ simply stops, which
stutters at a 10 Hz update rate.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Tuple

Vec3 = Tuple[float, float, float]

MIN_GLIDE_S = 0.05     # kMinGlideSeconds in motion.hpp
MAX_GLIDE_S = 1.0      # kMaxGlideSeconds
MAX_EXTRAPOLATE_S = 0.15
SETTLE_S = 0.25        # after the extrapolation window, the time to ease back onto the target
STALE_S = 2.0
DEFAULT_SNAP_DISTANCE = 100.0
MAX_TRACKS = 4096
_SAME = 1e-6


def _finite3(v: Any) -> bool:
    try:
        return len(v) == 3 and all(math.isfinite(c) for c in v)
    except TypeError:
        return False


def _lerp3(a: Vec3, b: Vec3, t: float) -> Vec3:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _angle_delta(a: float, b: float) -> float:
    return (b - a + math.pi) % math.tau - math.pi


@dataclass
class _Track:
    start_pos: Vec3
    target: Vec3
    velocity: Vec3
    start_angle: float
    target_angle: float
    start: float
    duration: float
    last_target_at: float
    limit: float = 0.0        # the extrapolation never exceeds the last step


class MotionTracker:
    """Per-object glide state. ``position(index, target, angle, now)`` is the pose to draw."""

    def __init__(self, snap_distance: float = DEFAULT_SNAP_DISTANCE) -> None:
        self.snap_distance = snap_distance
        self._tracks: Dict[int, _Track] = {}
        self.snaps = 0

    def __len__(self) -> int:
        return len(self._tracks)

    def _drawn(self, t: _Track, now: float) -> Tuple[Vec3, float]:
        if t.duration > 0 and now < t.start + t.duration:
            f = (now - t.start) / t.duration
            return _lerp3(t.start_pos, t.target, f), t.start_angle + _angle_delta(t.start_angle, t.target_angle) * f
        late = max(now - (t.start + t.duration), 0.0)
        over = min(late, MAX_EXTRAPOLATE_S)
        # past the extrapolation window the object eases back onto its last server position, so a stopped object
        # is not drawn ahead of where the server says it is
        back = 1.0 - min(max((late - MAX_EXTRAPOLATE_S) / SETTLE_S, 0.0), 1.0)
        ex, ey, ez = (c * over * back for c in t.velocity)
        length = math.sqrt(ex * ex + ey * ey + ez * ez)
        if length > t.limit > 0:
            ex, ey, ez = (c * t.limit / length for c in (ex, ey, ez))
        elif t.limit <= 0:
            ex = ey = ez = 0.0
        pos = (t.target[0] + ex, t.target[1] + ey, t.target[2] + ez)
        return pos, t.target_angle

    def position(self, index: int, target: Vec3, angle: float, now: float, jump: bool = False
                 ) -> Tuple[Vec3, float]:
        """The drawn ``(position, angle)`` of ghost ``index`` whose latest received target is ``target``.

        ``jump`` (movetype list) lands on every target at once: no glide and no extrapolation. Otherwise the object
        glides, and when the next target is late it carries on for at most ``MAX_EXTRAPOLATE_S`` and at most the
        length of its last step, then eases back (never an unbounded run-on)."""
        if not _finite3(target) or not math.isfinite(angle) or not math.isfinite(now):
            return target, angle if math.isfinite(angle) else 0.0
        t = self._tracks.get(index)
        if t is None:
            if len(self._tracks) >= MAX_TRACKS:
                return target, angle
            self._tracks[index] = _Track(target, target, (0.0, 0.0, 0.0), angle, angle, now, 0.0, now)
            return target, angle
        if jump:
            if t.duration > 0 or t.velocity != (0.0, 0.0, 0.0):
                self._tracks[index] = t = _Track(t.target, t.target, (0.0, 0.0, 0.0), t.target_angle, t.target_angle,
                                                 now, 0.0, now)       # the movetype changed from a glide to a jump
            if (max(abs(a - b) for a, b in zip(target, t.target)) > _SAME or abs(_angle_delta(angle, t.target_angle)) > _SAME):
                self._tracks[index] = _Track(target, target, (0.0, 0.0, 0.0), angle, angle, now, 0.0, now)
            return target, angle
        changed = (max(abs(a - b) for a, b in zip(target, t.target)) > _SAME
                   or abs(_angle_delta(angle, t.target_angle)) > _SAME)
        if changed:
            interval = now - t.last_target_at
            drawn, drawn_angle = self._drawn(t, now)
            if (math.dist(target, drawn) > self.snap_distance or math.dist(target, t.target) > self.snap_distance
                    or interval > STALE_S or interval < 0):
                self.snaps += 1
                self._tracks[index] = _Track(target, target, (0.0, 0.0, 0.0), angle, angle, now, 0.0, now)
                return target, angle
            span = min(max(interval, MIN_GLIDE_S), MAX_GLIDE_S)
            step = tuple((a - b) / max(interval, MIN_GLIDE_S) for a, b in zip(target, t.target))
            self._tracks[index] = t = _Track(drawn, target, step, drawn_angle, angle, now, span, now,
                                             math.dist(target, t.target))  # type: ignore[arg-type]
        return self._drawn(t, now)

    def prune(self, live: Iterable[int]) -> None:
        keep = set(live)
        for index in [i for i in self._tracks if i not in keep]:
            del self._tracks[index]
