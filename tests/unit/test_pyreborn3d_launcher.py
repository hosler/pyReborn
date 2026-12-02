"""The 3D launcher's logic: filtering, validation of untrusted list entries, key handling as data, connection
progress verdicts, the preferences file, and that importing the package stays light."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pyreborn3d import launcher as L
from pyreborn3d import launcher_prefs as LP
from pyreborn3d.launcher import Key


def entry(name="Realm", prefix="3 ", players=3, ip="203.0.113.7", port=14950, desc="a world"):
    return SimpleNamespace(name=name, type_prefix=prefix, player_count=players, ip=ip, port=port, description=desc,
                           display_name=prefix + name)


def launcher(**kw):
    kw.setdefault("account", "alice")
    kw.setdefault("password", "pw")
    return L.Launcher(LP.LauncherPrefs(), **kw)


def types(effects):
    return [type(e).__name__ for e in effects]


def labels(view):
    return [r.label for r in view.rows]


# -- list filtering ------------------------------------------------------------------------------------------

def test_only_3d_entries_listed_by_default_and_others_greyed_on_request():
    la = launcher()
    la.set_servers([entry("Three"), entry("Plain", prefix="", players=9), entry("Gold", prefix="P ", players=1)])
    assert "Three" in labels(la.view()) and "Plain" not in labels(la.view())
    la.handle(Key(L.SHOW_ALL))
    v = la.view()
    assert {"Three", "Plain", "Gold"} <= set(labels(v))
    assert [r.dim for r in v.rows if r.label in ("Plain", "Gold")] == [True, True]
    assert not [r for r in v.rows if r.label == "Three"][0].dim


def test_a_non_3d_row_cannot_be_joined():
    la = launcher()
    la.set_servers([entry("Plain", prefix="", players=9)])
    la.handle(Key(L.SHOW_ALL))
    _select(la, "Plain")
    assert la.handle(Key(L.SELECT)) == []
    assert la.mode == L.Mode.LIST and "not a 3D server" in la.note


def _select(la, label):
    for _ in range(40):
        v = la.view()
        if [r for r in v.rows if r.selected and r.label == label]:
            return
        la.handle(Key(L.DOWN))
    raise AssertionError("row %r never selected" % label)


def test_rows_show_name_players_and_address_sorted_by_players():
    la = launcher()
    la.set_servers([entry("Small", players=1, ip="198.51.100.1", port=1), entry("Big", players=20)])
    rows = [r for r in la.view().rows if r.label in ("Small", "Big")]
    assert [r.label for r in rows] == ["Big", "Small"]
    assert "20 players" in rows[0].detail and "203.0.113.7:14950" in rows[0].detail
    assert "1 player " in rows[1].detail


# -- untrusted list data ------------------------------------------------------------------------------------

def test_names_and_descriptions_are_cleaned_and_capped():
    nasty = "A\x00B\x1b[31m\nC" + "x" * 500
    rows = L.rows_from_servers([entry(nasty, desc="d\x07" + "y" * 500)])
    assert len(rows) == 1
    assert all(c.isprintable() for c in rows[0].name + rows[0].description)
    assert len(rows[0].name) <= 64 and len(rows[0].description) <= L.DESCRIPTION_MAX


@pytest.mark.parametrize("ip,port", [("", 1), ("bad host", 1), ("a/b", 1), ("-x.com", 1), ("1.2.3.4", 0),
                                      ("1.2.3.4", 70000), ("1.2.3.4", True), ("exaémple.com", 5), ("a" * 300, 5),
                                      ("host:80", 5), ("http://h", 5)])
def test_invalid_hosts_and_ports_are_dropped(ip, port):
    assert L.rows_from_servers([entry(ip=ip, port=port)]) == []


@pytest.mark.parametrize("host", ["127.0.0.1", "example.com", "a-b.example.org", "::1", "localhost", "h.example.com."])
def test_valid_hosts(host):
    assert L.valid_host(host)


def test_entries_are_capped_and_garbage_entries_skipped():
    many = [entry("S%d" % i, ip="10.0.0.%d" % (i % 250 + 1), port=1 + i) for i in range(L.MAX_SERVERS * 3)]
    rows = L.rows_from_servers(many + [object(), None])
    assert len(rows) == L.MAX_SERVERS
    assert L.rows_from_servers(None) == []


def test_list_arriving_never_connects():
    la = launcher()
    assert types(la.start()) == ["Fetch"]
    la.set_servers([entry()])
    assert la.mode == L.Mode.LIST


# -- navigation and connecting -------------------------------------------------------------------------------

def test_local_row_prefilled_and_connects_with_saved_account():
    la = launcher()
    v = la.view()
    assert any(r.label == "Local" and r.detail.startswith("127.0.0.1:14950") for r in v.rows)
    _select(la, "Local")
    effects = la.handle(Key(L.SELECT))
    assert types(effects) == ["Connect"]
    c = effects[0]
    assert (c.target.host, c.target.port, c.account, c.password) == ("127.0.0.1", 14950, "alice", "pw")
    assert la.mode == L.Mode.CONNECTING


def test_selection_wraps_and_skips_headers():
    la = launcher()
    la.set_servers([entry()])
    first = [r.label for r in la.view().rows if r.selected]
    la.handle(Key(L.UP))
    last = [r.label for r in la.view().rows if r.selected]
    assert first == ["Server shaders"] and last == ["Realm"]
    la.handle(Key(L.DOWN))
    assert [r.label for r in la.view().rows if r.selected] == first


def test_shaders_toggle_defaults_off_warns_and_resets_per_connection():
    la = launcher()
    assert la.shaders is False
    assert "Server shaders: off" in la.view().warning
    la.handle(Key(L.SELECT))                       # the first row is the toggle
    assert la.shaders is True
    assert "compile" in la.view().warning
    _select(la, "Local")
    c = la.handle(Key(L.SELECT))[0]
    assert c.target.shaders is True
    assert la.shaders is False                     # per connection


def test_direct_form_edits_validates_and_connects():
    la = launcher()
    _select(la, "Direct connect...")
    la.handle(Key(L.SELECT))
    assert la.mode == L.Mode.FORM
    for _ in range(len("127.0.0.1")):
        la.handle(Key(L.BACKSPACE))
    for c in "198.51.100.2":
        la.handle(Key(L.CHAR, c))
    la.handle(Key(L.DOWN))
    for _ in range(5):
        la.handle(Key(L.BACKSPACE))
    for c in "1x2y3":
        la.handle(Key(L.CHAR, c))                  # letters are ignored in the port field
    la.handle(Key(L.DOWN))
    la.handle(Key(L.SELECT))                       # tick UDP only
    la.handle(Key(L.DOWN))
    effects = la.handle(Key(L.SELECT))
    assert types(effects) == ["SavePrefs", "Connect"]
    t = effects[1].target
    assert (t.host, t.port, t.udp_only) == ("198.51.100.2", 123, True)
    assert la.prefs.direct_host == "198.51.100.2" and la.prefs.direct_port == 123


def test_direct_form_rejects_a_bad_host_and_a_bad_port():
    la = launcher()
    _select(la, "Direct connect...")
    la.handle(Key(L.SELECT))
    la.handle(Key(L.CHAR, " "))                    # spaces never enter a host
    assert la._fields[0].value == "127.0.0.1"
    la.handle(Key(L.CHAR, "/"))
    la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN))
    assert la.handle(Key(L.SELECT)) == [] and "host" in la.note.lower()
    la.handle(Key(L.UP)); la.handle(Key(L.UP)); la.handle(Key(L.UP))
    la.handle(Key(L.BACKSPACE))
    la.handle(Key(L.DOWN))
    for _ in range(5):
        la.handle(Key(L.BACKSPACE))
    la.handle(Key(L.CHAR, "0"))
    la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN))
    assert la.handle(Key(L.SELECT)) == [] and "port" in la.note.lower()
    assert la.mode == L.Mode.FORM
    assert la.handle(Key(L.BACK)) == [] and la.mode == L.Mode.LIST


def test_without_credentials_the_entry_opens_masks_and_keeps_them_in_memory():
    la = L.Launcher(LP.LauncherPrefs())
    assert la.start() == [] and la.mode == L.Mode.CREDENTIALS
    for c in "bob":
        la.handle(Key(L.CHAR, c))
    la.handle(Key(L.DOWN))
    for c in "s3 cret":
        la.handle(Key(L.CHAR, c))
    view = la.view()
    pw = [r for r in view.rows if r.label == "Password"][0]
    assert "s3 cret" not in pw.detail and pw.detail.startswith("*" * 7)
    la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN))
    effects = la.handle(Key(L.SELECT))
    assert types(effects) == ["Fetch"]            # not remembered: no SaveCredentials
    assert (effects[0].account, effects[0].password) == ("bob", "s3 cret")


def test_remember_emits_save_credentials_only_when_ticked():
    la = L.Launcher(LP.LauncherPrefs())
    la.start()
    la.handle(Key(L.CHAR, "z"))
    la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN))
    la.handle(Key(L.SELECT))                      # tick remember
    la.handle(Key(L.DOWN))
    assert types(la.handle(Key(L.SELECT))) == ["SaveCredentials", "Fetch"]


def test_credentials_entry_can_be_skipped_and_connect_asks_for_them():
    la = L.Launcher(LP.LauncherPrefs())
    la.start()
    la.handle(Key(L.BACK))
    assert la.mode == L.Mode.LIST and "no account" in la.list_status
    _select(la, "Local")
    assert la.handle(Key(L.SELECT)) == [] and la.mode == L.Mode.CREDENTIALS   # asks first, then connects
    la.handle(Key(L.CHAR, "q"))
    la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN)); la.handle(Key(L.DOWN))
    effects = la.handle(Key(L.SELECT))
    assert types(effects) == ["Connect"] and effects[0].account == "q"


def test_udp_only_needs_no_account():
    la = L.Launcher(LP.LauncherPrefs(), local_udp_only=True)
    _select(la, "Local")
    assert types(la.handle(Key(L.SELECT))) == ["Connect"]


def test_escape_while_connecting_cancels_and_error_returns_to_the_list():
    la = launcher()
    _select(la, "Local")
    la.handle(Key(L.SELECT))
    assert types(la.handle(Key(L.BACK))) == ["Cancel"] and la.mode == L.Mode.LIST
    _select(la, "Local")
    la.handle(Key(L.SELECT))
    la.update_progress(L.Progress(tcp="failed", failure="tcp connect failed"))
    assert la.mode == L.Mode.ERROR and "Could not reach 127.0.0.1:14950" in la.error
    la.handle(Key(L.SELECT))
    assert la.mode == L.Mode.LIST


def test_char_shortcuts_on_the_list():
    la = launcher()
    la.set_servers([entry("Plain", prefix="")])
    la.handle(Key(L.CHAR, "h"))
    assert la.show_all
    assert types(la.handle(Key(L.CHAR, "r"))) == ["Fetch"]
    la.handle(Key(L.CHAR, "s"))
    assert la.shaders


def test_escape_on_the_list_quits_and_recent_remembers_five_most_recent_first():
    la = launcher()
    assert types(la.handle(Key(L.BACK))) == ["Quit"]
    for i in range(7):
        la.joined(L.Target("S%d" % i, "10.0.0.%d" % (i + 1), 14950))
    la.joined(L.Target("S5 again", "10.0.0.6", 14950))
    names = [r.name for r in la.prefs.recent]
    assert len(names) == 5 and names[0] == "S5 again" and "S5" not in names


# -- progress -------------------------------------------------------------------------------------------------

def test_progress_steps_and_enter_on_control_object():
    steps, verdict, _ = L.evaluate(L.Progress(tcp="running"))
    assert steps == [L.ACTIVE, L.TODO, L.TODO, L.TODO] and verdict == "wait"
    steps, verdict, _ = L.evaluate(L.Progress(tcp="ok", link_connected=True, objects=4))
    assert steps == [L.DONE, L.DONE, L.DONE, L.ACTIVE] and verdict == "wait"
    steps, verdict, _ = L.evaluate(L.Progress(tcp="ok", link_connected=True, objects=4, control=True))
    assert steps == [L.DONE] * 4 and verdict == "enter"


def test_ghosts_without_control_enter_after_the_settle_time_and_udp_only_skips_login():
    p = L.Progress(udp_only=True, link_connected=True, objects=3, settled_for=L.SETTLE_S)
    assert L.evaluate(p)[1] == "enter"
    assert L.evaluate(L.Progress(udp_only=True))[0][0] == L.DONE


def test_link_timeout_and_close_are_errors_with_a_failed_step():
    steps, verdict, why = L.evaluate(L.Progress(tcp="ok", elapsed=31.0))
    assert (verdict, why, steps[1]) == ("error", "timeout", L.FAILED)
    steps, verdict, why = L.evaluate(L.Progress(tcp="ok", link_connected=True, link_closed=True))
    assert (verdict, why) == ("error", "closed")


def test_error_messages_are_readable():
    la = launcher()
    la.target = L.Target("x", "h.example.com", 14950)
    la.mode = L.Mode.CONNECTING
    la.update_progress(L.Progress(tcp="ok", elapsed=31, udp_port=14951))
    assert "Link timeout" in la.error and "14951" in la.error
    assert "already in use" in L.describe_failure("tcp login failed: Account already in use", "h", 1)
    assert "version" in L.describe_failure("tcp login failed: bad version", "h", 1).lower()
    la.mode = L.Mode.CONNECTING
    la.update_progress(L.Progress(tcp="ok", link_connected=True, link_closed=True, closed_reason="kicked\x00 by admin"))
    assert la.error == "The server closed the link: kicked by admin"


def test_enter_effect_names_the_target():
    la = launcher()
    _select(la, "Local")
    la.handle(Key(L.SELECT))
    out = la.update_progress(L.Progress(tcp="ok", link_connected=True, objects=1, control=True))
    assert types(out) == ["Enter"] and out[0].target.port == 14950


# -- gamepad and leave --------------------------------------------------------------------------------------

def pad(buttons=(), lx=0.0, ly=0.0):
    b = [0] * 15
    for i in buttons:
        b[i] = 1
    return SimpleNamespace(axes=(lx, ly, 0.0, 0.0, -1.0, -1.0), buttons=tuple(b))


def test_pad_dpad_stick_and_buttons_make_keys():
    nav = L.PadNavigator()
    assert nav.poll(pad(), 0.0) == []
    assert nav.poll(pad([13]), 0.0) == [Key(L.DOWN)]            # D-pad down fires at once
    assert nav.poll(pad([13]), 0.1) == []                       # then waits for the repeat delay
    assert nav.poll(pad([13]), 0.5) == [Key(L.DOWN)]
    assert nav.poll(pad(), 0.6) == []
    assert nav.poll(pad(ly=-0.9), 0.7) == [Key(L.UP)]           # the stick works the same
    assert nav.poll(pad(), 0.8) == []
    assert nav.poll(pad([0]), 0.9) == [Key(L.SELECT)]           # Cross
    assert nav.poll(pad([0]), 1.0) == []                        # not again while held
    assert nav.poll(pad(), 1.1) == []
    assert nav.poll(pad([1]), 1.2) == [Key(L.BACK)]             # Circle
    assert nav.poll(pad([3]), 1.4) == [Key(L.SHOW_ALL)]


def test_a_button_already_down_when_the_pad_appears_does_not_fire():
    nav = L.PadNavigator()
    assert nav.poll(pad([0, 13]), 0.0) == []
    assert nav.poll(None, 0.1) == []


def test_options_held_leaves_once():
    hold = L.HoldButton(1.0)
    fired = [hold.update(True, 0.25) for _ in range(8)]
    assert fired == [False, False, False, True, False, False, False, False]
    assert hold.update(False, 0.1) is False
    assert [hold.update(True, 0.5), hold.update(True, 0.5)] == [False, True]


def test_ctrl_l_chord():
    assert L.is_leave_chord(76, 2, 76, 2) and not L.is_leave_chord(76, 0, 76, 2) and not L.is_leave_chord(77, 2, 76, 2)


# -- the preferences file --------------------------------------------------------------------------------------

def test_prefs_file_is_0600_holds_no_secrets_and_round_trips(tmp_path):
    path = tmp_path / "sub" / "launcher.json"
    p = LP.LauncherPrefs(direct_host="198.51.100.9", direct_port=1234, direct_udp_only=True)
    p.remember(LP.Recent("Realm", "203.0.113.7", 14950))
    assert LP.save(p, path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    text = path.read_text()
    assert "password" not in text and "account" not in text
    back = LP.load(path)
    assert back.recent == p.recent and (back.direct_host, back.direct_port, back.direct_udp_only) == (
        "198.51.100.9", 1234, True)


def test_prefs_file_is_untrusted(tmp_path):
    path = tmp_path / "launcher.json"
    path.write_text(json.dumps({"recent": [{"name": "ok", "host": "a.b", "port": 5}, {"host": "bad host", "port": 5},
                                           {"host": "x.y", "port": 99999}, 7, {"host": "x.y", "port": "5"}],
                                "direct": {"host": "no/slash", "port": -1}}))
    p = LP.load(path)
    assert [r.host for r in p.recent] == ["a.b"] and (p.direct_host, p.direct_port) == ("127.0.0.1", 14950)
    path.write_text("{not json")
    assert LP.load(path).recent == []
    assert LP.load(tmp_path / "missing.json").recent == []
    path.write_text("x" * (LP.FILE_LIMIT + 5))
    assert LP.load(path).recent == []


def test_prefs_path_follows_xdg_config_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert LP.prefs_path() == tmp_path / "pyreborn3d" / "launcher.json"


def test_importing_the_package_and_the_launcher_pulls_no_graphics():
    code = ("import sys, pyreborn3d, pyreborn3d.launcher, pyreborn3d.launcher_prefs;"
            "bad=[m for m in ('numpy','pygame','moderngl','glfw','OpenGL') if m in sys.modules];"
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


# -- the app layer's effect handling (fake session, fake list server: no sockets, no GL) --------------------------

class FakeSession:
    def __init__(self, ok=True, failure=""):
        self._ok, self.failure = ok, failure
        self.world = SimpleNamespace(objects={}, terrain=SimpleNamespace(chunk_count=0))
        self.event_counts, self.finished, self.closed_reason = {}, False, ""
        self.control_seen = self.camera_seen = False
        self.udp_port = 14951
        self.closed = 0
        self.scripts_started = 0

    def open(self):
        return self._ok

    def step(self):
        pass

    def close(self):
        self.closed += 1

    def start_scripts(self):
        self.scripts_started += 1


def make_core(tmp_path, sessions, fetch=None, account="alice"):
    from pyreborn3d import launcher_app as A
    args = SimpleNamespace(host=None, port=None, udp_only=False, server_shaders=False, no_scripts=False, timeout=30.0,
                           no_terrain_cache=True)
    saved = []
    la = L.Launcher(LP.LauncherPrefs(), account, "pw", list_server="ls.example")
    core = A.LauncherCore(args, la, "ls.example", 14922, fetch=fetch or (lambda *a: ([], "")),
                          store_path=tmp_path / "launcher.json", credential_saver=lambda a, p: saved.append((a, p)),
                          session_factory=lambda ns, acct, pw, t0: sessions.pop(0))
    return core, saved


def wait_for(cond, timeout=5.0):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_core_fetches_the_list_but_connects_only_on_selection(tmp_path):
    calls = []
    core, _ = make_core(tmp_path, [], fetch=lambda h, p, a, pw: (calls.append((h, p, a)) or ([entry("Three")], "")))
    core.start()
    assert wait_for(lambda: core.listing.result is not None)
    core.tick(0.0)
    assert calls == [("ls.example", 14922, "alice")]
    assert any(r.label == "Three" for r in core.launcher.view().rows)
    assert core.job is None and core.launcher.mode == L.Mode.LIST       # nothing was connected to


def test_core_list_error_is_shown_not_raised(tmp_path):
    core, _ = make_core(tmp_path, [], fetch=lambda *a: ([], "Failed to connect to listserver"))
    core.start()
    wait_for(lambda: core.listing.result is not None)
    core.tick(0.0)
    assert "Failed to connect" in core.launcher.list_status


def test_core_connect_enter_and_leave_rejoin_use_fresh_sessions(tmp_path):
    first, second = FakeSession(), FakeSession()
    core, _ = make_core(tmp_path, [first, second])
    core.launcher.fetch_list = False
    core.start()
    for visit, sess in enumerate((first, second)):
        _select(core.launcher, "Local")
        core.feed(Key(L.SELECT))
        assert wait_for(lambda: core.job.done)
        sess.control_seen, sess.event_counts = True, {"Connected": 1}
        sess.world.objects = {1: object()}
        core.tick(100.0 + visit)
        target, got = core.take_entered()
        assert got is sess and target.port == 14950
        core._run(core.launcher.joined(target))
        got.close()
        core.launcher.returned("left")
        assert core.job is None and core.launcher.mode == L.Mode.LIST
    assert first is not second and first.closed == 1 and second.closed == 1
    assert [r.host for r in LP.load(tmp_path / "launcher.json").recent] == ["127.0.0.1"]


def test_core_connect_failure_shows_a_readable_error_and_closes_the_session(tmp_path):
    bad = FakeSession(ok=False, failure="tcp connect failed")
    core, _ = make_core(tmp_path, [bad])
    core.launcher.fetch_list = False
    _select(core.launcher, "Local")
    core.feed(Key(L.SELECT))
    assert wait_for(lambda: core.job.done)
    core.tick(1.0)
    assert core.launcher.mode == L.Mode.ERROR and "Could not reach" in core.launcher.error
    core.tick(2.0)
    assert bad.closed == 1 and core.orphans == []


def test_core_cancel_closes_the_session_once_its_thread_finishes(tmp_path):
    s = FakeSession()
    core, _ = make_core(tmp_path, [s])
    _select(core.launcher, "Local")
    core.feed(Key(L.SELECT))
    core.feed(Key(L.BACK))
    assert wait_for(lambda: core.orphans and core.orphans[0].done)
    core.tick(1.0)
    assert s.closed == 1 and core.job is None


def test_core_saves_credentials_only_through_the_saver(tmp_path):
    core, saved = make_core(tmp_path, [], account="")
    core.start()
    la = core.launcher
    core.feed(Key(L.CHAR, "z"))
    core.feed(Key(L.DOWN)); core.feed(Key(L.DOWN))
    core.feed(Key(L.SELECT)); core.feed(Key(L.DOWN)); core.feed(Key(L.SELECT))
    assert saved == [("z", "pw")] and la.mode == L.Mode.LIST
    assert not (tmp_path / "launcher.json").exists()          # the launcher's own file never sees the account


def test_connection_args_carry_the_per_connection_shader_choice():
    from pyreborn3d import launcher_app as A
    base = SimpleNamespace(host=None, port=None, udp_only=False, server_shaders=True)
    ns = A.connection_args(base, L.Target("x", "10.0.0.1", 99, True, False))
    assert (ns.host, ns.port, ns.udp_only, ns.server_shaders) == ("10.0.0.1", 99, True, False)
    assert base.host is None


def test_parse_steps():
    from pyreborn3d import launcher_app as A
    assert A.parse_steps("shot a; row Direct connect... ;;key select") == [("shot", "a"), ("row", "Direct connect..."),
                                                                          ("key", "select")]


def test_cli_without_a_port_but_with_a_host_is_an_error():
    from pyreborn3d import app
    with pytest.raises(SystemExit):
        app.main(["--host", "example.com"])


def test_refresh_while_a_list_request_is_in_flight_starts_no_second_request(tmp_path):
    import threading
    release = threading.Event()
    calls = []

    def slow_fetch(*a):
        calls.append(a)
        release.wait(5)
        return [], ""

    core, _saved = make_core(tmp_path, [], fetch=slow_fetch)
    try:
        core.start()
        assert wait_for(lambda: len(calls) == 1)
        for _ in range(5):
            core.feed(Key(L.REFRESH))
        assert len(calls) == 1
        release.set()
        assert wait_for(lambda: (core.tick(0.0), core.listing is None)[1])
        core.feed(Key(L.REFRESH))              # the answer is in: refresh asks again
        assert wait_for(lambda: len(calls) == 2)
    finally:
        release.set()


def test_whitespace_only_or_padded_server_names_cannot_make_a_blank_row():
    rows = L.rows_from_servers([entry(name=" " * 40), entry(name="    Realm   Two  ", ip="203.0.113.8"),
                                entry(name="​‮ ", ip="203.0.113.9")])
    names = sorted(r.name for r in rows)
    assert names == ["(unnamed)", "(unnamed)", "Realm Two"]
