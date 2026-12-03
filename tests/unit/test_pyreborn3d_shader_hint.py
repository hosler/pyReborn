"""The one-time hint for a server that sends shaders while server shaders are off, and the choice resolution the
app uses. The hint class is plain Python; the renderer tests skip without the GL group."""
import io
from types import SimpleNamespace

import pytest

from pyreborn3d import app
from pyreborn3d import launcher_prefs as LP


def test_hint_is_silent_until_a_shader_was_skipped():
    err = io.StringIO()
    hint = app.ShaderHint("203.0.113.7", 14950, err=err)
    assert hint.update(0, 1.0) == [] and hint.update(0, 2.0) == [] and err.getvalue() == ""


def test_hint_fires_once_on_stderr_and_shows_on_the_hud_for_a_few_seconds():
    err = io.StringIO()
    hint = app.ShaderHint("203.0.113.7", 14950, err=err)
    lines = hint.update(3, 10.0)
    assert len(lines) == 1 and "Ctrl+F4" in lines[0] and "off" in lines[0]
    text = err.getvalue()
    assert text.count("\n") == 1 and "203.0.113.7:14950" in text and app.SHADER_KEY in text and "--server-shaders" in text
    assert hint.update(5, 10.0 + app.SHADER_HINT_S - 0.1) == lines
    assert hint.update(9, 10.0 + app.SHADER_HINT_S) == []
    assert hint.update(9, 100.0) == [] and err.getvalue() == text          # never again this session


def test_hint_when_the_command_line_forces_off_names_that_flag_not_the_key():
    err = io.StringIO()
    hint = app.ShaderHint("h.example.com", 1, forced_off=True, err=err)
    line = hint.update(1, 0.0)[0]
    assert "--no-server-shaders" in line and app.SHADER_KEY not in line


def test_server_shaders_enabled_follows_flag_then_store_then_off(tmp_path):
    path = tmp_path / "launcher.json"
    args = SimpleNamespace(host="203.0.113.7", port=14950, server_shaders=None, launcher_prefs_file=path)
    assert app.server_shaders_enabled(args) is False                         # no file: off
    LP.store_shaders("203.0.113.7", 14950, True, path)
    assert app.server_shaders_enabled(args) is True
    args.server_shaders = False
    assert app.server_shaders_enabled(args) is False
    args.server_shaders, args.port = True, 1
    assert app.server_shaders_enabled(args) is True
    args.server_shaders = None
    assert app.server_shaders_enabled(args) is False                         # another port


def test_the_key_stores_by_connected_address_only(tmp_path):
    path = tmp_path / "launcher.json"
    args = SimpleNamespace(host="203.0.113.7", port=14950, server_shaders=None, launcher_prefs_file=path)
    renderer = SimpleNamespace(enable_server_shaders=lambda: None)
    app.allow_server_shaders(renderer, args)
    assert LP.load(path).shaders_on == ["203.0.113.7:14950"]


def test_renderer_counts_skipped_shader_pairs_only_while_off_and_the_key_turns_it_on():
    pytest.importorskip("numpy")
    pytest.importorskip("moderngl")
    from pyreborn3d import app as app_mod
    try:
        ctx = app_mod.standalone_context()
    except Exception as exc:
        pytest.skip("no GL context: %s" % exc)
    from pyreborn3d.render.renderer import Renderer
    from pyreborn3d.scripts.scene_overrides import ObjectOverride
    from pyreborn3d.world import WorldObject
    renderer = Renderer(ctx)
    try:
        obj = WorldObject(index=1, class_name="GameObject")
        ov = ObjectOverride()
        ov.shaders = {"vertexshader": "void main() {}", "pixelshader": "void main() {}"}
        renderer._overrides = SimpleNamespace(objects={1: ov})
        renderer._eff(obj)
        assert renderer.shader_pairs_skipped == 1
        renderer.enable_server_shaders()
        assert renderer.shader_cache is not None and renderer.object_shaders is not None
        renderer._effs = {}
        renderer._eff(obj)
        assert renderer.shader_pairs_skipped == 1                  # on now: nothing counted as skipped
        renderer.object_shaders = None
        renderer._effs = {}
        renderer._overrides = SimpleNamespace(objects={1: ObjectOverride()})
        renderer._eff(obj)
        assert renderer.shader_pairs_skipped == 1                  # an override with no shader never counts
    finally:
        renderer.release()


# -- the approval chord ----------------------------------------------------------------------------------------

PRESS, RELEASE, REPEAT = 1, 0, 2


def chord_setup(armed=True, flag_set=False, forced_off=False):
    err = io.StringIO()
    hint = app.ShaderHint("203.0.113.7", 14950, forced_off=forced_off, err=err)
    if armed:
        hint.update(1, 0.0)
    return hint, app.ApprovalChord(hint, flag_set), err


def f4(chord, ctrl, action, now=1.0, focus=False):
    return chord.key(True, ctrl, action, PRESS, RELEASE, focus, now)


def test_plain_f4_never_approves_and_is_not_swallowed():
    hint, chord, _ = chord_setup()
    for _ in range(3):
        assert f4(chord, False, PRESS) == (False, False)
        assert f4(chord, False, RELEASE) == (False, False)
    assert hint.prompt(1.0) == []


def test_ctrl_f4_press_repeat_and_release_are_all_swallowed_even_if_ctrl_goes_up_first():
    _hint, chord, _ = chord_setup()
    assert f4(chord, True, PRESS)[0] and f4(chord, True, REPEAT)[0]
    assert f4(chord, False, RELEASE) == (True, False)          # Ctrl released before F4
    assert f4(chord, False, RELEASE) == (False, False)         # a later stray release is not ours
    assert chord.key(False, True, PRESS, PRESS, RELEASE, False, 1.0) == (False, False)   # other keys untouched


def test_one_press_prompts_two_inside_the_window_approve_two_outside_do_not():
    hint, chord, err = chord_setup()
    err.truncate(0)
    err.seek(0)
    assert f4(chord, True, PRESS, 10.0) == (True, False)
    assert "203.0.113.7:14950" in hint.prompt(11.0)[0] and "Ctrl+F4 again" in hint.prompt(11.0)[0]
    assert "203.0.113.7:14950" in err.getvalue()
    assert hint.prompt(10.0 + app.SHADER_CONFIRM_S + 0.1) == []
    assert f4(chord, True, PRESS, 12.0) == (True, True)
    hint2, chord2, _ = chord_setup()
    f4(chord2, True, PRESS, 10.0)
    assert f4(chord2, True, PRESS, 10.0 + app.SHADER_CONFIRM_S + 1) == (True, False)     # a late press starts over
    assert f4(chord2, True, PRESS, 10.0 + app.SHADER_CONFIRM_S + 2) == (True, True)


def test_no_approval_before_a_pair_was_skipped():
    hint, chord, _ = chord_setup(armed=False)
    assert f4(chord, True, PRESS) == (True, False) and f4(chord, True, PRESS) == (True, False)
    assert hint.prompt(1.0) == []


@pytest.mark.parametrize("kw,focus", [({"flag_set": True}, False), ({"forced_off": True, "flag_set": True}, False),
                                      ({}, True)])
def test_the_chord_is_inert_with_a_flag_or_a_focused_text_field(kw, focus):
    hint, chord, _ = chord_setup(**kw)
    assert f4(chord, True, PRESS, 1.0, focus) == (True, False) and f4(chord, True, PRESS, 2.0, focus) == (True, False)


def test_the_prompt_shows_the_sanitised_dialled_address():
    hint = app.ShaderHint("evil\nhost\x1b[2J.example.com", 1, err=io.StringIO())
    hint.update(1, 0.0)
    hint.press(1.0)
    line = hint.prompt(1.0)[0]
    assert "\n" not in line and "\x1b" not in line and "Allow shaders from" in line


def test_no_hud_still_prints_the_stderr_hint():
    err = io.StringIO()
    hint = app.ShaderHint("203.0.113.7", 14950, err=err)
    hint.update(2, 0.0)            # the window and offscreen loops call update whatever --no-hud says
    assert "sends shaders" in err.getvalue()


# -- key routing: the glfw event order, through route_key_event and through the window's on_key ------------------

class FakeGlfw:
    KEY_F4, KEY_A, KEY_Q, KEY_L, KEY_ENTER, KEY_KP_ENTER, KEY_ESCAPE, KEY_TAB, KEY_F1, KEY_F3 = (
        292, 65, 81, 76, 257, 335, 256, 258, 290, 292 + 1)
    KEY_LEFT_BRACKET, KEY_RIGHT_BRACKET, KEY_BACKSPACE = 91, 93, 259
    PRESS, RELEASE, REPEAT, MOD_CONTROL = 1, 0, 2, 2


def routed(events, flag_set=False, blocked=False):
    """(held set, [events that were delivered], [confirmations]) for (key, action, mods) tuples."""
    hint = app.ShaderHint("203.0.113.7", 14950, err=io.StringIO())
    hint.update(1, 0.0)
    chord, held, delivered, confirms = app.ApprovalChord(hint, flag_set), set(), [], []
    for i, (key, action, mods) in enumerate(events):
        swallowed, ok = app.route_key_event(chord, held, key, action, mods, FakeGlfw, blocked, 1.0 + i * 0.01)
        if not swallowed:
            delivered.append((key, action))
        confirms.append(ok)
    return held, delivered, confirms


F4, CTRL = FakeGlfw.KEY_F4, FakeGlfw.MOD_CONTROL
REAL_HINT = app.ShaderHint


def test_ctrl_f4_then_ctrl_up_then_repeats_and_release_are_all_swallowed_and_nothing_sticks():
    held, delivered, _ = routed([(F4, 1, CTRL), (F4, 2, 0), (F4, 2, 0), (F4, 0, 0)])
    assert held == set() and delivered == []


def test_plain_f4_press_then_ctrl_down_is_delivered_whole_and_released():
    held, delivered, confirms = routed([(F4, 1, 0), (F4, 2, CTRL), (F4, 0, CTRL)])
    assert held == set() and delivered == [(F4, 1), (F4, 2), (F4, 0)] and not any(confirms)


def test_a_plain_f4_press_is_never_a_chord_press_even_with_ctrl_held_on_repeats():
    _held, _delivered, confirms = routed([(F4, 1, 0), (F4, 2, CTRL), (F4, 2, CTRL), (F4, 0, CTRL),
                                          (F4, 1, 0), (F4, 0, 0)])
    assert not any(confirms)


def test_two_chord_presses_confirm_and_other_keys_still_track():
    held, delivered, confirms = routed([(FakeGlfw.KEY_A, 1, 0), (F4, 1, CTRL), (F4, 0, CTRL), (F4, 1, CTRL),
                                        (F4, 0, CTRL)])
    assert confirms == [False, False, False, True, False]
    assert held == {FakeGlfw.KEY_A} and delivered == [(FakeGlfw.KEY_A, 1)]


@pytest.mark.parametrize("kw", [{"flag_set": True}, {"blocked": True}])
def test_inert_chord_is_still_swallowed_but_never_confirms(kw):
    held, delivered, confirms = routed([(F4, 1, CTRL), (F4, 0, CTRL), (F4, 1, CTRL), (F4, 0, CTRL)], **kw)
    assert held == set() and delivered == [] and not any(confirms)


def window_on_key(monkeypatch, shader_cache=None, armed=True):
    """The real play_in_window up to its event loop (which never runs), with the key callback captured."""
    import sys
    from unittest import mock
    fake = mock.MagicMock()
    for name, value in vars(FakeGlfw).items():
        if name.isupper():
            setattr(fake, name, value)
    fake.window_should_close.return_value = True
    monkeypatch.setitem(sys.modules, "moderngl", mock.MagicMock())
    renderer = mock.MagicMock()
    renderer.shader_cache = shader_cache
    monkeypatch.setattr("pyreborn3d.render.renderer.Renderer", lambda *a, **k: renderer)
    monkeypatch.setattr(app, "make_asset_store", lambda args: object())
    monkeypatch.setattr(app, "attach_textures", lambda r, s: None)
    calls = []
    monkeypatch.setattr(app, "allow_server_shaders", lambda r, a: calls.append(1))

    class Armed(REAL_HINT):
        def __init__(self, *a, **k):
            super().__init__(*a, err=io.StringIO(), **{x: v for x, v in k.items() if x != "err"})
            if armed:
                self.update(1, 0.0)
    monkeypatch.setattr(app, "ShaderHint", Armed)
    args = app.build_parser().parse_args(["--host", "203.0.113.7", "--port", "14950", "--no-gamepad"])
    session = SimpleNamespace(scripts=None, finished=False, world=SimpleNamespace(
        terrain=SimpleNamespace(chunk_count=0), objects={}, own_position=None),
        link_state=None, control_seen=False)
    try:
        app.play_in_window(fake, object(), mock.MagicMock(), args, session)
    except Exception:
        pass                                  # the loop body is not the subject; the callback was installed first
    on_key = fake.set_key_callback.call_args[0][1]
    return on_key, calls


def test_window_on_key_two_ctrl_f4_presses_approve_once(monkeypatch):
    on_key, calls = window_on_key(monkeypatch)
    for action in (1, 0, 1, 0):
        on_key(None, F4, 0, action, CTRL)
    assert calls == [1]


def test_window_on_key_plain_f4_and_unarmed_and_shaders_already_on_never_approve(monkeypatch):
    on_key, calls = window_on_key(monkeypatch)
    for action in (1, 0, 1, 0):
        on_key(None, F4, 0, action, 0)
    assert calls == []
    on_key, calls = window_on_key(monkeypatch, armed=False)
    for action in (1, 0, 1, 0):
        on_key(None, F4, 0, action, CTRL)
    assert calls == []
    on_key, calls = window_on_key(monkeypatch, shader_cache=object())
    for action in (1, 0, 1, 0):
        on_key(None, F4, 0, action, CTRL)
    assert calls == []
