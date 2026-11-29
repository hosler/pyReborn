"""One frame of play, no GL: input and demo in, own movement and chat out, drawn poses for the renderer.

:class:`Play` owns the controller, the input state, the chat scrollback and the glide of other objects. The
window loop and the offscreen loop both call :meth:`Play.tick` once per frame and hand the returned
:class:`Frame` to the renderer, so the two paths cannot drift apart.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import chat
from .controls import Controller, InputState, MODE_FREE, Scale, ScaleLatch
from .demo import DemoScript
from .motion import MotionTracker

Vec3 = Tuple[float, float, float]

SCALE_REFRESH_S = 1.0
RESEAT_DISTANCE = 1e-3        # a world position this far from the one we reported was set by the server
RESEAT_RELATIVE = 1e-6        # ... or this share of its largest coordinate (float32 round trip at large coordinates)
SEND_INTERVAL_S = 0.032       # the link's own minimum spacing of data packets (link3d MIN_DATA_INTERVAL_S)
SNAP_HEIGHTS = 16.0           # a glide longer than this many character heights is a teleport
CHAT_PANEL_LINES = 6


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


class Play:
    def __init__(self, session: Any, demo: Optional[DemoScript] = None) -> None:
        self.session = session
        self.demo = demo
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

    def tick(self, dt: float, now: float) -> Frame:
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
        if own is None or self.session.finished:
            frame.poses = self._glide(world, now, skip=-1)
            frame.box_unit = self.scale.height
            return frame
        if self.controller is None:
            is_camera = world.control_class == "Camera"
            self.controller = Controller(self.scale, own.position, yaw=0.0, own_is_camera=is_camera)
            self.controller.place(own.position, camera=is_camera)
            self.sent = own.position
            if self.demo is not None:
                self.demo_started = now
        ctl = self.controller
        is_camera = world.control_class == "Camera"
        if self.sent is None or math.dist(own.position, self.sent) > self._reseat_tolerance(self.sent):
            ctl.place(own.position, camera=is_camera)       # the server moved us: take its position
            self.sent = own.position
            self._send_pending = False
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
                self._send_pending = False
        frame.controlled = True
        frame.eye, frame.yaw, frame.pitch = pose.eye, pose.eye_yaw, pose.eye_pitch
        frame.avatar_visible = pose.avatar_visible
        frame.own_index = world.control_index
        frame.box_unit = self.scale.height
        frame.mode = ctl.mode
        frame.poses = self._glide(world, now, skip=world.control_index)
        if ctl.mode != MODE_FREE or world.control_class == "Camera":
            frame.poses[world.control_index] = (pose.position, pose.yaw)
        return frame

    @staticmethod
    def _reseat_tolerance(at: Vec3) -> float:
        return max(RESEAT_DISTANCE, RESEAT_RELATIVE * max(abs(c) for c in at))

    def _glide(self, world: Any, now: float, skip: int) -> Dict[int, Tuple[Vec3, float]]:
        out: Dict[int, Tuple[Vec3, float]] = {}
        live = []
        for index, obj in world.objects.items():
            if obj.class_name != "GameObject" or index == skip:
                continue
            live.append(index)
            out[index] = self.motion.position(index, obj.position, obj.angle, now)
        self.motion.prune(live)
        return out

    @property
    def demo_done(self) -> bool:
        """True once a scripted demo has run its time (False without a demo or before the control object)."""
        return (self.demo is not None and self.demo_started is not None and self.last_now is not None
                and self.demo.finished(self.last_now - self.demo_started))
