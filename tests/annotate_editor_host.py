#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标注编辑器真机自测宿主（由 tests/e2e_annotate_editor.py 在隔离 HOME 下拉起，不要直接跑）。

一个进程里：Flask（shotbox.web，独立端口）+ 真实的 editor.py 窗口（WKWebView）。
脚本化操作全部是**进程内**事件（NSApp.sendEvent_ / WKWebView 文本输入接口 / evaluateJavaScript），
不发全局 CGEvent、不动用户的鼠标键盘。截图只截自家窗口（CGWindowListCreateImage + window id）。

隔离：
- 复制图片走私有命名剪贴板（不碰系统剪贴板 → 正式 Shotbox 的剪贴板监听收不到测试图）；
- overlay / pin 换成记录桩（不依赖并行开发中的卡片与钉图模块）；
- 入库走真实 pipeline.ingest，落在隔离 HOME 的库里。

用法：annotate_editor_host.py <out_dir> <fixtures.json>
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT = Path(sys.argv[1])
FIX = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
OUT.mkdir(parents=True, exist_ok=True)

from shotbox import config, telemetry  # noqa: E402

HOME = os.environ.get("HOME", "")
assert "/tmp/" in HOME or HOME.startswith("/private/tmp/"), "宿主必须跑在隔离 HOME 下"
assert str(config.DATA).startswith(HOME), "DATA 不在隔离 HOME 下，拒绝继续"
assert not telemetry._enabled(), "隔离实例遥测没关，拒绝继续"

from AppKit import (  # noqa: E402
    NSApplication, NSApp, NSAppearance, NSEvent, NSPasteboard, NSBitmapImageRep,
    NSBitmapImageFileTypePNG, NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp,
    NSEventTypeLeftMouseDragged, NSEventTypeMouseMoved, NSEventTypeKeyDown, NSEventTypeKeyUp,
    NSEventModifierFlagCommand, NSEventModifierFlagShift, NSWorkspace,
)
from Foundation import NSMakePoint, NSMakeRange, NSProcessInfo  # noqa: E402
from PyObjCTools import AppHelper  # noqa: E402
from Quartz import (  # noqa: E402
    CGWindowListCreateImage, CGRectNull, kCGWindowListOptionIncludingWindow,
    kCGWindowImageBoundsIgnoreFraming,
)

# —— 桩：overlay / pin（并行开发中的模块不参与本测）——
REC = {"overlay": [], "pin": [], "copies": [], "ingested": [], "saveas": []}
_ov = types.ModuleType("shotbox.overlay")
_ov.show = lambda text: REC["overlay"].append(text)
_pin = types.ModuleType("shotbox.pin")
_pin.show = lambda path: REC["pin"].append(path)
sys.modules["shotbox.overlay"] = _ov
sys.modules["shotbox.pin"] = _pin

from shotbox import web, editor, actions, mainthread, db, pipeline  # noqa: E402
from shotbox import window as mainwin  # noqa: E402

TEST_PB = NSPasteboard.pasteboardWithName_("com.gatheon.shotbox.e2e-annotate")


def _fake_copy(path):
    REC["copies"].append(path)
    mainthread.on_main(lambda: actions._do_copy_image(path, pb=TEST_PB))
    return True


actions.copy_image = _fake_copy


def _ingest(path):
    REC["ingested"].append(path)

    def _w():
        try:
            pipeline.ingest(path, captured_epoch=time.time(), route="annotate")
        except Exception as e:
            print("[host] ingest failed:", e, flush=True)
    threading.Thread(target=_w, daemon=True).start()


def _saveas(src, eid=None, suggested=None):
    REC["saveas"].append([src, eid, suggested])
    editor.save_as(src, eid, suggested)


web.HOOKS.update({"close_editor": editor.close_editor, "ingest_file": _ingest, "annotate_saveas": _saveas})

RESULTS = []


def log(name, ok, **kw):
    item = {"check": name, "ok": bool(ok)}
    item.update(kw)
    RESULTS.append(item)
    print("[host] %s %s %s" % ("PASS" if ok else "FAIL", name,
                              json.dumps(kw, ensure_ascii=False, default=str)[:300]), flush=True)


# ———————————— 进程内事件 ————————————
KC = {"a": 0, "s": 1, "d": 2, "h": 4, "x": 7, "c": 8, "v": 9, "b": 11, "w": 13, "r": 15, "t": 17,
      "o": 31, "p": 35, "l": 37, "n": 45, "z": 6, "=": 24, "-": 27, "0": 29, "1": 18,
      "\r": 36, "\x1b": 53, "\x7f": 51, " ": 49}


CMD = NSEventModifierFlagCommand
SHIFT = NSEventModifierFlagShift


def _now():
    return NSProcessInfo.processInfo().systemUptime()


def page_pt(ed, x, y):
    return ed.webview.convertPoint_toView_(NSMakePoint(x, y), None)


def mouse(ed, kind, x, y, clicks=1, mods=0):
    t = {"down": NSEventTypeLeftMouseDown, "drag": NSEventTypeLeftMouseDragged,
         "up": NSEventTypeLeftMouseUp, "move": NSEventTypeMouseMoved}[kind]
    ev = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
        t, page_pt(ed, x, y), mods, _now(), ed.window.windowNumber(), None, 0, clicks,
        0.0 if kind in ("up", "move") else 1.0)
    NSApp.sendEvent_(ev)


def click(ed, x, y, clicks=1, mods=0):
    mouse(ed, "move", x, y)
    mouse(ed, "down", x, y, clicks, mods)
    mouse(ed, "up", x, y, clicks, mods)


def drag(ed, pts, mods=0, steps=8):
    mouse(ed, "move", *pts[0])
    mouse(ed, "down", *pts[0], mods=mods)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        for i in range(1, steps + 1):
            f = i / float(steps)
            mouse(ed, "drag", x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, mods=mods)
    mouse(ed, "up", *pts[-1], mods=mods)


def key(ed, ch, mods=0):
    """进程内按键。⌘ 组合键：App 没法激活（锁屏 / 别的 App 在前台）时 NSApp 没有 key window，
    会直接把它交给主菜单（Edit 菜单的 ⌘Z / ⌘C 就被吞了）。真实使用时编辑器窗口是 key window，
    NSApp 先调 keyWindow.performKeyEquivalent: —— 这里按同样顺序模拟那一步，处理掉了就不再交给菜单。"""
    code = KC.get(ch.lower(), 0)
    shown = ch.upper() if (mods & NSEventModifierFlagShift and len(ch) == 1 and ch.isalpha()) else ch
    for t in (NSEventTypeKeyDown, NSEventTypeKeyUp):
        ev = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            t, NSMakePoint(0, 0), mods, _now(), ed.window.windowNumber(), None, shown, ch, False, code)
        if t == NSEventTypeKeyDown and (mods & CMD) and NSApp.keyWindow() is not ed.window:
            if ed.window.performKeyEquivalent_(ev):
                continue
        NSApp.sendEvent_(ev)


def wait_for(pred, timeout=10.0, step=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if pred():
                return True
        except Exception:
            pass
        yield step
    return False


def shot(ed, name):
    img = CGWindowListCreateImage(CGRectNull, kCGWindowListOptionIncludingWindow,
                                  ed.window.windowNumber(), kCGWindowImageBoundsIgnoreFraming)
    if img is None:
        log("screenshot " + name, False)
        return None
    rep = NSBitmapImageRep.alloc().initWithCGImage_(img)
    path = OUT / name
    rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {}).writeToFile_atomically_(str(path), True)
    return str(path)


class JS:
    """evaluateJavaScript 的同步化：yield from JS.run(ed, src) 后取 .value。"""

    def __init__(self):
        self.done = False
        self.value = None
        self.err = None

    def _cb(self, value, err):
        self.value, self.err, self.done = value, err, True

    @classmethod
    def run(cls, ed, src, timeout=8.0):
        box = cls()
        ed.webview.evaluateJavaScript_completionHandler_(src, box._cb)
        t0 = time.time()
        while not box.done and time.time() - t0 < timeout:
            yield 0.03
        if box.err is not None:
            print("[host] js error:", box.err, "src:", src[:120], flush=True)
        return box.value


def state(ed):
    v = yield from JS.run(ed, "JSON.stringify(SB.state())")
    return json.loads(v) if v else {}


def to_page(ed, ix, iy):
    v = yield from JS.run(ed, "JSON.stringify(SB.toPage(%f,%f))" % (ix, iy))
    p = json.loads(v)
    return p["x"], p["y"]


def rect_of(ed, sel):
    v = yield from JS.run(ed, "JSON.stringify(SB.rectOf(%s))" % json.dumps(sel))
    return json.loads(v) if v else None


def center(r):
    return r["x"] + r["w"] / 2.0, r["y"] + r["h"] / 2.0


def front():
    return list(editor._EDITORS.values())[-1] if editor._EDITORS else None


def open_and_wait(path, label):
    editor.last_ready_ms = None
    n0 = len(editor._EDITORS)
    t0 = time.perf_counter()
    editor.open_editor(path)
    occl = False
    while editor.last_ready_ms is None and time.perf_counter() - t0 < 25:
        if not occl and len(editor._EDITORS) > n0:
            # 仅测试宿主：锁屏界面会「遮挡」测试窗口，WebKit 随之停画、rAF 停摆，截图全空。
            # 关掉这个 WKWebView 的遮挡检测，让它按可见窗口照常绘制（正式代码不碰这个私有开关）。
            wv = front().webview
            if wv.respondsToSelector_("_setWindowOcclusionDetectionEnabled:"):
                wv._setWindowOcclusionDetectionEnabled_(False)
            occl = True
        yield 0.02
    ed = front()
    ok = editor.last_ready_ms is not None and len(editor._EDITORS) == n0 + 1
    log("open+ready " + label, ok, ready_ms=editor.last_ready_ms)
    return ed


def set_appearance(name):
    NSApp.setAppearance_(NSAppearance.appearanceNamed_(name) if name else None)


# ———————————— 剧本 ————————————
def scenario():
    app = NSApp
    yield 0.5
    set_appearance("NSAppearanceNameDarkAqua")
    demo = FIX["demo"]
    # WebKit 的 localStorage 落在真实用户目录下本 Python 进程的数据区（不随 HOME 隔离）；
    # 页面会记住上次的工具 / 颜色 / 背景设置。先清掉，保证每次都从默认状态开始。
    ed = yield from open_and_wait(FIX["small"]["path"], "warmup")
    yield from JS.run(ed, "Object.keys(localStorage).filter(k=>k.startsWith('sb.annotate.')).forEach(k=>localStorage.removeItem(k));1")
    ed.dirty = False
    editor.close_editor(ed.eid)
    yield from wait_for(lambda: len(editor._EDITORS) == 0, 5)
    ed = yield from open_and_wait(demo["path"], "demo-2x")
    if ed is None:
        return
    yield 1.0
    fr = ed.window.frame()
    cr = ed.window.contentRectForFrameRect_(fr)
    exp = editor.window_size(demo["w"], demo["h"], 2, *_visible_wh())
    log("window size follows image pt size", abs(cr.size.width - exp[0]) <= 1 and abs(cr.size.height - exp[1]) <= 1,
        content=[cr.size.width, cr.size.height], expected=exp)
    log("activation (informational)", True, active=bool(app.isActive()), key=bool(ed.window.isKeyWindow()),
        first_responder_is_webview=ed.window.firstResponder() is ed.webview,
        frontmost=str(NSWorkspace.sharedWorkspace().frontmostApplication().localizedName()),
        active_displays=__import__("Quartz").CGGetActiveDisplayList(8, None, None)[2])
    st = yield from state(ed)
    log("page loaded 2x", st.get("loaded") and st.get("scale") == 2 and st.get("w") == demo["w"], st={k: st.get(k) for k in ("w", "h", "scale", "zoom", "dark", "tool")})
    log("dark mode follows system", st.get("dark") is True)
    b = [ed.window.standardWindowButton_(i).frame() for i in range(3)]
    log("traffic lights centered in 48pt bar", all(abs((48 - (f.origin.y + f.size.height / 2)) - 24) < 1.5 or abs((f.origin.y + f.size.height / 2) - 24) < 1.5 for f in b),
        frames=[[f.origin.x, f.origin.y] for f in b], container_h=ed.window.standardWindowButton_(0).superview().frame().size.height)
    shot(ed, "C-01-空编辑器-深色.png")

    set_appearance("NSAppearanceNameAqua")
    yield 0.8
    st = yield from state(ed)
    log("light mode follows system", st.get("dark") is False)
    shot(ed, "C-02-空编辑器-浅色.png")
    set_appearance("NSAppearanceNameDarkAqua")
    yield 0.6

    # —— 单键切工具 ——
    ok_all = True
    for ch, want in [("v", "select"), ("a", "arrow"), ("l", "line"), ("r", "rect"), ("o", "ellipse"), ("t", "text"),
                     ("n", "num"), ("p", "pen"), ("h", "marker"), ("b", "blur"), ("x", "pixel"), ("s", "spot")]:
        key(ed, ch)
        yield 0.12
        st = yield from state(ed)
        if st.get("tool") != want:
            ok_all = False
            log("tool key " + ch, False, got=st.get("tool"), want=want)
    log("single-key tool shortcuts (12)", ok_all)
    key(ed, "c")
    yield 0.2
    st = yield from state(ed)
    log("C enters crop", st.get("mode") == "crop")
    key(ed, "\x1b")
    yield 0.2
    st = yield from state(ed)
    log("Esc cancels crop", st.get("mode") is None and st.get("crop") is None)

    # —— 真鼠标事件画各工具（坐标按示例图的图像像素换算）——
    L = demo["layout"]

    def P(ix, iy):
        return (yield from to_page(ed, ix, iy))

    n0 = len((yield from state(ed)).get("objs", []))
    # 模糊：邮箱 / 电话行
    key(ed, "b"); yield 0.1
    a = yield from P(*L["blur"][0]); b2 = yield from P(*L["blur"][1])
    drag(ed, [a, b2]); yield 0.3
    # 像素化：头像
    key(ed, "x"); yield 0.1
    a = yield from P(*L["pixel"][0]); b2 = yield from P(*L["pixel"][1])
    drag(ed, [a, b2]); yield 0.3
    # 矩形框住统计卡片
    key(ed, "r"); yield 0.1
    a = yield from P(*L["rect"][0]); b2 = yield from P(*L["rect"][1])
    drag(ed, [a, b2]); yield 0.2
    # 箭头指向卡片
    key(ed, "a"); yield 0.1
    a = yield from P(*L["arrow"][0]); b2 = yield from P(*L["arrow"][1])
    drag(ed, [a, b2]); yield 0.2
    # 椭圆圈图表峰值
    key(ed, "o"); yield 0.1
    a = yield from P(*L["ellipse"][0]); b2 = yield from P(*L["ellipse"][1])
    drag(ed, [a, b2]); yield 0.2
    # 直线（下划线）
    key(ed, "l"); yield 0.1
    a = yield from P(*L["line"][0]); b2 = yield from P(*L["line"][1])
    drag(ed, [a, b2]); yield 0.2
    # 荧光笔划过一行
    key(ed, "h"); yield 0.1
    a = yield from P(*L["marker"][0]); b2 = yield from P(*L["marker"][1])
    drag(ed, [a, ((a[0] + b2[0]) / 2, a[1] + 1), b2]); yield 0.2
    # 画笔打勾
    key(ed, "p"); yield 0.1
    pts = []
    for q in L["pen"]:
        pts.append((yield from P(*q)))
    drag(ed, pts, steps=6); yield 0.2
    # 序号 1 2 3
    key(ed, "n"); yield 0.1
    for q in L["nums"]:
        c = yield from P(*q)
        click(ed, *c); yield 0.15
    # 聚光灯
    key(ed, "s"); yield 0.1
    a = yield from P(*L["spot"][0]); b2 = yield from P(*L["spot"][1])
    drag(ed, [a, b2]); yield 0.3
    st = yield from state(ed)
    types_ = [o["t"] for o in st.get("objs", [])]
    want = ["blur", "pixel", "rect", "arrow", "ellipse", "line", "marker", "pen", "num", "num", "num", "spot"]
    log("mouse-drawn objects (12)", types_[n0:] == want, got=types_[n0:])
    log("new object auto-selected", len(st.get("sel", [])) == 1 and st["sel"][0] == st["objs"][-1]["id"])
    log("numbers auto-increment", [o.get("n") for o in st["objs"] if o["t"] == "num"] == [1, 2, 3])

    # —— 文字：中文输入法组字 + 多行 ——
    key(ed, "t"); yield 0.1
    small = yield from rect_of(ed, '#insp .seg[data-k="s"] button[data-v="s"]')
    if small:
        click(ed, *center(small)); yield 0.2
    c = yield from P(*L["text"])
    click(ed, *c); yield 0.35
    st = yield from state(ed)
    log("text tool opens editor with focus", bool(st.get("editing")) and st["editing"].get("focused") is True, editing=st.get("editing"))
    wv = ed.webview
    try:
        wv.setMarkedText_selectedRange_replacementRange_("feng zhi", NSMakeRange(8, 0), NSMakeRange(0x7FFFFFFFFFFFFFFF, 0))
        yield 0.2
        wv.setMarkedText_selectedRange_replacementRange_("feng zhi zai zhou wu", NSMakeRange(20, 0), NSMakeRange(0x7FFFFFFFFFFFFFFF, 0))
        yield 0.2
        st = yield from state(ed)
        log("IME marked text visible in editor", "feng zhi zai zhou wu" in ((st.get("editing") or {}).get("value") or ""), value=(st.get("editing") or {}).get("value"))
        wv.insertText_replacementRange_("峰值在周五", NSMakeRange(0x7FFFFFFFFFFFFFFF, 0))
        yield 0.2
        key(ed, "\r")       # 回车 = 换行（多行）
        yield 0.15
        wv.setMarkedText_selectedRange_replacementRange_("bi shang zhou", NSMakeRange(13, 0), NSMakeRange(0x7FFFFFFFFFFFFFFF, 0))
        yield 0.15
        wv.insertText_replacementRange_("比上周多 23%", NSMakeRange(0x7FFFFFFFFFFFFFFF, 0))
        yield 0.3
    except Exception as e:
        log("IME api", False, err=str(e))
    st = yield from state(ed)
    val = (st.get("editing") or {}).get("value")
    log("IME commit + multiline", val == "峰值在周五\n比上周多 23%", value=val)
    shot(ed, "C-05-文字编辑-中文输入.png")
    key(ed, "\x1b")
    yield 0.3
    st = yield from state(ed)
    texts = [o for o in st.get("objs", []) if o["t"] == "text"]
    log("Esc commits text", not st.get("editing") and texts and texts[-1].get("text") == "峰值在周五\n比上周多 23%")
    # 双击文字再编辑
    key(ed, "v"); yield 0.1
    tb = texts[-1] if texts else None
    if tb:
        c = yield from P(tb["x"] + 30, tb["y"] + 20)
        click(ed, *c); yield 0.05
        click(ed, *c, clicks=2); yield 0.4
        st = yield from state(ed)
        log("double-click text re-edits", bool(st.get("editing")) and st["editing"].get("id") == tb["id"])
        key(ed, "\x1b"); yield 0.3
    key(ed, "\x1b"); yield 0.2   # 取消选中
    st = yield from state(ed)
    shot(ed, "C-03-各工具效果.png")

    # —— 选中 / 手柄 / 改样式 / 复制 / 删除 / 撤销 ——
    rect = next(o for o in st["objs"] if o["t"] == "rect")
    c = yield from P(rect["x"] + 1, rect["y"] + rect["h"] / 2)   # 点在边框上
    click(ed, *c); yield 0.25
    st = yield from state(ed)
    log("click selects rect border", st.get("sel") == [rect["id"]])
    se = yield from P(rect["x"] + rect["w"], rect["y"] + rect["h"])
    drag(ed, [se, (se[0] + 30, se[1] + 18)]); yield 0.3
    st = yield from state(ed)
    r2 = next(o for o in st["objs"] if o["id"] == rect["id"])
    log("corner handle resizes", r2["w"] > rect["w"] + 40 and r2["h"] > rect["h"] + 20, before=[rect["w"], rect["h"]], after=[r2["w"], r2["h"]])
    sw = yield from rect_of(ed, '#insp .sw[data-v="#0A84FF"]')
    if sw:
        click(ed, *center(sw)); yield 0.25
    st = yield from state(ed)
    r3 = next(o for o in st["objs"] if o["id"] == rect["id"])
    log("swatch recolors selection", r3.get("c") == "#0A84FF", got=r3.get("c"))
    big = yield from rect_of(ed, '#insp .seg[data-k="s"] button[data-v="l"]')
    if big:
        click(ed, *center(big)); yield 0.25
    st = yield from state(ed)
    log("size L applies", next(o for o in st["objs"] if o["id"] == rect["id"]).get("s") == "l")
    # 箭头：选中看端点手柄（C-04）
    arrow = next(o for o in st["objs"] if o["t"] == "arrow")
    c = yield from P((arrow["a"]["x"] + arrow["b"]["x"]) / 2, (arrow["a"]["y"] + arrow["b"]["y"]) / 2)
    click(ed, *c, mods=SHIFT); yield 0.25
    st = yield from state(ed)
    log("shift-click adds to selection", set(st.get("sel", [])) == {rect["id"], arrow["id"]})
    key(ed, "\x1b"); yield 0.15
    click(ed, *c); yield 0.25
    tip = yield from P(arrow["b"]["x"], arrow["b"]["y"])
    drag(ed, [tip, (tip[0] + 14, tip[1] - 10)]); yield 0.3
    st = yield from state(ed)
    a2 = next(o for o in st["objs"] if o["id"] == arrow["id"])
    log("arrow endpoint drag", abs(a2["b"]["x"] - arrow["b"]["x"]) > 5 and a2["a"] == arrow["a"])
    c = yield from P(rect["x"] + 1, rect["y"] + rect["h"] / 2)
    click(ed, *c); yield 0.3
    shot(ed, "C-04-选中手柄.png")
    n1 = len(st["objs"])
    key(ed, "d", CMD); yield 0.25
    st = yield from state(ed)
    log("⌘D duplicates", len(st["objs"]) == n1 + 1 and st["sel"] != [rect["id"]])
    key(ed, "\x7f"); yield 0.25
    st = yield from state(ed)
    log("Delete removes", len(st["objs"]) == n1)
    h0 = st["hist"]
    key(ed, "z", CMD); yield 0.25
    st = yield from state(ed)
    log("⌘Z undo", len(st["objs"]) == n1 + 1 and st["hist"] == h0 - 1)
    key(ed, "z", CMD | SHIFT); yield 0.25
    st = yield from state(ed)
    log("⇧⌘Z redo", len(st["objs"]) == n1)
    # 框选
    key(ed, "v"); yield 0.1
    a = yield from P(-0.0, -0.0)
    c1 = yield from P(demo["w"] * 0.02, demo["h"] * 0.02)
    c2 = yield from P(demo["w"] * 0.98, demo["h"] * 0.98)
    drag(ed, [c1, c2]); yield 0.3
    st = yield from state(ed)
    log("marquee selects many", len(st.get("sel", [])) >= 8, n=len(st.get("sel", [])))
    key(ed, "\x1b"); yield 0.2
    st = yield from state(ed)
    log("Esc deselects", st.get("sel") == [])

    # —— 缩放 ——
    z0 = st["zoom"]
    key(ed, "=", CMD); yield 0.25
    z1 = (yield from state(ed))["zoom"]
    key(ed, "-", CMD); yield 0.1
    key(ed, "-", CMD); yield 0.25
    z2 = (yield from state(ed))["zoom"]
    key(ed, "0", CMD); yield 0.25
    z3 = (yield from state(ed))["zoom"]
    log("⌘+ / ⌘- / ⌘0 zoom", z1 > z0 and z2 < z1 and z3 == z0, zooms=[z0, z1, z2, z3])
    yield from JS.run(ed, "SB.pinch(0.5,400,300)")
    yield 0.2
    z4 = (yield from state(ed))["zoom"]
    log("pinch bridge zooms", z4 > z3, zoom=z4)
    key(ed, "0", CMD); yield 0.25

    # —— 背景美化（点工具条按钮）——
    bb = yield from rect_of(ed, "#bBg")
    click(ed, *center(bb)); yield 0.4
    st = yield from state(ed)
    log("background panel opens + on", st.get("bgPanel") and st["bg"]["on"])
    sw = yield from rect_of(ed, '#bgGrid [data-bg="ocean"]')
    if sw:
        click(ed, *center(sw)); yield 0.4
    st = yield from state(ed)
    log("background preset applies", st["bg"]["preset"] == "ocean")
    shot(ed, "C-06-背景美化.png")

    # —— 裁剪 ——
    key(ed, "c"); yield 0.3
    st = yield from state(ed)
    cd = st.get("cropDraft") or {}
    nw = yield from P(cd.get("x", 0), cd.get("y", 0))
    tgt = yield from P(demo["w"] * 0.22, demo["h"] * 0.12)
    drag(ed, [nw, tgt]); yield 0.2
    se = yield from P(cd.get("w", 0), cd.get("h", 0))
    tgt2 = yield from P(demo["w"] * 0.97, demo["h"] * 0.9)
    drag(ed, [se, tgt2]); yield 0.3
    st = yield from state(ed)
    log("crop handles adjust", st.get("mode") == "crop" and st["cropDraft"]["x"] > 0 and st["cropDraft"]["w"] < demo["w"], draft=st.get("cropDraft"))
    shot(ed, "C-07-裁剪.png")
    key(ed, "\r"); yield 0.4
    st = yield from state(ed)
    log("⏎ applies crop", st.get("mode") is None and st.get("crop") and st["crop"]["w"] < demo["w"], crop=st.get("crop"))
    shot(ed, "C-06b-背景美化-裁剪后.png")

    # —— 快捷键：复制 / 存入图库 / 存为文件 / 关闭确认 ——
    c0, i0 = len(REC["copies"]), len(REC["ingested"])
    key(ed, "c", CMD)
    yield from wait_for(lambda: len(REC["copies"]) > c0, 10)
    yield 0.4
    log("⌘C copies annotated image", len(REC["copies"]) == c0 + 1)
    if REC["copies"]:
        out = REC["copies"][-1]
        from shotbox import annotate_page
        info = annotate_page.image_info(out)
        st = yield from state(ed)
        pad = round(st["bg"]["pad"] * 2) if st["bg"]["on"] else 0
        log("export keeps native px + 144 DPI", info["w"] == st["crop"]["w"] + 2 * pad and info["h"] == st["crop"]["h"] + 2 * pad and info["dpi"] == 144, info=info)
        types_pb = list(TEST_PB.types() or [])
        log("pasteboard has PNG + TIFF (private board)", "public.png" in types_pb and "public.tiff" in types_pb, types=types_pb[:4])
    key(ed, "s", CMD)
    yield from wait_for(lambda: len(REC["ingested"]) > i0, 10)
    log("⌘S saves into library", len(REC["ingested"]) == i0 + 1)

    def _rows():
        return db.conn().execute("select count(*) from screenshots").fetchone()[0]
    yield from wait_for(lambda: _rows() >= 1, 60, 0.3)
    try:
        n_db = _rows()
    except Exception as e:
        n_db = "err %s" % e
    log("library row written (isolated DB)", isinstance(n_db, int) and n_db >= 1, rows=n_db)
    key(ed, "s", CMD | SHIFT)
    yield from wait_for(lambda: ed.window.attachedSheet() is not None, 10)
    yield 0.6
    sheet = ed.window.attachedSheet()
    log("⇧⌘S opens NSSavePanel sheet on editor", sheet is not None and len(REC["saveas"]) >= 1,
        suggested=REC["saveas"][-1][2] if REC["saveas"] else None)
    if sheet is not None:  # 系统保存面板由面板服务进程绘制，只截自家窗口时拍不到它，这里只验证挂上了
        try:
            sheet.cancel_(None)
        except Exception:
            ed.window.endSheet_(sheet)
        yield 0.6
    # 有改动 → ⌘W 先确认
    key(ed, "a"); yield 0.1
    a = yield from P(demo["w"] * 0.5, demo["h"] * 0.5)
    drag(ed, [a, (a[0] + 60, a[1] - 30)]); yield 0.3
    key(ed, "w", CMD); yield 0.4
    st = yield from state(ed)
    log("⌘W with unsaved changes asks first", st.get("modal") is True and len(editor._EDITORS) == 1)
    shot(ed, "C-10-关闭确认.png")
    key(ed, "\x1b"); yield 0.3
    st = yield from state(ed)
    log("Esc dismisses close dialog", st.get("modal") is False)
    # 红灯（performClose）同样先问
    ed.window.performClose_(None); yield 0.4
    st = yield from state(ed)
    log("red close button asks first", st.get("modal") is True and len(editor._EDITORS) == 1)
    key(ed, "\x1b"); yield 0.3
    # ⏎ 完成 = 复制 + 存入图库 + 关窗
    c0, i0 = len(REC["copies"]), len(REC["ingested"])
    key(ed, "\r")
    yield from wait_for(lambda: len(editor._EDITORS) == 0, 10)
    yield 0.3
    log("⏎ done = copy + save + close", len(REC["copies"]) == c0 + 1 and len(REC["ingested"]) == i0 + 1 and len(editor._EDITORS) == 0,
        overlay=REC["overlay"][-1:] if REC["overlay"] else None)

    # —— 浅色态的工具效果图 ——
    set_appearance("NSAppearanceNameAqua")
    ed = yield from open_and_wait(demo["path"], "demo-2x-light")
    yield 0.5
    yield from JS.run(ed, "SB._.doc.objs.length")
    # 把刚才「完成」时那一套标注原样放回（同一图像坐标），出浅色效果图
    snap_objs = json.dumps([o for o in (st.get("objs") or []) if o["t"] != "arrow" or True])
    yield from JS.run(ed, "(()=>{const d=%s;for(const o of d){delete o.id;SB._.addObj(o)}SB._.render();return 1})()" % snap_objs)
    yield 0.6
    shot(ed, "C-03b-各工具效果-浅色.png")
    yield from JS.run(ed, "SB._.doc.objs.length=0;SB._.render();1")
    ed.dirty = False
    editor.close_editor(ed.eid); yield 0.5

    # —— 超长图 ——
    set_appearance("NSAppearanceNameDarkAqua")
    lg = FIX["long"]
    ed = yield from open_and_wait(lg["path"], "long-1960x30000")
    yield 1.0
    st = yield from state(ed)
    log("long image loads", st.get("loaded") and st.get("h") == lg["h"], zoom=st.get("zoom"), w=st.get("w"), h=st.get("h"))
    fr = ed.window.contentRectForFrameRect_(ed.window.frame())
    log("long image window ≤ 85% visible", fr.size.height <= _visible_wh()[1] * 0.85 + 1, size=[fr.size.width, fr.size.height])
    shot(ed, "C-08-超长图.png")
    for _ in range(6):
        yield from JS.run(ed, "(()=>{const v=SB._.view;v.oy-=900;v.fit=false;SB._.render();return 1})()")
        yield 0.05
    key(ed, "a"); yield 0.1
    drag(ed, [(300, 400), (480, 300)]); yield 0.3
    c0 = len(REC["copies"])
    t0 = time.perf_counter()
    key(ed, "c", CMD)
    while len(REC["copies"]) == c0 and time.perf_counter() - t0 < 30:
        yield 0.1
    ms = int((time.perf_counter() - t0) * 1000)
    if len(REC["copies"]) > c0:
        from shotbox import annotate_page
        info = annotate_page.image_info(REC["copies"][-1])
        log("long image export full-res", info["w"] == lg["w"] and info["h"] == lg["h"] and info["dpi"] == 144, ms=ms, info=info)
    else:
        log("long image export full-res", False, ms=ms)
    ed.dirty = False
    editor.close_editor(ed.eid); yield 0.5

    # —— 小图 1x：最小窗口 ——
    sm = FIX["small"]
    ed = yield from open_and_wait(sm["path"], "small-1x")
    yield 0.5
    fr = ed.window.contentRectForFrameRect_(ed.window.frame())
    log("small image → min 640×460", fr.size.width == 640 and fr.size.height == 460, size=[fr.size.width, fr.size.height])
    st = yield from state(ed)
    log("1x image scale", st.get("scale") == 1 and st.get("zoom") == 100, zoom=st.get("zoom"))
    # 再开同一张：不新开窗口
    editor.open_editor(sm["path"]); yield 0.6
    log("same image reuses window", len(editor._EDITORS) == 1)
    key(ed, "w", CMD); yield 0.6
    log("⌘W closes clean editor", len(editor._EDITORS) == 0)


def _visible_wh():
    vx, vy, vw, vh = editor._mouse_screen_visible()
    return vw, vh


def finish():
    (OUT / "host_results.json").write_text(json.dumps({"results": RESULTS, "rec": REC}, ensure_ascii=False, indent=1, default=str),
                                           encoding="utf-8")
    n_fail = sum(1 for r in RESULTS if not r["ok"])
    print("[host] DONE %d checks, %d failed" % (len(RESULTS), n_fail), flush=True)
    try:
        TEST_PB.clearContents()
        TEST_PB.releaseGlobally()
    except Exception:
        pass
    NSApp.terminate_(None)


def main():
    db.init()
    from werkzeug.serving import make_server
    srv = make_server(config.WEB_HOST, config.WEB_PORT, web.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)
    mainwin.ensure_edit_menu()
    gen = scenario()

    def tick():
        try:
            wait = next(gen)
        except StopIteration:
            finish()
            return
        except Exception:
            traceback.print_exc()
            log("scenario crashed", False, err=traceback.format_exc()[-800:])
            finish()
            return
        AppHelper.callLater(max(0.0, float(wait or 0)), tick)

    AppHelper.callLater(0.3, tick)
    AppHelper.callLater(420, lambda: (log("host timeout", False), finish()))
    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()
