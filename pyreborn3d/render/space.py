"""Coordinate conventions and camera maths. The one place that knows which way is up.

World conventions (the 3D server's):

* Z is up, +y is north, +x is east. One world unit is one 2D tile.
* The terrain is 256 x 256 squares of ``square_size`` units, centred on the origin
  (``Terrain.origin``), heights in world units (``Terrain.height``).
* A GameObject's rotation is an axis and an angle in radians. A positive angle about +z turns
  CLOCKWISE seen from above, the opposite of the right-handed rule, so :func:`axis_angle_matrix`
  negates it. A script's ``eulerrotation`` on an object turns the OTHER way (positive z is
  counter-clockwise); it reaches this form only through
  :func:`pyreborn3d.scripts.scene_overrides.object_euler_to_axis_angle`.

Camera conventions: ``yaw`` 0 looks along +y, a positive yaw turns toward +x (clockwise from
above); ``pitch`` 0 is level, positive looks up. Angles are radians. All matrices are the
usual column-vector form (``clip = M @ [x, y, z, 1]``); upload ``M.T`` row-major to GL.

A server script's camera pose (``eulerrotation`` text ``"pitch roll yaw"``, positive pitch looks
DOWN, see :mod:`pyreborn3d.scripts.scene_overrides`) becomes this camera in exactly one place,
:func:`apply_script_pose`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

import numpy as np

Vec3 = Tuple[float, float, float]

#: Horizontal field of view the real client defaults to when the server never sends one.
DEFAULT_FOV_DEGREES = 90.0
NEAR_PLANE = 0.4
FAR_PLANE = 5000.0
#: The near plane may grow with the camera's clearance above the ground, because nothing can be nearer than the
#: ground and the 24-bit depth step grows with distance squared over the near plane: a camera 300 m up with the
#: ground-level 0.4 m plane has a step of about 1.3 cm, enough to fight a shore 25 cm high.
NEAR_MAX = 16.0
NEAR_PER_CLEARANCE = 0.05
NEAR_PER_OBJECT = 0.25     # and never beyond this share of the distance to the nearest object
DEFAULT_SPEED = 30.0
MIN_SCENE_RADIUS = 1.0
PITCH_LIMIT = math.radians(89.0)

MODE_FREE = "free"
MODE_FOLLOW = "follow"
MODES = (MODE_FREE, MODE_FOLLOW)


def forward_vector(yaw: float, pitch: float) -> np.ndarray:
    cp = math.cos(pitch)
    return np.array([math.sin(yaw) * cp, math.cos(yaw) * cp, math.sin(pitch)], dtype=np.float64)


def right_vector(yaw: float) -> np.ndarray:
    return np.array([math.cos(yaw), -math.sin(yaw), 0.0], dtype=np.float64)


def normalize(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-12 else v


def vertical_fov(horizontal_degrees: float, aspect: float) -> float:
    """Vertical FOV in radians for a horizontal FOV in degrees."""
    half = math.radians(min(max(horizontal_degrees, 10.0), 170.0)) / 2.0
    return 2.0 * math.atan(math.tan(half) / max(aspect, 1e-6))


def depth_near(base: float, clearance: float, nearest: float = math.inf) -> float:
    """The near plane for a frame: ``base`` when the camera is low (or the inputs are unusable), up to
    NEAR_MAX at a clearance of 320 m, held back to a quarter of the distance to the nearest object (the
    centre of the closest drawn object) so nothing near the camera is clipped. Never below ``base``."""
    if not (math.isfinite(clearance) and clearance > 0.0):
        return base
    near = min(NEAR_MAX, NEAR_PER_CLEARANCE * clearance)
    if math.isfinite(nearest) and nearest >= 0.0:
        near = min(near, NEAR_PER_OBJECT * nearest)
    return max(base, near)


def perspective(fov_y: float, aspect: float, near: float = NEAR_PLANE, far: float = FAR_PLANE) -> np.ndarray:
    f = 1.0 / math.tan(fov_y / 2.0)
    m = np.zeros((4, 4), dtype=np.float64)
    m[0, 0] = f / aspect
    m[1, 1] = f
    m[2, 2] = (far + near) / (near - far)
    m[2, 3] = 2.0 * far * near / (near - far)
    m[3, 2] = -1.0
    return m


def look_at(eye: Sequence[float], target: Sequence[float], up: Sequence[float] = (0.0, 0.0, 1.0)) -> np.ndarray:
    eye_v = np.asarray(eye, dtype=np.float64)
    fwd = normalize(np.asarray(target, dtype=np.float64) - eye_v)
    right = normalize(np.cross(fwd, np.asarray(up, dtype=np.float64)))
    true_up = np.cross(right, fwd)
    m = np.identity(4, dtype=np.float64)
    m[0, :3], m[1, :3], m[2, :3] = right, true_up, -fwd
    m[:3, 3] = -m[:3, :3] @ eye_v
    return m


def axis_angle_matrix(axis: Sequence[float], angle: float) -> np.ndarray:
    """3x3 rotation for the engine's convention (positive about +z is clockwise from above)."""
    a = np.asarray(axis, dtype=np.float64)
    n = float(np.linalg.norm(a))
    if n < 1e-9 or angle == 0.0:
        return np.identity(3)
    x, y, z = a / n
    theta = -angle
    c, s = math.cos(theta), math.sin(theta)
    t = 1.0 - c
    return np.array([[t * x * x + c, t * x * y - s * z, t * x * z + s * y],
                     [t * x * y + s * z, t * y * y + c, t * y * z - s * x],
                     [t * x * z - s * y, t * y * z + s * x, t * z * z + c]], dtype=np.float64)


def model_matrix(position: Sequence[float], axis: Sequence[float], angle: float,
                 scale: Sequence[float]) -> np.ndarray:
    """Translate * rotate * scale. A (0, 0, 0) scale means unit scale (the wire's "unset")."""
    sx, sy, sz = scale
    if sx == 0.0 and sy == 0.0 and sz == 0.0:
        sx = sy = sz = 1.0
    m = np.identity(4, dtype=np.float64)
    m[:3, :3] = axis_angle_matrix(axis, angle) @ np.diag([sx, sy, sz])
    m[:3, 3] = position
    return m


def replica_rotation(turn_degrees: Sequence[float]) -> np.ndarray:
    """The 3x3 turn of a shape replicator's copy: about z, then y, then x (``turn_degrees`` is x, y, z), each in
    the engine's sense, as the reference places a copy (third-party/graal-client-repro/common/cpp/graal3dengine/
    render/replicate.cpp: translation * rot z * rot y * rot x * scale)."""
    tx, ty, tz = (math.radians(v) for v in turn_degrees)
    return (axis_angle_matrix((0, 0, 1), tz) @ axis_angle_matrix((0, 1, 0), ty) @ axis_angle_matrix((1, 0, 0), tx))


def replica_matrices(position: Sequence[float], turn_degrees: Sequence[float],
                     scale: Sequence[float]) -> Tuple[np.ndarray, np.ndarray]:
    """(model, normal matrix) of a replicator copy. A (0, 0, 0) scale is unit scale, as everywhere else."""
    sx, sy, sz = scale
    if sx == 0.0 and sy == 0.0 and sz == 0.0:
        sx = sy = sz = 1.0
    rot = replica_rotation(turn_degrees)
    m = np.identity(4, dtype=np.float64)
    m[:3, :3] = rot @ np.diag([sx, sy, sz])
    m[:3, 3] = position
    inv = [1.0 / v if abs(v) > 1e-6 else 1.0e6 for v in (sx, sy, sz)]
    return m, rot @ np.diag(inv)


def normal_matrix(axis: Sequence[float], angle: float, scale: Sequence[float]) -> np.ndarray:
    """Inverse transpose of the model's 3x3 (rotation * scale) without inverting: R * diag(1 / s)."""
    sx, sy, sz = scale
    if sx == 0.0 and sy == 0.0 and sz == 0.0:
        sx = sy = sz = 1.0
    inv = [1.0 / v if abs(v) > 1e-6 else 1.0e6 for v in (sx, sy, sz)]
    return axis_angle_matrix(axis, angle) @ np.diag(inv)


def gl_bytes(m: np.ndarray) -> bytes:
    """A matrix as GL wants it: float32, column-major."""
    return np.ascontiguousarray(m.T, dtype=np.float32).tobytes()


@dataclass
class Camera:
    """A free-fly or chase camera.

    ``free``: ``position`` is the eye. ``follow``: the eye orbits ``target`` at ``distance``
    along the opposite of the look direction (the app sets ``target`` to the own object).
    """

    position: Vec3 = (0.0, 0.0, 30.0)
    yaw: float = 0.0
    pitch: float = 0.0
    mode: str = MODE_FREE
    target: Vec3 = (0.0, 0.0, 0.0)
    distance: float = 14.0
    fov_degrees: float = 0.0    # horizontal; 0 means "the server never said"
    near: float = NEAR_PLANE
    far: float = FAR_PLANE
    speed: float = DEFAULT_SPEED    # free-flight world units per second, before the user's scale
    speed_scale: float = 1.0        # the user's multiplier (keys)
    roll: float = 0.0               # about the look direction (script poses only), script sense

    @property
    def horizontal_fov(self) -> float:
        return self.fov_degrees if self.fov_degrees > 0 else DEFAULT_FOV_DEGREES

    @property
    def forward(self) -> np.ndarray:
        return forward_vector(self.yaw, self.pitch)

    @property
    def beyond_pitch_limit(self) -> bool:
        """A script pose looks past the clamp the look-at construction can take (its up vector flips there)."""
        return abs(self.pitch) > PITCH_LIMIT

    @property
    def right(self) -> np.ndarray:
        if self.beyond_pitch_limit:
            return script_basis(-self.pitch, self.roll, self.yaw)[0]
        return right_vector(self.yaw)

    @property
    def eye(self) -> np.ndarray:
        if self.mode == MODE_FOLLOW:
            return np.asarray(self.target, dtype=np.float64) - self.forward * self.distance
        return np.asarray(self.position, dtype=np.float64)

    def fit_scene(self, radius: float, terrain: bool) -> None:
        """Adapt the clip planes and the flight speed to a scene of ``radius`` world units.

        A scene with terrain keeps the full-size defaults; a small object cluster gets a close
        near plane, a nearer far plane and a speed in proportion.
        """
        radius = radius if math.isfinite(radius) and radius > 0 else 1.0
        if terrain:
            self.near, self.far, self.speed = NEAR_PLANE, FAR_PLANE, max(DEFAULT_SPEED, radius * 0.25)
            return
        self.near = min(NEAR_PLANE, max(0.02, radius * 0.01))
        self.far = min(FAR_PLANE, max(100.0 * self.near, radius * 40.0, 50.0))
        self.speed = min(max(radius * 0.5, 0.5), 200.0)

    def look(self, d_yaw: float, d_pitch: float) -> None:
        self.yaw = (self.yaw + d_yaw) % (2.0 * math.pi)
        self.pitch = min(max(self.pitch + d_pitch, -PITCH_LIMIT), PITCH_LIMIT)

    def move_free(self, forward: float, right: float, up: float) -> None:
        """Move the free camera by world-unit amounts along its look direction, right and world up."""
        p = np.asarray(self.position, dtype=np.float64) + self.forward * forward + self.right * right
        p[2] += up
        self.position = (float(p[0]), float(p[1]), float(p[2]))

    def view_matrix(self) -> np.ndarray:
        eye = self.eye
        if self.roll == 0.0 and not self.beyond_pitch_limit:
            return look_at(eye, eye + self.forward)
        right, fwd, up = script_basis(-self.pitch, self.roll, self.yaw)
        m = np.identity(4, dtype=np.float64)
        m[0, :3], m[1, :3], m[2, :3] = right, up, -fwd
        m[:3, 3] = -m[:3, :3] @ eye
        return m

    def projection(self, aspect: float) -> np.ndarray:
        return perspective(vertical_fov(self.horizontal_fov, aspect), aspect, self.near, self.far)

    def view_projection(self, aspect: float) -> np.ndarray:
        return self.projection(aspect) @ self.view_matrix()


def script_basis(pitch: float, roll: float, yaw: float) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(right, forward, up) of a script ``eulerrotation`` (positive pitch looks down): the columns of
    :func:`pyreborn3d.scripts.scene_overrides.euler_matrix`, the scripts' own definition."""
    from ..scripts.scene_overrides import euler_matrix
    m = np.asarray(euler_matrix(pitch, roll, yaw), dtype=np.float64)
    return m[:, 0], m[:, 1], m[:, 2]


def apply_script_pose(camera: "Camera", position: Sequence[float], pitch: float, roll: float, yaw: float) -> bool:
    """Put ``camera`` exactly at a pose a script committed: the eye at ``position``, looking along the
    script's forward. Script pitch is positive DOWN, the camera's positive UP, so it is negated; yaw has
    the same sense in both. The pitch is NOT clamped to the 89 degrees the user's look is: a pose beyond it
    draws through the scripts' own rotation (:func:`script_basis`, stable straight up and down). False
    (camera untouched) for a non-finite value."""
    vals = [float(v) for v in position[:3]] + [float(pitch), float(roll), float(yaw)]
    if len(vals) != 6 or not all(math.isfinite(v) for v in vals):
        return False
    camera.mode = MODE_FREE
    camera.position = (vals[0], vals[1], vals[2])
    camera.pitch = math.remainder(-vals[3], 2.0 * math.pi)     # not clamped: a view past straight up is the script's
    camera.yaw = vals[5] % (2.0 * math.pi)
    camera.roll = vals[4]
    return True


def parse_camera_spec(spec: str) -> Tuple[Vec3, float, float]:
    """``x,y,z,yaw,pitch`` (angles in degrees) to a position and radians."""
    parts = [float(p) for p in spec.split(",")]
    if len(parts) != 5:
        raise ValueError("camera needs x,y,z,yaw,pitch")
    return (parts[0], parts[1], parts[2]), math.radians(parts[3]), math.radians(parts[4])


def project_point(vp: np.ndarray, point: Sequence[float],
                  near: float = NEAR_PLANE) -> Optional[Tuple[float, float, float]]:
    """Clip-space (x, y, w) of a world point, None when it is behind the near plane."""
    c = vp @ np.array([point[0], point[1], point[2], 1.0])
    if c[3] <= near:
        return None
    return float(c[0]), float(c[1]), float(c[3])


def scene_extent(world) -> Tuple[Vec3, float]:
    """(centroid, radius) of the positioned objects of a world (Cameras count too); radius at least 1."""
    pts = [o.position for o in world.objects.values() if o.class_name in ("GameObject", "Camera")]
    if not pts:
        return (0.0, 0.0, 0.0), MIN_SCENE_RADIUS
    arr = np.asarray(pts, dtype=np.float64)
    centre = arr.mean(axis=0)
    radius = float(np.max(np.linalg.norm(arr - centre, axis=1)))
    return (float(centre[0]), float(centre[1]), float(centre[2])), max(radius, MIN_SCENE_RADIUS)


def _aim(eye: Sequence[float], target: Sequence[float]) -> Tuple[float, float]:
    dx, dy, dz = (target[0] - eye[0], target[1] - eye[1], target[2] - eye[2])
    flat = math.hypot(dx, dy)
    if flat < 1e-9 and abs(dz) < 1e-9:
        return 0.0, 0.0
    yaw = math.atan2(dx, dy) if flat > 1e-9 else 0.0
    return yaw % (2.0 * math.pi), min(max(math.atan2(dz, flat), -PITCH_LIMIT), PITCH_LIMIT)


def initial_view(world) -> Tuple[Vec3, float, float]:
    """A sensible free-camera start when the server named no control object.

    At the selected Camera ghost if there is one, else a Camera control object, else the first Camera ghost
    (lowest index), looking at the centroid of the other objects; with no Camera, back and above the centroid looking at it.
    """
    cams = sorted(i for i, o in world.objects.items() if o.class_name == "Camera")
    cam_index = next((i for i in (world.camera_index, world.control_index) if i in cams), cams[0] if cams else None)
    others = [o.position for o in world.objects.values() if o.class_name == "GameObject"]
    if cam_index is not None:
        eye = world.objects[cam_index].position
        if others:
            centre = tuple(float(v) for v in np.asarray(others, dtype=np.float64).mean(axis=0))
            yaw, pitch = _aim(eye, centre)
        else:
            yaw, pitch = 0.0, 0.0
        return eye, yaw, pitch
    centre, radius = scene_extent(world)
    eye = (centre[0], centre[1] - 2.5 * radius, centre[2] + 0.8 * radius)
    yaw, pitch = _aim(eye, centre)
    return eye, yaw, pitch
