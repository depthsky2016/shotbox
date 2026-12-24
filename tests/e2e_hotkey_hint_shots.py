#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快捷键引导离屏出图（手动跑，不进 unittest discover）。

    .venv/bin/python tests/e2e_hotkey_hint_shots.py <out_dir>

隔离 HOME + 关遥测 + 不注册热键；窗口永远不上屏（orderFront 置空），只用进程内 cacheDisplay，
素材是现画的合成图。毛玻璃材质离屏画不出来，用近似的纯色底代替。"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.environ.get("SHOTBOX_SHOTS_HOME"):
    home = tempfile.mkdtemp(prefix="shotbox-hint-shots-")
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

import objc  # noqa: E402
from AppKit import (  # noqa: E402
    NSApplication, NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua,
    NSBitmapImageRep, NSBitmapImageFileTypePNG, NSDeviceRGBColorSpace, NSEvent, NSMakePoint,
)
from PIL import Image, ImageDraw  # noqa: E402

from shotbox import hotkey_hint as hh, quick_access as qa  # noqa: E402

APP = NSApplication.sharedApplication()
APP.setActivationPolicy_(2)


class _OffscreenCardPanel(qa._QAPanel):
    def orderFrontRegardless(self):
        pass


def _offscreen_panel(rect):
    p = _OffscreenCardPanel.alloc().initWithContentRect_styleMask_backing_defer_(rect, 1 << 7, 2, False)
    p._qa_key_ok = False
    p.setReleasedWhenClosed_(False)
    return p


qa._make_panel = _offscreen_panel


def fixture():
    """稿里那张仪表盘缩略图的合成版（2400 × 1500）。"""
    im = Image.new("RGB", (2400, 1500), (243, 244, 248))
    d = ImageDraw.Draw(im)
    for x in (110, 880, 1650):
        d.rounded_rectangle([x, 110, x + 600, 290], 30, fill=(227, 229, 238))
    for i, h in enumerate((420, 660, 540, 350, 810, 610, 710, 490, 760)):
        x = 210 + i * 230
        d.rounded_rectangle([x, 1350 - h, x + 140, 1350], 14, fill=(74, 70, 200))
    p = os.path.join(HOME, "fixture.png")
    im.save(p, "PNG", dpi=(144, 144))
    return p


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


def on_backdrop(layer, fill=None, radius=12, margin=32, name="x.png", scale=2):
    """垫上近似底色 + 深紫背景（稿里的舞台色），存 PNG。"""
    m = margin * scale
    out = Image.new("RGBA", (layer.width + 2 * m, layer.height + 2 * m), (36, 26, 64, 255))
    if fill:
        base = Image.new("RGBA", layer.size, (0, 0, 0, 0))
        ImageDraw.Draw(base).rounded_rectangle([0, 0, layer.width - 1, layer.height - 1],
                                               radius * scale, fill=fill)
        base.alpha_composite(layer)
        layer = base
    out.alpha_composite(layer, (m, m))
    out.convert("RGB").save(os.path.join(OUT, name))
    print(name, out.size)


def card(dark, name, label_cfg=None):
    cfg = {"telemetry_enabled": False, "hotkey_hint_eligible": True, "qa_autoclose_sec": 8}
    if label_cfg:
        cfg["hotkeys"] = {"shutter_region": label_cfg}
    with open(config.CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    hh._claimed = False
    path = fixture()
    model = qa.CardModel(path)
    model.apply_ingest({"id": 1, "ocr_text": "示例"})
    c = qa._Card.alloc().init()
    c._own_shot = True
    ap = NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua if dark else NSAppearanceNameAqua)
    APP.setAppearance_(ap)
    c.present(model, qa._decode(path))
    c._pre.discard()
    c.panel.setAppearance_(ap)
    for v in list(c.root.subviews()):
        if v.className() == "NSVisualEffectView":
            v.removeFromSuperview()
    c.hover.setHidden_(True)
    assert c.hint_row is not None
    print("card height", c.height, "autoclose", c.autoclose)
    on_backdrop(render(c.root), (72, 72, 76, 255) if dark else (236, 236, 239, 255), name=name)
    c.close(animate=False)


def popup(name, combo=None, failed=False):
    m = hh.PickModel(config.default_hotkeys()["shutter_region"], config.default_hotkeys())
    if combo:
        m.pick(combo)
    if failed:
        m.begin_save()
        m.finish_save(False)
    p = hh.Popup(m)
    panel = p.build(0, 0)
    on_backdrop(render(p.view), name=name, radius=14)
    assert not panel.isVisible()


K = {"keyCode": 40, "mask": config.HK_CMD, "label": "⌘K"}
card(True, "1-card-dark.png")
card(False, "4-card-light.png")
popup("2-popup-initial.png")
popup("3-popup-cmdk-warn.png", K)
popup("5-popup-system.png", hh.SYSTEM_COMBO)
popup("6-popup-failed.png", K, failed=True)
card(True, "7-card-long-label.png", {"enabled": True, "keyCode": 49, "mask": 6912, "label": "⌃⌥⇧⌘Space"})


# —— 事件分发冒烟：合成事件直接投给自己的视图 / 面板，不上屏、不发全局事件 ——
def click(window, view):
    b = view.bounds()
    pt = view.convertPoint_toView_(NSMakePoint(b.size.width / 2, b.size.height / 2), None)
    for typ, fn in ((1, view.mouseDown_), (2, view.mouseUp_)):
        fn(NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            typ, pt, 0, 0, window.windowNumber(), None, 0, 1, 1.0))


def keydown(window, code, flags, chars):
    return NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
        10, NSMakePoint(0, 0), flags, 0, window.windowNumber(), None, chars, chars, False, code)


with open(config.CONFIG_PATH, "w", encoding="utf-8") as fh:
    json.dump({"telemetry_enabled": False, "hotkey_hint_eligible": True}, fh)
hh._claimed = False
hh.Popup.show = lambda self: setattr(self.panel, "_popup", self)     # 不上屏
path = fixture()
c = qa._Card.alloc().init()
c._own_shot = True
c.present(qa.CardModel(path), qa._decode(path))
c._pre.discard()
click(c.panel, c.hint_row.link)
pop = hh._OPEN
assert pop is not None and c._popup_open
c.autoclose_(None)
assert c.alive, "小窗开着时卡片不收"
assert pop.panel.performKeyEquivalent_(keydown(pop.panel, 40, 1 << 20, "k"))
assert pop.model.new["label"] == "⌘K", pop.model.new
pop.panel.sendEvent_(keydown(pop.panel, 17, (1 << 20) | (1 << 19), "t"))
assert pop.model.new["label"] == "⌥⌘T", pop.model.new
pop.panel.sendEvent_(keydown(pop.panel, 53, 0, "\x1b"))
assert pop.closed and not c._popup_open and hh._OPEN is None
click(c.panel, c.hint_row.link)
click(hh._OPEN.panel, hh._OPEN.view.keep_btn)
assert hh._OPEN is None
c.close(animate=False)
print("event smoke OK")
