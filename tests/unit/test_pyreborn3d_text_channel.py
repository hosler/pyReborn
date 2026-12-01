"""Server flags and trigger lines from the 3D link's text channel, built with the codec's own builders."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '../..'))

import pytest  # noqa: E402
from reborn_protocol.link3d import textproto as tp  # noqa: E402

from pyreborn3d.scripts import runtime3d as r3  # noqa: E402

from .test_pyreborn3d_scripts_vm import load, make_runtime, run  # noqa: E402

LISTENER = """
function onCreated() { this.hits = 0; this.args = ""; }
function onActionClientSide(a, b, c) { this.hits++; this.args = a @ "|" @ b @ "|" @ c; }
"""


def server_flags(rt):
    return rt.gs1._shared["server"]


def client_flags(rt):
    return rt.gs1._shared["client"]


def test_set_and_unset_reach_the_scopes_the_tcp_flags_use():
    rt, _t = make_runtime()
    rt.on_text_message(tp.build_set("serverr.mood", "calm"))
    rt.on_text_message(tp.build_set("clientr.pet", "owl"))
    rt.on_text_message(tp.build_set("server.lamp"))
    assert server_flags(rt).get("serverr.mood") == "calm" or server_flags(rt).get("mood") == "calm"
    assert client_flags(rt).get("pet") == "owl"
    assert "lamp" in server_flags(rt) or server_flags(rt).get("lamp") == ""
    rt.on_text_message(tp.build_unset("clientr.pet"))
    assert "pet" not in client_flags(rt)
    assert rt.text_flags_set == 3 and rt.text_flags_unset == 1


def test_flag_lines_of_an_events_message_set_flags():
    rt, _t = make_runtime()
    rt.on_text_message(tp.build_server_events([tp.ServerFlagLine("serverr.a=1"), tp.ServerFlagLine("serverr.b=two")]))
    assert server_flags(rt).get("serverr.a") == "1" or server_flags(rt).get("a") == "1"
    assert rt.text_flags_set == 2


def test_flag_bounds_refuse_and_do_not_cut():
    rt, _t = make_runtime()
    big = b"serverr.big=" + b"x" * (r3.TEXT_FLAG_VALUE_MAX + 1)      # a server's own bytes: the builder stops at 255
    rt.on_text_message(tp.WireText("", "set", "", big))
    assert rt.text_flags_set == 0 and rt.text_flags_refused == 1
    rt.on_text_message(tp.WireText("", "set", "", b"serverr.edge=" + b"x" * r3.TEXT_FLAG_VALUE_MAX))
    assert rt.text_flags_set == 1
    rt.on_text_message(tp.WireText("", "set", "", b"n" * (r3.TEXT_FLAG_NAME_MAX + 1) + b"=1"))
    assert rt.text_flags_set == 1 and rt.text_flags_refused == 1 and rt.text_lines_refused == 1   # the codec refuses it


def test_distinct_flag_names_are_capped_and_unset_frees_a_slot():
    rt, _t = make_runtime()
    for i in range(r3.TEXT_FLAGS_MAX + 5):
        rt.on_text_message(tp.build_set("serverr.f%d" % i, "1"))
    assert rt.text_flags_set == r3.TEXT_FLAGS_MAX and rt.text_flags_refused == 5
    rt.on_text_message(tp.build_set("serverr.f0", "2"))            # a known name still updates
    assert rt.text_flags_set == r3.TEXT_FLAGS_MAX + 1
    rt.on_text_message(tp.build_unset("serverr.f1"))
    rt.on_text_message(tp.build_set("serverr.fresh", "1"))
    assert rt.text_flags_refused == 5


def test_malformed_and_unaddressed_flag_messages_are_counted_not_raised():
    rt, _t = make_runtime()
    rt.on_text_message(tp.WireText("", "set", "", b"bad name,=1"))
    rt.on_text_message(tp.WireText("", "set", "", b"\x01\x02"))
    assert rt.text_flags_set == 0 and rt.text_lines_refused == 2
    rt.on_text_message(tp.WireText("lamp", "set", "", b"serverr.x=1"))   # s1 set: text for a weapon, not a flag
    assert rt.text_flags_set == 0


def test_a_trigger_line_runs_the_named_weapons_clientside_action_event():
    rt, t = make_runtime()
    vm = load(rt, "-Listen", LISTENER)
    load(rt, "-Other", LISTENER)
    run(rt, t, 1)
    rt.on_text_message(tp.build_server_events([tp.ServerTriggerLine("-Listen", "weapon", "ping", "7,8")]))
    run(rt, t, 1)
    assert vm.this.get("hits") == 1 and vm.this.get("args") == "ping|7|8"
    assert rt.gs2.vms["weapon"]["-other"].this.get("hits") == 0     # only the addressed weapon
    assert rt.text_triggers == 1


def test_trigger_matches_the_tcp_entry():
    """The same CSV through the TCP entry gives the same event and arguments."""
    rt, t = make_runtime()
    vm = load(rt, "-Listen", LISTENER)
    run(rt, t, 1)
    rt.gs2.handle_triggeraction("clientside,-Listen,ping,7,8")
    run(rt, t, 1)
    assert vm.this.get("args") == "ping|7|8"


def test_a_weapon_that_is_not_loaded_and_other_kinds_are_not_addressed():
    rt, t = make_runtime()
    vm = load(rt, "-Listen", LISTENER)
    run(rt, t, 1)
    rt.on_text_message(tp.build_server_events([
        tp.ServerTriggerLine("-Missing", "weapon", "ping"),
        tp.ServerTriggerLine("-Listen", "gui", "ping"),
        tp.ServerTriggerLine("-Listen", "npc", "ping"),
        tp.ServerTriggerLine("-Listen", "rc", "ping"),
        tp.ServerTriggerLine("-Listen", "torque", "ping")]))
    run(rt, t, 1)
    assert vm.this.get("hits") == 0 and rt.text_triggers == 0 and rt.text_triggers_refused == 5


def test_trigger_rate_is_bounded_and_refills():
    rt, t = make_runtime()
    vm = load(rt, "-Listen", LISTENER)
    run(rt, t, 1)
    burst = int(r3.TEXT_TRIGGERS_PER_SECOND)
    lines = [tp.ServerTriggerLine("-Listen", "weapon", "n%d" % i) for i in range(burst + 10)]
    for k in range(0, len(lines), 30):
        rt.on_text_message(tp.build_server_events(lines[k:k + 30]))
    assert rt.text_triggers == burst and rt.text_triggers_refused == 10
    t[0] += 1.0
    rt.on_text_message(tp.build_server_events([tp.ServerTriggerLine("-Listen", "weapon", "again")]))
    assert rt.text_triggers == burst + 1
    assert vm is rt.gs2.vms["weapon"]["-listen"]


def test_one_message_reads_at_most_the_line_cap():
    rt, t = make_runtime()
    load(rt, "-Listen", LISTENER)
    lines = [tp.ServerFlagLine("serverr.l%d=1" % i) for i in range(r3.TEXT_LINES_PER_MESSAGE + 20)]
    rt.on_text_message(tp.build_server_events(lines))
    assert rt.text_flags_set == r3.TEXT_LINES_PER_MESSAGE and rt.text_lines_refused == 20


def test_a_flag_over_both_paths_is_applied_once_in_the_window():
    rt, t = make_runtime()
    seen = []
    real = rt.gs1.recv_flag
    rt.gs1.recv_flag = lambda n, v: (seen.append((n, v)), real(n, v))[1]
    rt.receive_flag("serverr.x", "1")                                  # the TCP copy
    rt.on_text_message(tp.build_set("serverr.x", "1"))                 # the text copy, same moment
    assert seen == [("serverr.x", "1")] and rt.recent.dropped == 1
    rt.on_text_message(tp.build_set("serverr.x", "1"))                 # the same path again: a real repeat
    assert len(seen) == 2
    t[0] += r3.DUPLICATE_WINDOW_S + 0.1
    rt.receive_flag("serverr.x", "1")                                  # the other path, window over
    assert len(seen) == 3
    rt.receive_flag("serverr.x", "2")                                  # a different value is not a copy
    rt.on_text_message(tp.build_set("serverr.x", "3"))
    assert len(seen) == 5


def test_a_trigger_over_both_paths_runs_the_handler_once():
    rt, t = make_runtime()
    vm = load(rt, "-Listen", LISTENER)
    run(rt, t, 1)
    for first_tcp in (True, False):
        before = vm.this.get("hits")
        line = tp.build_server_events([tp.ServerTriggerLine("-Listen", "weapon", "ping", "1,2")])
        if first_tcp:
            rt.gs2.handle_triggeraction("clientside,-Listen,ping,1,2")
            rt.on_text_message(line)
        else:
            rt.on_text_message(line)
            rt.gs2.handle_triggeraction("clientside,-Listen,ping,1,2")
        run(rt, t, 1)
        assert vm.this.get("hits") == before + 1
        t[0] += 1.0
    # two such pairs back to back pair up one for one
    for _ in range(2):
        rt.gs2.handle_triggeraction("clientside,-Listen,ping,1,2")
        rt.on_text_message(tp.build_server_events([tp.ServerTriggerLine("-Listen", "weapon", "ping", "1,2")]))
    run(rt, t, 1)
    assert vm.this.get("hits") == 4


def test_recent_copies_table_is_bounded():
    now = [0.0]
    rc = r3.RecentCopies(lambda: now[0], window=1.0, cap=8)
    for i in range(100):
        rc.duplicate(("flag", str(i), ""), "tcp")
    assert len(rc._seen) <= 8


@pytest.mark.parametrize("kind", ["addnpc", "rpg", "deleteweapon", "bogus"])
def test_other_kinds_still_change_nothing_here(kind):
    rt, _t = make_runtime()
    rt.on_text_message(tp.WireText("", kind, "x", b"data"))
    assert rt.text_flags_set == 0 and rt.text_triggers == 0


# -- review fixes: name slots are released on every delete path, and flag lines are rate limited -------------------

def test_a_flag_deleted_over_the_tcp_path_frees_its_name_slot():
    """The 256-name cap counted names that were later deleted, so flags could be refused for the rest of the session."""
    rt, t = make_runtime()
    for i in range(r3.TEXT_FLAGS_MAX):
        rt.on_text_message(tp.build_set("serverr.g%d" % i, "1"))
        t[0] += 0.05                                            # slowly enough that the rate limit never applies
    assert rt.text_flags_set == r3.TEXT_FLAGS_MAX
    rt.on_text_message(tp.build_set("serverr.one_too_many", "1"))
    assert rt.text_flags_refused == 1
    rt.receive_flag_del("serverr.g0")                           # the TCP flag-delete packet
    rt.on_text_message(tp.build_set("serverr.fresh", "1"))
    assert rt.text_flags_refused == 1 and rt.text_flags_set == r3.TEXT_FLAGS_MAX + 1
    assert len(rt._text_flags) == r3.TEXT_FLAGS_MAX


def test_a_flag_set_to_nothing_and_unset_lines_both_free_their_slot():
    rt, t = make_runtime()
    rt.on_text_message(tp.build_set("serverr.a", "1"))
    rt.on_text_message(tp.build_unset("serverr.a"))
    assert "serverr.a" not in rt._text_flags
    rt.on_text_message(tp.build_server_events([tp.ServerFlagLine("serverr.b=1")]))
    rt.receive_flag_del("serverr.b")
    assert "serverr.b" not in rt._text_flags


def test_flag_lines_are_rate_limited_like_triggers_and_refill():
    rt, t = make_runtime()
    burst = r3.TEXT_FLAG_BURST
    sent = 0
    for batch in range(burst // 30 + 3):
        lines = [tp.ServerFlagLine("serverr.r%d=1" % ((sent + i) % 200)) for i in range(30)]
        sent += 30
        rt.on_text_message(tp.build_server_events(lines))
    assert rt.text_flags_set + rt.text_flags_unset <= burst + 1
    assert rt.text_flags_refused >= sent - burst - 1
    refused = rt.text_flags_refused
    t[0] += 1.0                                                  # a second refills FLAGS_PER_SECOND tokens
    rt.on_text_message(tp.build_set("serverr.after", "1"))
    assert rt.text_flags_refused == refused and "serverr.after" in rt._text_flags


def test_the_unset_line_costs_a_token_too():
    rt, t = make_runtime()
    for _ in range(r3.TEXT_FLAG_BURST + 50):
        rt.on_text_message(tp.build_unset("serverr.x"))
    assert rt.text_flags_unset <= r3.TEXT_FLAG_BURST + 1 and rt.text_flags_refused >= 49
