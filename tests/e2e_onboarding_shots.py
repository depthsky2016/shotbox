#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""首启窗口离屏出图（手动跑，不进 unittest discover）。

    .venv/bin/python tests/e2e_onboarding_shots.py <out_dir>

隔离 HOME + 关遥测 + 不注册热键；窗口永远不上屏，只用进程内 cacheDisplay，画面里只有窗口自己。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.environ.get("SHOTBOX_SHOTS_HOME"):
    home = tempfile.mkdtemp(prefix="shotbox-onboard-shots-")
    env = dict(os.environ, HOME=home, SHOTBOX_SHOTS_HOME=home, SHOTBOX_NO_HOTKEY="1", PYTHONUTF8="1")
    env.pop("__CFBundleIdentifier", None)
    os.execve(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:], env)
HOME = os.environ["SHOTBOX_SHOTS_HOME"]
OUT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HOME, "out"))
os.makedirs(OUT, exist_ok=True)
sys.path.insert(0, ROOT)

from shotbox import config, telemetry  # noqa: E402

assert str(config.DATA).startswith(HOME), config.DATA
assert telemetry._enabled() is False

from AppKit import (  # noqa: E402
    NSApplication, NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua,
    NSBitmapImageRep, NSBitmapImageFileTypePNG, NSDeviceRGBColorSpace,
)
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from shotbox import hotkey_hint as hh, onboarding_window as ow  # noqa: E402

APP = NSApplication.sharedApplication()
APP.setActivationPolicy_(2)


def render(view, scale=2):
    b = view.bounds()
    w, h = int(b.size.width), int(b.size.height)
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, w * scale, h * scale, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
    rep.setSize_(b.size)
    view.cacheDisplayInRect_toBitmapImageRep_(b, rep)
    tmp = os.path.join(HOME, "_r.png")
    rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {}).writeToFile_atomically_(tmp, True)
    return Image.open(tmp).convert("RGBA")


def shot(name, step, combo=None, captured=False, dark=False, stats_off=False):
    m = ow.FlowModel(config.default_hotkeys()["shutter_region"], config.default_hotkeys(),
                     step=step, stats_off=stats_off)
    if combo:
        m.pick(combo)
    if captured:
        m.captured = True
        m.pick_model.current = dict(K)
    elif step == 3:
        m.pick_model.current = dict(K)
    ap = NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua if dark else NSAppearanceNameAqua)
    APP.setAppearance_(ap)
    shell = ow.Shell()
    shell.panel.setAppearance_(ap)
    flow = ow.Flow(None, m, shell)
    shell.render(flow)
    layer = render(shell.view)
    margin = 64
    out = Image.new("RGBA", (layer.width + 2 * margin, layer.height + 2 * margin), (36, 26, 64, 255))
    out.alpha_composite(layer, (margin, margin))
    out.convert("RGB").save(os.path.join(OUT, name))
    assert not shell.panel.isVisible()
    shell.close()
    print(name, out.size)
    return name


K = {"keyCode": 40, "mask": config.HK_CMD, "label": "⌘K"}
names = [
    shot("1-键-默认.png", 1),
    shot("2-键-录到K.png", 1, K),
    shot("3-键-系统组合.png", 1, hh.SYSTEM_COMBO),
    shot("4-屏幕录制.png", 2),
    shot("5-截第一张-等待.png", 3),
    shot("6-截第一张-截成.png", 3, captured=True),
    shot("7-键-深色.png", 1, dark=True),
]

# 并排图：两行（4 + 3），顶对齐
ims = [Image.open(os.path.join(OUT, n)) for n in names]
rows = [ims[:3] + ims[6:], ims[3:6]]
gap = 24
W = max(sum(i.width for i in r) + gap * (len(r) + 1) for r in rows)
H = sum(max(i.height for i in r) for r in rows) + gap * 3
sheet = Image.new("RGB", (W, H), (20, 14, 38))
y = gap
for r in rows:
    x = gap
    for i in r:
        sheet.paste(i, (x, y))
        x += i.width + gap
    y += max(i.height for i in r) + gap
sheet.save(os.path.join(OUT, "首启三步-并排.png"))
print("sheet", sheet.size)


# —— 事件分发冒烟：合成事件直接投给自己的视图 / 面板，不上屏、不发全局事件 ——
from unittest.mock import MagicMock  # noqa: E402
from AppKit import NSEvent, NSMakePoint  # noqa: E402

ow.Shell.show = ow.Shell.yield_front = lambda self: None          # 不上屏


def click(window, view):
    assert not view.isHidden()
    b = view.bounds()
    pt = view.convertPoint_toView_(NSMakePoint(b.size.width / 2, b.size.height / 2), None)
    for typ, fn in ((1, view.mouseDown_), (2, view.mouseUp_)):
        fn(NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            typ, pt, 0, 0, window.windowNumber(), None, 0, 1, 1.0))


def keydown(window, code, flags, chars):
    return NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
        10, NSMakePoint(0, 0), flags, 0, window.windowNumber(), None, chars, chars, False, code)


saved = []
hh.HOOKS.update({"save": lambda c: saved.append(c["label"]) or True, "suspend": lambda f: None})
shell = ow.Shell()
flow = ow.Flow(MagicMock(), ow.FlowModel(config.default_hotkeys()["shutter_region"],
                                         config.default_hotkeys()), shell,
               run_bg=lambda f: f(), delayed=lambda s, f: MagicMock(), on_main=lambda f: f())
flow._scan_old = lambda demo: None
flow.start()
assert shell.panel.performKeyEquivalent_(keydown(shell.panel, 40, 1 << 20, "k"))
assert flow.model.new["label"] == "⌘K"
click(shell.panel, shell.view.sys_link)
assert flow.model.key_label() == "⇧⌘4" and not shell.view.settings_btn.isHidden()
click(shell.panel, shell.view.stats_link)
assert flow.model.stats_off and shell.view.stats_link.isHidden()
shell.panel.sendEvent_(keydown(shell.panel, 40, 1 << 20, "k"))
click(shell.panel, shell.view.key_btn)
assert saved == ["⌘K"] and flow.model.step == 2, (saved, flow.model.step)
click(shell.panel, shell.view.later_btn)
assert flow.model.finished and shell.panel is None
assert config.load_config()["onboard_stage"] == "done" and not shell.view.window().isVisible()
print("event smoke OK")
