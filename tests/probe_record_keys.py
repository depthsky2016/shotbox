"""风险① 验证：NSEvent 本地监听能否在菜单 key equivalent 之前截到 ⌘W / ⌘Q 等组合。

环境尽量贴近真实 App：accessory→regular 切换、mainMenu 含 ⌘Q(terminate:) / ⌘W(performClose:) / ⌘,，
key window 是一个 WKWebView 且网页里有聚焦的输入框。

A 段（对照，无监听）：发 ⌘W → 预期窗口被关；发 ⌘Q → 预期触发 applicationShouldTerminate（这里拦下返回 Cancel）。
B 段（装本地监听并消费）：发 ⌘W ⌘Q ⇧⌘1 ⌘, ⌥⌘W ⌃⌘; ⌘H ⌘M → 预期全部被监听截到、窗口不关、不触发退出。
事件经 CGEventPostToPid 投递到本进程（绕过 WindowServer 的系统级拦截，只验证 App 内分发顺序）。
"""
import json
import os
import sys

import objc
from AppKit import (
    NSApplication, NSWindow, NSBackingStoreBuffered, NSMenu, NSMenuItem, NSEvent,
    NSWindowStyleMaskTitled, NSWindowStyleMaskClosable, NSWindowStyleMaskResizable,
    NSEventModifierFlagCommand,
)
from Foundation import NSObject, NSMakeRect, NSTimer
from WebKit import WKWebView, WKWebViewConfiguration
import Quartz

PID = os.getpid()
R = {"phaseA": {}, "phaseB": {"captured": []}, "terminate_requests": [], "window_closes": []}
S = {"win": None, "mon": None, "phase": "A"}

CMD, SHIFT, OPT, CTRL = 1 << 20, 1 << 17, 1 << 19, 1 << 18
COMBOS = [
    ("⌘W", 13, CMD), ("⌘Q", 12, CMD), ("⇧⌘1", 18, SHIFT | CMD), ("⌘,", 43, CMD),
    ("⌥⌘W", 13, OPT | CMD), ("⌃⌘;", 41, CTRL | CMD), ("⌘H", 4, CMD), ("⌘M", 46, CMD),
]


def post(kc, flags):
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, kc, down)
        Quartz.CGEventSetFlags(ev, flags)
        Quartz.CGEventPostToPid(PID, ev)


class AppDelegate(NSObject):
    def applicationShouldTerminate_(self, sender):
        R["terminate_requests"].append(S["phase"])
        return 0  # NSTerminateCancel

    def settingsAction_(self, sender):
        R.setdefault("menu_settings_fired", []).append(S["phase"])


class WinDelegate(NSObject):
    def windowWillClose_(self, n):
        R["window_closes"].append(S["phase"])
        S["win"] = None


def build_menu(app, deleg):
    main = NSMenu.alloc().init()
    app_item = NSMenuItem.alloc().init()
    main.addItem_(app_item)
    m = NSMenu.alloc().init()
    s = m.addItemWithTitle_action_keyEquivalent_("设置…", "settingsAction:", ",")
    s.setTarget_(deleg)
    m.addItemWithTitle_action_keyEquivalent_("退出", "terminate:", "q")
    app_item.setSubmenu_(m)
    win_item = NSMenuItem.alloc().init()
    main.addItem_(win_item)
    wm = NSMenu.alloc().initWithTitle_("Window")
    wm.addItemWithTitle_action_keyEquivalent_("关闭", "performClose:", "w")
    wm.addItemWithTitle_action_keyEquivalent_("最小化", "performMiniaturize:", "m")
    win_item.setSubmenu_(wm)
    app.setMainMenu_(main)


WDELEG = WinDelegate.alloc().init()


def make_window():
    rect = NSMakeRect(200, 200, 780, 620)
    w = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable,
        NSBackingStoreBuffered, False)
    w.setReleasedWhenClosed_(False)
    w.setTitle_("probe")
    cfg = WKWebViewConfiguration.alloc().init()
    wv = WKWebView.alloc().initWithFrame_configuration_(rect, cfg)
    wv.loadHTMLString_baseURL_("<input id=i autofocus><script>i.focus()</script>", None)
    w.setContentView_(wv)
    w.setDelegate_(WDELEG)
    w.makeKeyAndOrderFront_(None)
    w.makeFirstResponder_(wv)
    S["win"] = w


def handler(event):
    kc = int(event.keyCode())
    fl = int(event.modifierFlags()) & (CMD | SHIFT | OPT | CTRL)
    R["phaseB"]["captured"].append({"kc": kc, "flags": fl})
    return None  # 消费


STEPS = []


def step_list():
    # A：对照
    STEPS.append(lambda: R["phaseA"].update(win_open_before=S["win"] is not None))
    STEPS.append(lambda: post(13, CMD))           # ⌘W → 关窗
    STEPS.append(lambda: R["phaseA"].update(win_open_after_cmdW=S["win"] is not None))
    STEPS.append(lambda: post(12, CMD))           # ⌘Q → 退出请求
    STEPS.append(lambda: post(43, CMD))           # ⌘, → 菜单设置项
    STEPS.append(lambda: make_window())
    # B：装监听
    def install():
        S["phase"] = "B"
        S["mon"] = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(1 << 10, handler)
    STEPS.append(install)
    for _, kc, fl in COMBOS:
        STEPS.append(lambda kc=kc, fl=fl: post(kc, fl))
    STEPS.append(lambda: None)
    STEPS.append(lambda: None)
    def finish():
        R["phaseB"]["win_open_after"] = S["win"] is not None
        cap = {(c["kc"], c["flags"]) for c in R["phaseB"]["captured"]}
        R["phaseB"]["per_combo"] = {name: ((kc, fl) in cap) for name, kc, fl in COMBOS}
        R["app_active"] = bool(NSApplication.sharedApplication().isActive())
        print(json.dumps(R, ensure_ascii=False, indent=1), flush=True)
        os._exit(0)
    STEPS.append(finish)


def tick(timer):
    if STEPS:
        STEPS.pop(0)()


app = NSApplication.sharedApplication()
app.setActivationPolicy_(0)
deleg = AppDelegate.alloc().init()
app.setDelegate_(deleg)
build_menu(app, deleg)
make_window()
app.activateIgnoringOtherApps_(True)
step_list()
NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(1.5, deleg, None, None, False) if False else None
_t = NSTimer.timerWithTimeInterval_repeats_block_(0.5, True, tick)
from Foundation import NSRunLoop, NSDefaultRunLoopMode
NSRunLoop.mainRunLoop().addTimer_forMode_(_t, NSDefaultRunLoopMode)
# 30s 兜底
NSTimer.timerWithTimeInterval_repeats_block_(30, False, lambda t: (print("TIMEOUT", json.dumps(R)), os._exit(2)))
app.run()
