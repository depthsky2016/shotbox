#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端测试用的「网页宿主窗」：一个真实在屏、可滚动的 WKWebView 窗口。

为什么需要它：滚动截图截的是**屏幕区域**，被截的页面必须真的画在屏幕上。
ego-browser 的 Agent 任务空间按设计不占用户的可见浏览器（实测它的窗口不在
当前 Space 的在屏窗口列表里，整屏取像找不到注入的定位色块），所以拿它当
被截对象是走不通的 —— 换成本进程自己开的 WKWebView 宿主窗：真实 WebKit 渲染
（position:sticky 固定表头是真的固定）、真实滚轮处理、几何完全可控，
不去抢 作者 正在用的浏览器。

用法（由 tests/e2e_scroll_capture.py 拉起，也可单独跑着看）：
    .venv/bin/python tests/scroll_page_host.py --url http://127.0.0.1:5198/longtext.html
启动后往 stdout 打一行 JSON：{"rect": [x, y, w, h]}，是 WebView 内容区在
**CG 全局坐标（主屏左上原点、point）**下的矩形，直接就能喂给 /api/shutter 的 rect。

手动滚动模式的「人手」由本进程自己在进程内完成：stdin 收到一行指令，就用
`window.scrollBy` 按对应节奏滚页面，完事往 stdout 打 {"scroll": "done"}。
全程不发任何系统事件（不碰 CGEvent / HID / 真实鼠标键盘）。指令：
    scroll            6 次 900 pt 动量甩动 + 慢滚到底（最粗暴的单向用法）
    scroll-updown     向下 3 屏 → 向上 2 屏 → 再向下滚到底（每步约视口 60%，间隔 150 ms）
    scroll-up         先跳到页面底，等 300 ms，再向上以每步约视口 60% 滚到顶
    scroll-gap        慢滚 1 屏 → 一次跳过 2.2 屏（制造真 gap）→ 等 600 ms → 回滚 2.4 屏 → 慢滚到底
    scroll-to-bottom  只跳到页面底（给「从底往上截」的用例定起点）
"""
import argparse
import json
import sys
import threading
import time

from AppKit import (NSApplication, NSWindow, NSScreen, NSMakeRect, NSMakePoint,
                    NSBackingStoreBuffered, NSColor)
import objc
from PyObjCTools import AppHelper
from Foundation import NSURL, NSURLRequest, NSObject
from WebKit import WKWebView, WKWebViewConfiguration

_KEEP = []          # 自持有：delegate 被 GC 掉就再也收不到 didFinish

_TITLED = 1 << 0
_CLOSABLE = 1 << 1
_MINIATURIZABLE = 1 << 2


class _Ready(NSObject):
    """页面 didFinish 之后才报坐标：没渲染完就去截，第一帧会是白的。"""

    def initWithWin_(self, win):
        self = objc.super(_Ready, self).init()
        if self is None:
            return None
        self.win = win
        self.done = False
        return self

    def webView_didFinishNavigation_(self, wv, nav):
        if self.done:
            return
        self.done = True
        print(json.dumps({"rect": _content_rect_cg(self.win)}), flush=True)


def _content_rect_cg(win):
    v = win.contentView()
    r = win.convertRectToScreen_(v.convertRect_toView_(v.bounds(), None))
    main_h = float(NSScreen.screens()[0].frame().size.height)
    return [round(float(r.origin.x), 1),
            round(main_h - (float(r.origin.y) + float(r.size.height)), 1),
            round(float(r.size.width), 1), round(float(r.size.height), 1)]


def _human_scroll(wv):
    """6 次 900 pt 动量甩动（每次 18 发 50 pt、间隔 12 ms，甩间停 300 ms），再 40 发 220 pt 慢滚到底。

    一次「甩动」要拆成一串递减的小位移，不能一次瞬时跳 900 pt —— 中间那一整屏内容
    从没在屏幕上出现过，任何截屏方案都不可能截到。位移用 window.scrollBy 在进程内施加。
    """
    def step(px):
        AppHelper.callAfter(
            lambda: wv.evaluateJavaScript_completionHandler_("window.scrollBy(0,%d)" % px, None))

    time.sleep(0.3)
    for _ in range(6):
        for _ in range(18):
            step(50)
            time.sleep(0.012)
        time.sleep(0.3)
    for _ in range(40):
        step(220)
        time.sleep(0.12)
    time.sleep(0.6)
    print(json.dumps({"scroll": "done"}), flush=True)


def _eval(wv, js, timeout=5.0):
    """在主线程执行 JS 并同步等结果（本函数只在 stdin 线程里调，不会堵主线程）。"""
    ev = threading.Event()
    box = []

    def done(res, err):
        box.append(res)
        ev.set()
    AppHelper.callAfter(lambda: wv.evaluateJavaScript_completionHandler_(js, done))
    ev.wait(timeout)
    return box[0] if box else None


def _geom(wv):
    """(scrollY, 视口高, 页面高) —— CSS px。"""
    raw = _eval(wv, "JSON.stringify([window.scrollY,window.innerHeight,"
                    "document.documentElement.scrollHeight])")
    y, vh, sh = json.loads(raw)
    return float(y), float(vh), float(sh)


def _by(wv, px):
    AppHelper.callAfter(
        lambda: wv.evaluateJavaScript_completionHandler_("window.scrollBy(0,%d)" % round(px), None))


def _to_bottom(wv):
    AppHelper.callAfter(lambda: wv.evaluateJavaScript_completionHandler_(
        "window.scrollTo(0,document.documentElement.scrollHeight)", None))


def _walk(wv, total, step, delay):
    """按符号 total 滚 |total| px，每步 step px，最后一步补余数。"""
    sgn = 1 if total >= 0 else -1
    left = abs(total)
    while left >= 1:
        d = min(step, left)
        _by(wv, sgn * d)
        left -= d
        time.sleep(delay)


def _walk_edge(wv, sgn, step, delay, max_steps=600):
    for _ in range(max_steps):
        y, vh, sh = _geom(wv)
        if (sgn > 0 and y + vh >= sh - 1) or (sgn < 0 and y <= 0):
            return
        _by(wv, sgn * step)
        time.sleep(delay)


def _updown(wv):
    _, vh, _ = _geom(wv)
    step = vh * 0.6
    time.sleep(0.3)
    _walk(wv, 3 * vh, step, 0.15)
    time.sleep(0.3)
    _walk(wv, -2 * vh, step, 0.15)
    time.sleep(0.3)
    _walk_edge(wv, 1, step, 0.15)
    time.sleep(0.6)


def _up(wv):
    _, vh, _ = _geom(wv)
    _to_bottom(wv)
    time.sleep(0.3)
    _walk_edge(wv, -1, vh * 0.6, 0.15)
    time.sleep(0.6)


def _gap(wv):
    _, vh, _ = _geom(wv)
    slow = vh * 0.5
    time.sleep(0.3)
    _walk(wv, 1 * vh, slow, 0.15)
    time.sleep(0.3)
    _by(wv, 2.2 * vh)                       # 一次跳过 2.2 屏：中间内容从未在屏上出现
    time.sleep(0.6)
    _walk(wv, -2.4 * vh, slow, 0.15)
    time.sleep(0.3)
    _walk_edge(wv, 1, slow, 0.15)
    time.sleep(0.6)


def _to_bottom_cmd(wv):
    _to_bottom(wv)
    time.sleep(0.5)


_COMMANDS = {
    "scroll": _human_scroll,
    "scroll-updown": _updown,
    "scroll-up": _up,
    "scroll-gap": _gap,
    "scroll-to-bottom": _to_bottom_cmd,
}


def _stdin_loop(wv):
    for line in sys.stdin:
        cmd = line.strip()
        fn = _COMMANDS.get(cmd)
        if fn is None:
            if cmd:
                print(json.dumps({"scroll": "unknown", "cmd": cmd}), flush=True)
            continue
        fn(wv)
        if fn is not _human_scroll:           # _human_scroll 自己在末尾打 done
            print(json.dumps({"scroll": "done"}), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--x", type=float, default=120.0)
    ap.add_argument("--y", type=float, default=90.0)     # CG 顶距（左上原点）
    ap.add_argument("--w", type=float, default=1000.0)
    ap.add_argument("--h", type=float, default=740.0)
    args = ap.parse_args()

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(0)                          # regular：窗口要真的在屏
    main_h = float(NSScreen.screens()[0].frame().size.height)
    ns_y = main_h - (args.y + args.h)
    win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(args.x, ns_y, args.w, args.h),
        _TITLED | _CLOSABLE | _MINIATURIZABLE, NSBackingStoreBuffered, False)
    win.setTitle_("Shotbox 滚动截图测试宿主")
    win.setBackgroundColor_(NSColor.whiteColor())
    cfg = WKWebViewConfiguration.alloc().init()
    wv = WKWebView.alloc().initWithFrame_configuration_(
        NSMakeRect(0, 0, args.w, args.h), cfg)
    wv.setAutoresizingMask_(2 | 16)                      # width | height
    delegate = _Ready.alloc().initWithWin_(win)
    wv.setNavigationDelegate_(delegate)
    win.setContentView_(wv)
    win.orderFrontRegardless()                           # 在屏但不抢前台焦点（滚动走进程内 JS，不需要 key window）
    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(args.url)))
    _KEEP.append(delegate)      # 自持有防 GC（NSWindow 是 ObjC 对象，挂不了 Python 属性）
    threading.Thread(target=_stdin_loop, args=(wv,), daemon=True).start()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
