#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡片悬停拿键盘 → 离开交还键盘：用一个自建的「前台 App」替身验证焦点往返（不发任何全局事件）。

前置：屏幕已解锁、键鼠空闲 ≥ 30 s（没人在打字），否则拒绝运行。
B（替身）：普通窗口 + 文本框，激活自己，记录 key / active 通知；结束时把前台还给原来的 App。
A（本进程，隔离 HOME）：弹一张真卡片，模拟悬停 + 鼠标移动 → take_key；再模拟离开 → release_key。
通过标准：A 拿 key 时 B 的窗口 didResignKey；A 交还后 B 的窗口 didBecomeKey；B 全程保持 active（A 从不激活）。
跑法：.venv/bin/python tests/e2e_qa_focus_handoff.py（自动切隔离 HOME）。
PASS 后才可把 shotbox/quick_access.py 的 HOVER_KEYBOARD 改为 True；之后再请人在真实前台 App 里
悬停卡片 → 移开 → 打字，确认一个字都没丢。
"""
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = "/tmp/shotbox-e2e-B-home"
if os.environ.get("HOME") != HOME:
    env = dict(os.environ, HOME=HOME, SHOTBOX_WEB_PORT="5202", SHOTBOX_NO_HOTKEY="1", PYTHONUTF8="1")
    os.makedirs(HOME, exist_ok=True)
    os.execve(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:], env)
sys.path.insert(0, ROOT)
import Quartz  # noqa: E402

if (Quartz.CGSessionCopyCurrentDictionary() or {}).get("CGSSessionScreenIsLocked"):
    sys.exit("屏幕锁着：窗口服务器不给 key，测不了")
idle = int(subprocess.run("ioreg -c IOHIDSystem | awk '/HIDIdleTime/ {print int($NF/1000000000); exit}'",
                          shell=True, capture_output=True, text=True).stdout.strip() or 0)
if idle < 30:
    sys.exit("键鼠 %d s 前还在动（有人在用），不抢前台" % idle)

from AppKit import NSApplication, NSWorkspace  # noqa: E402
from Foundation import NSObject, NSTimer  # noqa: E402
from shotbox import quick_access as qa, overlay  # noqa: E402

qa.HOVER_KEYBOARD = True          # 本脚本就是来验这条路径的
LOG = os.path.join(HOME, "focus_handoff.log")
FIXTURE = os.path.join(HOME, "fixtures", "fixture_note.png")
if not os.path.exists(FIXTURE):
    sys.exit("先跑一次 tests/e2e_quick_access.py 生成合成素材")
open(LOG, "w").close()


def log(*a):
    with open(LOG, "a") as f:
        f.write("%.3f A %s\n" % (time.time(), " ".join(map(str, a))))


VICTIM = r'''
import sys, time
from AppKit import *
from Foundation import *
LOG = sys.argv[1]
def log(*a):
    with open(LOG, "a") as f: f.write("%.3f B %s\n" % (time.time(), " ".join(map(str, a))))
class D(NSObject):
    def windowDidBecomeKey_(self, n): log("didBecomeKey")
    def windowDidResignKey_(self, n): log("didResignKey")
    def appActive_(self, n): log("appActive")
    def appResign_(self, n): log("appResignActive")
    def quit_(self, t):
        if self.prev is not None: self.prev.activateWithOptions_(0)
        NSApp.terminate_(None)
    def poll_(self, t):
        if " A done" in open(LOG).read(): self.quit_(None)
app = NSApplication.sharedApplication(); app.setActivationPolicy_(0)
d = D.alloc().init(); d.prev = NSWorkspace.sharedWorkspace().frontmostApplication()
w = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(NSMakeRect(80, 80, 260, 80), 1, 2, False)
w.setTitle_("Shotbox 焦点测试替身")
tf = NSTextField.alloc().initWithFrame_(NSMakeRect(10, 20, 240, 24)); w.contentView().addSubview_(tf)
w.setDelegate_(d)
nc = NSNotificationCenter.defaultCenter()
nc.addObserver_selector_name_object_(d, "appActive:", NSApplicationDidBecomeActiveNotification, None)
nc.addObserver_selector_name_object_(d, "appResign:", NSApplicationDidResignActiveNotification, None)
w.makeKeyAndOrderFront_(None); w.makeFirstResponder_(tf)
app.activateIgnoringOtherApps_(True)
# 替身由 A 判完结果后自行退出（兜底 20 s）：Python + AppKit 冷启动要 2～4 s，固定 6 s 会在 A 测到一半时退场
NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(20.0, d, "quit:", None, False)
NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.3, d, "poll:", None, True)
app.run()
'''


class Run(NSObject):
    def step1_(self, t):
        fa = NSWorkspace.sharedWorkspace().frontmostApplication()
        log("front=", fa.localizedName() if fa else None)
        overlay.present_capture(FIXTURE)

    def step2_(self, t):
        c = [it for v in qa._STACKS.values() for it in v if it.alive][0]
        self.c = c
        log("take_begin")             # 计时点在动作之前：替身的通知会早于下面那行结果日志
        c.root.mouseEntered_(None)
        c._mouse_at_show = None
        c.on_mouse_moved()
        log("take_key: panelKey=%s ourAppActive=%s" % (c.panel.isKeyWindow(), NSApplication.sharedApplication().isActive()))

    def step3_(self, t):
        c = self.c
        log("release_begin")
        c.root.mouseExited_(None)
        log("release_key: panelKey=%s ourAppActive=%s" % (c.panel.isKeyWindow(), NSApplication.sharedApplication().isActive()))

    def step4_(self, t):
        self.c.close(animate=False)

    def step5_(self, t):
        # terminate_ 会直接 exit()，app.run() 之后的代码跑不到：判定必须在退出前做完
        code = verdict()
        log("done")                   # 替身看到这行就把前台还给原来的 App 并退出
        time.sleep(1.0)
        os._exit(code)


def verdict():
    lines = sorted(open(LOG).read().splitlines())
    print("\n".join(lines))
    take = [float(x.split()[0]) for x in lines if "A take_begin" in x]
    rel = [float(x.split()[0]) for x in lines if "A release_begin" in x]
    resign = [float(x.split()[0]) for x in lines if "B didResignKey" in x]
    become = [float(x.split()[0]) for x in lines if "B didBecomeKey" in x]
    lost_active = any("B appResignActive" in x for x in lines if take and float(x.split()[0]) < take[0] + 2.4)
    ok1 = bool(take and any(0 <= t - take[0] < 0.5 for t in resign))
    ok2 = bool(rel and any(0 <= t - rel[0] < 0.5 for t in become))
    ok = ok1 and ok2 and not lost_active
    print("PASS" if ok else "FAIL",
          "| 拿 key 时替身失 key:", ok1, "| 交还后替身复得 key:", ok2, "| 替身失去前台:", lost_active, flush=True)
    return 0 if ok else 1


subprocess.Popen([sys.executable, "-c", VICTIM, LOG])
# 等替身真的成为前台（收到 appActive）再开测，否则测的是「当时碰巧在前台的别的 App」
for _ in range(150):
    if "B appActive" in open(LOG).read():
        break
    time.sleep(0.1)
else:
    sys.exit("FAIL | 替身 15 s 内没拿到前台，测不了")
app = NSApplication.sharedApplication()
app.setActivationPolicy_(1)
r = Run.alloc().init()
for i, (dt, sel) in enumerate(((1.5, "step1:"), (2.5, "step2:"), (3.5, "step3:"), (5.0, "step4:"), (6.5, "step5:"))):
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(dt, r, sel, None, False)
app.run()
