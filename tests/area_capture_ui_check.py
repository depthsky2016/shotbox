#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自研框选引擎：进程内交互验收 + 离屏出界面图（不上屏、不发全局事件、不碰真实剪贴板）。

跑法：
    .venv/bin/python tests/area_capture_ui_check.py [--out DIR] [--no-ocr]

做的事：
 1. 隔离 HOME（/tmp/shotbox-e2e-A-home）+ SHOTBOX_UNATTENDED_CAPTURE=1 + 具名剪贴板
    SHOTBOX_E2E_PASTEBOARD —— 按 C 复制颜色、截文字复制都落到具名剪贴板，绝不动系统剪贴板。
 2. 冻结画面用合成桌面图（tests/area_capture_fixture.py），窗口列表用合成条目。
 3. 覆盖层只 build 不上屏（show=False），合成 NSEvent 直接投给自己的视图：
    拖拽 / Shift / Option / Space / 单击窗口 / 单击桌面 / Esc / 右键 / C 取色 / 窗口模式拖拽。
 4. 离屏渲染（cacheDisplayInRect）出 A-01…A-04 四张界面图。
 5. 截文字：真跑 Vision 二维码 + 本地 OCR，校验复制内容。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path("/tmp/shotbox-e2e-A-home")
PB_NAME = "fyi.jiang.shotbox.e2e.A"


def _isolate():
    HOME.mkdir(parents=True, exist_ok=True)
    cfgdir = HOME / "Library" / "Application Support" / "Shotbox"
    cfgdir.mkdir(parents=True, exist_ok=True)
    cfg = cfgdir / "config.json"
    if not cfg.exists():
        cfg.write_text(json.dumps({"telemetry_enabled": False, "onboarded": True,
                                   "watch_dirs": [], "hotkeys": {}}), encoding="utf-8")
    os.environ["HOME"] = str(HOME)
    os.environ["SHOTBOX_UNATTENDED_CAPTURE"] = "1"
    os.environ["SHOTBOX_E2E_PASTEBOARD"] = PB_NAME
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


_isolate()

import Quartz  # noqa: E402
from AppKit import (NSApplication, NSEvent, NSPasteboard, NSPasteboardTypeString,  # noqa: E402
                    NSBitmapImageFileTypePNG, NSMakePoint, NSMakeRect)
from Foundation import NSURL, NSRunLoop, NSDate  # noqa: E402

from shotbox import capture_area as ca, config  # noqa: E402
from tests.area_capture_fixture import make_fixture, PALETTE  # noqa: E402

assert str(config.DATA).startswith(str(HOME)), config.DATA

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print("[%s] %s %s" % ("PASS" if ok else "FAIL", name, detail), flush=True)


def pump(sec=0.05):
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(sec))


def load_cg(path):
    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)


# ---------- 合成事件 ----------
_MOUSE = {"down": 1, "up": 2, "moved": 5, "dragged": 6, "rdown": 3}


def mouse(view, kind, cg_pt, flags=0):
    """cg_pt：CG 全局（左上原点）点 → view 坐标 → 投给视图。"""
    fx, fy = view.screen.frame[0], view.screen.frame[1]
    ns_y = ca.main_height() - cg_pt[1]                 # CG 全局 → AppKit 全局 → 该屏 view 坐标
    loc = NSMakePoint(cg_pt[0] - fx, ns_y - fy)
    ev = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(  # noqa: E501
        _MOUSE[kind], loc, flags, time.time(), view.window().windowNumber(), None, 0, 1, 1.0)
    {"down": view.mouseDown_, "up": view.mouseUp_, "moved": view.mouseMoved_,
     "dragged": view.mouseDragged_, "rdown": view.rightMouseDown_}[kind](ev)


def key(view, kc, chars="", up=False, flags=0):
    ev = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(  # noqa: E501
        11 if up else 10, NSMakePoint(0, 0), flags, time.time(), view.window().windowNumber(),
        None, chars, chars, False, kc)
    (view.keyUp_ if up else view.keyDown_)(ev)


def flags_changed(view, flags):
    ev = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(  # noqa: E501
        12, NSMakePoint(0, 0), flags, time.time(), view.window().windowNumber(), None, "", "",
        False, 56)
    view.flagsChanged_(ev)


def drag(view, a, b, steps=8, flags=0):
    mouse(view, "down", a, flags)
    for i in range(1, steps + 1):
        t = i / float(steps)
        mouse(view, "dragged", (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), flags)


# ---------- 会话 ----------
def new_session(mode, screens, windows, magnifier=True):
    box = {}
    s = ca.ShotboxAreaSession.alloc().init().setup(
        mode, screens, windows, lambda r: box.setdefault("res", r), magnifier=magnifier,
        show=False)
    s.show()          # show_on_screen=False：只 build，不上屏、不激活
    return s, s.views[0], box


def render(view, out_png):
    """离屏渲染整块屏的内容视图（底图 + 覆盖层）。"""
    content = view.superview()
    b = content.bounds()
    rep = content.bitmapImageRepForCachingDisplayInRect_(b)
    content.cacheDisplayInRect_toBitmapImageRep_(b, rep)
    data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
    data.writeToFile_atomically_(str(out_png), True)
    return out_png


def pb_text():
    return NSPasteboard.pasteboardWithName_(PB_NAME).stringForType_(NSPasteboardTypeString)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "design" / "2026-10-04-截图体验对标CleanShotX"
                                         / "A-框选"))
    ap.add_argument("--no-ocr", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    work = HOME / "work"
    work.mkdir(exist_ok=True)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)          # accessory：不出 Dock 图标

    main_did = Quartz.CGMainDisplayID()
    b = Quartz.CGDisplayBounds(main_did)
    pt_w, pt_h = float(b.size.width), float(b.size.height)
    fx = work / "fixture.png"
    info = make_fixture(str(fx), int(pt_w), int(pt_h), 2.0)
    os.environ["SHOTBOX_CAPTURE_FIXTURE"] = str(fx)   # region_from_cg 等也只读合成图
    img = load_cg(fx)
    scr = ca.FrozenScreen(main_did, (0.0, 0.0, pt_w, pt_h), img, index=0)
    W = info["windows"]
    windows = [(9001, tuple(float(v) for v in W["doc"]), 0),
               (9002, tuple(float(v) for v in W["palette"]), 0)]
    print("screen pt=%sx%s px=%sx%s scale=%.2f" % (pt_w, pt_h, scr.px_w, scr.px_h, scr.sx))

    # ---- 1. 拖拽选区 + 放大镜 + 尺寸标签 → A-01 ----
    pal = W["palette"]
    sw0 = (pal[0] + 32, pal[1] + 38 + 30)            # 第一个色块左上（CG pt）
    a = (pal[0] + 16, pal[1] + 52)
    bpt = (sw0[0] + 2 * 78 + 58, sw0[1] + 78 + 58)   # 第 2 行第 3 个色块右下圆角内侧
    s, v, box = new_session("region", [scr], windows)
    mouse(v, "moved", a)
    drag(v, a, bpt)
    sel = v._sel
    exp_w, exp_h = bpt[0] - a[0], bpt[1] - a[1]
    check("drag selection size", abs(sel[2] - exp_w) < 0.01 and abs(sel[3] - exp_h) < 0.01,
          "sel=%s" % (tuple(round(x, 1) for x in sel),))
    check("loupe visible while dragging", v._loupe is not None)
    render(v, out / "A-01-拖选中-放大镜与尺寸标签.png")
    # Shift：正方形
    mouse(v, "dragged", bpt, flags=ca._SHIFT)
    check("shift square", abs(v._sel[2] - v._sel[3]) < 0.01, "sel=%s" % (v._sel,))
    # Option：从中心
    mouse(v, "dragged", bpt, flags=ca._OPTION)
    cx = v._sel[0] + v._sel[2] / 2.0
    check("option from center", abs(cx - (a[0] - scr.frame[0])) < 0.01, "sel=%s" % (v._sel,))
    # 修饰键松开（flagsChanged）→ 回到普通矩形
    flags_changed(v, 0)
    check("flags release restores rect", abs(v._sel[2] - exp_w) < 0.01)
    # Space 平移
    before = v._sel
    key(v, 49, " ")
    s.active = v
    mouse(v, "dragged", (bpt[0] + 40, bpt[1] + 30))
    moved = v._sel
    check("space moves selection",
          abs(moved[0] - before[0] - 40) < 0.01 and abs(moved[1] - (before[1] - 30)) < 0.01
          and abs(moved[2] - before[2]) < 0.01, "before=%s after=%s" % (before, moved))
    key(v, 49, " ", up=True)
    mouse(v, "dragged", (bpt[0] + 60, bpt[1] + 40))
    check("resize continues after space", abs(v._sel[2] - before[2] - 20) < 0.01,
          "sel=%s" % (v._sel,))
    mouse(v, "up", (bpt[0] + 60, bpt[1] + 40))
    res = box.get("res")
    check("mouse up finishes region", res is not None and res["kind"] == "region")
    gimg, scale, ns_rect, kind = ca.render_result(res)
    check("region crop px = pt×2", Quartz.CGImageGetWidth(gimg) == round(res["view_rect"][2] * 2)
          or abs(Quartz.CGImageGetWidth(gimg) - res["view_rect"][2] * 2) <= 1,
          "crop=%dx%d" % (Quartz.CGImageGetWidth(gimg), Quartz.CGImageGetHeight(gimg)))

    # ---- 2. C 取色（具名剪贴板）----
    s, v, box = new_session("region", [scr], windows)
    sw_center = (sw0[0] + 32, sw0[1] + 32)           # 第一个色块中心 #0A84FF
    mouse(v, "moved", sw_center)
    check("loupe hex at swatch", v._loupe["hex"] == PALETTE[0], v._loupe["hex"])
    key(v, 8, "c")
    pump(0.2)
    check("C copies hex", pb_text() == PALETTE[0], "pasteboard=%r" % pb_text())
    check("C keeps session", not s.ended)
    key(v, 53, "\x1b")
    check("Esc cancels (result None)", s.ended and box.get("res", "x") is None)

    # ---- 3. 悬停高亮 + 单击窗口 → A-02 ----
    s, v, box = new_session("region", [scr], windows)
    doc = W["doc"]
    hp = (doc[0] + 214, doc[1] + 242)                # 悬停在正文一行字上：放大镜里能看到字形像素
    mouse(v, "moved", hp)
    hv = v._hover
    exp = (doc[0], pt_h - (doc[1] + doc[3]), doc[2], doc[3])
    check("hover highlights doc window", hv is not None and
          all(abs(hv[i] - exp[i]) < 0.01 for i in range(4)), "hover=%s" % (hv,))
    render(v, out / "A-02-悬停高亮窗口.png")
    mouse(v, "down", hp)
    mouse(v, "dragged", (hp[0] + 2, hp[1] + 1))        # < 4pt 仍算单击
    mouse(v, "up", (hp[0] + 2, hp[1] + 1))
    res = box.get("res")
    check("click = window capture", res is not None and res["kind"] == "window"
          and res["wid"] == 9001, "res=%s" % ({k: res[k] for k in ("kind", "wid")} if res else None))
    # 单击空桌面 = 整屏
    s, v, box = new_session("region", [scr], windows)
    dp = (pt_w * 0.5, pt_h * 0.86)
    mouse(v, "down", dp)
    mouse(v, "up", dp)
    check("click desktop = full screen", (box.get("res") or {}).get("kind") == "screen")
    # 右键取消
    s, v, box = new_session("region", [scr], windows)
    mouse(v, "rdown", dp)
    check("right click cancels", s.ended and box.get("res", "x") is None)
    # 窗口模式：拖拽不出选区，松手按单击处理；提示条
    s, v, box = new_session("window", [scr], windows)
    pp = (pal[0] + 300, pal[1] + 300)
    mouse(v, "moved", pp)
    check("window mode no loupe", v._loupe is None)
    render(v, out / "A-02b-窗口模式悬停.png")
    drag(v, pp, (pp[0] + 120, pp[1] + 80))
    check("window mode drag makes no selection", v._sel is None)
    mouse(v, "up", (pp[0] + 120, pp[1] + 80))
    check("window mode release = window under cursor",
          (box.get("res") or {}).get("wid") == 9002, str((box.get("res") or {}).get("wid")))

    # 太小的拖拽（< 4pt 宽）按单击
    s, v, box = new_session("region", [scr], windows)
    tp = (doc[0] + 100, doc[1] + 200)
    drag(v, tp, (tp[0] + 30, tp[1] + 2))
    mouse(v, "up", (tp[0] + 30, tp[1] + 2))
    check("thin drag (<4pt high) = click", (box.get("res") or {}).get("kind") == "window")

    # ---- 4. 截文字提示态 → A-03；结果提示 → A-04 ----
    s, v, box = new_session("text", [scr], windows)
    dt = W["doc_text"]
    ta = (dt[0] - 6, dt[1] - 4)
    tb = (dt[0] + dt[2] - 160, dt[1] + dt[3] - 8)
    mouse(v, "moved", ta)
    drag(v, ta, tb)
    render(v, out / "A-03-截文字提示态.png")
    mouse(v, "up", tb)
    res = box.get("res")
    gimg, scale, ns_rect, kind = ca.render_result(res)
    if not args.no_ocr:
        t0 = time.perf_counter()
        typ, text = ca.run_text_capture(gimg, scale, ns_rect)
        dt_ms = (time.perf_counter() - t0) * 1000
        check("text capture OCR", typ == "text" and "截取文字" in text.replace(" ", ""),
              "type=%s %.0fms chars=%d" % (typ, dt_ms, ca.text_char_count(text)))
        check("text copied to named pasteboard", (pb_text() or "").strip() == text.strip())
        pump(0.3)
        render_toast(out / "A-04-截文字结果提示.png", fx, ns_rect, pt_h,
                     "已复制 %d 字" % ca.text_char_count(text), ca.first_line_preview(text))
        # 二维码优先
        qr = W["qr_card"]
        got = ca.region_from_cg(qr)
        typ, text = ca.run_text_capture(got[0], got[1], got[2])
        check("QR decoded first", typ == "barcode" and text == info["qr_text"],
              "type=%s text=%r" % (typ, text))
        # 纯色区域：明说没识别到
        blank = (pt_w * 0.55, pt_h * 0.55, 40, 30)
        got = ca.region_from_cg(blank)
        typ, text = ca.run_text_capture(got[0], got[1], got[2])
        check("no text → empty", typ == "empty", typ)
        pump(0.3)

    # ---- 4b. 双屏（合成）：副屏 @1x 在主屏右侧偏下；拖拽 / 悬停 / 结果坐标 ----
    sec_frame = (pt_w, -300.0, 1280.0, 800.0)          # AppKit 全局：右侧、底边比主屏低 300 pt
    cs1 = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    c1 = Quartz.CGBitmapContextCreate(None, 1280, 800, 8, 0, cs1, Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(c1, 0.9, 0.3, 0.2, 1)
    Quartz.CGContextFillRect(c1, Quartz.CGRectMake(0, 0, 1280, 800))
    sec = ca.FrozenScreen(99, sec_frame, Quartz.CGBitmapContextCreateImage(c1), index=1)
    # 副屏上的一个窗口（CG 全局）：副屏 CG 原点 = (pt_w, pt_h - (-300 + 800)) = (pt_w, pt_h - 500)
    sec_cg_top = pt_h - (sec_frame[1] + sec_frame[3])
    win2 = (9100, (pt_w + 100.0, sec_cg_top + 50.0, 400.0, 300.0), 0)
    box2 = {}
    s2 = ca.ShotboxAreaSession.alloc().init().setup(
        "region", [scr, sec], windows + [win2], lambda r: box2.setdefault("res", r), show=False)
    s2.show()
    v2 = s2.views[1]
    hp2 = (pt_w + 300.0, sec_cg_top + 200.0)
    mouse(v2, "moved", hp2)
    exp_hover = (100.0, 800.0 - 50.0 - 300.0, 400.0, 300.0)
    check("2nd screen hover rect (view coords)", v2._hover is not None and
          all(abs(v2._hover[i] - exp_hover[i]) < 0.01 for i in range(4)), "hover=%s" % (v2._hover,))
    da, db = (pt_w + 20.0, sec_cg_top + 20.0), (pt_w + 220.0, sec_cg_top + 120.0)
    drag(v2, da, db)
    mouse(v2, "dragged", (pt_w + 5000.0, sec_cg_top + 120.0))   # 拖出副屏右边：夹在副屏内
    check("2nd screen drag clamped to its own screen", abs(v2._sel[0] + v2._sel[2] - 1280.0) < 0.01,
          "sel=%s" % (v2._sel,))
    mouse(v2, "dragged", db)
    mouse(v2, "up", db)
    res2 = box2.get("res")
    gimg2, scale2, ns2, _k = ca.render_result(res2)
    check("2nd screen result → global NS rect", res2 and res2["screen"].index == 1 and
          all(abs(a - b) < 0.01 for a, b in zip(ns2, (pt_w + 20.0, -300.0 + 800.0 - 120.0, 200.0, 100.0))),
          "ns=%s" % (ns2,))
    check("2nd screen @1x crop px", (Quartz.CGImageGetWidth(gimg2), Quartz.CGImageGetHeight(gimg2))
          == (200, 100) and abs(scale2 - 1.0) < 1e-6, "scale=%s" % scale2)
    check("NS→CG roundtrip of 2nd-screen rect", all(abs(a - b) < 0.01 for a, b in zip(
        ca.ns_to_cg(ns2, pt_h), (pt_w + 20.0, sec_cg_top + 20.0, 200.0, 100.0))))

    # ---- 5. 写 PNG：尺寸 / DPI / 色彩空间 ----
    from PIL import Image
    p = work / "dpi_check.png"
    gimg, _px = ca.crop(scr, (100.0, 100.0, 333.5, 201.25))
    ca.write_png(gimg, str(p), scr.sx)
    im = Image.open(p)
    check("png px size", im.size == (667, 403) or abs(im.size[0] - 667) <= 1, "size=%s" % (im.size,))
    check("png dpi 144", abs(im.info.get("dpi", (0, 0))[0] - 144) < 0.5, "dpi=%s" % (im.info.get("dpi"),))
    # 色彩空间：把合成图挂上本机显示器的色彩配置（与真实冻结图同一种），写出后应带 ICC
    disp_cs = Quartz.CGDisplayCopyColorSpace(main_did)
    tagged = Quartz.CGImageCreateCopyWithColorSpace(gimg, disp_cs)
    ca.write_png(tagged, str(work / "icc_check.png"), 2.0)
    icc = Image.open(work / "icc_check.png").info.get("icc_profile") or b""
    check("png keeps ICC profile (display colorspace)", len(icc) > 0, "icc=%d bytes" % len(icc))

    ok = sum(1 for r in RESULTS if r[1])
    print("\n%d/%d passed" % (ok, len(RESULTS)))
    (HOME / "ui_check_results.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=1),
                                                encoding="utf-8")
    return 0 if ok == len(RESULTS) else 1


def render_toast(out_png, fixture_png, ns_rect, pt_h, title, sub):
    """A-04：截文字结束后的画面 = 合成桌面（覆盖层已收起）+ 选区旁的提示浮窗。"""
    from PIL import Image
    w, h = ca.Toast.measure(title, sub)
    pad = ca.Toast.SHADOW_PAD
    from AppKit import NSPanel, NSBackingStoreBuffered
    vis = (0.0, 0.0, 10000.0, pt_h - 28)      # 合成桌面：菜单栏 28 pt
    tx, ty = ca.toast_origin(ns_rect, w, h, vis)
    p = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(0, 0, w + 2 * pad, h + 2 * pad), 0, NSBackingStoreBuffered, False)
    tv = ca.ShotboxAreaToastView.alloc().initWithFrame_(NSMakeRect(0, 0, w + 2 * pad, h + 2 * pad))
    tv.title, tv.sub, tv.state = title, sub, "ok"
    p.setContentView_(tv)
    b = tv.bounds()
    rep = tv.bitmapImageRepForCachingDisplayInRect_(b)
    tv.cacheDisplayInRect_toBitmapImageRep_(b, rep)
    tmp = HOME / "work" / "toast.png"
    rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {}).writeToFile_atomically_(
        str(tmp), True)
    bg = Image.open(fixture_png).convert("RGBA")
    t = Image.open(tmp).convert("RGBA")
    want = (int(round((w + 2 * pad) * 2)), int(round((h + 2 * pad) * 2)))
    if t.size != want:
        t = t.resize(want, Image.LANCZOS)
    X = int(round((tx - pad) * 2))
    Y = int(round((pt_h - ty - h - pad) * 2))
    bg.alpha_composite(t, (X, Y))
    bg.convert("RGB").save(out_png)
    return out_png


if __name__ == "__main__":
    sys.exit(main())
