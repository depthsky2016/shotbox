#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""截后缩略图卡片 + 钉图（B 路）真机端到端验收（可重复执行，手动跑，不进 unittest discover）。

跑法：
    .venv/bin/python tests/e2e_quick_access.py [out_dir]               # 77 项功能检查 + 设计图
    .venv/bin/python tests/e2e_quick_access.py [out_dir] --shots-only  # 只出设计图（B-01…B-07）

安全边界：
- 自动切到隔离 HOME（/tmp/shotbox-e2e-B-home）+ 端口 5202 + SHOTBOX_NO_HOTKEY=1 重新执行自己；
  开跑断言 DATA 落在隔离 HOME、遥测关闭。绝不碰真实库 / 配置 / 遥测。
- 只操作自己的窗口：合成 NSEvent 直接投给自己的面板 / 视图，不发任何全局鼠标键盘事件；
  不发起真实拖拽会话（拖放到访达需人手实测）。
- 复制写进私有命名剪贴板（不碰系统剪贴板）；访达 / 标注窗 / 主窗口的回调只记录不打开。
- 截图只截自己的窗口（下面垫一扇自己的合成壁纸窗）；屏幕锁着时窗口服务器不出图，
  改为进程内离屏合成（report.json 的 shots 字段标明每张是哪种）。
- 素材全是合成示例图（无真实目录 / 个人内容），首次运行自动生成到隔离 HOME/fixtures。
"""
import json
import os
import statistics
import sys
import threading
import time
import traceback

HOME = "/tmp/shotbox-e2e-B-home"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("HOME") != HOME:
    env = dict(os.environ, HOME=HOME, SHOTBOX_WEB_PORT="5202", SHOTBOX_NO_HOTKEY="1", PYTHONUTF8="1")
    env.pop("__CFBundleIdentifier", None)
    os.makedirs(HOME, exist_ok=True)
    os.execve(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:], env)
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
OUT = ARGS[0] if ARGS else os.path.join(HOME, "out")
SHOTS_ONLY = "--shots-only" in sys.argv
os.makedirs(OUT, exist_ok=True)
FIX = os.path.join(HOME, "fixtures")
CFG_DIR = os.path.join(HOME, "Library", "Application Support", "Shotbox")
os.makedirs(CFG_DIR, exist_ok=True)
os.makedirs(os.path.join(HOME, "Desktop"), exist_ok=True)
BASE_CFG = {"telemetry_enabled": False, "onboarded": True, "clipboard_enabled": False,
            "clipboard_text_enabled": False, "watch_dirs": [], "hotkeys": {},
            "qa_position": "right", "qa_autoclose_sec": 0}


def write_cfg(**kw):
    c = dict(BASE_CFG)
    c.update(kw)
    with open(os.path.join(CFG_DIR, "config.json"), "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


write_cfg()
sys.path.insert(0, ROOT)
from shotbox import config, telemetry  # noqa: E402

assert str(config.DATA).startswith(HOME), config.DATA
assert telemetry._enabled() is False

import Quartz  # noqa: E402
from AppKit import (  # noqa: E402
    NSApplication, NSWindow, NSImageView, NSImage, NSEvent, NSMakeRect, NSMakePoint, NSPasteboard,
    NSPasteboardTypePNG, NSPasteboardTypeString, NSAppearance, NSAppearanceNameAqua,
    NSAppearanceNameDarkAqua, NSScreen,
)
from Foundation import NSObject, NSTimer, NSProcessInfo, NSURL  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from shotbox import db, pipeline, actions, quick_access as qa, overlay, pin  # noqa: E402
from shotbox import app as appmod  # noqa: E402

# ---------------- 合成示例素材（无任何真实目录 / 个人内容）----------------
from PIL import ImageFilter, ImageFont  # noqa: E402
import random  # noqa: E402
CJK = "/System/Library/Fonts/Hiragino Sans GB.ttc"
MONO = "/System/Library/Fonts/SFNSMono.ttf"
SANS = "/System/Library/Fonts/SFNS.ttf"


def f(path, size):
    return ImageFont.truetype(path, size)


def save(im, name):
    p = os.path.join(FIX, name)
    im.save(p, "PNG", dpi=(144, 144))


def dashboard():
    W, H = 2400, 1500
    im = Image.new("RGB", (W, H), (246, 247, 250))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 76], fill=(255, 255, 255))
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        d.ellipse([28 + i * 40, 26, 52 + i * 40, 50], fill=c)
    d.text((W // 2 - 120, 18), "本周概览 · Overview", font=f(CJK, 34), fill=(40, 44, 52))
    d.rectangle([0, 76, 420, H], fill=(236, 238, 243))
    for i, t in enumerate(["概览", "项目", "团队", "报表", "设置"]):
        y = 130 + i * 78
        if i == 0:
            d.rounded_rectangle([24, y - 14, 396, y + 50], 14, fill=(214, 222, 240))
        d.text((64, y), t, font=f(CJK, 34), fill=(52, 58, 70))
    cards = [("活跃用户", "12,480", (88, 101, 242)), ("新增订单", "3,215", (34, 166, 120)),
             ("转化率", "4.8%", (234, 128, 52))]
    for i, (k, v, col) in enumerate(cards):
        x = 480 + i * 620
        d.rounded_rectangle([x, 130, x + 580, 400], 24, fill=(255, 255, 255))
        d.text((x + 40, 170), k, font=f(CJK, 34), fill=(110, 116, 130))
        d.text((x + 40, 240), v, font=f(SANS, 96), fill=col)
    d.rounded_rectangle([480, 450, 2300, 1420], 24, fill=(255, 255, 255))
    d.text((530, 490), "近 12 周趋势", font=f(CJK, 36), fill=(52, 58, 70))
    random.seed(3)
    for i in range(12):
        h = random.randint(220, 720)
        x = 560 + i * 140
        d.rounded_rectangle([x, 1360 - h, x + 80, 1360], 12, fill=(120, 132, 246) if i % 3 else (88, 101, 242))
    save(im, "fixture_dashboard.png")


def code():
    W, H = 1800, 1100
    im = Image.new("RGB", (W, H), (30, 32, 38))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 64], fill=(40, 42, 50))
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        d.ellipse([24 + i * 36, 22, 44 + i * 36, 42], fill=c)
    d.text((W // 2 - 90, 16), "layout.py", font=f(MONO, 28), fill=(190, 194, 205))
    code_lines = [
        [("def ", (198, 120, 221)), ("stack_origins", (97, 175, 239)), ("(vf, heights, position):", (220, 223, 228))],
        [("    x, y, w, h = ", (220, 223, 228)), ("vf", (229, 192, 123))],
        [("    # 最新一张贴角落，越旧越靠上", (110, 118, 135))],
        [("    out, cur = ", (220, 223, 228)), ("[], ", (220, 223, 228)), ("y + MARGIN", (209, 154, 102))],
        [("    for ", (198, 120, 221)), ("h ", (220, 223, 228)), ("in ", (198, 120, 221)), ("heights:", (220, 223, 228))],
        [("        out.append((x, cur))", (220, 223, 228))],
        [("        cur += h + GAP", (220, 223, 228))],
        [("    return ", (198, 120, 221)), ("out", (220, 223, 228))],
        [],
        [("class ", (198, 120, 221)), ("CardModel", (229, 192, 123)), (":", (220, 223, 228))],
        [('    """一张卡片背后的状态"""', (152, 195, 121))],
        [("    def ", (198, 120, 221)), ("request_discard", (97, 175, 239)), ("(self):", (220, 223, 228))],
        [("        if ", (198, 120, 221)), ("self.ingest == ", (220, 223, 228)), ('"pending"', (152, 195, 121)), (":", (220, 223, 228))],
        [("            return ", (198, 120, 221)), ('"deferred"', (152, 195, 121))],
    ]
    for i, segs in enumerate(code_lines):
        y = 110 + i * 64
        d.text((40, y), "%3d" % (i + 1), font=f(MONO, 30), fill=(90, 96, 110))
        x = 140
        for t, col in segs:
            fnt = f(CJK, 30) if any(ord(ch) > 0x2E80 for ch in t) else f(MONO, 30)
            d.text((x, y), t, font=fnt, fill=col)
            x += d.textlength(t, font=fnt)
    save(im, "fixture_code.png")


def article_long():
    W, H = 1280, 5600
    im = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.text((80, 90), "示例长文：如何整理一周的截图", font=f(CJK, 56), fill=(24, 26, 32))
    d.text((80, 180), "合成示例 · 10 月 4 日", font=f(CJK, 30), fill=(130, 136, 148))
    para = "这是一段用于测试的合成文字，内容不涉及任何真实信息。Shotbox 会在截完之后立刻存好，并识别其中的文字，之后用一个词就能找回来。"
    y = 280
    n = 0
    while y < H - 200:
        if n % 4 == 0:
            d.text((80, y), "第 %d 节 · 小标题示例" % (n // 4 + 1), font=f(CJK, 42), fill=(30, 34, 44))
            y += 90
        for k in range(0, len(para), 30):
            d.text((80, y), para[k:k + 30], font=f(CJK, 34), fill=(60, 64, 74))
            y += 56
        y += 40
        if n % 4 == 2:
            d.rounded_rectangle([80, y, W - 80, y + 300], 18, fill=(238, 242, 250))
            y += 340
        n += 1
    save(im, "fixture_article_long.png")


def note():
    W, H = 1400, 900
    im = Image.new("RGB", (W, H), (255, 252, 240))
    d = ImageDraw.Draw(im)
    d.text((70, 60), "会议要点（示例）", font=f(CJK, 52), fill=(40, 36, 28))
    items = ["确认卡片位置：右下角，可改左下", "连截三张自动向上堆叠", "拖出即复制文件，不移动原图",
             "悬停显示复制与复制文字", "钉图支持滚轮缩放和透明度"]
    for i, t in enumerate(items):
        y = 170 + i * 120
        d.ellipse([74, y + 14, 98, y + 38], fill=(234, 128, 52))
        d.text((124, y), t, font=f(CJK, 40), fill=(60, 54, 44))
    save(im, "fixture_note.png")


def wallpaper(name, dark):
    W, H = 1600, 1100
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    top = (28, 36, 72) if dark else (190, 210, 240)
    bot = (70, 40, 96) if dark else (236, 214, 236)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3)))
    blob = Image.new("RGB", (W, H), (0, 0, 0))
    bd = ImageDraw.Draw(blob)
    bd.ellipse([200, 300, 900, 1000], fill=(60, 110, 200) if dark else (150, 190, 250))
    bd.ellipse([900, 100, 1500, 700], fill=(150, 70, 160) if dark else (250, 190, 220))
    blob = blob.filter(ImageFilter.GaussianBlur(160))
    im = Image.blend(im, blob, 0.35)
    # 一扇合成的文档窗口（左上），让卡片后面有内容
    d = ImageDraw.Draw(im)
    win = (0, 0, 820, 640)
    d.rounded_rectangle(win, 20, fill=(38, 40, 46) if dark else (252, 252, 253))
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        d.ellipse([24 + i * 34, 22, 42 + i * 34, 40], fill=c)
    col = (120, 124, 136) if dark else (180, 184, 194)
    for i in range(9):
        d.rounded_rectangle([60, 110 + i * 54, 60 + (720 if i % 3 else 520), 132 + i * 54], 8, fill=col)
    im.save(os.path.join(FIX, name), "PNG")



def ensure_fixtures():
    os.makedirs(FIX, exist_ok=True)
    need = ["fixture_dashboard.png", "fixture_code.png", "fixture_article_long.png",
            "fixture_note.png", "wall_dark.png", "wall_light.png"]
    if all(os.path.exists(os.path.join(FIX, n)) for n in need):
        return
    dashboard()
    code()
    article_long()
    note()
    wallpaper("wall_dark.png", True)
    wallpaper("wall_light.png", False)


ensure_fixtures()


def reset_db():
    """只删隔离 HOME 里的库：功能检查用带色块的变体、设计图用原样素材，分开跑才不会互相去重。"""
    assert str(config.DB_PATH).startswith(HOME)
    for name in os.listdir(CFG_DIR):
        if name.startswith("shotbox.db"):
            os.remove(os.path.join(CFG_DIR, name))
    db.init()


reset_db()
APP = NSApplication.sharedApplication()
APP.setActivationPolicy_(1)
PB = NSPasteboard.pasteboardWithName_("fyi.jiang.shotbox.e2e-B")
RESULTS = []
CALLS = []


def ok(name, cond, detail=""):
    RESULTS.append({"check": name, "ok": bool(cond), "detail": str(detail)})
    print(("  ✓ " if cond else "  ✗ ") + name + (("  · " + str(detail)) if detail else ""), flush=True)


# ---------------- 回调：真实代码路径 + 不打扰用户 ----------------
class _FakeApp:
    def refresh_count(self):
        pass

    def refresh_recent(self):
        pass


def _copy_image(rec):
    actions._do_copy_image(rec["path"], PB)
    CALLS.append(("copy_image", rec["path"]))


def _copy_text(rec):
    PB.clearContents()
    PB.setString_forType_(rec.get("ocr_text") or "", NSPasteboardTypeString)
    CALLS.append(("copy_text", rec.get("ocr_text")))


qa.CALLBACKS.update({
    "copy_image": _copy_image,
    "copy_text": _copy_text,
    "pin": lambda rec: (CALLS.append(("pin", rec.get("origin_rect"))),
                        pin.show(rec["path"], rect=rec.get("origin_rect"))),
    "annotate": lambda rec: CALLS.append(("annotate", rec["path"])),
    "discard": lambda rec: (CALLS.append(("discard", rec.get("id"))),
                            appmod.Shotbox._cb_discard(_FakeApp(), rec)),
    "view_in_app": lambda rec: CALLS.append(("view_in_app", rec.get("id"))),
})
actions.reveal = lambda p: CALLS.append(("reveal", p)) or True
from shotbox import editor  # noqa: E402
editor.open_editor = lambda p: CALLS.append(("editor", p))


# ---------------- 素材 ----------------
_VAR = [0]


def variant(name, scale=None, clean=False):
    """fixture 的独立变体（dhash 不同，免得被去重），落在隔离 DATA/shots。
    clean=True：设计图用，原样复制不加色块（同一张每次运行只入库一次）。"""
    _VAR[0] += 1
    n = _VAR[0]
    im = Image.open(os.path.join(FIX, name)).convert("RGB")
    if scale:
        im = im.resize(scale)
    if clean:
        p = os.path.join(str(config.DATA), "shots", "shot_e2e_%d_%s" % (n, name))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        im.save(p, "PNG", dpi=(144, 144))
        return p
    d = ImageDraw.Draw(im)
    w, h = im.size
    bx = int((n * 0.137 % 0.7) * w)
    by = int((n * 0.291 % 0.7) * h)
    d.rectangle([bx, by, bx + w // 5, by + min(h // 4, w // 4)],
                fill=((n * 53) % 255, (n * 97) % 255, (n * 31) % 255))
    p = os.path.join(str(config.DATA), "shots", "shot_e2e_%d_%s" % (n, name))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    im.save(p, "PNG", dpi=(144, 144))
    return p


def ingest_async(path, route="shutter", then_present=False):
    def _w():
        rec = None
        try:
            rec = pipeline.ingest(path, captured_epoch=time.time(), route=route,
                                  source_app=("com.example.e2e", "示例 App"))
        except Exception as e:
            print("ingest failed", e, flush=True)
        if then_present and rec:
            overlay.present(rec)
        else:
            overlay.capture_ingested(path, rec)
    threading.Thread(target=_w, daemon=True).start()


# ---------------- 事件 ----------------
def _uptime():
    return NSProcessInfo.processInfo().systemUptime()


def mouse(win, typ, view, pt=None, clicks=1, mods=0):
    if pt is None:
        b = view.bounds()
        pt = (b.size.width / 2.0, b.size.height / 2.0)
    p = view.convertPoint_toView_(NSMakePoint(*pt), None)
    return NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
        typ, p, mods, _uptime(), win.windowNumber(), None, 0, clicks, 1.0)


def click(win, view, pt=None, clicks=1):
    win.sendEvent_(mouse(win, 1, view, pt, clicks))
    win.sendEvent_(mouse(win, 2, view, pt, clicks))


def key(win, chars, code, mods=0):
    return NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
        10, NSMakePoint(0, 0), mods, _uptime(), win.windowNumber(), None, chars, chars, False, code)


def scroll(dy, option=False):
    cg = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, int(dy))
    if option:
        Quartz.CGEventSetFlags(cg, Quartz.kCGEventFlagMaskAlternate)
    return NSEvent.eventWithCGEvent_(cg)


class _Mag:
    def __init__(self, m):
        self.m = m

    def magnification(self):
        return self.m


# ---------------- 卡片查询 ----------------
def cards():
    out = []
    for items in qa._STACKS.values():
        out += [it for it in items if it.alive and isinstance(it, qa._Card)]
    return out


def card_for(path):
    m = qa._lookup(path)
    return m.card if m is not None else None


def close_everything():
    for items in list(qa._STACKS.values()):
        for it in list(items):
            it.close(animate=False)
    for p in list(pin._PINS):
        p.close()


def frame_t(w):
    f = w.frame()
    return (round(f.origin.x, 1), round(f.origin.y, 1), round(f.size.width, 1), round(f.size.height, 1))


# ---------------- 截图（只截自己的窗口）----------------
def screen_locked():
    d = Quartz.CGSessionCopyCurrentDictionary() or {}
    return bool(d.get("CGSSessionScreenIsLocked"))


SHOT_LOG = {}


def _save_cg(img, path):
    url = NSURL.fileURLWithPath_(path)
    dest = Quartz.CGImageDestinationCreateWithURL(url, "public.png", 1, None)
    Quartz.CGImageDestinationAddImage(dest, img, None)
    Quartz.CGImageDestinationFinalize(dest)


def _wall_cg(dark):
    p = os.path.join(FIX, "wall_dark.png" if dark else "wall_light.png")
    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(p), None)
    return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)


_BACKDROP = [None]


def backdrop(region, dark):
    """真截图模式：在要截的区域后面垫一扇自己的合成壁纸窗（只截自己的窗口）。"""
    if _BACKDROP[0] is not None:
        _BACKDROP[0].orderOut_(None)
    x, y, w, h = region
    win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(x, y, w, h), 0, 2, False)
    win.setLevel_(2)
    iv = NSImageView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
    iv.setImageScaling_(0)
    img = NSImage.alloc().initWithContentsOfFile_(
        os.path.join(FIX, "wall_dark.png" if dark else "wall_light.png"))
    iv.setImage_(img)
    win.setContentView_(iv)
    win.setIgnoresMouseEvents_(True)
    win.orderFrontRegardless()
    _BACKDROP[0] = win
    return win


def _rounded(ctx, r, rad):
    p = Quartz.CGPathCreateWithRoundedRect(r, rad, rad, None)
    Quartz.CGContextAddPath(ctx, p)


def composite(out, region, windows, dark):
    """锁屏期间的离屏合成：壁纸 + 窗口阴影 + 材质近似（模糊壁纸 + 着色）+ 各窗口 layer 树。"""
    S = 2.0
    rx, ry, rw, rh = region
    W, H = int(rw * S), int(rh * S)
    cs = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    ctx = Quartz.CGBitmapContextCreate(None, W, H, 8, 0, cs, Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextScaleCTM(ctx, S, S)
    wall = _wall_cg(dark)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, rw, rh), wall)
    base = Quartz.CGBitmapContextCreateImage(ctx)
    from Quartz import CIImage, CIFilter, CIContext
    ci = CIImage.imageWithCGImage_(base)
    blur = CIFilter.filterWithName_("CIGaussianBlur")
    blur.setValue_forKey_(ci.imageByClampingToExtent(), "inputImage")
    blur.setValue_forKey_(40.0, "inputRadius")
    sat = CIFilter.filterWithName_("CIColorControls")
    sat.setValue_forKey_(blur.valueForKey_("outputImage"), "inputImage")
    sat.setValue_forKey_(1.6, "inputSaturation")
    blurred = CIContext.contextWithOptions_(None).createCGImage_fromRect_(
        sat.valueForKey_("outputImage"), ci.extent())
    for win in windows:
        f = win.frame()
        lx, ly, lw, lh = f.origin.x - rx, f.origin.y - ry, f.size.width, f.size.height
        r = Quartz.CGRectMake(lx, ly, lw, lh)
        is_card = isinstance(win, qa._QAPanel)
        rad = qa._RADIUS if is_card else pin._RADIUS
        Quartz.CGContextSaveGState(ctx)
        Quartz.CGContextSetAlpha(ctx, win.alphaValue())
        Quartz.CGContextBeginTransparencyLayer(ctx, None)
        Quartz.CGContextSaveGState(ctx)
        Quartz.CGContextSetShadowWithColor(ctx, Quartz.CGSizeMake(0, -10), 30,
                                           Quartz.CGColorCreateGenericRGB(0, 0, 0, 0.5 if dark else 0.28))
        _rounded(ctx, r, rad)
        Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
        Quartz.CGContextFillPath(ctx)
        Quartz.CGContextRestoreGState(ctx)
        # 阴影只留在窗外：窗内先还原壁纸（半透明钉图不该透出阴影底色）
        Quartz.CGContextSaveGState(ctx)
        _rounded(ctx, r, rad)
        Quartz.CGContextClip(ctx)
        Quartz.CGContextSetBlendMode(ctx, Quartz.kCGBlendModeCopy)
        Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, rw, rh), base)
        Quartz.CGContextRestoreGState(ctx)
        if is_card:
            Quartz.CGContextSaveGState(ctx)
            _rounded(ctx, r, rad)
            Quartz.CGContextClip(ctx)
            Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, rw, rh), blurred)
            if dark:
                Quartz.CGContextSetRGBFillColor(ctx, 0.16, 0.16, 0.17, 0.78)
            else:
                Quartz.CGContextSetRGBFillColor(ctx, 0.965, 0.965, 0.97, 0.80)
            Quartz.CGContextFillRect(ctx, r)
            Quartz.CGContextRestoreGState(ctx)
        win.displayIfNeeded()
        Quartz.CGContextSaveGState(ctx)
        Quartz.CGContextTranslateCTM(ctx, lx, ly)
        win.contentView().layer().renderInContext_(ctx)
        Quartz.CGContextRestoreGState(ctx)
        Quartz.CGContextEndTransparencyLayer(ctx)
        Quartz.CGContextRestoreGState(ctx)
    _save_cg(Quartz.CGBitmapContextCreateImage(ctx), out)


def snapshot(name, windows, dark, margin=44.0):
    """windows：从后到前。区域 = 窗口外接矩形 + 留白。"""
    xs = [w.frame() for w in windows]
    x0 = min(f.origin.x for f in xs) - margin
    y0 = min(f.origin.y for f in xs) - margin
    x1 = max(f.origin.x + f.size.width for f in xs) + margin
    y1 = max(f.origin.y + f.size.height for f in xs) + margin
    region = (x0, y0, x1 - x0, y1 - y0)
    out = os.path.join(OUT, name)
    if not screen_locked():
        bd = backdrop(region, dark)
        for w in windows:
            w.orderFrontRegardless()
        main_h = NSScreen.screens()[0].frame().size.height
        rect = Quartz.CGRectMake(region[0], main_h - (region[1] + region[3]), region[2], region[3])
        ids = [w.windowNumber() for w in reversed(windows)] + [bd.windowNumber()]
        img = Quartz.CGWindowListCreateImageFromArray(
            rect, ids, Quartz.kCGWindowImageDefault | Quartz.kCGWindowImageBestResolution)
        if img is not None:
            _save_cg(img, out)
            SHOT_LOG[name] = "window-server capture"
            bd.orderOut_(None)
            _BACKDROP[0] = None
            return out
        bd.orderOut_(None)
        _BACKDROP[0] = None
    composite(out, region, windows, dark)
    SHOT_LOG[name] = "offscreen composite (screen locked)"
    return out


def set_dark(dark):
    APP.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua if dark else NSAppearanceNameAqua))


# ============================================================
# 场景（生成器：yield 秒数 = 等待）
# ============================================================
def wait_until(cond, timeout=30.0, step=0.1):
    t = 0.0
    while t < timeout:
        if cond():
            return
        yield step
        t += step


def scenario_shots():
    set_dark(True)
    close_everything()
    write_cfg(qa_autoclose_sec=0)
    # B-01 单张「存入中…」
    p1 = variant("fixture_dashboard.png", clean=True)
    overlay.present_capture(p1, origin_rect=(260, 300, 1200, 750))
    yield 0.7
    c1 = card_for(p1)
    ok("B-01 卡片已上屏且为存入中", c1 is not None and c1.model.ingest == "pending")
    snapshot("B-01-单张卡片-存入中.png", [c1.panel], True)
    close_everything()
    yield 0.4
    # B-02 三张堆叠（长图 · 代码 · 仪表盘）
    pl = variant("fixture_article_long.png", clean=True)
    overlay.present_capture(pl, screens=3.2)
    ingest_async(pl)
    yield 0.5
    pc = variant("fixture_code.png", clean=True)
    overlay.present_capture(pc)
    ingest_async(pc)
    yield 0.5
    pd = variant("fixture_dashboard.png", clean=True)
    overlay.present_capture(pd, origin_rect=(260, 300, 1200, 750))
    yield from wait_until(lambda: all(qa._lookup(p) and qa._lookup(p).ingest == "done" for p in (pl, pc)), 60)
    yield 0.5
    stack = [card_for(p) for p in (pl, pc, pd)]
    ok("B-02 三张都在", all(c is not None and c.alive for c in stack))
    snapshot("B-02-三张堆叠.png", [c.panel for c in stack], True)
    # B-03 悬停（最新一张仍在识别中）
    top = stack[2]
    top.root.mouseEntered_(None)
    yield 0.4
    ok("B-03 悬停层可见", top.hover.alphaValue() > 0.9)
    ok("B-03 文字钮为识别中且不可点", top.hover._text._title == "识别中…" and not top.hover._text._enabled)
    snapshot("B-03-悬停按钮态.png", [top.panel], True)
    # B-04 识别完成 → 复制文字 · N 字
    ingest_async(pd)
    yield from wait_until(lambda: top.model.ingest == "done", 60)
    yield 0.3
    st, n = top.model.text_state()
    ok("B-04 复制文字显示字数", st == "ready" and top.hover._text._title == "复制文字 · %d 字" % n, top.hover._text._title)
    snapshot("B-04-复制文字-N字.png", [top.panel], True)
    top.root.mouseExited_(None)
    close_everything()
    yield 0.4
    # B-05 浅色模式：两张（一张已存 + 悬停；一张存入中）
    set_dark(False)
    pn = variant("fixture_note.png", clean=True)
    ingest_async(pn, route="file", then_present=True)          # 被动路：一开始就有 id
    yield from wait_until(lambda: card_for(pn) is not None, 60)
    yield 0.5
    pc2 = variant("fixture_code.png", clean=True)
    overlay.present_capture(pc2)
    yield 0.7
    a, b = card_for(pn), card_for(pc2)
    a.root.mouseEntered_(None)
    yield 0.4
    snapshot("B-05-浅色模式.png", [a.panel, b.panel], False)
    a.root.mouseExited_(None)
    close_everything()
    set_dark(True)
    yield 0.4
    # B-06 钉图悬停（关闭钮 + 百分比）
    pp = variant("fixture_dashboard.png", clean=True)
    pin.show(pp)
    yield 0.4
    pn_ = pin._PINS[-1]
    pn_.zoom_by(0.62 / pn_.scale, NSMakePoint(*_center(pn_._panel)))
    pn_._view.mouseEntered_(None)
    yield 0.35
    snapshot("B-06-钉图悬停.png", [pn_._panel], True, margin=56)
    pn_._view.mouseExited_(None)
    yield 0.3
    # B-07 半透明钉图
    pn_.set_alpha(0.5)
    pn_._view._badge.setAlphaValue_(0.0)
    yield 0.2
    snapshot("B-07-半透明钉图.png", [pn_._panel], True, margin=56)
    close_everything()


def _center(win):
    f = win.frame()
    return (f.origin.x + f.size.width / 2.0, f.origin.y + f.size.height / 2.0)


def scenario_verify():
    set_dark(True)
    close_everything()
    write_cfg(qa_autoclose_sec=0)
    vf = NSScreen.mainScreen().visibleFrame()

    # —— 1. 上屏位置 / 存入中 → 已存 ——
    p = variant("fixture_dashboard.png")
    overlay.present_capture(p, origin_rect=(260, 300, 1200, 750))
    yield 0.6
    c = card_for(p)
    ok("present_capture 上屏", c is not None and c.panel.isVisible())
    fx, fy, fw, fh = frame_t(c.panel)
    ok("右下角位置", abs(fx - (vf.origin.x + vf.size.width - qa.MARGIN - qa.CARD_W)) < 1
       and abs(fy - (vf.origin.y + qa.MARGIN)) < 1, (fx, fy))
    ok("卡片宽固定 236 pt", abs(fw - qa.CARD_W) < 0.5, fw)
    ok("状态：存入中", c.model.ingest == "pending")
    ingest_async(p)
    yield from wait_until(lambda: c.model.ingest == "done", 60)
    ok("capture_ingested → 已存 · 可搜索", c.model.ingest == "done" and c.model.rid, c.model.rid)

    # —— 2. 复制 / 复制文字 / ⌘C / Esc ——
    c.root.mouseEntered_(None)
    yield 0.3
    PB.clearContents()
    click(c.panel, c.hover._copy)
    ok("复制钮 → PNG 进剪贴板", PB.dataForType_(NSPasteboardTypePNG) is not None)
    ok("复制后显示「已复制」", c.hover._flash == "已复制")
    yield 0.5
    ok("0.8 s 内仍在（停留提示）", c.alive)
    yield 0.6
    ok("约 0.8 s 后收起", not c.alive)

    p = variant("fixture_note.png")
    overlay.present_capture(p)
    ingest_async(p)
    yield from wait_until(lambda: card_for(p) is not None and card_for(p).model.ingest == "done", 60)
    c = card_for(p)
    c.root.mouseEntered_(None)
    yield 0.3
    PB.clearContents()
    click(c.panel, c.hover._text)
    got = PB.stringForType_(NSPasteboardTypeString) or ""
    ok("复制文字钮 → 文字进剪贴板", got and got == c.model.ocr_text, got[:30])
    yield 1.0
    ok("复制文字后收起", not c.alive)

    p = variant("fixture_code.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    c.root.mouseEntered_(None)
    c._mouse_at_show = NSEvent.mouseLocation()
    c.on_mouse_moved()
    ok("光标没动（卡片滑到光标下）不抢键盘", not c._key_taken)
    c._mouse_at_show = None
    c.on_mouse_moved()
    ok("悬停拿 key 受 HOVER_KEYBOARD 开关控制", c._key_taken == qa.HOVER_KEYBOARD,
       "HOVER_KEYBOARD=%s" % qa.HOVER_KEYBOARD)
    c.take_key()                                  # 直接验证键盘处理本身（⌘C / Esc）
    PB.clearContents()
    handled = c.panel.performKeyEquivalent_(key(c.panel, "c", 8, 1 << 20))
    ok("⌘C → 复制", handled and PB.dataForType_(NSPasteboardTypePNG) is not None)
    yield 1.1
    ok("⌘C 后收起", not c.alive)
    p = variant("fixture_code.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    c.root.mouseEntered_(None)
    c.take_key()
    c.panel.sendEvent_(key(c.panel, "\x1b", 53))
    yield 0.3
    ok("Esc → 关闭", not c.alive)
    ok("关闭时交还键盘（面板不再是 key）", c.panel is None)

    # —— 3. 四角：关闭 / 钉（原位原大小）/ 标注 / 丢弃（入库前 → 入库后按 id）——
    p = variant("fixture_dashboard.png")
    overlay.present_capture(p, origin_rect=(260, 300, 600, 375))
    yield 0.6
    c = card_for(p)
    c.root.mouseEntered_(None)
    yield 0.25
    click(c.panel, c.hover._corners[1])          # 钉
    yield 0.4
    ok("钉到屏幕 → 卡片收起", not c.alive)
    pp = pin._PINS[-1] if pin._PINS else None
    ok("钉图在原位原大小", pp is not None and frame_t(pp._panel) == (260.0, 300.0, 600.0, 375.0),
       frame_t(pp._panel) if pp else None)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    c.root.mouseEntered_(None)
    yield 0.25
    click(c.panel, c.hover._corners[2])          # 标注
    yield 0.3
    ok("标注钮 → 打开标注 + 收起", CALLS[-1][0] == "annotate" and not c.alive)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    c.root.mouseEntered_(None)
    yield 0.25
    click(c.panel, c.hover._corners[0])          # 关闭
    yield 0.3
    ok("关闭钮 → 收起", not c.alive)

    p = variant("fixture_code.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    m = c.model
    c.root.mouseEntered_(None)
    yield 0.25
    n_before = len([x for x in CALLS if x[0] == "discard"])
    click(c.panel, c.hover._corners[3])          # 丢弃（入库前）
    yield 0.3
    ok("入库前丢弃：卡片收起、文件仍在、不抢跑", not c.alive and os.path.exists(p)
       and len([x for x in CALLS if x[0] == "discard"]) == n_before)
    ingest_async(p)
    yield from wait_until(lambda: m.ingest == "done", 60)
    yield 0.3
    row = db.get(m.rid) if m.rid else None
    ok("入库后按 id 丢进回收站", row is not None and row["state"] == "recycled", row["state"] if row else None)

    # —— 4. 双击 / 右键菜单 / 存到桌面不重复 / 在 Shotbox 中查看 / 访达 ——
    p = variant("fixture_dashboard.png")
    overlay.present_capture(p)
    ingest_async(p)
    yield from wait_until(lambda: card_for(p) is not None and card_for(p).model.ingest == "done", 60)
    c = card_for(p)
    c.thumb.mouseDown_(mouse(c.panel, 1, c.thumb, clicks=2))
    yield 0.3
    ok("双击缩略图 → 标注", CALLS[-1] == ("annotate", c.model.path) and not c.alive)
    p = variant("fixture_dashboard.png")
    overlay.present_capture(p)
    ingest_async(p)
    yield from wait_until(lambda: card_for(p) is not None and card_for(p).model.ingest == "done", 60)
    c = card_for(p)
    menu = c.thumb.menuForEvent_(mouse(c.panel, 3, c.thumb))
    titles = [menu.itemAtIndex_(i).title() for i in range(menu.numberOfItems())]
    ok("右键菜单项齐全", titles == ["复制", "复制文字 · %d 字" % c.model.text_state()[1], "标注", "钉到屏幕", "",
                                 "存到桌面", "存为…", "在访达中显示", "在 Shotbox 中查看", "", "丢弃"], titles)
    total0 = db.stats()["total"]
    desk = os.path.join(HOME, "Desktop")
    before = set(os.listdir(desk))
    menu.performActionForItemAtIndex_(titles.index("存到桌面"))
    new = sorted(set(os.listdir(desk)) - before)
    ok("存到桌面：人话文件名", len(new) == 1 and new[0].startswith("Shotbox 2026-") and new[0].endswith(".png"), new)
    rec2 = pipeline.ingest(os.path.join(desk, new[0]), route="file") if new else "x"
    ok("桌面副本被动入库被跳过（无重复记录）", rec2 is None and db.stats()["total"] == total0)
    yield 1.1
    ok("存到桌面后收起", not c.alive)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    ingest_async(p)
    yield from wait_until(lambda: card_for(p) is not None and card_for(p).model.ingest == "done", 60)
    c = card_for(p)
    rid = c.model.rid
    menu = c.thumb.menuForEvent_(mouse(c.panel, 3, c.thumb))
    menu.performActionForItemAtIndex_(8)
    ok("在 Shotbox 中查看 → 带 id", CALLS[-1] == ("view_in_app", rid) and not c.alive)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    menu = c.thumb.menuForEvent_(mouse(c.panel, 3, c.thumb))
    ok("入库前：查看不可用、复制文字识别中不可用",
       not menu.itemAtIndex_(8).isEnabled() and not menu.itemAtIndex_(1).isEnabled(),
       menu.itemAtIndex_(1).title())
    menu.performActionForItemAtIndex_(7)
    ok("在访达中显示 → reveal 原图", CALLS[-1] == ("reveal", os.path.abspath(p)))

    # 存为…：NSSavePanel 打桩（真面板要激活 App，留给 作者 实测）
    class _FakeURL:
        def __init__(self, p):
            self.p = p

        def path(self):
            return self.p

    class _FakeSP:
        dest = os.path.join(HOME, "Desktop", "存为测试.png")

        @classmethod
        def savePanel(cls):
            return cls()

        def __getattr__(self, name):
            return lambda *a, **k: None

        def URL(self):
            return _FakeURL(self.dest)

        def beginWithCompletionHandler_(self, fn):
            fn(1)

    real_sp = qa.NSSavePanel
    qa.NSSavePanel = _FakeSP
    try:
        qa._save_as(variant("fixture_code.png"), time.time())
    finally:
        qa.NSSavePanel = real_sp
    ok("存为…：完成回调写出文件", os.path.exists(_FakeSP.dest))

    # —— 5. 拖出：导出副本 + 只许复制 + 放下后收起（真拖放留给 作者 实测）——
    p = variant("fixture_code.png")
    overlay.present_capture(p)
    yield 0.6
    c = card_for(p)
    dest = qa.export_for_drag(c.model.path, c.model.epoch)
    ok("拖出用的是 DATA/exports 下人话文件名副本",
       os.path.dirname(dest) == os.path.join(str(config.DATA), "exports")
       and os.path.basename(dest).startswith("Shotbox "), os.path.basename(dest))
    sig = qa._ThumbView.instanceMethodSignatureForSelector_(
        b"draggingSession:sourceOperationMaskForDraggingContext:")
    ok("拖拽源 ObjC 签名返回 NSDragOperation（整数）", sig is not None and sig.methodReturnType() in (b"Q", b"L", b"q"),
       sig.methodReturnType() if sig else None)
    ok("源操作只许复制", c.thumb.draggingSession_sourceOperationMaskForDraggingContext_(None, 0) == 1)
    ok("⌘ 拖不变移动", c.thumb.ignoreModifierKeysForDraggingSession_(None) is True)
    c.thumb.draggingSession_endedAtPoint_operation_(None, NSMakePoint(0, 0), 0)
    yield 0.2
    ok("拖到无效处 → 卡片还在", c.alive)
    c.thumb.draggingSession_endedAtPoint_operation_(None, NSMakePoint(0, 0), 1)
    yield 0.3
    ok("放下成功 → 卡片收起", not c.alive)

    # —— 6. 堆叠：三张向上、最多 4 张、左下 ——
    close_everything()
    yield 0.3
    ps = [variant("fixture_note.png") for _ in range(6)]
    for x in ps:
        overlay.present_capture(x)
        yield 0.12
    yield 0.6
    alive = [card_for(x) for x in ps if card_for(x) is not None and card_for(x).alive]
    ok("连截 6 张只留最新 4 张", len(alive) == 4 and [a.model.path for a in alive] ==
       [os.path.abspath(x) for x in ps[2:]], len(alive))
    ys = [frame_t(a.panel)[1] for a in reversed(alive)]       # 最新在下
    ok("最新贴角落、越旧越靠上", ys == sorted(ys) and len(set(ys)) == 4, ys)
    close_everything()
    write_cfg(qa_autoclose_sec=0, qa_position="left")
    yield 0.2
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 0.6
    ok("qa_position=left → 左下", abs(frame_t(card_for(p).panel)[0] - (vf.origin.x + qa.MARGIN)) < 1)
    close_everything()

    # —— 7. 自动收起 / 悬停暂停 / 0 不收 ——
    write_cfg(qa_autoclose_sec=1.2)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 1.9
    ok("1.2 s 后自动收起", card_for(p) is None or not card_for(p).alive)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 0.5
    c = card_for(p)
    c.root.mouseEntered_(None)
    yield 1.6
    ok("悬停暂停自动收起", c.alive)
    c.root.mouseExited_(None)
    yield 1.7
    ok("移开后重新计时收起", not c.alive)
    write_cfg(qa_autoclose_sec=0)
    p = variant("fixture_note.png")
    overlay.present_capture(p)
    yield 2.0
    ok("qa_autoclose_sec=0 不自动收起", card_for(p) is not None and card_for(p).alive)
    close_everything()

    # —— 8. 长图 / 被动路 / 文字提示 ——
    p = variant("fixture_article_long.png")
    overlay.present_capture(p, screens=3.2)
    yield 0.7
    c = card_for(p)
    ok("长图：显示顶部 + 「长图 · 3.2 屏」", c.thumb._layout["long"] and c.thumb._long_text == "长图 · 3.2 屏"
       and abs(c.height - qa.card_height(qa.THUMB_MAX_H)) < 0.5)
    close_everything()
    p = variant("fixture_dashboard.png")
    ingest_async(p, route="file", then_present=True)
    yield from wait_until(lambda: card_for(p) is not None, 60)
    yield 0.3
    c = card_for(p)
    ok("被动路卡片直接「已存 · 可搜索」", c is not None and c.model.ingest == "done")
    n0 = len(cards())
    overlay.present({"path": p, "id": c.model.rid, "ocr_text": c.model.ocr_text})
    yield 0.4
    ok("同一 path 再 present 不双弹", len(cards()) == n0)
    close_everything()
    overlay.show("没拿到画面 · 需在『屏幕录制』里允许 Shotbox（已打开设置），开启后再截一次会自动生效")
    yield 0.5
    toasts = [it for items in qa._STACKS.values() for it in items if isinstance(it, qa._Toast) and it.alive]
    ok("show(text) 文字提示上屏（长文换行）", len(toasts) == 1 and toasts[0].height > 50, toasts[0].height if toasts else None)
    close_everything()

    # —— 9. 钉图 ——
    p = variant("fixture_dashboard.png")
    pin.show(p)
    yield 0.4
    pp = pin._PINS[-1]
    vf = NSScreen.mainScreen().visibleFrame()
    fr = frame_t(pp._panel)
    ok("钉图居中、最长不超过半屏", fr[2] <= vf.size.width * 0.5 + 2 and fr[3] <= vf.size.height * 0.5 + 2, fr)
    ok("跟随所有桌面", bool(pp._panel.collectionBehavior() & 1))
    pp._view.mouseEntered_(None)
    yield 0.3
    ok("悬停显示关闭钮 + 百分比", pp._view._close.alphaValue() > 0.9 and pp._view._badge.alphaValue() > 0.9,
       pp._view._badge._text)
    s0, f0 = pp.scale, pp._frame()
    anchor = NSEvent.mouseLocation()
    pp._view.scrollWheel_(scroll(3))
    s1, f1 = pp.scale, pp._frame()
    ok("滚轮放大", s1 > s0, "%.3f → %.3f" % (s0, s1))
    rx0 = min(1, max(0, (anchor.x - f0[0]) / f0[2]))
    rx1 = min(1, max(0, (anchor.x - f1[0]) / f1[2]))
    ok("以光标为锚点", abs(rx0 - rx1) < 1e-3, "rel %.4f vs %.4f" % (rx0, rx1))
    pp._view.scrollWheel_(scroll(-3))
    ok("滚轮缩小回原比例", abs(pp.scale - s0) < 1e-6)
    pp._view.magnifyWithEvent_(_Mag(0.25))
    ok("捏合缩放", abs(pp.scale - s0 * 1.25) < 1e-6)
    for _ in range(80):
        pp.zoom_by(1.3, anchor)
    ok("上限 400%", abs(pp.scale - 4.0) < 1e-9)
    for _ in range(80):
        pp.zoom_by(0.7, anchor)
    ok("下限 10%", abs(pp.scale - 0.1) < 1e-9)
    pp.zoom_by(0.5 / pp.scale, anchor)
    pp._view.scrollWheel_(scroll(-2, option=True))
    ok("⌥ + 滚轮降透明度", abs(pp.alpha - 0.9) < 1e-6 and abs(pp._panel.alphaValue() - 0.9) < 1e-3, pp.alpha)
    pp._view.keyDown_(key(pp._panel, "3", 20))
    ok("数字键 3 → 30%", abs(pp.alpha - 0.3) < 1e-6)
    pp._view.keyDown_(key(pp._panel, "0", 29))
    ok("数字键 0 → 100%", abs(pp.alpha - 1.0) < 1e-6)
    f0 = pp._frame()
    pp._view.keyDown_(key(pp._panel, "", 124))
    pp._view.keyDown_(key(pp._panel, "", 126, 1 << 17))
    f1 = pp._frame()
    ok("方向键 1 pt、⇧ 10 pt", (round(f1[0] - f0[0], 3), round(f1[1] - f0[1], 3)) == (1.0, 10.0),
       (f1[0] - f0[0], f1[1] - f0[1]))
    PB.clearContents()
    import shotbox.actions as _act
    real_copy = _act.copy_image
    _act.copy_image = lambda path: _act._do_copy_image(path, PB) or True
    try:
        handled = pp._panel.performKeyEquivalent_(key(pp._panel, "c", 8, 1 << 20))
    finally:
        _act.copy_image = real_copy
    ok("钉图 ⌘C 复制", handled and PB.dataForType_(NSPasteboardTypePNG) is not None)
    pp._view.mouseDown_(mouse(pp._panel, 1, pp._view, clicks=2))
    ok("钉图双击 → 标注", CALLS[-1] == ("editor", p))
    menu = pp._view.menuForEvent_(mouse(pp._panel, 3, pp._view))
    titles = [menu.itemAtIndex_(i).title() for i in range(menu.numberOfItems())]
    ok("钉图右键菜单", titles == ["复制", "标注", "存到桌面", "透明度", "锁定（鼠标穿透）", "", "关闭", "关闭全部钉图"], titles)
    sub = menu.itemAtIndex_(3).submenu()
    sub.performActionForItemAtIndex_(3)
    ok("菜单透明度 25%", abs(pp.alpha - 0.25) < 1e-6)
    menu.performActionForItemAtIndex_(4)
    ok("锁定 = 鼠标穿透", pp.locked and pp._panel.ignoresMouseEvents())
    pin.unlock_all()
    yield 0.1
    ok("菜单栏「解锁全部钉图」解除", not pp.locked and not pp._panel.ignoresMouseEvents())
    pp._view.keyDown_(key(pp._panel, "\x1b", 53))
    ok("Esc 关闭钉图", pp not in pin._PINS)
    pin.show(variant("fixture_note.png"))
    pin.show(variant("fixture_code.png"))
    yield 0.4
    n = len(pin._PINS)
    pin.close_all()
    yield 0.1
    ok("关闭全部钉图", n >= 2 and len(pin._PINS) == 0, n)

    # —— 10. 耗时：present_capture → 卡片上屏 ——
    close_everything()
    write_cfg(qa_autoclose_sec=0)
    for label, src, size in (("2880×1800", "fixture_dashboard.png", (2880, 1800)),
                             ("1200×800", "fixture_note.png", (1200, 800))):
        paths = [variant(src, scale=size) for _ in range(20)]
        qa.LAST_SHOWN_MS.clear()
        for x in paths:
            overlay.present_capture(x)
            yield 0.3
        yield 0.5
        ms = list(qa.LAST_SHOWN_MS)
        ok("耗时 %s 中位数 ≤ 150 ms" % label, len(ms) == 20 and statistics.median(ms) <= 150,
           "n=%d 中位 %.1f ms · p90 %.1f · max %.1f" % (len(ms), statistics.median(ms),
                                                    sorted(ms)[int(len(ms) * 0.9) - 1], max(ms)))
        RESULTS.append({"latency": label, "ms": ms})
        close_everything()
        yield 0.3


class Driver(NSObject):
    def tick_(self, t):
        try:
            delay = next(self.gen)
        except StopIteration:
            self.finish()
            return
        except Exception:
            traceback.print_exc()
            ok("场景异常", False, traceback.format_exc().splitlines()[-1])
            self.finish()
            return
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(delay, self, "tick:", None, False)

    def finish(self):
        try:
            close_everything()
        except Exception:
            pass
        if _BACKDROP[0] is not None:
            _BACKDROP[0].orderOut_(None)
        rep = {"results": RESULTS, "shots": SHOT_LOG, "locked": screen_locked(), "calls": CALLS[-40:]}
        with open(os.path.join(OUT, "report.json"), "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1, default=str)
        bad = [r for r in RESULTS if "check" in r and not r["ok"]]
        print("TOTAL %d checks, %d failed" % (len([r for r in RESULTS if "check" in r]), len(bad)), flush=True)
        APP.terminate_(None)


def main():
    def gen():
        if not SHOTS_ONLY:
            yield from scenario_verify()
            reset_db()
        yield from scenario_shots()

    d = Driver.alloc().init()
    d.gen = gen()
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.3, d, "tick:", None, False)
    # 硬超时：任何卡死 6 分钟后强退
    threading.Timer(360, lambda: os._exit(3)).start()
    APP.run()


main()
