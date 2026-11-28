"""Client-side GS2 package component."""

from __future__ import annotations

from reborn_protocol.gs2 import GS2Object
from reborn_protocol.gs2 import VMCoroutineWait
import math
import random
import re
from reborn_protocol.gs2 import to_num
from reborn_protocol.gs2.values import floor_script_index, to_int32
from reborn_protocol.gs2 import to_str
from ..gmap_coords import grid_of
from ..features import FEATURE_COMMANDS, apply_feature_command
from ..gs1_client.frame import to_level
from .helpers import _csv_flatten
from .objects_player import PLATFORM_NAME, _engine_object
from .registry import floor_int32, _GS1_PURE, _GS2_BARE, _GS2_BARE_GUI, _TIMER_CANCEL, _WORD_BORDER, _gs2_builtin, logger
import logging
from ..logutil import log_swallowed

class HostBareMixin:

    @_gs2_builtin(_GS2_BARE, *FEATURE_COMMANDS)
    def _bi_features(self, vm, name, args, obj):
        # TInitStatics.cpp:3225-3290: the client feature mask (features.py).
        apply_feature_command(self.rt2.client, name,
                              to_int32(to_num(args[0])) if args else 0)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "attachplayertoobj", "detachplayer")
    def _bi_player_attachment(self, vm, name, args, obj):
        from ..attachments import attach, detach, sync_attachment
        client = self.rt2.client
        if client is not None:
            if name == "detachplayer":
                sync_attachment(client, client.player)
                detach(client, client.player, send=True)
            elif len(args) >= 2 and to_int32(to_num(args[0])) == 0:
                attach(client, client.player, to_int32(to_num(args[1])), send=True)
        return 0.0

    _KEY_TEXT = tuple((',,,,,,,,Backspace,Tab,,,,Enter,,,Shift,Ctrl,Menu,Pause,Capslock,,,,,,,Escape,,,,,Space,'
        'PageUp,PageDown,End,Home,Left,Up,Right,Down,,Print,,,Insert,Delete,Help,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,'
        '"Left Windows","Right Windows",Apps,,,Numpad0,Numpad1,Numpad2,Numpad3,Numpad4,Numpad5,Numpad6,Numpad7,Numpad8,Numpad9,'
        'Numpadmult,Numpadadd,Numpadsep,Numpadminus,Numpadddecimal,"Num Divide",F1,F2,F3,F4,F5,F6,F7,F8,F9,F10,F11,F12,F13,F14,F15,F16,F17,F18,F19,F20,F21,F22,F23,F24,,,,,,,,,Numlock,Scrolllock,,,,,,,,,,,,,,,"Left Shift","Right Shift","Left Ctrl","Right Ctrl",Lalt,Ralt,,,,,,,,,,,,,,,,,,,,,Semicolon,Equals,Comma,Minus,Period,Slash,Tilde,,,,,,,,,,,,,,,,,,,,,,,,,,,Lbracket,Backslash,Rbracket,Apostrophe,,,,Lessthan,,,,,,,,,,,,,,,,,,,,,,,,,,,,,').replace('"', '').split(','))

    @_gs2_builtin(_GS2_BARE, "getkeycode", "keyname", "keyname2")
    def _bi_key_names(self, vm, name, args, obj):
        if name == "getkeycode":
            wanted = to_str(args[0]) if args else ""
            if not wanted:
                return 0.0
            wanted = wanted[0].upper() + wanted[1:]
            if len(wanted) == 1 and wanted.isascii() and wanted.isalnum():
                return float(ord(wanted.upper()))
            for code, text in enumerate(self._KEY_TEXT[:256]):
                if text == wanted:
                    return float(code)
            return 0.0
        code = to_int32(to_num(args[0])) & 255 if args else 0
        if name == "keyname":
            binding = self.rt2._control_bindings.get((code, 0))
            if binding is None:
                return ""
            code = binding & 255
        if 48 <= code <= 57 or 65 <= code <= 90:
            return chr(code)
        return self._KEY_TEXT[code] if code < len(self._KEY_TEXT) else ""

    @_gs2_builtin(_GS2_BARE, "findplayerbycommunityname", "findplayer2")
    def _bi_find_player_community(self, vm, name, args, obj):
        wanted = to_str(args[0]) if args else ""
        if not wanted:
            return 0.0
        for item in [self.rt2.player_object] + self.rt2.all_player_objects():
            if to_str(item.get("account")) == wanted or to_str(item.get("communityname")) == wanted:
                return item
        return 0.0

    @_gs2_builtin(_GS2_BARE, "findnpcbyid")
    def _bi_find_npc_by_id(self, vm, name, args, obj):
        npc_id = to_int32(to_num(args[0])) if args else 0
        if npc_id not in (getattr(self.rt2.client, "npcs", {}) or {}):
            return 0.0
        npc_vm = self.rt2.vms["npc"].get(npc_id) or self.rt2.vms["npc"].get(str(npc_id))
        return npc_vm.this if npc_vm is not None else 0.0

    @_gs2_builtin(_GS2_BARE, "findlevel")
    def _bi_find_level(self, vm, name, args, obj):
        wanted = to_str(args[0]).lower() if args else ""
        current = to_str(getattr(self.rt2.client, "_current_level_name", "")).lower()
        return self.rt2.level_object if wanted == current else 0.0

    @_gs2_builtin(_GS2_BARE, "findani")
    def _bi_find_ani(self, vm, name, args, obj):
        wanted = to_str(args[0]).lower().removesuffix(".gani") if args else ""
        ani_vm = self.rt2._gani_classes.get(wanted)
        return ani_vm.this if ani_vm is not None else 0.0

    @_gs2_builtin(_GS2_BARE, "clearemptyglobalvars")
    def _bi_clear_empty_globals(self, vm, name, args, obj):
        for key in list(self.rt2.globals_store):
            value = self.rt2.globals_store[key]
            if value == "" or value == 0.0 or value == []:
                del self.rt2.globals_store[key]
        return 0.0

    @_gs2_builtin(_GS2_BARE, "graalcontrolhasfocus")
    def _bi_game_control_focus(self, vm, name, args, obj):
        gui = self.rt2.gui
        focus = getattr(gui, "_focus", None) if gui is not None else None
        if focus is None:
            return 0.0
        include_chat = bool(to_num(args[0])) if args else False
        return 1.0 if (getattr(focus, "active", False) or (include_chat and str(getattr(focus, "name", "")).lower() in ("chatbar", "chatbar3d"))) else 0.0

    @_gs2_builtin(_GS2_BARE, "format2")
    def _bi_format2(self, vm, name, args, obj):
        fmt = to_str(args[0]) if args else ""
        params = args[1] if len(args) > 1 and isinstance(args[1], list) else []
        sequential = 0
        pattern = re.compile(r"%([+\-#]*)(\d*)(?:\$(?=\.|l|[diuxXfsc%]))?(?:\.(\d*))?l?([diuxXfsc%])")
        def replace(match):
            nonlocal sequential
            flags, digits, precision_text, spec = match.groups()
            indexed = "$" in match.group(0).split(spec)[0]
            if spec == "%":
                return "%"
            if indexed:
                index = max(0, int(digits or 0) - 1)
                width = 0
            else:
                index = sequential
                sequential += 1
                width = min(120, int(digits or 0))
            value = params[index] if index < len(params) else 0.0
            precision = min(120, int(precision_text or 0)) if precision_text is not None else None
            if spec == "s":
                rendered = to_str(value)
                if precision is not None:
                    rendered = rendered[:precision]
            elif spec == "c":
                rendered = chr(floor_script_index(value) & 255)
            elif spec == "f":
                rendered = f"{to_num(value):.{6 if precision is None else precision}f}"
            else:
                # format2FloatToInt (TFormat2_FormatParameters.cpp:7-14) = floorScriptIndex
                number = floor_script_index(value)
                if spec == "u":
                    number &= 0xffffffff
                if spec in "xX":
                    rendered = format(number & 0xffffffff, spec)
                    if "#" in flags:
                        rendered = ("0X" if spec == "X" else "0x") + rendered
                else:
                    rendered = str(number)
            if "+" in flags and spec in "dif" and not rendered.startswith("-"):
                rendered = "+" + rendered
            return rendered.ljust(width) if "-" in flags else rendered.rjust(width)
        return pattern.sub(replace, fmt)

    def _image_surface(self, filename):
        game = getattr(self.rt2, "game_shell", None)
        manager = getattr(game, "sprite_mgr", None)
        if manager is None:
            return None
        try:
            return manager.load_sheet(to_str(filename))
        except Exception:
            log_swallowed(logger, level=logging.DEBUG)
            return None

    @_gs2_builtin(_GS2_BARE, "getimgpixel", "isimgpixeltransparent",
                  "isimgrectangletransparent")
    def _bi_image_pixel(self, vm, name, args, obj):
        surface = self._image_surface(args[0] if args else "")
        if surface is None:
            return [] if name == "getimgpixel" else 1.0
        x = to_int32(to_num(args[1])) if len(args) > 1 else 0
        y = to_int32(to_num(args[2])) if len(args) > 2 else 0
        def transparent(px, py):
            if not (0 <= px < surface.get_width() and 0 <= py < surface.get_height()):
                return True
            color = surface.get_at((px, py))
            key = surface.get_colorkey()
            return color.a == 0 or (key is not None and tuple(color)[:3] == tuple(key)[:3])
        if name == "getimgpixel":
            if not (0 <= x < surface.get_width() and 0 <= y < surface.get_height()):
                color = (0, 0, 0, 0)
            else:
                color = surface.get_at((x, y))
            return [float(color[0]) / 255, float(color[1]) / 255, float(color[2]) / 255]
        if name == "isimgpixeltransparent":
            return 1.0 if transparent(x, y) else 0.0
        width = max(0, to_int32(to_num(args[3]))) if len(args) > 3 else 0
        height = max(0, to_int32(to_num(args[4]))) if len(args) > 4 else 0
        # Cells outside the image count as transparent, so only the part
        # inside the surface is walked (a script-sized rectangle must not
        # make the loop as long as its size).
        x0, x1 = max(x, 0), min(x + width, surface.get_width())
        y0, y1 = max(y, 0), min(y + height, surface.get_height())
        return 1.0 if all(transparent(px, py) for py in range(y0, y1) for px in range(x0, x1)) else 0.0

    @_gs2_builtin(_GS2_BARE, "freefileresources")
    def _bi_free_file_resources(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        manager = getattr(game, "sprite_mgr", None)
        if manager is not None:
            from ..asset_paths import normalize_asset_name
            key = normalize_asset_name(to_str(args[0]) if args else "")
            manager.sheet_cache.pop(key, None)
            manager.animation_cache.pop(key, None)
            manager._missing_sheets.discard(key)
            manager._invalidate_sheet_derivatives(key)
        sounds = getattr(game, "sound_mgr", None)
        cache = getattr(sounds, "cache", None)
        if isinstance(cache, dict):
            cache.pop(to_str(args[0]), None)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "makescreenshot2", "makescreenshotgame",
                  "makescreenshotfull")
    def _bi_make_screenshot(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        viewport = getattr(game, "viewport", None)
        try:
            import pygame
            from pathlib import Path
            from ..prefs import config_dir
            if pygame.display.get_surface() is None or viewport is None:
                return 0.0
            requested = Path(to_str(args[0]) if args else "screenshot.png").name
            stem = Path(requested).stem or "screenshot"
            suffix = Path(requested).suffix.lower()
            if suffix not in (".png", ".bmp", ".jpg", ".jpeg"):
                suffix = ".png"
            outdir = config_dir() / "screenshots"
            outdir.mkdir(parents=True, exist_ok=True)
            target = outdir / (stem + suffix)
            source = (pygame.display.get_surface() if name == "makescreenshotfull"
                      else viewport.canvas)
            if name == "makescreenshot2":
                width = max(1, to_int32(to_num(args[5]))) if len(args) > 5 else source.get_width()
                height = max(1, to_int32(to_num(args[6]))) if len(args) > 6 else source.get_height()
                cx, cy = game.camera.world_to_screen(
                    to_num(args[2]) if len(args) > 2 else game.camera.center[0],
                    to_num(args[3]) if len(args) > 3 else game.camera.center[1])
                rect = pygame.Rect(to_int32(cx - width / 2), to_int32(cy - height / 2), width, height)
                rect.clamp_ip(source.get_rect())
                source = source.subsurface(rect).copy()
            else:
                offset = 1 if name == "makescreenshotfull" else 2
                width = to_int32(to_num(args[offset])) if len(args) > offset else 0
                height = to_int32(to_num(args[offset + 1])) if len(args) > offset + 1 else 0
                if width > 0 and height > 0 and source.get_size() != (width, height):
                    source = pygame.transform.smoothscale(source, (width, height))
            pygame.image.save(source, str(target))
        except Exception:
            log_swallowed(logger, level=logging.DEBUG)
            return 0.0
        return 0.0

    # -- _GS2_BARE_GUI: bare GUI-construction builtins ----------------------
    # addcontrol()'s single argument is always "the object this new-statement
    # just constructed" (never a parent) -- GS2GuiManager infers nesting from
    # create/addcontrol call order. See gs2_gui.py's module docstring.

    @_gs2_builtin(_GS2_BARE_GUI, "addcontrol")
    def _bi_addcontrol(self, vm, name, args, obj):
        if self.rt2.gui is not None:
            self.rt2.gui.addcontrol(args[0] if args else None, owner_vm=vm)
        return 0.0

    @_gs2_builtin(_GS2_BARE_GUI, "addcontainer", "addguicontainer")
    def _bi_addcontainer(self, vm, name, args, obj):
        if self.rt2.gui is not None and len(args) >= 2:
            self.rt2.gui.add_to(args[0], args[1])
        return 0.0

    # -- _GS2_BARE: everything else ------------------------------------------

    @_gs2_builtin(_GS2_BARE, "arccos", "arcsin")
    def _bi_inverse_trig(self, vm, name, args, obj):
        value = to_num(args[0]) if args else 0.0
        if value < -1.0 or value > 1.0:
            return 0.0
        return math.acos(value) if name == "arccos" else math.asin(value)

    @_gs2_builtin(_GS2_BARE, "aindexof")
    def _bi_aindexof(self, vm, name, args, obj):
        needle = to_num(args[0]) if args else 0.0
        values = args[1] if len(args) > 1 else None
        if not isinstance(values, list):
            return 0.0
        for index, value in enumerate(values):
            if to_num(value) == needle:
                return float(index)
        return -1.0

    @_gs2_builtin(_GS2_BARE, "getascii")
    def _bi_getascii(self, vm, name, args, obj):
        value = to_str(args[0]) if args else ""
        return float(value.encode("latin-1", "replace")[0]) if value else 0.0

    @_gs2_builtin(_GS2_BARE, "escapestring", "escapestringkeepnewline")
    def _bi_escape_string(self, vm, name, args, obj):
        value = to_str(args[0]) if args else ""
        keep_newline = name == "escapestringkeepnewline"
        out = []
        for char in value:
            code = ord(char)
            if char == "'":
                out.append("\\'")
            elif char in ('\\', '"'):
                out.append("\\" + char)
            elif code > 0x1d or (keep_newline and char == "\n"):
                out.append(char)
        return "".join(out)

    @_gs2_builtin(_GS2_BARE, "randomstring")
    def _bi_randomstring(self, vm, name, args, obj):
        value = to_str(args[0]) if args else ""
        if value.endswith(","):
            return value[:-1]
        choices = value.split(",")
        return random.choice(choices) if choices else ""

    @_gs2_builtin(_GS2_BARE, "strcmp")
    def _bi_strcmp(self, vm, name, args, obj):
        left = (to_str(args[0]) if args else "").lower()
        right = (to_str(args[1]) if len(args) > 1 else "").lower()
        return float((left > right) - (left < right))

    @_gs2_builtin(_GS2_BARE, "trace")
    def _bi_trace(self, vm, name, args, obj):
        logger.info("GS2 trace: %s", to_str(args[0]) if args else "")
        return 0.0

    @_gs2_builtin(_GS2_BARE, "getnearestplayer")
    def _bi_getnearestplayer(self, vm, name, args, obj):
        player = getattr(self.rt2.client, "player", None)
        x = to_num(args[0]) if args else to_num(getattr(player, "x", 0))
        y = to_num(args[1]) if len(args) > 1 else to_num(getattr(player, "y", 0))
        indices = self.rt2.nearest_player_indices(x, y)
        return indices[0] if indices else -2.0

    @_gs2_builtin(_GS2_BARE, "isadminguild")
    def _bi_is_admin_guild(self, vm, name, args, obj):
        from .helpers import _is_admin_guild
        staff = getattr(self.rt2.client, "staff_guilds", None)
        return 1.0 if _is_admin_guild(to_str(args[0]) if args else "", staff) else 0.0

    @_gs2_builtin(_GS2_BARE, "isclassloaded", "loadclass")
    def _bi_class_load(self, vm, name, args, obj):
        classname = to_str(args[0]) if args else ""
        if name == "isclassloaded":
            return 1.0 if self.rt2.is_class_loaded(classname) else 0.0
        self.rt2.load_class(classname)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "keydownglobal", "keydown2global")
    def _bi_keydown_global(self, vm, name, args, obj):
        command = "keydown2" if name == "keydown2global" else "keydown"
        gs1 = self.rt2.gs1
        if gs1 is None:
            return 0.0
        return gs1._host.get_builtin(command, args, self.rt2._gs1_ctx(vm))

    @_gs2_builtin(_GS2_BARE, "uploadfile")
    def _bi_uploadfile(self, vm, name, args, obj):
        # Passive-safety policy: script-requested uploads never leave the client.
        logger.info("GS2 uploadfile(): network upload is not implemented")
        return 0.0

    @_gs2_builtin(_GS2_BARE, "requesturl", "requesturlasgamefile")
    def _bi_requesturl(self, vm, name, args, obj):
        # Inert BY POLICY: this client never fetches script-supplied
        # URLs (Login uses it for an events-news feed; the payload is
        # cosmetic). Returns a dead request object so the follow-up
        # catchevent(this.eventinforequest, "onReceiveData", ...) has a
        # real target -- onReceiveData simply never fires.
        rt2 = self.rt2
        if name not in rt2._policy_stub_logged:
            rt2._policy_stub_logged.add(name)
            logger.info("GS2 %s(): inert stub (no network fetch by "
                        "policy); url=%r",
                        name, to_str(args[0]) if args else "")
        return GS2Object(name="urlrequest")

    @_gs2_builtin(_GS2_BARE, "_")
    def _bi_localize(self, vm, name, args, obj):
        # `text = _(temp.text);` -- the mobile client's localization wrapper
        # (weapon-Mobile_Login.txt:176; a `translations/` dir ships with the
        # mobile server). Absent from FourPlay (Era/mobile-only name) and
        # not script-defined in any corpus, so the untranslated identity is
        # both the default-language behaviour and the only unguessed one.
        # Left unanswered, every wrapped label read back Number 0.0.
        return to_str(args[0]) if args else ""

    @_gs2_builtin(_GS2_BARE, "char")
    def _bi_char(self, vm, name, args, obj):
        # char(code) -> the 1-character string (weapon-LoginScreen.txt:341
        # builds a key suffix with char(33) = "!"). Absent from FourPlay
        # (mobile/Era name); the usage admits only the C chr() reading.
        # Out-of-range codes answer "" rather than raising.
        try:
            code = to_int32(to_num(args[0])) if args else 0
            return chr(code) if 0 < code < 0x110000 else ""
        except (ValueError, OverflowError):
            return ""

    @_gs2_builtin(_GS2_BARE, "screenx", "screeny")
    def _bi_screenxy(self, vm, name, args, obj):
        rt2 = self.rt2
        game = getattr(rt2, "game_shell", None)
        camera = getattr(game, "camera", None)
        value = to_num(args[0]) if args else 0.0
        x = value if name == "screenx" else 0.0
        y = value if name == "screeny" else 0.0
        if len(args) > 1:
            x, y = to_num(args[0]), to_num(args[1])
        if camera is None:
            return value
        point = camera.world_to_screen(x, y)
        return float(point[0 if name == "screenx" else 1])

    @_gs2_builtin(_GS2_BARE, "worldx", "worldy")
    def _bi_worldxy(self, vm, name, args, obj):
        # The inverse of screenx/screeny above: floor each argument after
        # adding the engine's 1e-4 epsilon, then screenToWorldX/Y
        # (quattroplay/src/TInitStatics.cpp:3906-3921, table :4284/:4285).
        # worldx genuinely ignores its second argument -- the reference
        # leaves that parameter unnamed -- while worldy uses both.
        game = getattr(self.rt2, "game_shell", None)
        camera = getattr(game, "camera", None)
        sx = floor_int32(to_num(args[0]) + 0.0001) if args else 0
        sy = floor_int32(to_num(args[1]) + 0.0001) if len(args) > 1 else 0
        if camera is None:
            return float(sx if name == "worldx" else sy)
        point = camera.screen_to_world(sx, sy)
        return float(point[0 if name == "worldx" else 1])

    @_gs2_builtin(_GS2_BARE, "getmapx", "getmapy")
    def _bi_getmapxy(self, vm, name, args, obj):
        # getmapx(levelname) / getmapy(levelname): the level's column / row in
        # the loaded gmap, -1 when it is not there (TInitStatics.cpp:2103-2128:
        # getLevelPos, an indexOf of the lower-cased name in the gmap's level
        # list, taken modulo / divided by the gmap width).
        client = self.rt2.client
        level_name = to_str(args[0]).strip() if args else ""
        width = int(getattr(client, "gmap_width", 0) or 0)
        cell = grid_of(getattr(client, "gmap_grid", None), level_name)
        if cell is None or width <= 0:
            return -1.0
        return float(cell[0] if name == "getmapx" else cell[1])

    @_gs2_builtin(_GS2_BARE, "getmusicfilename")
    def _bi_getmusicfilename(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        manager = getattr(game, "sound_mgr", None)
        return to_str(getattr(manager, "_current_music", "") or "")

    @_gs2_builtin(_GS2_BARE, "getnearestplayers")
    def _bi_getnearestplayers(self, vm, name, args, obj):
        # players[] INDICES, nearest first -- see nearest_player_indices
        # for why this is not findnearestplayers' payload.
        rt2 = self.rt2
        player = getattr(rt2.client, "player", None)
        x = to_num(args[0]) if args else to_num(getattr(player, "x", 0))
        y = to_num(args[1]) if len(args) > 1 else to_num(getattr(player, "y", 0))
        return rt2.nearest_player_indices(x, y)

    @_gs2_builtin(_GS2_BARE, "findnearestplayers", "findnearestplayer")
    def _bi_findnearestplayers(self, vm, name, args, obj):
        # Same sort as getnearestplayers above, different payload: the
        # player OBJECTS instead of their players[] indices (quattroplay
        # TInitStatics.cpp:2088 vs :2067). The SINGULAR form is the same
        # search returning only the winner, or null when the level is
        # empty (:2044, over the same list including ourselves --
        # Zelda's lift code checks `pl.account != player.account`).
        rt2 = self.rt2
        player = getattr(rt2.client, "player", None)
        x = to_num(args[0]) if args else to_num(getattr(player, "x", 0))
        y = to_num(args[1]) if len(args) > 1 else to_num(getattr(player, "y", 0))
        found = rt2.find_nearest_players(x, y)
        if name == "findnearestplayers":
            return found
        return found[0] if found else 0.0

    @_gs2_builtin(_GS2_BARE, "getstringkeys")
    def _bi_getstringkeys(self, vm, name, args, obj):
        return self.rt2.string_keys(to_str(args[0]) if args else "")

    @_gs2_builtin(_GS2_BARE, "getcallstack")
    def _bi_getcallstack(self, vm, name, args, obj):
        return self.rt2.call_stack(vm)

    @_gs2_builtin(_GS2_BARE, "isinclass")
    def _bi_isinclass(self, vm, name, args, obj):
        return 1.0 if (vm is not None and args
                       and self.rt2.is_in_class(vm, to_str(args[0]))) else 0.0

    @_gs2_builtin(_GS2_BARE, "leave")
    def _bi_leave(self, vm, name, args, obj):
        if vm is not None and args:
            self.rt2.leave_class(vm, to_str(args[0]))
        return 0.0

    @_gs2_builtin(_GS2_BARE, "findplayerbyid")
    def _bi_findplayerbyid(self, vm, name, args, obj):
        return self.rt2.player_by_id(to_int32(to_num(args[0]))) if args else 0.0

    @_gs2_builtin(_GS2_BARE, "loadtranslation")
    def _bi_loadtranslation(self, vm, name, args, obj):
        # loadtranslation("loginserver"): selects the _()-domain. This
        # client ships no translation catalogs, so _() already answers its
        # argument verbatim and the load is an inert success.
        return 0.0

    @_gs2_builtin(_GS2_BARE, "getservername")
    def _bi_getservername(self, vm, name, args, obj):
        # Bare-call twin of the `servername` global (the -Playerlist weapon
        # only ever compares it against "Classic iPhone").
        return to_str(getattr(self.rt2.client, "server_name", "") or "")

    @_gs2_builtin(_GS2_BARE, "getplayerlisticons")
    def _bi_getplayerlisticons(self, vm, name, args, obj):
        # Engine builtin with NO surviving implementation in any oracle
        # (windows spec 8.2): only index 0 is behaviorally pinned -- the
        # default/no-icon row, since the weapon draws icons only for
        # playerlisticon > 0 (B/_Playerlist.gs2bc.gs2:1772). A single-entry
        # list is therefore the conservative stub; the full icon-name order
        # is unrecovered and deliberately not guessed.
        return ["Online"]

    @_gs2_builtin(_GS2_BARE, "checksum")
    def _bi_checksum(self, vm, name, args, obj):
        # checksum(lines): the buddy-group lists are checksummed and sent to
        # the lister for verifybuddies. The reference algorithm is
        # unrecovered; any deterministic digest satisfies the only live
        # consumer (our own lister leg ignores it), so this is CRC32 over
        # the flattened text -- flagged inference, do not treat the value as
        # wire-compatible with the official lister.
        import zlib
        arg = args[0] if args else ""
        if isinstance(arg, (list, tuple)):
            text = "\n".join(to_str(item) for item in arg)
        else:
            text = to_str(arg)
        return float(zlib.crc32(text.encode("latin-1", errors="replace")))

    @_gs2_builtin(_GS2_BARE, "findimg")
    def _bi_findimg(self, vm, name, args, obj):
        return self.rt2.find_image(vm, to_int32(to_num(args[0]))) if args else 0.0

    @_gs2_builtin(_GS2_BARE, "enabledefaultcamera")
    def _bi_enabledefaultcamera(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        if game is not None:
            game.camera_enabled = True
        return 0.0

    @_gs2_builtin(_GS2_BARE, "setzoom")
    def _bi_setzoom(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        if game is not None and args and getattr(game, "camera", None) is not None:
            game.camera.zoom = to_num(args[0])
        return 0.0

    @_gs2_builtin(_GS2_BARE, "sendtext", "requesttext")
    def _bi_sendtext(self, vm, name, args, obj):
        # Script-facing signature is (type, option, params...) -- the
        # reference engine's binding is "ssX" (FourPlay TInitStatics
        # sendtext) with NO weapon argument: the engine prepends the
        # CALLING weapon's own name as the first wire field, giving
        # "-Serverlist,lister,list,all" / "GraalEngine,irc,login,-"
        # (GServer-v2 PlayerRequestText.cpp parses weapon\ntype\noption\n
        # params...; the C# client's hardcoded flows send the same shape).
        # A top-level {array} param contributes one wire
        # field per element; a NESTED array collapses to one gtokenized
        # field (server side does params[4].guntokenize(), e.g. the
        # IRCBot "!getserverinfo" bundle).
        rt2 = self.rt2
        if rt2.client is not None and args:
            fields = [rt2.wire_weapon_name(vm)] + rt2.wire_text_fields(args)
            rt2.client.send_server_text(name == "requesttext",
                                        "\n".join(fields))
        return 0.0

    @_gs2_builtin(_GS2_BARE, "showgui")
    def _bi_showgui(self, vm, name, args, obj):
        if self.rt2.gui is not None and args:
            self.rt2.gui.show(args[0])
        return 0.0

    @_gs2_builtin(_GS2_BARE, "hidegui")
    def _bi_hidegui(self, vm, name, args, obj):
        if self.rt2.gui is not None and args:
            self.rt2.gui.hide(args[0])
        return 0.0

    @_gs2_builtin(_GS2_BARE, "destroy")
    def _bi_destroy(self, vm, name, args, obj):
        target = args[0] if args else (vm.this if vm is not None else None)
        self.rt2.cancel_object_waiters(target)
        for owner in getattr(target, "script_vms", ()) or ():
            self.rt2._cancel_vm_coroutines(owner)
        if self.rt2.gui is not None and args:
            self.rt2.gui.destroy(args[0])
        return 0.0

    @_gs2_builtin(_GS2_BARE, "settimer")
    def _bi_settimer(self, vm, name, args, obj):
        # Stored as given (TScriptSpace::setTimeout, TScriptSpace.cpp:121-
        # 129); it fires on the first tick whose script-clock step leaves
        # less than 0.0001 (process_timeouts), so a short timer fires once
        # per tick at whatever rate the frame tick sets. settimer(0)
        # CANCELS (same rule as `this.timeout = 0`, _ThisObject.set).
        rt2 = self.rt2
        v = to_num(args[0]) if args else 0.0
        if v <= _TIMER_CANCEL:
            rt2._timeouts.pop(rt2._timeout_key(vm), None)
            return 0.0
        rt2._timeouts[rt2._timeout_key(vm)] = v
        rt2._timeout_pass[rt2._timeout_key(vm)] = rt2.clock.script_pass()
        return 0.0

    @_gs2_builtin(_GS2_BARE, "join")
    def _bi_join(self, vm, name, args, obj):
        if args:
            result = self.rt2.join_class(vm, to_str(args[0]))
            return result if isinstance(result, VMCoroutineWait) else 0.0
        return 0.0

    @_gs2_builtin(_GS2_BARE, "echo")
    def _bi_echo(self, vm, name, args, obj):
        rt2 = self.rt2
        text = to_str(args[0]) if args else ""
        rt2.echo_log.append(text)
        if len(rt2.echo_log) > 1000:      # scripts can echo in loops
            del rt2.echo_log[:-500]
        logger.info("GS2 echo: %s", text)
        # echo() output IS an engine-log line -- the rescripted F2 shim maps
        # logtype "echo" into its "game" tab (weapon-Rescripted_-F2LogWindow
        # .txt:102-104) and the official handler dims the pure green.
        rt2.fire_log_message(text, 0.0, 1.0, 0.0, "echo")
        return 0.0

    @_gs2_builtin(_GS2_BARE, "triggeraction")
    def _bi_triggeraction(self, vm, name, args, obj):
        # triggeraction(x, y, action, params...) -> PLI_TRIGGERACTION
        rt2 = self.rt2
        if rt2.client is not None and len(args) >= 3:
            action = ",".join(_csv_flatten(args[2:]))
            # Whole-map script tiles -> local to the player's level
            # (TInitStatics.cpp:3974-3977).
            x, y = to_level(rt2.client, to_num(args[0]), to_num(args[1]))
            rt2.client.triggeraction(action, x=x, y=y)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "serverwarp")
    def _bi_serverwarp(self, vm, name, args, obj):
        # serverwarp(name): ask the server list to move the session to the
        # named server (TServerList.cpp:115-119, :180 -> TClient::sendServerWarp
        # TClient.cpp:358-381). A request only: the listserver's answer comes
        # back as PLO_SERVERWARP and reaches the embedder through
        # Client.on_server_warp (a callback for headless clients, the consent
        # prompt in the pygame client). Nothing here connects anywhere.
        client = self.rt2.client
        if client is not None and args:
            client.send_server_warp(to_str(args[0]))
        return 0.0

    @_gs2_builtin(_GS2_BARE, "triggerserver")
    def _bi_triggerserver(self, vm, name, args, obj):
        # triggerserver("gui"/"npc", target, params...): the first arg
        # picks the serverside target class and is NOT sent verbatim.
        # Wire format (GServer-v2 TriggerCommandHandlers.cpp):
        #   triggeraction 0,0,serverside,<weaponname>,<params...>
        #   triggeraction 0,0,servernpc,<npcname>,<params...>
        rt2 = self.rt2
        if rt2.client is not None and len(args) >= 2:
            prefix = ("servernpc" if to_str(args[0]).lower() == "npc"
                      else "serverside")
            action = ",".join([prefix] + _csv_flatten(args[1:]))
            rt2.client.triggeraction(action, x=0.0, y=0.0)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "isobject")
    def _bi_isobject(self, vm, name, args, obj):
        return 1.0 if (args and self.get_object(to_str(args[0])) is not None) else 0.0

    @_gs2_builtin(_GS2_BARE, "findweapon")
    def _bi_findweapon(self, vm, name, args, obj):
        rt2 = self.rt2
        wname = to_str(args[0]) if args else ""
        wvm = rt2.vms["weapon"].get(wname.lower()) if wname else None
        if wvm is None and wname:
            # Client-install weapons: see ClientGS2.fetch_weapon.
            wvm = rt2.fetch_weapon(wname)
        return wvm.this if wvm is not None else 0.0

    @_gs2_builtin(_GS2_BARE, "setani", "setcharani")
    def _bi_setani(self, vm, name, args, obj):
        # setcharani from an NPC script sets the NPC'S OWN animation —
        # piano/sign/furniture NPCs become visible exactly this way
        # (bomber v6 lobby: setcharani("sen_piano"), ("itsasign2")).
        # Route it through the GS1 host, which writes npc['gani'] for the
        # renderer; extra args are gani PARAM tokens, kept comma-joined
        # (render_entities._split_npc_gani splits them back off).
        # setani (v6 player builtin) and weapon-script setcharani keep
        # driving the local player below.
        rt2 = self.rt2
        if name == "setcharani" and vm is not None and rt2.gs1 is not None:
            kind, _key = rt2._timeout_key(vm)
            if kind == "npc":
                joined = ",".join(to_str(a) for a in args).rstrip(",")
                if joined:
                    rt2._gs1_command("setcharani", [joined], vm)
                return 0.0
        # player animation (weapon scripts drive the local player)
        if rt2.client is not None and args:
            ani = to_str(args[0])
            try:
                rt2.client.set_animation(ani)
            except Exception:
                log_swallowed(logger)
            # Script-driven movement mode (disabledefmovement): the
            # renderer draws the local player from game.player_anim /
            # current_anim_name, which only the built-in input path
            # updates -- mirror the script's setani there or the player
            # slides around in the idle gani.
            game = getattr(rt2, "game_shell", None)
            if (game is not None and rt2.gs1 is not None
                    and not rt2.gs1.default_movement):
                base = ani.split(",")[0].strip()
                game.mark_script_owned_animation(base)
                try:
                    game.player_anim.set_animation(
                        base,
                        to_int32(to_num(getattr(rt2.client.player,
                                           "direction", 0))))
                    game.current_anim_name = base
                except Exception:
                    log_swallowed(logger)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "timevar2")
    def _bi_timevar2(self, vm, name, args, obj):
        return self.rt2.clock.wall()

    @_gs2_builtin(_GS2_BARE, "getimgwidth", "getimgheight", "imgwidth",
                  "imgheight")
    def _bi_imgsize(self, vm, name, args, obj):
        # Answered from the downloaded file's header; preloader-style
        # scripts poll this in a wait loop until the download lands, so
        # a miss also (re-)requests the file.
        # imgwidth/imgheight are the LEGACY GS1 spellings (they are in
        # reborn_protocol.gs1's FUNCTIONS table; v6's binding table only
        # has the get* pair, TInitStatics.cpp:2297-2298) -- routed to the
        # same answer here so both engines share one implementation.
        fname = to_str(args[0]) if args else ""
        dims = self.rt2.image_size(fname) if fname else None
        if dims is None:
            return 0.0
        return float(dims[0] if name in ("getimgwidth", "imgwidth")
                     else dims[1])

    # -- v6 C# client platform builtins ---------------------------------
    # Call-site evidence is the v6 bytecode disasms (job a34dbef5 tmp/):
    # -System, -System_Preloader, -Zoom, -warn, npc 10371.

    @_gs2_builtin(_GS2_BARE, "base64encode", "base64decode")
    def _bi_base64(self, vm, name, args, obj):
        import base64
        raw = to_str(args[0]) if args else ""
        try:
            if name == "base64encode":
                return base64.b64encode(
                    raw.encode("latin-1", "replace")).decode("ascii")
            return base64.b64decode(
                raw.encode("ascii", "replace"), validate=False
            ).decode("latin-1", "replace")
        except Exception:
            log_swallowed(logger, level=logging.DEBUG)
            return ""

    @_gs2_builtin(_GS2_BARE, "savevars")
    def _bi_savevars(self, vm, name, args, obj):
        # savevars(filename): persist the calling script's plain this.
        # members as name=value lines, path-confined under the same
        # server-scoped cache dir (and caps) save_lines enforces.
        if args and vm is not None:
            this = getattr(vm, "this", None)
            self.rt2.save_lines(to_str(args[0]), self._vars_lines(this))
        return 0.0

    @staticmethod
    def _vars_lines(target, skip=()) -> list:
        """`name=value` lines for an object's plain members, sorted by name
        as the reference's saveVars writes them (FourPlay quattroplay/src,
        the variable-object saveVars: collect, Sort, write). `skip`
        names members that are the object's identity, not saved variables."""
        members = getattr(target, "_members", {}) or {}
        return sorted(
            f"{key}={to_str(value)}" for key, value in members.items()
            if not str(key).startswith("_")
            and key not in skip
            and not callable(value)
            and isinstance(value, (str, int, float, bool)))

    @_gs2_builtin(_GS2_BARE, "lowercase", "uppercase")
    def _bi_case(self, vm, name, args, obj):
        # Bare engine string builtins (Login -Serverlist_Chat keys its
        # per-channel control names on lowercase(channel):
        # "GlobalChat_ChatList_" @ lowercase(channel)).
        # String unresolved-read rule: see the identity-property note.
        value = to_str(args[0]) if args else ""
        return value.lower() if name == "lowercase" else value.upper()

    @_gs2_builtin(_GS2_BARE, "strequals")
    def _bi_strequals(self, vm, name, args, obj):
        # npc 10371 onPlayerEnters:
        #   if (strequals("blank", player.ani)) setani("eye_bomber_idle0")
        # Result feeds OP_CONV_TO_FLOAT + OP_IF, so it must be 1/0.
        # Case-insensitive, matching the engine's string == convention
        # (VariableCollection lowercases; GS1 string compare ignores case).
        a = to_str(args[0]) if args else ""
        b = to_str(args[1]) if len(args) > 1 else ""
        return 1.0 if a.lower() == b.lower() else 0.0

    # Each name below was confirmed missing at RUNTIME (real compiler, real
    # server, GS2VM.builtins_missing) before being shaped from FourPlay's
    # binding tables.

    @_gs2_builtin(_GS2_BARE, "contains")
    def _bi_contains(self, vm, name, args, obj):
        # contains(source, needle) -- NOT a plain substring test: the
        # engine requires the match to be bounded by a WORD BORDER on
        # both sides (or by the ends of the string), case-insensitively
        # (TInitStatics.cpp:1962-1990, border set vars24 at :283;
        # binding :2287 `{'b', "ss"}`). era's weapongun.txt:236 uses the
        # GS1 strcontains(#s(this.weapon_opposite),Dual), so it is not
        # evidence for this GS2 rule. The live weapon%045Commands.txt:1185
        # calls contains(player.level.name, "mall"), where a substring
        # test would over-match "smallroom".
        source = to_str(args[0]).lower() if args else ""
        needle = to_str(args[1]).lower() if len(args) > 1 else ""
        if not needle:
            return False
        start = 0
        while True:
            found = source.find(needle, start)
            if found < 0:
                return False
            left_ok = found == 0 or source[found - 1] in _WORD_BORDER
            after = found + len(needle)
            right_ok = after >= len(source) or source[after] in _WORD_BORDER
            if left_ok and right_ok:
                return True
            start = after

    @_gs2_builtin(_GS2_BARE, "degtorad", "radtodeg")
    def _bi_angleconv(self, vm, name, args, obj):
        # TInitStatics.cpp:1999/2004, bindings :2289-2290 `{'d', "d"}`.
        # era's particle scripts pass modifier ranges as degtorad(0),
        # degtorad(15); bomber's weaponjoey_test1 spreads shots with
        # degtoRad(22.5).
        import math
        value = to_num(args[0]) if args else 0.0
        return (value * math.pi / 180.0 if name == "degtorad"
                else value * 180.0 / math.pi)

    @_gs2_builtin(_GS2_BARE, "findplayer")
    def _bi_findplayer(self, vm, name, args, obj):
        # findplayer(account) -> that player's object, else null.
        # Reference TInitStatics.cpp:2127 (binding :2301 `{'o', "s"}`)
        # checks the LOCAL player's account first, then the level's
        # other players. Zelda's carry code compares the result's
        # .account against player.account, so the local hit must be the
        # very object `player` resolves to, and a remote hit must be the
        # same per-id object findnearestplayers hands out.
        #
        # The binding coerces its argument to a string, but the live
        # call site feeds it a player OBJECT --
        # `findplayer(players[pls[i]])` in graal-lttp
        # weapon-Player_Movement.txt:91 -- so an object argument is
        # resolved through its `account` member rather than stringified
        # into a repr that could never match.
        rt2 = self.rt2
        wanted = args[0] if args else ""
        if isinstance(wanted, GS2Object):
            wanted = wanted.get("account")
        wanted = to_str(wanted)
        if not wanted:
            return 0.0
        client = rt2.client
        local = getattr(client, "player", None) if client else None
        if local is not None and to_str(
                getattr(local, "account", "")).lower() == wanted.lower():
            return rt2.player_object
        # in-level roster first, then the session-global one -- external
        # players and channel pseudo-players ("irc:#chan") only live in the
        # latter, and -Serverlist_Chat resolves both kinds by account
        seen = set()
        for source in (getattr(client, "players", {}) or {},
                       getattr(client, "all_players", {}) or {}):
            for pid, record in source.items():
                if pid in seen:
                    continue
                seen.add(pid)
                get = record.get if isinstance(record, dict) else (
                    lambda key, default=None: getattr(record, key, default))
                if to_str(get("account", "")).lower() == wanted.lower():
                    return rt2.script_player_object(pid, record)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "cursoron", "cursoroff", "iscursoron")
    def _bi_cursor(self, vm, name, args, obj):
        # GuiCanvas cursor visibility (GuiCanvas.cpp:47-63, bindings
        # :86-88). Called BARE by Login's serverlist when it takes over
        # the screen. No corpus calls cursorOff/isCursorOn, so this can
        # only ever confirm the pointer visible in practice.
        gui = self.rt2.gui
        if gui is None:
            return 0.0
        if name == "iscursoron":
            return 1.0 if gui.cursor_on else 0.0
        gui.set_cursor_on(name == "cursoron")
        return 0.0

    @_gs2_builtin(_GS2_BARE, "keycode")
    def _bi_keycode(self, vm, name, args, obj):
        # keycode("f") -> that key's virtual-key code. NOT a v6 binding
        # (no entry anywhere in quattroplay/src): it is a legacy GS1
        # function that the 2006 era corpus still calls from GS2 blocks
        # (weaponKatana%032Blade.txt:106 etc.), so it resolves here
        # through the SAME implementation the GS1 engine uses rather
        # than a second copy of the keymap.
        #
        # Known limit, not worth working around: those call sites write
        # `keydown2(keycode(f), false)` with a BARE token, which the GS2
        # compiler emits as a read of an undefined variable `f`
        # (verified by compiling it with gs2test) -- the letter is gone
        # before the host is reached, so those particular calls answer
        # 0 here exactly as they do on the reference client.
        fn = _GS1_PURE.get("keycode")
        return fn(None, list(args)) if fn is not None else 0.0

    @_gs2_builtin(_GS2_BARE, "gettextwidth")
    def _bi_gettextwidth(self, vm, name, args, obj):
        # gettextwidth(zoom, font, styles, text) -> width in client px.
        # -warn uses it to centre eye_bomber_notice.png:
        #   wi = int((gettextwidth(.5,"Verdana","bc",msg) + 7) / 8);
        #   showimg(310, ..., screenwidth/2 - wi*4 - 20, 28)
        # so a good approximation only affects centring, never control
        # flow. Mirror the showtext render metric (render_entities.py
        # _render_showtext_rec: 16 px per zoom unit, same font cache).
        zoom = to_num(args[0]) if args else 1.0
        fontname = to_str(args[1]) if len(args) > 1 else ""
        style = to_str(args[2]) if len(args) > 2 else ""
        text = to_str(args[3]) if len(args) > 3 else ""
        size = max(8, int(16 * (zoom or 1.0)))
        game = getattr(self.rt2, "game_shell", None)
        if game is not None and hasattr(game, "showtext_font"):
            try:
                font = game.showtext_font(fontname or "Arial", size,
                                           "b" in style)
                return float(font.size(text)[0])
            except Exception:
                log_swallowed(logger, level=logging.DEBUG)
        # headless fallback: mean glyph advance ~0.55em
        return float(len(text)) * size * 0.55

    @_gs2_builtin(_GS2_BARE, "gettextheight")
    def _bi_gettextheight(self, vm, name, args, obj):
        # gettextheight(zoom, font, styles) -> line height in client px,
        # the sibling of gettextwidth above and BY FAR the most-called
        # gap in the live Login corpus (732 calls in one pass): the
        # serverlist screen sizes nearly every label's extent with
        # `extent = { w, gettextheight(scale, "friz", "b") }`.
        zoom = to_num(args[0]) if args else 1.0
        fontname = to_str(args[1]) if len(args) > 1 else ""
        style = to_str(args[2]) if len(args) > 2 else ""
        size = max(8, int(16 * (zoom or 1.0)))
        game = getattr(self.rt2, "game_shell", None)
        if game is not None and hasattr(game, "showtext_font"):
            try:
                font = game.showtext_font(fontname or "Arial", size,
                                           "b" in style)
                return float(font.get_height())
            except Exception:
                log_swallowed(logger, level=logging.DEBUG)
        # headless fallback: the same 1.2em leading pygame's default
        # font reports
        return float(int(size * 1.2))

    @_gs2_builtin(_GS2_BARE, "md5")
    def _bi_md5(self, vm, name, args, obj):
        import hashlib
        raw = to_str(args[0]) if args else ""
        return hashlib.md5(raw.encode("latin-1", "replace")).hexdigest()

    @_gs2_builtin(_GS2_BARE, "extractfilename", "extractfilebase",
                  "extractfileext", "getextension", "extractfilepath")
    def _bi_extractfile(self, vm, name, args, obj):
        # TFileScripting::funcDefs (quattroplay/src/TFileScripting.cpp:471-
        # 487) -> TFiles::extractFilename / extractFileBase / extractFileExt
        # (getextension is the same function) / extractFilepath
        # (TFiles.cpp:25-33, 158-170, 265-280, 656-700). Separators are "/"
        # and "\\" (TInitStatics.cpp:5072).
        text = to_str(args[0]) if args else ""
        cut = max(text.rfind("/"), text.rfind("\\")) + 1   # LastDelimiter
        if name == "extractfilepath":
            # up to and INCLUDING the last separator; "" without one
            return text[:cut] if cut >= 1 else ""
        if name in ("extractfileext", "getextension"):
            # scans the whole string for the last '.' (a '.' before the last
            # separator counts), lower-cased; an escaped dot "%046" counts too
            for index in range(len(text) - 1, -1, -1):
                ch = text[index]
                if ch == "%" and index < len(text) - 3 \
                        and text[index + 1:index + 4] == "046":
                    return "." + text[index + 4:].lower()
                if ch == ".":
                    return text[index:].lower()
            return ""
        leaf = (text[cut:] if cut >= 1 else text).strip()
        if name == "extractfilename":
            return leaf
        dot = leaf.rfind(".")
        return leaf[:dot] if dot >= 0 else leaf

    @_gs2_builtin(_GS2_BARE, "findfiles")
    def _bi_findfiles(self, vm, name, args, obj):
        # findfiles(pattern, recursive) -> array of matching client-install
        # files (TFileScripting.cpp:469 {'o', "si"} -> body :246). This
        # client has no install tree to enumerate (and scripts must not be
        # able to walk the user's disk), so the honest answer is the empty
        # array -- Login's Options lists *.wba window styles with it and
        # falls back to its hardcoded entries when the loop yields nothing.
        return []

    @_gs2_builtin(_GS2_BARE, "adventure_getcontrolbinding",
                  "adventure_setcontrolbinding")
    def _bi_control_binding(self, vm, name, args, obj):
        action = to_int32(to_num(args[0])) if args else 0
        slot = to_int32(to_num(args[1])) if len(args) > 1 else 0
        binding_key = (action, slot)
        if name == "adventure_setcontrolbinding":
            keycode = to_int32(to_num(args[2])) if len(args) > 2 else -1
            self.rt2._control_bindings[binding_key] = keycode
            return 0.0
        keycode = self.rt2._control_bindings.get(binding_key, -1)
        result = GS2Object(name=f"binding:{action}:{slot}")
        result.set("key", float(keycode))
        result.set("keycode", float(keycode))
        if keycode < 0:
            keytext = ""
        else:
            keytext = {
                9: "TAB", 37: "LEFT", 38: "UP", 39: "RIGHT", 40: "DOWN",
            }.get(keycode)
            if keytext is None:
                keytext = (chr(keycode).upper()
                           if 32 <= keycode <= 126 else str(keycode))
        result.set("keytext", keytext)
        return result

    @_gs2_builtin(_GS2_BARE, "adventure_getapplicationfolder")
    def _bi_application_folder(self, vm, name, args, obj):
        return ""

    @_gs2_builtin(_GS2_BARE, "adventure_updatemidivolume",
                  "adventure_updatemp3volume",
                  "adventure_updateradiovolume")
    def _bi_update_volume(self, vm, name, args, obj):
        pref_name = {
            "adventure_updatemidivolume": "$pref::audio::midivolume",
            "adventure_updatemp3volume": "$pref::audio::mp3volume",
            "adventure_updateradiovolume": "$pref::audio::radiovolume",
        }[name]
        value = max(0.0, min(1.0, to_num(
            self.rt2.globals_store.get(pref_name, 1.0))))
        self.rt2._volume_settings[pref_name] = value
        sound_mgr = getattr(getattr(self.rt2, "game_shell", None),
                            "sound_mgr", None)
        if sound_mgr is not None:
            sound_mgr.set_volume(value)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "getresolutionlist")
    def _bi_resolution_list(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        screen = getattr(game, "screen", None)
        current = screen.get_size() if screen is not None else (800, 600)
        sizes = [(640, 480), (800, 600), (1024, 768), (1280, 720),
                 (1280, 800), (1366, 768), (1920, 1080), current]
        unique = sorted(set((int(w), int(h)) for w, h in sizes))
        return [f"{w}x{h}" for w, h in unique]

    @_gs2_builtin(_GS2_BARE, "getbasepackage", "getupdatepackage")
    def _bi_update_package(self, vm, name, args, obj):
        if name == "getbasepackage":
            package_name = "basepackage.gupd"
        else:
            package_name = to_str(args[0]) if args else ""
        package = self.rt2._update_packages.get(package_name)
        if package is None:
            package = GS2Object(name=package_name)
            package.set("filename", package_name)
            package.set("name", package_name.removesuffix(".gupd"))
            package.set("platform", "any")
            package.set("accounts", "")
            package.set("version", 0.0)
            package.set("packages", [])
            server = GS2Object(name=f"{package_name}:server")
            server.set("filecount", 0.0)
            server.set("filesize", 0.0)
            package.set("server", server)
            package.set("update", lambda *unused: 0.0)
            self.rt2._update_packages[package_name] = package
        return package

    @_gs2_builtin(_GS2_BARE, "fileexists")
    def _bi_fileexists(self, vm, name, args, obj):
        # True only for content this client actually holds: a file the
        # server already sent us, or one in the sprite cache. Never a
        # local-filesystem probe -- a script must not be able to
        # enumerate the user's disk.
        rt2 = self.rt2
        fname = to_str(args[0]) if args else ""
        if not fname:
            return 0.0
        client = rt2.client
        received = getattr(client, "_received_files", {}) or {}
        if fname in received or fname.lower() in {
                str(key).lower() for key in received}:
            return 1.0
        game = getattr(rt2, "game_shell", None)
        sprites = getattr(game, "sprite_mgr", None)
        if sprites is not None and sprites.load_sheet(fname) is not None:
            return 1.0
        return 0.0

    @_gs2_builtin(_GS2_BARE, "pushdialog", "popdialog")
    def _bi_dialog(self, vm, name, args, obj):
        # Torque modal-dialog stack. Headlessly a dialog is just a
        # control raised to the top of the canvas (pushDialog) or
        # hidden again (popDialog) -- Login pushes its "connecting"
        # and error dialogs this way.
        if self.rt2.gui is not None and args:
            if name == "pushdialog":
                ctrl = self.rt2.gui._resolve(args[0])
                if ctrl is not None and ctrl.parent is None:
                    self.rt2.gui.addcontrol(ctrl)
                self.rt2.gui.show(args[0])
            else:
                self.rt2.gui.hide(args[0])
        return 0.0

    @_gs2_builtin(_GS2_BARE, "bringtofront")
    def _bi_bringtofront(self, vm, name, args, obj):
        if self.rt2.gui is not None and args:
            ctrl = self.rt2.gui._resolve(args[0])
            if ctrl is not None:
                self.rt2.gui.bring_to_front(ctrl)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "isfullscreenmode")
    def _bi_isfullscreenmode(self, vm, name, args, obj):
        game = getattr(self.rt2, "game_shell", None)
        return 1.0 if getattr(game, "fullscreen", False) else 0.0

    @_gs2_builtin(_GS2_BARE, "scheduleevent")
    def _bi_scheduleevent(self, vm, name, args, obj):
        if vm is not None and len(args) >= 2:
            self.rt2.schedule_event(vm, to_num(args[0]), to_str(args[1]),
                                    list(args[2:]))
        return 0.0

    @_gs2_builtin(_GS2_BARE, "cancelevents")
    def _bi_cancelevents(self, vm, name, args, obj):
        # cancelevents(["EventName"]): drop this script's pending
        # scheduled events (all of them when no name is given).
        if vm is not None:
            self.rt2.cancel_events(vm, to_str(args[0]) if args else "")
        return 0.0

    @_gs2_builtin(_GS2_BARE, "findobject")
    def _bi_findobject(self, vm, name, args, obj):
        # findobject(name) -> the named engine object / GUI control, or
        # 0.0. Same registry every bare-name reference resolves through
        # (get_object); Login Mobile's gui_scaler and -LoginScreen look
        # their controls up this way instead of by bare name.
        found = self.get_object(to_str(args[0])) if args else None
        return found if found is not None else 0.0

    @_gs2_builtin(_GS2_BARE, "loadvars", "loadvarsfromarray")
    def _bi_loadvars(self, vm, name, args, obj):
        # The inverse of savevars(): repopulate the calling script's
        # this. members from `name=value` lines -- either from this
        # client's own server-scoped cache (loadvars, the only place
        # savevars is allowed to write) or straight from an array.
        this = getattr(vm, "this", None) if vm is not None else None
        if this is None:
            return 0.0
        if name == "loadvarsfromarray":
            lines = args[0] if args and isinstance(args[0], list) else []
        else:
            lines = self.rt2.load_lines(to_str(args[0]) if args else "")
        for line in lines:
            key, sep, value = to_str(line).partition("=")
            if sep and key.strip():
                this.set(key.strip(), value)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "getscalefactor")
    def _bi_getscalefactor(self, vm, name, args, obj):
        # -Zoom onCreated: this.maxscale = getScaleFactor() + 1, and the
        # desktop default for client.mobile_smoothzoom_* -> 1 on PC
        # (maxscale 2 matches -System's own scalefactor = 2).
        return 1.0

    @_gs2_builtin(_GS2_BARE, "getplatform")
    def _bi_getplatform(self, vm, name, args, obj):
        # Same value player.platform reports -- the reference reads both
        # off TIdentification::platformname (TInitStatics.cpp:2796-2801
        # binding :4214 `{'s', ""}`, and TPlayer.cpp:663). It used to
        # share the 0.0 group below, which made `getplatform() ==
        # "android"` compare EQUAL (0 == strtofloat("android")) and sent
        # Login Mobile's -Adventure down the handset branch.
        return PLATFORM_NAME

    @_gs2_builtin(_GS2_BARE, "getgamesubversion", "getpremiumoption",
                  "fileupdate")
    def _bi_zero(self, vm, name, args, obj):
        # 0.0 is the TRUTHFUL answer (we hold no premium option). Deliberately NOT in
        # `stubbed`: game_tester/server_crawl.py KNOWN_UNSUPPORTED_CALLS is the single
        # source of truth for the boundary.
        return 0.0

    @_gs2_builtin(_GS2_BARE, "getdevicemodel")
    def _bi_getdevicemodel(self, vm, name, args, obj):
        # -Zoom uses it only as a client-flag name suffix
        # (client.mobile_smoothzoom_<model>): any stable, benign
        # desktop-ish token works.
        return "PC"

    @_gs2_builtin(_GS2_BARE, "getiphonemodel", "getandroiddevicemodel")
    def _bi_gethandsetmodel(self, vm, name, args, obj):
        # Login Mobile's gui_scaler picks its layout scale off the
        # handset model. We are not one -- the empty string is the
        # truthful answer and lands the class on its desktop branch.
        # It is also literally what the reference client returns off
        # the handset: scriptfun_android_getandroiddevicemodel
        # (FourPlay TInitStatics.cpp:5610, binding :5979 `{'s', ""}`)
        # constructs an empty TString and returns it, with no JNI call
        # at all -- unlike its neighbours in that file, which do go
        # through javaenvironment. Both live call sites take .lower()
        # or compare the result, never branch on emptiness
        # (graal-loginserver-mobile weapon-Adventure.txt getDeviceModel,
        # graal-bomber-gs2 scripts/utility_device.txt:19).
        return ""

    @_gs2_builtin(_GS2_BARE, "gameobject::find",
                  "object::findanyobjectbytype")
    def _bi_engine_find(self, vm, name, args, obj):
        # -System: cam = object::findanyobjectbytype(type::camera); then
        # cam.orthographic = true; cam.orthographicsize = 120; -- needs a
        # writable object with stable identity. -System_Preloader:
        # GameObject::Find("Logger") heads a discarded chain -- needs
        # non-null traversal. Never polled in a retry loop.
        key = to_str(args[0]) if args else ""
        return _engine_object(self.rt2, f"{name}:{key}".lower())

    @_gs2_builtin(_GS2_BARE, "quattro::transformextensions::getcomponents")
    def _bi_engine_components(self, vm, name, args, obj):
        # -System: cams = ...getcomponents(Type::Camera) -- assigned and
        # never read again; return a one-element list for shape-safety.
        key = to_str(args[0]) if args else ""
        return [_engine_object(self.rt2, f"component:{key}".lower())]

    @_gs2_builtin(_GS2_BARE, "adventure_setframetick")
    def _bi_adventure_setframetick(self, vm, name, args, obj):
        # TTime::frametick = tick (TTime.cpp:23-26, registered 'v' "i" at
        # :62): the length of a client tick in ms, for every script and the
        # whole loop. The 'i' argument is floor(value + 0.0001) as a 32-bit
        # int (TScriptMachine.cpp:4522-4528; the 0.0001 is DOUBLE_00402440,
        # TInitStatics.cpp:1266), stored unsigned: 1000/60 ->
        # 16, 1000/24 -> 41, -1 -> 4294967295. A value a 32-bit int cannot
        # hold converts to INT_MIN (the x86-64 conversion of an
        # out-of-range double). No limits, no caller check: any script may
        # call it. A call without an argument does nothing here (the
        # reference's handling of a missing 'i' argument is not in the
        # decompilation).
        if not args:
            return 0.0
        value = to_num(args[0]) + 0.0001
        if math.isfinite(value) and -2 ** 31 <= value < 2 ** 31:
            ms = math.floor(value)
        else:
            ms = -2 ** 31
        self.rt2.clock.set_frame_tick(ms)
        return 0.0

    @_gs2_builtin(_GS2_BARE, "adventure_getframetick", "getframetick")
    def _bi_getframetick(self, vm, name, args, obj):
        # TTime.cpp:18-21, registered as adventure_getframetick and
        # getFrameTick (:61, :63): the frame tick in ms.
        return float(self.rt2.clock.get_frame_tick())

    @_gs2_builtin(_GS2_BARE, "setframetick", "switchopengldevicescale",
                  "setretinadisplaynoantialias", "switchtodirectx",
                  "adventure_setcheatwindows")
    def _bi_platform_inert(self, vm, name, args, obj):
        # GL-scale / retina / renderer-backend / staff cheat-window toggles
        # for the C# client's renderer (the staff ones arrive as
        # `quattro::debugtools::*`, matched by prefix in
        # _call_bare_builtin). Every observed call discards the result
        # (OP_INDEX_DEC at each site in -System, -System_Preloader,
        # -Zoom, npc 10371, and the live Login -Serverlist) -- inert by
        # design. A bare `setframetick` is not a reference builtin (TTime.cpp
        # :60-63 registers only the adventure_ setter); the scripts that
        # use the name define it themselves (weapon -Adventure), and a
        # script's own function wins over this entry.
        return 0.0

    @_gs2_builtin(_GS2_BARE, "adventure_invokekeyevent")
    def _bi_invokekeyevent(self, vm, name, args, obj):
        # Synthesising key events on a server script's say-so is an
        # input-spoofing primitive, not a rendering feature: the script
        # could drive any bound action (including chat and movement) as
        # if the user had typed it. Inert BY POLICY. Live Login Mobile
        # uses it only to dismiss its own soft keyboard.
        rt2 = self.rt2
        if name not in rt2._policy_stub_logged:
            rt2._policy_stub_logged.add(name)
            logger.info("GS2 %s(): inert stub (no synthetic input by "
                        "policy)", name)
        return 0.0
