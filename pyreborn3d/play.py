"""One frame of play, no GL: input and demo in, own movement and chat out, drawn poses for the renderer.

:class:`Play` owns the controller, the input state, the chat scrollback and the glide of other objects. The
window loop and the offscreen loop both call :meth:`Play.tick` once per frame and hand the returned
:class:`Frame` to the renderer, so the two paths cannot drift apart.

With server scripts running, the frame loop steps them first and passes their output to
:meth:`Play.tick`. While they drive the control object (``out.drives_control``) the built-in
controller stands down completely: it neither moves nor reports the own object; the view is the
scripts' committed camera pose and that pose (or what scripts wrote to a GameObject control object)
is what goes to the link, at the same spacing as the built-in reports. When they stop driving, the
controller takes over again from where the server has the object.

The own object's position is predicted here and the server's word on it wins (pygserver corrects a
refused step, a third-party server moves the object by script). Every position the server sends for
it (:meth:`Session3D.take_own_states`) is checked at once, held keys or not:

* within CORRECTION_HEIGHTS of the prediction: nothing to do;
* else one of the positions this client reported, to float32 precision (the wire's), that was still our
  newest report less than AGREE_WINDOW_S ago (a report stood for as long as nothing replaced it: standing
  still and then walking off keeps the standing spot fresh), and no older than the last report a server
  state already matched (copies come back in order): a late copy of our own report (a server that relays
  the own object back, latency), nothing to do. A move back to a spot we left longer ago, or out of
  order, is the server's;
* else a correction: the walker is put there now (:meth:`Controller.correct`, the reports are not
  replayed: the server does not say which it has seen) and, when it is a refused step (about one step
  long for the link's round trip, :meth:`Controller.refused_step_limit`, and pulling the walker back
  against its walk: :data:`pyreborn3d.controls.REFUSED_ANGLE`), the walk keeps
  out of the refused direction until the input turns or stops (:meth:`Controller.refuse`), so a wall the
  client did not predict stops the walker instead of a correction every packet. A push sideways or
  forwards (a script) is taken without that.

The contract with pygserver that makes the second rule safe: a correction is never a position the
client reported. A refused step stops flush against the blocker or slides (a new position), and a
step refused outright moves the mover 1 cm back (pygserver ``world3d.CORRECTION_NUDGE_M``).

What the walker collides with is :attr:`Play.obstacles` (:mod:`pyreborn3d.collide`): the app feeds it
the shapes its asset store loads. Whether the walk predicts walls at all is ``collision``:

* ``auto`` (the default): like the 5.12 client, which has no client-side collision
  (third-party/Graal_analysis/torque/3d-capability-board.tsv, T3D-074), until the server refuses a
  step this session (a refused step as above; a push, a warp or a late copy is none); from then on the
  walk predicts walls for the rest of the session;
* ``on`` / ``off``: always / never.

The correction rules above and the refusal latch hold in every mode, so against a server that never
corrects, ``auto`` moves exactly as a client with no prediction.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from . import chat
from .collide import Obstacles
from .controls import ButtonEdges, Controller, InputState, MODE_FREE, Scale, ScaleLatch
from .demo import DemoScript
from .motion import MotionTracker

Vec3 = Tuple[float, float, float]

SCALE_REFRESH_S = 1.0
RESEAT_DISTANCE = 1e-3        # a server state within this of a position we reported is that report coming back
RESEAT_RELATIVE = 1e-6        # ... or this share of its largest coordinate (float32 round trip at large coordinates)
SEND_INTERVAL_S = 0.032       # the link's own minimum spacing of data packets (link3d MIN_DATA_INTERVAL_S)
SNAP_HEIGHTS = 16.0           # a glide longer than this many character heights is a teleport
CHAT_PANEL_LINES = 6
MODE_SCRIPT = "script"
#: The server's Camera ghost is in mode 1 ("look at the player's own object"): the view stands at that camera and
#: turns to the control object (third-party/Graal_analysis/torque/3d-formats-renderer-camera-by-build.md, lab).
MODE_SERVER_LOOK = "server-look"
CAMERA_MODE_LOOK_AT_OWN = 1
PITCH_LIMIT = math.radians(89.0)
SCRIPT_GRACE_S = 0.5          # scripts keep the control this long after a step that produced no output
CORRECTION_HEIGHTS = 0.03     # a server position farther than this (character heights) from ours is a correction
AGREE_WINDOW_S = 0.75         # how late a copy of our own report may come back (round trip plus server pacing)
COLLISION_MODES = ("auto", "on", "off")
MAX_REPORTED = 256


@dataclass
class Frame:
    """What the renderer needs for one frame. ``controlled`` is False with no control object (free camera)."""

    controlled: bool = False
    eye: Vec3 = (0.0, 0.0, 0.0)
    yaw: float = 0.0
    pitch: float = 0.0
    avatar_visible: bool = False
    own_index: int = -1
    box_unit: float = 0.0
    poses: Dict[int, Tuple[Vec3, float]] = field(default_factory=dict)
    chat_lines: List[str] = field(default_factory=list)
    entry_line: str = ""
    mode: str = MODE_FREE
    scale: Optional[Scale] = None
    #: scripts drive the control object; ``script_pose`` is their camera (position, pitch, roll, yaw), script
    #: convention, or None when they committed none yet
    scripted: bool = False
    script_pose: Optional[Tuple[Vec3, float, float, float]] = None


class Play:
    def __init__(self, session: Any, demo: Optional[DemoScript] = None, obstacles: Optional[Obstacles] = None,
                 collision: str = "auto") -> None:
        if collision not in COLLISION_MODES:
            raise ValueError("collision must be one of %s" % ", ".join(COLLISION_MODES))
        self.session = session
        self.demo = demo
        self.collision = collision
        #: The walk predicts walls (module docstring); ``auto`` turns it on at the first refused step.
        self.predicting = collision == "on"
        #: What the walker collides with; the app gives it the loaded shapes (``add_shape``).
        self.obstacles = obstacles if obstacles is not None else Obstacles()
        self.input = InputState()
        self.log = chat.ChatLog()
        self.motion = MotionTracker()
        self.controller: Optional[Controller] = None
        self.scale: Optional[Scale] = None
        self.demo_started: Optional[float] = None
        self.sent: Optional[Vec3] = None            # the last position we reported (or seated at)
        self._sent_yaw: Optional[float] = None
        self._sent_at = -1e9
        self._send_pending = False
        self._latch = ScaleLatch()
        self._scale_at = -1e9
        self._bubble_until = 0.0
        self.last_now: Optional[float] = None
        self.chat_sent: List[str] = []
        self.script_driving = False
        self.script_started: Optional[float] = None   # when scripts first drove the control object
        self._script_sent_version: Any = None   # (camera commit, control object's override version) last sent
        self.script_edges = ButtonEdges()       # the pad's toggle button (F8): once per press (controls.script_input)
        self._last_out: Any = None              # the last script output, shown through a failed step's grace
        self._last_out_at = -1e9
        self._control_index = -1
        #: (time, position) of each own position reported, newest last (module docstring).
        self._reported: Deque[Tuple[float, Vec3]] = deque(maxlen=MAX_REPORTED)
        self._agreed_at = -1e9                  # time of the newest report a server state matched
        self.corrections = 0                    # server states taken as corrections
        self.agreements = 0                     # late server states that matched a report

    # -- chat ----------------------------------------------------------------

    def open_chat(self) -> None:
        self.input.release_all()
        self.input.chat.open()

    def submit_chat(self, now: float) -> Optional[str]:
        """Send what the entry holds (the Enter key, or the demo's typing). Returns the line sent."""
        line = self.input.chat.submit()
        if not line:
            return None
        return self._send_chat(line, now)

    def _send_chat(self, line: str, now: float) -> Optional[str]:
        sent = self.session.say(line)
        if not sent:
            return None
        obj = self.session.world.control_object
        self.log.add(sent, now, (obj.nickname or obj.name) if obj is not None else "me")
        self._bubble_until = now + chat.BUBBLE_S
        self.chat_sent.append(sent)
        return sent

    # -- the frame -----------------------------------------------------------

    def demo_script_keys(self, now: float):
        """The VK codes a script demo holds now (empty without one, or before scripts drive)."""
        demo = self.demo
        if demo is None or not demo.through_scripts or self.script_started is None:
            return frozenset()
        return demo.script_keys(now - self.script_started)

    def tick(self, dt: float, now: float, script_out: Any = None) -> Frame:
        world = self.session.world
        own = world.control_object
        frame = Frame()
        self.last_now = now
        self.log.observe(world.objects, now, skip_index=world.control_index)
        if self._bubble_until and now >= self._bubble_until:
            self._bubble_until = 0.0
            self.session.clear_chat()
        frame.chat_lines = self.log.visible(now)[-CHAT_PANEL_LINES:]
        if self.input.chat.active:
            frame.entry_line = self.input.chat.display()
        if now - self._scale_at >= SCALE_REFRESH_S or self.scale is None:
            self._scale_at = now
            self.scale = self._latch.update(world, exclude=world.control_index)
            if self.controller is not None:
                self.controller.set_scale(self.scale)
        frame.scale = self.scale
        self.motion.snap_distance = SNAP_HEIGHTS * self.scale.height
        if script_out is None and self.script_driving and now - self._last_out_at <= SCRIPT_GRACE_S:
            script_out = self._last_out          # a failed step: the scripts keep the view for a moment
        elif script_out is not None:
            self._last_out, self._last_out_at = script_out, now
        driving = bool(script_out is not None and script_out.drives_control and not self.session.finished)
        if driving and not self.script_driving:
            self.input.release_all()
        self.script_driving = driving
        if driving:
            return self._scripted(frame, world, now, script_out)
        if own is None or self.session.finished:
            frame.poses = self._glide(world, now, skip=-1)
            frame.box_unit = self.scale.height
            return frame
        if self.controller is None:
            is_camera = world.control_class == "Camera"
            self.controller = Controller(self.scale, own.position, yaw=0.0, own_is_camera=is_camera)
            self.controller.place(own.position, camera=is_camera)
            self.controller.obstacles = self.obstacles
            self.controller.predict = self.predicting
            self.sent = own.position
            self._control_index = world.control_index
            self.session.take_own_states()          # what came before the controller is in own.position
            if self.demo is not None and not self.demo.through_scripts:
                self.demo_started = now
        ctl = self.controller
        is_camera = world.control_class == "Camera"
        if world.control_index != self._control_index or self.sent is None:
            ctl.place(own.position, camera=is_camera)       # a new control object: start where it is
            self._seated(own.position)
            self._control_index = world.control_index
            self.session.take_own_states()
        for state in self.session.take_own_states():
            self._server_state(state, now, ctl, is_camera)
        ctl.predict = self.predicting
        if self.predicting:
            self.obstacles.refresh(world, ctl.position, self.scale.height)
        if self.demo is not None and self.demo_started is not None:
            line = self.demo.drive(self.input, now - self.demo_started)
            if line:
                self._send_chat(line, now)
        pose = ctl.update(dt, self.input, world.terrain, own_is_camera=is_camera)
        self._send_pending = self._send_pending or pose.moved
        if self._send_pending:
            if pose.position == self.sent and pose.yaw == self._sent_yaw:
                self._send_pending = False              # nothing changed since the last report
            elif now - self._sent_at >= SEND_INTERVAL_S:
                self.session.set_own_transform(pose.position, pose.yaw)
                self.sent, self._sent_yaw, self._sent_at = pose.position, pose.yaw, now
                self._reported.append((now, pose.position))
                self._send_pending = False
        frame.controlled = True
        frame.eye, frame.yaw, frame.pitch = pose.eye, pose.eye_yaw, pose.eye_pitch
        frame.avatar_visible = pose.avatar_visible
        frame.own_index = world.control_index
        frame.box_unit = self.scale.height
        frame.mode = ctl.mode
        self._server_camera_view(frame, world, own)
        frame.poses = self._glide(world, now, skip=world.control_index)
        if ctl.mode != MODE_FREE or world.control_class == "Camera":
            frame.poses[world.control_index] = (pose.position, pose.yaw)
        return frame

    @staticmethod
    def _server_camera_view(frame: Frame, world: Any, own: Any) -> None:
        """Mode 1 of the Camera ghost the server selected: draw from that camera, turned to the own object.
        Only that case is documented: mode 0 and the follow index change nothing, and a Camera that is itself
        the control object has no other object to look at. Unusable positions leave the view as it was."""
        cam = world.objects.get(world.camera_index) if world.camera_index >= 0 else None
        if (cam is None or cam.class_name != "Camera" or cam.camera_mode != CAMERA_MODE_LOOK_AT_OWN
                or world.control_class == "Camera" or cam is own):
            return
        eye, target = tuple(cam.position), tuple(own.position)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in eye + target):
            return
        dx, dy, dz = target[0] - eye[0], target[1] - eye[1], target[2] - eye[2]
        flat = math.hypot(dx, dy)
        if flat < 1e-9 and abs(dz) < 1e-9:
            return                                  # the camera is on the object: nothing to turn to
        frame.eye = eye  # type: ignore[assignment]
        frame.yaw = (math.atan2(dx, dy) if flat > 1e-9 else frame.yaw) % (2.0 * math.pi)
        frame.pitch = min(max(math.atan2(dz, flat), -PITCH_LIMIT), PITCH_LIMIT)
        frame.avatar_visible = True
        frame.mode = MODE_SERVER_LOOK

    def _scripted(self, frame: Frame, world: Any, now: float, out: Any) -> Frame:
        """Scripts drive the control object: nothing of the built-in controller runs."""
        if self.script_started is None:
            self.script_started = now
            if self.demo is not None and self.demo.through_scripts:
                self.demo_started = now
        self.input.take_cycle()                  # a camera-cycle request must not wait for the controller
        self.input.drive()                       # held look deltas are the scripts' business now
        frame.scripted = True
        frame.controlled = True
        frame.mode = MODE_SCRIPT
        frame.own_index = world.control_index
        frame.box_unit = self.scale.height if self.scale is not None else 0.0
        cam = out.camera
        if cam is not None:
            frame.script_pose = (tuple(cam.position), cam.pitch, cam.roll, cam.yaw)  # type: ignore[assignment]
            frame.eye = tuple(cam.position)  # type: ignore[assignment]
        frame.avatar_visible = world.control_class != "Camera"
        frame.poses = self._glide(world, now, skip=world.control_index)
        own_ov = out.overrides.objects.get(world.control_index)
        version = (cam.version if cam is not None else None, own_ov.version if own_ov is not None else None)
        if version != self._script_sent_version and now - self._sent_at >= SEND_INTERVAL_S:
            sent = self.session.send_script_control(out)
            if sent is not None:
                self._script_sent_version = version
                self.sent, self._sent_yaw, self._sent_at = sent[0], None, now
                self._reported.append((now, sent[0]))
        for state in self.session.take_own_states():
            if self._agrees(state, self.sent, now):
                continue
            self.sent = state                    # the server moved it: the controller resumes there
            self._seated(state)
        if self.controller is not None and self.sent is not None:
            # When scripts let go, the controller starts where the object now is (no snap back).
            self.controller.place(self.sent, camera=world.control_class == "Camera")
            if cam is not None:
                self.controller.seat_view(cam.yaw, -cam.pitch)     # the view too, or it snaps on the hand-back
        return frame

    @staticmethod
    def _reseat_tolerance(at: Vec3) -> float:
        return max(RESEAT_DISTANCE, RESEAT_RELATIVE * max(abs(c) for c in at))

    def _tolerance(self, at: Vec3) -> float:
        height = self.scale.height if self.scale is not None else 1.0
        return max(CORRECTION_HEIGHTS * height, self._reseat_tolerance(at))

    def _agrees(self, state: Vec3, predicted: Optional[Vec3], now: float) -> bool:
        """True when a server state for the own object is the prediction, or a recent report (module docstring)."""
        if predicted is not None and math.dist(state, predicted) <= self._tolerance(state):
            return True
        exact = self._reseat_tolerance(state)
        newer_at = now                          # when the report was superseded (now: it is still the newest)
        for at, pos in reversed(self._reported):
            if now - newer_at > AGREE_WINDOW_S or at < self._agreed_at:
                break
            if math.dist(state, pos) <= exact:
                self._agreed_at = at
                self.agreements += 1
                return True
            newer_at = at
        return False

    def _server_state(self, state: Vec3, now: float, ctl: Controller, is_camera: bool) -> None:
        predicted = ctl.position
        if self._agrees(state, predicted, now):
            return
        self.corrections += 1
        over = (predicted[0] - state[0], predicted[1] - state[1])
        round_trip = getattr(self.session, "round_trip", None)
        if math.hypot(*over) > ctl.refused_step_limit(round_trip):
            ctl.place(state, camera=is_camera)            # a server move (knockback, script, warp), not a wall
        else:
            ctl.correct(state)
            if ctl.refuse(over, round_trip) and self.collision == "auto":
                self.predicting = ctl.predict = True    # the server stops us at walls: predict them from now on
        self._seated(state)

    def _seated(self, position: Vec3) -> None:
        """The server put the own object at ``position``: that is what it holds, nothing is pending."""
        self.sent = position
        self._send_pending = False
        self._reported.clear()
        self._agreed_at = -1e9

    def _glide(self, world: Any, now: float, skip: int) -> Dict[int, Tuple[Vec3, float]]:
        out: Dict[int, Tuple[Vec3, float]] = {}
        live = []
        for index, obj in world.objects.items():
            if obj.class_name != "GameObject" or index == skip:
                continue
            live.append(index)
            out[index] = self.motion.position(index, obj.motion_target(), obj.angle, now, obj.jumps)
        self.motion.prune(live)
        return out

    @property
    def demo_done(self) -> bool:
        """True once a scripted demo has run its time (False without a demo or before the control object; a
        script demo starts when scripts first drive the control object)."""
        return (self.demo is not None and self.demo_started is not None and self.last_now is not None
                and self.demo.finished(self.last_now - self.demo_started))
