"""Runs the scripts a 3D server sends, against the 3D world. Pure Python, no graphics imports.

Integration surface (the frame loop's only contact with this package)
-------------------------------------------------------------------------

::

    rt = ScriptRuntime3D(session)            # after Session3D.open(); before the first step()
    rt.on_text_message(msg)                  # every TextChannelMessage (or its TextMessage), BEFORE
                                             # world.apply trims it (Session3D.step's event loop)
    out = rt.step(now, dt, snapshot)         # once per frame; snapshot: input3d.InputSnapshot
    rt.close()                               # detach from session.client

``step`` returns a :class:`StepOutput` (plain data):

* ``camera``: the :class:`~.scene_overrides.CameraPose` scripts committed with
  ``updatePosition()``, or None. ``camera.mode`` is the script's ``cameramode`` (``"free"``).
  ``camera.axis_angle()`` is the engine-sense rotation for ``Link3D.set_camera_transform``.
* ``overrides``: the shared :class:`~.scene_overrides.SceneOverrides` (per ghost index:
  position, euler rotation, scale, shape, visibility, movetype, shadow, stored shader sources and
  free properties; ``sky`` and ``sun`` value tables). ``overrides.version`` changes on any change;
  each entry carries its own ``version``.
* ``uplink``: the :class:`~.host3d.UplinkLine` records scripts produced this step (``sendtext``
  etc.). With a TCP session up they were already sent over TCP (``delivered``); without one (a
  UDP-only session) nothing sent them and the frame loop may drop them.
* Text channel: ``addweapon``/``weaponscript`` load weapons; ``set``/``unset`` and the ``s`` lines of
  ``events`` change server flags (the scopes the TCP flag packets feed, :meth:`ScriptRuntime3D.receive_flag`);
  a ``t`` line runs ``onActionClientSide`` on the weapon it names (a loaded one, at most
  :data:`TEXT_TRIGGERS_PER_SECOND` a second). A flag or trigger that arrives over both the TCP session
  and the text channel within :data:`DUPLICATE_WINDOW_S` is delivered once (:class:`RecentCopies`).
* ``drives_control``: scripts are driving the control object (a ``free`` camera pose was committed
  for a Camera control object, or a script wrote the control object's position/rotation): the
  built-in controller should stand down and send the scripts' pose instead.
* ``ran_pass``: a script pass ran during this step.

Timing: a regular script pass runs once per ``step`` that has frame time (``dt`` > 0), so script
timers fire at the rate the scripts ask for, up to once per rendered frame. A pass advances every
GS2 and GS1 timer by the frame's real seconds (capped at :data:`MAX_FRAME_DT`), under the engine's
existing rules (``setTimer`` values as written, a timer fires once its remaining time drops below
0.0001): a ``setTimer(0.016)`` fires every frame at 60 fps, a ``setTimer(0.05)`` every third one.
``timevar2`` is the clock's wall time, so a script that measures its own elapsed time (the hosted
``-G3D/Player`` steps a fixed 0.05 s and interpolates its pose by the time since the last step)
sees real time at any frame rate. There used to be a cap of 15 passes a second, after how often a
real 5.12 fires a timer (7-15 Hz, scratchpad/3d-client/hosted-server-scripts.md section 3.2); that
script re-arms 0.016 s and expects every frame, and under the cap its character and chase camera
moved only 15 times a second at 60 fps. The per-frame budget below is unchanged: a pass is still
at most :data:`PASS_SECONDS` of script time plus one grace, whatever the frame rate.

Bounds (scripts-gui-design.md section 2, "Security"): the VM caps every event at 500k operations
and 50 errors; here a script is at most :data:`MAX_SCRIPT_BYTES`, at most :data:`MAX_WEAPONS`
weapons load, every outbound call goes through one metered client (host3d, with the table of what
a 3D script may send over TCP at all), weapon requests are capped (:data:`MAX_WEAPON_REQUESTS`),
every scene write is validated and the writes per step are capped (scene_overrides), and
text-channel names are cleaned. Script-local files (savevars, savelines, savestring and their
loads) are scoped to the session's host and port.

Frame-time ceiling (:class:`PassScheduler`): one shared ``ExecutionBudget`` per frame
(:data:`PASS_OPS` instructions and :data:`PASS_SECONDS` of script running time, the summed
``monotonic`` time of its slices) covers every VM that runs in the frame: network events between
two steps, a weapon loading, then the pass. A cross-VM call runs on the caller's budget. Each
event (and each coroutine resume) gets a slice of it (:data:`SLICE_OPS`, :data:`SLICE_SECONDS`,
less when less is left) and starts only while a whole slice of instructions and a quarter slice
of time are left; the rest wait, in arrival order, for a later pass (round robin: deferred events
run first, and the order coroutines resume in rotates every pass).

Slices preempt: an event that uses up its slice is suspended where it stands and goes on later
(the VM yields ``Preempted``; to the engine it is a zero-length sleep, so the weapon's other
events queue behind it as they do behind a sleep). Nothing is cut short, so a legitimate event
longer than a slice (the hosted server's player script runs up to ~28k instructions, ~40 ms
here) still completes, spread over frames: on a frame without a regular pass, a continuation pass
resumes preempted events and runs deferred ones within the frame's budget, advancing no timer
(``StepOutput.continued``). Only a synchronous cross-VM call, which cannot be suspended, is
ended, :data:`GRACE_OPS`/:data:`GRACE_SECONDS` past its slice. So a frame's script cost is at
most :data:`PASS_SECONDS` plus one grace.

An event that stays preempted for :data:`LONG_EVENT_SLICES` slices or runs
:data:`LONG_EVENT_OPS` instructions, or a call ended after its grace, is a strike: the weapon is
throttled (it waits ``2**strikes`` regular passes) and counted; after :data:`SUSPEND_STRIKES`
strikes it is suspended (its timers, coroutines and events dropped) with one log line. An event
that ran within one slice takes one strike back.
``scheduler.stats`` counts it all; ``last_pass_ms``/``max_pass_ms`` time the passes.

The budget is :data:`PASS_SECONDS` a frame on average: a frame that used less saves the rest (up to
:data:`BANK_MAX_SECONDS`) and a later frame may spend it, so a long step every few frames is not cut
in the frame it starts. An event a pass's timers suspended at the end of its slice goes on within the
same pass while the frame has room (:data:`MAX_CONTINUATIONS_PER_PASS`); left for the next frame, the
hosted player script's pose write came a frame late every third frame and the avatar moved in two
frames of three.
"""
from __future__ import annotations

import hashlib
import logging
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Set, Tuple

from reborn_protocol.gs2 import ExecutionBudget, Preempted, active_budget
from reborn_protocol.link3d import textproto

from pyreborn.clock import Clock
from pyreborn.gs1_client import ClientGS1
from pyreborn.gs2_client.helpers import _csv_flatten
from pyreborn.gs2_client.runtime import ClientGS2

from .. import sanitize
from .host3d import Host3D, MeteredClient, UplinkLine, UplinkMeter
from .input3d import InputSnapshot, ScriptInput
from .proxies import ScriptScene
from .scene_overrides import CameraPose, SceneOverrides

logger = logging.getLogger(__name__)

#: The script time the first pass advances (a step before any frame time has passed still runs one).
SCRIPT_STEP = 1.0 / 15.0
#: A frame longer than this counts as this long (a stall must not burst passes or timers).
MAX_FRAME_DT = 0.25
#: Bytes of one script's bytecode, and weapons loaded at once.
MAX_SCRIPT_BYTES = 256 * 1024
MAX_WEAPONS = 64
#: Text-channel weapon names (``addweapon``/``weaponscript`` s3).
WEAPON_NAME_MAX = sanitize.NAME_MAX
#: Weapon names a session asks the server for at most (pending, answered and refused together).
MAX_WEAPON_REQUESTS = 128

#: The shared budget of one script pass (and of the events between two steps).
PASS_OPS = 500_000
PASS_SECONDS = 0.006
#: Script time a frame may borrow from earlier frames that used less than PASS_SECONDS: the per-frame
#: budget is PASS_SECONDS on average, and a frame that needs more (the hosted player script's ground
#: sampling, every third frame) takes up to this much beyond it out of the saved time. Without it such
#: a frame is cut, its event goes on in the next frame, and the avatar moves in fewer frames than
#: there are.
BANK_MAX_SECONDS = 0.006
#: One event's (or one coroutine resume's) slice of it.
SLICE_OPS = 200_000
SLICE_SECONDS = 0.002
#: How far a synchronous frame (a cross-VM call, which cannot be suspended) may run past its
#: slice before it is ended.
GRACE_OPS = 50_000
GRACE_SECONDS = 0.002
#: Instructions between two clock reads of a slice (see PassScheduler.slice). About 0.2-0.4 ms of
#: script time, so a slice ends at most that much past its deadline.
CHECK_EVERY_OPS = 512
#: The interval is that long only for a script whose instructions are cheap. A builtin or string operation
#: that costs time in proportion to its operands (replace, tokenize on a 20 KB string) is one instruction, so
#: 512 of them can run between two clock reads. The scheduler therefore measures each script's instructions
#: per second over its last slices and reads the clock about every CHECK_TARGET_S of script time, at
#: least every CHECK_MIN_OPS instructions, using the slowest of the last RATE_HISTORY slices that ran at
#: least RATE_MIN_OPS instructions.
CHECK_TARGET_S = 0.00025
CHECK_MIN_OPS = 16
RATE_HISTORY = 4
RATE_MIN_OPS = 200
RATE_KEYS_MAX = 256
#: Used-up slices, or instructions, of one event that count as a strike (an event that long is
#: looping; the hosted server's longest event is ~28k instructions, ~16 slices here).
LONG_EVENT_SLICES = 40
LONG_EVENT_OPS = 100_000
#: Strikes after which a weapon is suspended; the longest throttle, in passes.
SUSPEND_STRIKES = 6
THROTTLE_MAX_PASSES = 32
#: Times a pass goes back to events its own timers suspended, while the frame has room.
MAX_CONTINUATIONS_PER_PASS = 16
#: Events waiting for a later pass, at most.
DEFERRED_MAX = 256

#: Server flags and trigger lines from the text channel (``set``/``unset``/``events``).
#: A flag name or value over these is refused, not cut; distinct flag names this channel may hold
#: at once; lines read from one message; triggers a second (token bucket, burst = the rate).
TEXT_FLAG_NAME_MAX = sanitize.NAME_MAX
TEXT_FLAG_VALUE_MAX = 512
TEXT_FLAGS_MAX = 256
TEXT_LINES_PER_MESSAGE = 64
TEXT_TRIGGERS_PER_SECOND = 20.0
#: Flag lines (set and unset alike) are rate limited the same way: a burst that holds the login-time dump of
#: every flag (twice the name cap), then this many a second.
TEXT_FLAG_BURST = 2 * TEXT_FLAGS_MAX
TEXT_FLAGS_PER_SECOND = 100.0
#: The same flag or trigger arriving over both the TCP session and the text channel within this long
#: is one event (see :class:`RecentCopies`).
DUPLICATE_WINDOW_S = 0.5
RECENT_COPIES_MAX = 64
VIA_TCP, VIA_TEXT = "tcp", "text"


@dataclass
class SchedulerStats:
    slices: int = 0
    exhausted: int = 0          # slices a script used up (the event was preempted or ended)
    preempted: int = 0          # slices that ended with the event suspended to a later pass
    ended: int = 0              # synchronous calls ended after their grace
    strikes: int = 0
    deferred: int = 0           # events and resumes moved to a later pass (no room this pass)
    throttled: int = 0          # events and resumes held back because their script is throttled
    dropped: int = 0            # events of a suspended script, or past DEFERRED_MAX
    suspended: int = 0


class PassScheduler:
    """The per-pass execution budget, its slices, throttling and suspension (module docstring)."""

    def __init__(self, clock: Callable[[], float], *, pass_ops: int = PASS_OPS,
                 pass_seconds: float = PASS_SECONDS, slice_ops: int = SLICE_OPS,
                 slice_seconds: float = SLICE_SECONDS, bank_seconds: float = BANK_MAX_SECONDS) -> None:
        self.clock = clock
        self.pass_ops = pass_ops
        self.pass_seconds = pass_seconds
        self.slice_ops = slice_ops
        self.slice_seconds = slice_seconds
        self.bank_seconds = bank_seconds
        self.bank = 0.0                         # saved script time, at most bank_seconds
        self.stats = SchedulerStats()
        self.pass_no = 0
        self._frame: Optional[ExecutionBudget] = None
        self._spent = 0.0                       # seconds the frame's slices have run
        self.strikes: Dict[Any, int] = {}
        self._event_slices: Dict[Any, int] = {}
        self._event_ops: Dict[Any, int] = {}
        self._resume_at: Dict[Any, int] = {}
        self._rates: Dict[Any, Deque[float]] = {}   # per script: instructions a second of its recent slices
        self.suspended: Set[Any] = set()
        self.deferred: Deque[Tuple[Any, str, tuple]] = deque()
        self.on_suspend: Optional[Callable[[Any], None]] = None

    # -- budgets ---------------------------------------------------------------------------------
    def begin_pass(self, regular: bool = True) -> ExecutionBudget:
        """A pass starts on what is left of the frame's budget. Only a regular pass (one that
        advances the script clock) counts for throttling."""
        if regular:
            self.pass_no += 1
        return self.current()

    def end_pass(self) -> None:
        return None

    def begin_step(self) -> None:
        """A new frame: everything scripts do until the next step (network events, then the
        pass) shares one fresh budget."""
        self.bank = max(0.0, min(self.bank_seconds, self.bank + self.pass_seconds - self._spent))
        self._frame = None
        self._spent = 0.0

    def seconds_left(self) -> float:
        """Script time left of this frame: its budget plus the saved time, less what ran."""
        return self.pass_seconds + self.bank - self._spent

    def current(self) -> ExecutionBudget:
        if self._frame is None:
            # No wall deadline on the frame itself: its seconds are the sum of its slices' running
            # time (_spent), so time the frame loop spends elsewhere is not charged to scripts.
            self._frame = ExecutionBudget(self.pass_ops, None, self.clock, preempt=True,
                                          grace_ops=GRACE_OPS, grace_seconds=GRACE_SECONDS)
        return self._frame

    def has_room(self) -> bool:
        return self.room(self.current())

    def room(self, budget: ExecutionBudget) -> bool:
        """A whole slice of instructions is left of ``budget``, and a quarter slice of the frame's
        script time (slices preempt, so a short last slice loses nothing)."""
        if budget.expired() or budget.ops_left < self.slice_ops:
            return False
        return self.seconds_left() >= self.slice_seconds / 4.0

    # -- admission -------------------------------------------------------------------------------
    def throttled(self, key: Any) -> bool:
        return self._resume_at.get(key, 0) > self.pass_no

    @contextmanager
    def slice(self, key: Any) -> Iterator[ExecutionBudget]:
        """Run one event or resume of ``key`` on a slice of the current budget."""
        seconds = max(0.0, min(self.slice_seconds, self.seconds_left()))
        child = ExecutionBudget(self.slice_ops, seconds, self.clock, parent=self.current(),
                                preempt=True, grace_ops=GRACE_OPS, grace_seconds=GRACE_SECONDS)
        # A budget with a deadline hands out as many uncounted instructions as it has until its
        # next clock read (ExecutionBudget.quota), 64 by default: the VM's fused switch and
        # pure-prefix steps then fall back to one instruction at a time and every 64th
        # instruction re-bills the chain. Reading the clock every CHECK_EVERY_OPS keeps those
        # fast paths on (about twice the speed on the hosted player script).
        every = self.check_interval(key)
        child.CHECK_EVERY = every
        child._until_check = every
        self.stats.slices += 1
        started = self.clock()
        try:
            with child.active():
                yield child
        finally:
            elapsed = max(0.0, self.clock() - started)
            self._spent += elapsed
        self._note_rate(key, child.used + child.overrun, elapsed)
        self._account(key, child)

    def check_interval(self, key: Any) -> int:
        """Instructions between two clock reads for the next slice of ``key`` (see CHECK_EVERY_OPS)."""
        rates = self._rates.get(key)
        if not rates:
            return CHECK_EVERY_OPS
        return max(CHECK_MIN_OPS, min(CHECK_EVERY_OPS, int(min(rates) * CHECK_TARGET_S)))

    def _note_rate(self, key: Any, ops: int, elapsed: float) -> None:
        if ops < RATE_MIN_OPS or elapsed <= 0.0:
            return
        rates = self._rates.get(key)
        if rates is None:
            if len(self._rates) >= RATE_KEYS_MAX:
                self._rates.clear()
            rates = self._rates[key] = deque(maxlen=RATE_HISTORY)
        rates.append(ops / elapsed)

    def _account(self, key: Any, child: ExecutionBudget) -> None:
        # A slice starts only with a whole slice left of the frame (room()), so a used-up slice
        # is the script's own doing.
        ops = self._event_ops.get(key, 0) + child.used + child.overrun
        slices = self._event_slices.get(key, 0) + (1 if child.exhausted else 0)
        if child.exhausted:
            self.stats.exhausted += 1
            if child.hard_exhausted:
                self.stats.ended += 1
            else:
                self.stats.preempted += 1
        strike = child.hard_exhausted or slices >= LONG_EVENT_SLICES or ops >= LONG_EVENT_OPS
        long_event = key in self._event_ops     # this event already ran over a slice before
        if not child.exhausted:
            self._event_ops.pop(key, None)
            self._event_slices.pop(key, None)
        elif strike:
            self._event_ops[key] = 0            # counting starts again; the event stays "long"
            self._event_slices[key] = 0
        else:
            self._event_ops[key] = ops
            self._event_slices[key] = slices
        if not strike:
            # Only an event that ran within one slice takes a strike back.
            if not child.exhausted and not long_event and self.strikes.get(key):
                self.strikes[key] -= 1
            return
        self.stats.strikes += 1
        strikes = self.strikes.get(key, 0) + 1
        self.strikes[key] = strikes
        if strikes >= SUSPEND_STRIKES:
            self.suspend(key)
            return
        self._resume_at[key] = self.pass_no + min(THROTTLE_MAX_PASSES, 2 ** strikes)

    def suspend(self, key: Any) -> None:
        if key in self.suspended:
            return
        self.suspended.add(key)
        self.stats.suspended += 1
        logger.warning("3D script %s suspended: it used up its execution slice %d times",
                       key, self.strikes.get(key, 0))
        if self.on_suspend is not None:
            self.on_suspend(key)

    def defer(self, key: Any, event: str, args: tuple, throttled: bool) -> None:
        if throttled:
            self.stats.throttled += 1
        else:
            self.stats.deferred += 1
        if not args and any(k == key and e == event and not a for k, e, a in self.deferred):
            return                                  # one waiting copy of an argument-less event
        if len(self.deferred) >= DEFERRED_MAX:
            self.stats.dropped += 1
            return
        self.deferred.append((key, event, args))


class RecentCopies:
    """Drops the second copy of one event that arrived over the other path.

    A server may send a flag or a trigger on both the TCP session and the text channel. The first
    arrival is delivered and remembered with its path and time; an identical one from the OTHER
    path within ``window`` seconds is the second copy and is dropped (and the memory cleared, so
    two events in quick succession pair up one for one). An identical event from the SAME path is
    always delivered: a server that sends one twice means it. A genuine pair of identical events
    sent on different paths within the window is merged; that is the price of the rule. At most
    ``cap`` entries are kept."""

    def __init__(self, clock: Callable[[], float], window: float = DUPLICATE_WINDOW_S,
                 cap: int = RECENT_COPIES_MAX) -> None:
        self.clock = clock
        self.window = window
        self.cap = cap
        self._seen: Dict[tuple, Tuple[str, float]] = {}
        self.dropped = 0

    def duplicate(self, key: tuple, via: str) -> bool:
        now = self.clock()
        seen = self._seen
        entry = seen.get(key)
        if entry is not None and entry[0] != via and now - entry[1] <= self.window:
            del seen[key]
            self.dropped += 1
            return True
        seen.pop(key, None)
        seen[key] = (via, now)
        if len(seen) > self.cap:
            for old in [k for k, (_v, at) in seen.items() if now - at > self.window]:
                del seen[old]
            while len(seen) > self.cap:
                del seen[next(iter(seen))]
        return False


@dataclass
class StepOutput:
    camera: Optional[CameraPose]
    overrides: SceneOverrides
    uplink: List[UplinkLine] = field(default_factory=list)
    drives_control: bool = False
    ran_pass: bool = False
    #: A continuation pass ran: preempted events and deferred ones went on, the clock stood still.
    continued: bool = False


class ClientGS2For3D(ClientGS2):
    """``ClientGS2`` with the 3D differences that live on the runtime, not the host:

    * bytecode is size-capped, the weapon count is capped, and a weapon whose bytes equal the
      copy already loaded under the same name is not loaded again (the TCP copy and the
      text-channel copy of the same script arrive in either order);
    * ``fetch_weapon`` only asks: it never pumps the TCP connection waiting for the answer
      (the answer loads through the ordinary bytecode path);
    * no 2D position sync: a 3D session has no 2D player position to announce.
    """

    def __init__(self, client: Any, gs1: Any, store_scope: str = "") -> None:
        super().__init__(client, gs1)
        self._loaded_digest: Dict[tuple, bytes] = {}
        self.refused_scripts = 0
        self.duplicate_scripts = 0
        #: Set by the runtime; None runs every event unmetered (the 2D behaviour).
        self.scheduler: Optional[PassScheduler] = None
        #: The script-local file scope (``3d:<host>:<port>``), whatever the TCP side is.
        self.store_scope = store_scope
        self.weapon_requests_capped = 0
        #: Set by the runtime: drops a TCP trigger the text channel already delivered, and the
        #: other way round.
        self.recent: Optional[RecentCopies] = None

    # -- triggers: one copy of a trigger that came over both paths --------------------------------
    def handle_triggeraction(self, action_csv: str):
        """The TCP entry (``PLO_TRIGGERACTION``)."""
        if self.recent is not None and self.recent.duplicate(("trigger", action_csv), VIA_TCP):
            return None
        return super().handle_triggeraction(action_csv)

    def handle_text_trigger(self, action_csv: str) -> bool:
        """A trigger line of the text channel, in the TCP action's CSV form; False when it is the
        second copy of one the TCP session delivered."""
        if self.recent is not None and self.recent.duplicate(("trigger", action_csv), VIA_TEXT):
            return False
        super().handle_triggeraction(action_csv)
        return True

    # -- the pass budget -------------------------------------------------------------------------
    def _run_handler(self, vm, event: str, *args) -> bool:
        sched = self.scheduler
        if sched is None or active_budget() is not None:
            # Unmetered, or called from inside a running event: it runs on the caller's slice.
            return super()._run_handler(vm, event, *args)
        key = self._timeout_key(vm)
        if key in sched.suspended:
            sched.stats.dropped += 1
            return False
        throttled = sched.throttled(key)
        if throttled or not sched.room(sched.current()):
            sched.defer(key, event, tuple(args), throttled)
            return False
        with sched.slice(key):
            return super()._run_handler(vm, event, *args)

    def run_deferred(self) -> None:
        """Run events that waited for this pass, oldest first, while a slice is left."""
        sched = self.scheduler
        if sched is None or not sched.deferred:
            return
        waiting = list(sched.deferred)
        sched.deferred.clear()
        for position, (key, event, args) in enumerate(waiting):
            if not sched.room(sched.current()):
                sched.deferred.extend(waiting[position:])
                return
            if key in sched.suspended:
                continue
            if sched.throttled(key):
                sched.deferred.append((key, event, args))
                continue
            kind, name = key if isinstance(key, tuple) and len(key) == 2 else (None, None)
            vm = self.vms.get(kind, {}).get(name) if kind is not None else None
            if vm is not None:
                self._run(vm, event, *args)

    def _process_coroutines(self, dt: float) -> None:
        if self.scheduler is not None:
            if len(self._coros) > 1:            # round robin: who resumes first changes per pass
                self._coros.append(self._coros.pop(0))
            for coro in self._coros:
                if not coro.get("metered3d"):
                    coro["gen"] = self._metered_resume(coro["gen"], coro["key"])
                    coro["metered3d"] = True
        super()._process_coroutines(dt)

    def _metered_resume(self, gen: Any, key: Any):
        """A coroutine whose every resume runs on a slice; with no room it waits a pass."""
        sched = self.scheduler
        try:
            while True:
                if sched is not None and active_budget() is None:
                    if key in sched.suspended:
                        return None
                    throttled = sched.throttled(key)
                    if throttled:
                        sched.stats.throttled += 1
                        yield 0.0                       # the next regular pass looks again
                        continue
                    if not sched.room(sched.current()):
                        sched.stats.deferred += 1
                        yield Preempted()               # waiting for room: a continuation may run it
                        continue
                    while True:
                        with sched.slice(key):
                            try:
                                delay = next(gen)
                            except StopIteration as done:
                                return done.value
                        # Preempted with room left this frame: go on at once (the list of
                        # coroutines is rotated every pass, so the first one cannot keep it).
                        if (not isinstance(delay, Preempted) or key in sched.suspended
                                or sched.throttled(key) or not sched.room(sched.current())):
                            break
                else:
                    try:
                        delay = next(gen)
                    except StopIteration as done:
                        return done.value
                yield delay
        finally:
            gen.close()

    def suspend_scripts(self, key: Any) -> None:
        """Drop a suspended script's timer, scheduled events and coroutines."""
        self._timeouts.pop(key, None)
        self._scheduled = [item for item in self._scheduled if item.get("key") != key]
        for coro in self._coros:
            if coro.get("key") == key:
                coro["cancelled"] = True

    # -- script-local files: scoped to the 3D session ----------------------------------------------
    def _scoped(self, method: Callable[..., Any], *args: Any) -> Any:
        real = self.client
        self.client = _StoreScope(self.store_scope)
        try:
            return method(*args)
        finally:
            self.client = real

    def save_lines(self, filename: str, lines: list, append: bool = False) -> bool:
        return self._scoped(super().save_lines, filename, lines, append)

    def save_text(self, filename: str, text: str, mode: int = 0) -> bool:
        return self._scoped(super().save_text, filename, text, mode)

    def load_lines(self, filename: str) -> List[str]:
        return self._scoped(super().load_lines, filename)

    def _on_bytecode(self, kind: str, key, blob: bytes):
        if self._admit(kind, key, blob):
            super()._on_bytecode(kind, key, blob)

    def _admit(self, kind: str, key, blob: Any) -> bool:
        if not isinstance(blob, (bytes, bytearray)) or len(blob) > MAX_SCRIPT_BYTES:
            self.refused_scripts += 1
            return False
        norm = key.lower() if isinstance(key, str) else key
        digest = hashlib.sha256(bytes(blob)).digest()
        if self._loaded_digest.get((kind, norm)) == digest or any(
                k == kind and (n.lower() if isinstance(n, str) else n) == norm
                and hashlib.sha256(bytes(b)).digest() == digest
                for k, n, b in self._pending_bytecode):
            self.duplicate_scripts += 1
            return False
        if kind == "weapon" and norm not in self.vms["weapon"] and len(self.vms["weapon"]) >= MAX_WEAPONS:
            self.refused_scripts += 1
            return False
        return True

    def load_bytecode(self, kind: str, key, blob: bytes):
        # attach() queues the bytecode that arrived before it without _on_bytecode, so the
        # same admission runs here too (the queue entry was already popped).
        if not self._admit(kind, key, blob):
            return None
        vm = super().load_bytecode(kind, key, blob)
        if vm is not None:
            norm = key.lower() if isinstance(key, str) else key
            self._loaded_digest[(kind, norm)] = hashlib.sha256(bytes(blob)).digest()
        return vm

    def fetch_weapon(self, wname: str, timeout: float = 3.0):
        client = self.client
        norm = wname.lower()
        if client is None or norm in self._findweapon_missing:
            return None                                 # pending, answered or refused: once only
        if len(self._findweapon_missing) >= MAX_WEAPON_REQUESTS:
            self.weapon_requests_capped += 1
            return None
        self._findweapon_missing.add(norm)              # recorded whether the bucket lets it out
        try:
            client.request_weapon_bytecode(wname)       # the MeteredClient's shared bucket
        except Exception:                               # a dropped socket is not the script's problem
            logger.debug("weapon request for %r failed", wname, exc_info=True)
        return None

    def _sync_script_position(self):
        return None


class _StoreScope:
    """What the 2D save/load code reads to name its cache directory."""

    def __init__(self, scope: str) -> None:
        self.server_name = scope
        self.host = scope


class ScriptRuntime3D:
    """See the module docstring for the surface."""

    def __init__(self, session: Any, *, clock: Optional[Clock] = None,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.session = session
        real_client = getattr(session, "client", None)
        self.overrides = SceneOverrides()
        self.input = ScriptInput()
        self.scene = ScriptScene(lambda: getattr(self.session, "world", None), self.overrides)
        self._monotonic = monotonic
        self.meter = UplinkMeter(monotonic)
        self.scheduler = PassScheduler(monotonic)
        # The engines get the TCP client behind the metered proxy (host3d's table), never itself.
        client = MeteredClient(real_client, self.meter) if real_client is not None else None
        self.client = client
        scope = "3d:%s:%s" % (sanitize.clean_text(getattr(session, "host", "") or "", 255),
                              getattr(session, "port", 0) or 0)
        # The same pair the 2D client builds (pygame_game.py), on the session's client.
        self.gs1 = ClientGS1(client)
        self.gs2 = ClientGS2For3D(client, self.gs1, store_scope=scope)
        self.gs2.scheduler = self.scheduler
        self.recent = RecentCopies(monotonic)
        self.gs2.recent = self.recent
        self.scheduler.on_suspend = self.gs2.suspend_scripts
        self._watched_world: Any = None
        self._world_remover: Optional[Callable[[], None]] = None
        self.last_pass_ms = 0.0
        self.max_pass_ms = 0.0
        self._watch_world()
        if client is None:
            # No TCP side: both engines share one clock (timevar2, timers).
            own = clock or Clock()
            self.gs1.__dict__["_own_clock"] = own
            self.gs2.__dict__["_own_clock"] = own
        elif clock is not None:
            raise ValueError("a session with a client uses the client's clock")
        # The 3D host goes in before any VM exists: VMs bind their host at load.
        self.host = Host3D(self.gs2, self.scene, self.input, self.meter)
        self.gs2.host = self.host
        self.gs2.attach()           # TCP weapons already delivered (and later ones) load now
        self._accumulator = SCRIPT_STEP   # the first step runs a pass
        self._addweapon_names: List[str] = []
        self.passes = 0
        self.continuations = 0
        self.text_weapons = 0
        # Server flags and triggers from the text channel (see on_text_message).
        self._text_flags: Set[str] = set()
        self._trigger_tokens = TEXT_TRIGGERS_PER_SECOND
        self._trigger_refill_at = monotonic()
        self._flag_tokens = float(TEXT_FLAG_BURST)
        self._flag_refill_at = monotonic()
        self.text_flags_set = 0
        self.text_flags_unset = 0
        self.text_flags_refused = 0
        self.text_triggers = 0
        self.text_triggers_refused = 0      # rate-limited, no such weapon loaded, or not a weapon trigger
        self.text_lines_refused = 0         # lines the codec refused, and lines past the per-message cap

    @property
    def clock(self) -> Clock:
        return self.gs2.clock

    def _watch_world(self) -> None:
        """Follow the session's world: its create/delete notifications drop proxies and overrides."""
        world = getattr(self.session, "world", None)
        if world is self._watched_world:
            return
        if self._world_remover is not None:
            self._world_remover()
            self._world_remover = None
        self._watched_world = world
        add = getattr(world, "add_listener", None)
        if add is not None:
            scene = self.scene
            self._world_remover = add(lambda change: scene.note_world_change(change.kind, change.key))

    # -- inbound ------------------------------------------------------------------------------
    def on_text_message(self, msg: Any) -> None:
        """A text-channel message (``TextChannelMessage`` or ``TextMessage``), untrimmed.

        ``addweapon`` notes the name; ``weaponscript`` loads the bytecode through the same entry
        TCP weapons use, deduplicated by name and content; ``set``/``unset`` change one server
        flag and ``events`` carries flag lines (``s``) and trigger lines (``t``), see
        :meth:`receive_flag` and :meth:`_text_trigger`. Other kinds are not handled here."""
        message = getattr(msg, "message", msg)
        kind = sanitize.clean_text(getattr(message, "s2", ""), sanitize.NAME_MAX).lower()
        if kind in (textproto.S2_SET, textproto.S2_UNSET, textproto.S2_EVENTS):
            self._on_text_events(msg, kind)
            return
        name = sanitize.clean_text(getattr(message, "s3", ""), WEAPON_NAME_MAX).strip()
        if not name or kind not in ("addweapon", "weaponscript"):
            return
        if kind == "addweapon":
            if name not in self._addweapon_names and len(self._addweapon_names) < MAX_WEAPONS:
                self._addweapon_names.append(name)
            return
        data = getattr(message, "data", b"")
        if not isinstance(data, (bytes, bytearray)) or not data:
            return
        before = len(self.gs2.vms["weapon"])
        self.gs2._on_bytecode("weapon", name, bytes(data))
        if len(self.gs2.vms["weapon"]) > before:
            self.text_weapons += 1

    # -- server flags and triggers ----------------------------------------------------------------
    def receive_flag(self, name: str, value: str, via: str = VIA_TCP) -> bool:
        """One server flag, into the scope the TCP flag packets feed (``ClientGS1.recv_flag``: the
        ``client.``/``clientr.`` prefix to the account scope, anything else to the server scope).
        False when it was the second copy of one that came over the other path."""
        if self.recent.duplicate(("flag", name, value), via):
            return False
        self.gs1.recv_flag(name, value)
        return True

    def receive_flag_del(self, name: str) -> None:
        """A server flag deleted (the TCP packet, or an ``unset`` of the text channel): its name's slot in the
        text channel's bounded name set is released, whichever path set it."""
        self._text_flags.discard(name)
        self.gs1.recv_flag_del(name)

    def _on_text_events(self, msg: Any, kind: str) -> None:
        parsed = textproto.parse_server_message(msg)
        if isinstance(parsed, textproto.Refusal):
            self.text_lines_refused += 1
            return
        if isinstance(parsed, textproto.FlagSetMsg):
            self._text_flag(parsed.name, parsed.value or "")
        elif isinstance(parsed, textproto.FlagUnsetMsg):
            self._text_unflag(parsed.name)
        elif isinstance(parsed, textproto.EventsMsg):
            self.text_lines_refused += sum(parsed.parsed.refused.values())
            lines = parsed.parsed.lines
            self.text_lines_refused += max(0, len(lines) - TEXT_LINES_PER_MESSAGE)
            for line in lines[:TEXT_LINES_PER_MESSAGE]:
                if isinstance(line, textproto.ServerFlagLine):
                    self._text_flag(line.name, line.value or "")
                elif isinstance(line, textproto.ServerTriggerLine):
                    self._text_trigger(line)

    def _take_flag_token(self) -> bool:
        now = self._monotonic()
        self._flag_tokens = min(float(TEXT_FLAG_BURST), self._flag_tokens
                                + max(0.0, now - self._flag_refill_at) * TEXT_FLAGS_PER_SECOND)
        self._flag_refill_at = now
        if self._flag_tokens < 1.0:
            return False
        self._flag_tokens -= 1.0
        return True

    def _text_flag(self, name: str, value: str) -> None:
        if not self._take_flag_token():
            self.text_flags_refused += 1
            return
        if (len(name) > TEXT_FLAG_NAME_MAX or len(value) > TEXT_FLAG_VALUE_MAX
                or (name not in self._text_flags and len(self._text_flags) >= TEXT_FLAGS_MAX)):
            self.text_flags_refused += 1
            return
        self._text_flags.add(name)
        if self.receive_flag(name, value, VIA_TEXT):
            self.text_flags_set += 1

    def _text_unflag(self, name: str) -> None:
        if len(name) > TEXT_FLAG_NAME_MAX or not self._take_flag_token():
            self.text_flags_refused += 1
            return
        self.receive_flag_del(name)
        self.text_flags_unset += 1

    def _take_trigger_token(self) -> bool:
        now = self._monotonic()
        self._trigger_tokens = min(TEXT_TRIGGERS_PER_SECOND, self._trigger_tokens
                                   + max(0.0, now - self._trigger_refill_at) * TEXT_TRIGGERS_PER_SECOND)
        self._trigger_refill_at = now
        if self._trigger_tokens < 1.0:
            return False
        self._trigger_tokens -= 1.0
        return True

    def _text_trigger(self, line: Any) -> None:
        """``t <weapon>,weapon,<action>,<params>``: the weapon's clientside action event, the entry a
        TCP ``clientside`` trigger action takes (``ClientGS2.handle_triggeraction``: ``clientside,
        <weapon>,<params...>`` runs ``onActionClientSide(params...)`` on that weapon only). Here the
        action is the first parameter and the parameters follow, split at commas. Other kinds
        (gui, npc, rc, torque) have no weapon to address; a weapon that is not loaded is not
        addressed; the rate is :data:`TEXT_TRIGGERS_PER_SECOND`."""
        if line.kind != "weapon" or line.target.lower() not in self.gs2.vms["weapon"] \
                or len(line.params) > TEXT_FLAG_VALUE_MAX or not self._take_trigger_token():
            self.text_triggers_refused += 1
            return
        fields = [line.action] + (line.params.split(",") if line.params else [])
        csv = ",".join(["clientside"] + _csv_flatten([line.target] + fields))
        if self.gs2.handle_text_trigger(csv):
            self.text_triggers += 1

    # -- the frame ----------------------------------------------------------------------------
    def step(self, now: float, dt: float, snapshot: Optional[InputSnapshot] = None) -> StepOutput:
        """One frame. ``now`` is accepted for the frame loop's convenience (the uplink meter and
        the script clock keep their own sources); ``dt`` is the frame's real seconds."""
        self._watch_world()
        self.input.apply(snapshot)
        self._mirror_input_to_gs1()
        self.overrides.begin_step()
        self.scene.prune()
        try:
            frame = float(dt)
        except (TypeError, ValueError):
            frame = 0.0
        if not frame > 0.0:
            frame = 0.0
        self._accumulator = min(self._accumulator + min(frame, MAX_FRAME_DT), MAX_FRAME_DT + SCRIPT_STEP)
        ran = continued = False
        if self._accumulator > 0.0:
            script_dt = min(self._accumulator, MAX_FRAME_DT)
            self._accumulator = 0.0
            self._script_pass(script_dt)
            ran = True
        elif self._pending_work():
            self._continuation_pass()
            continued = True
        out = StepOutput(camera=self.scene.camera_pose, overrides=self.overrides,
                         uplink=self.host.take_uplink(), drives_control=self.drives_control,
                         ran_pass=ran, continued=continued)
        self.scheduler.begin_step()
        self.meter.begin_pass()
        return out

    def _script_pass(self, script_dt: float) -> None:
        gs1, gs2, sched = self.gs1, self.gs2, self.scheduler
        started = time.perf_counter()
        self.meter.begin_pass()
        budget = sched.begin_pass()
        try:
            with budget.active():
                # GS1 runs under the pass budget too (its GS2-bytecode weapons run in the GS2 VM).
                gs1.process_coroutines(script_dt)
                gs1.process_timeouts(script_dt)
            gs2.run_deferred()                      # the ones that waited run first
            gs2.process_coroutines(script_dt)
            gs2.process_timeouts(script_dt)
            # An event started by a timer above that used up its slice is suspended until the
            # next coroutine run. While the frame has room, go on now instead of leaving it for
            # the next frame: the hosted player script's long step (it writes the avatar's pose
            # at its end) otherwise lands one frame late, every third frame.
            for _ in range(MAX_CONTINUATIONS_PER_PASS):
                if not self._pending_work() or not sched.has_room():
                    break
                gs2.run_deferred()
                gs2.process_coroutines(0.0)
            gs1.advance_input_frame()
        finally:
            sched.end_pass()
        self.passes += 1
        self.last_pass_ms = (time.perf_counter() - started) * 1000.0
        self.max_pass_ms = max(self.max_pass_ms, self.last_pass_ms)

    def _pending_work(self) -> bool:
        """Events wait for room, or an event was preempted mid-way."""
        if self.scheduler.deferred:
            return True
        return any(isinstance(c.get("wait"), Preempted) and not c.get("cancelled")
                   for c in self.gs2._coros)

    def _continuation_pass(self) -> None:
        """Between two script passes, on a frame of its own: preempted events go on and deferred
        ones run, within the same per-frame budget; no timer advances."""
        started = time.perf_counter()
        sched = self.scheduler
        sched.begin_pass(regular=False)
        self.gs2.run_deferred()
        self.gs2.process_coroutines(0.0)
        sched.end_pass()
        self.continuations += 1
        self.last_pass_ms = (time.perf_counter() - started) * 1000.0
        self.max_pass_ms = max(self.max_pass_ms, self.last_pass_ms)

    def _mirror_input_to_gs1(self) -> None:
        """The GS1 engine (GS1 weapons, GS1-flag bytecode) reads its own input fields."""
        gs1, inp = self.gs1, self.input
        gs1.keys_raw = set(inp.held_keys)
        gs1.keys_dir = set(inp.direction_indices())
        gs1.mouse_left = inp.left
        gs1.mouse_right = inp.right
        gs1.mouse_middle = inp.middle
        gs1.mouse_x = inp.mouse_x
        gs1.mouse_y = inp.mouse_y
        gs1.screen_w = inp.window_width
        gs1.screen_h = inp.window_height

    @property
    def drives_control(self) -> bool:
        if self.scene.control_written:
            return True
        pose = self.scene.camera_pose
        world = self.scene.world
        if pose is None or world is None or pose.mode != "free":
            return False
        cam = self.scene.camera()
        return cam is not None and cam.index == getattr(world, "control_index", -1)

    def close(self) -> None:
        self.gs2.detach()
        self.input.clear()
        if self._world_remover is not None:
            self._world_remover()
            self._world_remover = None
