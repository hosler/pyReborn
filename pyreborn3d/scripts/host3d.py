"""The GS2 host for 3D mode: the 2D client host with the 3D engine surface on top.

``Host3D`` subclasses pyReborn's ``GS2ClientHost`` (``pyreborn/gs2_client/host.py``), so every 2D
builtin, the flag scopes, timers, coroutines and the policy stubs stay exactly as they are. It
answers first for the names whose 3D meaning differs:

* objects: ``ServerConnection`` (with ``.camera``), ``MissionGroup`` (an array of the world's
  named objects: GameObjects, Camera, Sky, Sun), ``player`` (``.camera`` plus the control
  object's scene members), the 3D-mode predicate (true), mouse position and buttons from
  :class:`~.input3d.ScriptInput`, the window size;
* calls: ``keydown2`` (HELD, whatever its second argument), ``keydown`` (held arrows),
  ``findweapon`` (a lookup only: never blocks the frame pumping the TCP side for a fetch),
  ``sendtext``/``requesttext``/``triggerserver``/``triggeraction`` (a line-length cap, then the
  shared outbound bucket; ``sendtext`` keeps the 2D path, PLI_SENDTEXT over TCP, when a TCP session
  is up), and ``sleep`` (never blocks: a coroutine sleep already yields in the VM).

What a 3D server's script may do over the user's TCP session
------------------------------------------------------------

The script engines never see the TCP client itself: they get a :class:`MeteredClient` in front of
it. Every outbound call goes through one :class:`UplinkMeter` (a per-second token bucket by count
and by bytes, plus a per-pass cap by count and by bytes; refusals are counted per family), or is
inert (does nothing, returns False, counted). Evidence: the lab run of the real 3D client
(the third-party analysis notes, ``torque/3d-client-events-420r6-2026-11-25.md``): in 3D mode its
script hook queues only triggers (``t``), flag writes (``s``) and weapon/class/gani requests
(``w``/``g``); script ``player.chat`` goes in the own control object's update; ``sendpm``,
``player.sendpm`` and ``setplayerprop("#c", ...)`` sent "nothing on either link"; "no script
marker went over TCP".

================================  =====================  ============================================
Family (client methods)           In 3D                  Evidence
================================  =====================  ============================================
text to the server                allowed, metered       the 3D script surface (sendtext/requesttext);
(``send_server_text``)                                   kept on TCP as in 2D (hosted-server-scripts.md
                                                         open question 2)
triggers (``triggeraction``)      allowed, metered       lab note: ``t`` lines (triggerserver)
flag writes (``set_flag``,        allowed, metered       lab note: ``s client.x=...`` lines
``del_flag``)
requests (``request_weapon_``,    allowed, metered       lab note: ``w``/``g`` lines (weapon, class,
``class_``, ``gani_bytecode``,                           gani requests)
``request_file``)
chat, PM (``say``, ``send_pm*``,  inert                  lab note: sendpm/setplayerprop sent nothing;
``send_level_chat``)                                     script chat goes in the object update
player attributes and stats       inert                  lab note: setplayerprop dropped; no script
(``set_animation``,                                      marker over TCP
``set_gattrib``, ``send_hearts``,
``send_colors``, appearance,
position)
server warp (``send_server_``     inert                  not in the 3D hook's keyword list
``warp``, ``accept_server_warp``)
hit, hurt, attack, explosions     inert                  no 2D level, players or baddies in 3D
put-NPC, put-baddy, items,        inert                  same; not in the 3D hook's keyword list
bombs, board edits
weapon/NPC delete                 inert                  same
network pumping (``update``),     inert                  would re-enter the frame loop
connect, login, raw packets
(``_protocol.send_packet``)
anything else callable            inert, unless in the   default-deny: a new client method stays inert
                                  read-only list         until someone classifies it here
================================  =====================  ============================================
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Tuple

from reborn_protocol.gs2 import NOT_HANDLED, to_str

from pyreborn.gs2_client.host import GS2ClientHost
from pyreborn.gs2_client.host_objects import HostObjectsMixin
from pyreborn.gs2_client.registry import _GS2_OBJECTS

from .. import sanitize
from .input3d import ScriptInput
from .proxies import PlayerProxy3D, ScriptScene

if TYPE_CHECKING:
    from pyreborn.gs2_client.runtime import ClientGS2

logger = logging.getLogger(__name__)

#: Outbound calls (every family, every link) per second, and the burst.
UPLINK_RATE = 20.0
UPLINK_BURST = 20.0
#: Outbound bytes per second, and the burst.
UPLINK_BYTES_RATE = 4096.0
UPLINK_BYTES_BURST = 8192.0
#: Outbound calls and bytes in one script pass (or between two steps).
UPLINK_PASS_CALLS = 32
UPLINK_PASS_BYTES = 8192
#: Bytes of one uplink line (the fields joined by newlines), as the 3D link's text line allows.
UPLINK_LINE_MAX = 223
#: Lines remembered for the runtime's output between two steps.
UPLINK_KEEP = 256

#: Calls whose traffic the uplink bucket meters.
_METERED = frozenset({"sendtext", "requesttext", "triggerserver", "triggeraction"})

#: Client methods a 3D script may cause, by family (see the module docstring); all metered.
ALLOWED_FAMILIES: Dict[str, str] = {
    "send_server_text": "text",
    "triggeraction": "trigger",
    "set_flag": "flag",
    "del_flag": "flag",
    "request_weapon_bytecode": "request",
    "request_class_bytecode": "request",
    "request_gani_bytecode": "request",
    "request_file": "request",
}

#: Client methods that only read local state: forwarded unmetered.
READ_ONLY_METHODS = frozenset({
    "add_listener", "npc_range_filter", "get_current_level_from_position", "items_in_level",
    "baddies_in_level", "bombs_in_level", "chests_in_level", "horses_in_level", "get_file",
    "peek_file", "has_file", "is_file_pending", "did_file_fail", "get_tile", "find_baddy",
    "get_player_id_by_account", "get_chest_opened", "own_level_name", "callback_names",
    "has_subscribers", "feature_enabled", "player_map_cell", "bomb_records", "can_lay_items",
    "can_receive_local_hit", "check_link_collision", "_level_at_world", "_scope_is_own_level",
    "_level_scope_name", "_level_world_origin",
})


@dataclass
class UplinkLine:
    """One script uplink call as data: ``fields`` are the wire fields (for sendtext: the calling
    weapon, then type, option, data...). ``delivered`` is True when it went out over TCP."""

    call: str
    fields: Tuple[str, ...]
    delivered: bool


class UplinkMeter:
    """The one outbound bucket: per second by count and bytes (token buckets over a monotonic
    time source) and per pass by count and bytes (:meth:`begin_pass`). Refusals are counted, in
    total and per family."""

    def __init__(self, now: Callable[[], float], rate: float = UPLINK_RATE,
                 burst: float = UPLINK_BURST, bytes_rate: float = UPLINK_BYTES_RATE,
                 bytes_burst: float = UPLINK_BYTES_BURST, pass_calls: int = UPLINK_PASS_CALLS,
                 pass_bytes: int = UPLINK_PASS_BYTES) -> None:
        self._now = now
        self.rate = rate
        self.burst = burst
        self.bytes_rate = bytes_rate
        self.bytes_burst = bytes_burst
        self.pass_calls = pass_calls
        self.pass_bytes = pass_bytes
        self._tokens = burst
        self._byte_tokens = bytes_burst
        self._last: Optional[float] = None
        self._pass_calls_left = pass_calls
        self._pass_bytes_left = pass_bytes
        self.refused = 0
        self.taken = 0
        self.refused_by_family: Dict[str, int] = {}

    def begin_pass(self) -> None:
        self._pass_calls_left = self.pass_calls
        self._pass_bytes_left = self.pass_bytes

    def take(self, nbytes: int = 0, family: str = "uplink") -> bool:
        now = self._now()
        if self._last is not None:
            elapsed = max(0.0, now - self._last)
            self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
            self._byte_tokens = min(self.bytes_burst, self._byte_tokens + elapsed * self.bytes_rate)
        self._last = now
        nbytes = max(0, int(nbytes))
        if (self._tokens < 1.0 or self._byte_tokens < nbytes or self._pass_calls_left < 1
                or self._pass_bytes_left < nbytes):
            self.refused += 1
            self.refused_by_family[family] = self.refused_by_family.get(family, 0) + 1
            return False
        self._tokens -= 1.0
        self._byte_tokens -= nbytes
        self._pass_calls_left -= 1
        self._pass_bytes_left -= nbytes
        self.taken += 1
        return True


def _arg_bytes(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> int:
    """What a call's arguments would put on the wire, roughly (latin-1 text of every value)."""
    total = 0
    for value in list(args) + list(kwargs.values()):
        if isinstance(value, (bytes, bytearray)):
            total += len(value)
        else:
            total += len(str(value))
    return total


class _ProtocolGate:
    """``client._protocol`` as the engines see it: state reads pass, raw sends are inert."""

    def __init__(self, owner: "MeteredClient") -> None:
        object.__setattr__(self, "_owner", owner)

    def __getattr__(self, name: str) -> Any:
        owner = self._owner
        real = getattr(owner._real, "_protocol")
        value = getattr(real, name)
        if callable(value):
            return owner._inert_stub("_protocol." + name)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        self._owner.inert_calls["_protocol.set"] = self._owner.inert_calls.get("_protocol.set", 0) + 1


class MeteredClient:
    """The TCP client as the 3D script engines see it (see the module docstring's table).

    Attribute reads and writes pass to the real client; a client method is forwarded only when it
    is read-only (:data:`READ_ONLY_METHODS`) or an allowed family (:data:`ALLOWED_FAMILIES`, which
    also takes a token from the shared :class:`UplinkMeter`); every other method is inert."""

    def __init__(self, real: Any, meter: UplinkMeter) -> None:
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_meter", meter)
        object.__setattr__(self, "inert_calls", {})
        object.__setattr__(self, "sent_by_family", {})
        object.__setattr__(self, "_stubs", {})

    @property
    def real(self) -> Any:
        return self._real

    def _inert_stub(self, name: str) -> Callable[..., bool]:
        stubs = self._stubs
        stub = stubs.get(name)
        if stub is None:
            counts = self.inert_calls

            def stub(*_args: Any, **_kwargs: Any) -> bool:
                counts[name] = counts.get(name, 0) + 1
                return False
            stubs[name] = stub
        return stub

    def _metered(self, name: str, method: Callable[..., Any], family: str) -> Callable[..., Any]:
        meter, sent = self._meter, self.sent_by_family

        def call(*args: Any, **kwargs: Any) -> Any:
            if not meter.take(_arg_bytes(args, kwargs), family):
                return False
            sent[family] = sent.get(family, 0) + 1
            return method(*args, **kwargs)
        return call

    def __getattr__(self, name: str) -> Any:
        real = self._real
        if name == "_protocol":
            if getattr(real, "_protocol", None) is None:
                return None
            return _ProtocolGate(self)
        value = getattr(real, name)            # AttributeError passes through: absent stays absent
        if not callable(value) or isinstance(value, type):
            return value
        family = ALLOWED_FAMILIES.get(name)
        if family is not None:
            return self._metered(name, value, family)
        if name in READ_ONLY_METHODS:
            return value
        return self._inert_stub(name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._real, name, value)

    def __repr__(self) -> str:
        return "<MeteredClient %r>" % (self._real,)


def _legacy_3d_predicate(name: str) -> bool:
    """The registry's 3D-mode predicate (2D answers 0 from the same factory as its plugin twin)."""
    return _GS2_OBJECTS.get(name) is HostObjectsMixin._obj_legacy_modes and name.endswith("3d")


class Host3D(GS2ClientHost):
    """VM host for 3D mode (see the module docstring)."""

    def __init__(self, rt2: "ClientGS2", scene: ScriptScene, script_input: ScriptInput,
                 meter: UplinkMeter) -> None:
        super().__init__(rt2)
        self.scene = scene
        self.input = script_input
        self.meter = meter
        self.uplink: Deque[UplinkLine] = deque(maxlen=UPLINK_KEEP)
        self.uplink_too_long = 0
        self._player = PlayerProxy3D(scene, lambda: rt2.player_object)

    # -- objects -------------------------------------------------------------------------------
    def get_object(self, name: str):
        key = name.lower()
        if key == "serverconnection":
            return self.scene.server_connection if self.scene.connected else None
        if key == "missiongroup":
            return self.scene.mission_group() if self.scene.mission_loaded else None
        if key in ("player", "playero"):
            vm = self.rt2._executing_vm
            own = getattr(vm, "_gs2_player", None)
            return own if own is not None else self._player
        if _legacy_3d_predicate(key):
            return 1.0
        inp = self.input
        if key in ("mousescreenx", "mousex"):
            return float(inp.mouse_x)
        if key in ("mousescreeny", "mousey"):
            return float(inp.mouse_y)
        if key in ("rightmousebutton", "rightmousebuttonglobal"):
            return inp.right
        if key in ("leftmousebutton", "leftmousebuttonglobal"):
            return inp.left
        if key in ("middlemousebutton", "middlemousebuttonglobal"):
            return inp.middle
        if key in ("mousebuttons", "mousebuttonsglobal"):
            return inp.button_mask
        if key in ("mousewheeldelta", "mousewheeldeltaglobal"):
            return float(inp.wheel)
        if key == "screenwidth":
            return float(inp.window_width)
        if key == "screenheight":
            return float(inp.window_height)
        return super().get_object(name)

    # -- calls ---------------------------------------------------------------------------------
    def _call_builtin_attributed(self, vm, name: str, args: List[Any], obj=None) -> Any:
        if obj is None:
            handled = self._call_3d(vm, name, args)
            if handled is not NOT_HANDLED:
                return handled
        return super()._call_builtin_attributed(vm, name, args, obj)

    def _call_3d(self, vm, name: str, args: List[Any]) -> Any:
        if name == "keydown2":
            return self.input.held(args[0]) if args else False
        if name == "keydown":
            try:
                index = int(float(args[0])) if args else -1
            except (TypeError, ValueError, OverflowError):
                return False
            return index in self.input.direction_indices()
        if name == "findweapon":
            wname = to_str(args[0]) if args else ""
            wvm = self.rt2.vms["weapon"].get(wname.lower()) if wname else None
            return wvm.this if wvm is not None else 0.0
        if name in _METERED:
            return self._uplink(vm, name, args)
        return NOT_HANDLED

    def _uplink(self, vm, name: str, args: List[Any]) -> Any:
        if not args:
            return 0.0
        if name in ("sendtext", "requesttext"):
            fields = [self.rt2.wire_weapon_name(vm)] + self.rt2.wire_text_fields(args)
        else:
            fields = [to_str(a) if not isinstance(a, (list, tuple)) else ",".join(map(to_str, a))
                      for a in args]
        line = "\n".join(fields)
        size = len(line.encode("latin-1", "replace"))
        if size > UPLINK_LINE_MAX:
            self.uplink_too_long += 1
            return 0.0
        family = "text" if name in ("sendtext", "requesttext") else "trigger"
        delivered = False
        client = self.rt2.client
        if client is not None and getattr(client, "connected", False):
            # The 2D path: sendtext -> client.send_server_text (PLI_SENDTEXT), triggers ->
            # PLI_TRIGGERACTION, through the MeteredClient, whose bucket decides.
            refused = self.meter.refused
            super()._call_builtin_attributed(vm, name, args, None)
            if self.meter.refused != refused:
                return 0.0
            delivered = True
        elif not self.meter.take(size, family):
            return 0.0
        self.uplink.append(UplinkLine(name, tuple(sanitize.clean_text(f, 256) for f in fields),
                                      delivered))
        return 0.0

    def take_uplink(self) -> List[UplinkLine]:
        out = list(self.uplink)
        self.uplink.clear()
        return out

    # -- blocking calls ------------------------------------------------------------------------
    def sleep(self, vm, seconds: float) -> None:
        # The 2D fallback pumps the TCP connection for up to a second; in 3D that would stall the
        # frame loop that owns both links. A coroutine sleep yields inside the VM and never gets
        # here; a synchronous one returns at once.
        return None
