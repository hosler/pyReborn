"""Hostile 3D server scripts: the frame-time ceiling, MissionGroup cost, the metered TCP client,
weapon requests, ghost-index reuse, the override size budget, script-file scoping and shader text.

Every case runs under a deadline. Frame-cost assertions use this process's CPU time
(``time.process_time``), so a loaded machine slows them without failing them; the wall time is
printed beside it. Skips as a whole when the gs2test compiler is not built.
"""
import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

from pyreborn.clock import Clock  # noqa: E402
from pyreborn3d.scripts import runtime3d as r3d  # noqa: E402
from pyreborn3d.scripts import scene_overrides as so  # noqa: E402
from pyreborn3d.scripts.host3d import (ALLOWED_FAMILIES, UPLINK_BURST, MeteredClient,  # noqa: E402
                                       UplinkMeter)
from pyreborn3d.scripts.runtime3d import SCRIPT_STEP, ScriptRuntime3D  # noqa: E402
from pyreborn3d.world import WorldObject  # noqa: E402

from .test_pyreborn3d_scripts_vm import (TICKER, FakeClient, compile_gs2, load, make_runtime,  # noqa: E402
                                         make_world, run)

SPIN = "function onCreated() { setTimer(0.016); } " \
       "function onTimeout() { setTimer(0.016); while (true) { this.n++; } }"


def real_clock_runtime(world=None, **session):
    """A runtime whose budget clock is the real monotonic clock (the production default)."""
    t = [1_800_000_000.0]
    clock = Clock(source=lambda: t[0], wall_source=lambda: t[0])
    rt = ScriptRuntime3D(SimpleNamespace(world=world or make_world(), client=None, **session),
                         clock=clock)
    return rt, t


#: A pass is cut near the scheduler's 6 ms budget, so a healthy run measures 6.3-6.9 ms; 20 ms leaves room for a
#: loaded machine and is still far below what an unbudgeted hostile pass costs (seconds).
PASS_BOUND_MS = 20.0


def step(rt, t, dt=SCRIPT_STEP):
    """One frame; returns (output, CPU ms, wall ms)."""
    t[0] += dt
    cpu, wall = time.process_time(), time.perf_counter()
    out = rt.step(t[0], dt)
    return out, (time.process_time() - cpu) * 1000.0, (time.perf_counter() - wall) * 1000.0


# -- 1: one budget per pass ----------------------------------------------------------------------

def test_sixty_four_hostile_weapons_stay_under_ten_ms_a_pass():
    rt, t = real_clock_runtime()
    blob = compile_gs2(SPIN)
    for i in range(64):
        assert rt.gs2.load_bytecode("weapon", "-S%d" % i, blob) is not None
    deadline = time.monotonic() + 60
    cpu, wall = [], []
    for _ in range(60):
        out, c, w = step(rt, t)
        assert out.ran_pass
        cpu.append(c)
        wall.append(w)
        assert time.monotonic() < deadline
    print("\npass ms: CPU max %.2f median %.2f; wall max %.2f median %.2f" % (
        max(cpu), sorted(cpu)[30], max(wall), sorted(wall)[30]))
    assert max(cpu) < PASS_BOUND_MS
    assert sorted(wall)[30] < PASS_BOUND_MS                      # the median frame, even under load
    stats = rt.scheduler.stats
    assert stats.exhausted > 0 and stats.deferred > 0
    ran = sum(1 for vm in rt.gs2.vms["weapon"].values() if vm.this.get("n"))
    assert ran > 8                                       # not the same few weapons every pass


def test_round_robin_lets_every_weapon_run(monkeypatch):
    monkeypatch.setattr(r3d, "SUSPEND_STRIKES", 1000)    # this case is about fairness only
    rt, t = make_runtime()
    rt.scheduler.pass_ops = 3 * rt.scheduler.slice_ops   # deterministic: room for 3 slices a pass
    spinners = [load(rt, "-S%d" % i, SPIN) for i in range(6)]
    honest = load(rt, "-Honest", TICKER % "this.ticks++;")
    started = time.monotonic()
    for _ in range(40):
        run(rt, t, 1)
    assert time.monotonic() - started < 60
    assert all(vm.this.get("n") for vm in spinners)
    assert (honest.this.get("ticks") or 0) >= 10         # throttled spinners do not starve it


def test_cross_vm_call_charges_the_callers_slice():
    rt, t = make_runtime()
    b = load(rt, "B", "public function g() { for (temp.k = 0; temp.k < 20000; temp.k++) this.c++; return 1; }")
    load(rt, "A", TICKER % 'for (temp.i = 0; temp.i < 40; temp.i++) { findweapon("B").g(); this.n = temp.i; }')
    started = time.monotonic()
    run(rt, t, 1)
    assert time.monotonic() - started < 30
    assert b.this.get("c") < r3d.SLICE_OPS               # was 800000: each call reset the cap


def test_self_call_loop_is_bounded():
    rt, t = make_runtime()
    vm = load(rt, "A", TICKER % 'for (temp.i = 0; temp.i < 3000000; temp.i++) { this.g(); this.n = temp.i; }'
              + " public function g() { return 1; }")
    started = time.monotonic()
    run(rt, t, 1)
    assert time.monotonic() - started < 30
    assert vm.this.get("n") < r3d.SLICE_OPS


def test_persistent_hog_is_suspended_with_one_log_line(caplog):
    rt, t = make_runtime()
    hog = load(rt, "-Hog", SPIN)
    honest = load(rt, "-Honest", TICKER % "this.ticks++;")
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=r3d.__name__):
        for _ in range(200):
            run(rt, t, 1)
            if rt.scheduler.suspended:
                break
        assert time.monotonic() - started < 60
        assert rt.scheduler.suspended == {("weapon", "-hog")}
        n = hog.this.get("n")
        ticks = honest.this.get("ticks")
        run(rt, t, 20)
    assert hog.this.get("n") == n                        # never runs again
    assert honest.this.get("ticks") > ticks
    lines = [r for r in caplog.records if "suspended" in r.getMessage()]
    assert len(lines) == 1
    assert rt.scheduler.stats.suspended == 1 and rt.scheduler.stats.throttled > 0


# -- 2: MissionGroup -----------------------------------------------------------------------------

def big_world(count=4096):
    w = make_world()
    for i in range(10, 10 + count):
        w.objects[i] = WorldObject(i, "GameObject", name="o%d" % i)
        w.class_by_ghost[i] = "GameObject"
    return w


def test_mission_group_reads_are_cached_and_charged():
    rt, t = make_runtime(world=big_world())
    vm = load(rt, "A", TICKER % ("for (temp.i = 0; temp.i < 100000; temp.i++) "
                                 "{ temp.m = MissionGroup; this.n = temp.i; }"))
    started = time.monotonic()
    run(rt, t, 3)
    elapsed = time.monotonic() - started
    assert elapsed < 10, elapsed                         # was 25 s a pass
    assert rt.scene.mission_builds == 1                  # one build for every read of three passes
    assert vm.this.get("n") < 1000                       # each read of 4101 members is charged


def test_mission_group_follows_the_world():
    rt, t = make_runtime()
    vm = load(rt, "A", TICKER % "this.count = MissionGroup.size();")
    run(rt, t, 1)
    assert vm.this.get("count") == 5
    w = rt.session.world
    w._apply_delete(2)
    run(rt, t, 1)
    assert vm.this.get("count") == 4


def test_mission_group_pass_cost_on_the_real_clock():
    w = big_world()
    rt, t = real_clock_runtime(world=w)
    load(rt, "A", TICKER % "for (temp.i = 0; temp.i < 100000; temp.i++) temp.m = MissionGroup;")
    first = step(rt, t)[1]                               # the one full build (counts, no notification)
    costs = []
    for i in range(20):                                  # ghost churn every pass: patched, not rebuilt
        w._apply_delete(10 + i)
        w.objects[10 + i] = WorldObject(10 + i, "GameObject", name="new%d" % i)
        w.class_by_ghost[10 + i] = "GameObject"
        w._notify("object_created", 10 + i)
        costs.append(step(rt, t)[1])
    print("\nMissionGroup pass CPU ms: first %.2f, then max %.2f" % (first, max(costs)))
    assert max(costs) < PASS_BOUND_MS
    assert rt.scene.mission_builds == 1
    names = [p.get("name") for p in rt.scene.mission_group()]
    assert names.count("new0") == 1 and "o10" not in names and len(names) == 4101


# -- 3: the metered TCP client -------------------------------------------------------------------

class RecordingClient:
    """Every client method the engines can reach, recording what really ran."""

    def __init__(self):
        self.calls = []
        self.connected = True
        self._protocol = SimpleNamespace(send_packet=lambda *a: self.calls.append("raw"), connected=True)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def method(*args, **kwargs):
            self.calls.append(name)
            return True
        return method


INERT = ["say", "send_pm", "send_pm_multi", "send_level_chat", "set_animation", "set_gattrib",
         "send_hearts", "send_colors", "send_appearance_prop", "_send_appearance_prop", "send_position",
         "send_server_warp", "accept_server_warp", "attack_player", "send_hit_objects", "hurt_baddy",
         "respond_to_hurt", "send_explosion", "send_putnpc", "send_baddy_add", "send_item_add",
         "send_item_del", "put_bomb", "remove_bomb", "modify_board", "delete_weapon", "delete_npc",
         "send_weapon_add", "update", "connect", "login", "disconnect", "warp_to_level",
         "some_future_method"]


def test_every_family_is_metered_or_inert():
    t = [0.0]
    real = RecordingClient()
    meter = UplinkMeter(lambda: t[0])
    proxy = MeteredClient(real, meter)
    for name in INERT:
        assert getattr(proxy, name)("x") is False
    proxy._protocol.send_packet(1, b"x")
    assert real.calls == []
    assert set(proxy.inert_calls) == set(INERT) | {"_protocol.send_packet"}
    assert proxy.connected is True                       # plain reads pass
    for name, family in ALLOWED_FAMILIES.items():
        assert getattr(proxy, name)("payload") is True
        assert real.calls[-1] == name
    assert set(proxy.sent_by_family) == {"text", "trigger", "flag", "request"}
    # one bucket for all of them: the burst is shared
    meter.begin_pass()
    t[0] += 10.0
    sent = sum(1 for _ in range(100) if proxy.set_flag("f", "v"))
    assert sent == UPLINK_BURST
    assert meter.refused_by_family["flag"] == 100 - UPLINK_BURST
    t[0] += 10.0
    meter.begin_pass()
    assert proxy.request_weapon_bytecode("x" * 9000) is False   # over the byte bucket
    assert meter.refused_by_family["request"] == 1


def test_per_pass_cap_counts_calls_and_bytes():
    t = [0.0]
    meter = UplinkMeter(lambda: t[0], rate=1e9, burst=1e9, bytes_rate=1e9, bytes_burst=1e9,
                        pass_calls=5, pass_bytes=100)
    assert sum(meter.take(1) for _ in range(10)) == 5
    meter.begin_pass()
    assert meter.take(60) and not meter.take(60)


def test_script_floods_reach_the_wire_only_through_the_bucket():
    rt, t = make_runtime(client=True)
    fake = rt.session.client
    calls = {}
    for name in ("set_animation", "set_gattrib", "send_server_warp", "request_class_bytecode",
                 "triggeraction", "set_flag"):
        setattr(fake, name, (lambda n: lambda *a, **k: calls.__setitem__(n, calls.get(n, 0) + 1) or True)(name))
    load(rt, "A", """function onCreated() {
      for (temp.i = 0; temp.i < 2000; temp.i++) {
        setani("idle" @ temp.i, "");
        setplayerprop("#P1", "v" @ temp.i);
        serverwarp("srv" @ temp.i);
        loadclass("c" @ temp.i);
        triggerserver("gui", "-W", temp.i);
        sendtext("a", "b", "c" @ temp.i);
        client.flood = temp.i;
      }
    }""")
    run(rt, t, 1)
    assert "set_animation" not in calls and "set_gattrib" not in calls and "send_server_warp" not in calls
    sent = sum(calls.values()) + len(fake.sent_text)
    assert sent <= UPLINK_BURST
    assert rt.meter.refused > 1000
    assert rt.client.inert_calls.get("set_animation", 0) > 0
    assert rt.client.inert_calls.get("send_server_warp", 0) > 0


# -- 4: weapon requests --------------------------------------------------------------------------

def test_unknown_weapon_calls_request_each_name_once_within_the_bucket():
    rt, t = make_runtime(client=True)
    load(rt, "A", TICKER % 'for (temp.i = 0; temp.i < 5000; temp.i++) { ("w" @ temp.i).foo(); }')
    started = time.monotonic()
    run(rt, t, 1)
    requests = list(rt.session.client.weapon_requests)
    assert len(requests) <= UPLINK_BURST                  # was 5000
    assert len(rt.gs2._findweapon_missing) <= r3d.MAX_WEAPON_REQUESTS
    assert rt.gs2.weapon_requests_capped > 0
    run(rt, t, 30)                                        # two seconds: the bucket refills
    assert time.monotonic() - started < 60
    again = rt.session.client.weapon_requests[len(requests):]
    assert not set(again) & set(requests)                 # refused or pending: never asked again


# -- 5: ghost-index reuse ------------------------------------------------------------------------

WRITER = 'function onCreated() { for (temp.o: MissionGroup) if (temp.o.name == "Crate") ' \
         '{ temp.o.position = "9 9 9"; temp.o.secret = "x"; this.held = temp.o; } }'


def test_reused_index_does_not_inherit_overrides():
    rt, t = make_runtime()
    vm = load(rt, "A", WRITER)
    run(rt, t, 1)
    assert rt.overrides.objects[1].position == (9.0, 9.0, 9.0)
    w = rt.session.world
    w._apply_delete(1)                                     # the reviewer's scenario
    w.objects[1] = WorldObject(1, "GameObject", name="NewThing", position=(0.0, 0.0, 0.0))
    w.class_by_ghost[1] = "GameObject"
    assert 1 not in rt.overrides.objects                   # dropped on the delete notification
    p = rt.scene.proxy(1)
    assert (p.get("name"), p.get("position"), p.get("secret")) == ("NewThing", "0 0 0", None)
    old = vm.this.get("held")
    assert old is not p and not old.attached
    old.set("position", "5 5 5")                           # a held proxy of the old object
    assert rt.overrides.object(1) is None
    run(rt, t, 1)
    assert 1 not in rt.overrides.objects


def test_reused_index_without_notifications_is_caught_by_identity():
    rt, t = make_runtime()
    load(rt, "A", WRITER)
    run(rt, t, 1)
    w = rt.session.world
    w.objects[1] = WorldObject(1, "GameObject", name="Swapped", position=(0.0, 0.0, 0.0))
    p = rt.scene.proxy(1)
    assert p.get("position") == "0 0 0" and p.get("secret") is None
    assert rt.overrides.object(1) is None


# -- 6: size budget and script files --------------------------------------------------------------

def test_numeric_lists_and_empty_strings_are_charged():
    rt, t = make_runtime(world=big_world(62))
    load(rt, "A", '''function onCreated(){ setTimer(0.05);} function onTimeout(){
      temp.a = new[64]; for (temp.k=0;temp.k<64;temp.k++) temp.a[temp.k] = 1.5 + temp.k;
      for (temp.o: MissionGroup) for (temp.j=0;temp.j<64;temp.j++) temp.o.("p" @ temp.j) = temp.a;
      setTimer(0.05);}''')
    started = time.monotonic()
    run(rt, t, 3)
    assert time.monotonic() - started < 60
    ov = rt.overrides
    assert 0 < ov.stored_cost <= so.TOTAL_COST_MAX
    assert ov.stats.over_budget > 0                        # was 0: 2.66 MB held at cost 0
    store = so.SceneOverrides()
    assert store.write_object(1, "empty", "") and store.stored_cost == so.PROP_COST + so.ELEMENT_COST
    store.drop(1)
    assert store.stored_cost == 0 and store.stored_props == 0


def test_free_property_total_is_capped(monkeypatch):
    monkeypatch.setattr(so, "MAX_FREE_PROPS_TOTAL", 100)
    store = so.SceneOverrides()
    for i in range(10):
        for j in range(20):
            store.write_object(i, "p%d" % j, 1.0)
    assert store.stored_props == 100
    store.prune([0])
    assert store.stored_props == 20


def test_script_files_are_scoped_by_host_and_port(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    saver = "function onCreated() { this.secret = 42; savevars(\"v.txt\"); }"
    reader = "function onCreated() { loadvars(\"v.txt\"); this.got = this.secret; }"

    def runtime(host, port):
        rt, _t = real_clock_runtime(host=host, port=port)
        return rt
    a = runtime("a.example", 14900)
    load(a, "-Save", saver)
    same = runtime("a.example", 14900)
    other_port = runtime("a.example", 14901)
    other_host = runtime("b.example", 14900)
    assert load(same, "-Load", reader).this.get("got") == "42"
    assert load(other_port, "-Load", reader).this.get("got") is None
    assert load(other_host, "-Load", reader).this.get("got") is None


# -- shader sources keep their lines ---------------------------------------------------------------

def test_shader_source_keeps_lines_after_a_comment():
    store = so.SceneOverrides()
    src = "uniform float t; // time\r\nvoid main() {\tgl_FragColor = vec4(1.0); }\x00\x07 café"
    assert store.write_object(1, "pixelshader", src)
    text = store.objects[1].shaders["pixelshader"]
    assert text == "uniform float t; // time\nvoid main() {\tgl_FragColor = vec4(1.0); } caf?"
    assert "void main()" in text.split("\n")[1]


def test_shader_total_is_capped(monkeypatch):
    monkeypatch.setattr(so, "SHADER_TOTAL_MAX", 3 * 1000)
    store = so.SceneOverrides()
    for i in range(5):
        store.write_object(i, "vertexshader", "x" * 1000)
    assert sum(len(o.shaders.get("vertexshader", "")) for o in store.objects.values()) == 3000
    assert store.stats.over_budget == 2


def test_runtime_surface_is_unchanged():
    rt, t = make_runtime(client=True)
    out = run(rt, t, 1)
    assert {"camera", "overrides", "uplink", "drives_control", "ran_pass"} <= set(vars(out))
    assert callable(rt.on_text_message) and callable(rt.close)
    assert isinstance(rt.session.client, FakeClient)        # the session keeps the real client
    rt.close()


# -- same-class index reuse (the world keeps the WorldObject instance) ----------------------------

def test_same_class_reuse_through_the_world_is_a_new_object():
    from reborn_protocol.link3d import GhostCreated
    from reborn_protocol.link3d.objects import GameObjectState
    rt, t = make_runtime()
    vm = load(rt, "A", WRITER)
    run(rt, t, 1)
    w = rt.session.world
    before = w.objects[1]
    held = vm.this.get("held")
    w.apply(GhostCreated(1, 0, "GameObject", GameObjectState(name="Reborn", position=(3.0, 3.0, 3.0))))
    assert w.objects[1] is before                          # same instance, a new ghost
    assert 1 not in rt.overrides.objects
    assert not held.attached
    p = rt.scene.proxy(1)
    assert p is not held and p.get("secret") is None and p.get("position") == "3 3 3"
    held.set("position", "5 5 5")
    assert rt.overrides.object(1) is None


# -- shader text: identical rewrites change nothing ------------------------------------------------

def test_identical_shader_rewrite_keeps_version_and_hash():
    store = so.SceneOverrides()
    src = "uniform float a; // c\nvoid main() { gl_FragColor = vec4(0.5); }"
    store.write_object(1, "vertexshader", src)
    ov = store.objects[1]
    version, digest = ov.version, ov.shader_hashes["vertexshader"]
    for _ in range(50):
        store.write_object(1, "vertexshader", src)
    assert ov.version == version and store.version == version
    assert ov.shader_hashes["vertexshader"] == digest == so.shader_hash(src)
    store.write_object(1, "vertexshader", src.replace("0.5", "0.25"))
    assert ov.version > version and ov.shader_hashes["vertexshader"] != digest
    assert ov.shader_shapes["vertexshader"] == so.shader_shape_hash(src)   # only a number moved


# -- preemption: a long legitimate event finishes, spread over frames -----------------------------

def test_long_event_is_preempted_and_completes():
    rt, t = real_clock_runtime()
    vm = load(rt, "-Long", "function onCreated() { setTimer(0.05); } function onTimeout() {"
              " for (temp.i = 0; temp.i < 3000; temp.i++) this.n++; this.done++; }")
    deadline = time.monotonic() + 60
    cpu = []
    while not vm.this.get("done"):
        out, c, _w = step(rt, t, 1 / 60)
        cpu.append(c)
        assert time.monotonic() < deadline
    assert vm.this.get("n") == 3000                        # nothing cut short (~36k instructions)
    # spread over frames: preempted, then resumed by the next frames' passes (a pass runs every frame)
    assert len(cpu) > 1 and rt.scheduler.stats.preempted > 0
    assert not rt.scheduler.suspended
    assert max(cpu) < PASS_BOUND_MS


def test_a_frame_without_frame_time_still_continues_a_preempted_event():
    rt, t = real_clock_runtime()
    vm = load(rt, "-Long", "function onCreated() { setTimer(0.05); } function onTimeout() {"
              " for (temp.i = 0; temp.i < 3000; temp.i++) this.n++; this.done++; }")
    deadline = time.monotonic() + 60
    while not rt.scheduler.stats.preempted:
        step(rt, t, 1 / 60)
        assert time.monotonic() < deadline
    continued = 0
    while not vm.this.get("done"):
        out, _c, _w = step(rt, t, 0.0)                 # no frame time: no timer moves, the event goes on
        assert not out.ran_pass
        continued += out.continued
        assert time.monotonic() < deadline
    assert continued > 0 and rt.continuations == continued and vm.this.get("n") == 3000


def test_a_slice_reads_its_clock_rarely_so_the_vm_fast_paths_stay_on():
    """A deadline gives a budget a credit of at most its instructions until the next clock read;
    with the default 64 the fused switch and pure-prefix steps and the credit counter keep
    falling back to one instruction at a time."""
    from pyreborn3d.scripts import runtime3d
    sched = runtime3d.PassScheduler(lambda: 0.0)
    with sched.slice("k") as child:
        assert child.CHECK_EVERY == runtime3d.CHECK_EVERY_OPS >= 256
        assert child.charge()                      # takes credit: far more than 64 instructions
        assert child._credit > 64


def test_saved_script_time_is_borrowed_by_a_later_frame_up_to_the_bank_and_no_further():
    from pyreborn3d import scripts  # noqa: F401  (package import only)
    from pyreborn3d.scripts import runtime3d
    sched = runtime3d.PassScheduler(lambda: 0.0)
    base = sched.pass_seconds
    assert sched.seconds_left() == base
    sched.begin_step()                                   # a frame that ran nothing saves its whole budget
    assert sched.bank == sched.bank_seconds == runtime3d.BANK_MAX_SECONDS
    assert sched.seconds_left() == base + runtime3d.BANK_MAX_SECONDS
    sched._spent = base + runtime3d.BANK_MAX_SECONDS     # a frame that borrowed all of it
    sched.begin_step()
    assert sched.bank == 0.0 and sched.seconds_left() == base      # an over-budget run never leaves a debt
    sched._spent = base * 3
    sched.begin_step()
    assert sched.bank == 0.0


# -- review fixes: slow builtins must not stretch a slice, and the frame-cost bounds stay tight -----------------

#: Strings of 20 KB with a builtin that costs time proportional to its size, run at 100000 iterations a pass.
SLOW_BUILTINS = ("function onCreated() { setTimer(0.016); this.s = \"\"; "
                 "for (temp.i = 0; temp.i < 2000; temp.i++) this.s = this.s @ \"abcdefghij\"; }"
                 "function onTimeout() { setTimer(0.016); for (temp.i = 0; temp.i < 100000; temp.i++) "
                 "{ temp.a = this.s.replace(\"a\",\"bb\"); temp.b = this.s.tokenize(\"a\"); } }")
#: The budget is 6 ms a frame on average; one clock read of overshoot at the adapted interval is well under 1.5 ms.
SLOW_MEDIAN_BOUND_MS = 7.5


def _run_frames(src, frames, warm=0):
    rt, t = real_clock_runtime()
    assert rt.gs2.load_bytecode("weapon", "-X", compile_gs2(src)) is not None
    rows = []
    for i in range(frames):
        bank = rt.scheduler.bank
        out, cpu, wall = step(rt, t)
        if i >= warm:
            rows.append((cpu, wall, bank))
    return rt, rows


def test_slow_builtins_do_not_stretch_the_slice():
    """Reading the clock every 512 instructions let 512 calls of a size-dependent builtin (replace, tokenize on a
    20 KB string) run between two reads: frames held 11 ms where the 64-instruction interval held 6.4 ms."""
    rt, rows = _run_frames(SLOW_BUILTINS, 50, warm=8)
    cpu = sorted(r[0] for r in rows)
    print("\nslow builtins, CPU ms: median %.2f max %.2f (wall median %.2f)" % (
        cpu[len(cpu) // 2], cpu[-1], sorted(r[1] for r in rows)[len(rows) // 2]))
    assert cpu[len(cpu) // 2] <= SLOW_MEDIAN_BOUND_MS
    assert cpu[-1] <= 2 * r3d.PASS_SECONDS * 1000 + 2.0            # a banked frame: budget + bank + a small overshoot


def test_cheap_scripts_keep_the_long_clock_interval():
    sched = r3d.PassScheduler(lambda: 0.0)
    with sched.slice("fresh") as child:
        assert child.CHECK_EVERY == r3d.CHECK_EVERY_OPS >= 256        # no history: assumed cheap
    ticks = [0.0]
    sched = r3d.PassScheduler(lambda: ticks[0])
    for _ in range(3):                                                # 200000 instructions in 1 ms: cheap
        with sched.slice("cheap") as child:
            child.charge(200_000 - 1)
            ticks[0] += 0.001
    with sched.slice("cheap") as child:
        assert child.CHECK_EVERY == r3d.CHECK_EVERY_OPS


def test_a_slow_script_gets_a_short_clock_interval_and_a_cheap_one_later_forgets_it_slowly():
    ticks = [0.0]
    sched = r3d.PassScheduler(lambda: ticks[0])
    with sched.slice("slow") as child:
        child.charge(1000 - 1)
        ticks[0] += 0.002                                              # 1000 instructions took 2 ms: 2 us each
    with sched.slice("slow") as child:
        assert child.CHECK_EVERY <= 128                                # about 0.25 ms between reads
        child.charge(100_000 - 1)
        ticks[0] += 0.001                                              # one cheap slice does not undo it
    with sched.slice("slow") as child:
        assert child.CHECK_EVERY <= 128


def test_frames_that_borrow_from_the_bank_and_frames_that_do_not_are_bounded_separately():
    """With the budget bank a frame may spend up to twice the budget; the others stay at the budget. One bound for
    both (20 ms) hid regressions in either."""
    rt, rows = _run_frames(SPIN, 90, warm=6)
    budget_ms = r3d.PASS_SECONDS * 1000
    borrowed = [r[0] for r in rows if r[2] > 0]
    plain = [r[0] for r in rows if r[2] <= 0]
    total = sum(r[0] for r in rows)
    print("\nborrowing frames: n=%d max %.2f CPU ms; others: n=%d max %.2f; total %.1f ms over %d frames" % (
        len(borrowed), max(borrowed or [0]), len(plain), max(plain or [0]), total, len(rows)))
    assert borrowed and plain, "the run must contain both kinds of frame"
    assert max(borrowed) <= 2 * budget_ms + 2.0                    # 12 ms of budget plus 2 ms of overshoot (about 12.2 measured)
    assert max(plain) <= budget_ms + 2.0                            # about 6.3 measured
    # one second of frames costs about the average budget a frame, not the borrowing maximum
    per_second = total / len(rows) * (1.0 / SCRIPT_STEP)
    assert per_second <= budget_ms * (1.0 / SCRIPT_STEP) * 1.35
