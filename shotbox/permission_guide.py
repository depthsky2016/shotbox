"""权限引导窗（通用）：把系统设置拉到对应面板之后，在它旁边牵着用户走完最后几步。

产品推导：docs/product-thinking.md「2026-10-15 权限不是弹一个系统框，是一段引导」。
对标 Raycast / Rectangle / CleanShot：浮动小窗贴在系统设置右侧，App 图标可直接拖进
权限列表；每秒轮询一次，授权到手就显示 ✓、1 s 后自己收掉并回调，用户不用重来。

结构（UI 与判断分家，判断才测得动）：
  guide_origin / rects_overlap / app_bundle_path / drag_url —— 纯函数，无头可测；
  Poller —— 纯 threading 轮询器（capture_scroll.AccessPoller 也基于它）；
  PermissionGuide —— 状态机（waiting → granted → closed）+ AppKit 外壳。

铁律：AppKit 只在主线程（show / 按钮回调 / 关窗都经 mainthread.on_main）；
close() 幂等、任意线程可调；关窗必停轮询。
"""
import os
import threading

import objc
from AppKit import (
    NSPanel, NSView, NSButton, NSTextField, NSColor, NSFont, NSImage, NSScreen, NSEvent,
    NSWorkspace, NSPasteboardItem, NSDraggingItem, NSMakeRect, NSBackingStoreBuffered,
    NSFloatingWindowLevel, NSBezelStyleRounded, NSTextAlignmentCenter,
    NSDragOperationCopy, NSDragOperationLink, NSDragOperationGeneric,
)
from Foundation import NSObject, NSURL, NSBundle

from . import mainthread

GUIDE_W, GUIDE_H = 360.0, 280.0
GAP = 16.0                     # 引导窗与设置窗的间距
MARGIN = 16.0                  # 屏幕右下角兜底时离屏幕边的距离
FALLBACK_APP = "/Applications/Shotbox.app"

# 系统设置在 CGWindowList 里的 kCGWindowOwnerName 是本地化名（本机中文系统是「系统设置」），
# 所以名字只作兜底，主判据是 com.apple.systempreferences 进程的 PID。
_SETTINGS_BUNDLE = "com.apple.systempreferences"
_SETTINGS_NAMES = {"System Settings", "System Preferences", "系统设置", "系統設定", "系统偏好设置"}

_ACCENT = (0.353, 0.322, 0.851)    # 靛蓝 #5A52D9（与 capture_scroll 同一套色）
_TEXT = (0.122, 0.102, 0.075)
_MUTED = (0.431, 0.400, 0.357)
_WARN = (0.80, 0.42, 0.10)          # 橙：拖放没接住

_BORDERLESS = 0
_CAN_JOIN_ALL_SPACES = 1 << 0


def _rgb(t, a=1.0):
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(t[0], t[1], t[2], a)


# ============ 纯函数 ============
def guide_origin(settings_cg, vis_ns, main_h, w, h, gap=GAP, margin=MARGIN):
    """引导窗左下角 origin（AppKit 全局坐标）。

    settings_cg：系统设置窗口 (x, y, w, h)，CG 全局（主屏左上原点）；None = 没找到。
    vis_ns：所在屏 visibleFrame (x, y, w, h)，AppKit 全局；main_h：主屏高度（翻转基准）。
    顺序：设置窗右侧 gap → 左侧 gap → 屏幕右下角。贴设置窗时顶边对齐、上下夹在屏内。"""
    vx, vy, vw, vh = [float(v) for v in vis_ns]
    corner = (vx + vw - w - margin, vy + margin)
    if settings_cg is None:
        return corner
    sx, sy, sw, sh = [float(v) for v in settings_cg]
    ns_y = float(main_h) - (sy + sh)                 # CG → NS
    y = ns_y + sh - h                                # 顶边对齐设置窗
    y = max(vy + 8.0, min(y, vy + vh - h - 8.0))
    right = sx + sw + gap
    if right + w <= vx + vw:
        return (right, y)
    left = sx - gap - w
    if left >= vx:
        return (left, y)
    return corner


FOLLOW_THRESH = 40.0           # 设置窗被挪后，理想位与现位相差超过这么多才跟（防抖）


def should_follow(guide_ns, desired_xy, settings_cg, main_h, settings_moved,
                  thresh=FOLLOW_THRESH):
    """引导窗该不该挪到 desired_xy（AppKit 全局 origin）。

    规则：与设置窗重叠 → 挪；设置窗自上次以来动过、且理想位与现位相差 > thresh → 挪；
    其余不动（用户自己把引导窗拖开、设置窗没动，不跟他抢）。"""
    gx, gy, gw, gh = [float(v) for v in guide_ns]
    if settings_cg is not None:
        g_cg = (gx, float(main_h) - (gy + gh), gw, gh)
        if rects_overlap(g_cg, settings_cg):
            return True
    if not settings_moved:
        return False
    dx, dy = float(desired_xy[0]) - gx, float(desired_xy[1]) - gy
    return (dx * dx + dy * dy) ** 0.5 > thresh


def rects_overlap(a, b):
    """两个 (x, y, w, h) 是否有面积相交（同一坐标系）。"""
    ax, ay, aw, ah = [float(v) for v in a]
    bx, by, bw, bh = [float(v) for v in b]
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def app_bundle_path(path=None):
    """拖源指向的 App bundle：正式包是 NSBundle.mainBundle().bundlePath()；
    开发态（run.py）mainBundle 是解释器（不以 .app 结尾，或 Homebrew 的 Python.app）
    → 回退 /Applications/Shotbox.app。只认名字以 Shotbox 开头的 .app。"""
    if path is None:
        try:
            path = str(NSBundle.mainBundle().bundlePath())
        except Exception:
            path = ""
    p = str(path or "").rstrip("/")
    base = os.path.basename(p).lower()
    return p if (base.endswith(".app") and base.startswith("shotbox")) else FALLBACK_APP


def drag_url(path):
    """拖进系统设置列表的 public.file-url 字符串。"""
    return str(NSURL.fileURLWithPath_(path).absoluteString())


def find_settings_window(list_fn=None, settings_pids=None):
    """系统设置最大的那个普通窗口（layer 0）的 CG frame；没开 / 还没出现 → None。纯 Quartz。"""
    try:
        if list_fn is None:
            import Quartz
            infos = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
        else:
            infos = list_fn() or []
        pids = _settings_pids() if settings_pids is None else set(settings_pids)
    except Exception:
        return None
    best, best_area = None, 0.0
    for w in infos:
        try:
            if int(w.get("kCGWindowLayer", 1)) != 0:
                continue
            pid = int(w.get("kCGWindowOwnerPID", -1))
            name = str(w.get("kCGWindowOwnerName") or "")
            if pid not in pids and name not in _SETTINGS_NAMES:
                continue
            b = w.get("kCGWindowBounds") or {}
            r = (float(b.get("X", 0)), float(b.get("Y", 0)),
                 float(b.get("Width", 0)), float(b.get("Height", 0)))
            if r[2] * r[3] > best_area:
                best, best_area = r, r[2] * r[3]
        except Exception:
            continue
    return best


def _settings_pids():
    try:
        from AppKit import NSRunningApplication
        return {int(a.processIdentifier()) for a in
                NSRunningApplication.runningApplicationsWithBundleIdentifier_(_SETTINGS_BUNDLE)}
    except Exception:
        return set()


def _main_height():
    try:
        return float(NSScreen.screens()[0].frame().size.height)
    except Exception:
        return float(NSScreen.mainScreen().frame().size.height)


def _visible_frame_for(cg_rect, main_h):
    """cg_rect 中心所在屏的 visibleFrame；None → 鼠标所在屏。主线程。"""
    screens = list(NSScreen.screens() or [])
    if cg_rect is not None:
        x, y, w, h = cg_rect
        px, py = x + w / 2.0, main_h - (y + h / 2.0)
    else:
        p = NSEvent.mouseLocation()
        px, py = p.x, p.y
    for s in screens:
        f = s.frame()
        if f.origin.x <= px <= f.origin.x + f.size.width and \
           f.origin.y <= py <= f.origin.y + f.size.height:
            v = s.visibleFrame()
            return (v.origin.x, v.origin.y, v.size.width, v.size.height)
    v = NSScreen.mainScreen().visibleFrame()
    return (v.origin.x, v.origin.y, v.size.width, v.size.height)


# ============ 轮询 ============
class Poller:
    """每 interval 秒调一次 check()；True → on_hit() 一次后退出。on_tick() 在每次未命中后调。

    stop（会话级 Event，可为 None）置位或 cancel() 都让线程退出。纯 threading，可无头测。"""

    def __init__(self, check, on_hit, stop=None, interval=1.0, on_tick=None,
                 name="shotbox-perm-poll"):
        self.check = check
        self.on_hit = on_hit
        self.stop = stop
        self.interval = float(interval)
        self.on_tick = on_tick
        self.name = name
        self.granted = False
        self._halt = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self._halt.clear()
        self.thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
        self.thread.start()

    def cancel(self):
        self._halt.set()

    def alive(self):
        return self.thread is not None and self.thread.is_alive()

    def _stopped(self):
        return self._halt.is_set() or (self.stop is not None and self.stop.is_set())

    def _loop(self):
        while not self._stopped():
            try:
                ok = bool(self.check())
            except Exception:
                ok = False
            if ok:
                self.granted = True
                try:
                    self.on_hit()
                except Exception as e:
                    print("[shotbox] permission granted handler failed:", e, flush=True)
                return
            if self.on_tick is not None:
                try:
                    self.on_tick()
                except Exception:
                    pass
            self._halt.wait(self.interval)


# ============ AppKit 外壳 ============
class ShotboxGuidePanel(NSPanel):
    """borderless 面板默认不能成为 key —— 放开，拖拽与按钮才跟手。"""

    def canBecomeKeyWindow(self):
        return True


class ShotboxAppIconDragView(NSView, protocols=[objc.protocolNamed("NSDraggingSource")]):
    """App 图标拖源：mouseDown 起 NSDraggingSession，剪贴板项写 bundle 的 public.file-url。

    系统设置「辅助功能」等列表接受拖入 App bundle（与从 Finder 拖进去同一条路）。"""

    @objc.python_method
    def configure(self, bundle_path, image, guide=None):
        self._bundle_path = bundle_path
        self._image = image
        self._guide = guide

    def acceptsFirstMouse_(self, event):
        return True                   # 引导窗不是 key 时第一下就能拖，不用先点一下激活

    def mouseDownCanMoveWindow(self):
        return False                  # 面板可按背景拖动；图标上按下是拖文件，不是拖窗

    def drawRect_(self, rect):
        img = getattr(self, "_image", None)
        if img is not None:
            img.drawInRect_(self.bounds())

    def mouseDown_(self, event):
        g = getattr(self, "_guide", None)
        if g is not None and not getattr(g, "draggable", True):
            return
        try:
            # 10-15 真机：NSPasteboardItem 只写一个 public.file-url 字符串，系统设置的列表
            # 没接住（列表里没出现 Shotbox）。改成 NSURL 当 pasteboard writer —— 这是访达拖文件
            # 的写法，pasteboard 会连同 NSFilenamesPboardType 等旧表示一起提供。
            url = NSURL.fileURLWithPath_(self._bundle_path)
            di = NSDraggingItem.alloc().initWithPasteboardWriter_(url)
            di.setDraggingFrame_contents_(self.bounds(), self._image)
            self.beginDraggingSessionWithItems_event_source_([di], event, self)
            print("[shotbox] permission guide drag started: %s" % self._bundle_path, flush=True)
        except Exception as e:
            print("[shotbox] permission guide drag failed:", e, flush=True)

    def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
        return NSDragOperationCopy | NSDragOperationLink | NSDragOperationGeneric

    def draggingSession_endedAtPoint_operation_(self, session, point, operation):
        # 拖放结束的唯一反馈点：operation == 0 表示对方没接（或松在了列表外面）
        ok = bool(int(operation))
        print("[shotbox] permission guide drag ended: operation=%s" % int(operation), flush=True)
        g = getattr(self, "_guide", None)
        if g is not None:
            try:
                g.on_drag_ended(ok)
            except Exception as e:
                print("[shotbox] permission guide drag feedback failed:", e, flush=True)


class ShotboxGuideTarget(NSObject):
    """按钮 target：ObjC 选择器 → Python 引导窗。"""

    @objc.python_method
    def bind(self, guide):
        self._guide = guide
        return self

    def onReopen_(self, sender):
        self._guide._reopen()

    def onManual_(self, sender):
        self._guide._manual()

    def onReveal_(self, sender):
        self._guide._reveal()


# ============ 引导窗 ============
STATUS_WAITING = "等待授权中…"
STATUS_DROPPED = "已拖进列表 · 现在打开 Shotbox 右边的开关"
# 状态行只有一行高（宽 298 pt、11.5 号粗体），文案必须一行放得下：放不下会压到下面的说明上
# （2026-12-24 实测：旧文案 31 个字，折行后和灰色说明叠在一起）。
STATUS_DROP_MISSED = "没拖进去 · 点列表下方的 + 来添加"


class PermissionGuide:
    """一个权限一扇引导窗。show() 在主线程调；close() 幂等、任意线程可调。

    回调约定：on_granted / on_manual / on_reopen 都在主线程调用；on_granted 至多一次。"""

    def __init__(self, name, pane, body, poll_fn, on_granted, on_manual=None, on_reopen=None,
                 title=None, granted_text="✓ 已授权", note=None, stop=None, interval=1.0,
                 close_delay=1.0, bundle_path=None, settings_fn=find_settings_window,
                 manual_title="这次手动滚", draggable=True):
        # draggable=False：图标只当标识，不能拖，也不放「在访达中显示」。屏幕录制这一页在
        # macOS 27.3.1 上已不收拖放（2026-12-24：引导窗图标 4 次、访达里的 App 1 次都被拒）。
        self.draggable = bool(draggable)
        self.name = name                  # 「辅助功能」
        self.pane = pane                  # permissions.open_pane 的 key
        self.body = body                  # 三步文案 [①, ②, ③]
        self.title = title or "把 Shotbox 加进「%s」" % name
        self.granted_text = granted_text
        self.note = note
        self.manual_title = manual_title  # 左二按钮（屏幕录制没有「手动滚」可选，改叫「先不截了」）
        self.poll_fn = poll_fn
        self.on_granted = on_granted
        self.on_manual = on_manual
        self.on_reopen = on_reopen
        self.close_delay = float(close_delay)
        self.bundle_path = app_bundle_path(bundle_path)
        self.settings_fn = settings_fn
        self.state = "idle"               # idle → waiting → granted → closed
        self.status_text = None
        self.closed = False
        self.panel = self.statusLab = self._target = None
        self._frame_ns = None             # 当前引导窗 frame（AppKit 全局）
        self._main_h = 0.0
        self._last_settings = None        # 上一次看到的设置窗 CG frame（判断「动没动」）
        self._granted_fired = False
        self._lock = threading.Lock()
        self.poller = Poller(poll_fn, self._hit, stop=stop, interval=interval,
                             on_tick=self._tick, name="shotbox-perm-guide")

    # ---------- 生命周期 ----------
    def show(self):
        """主线程：建窗 → 摆位 → 开轮询。"""
        if self.closed or self.state != "idle":
            return
        self._main_h = _main_height()
        self.panel = self._build_window()
        self._place(self.settings_fn())
        self.state = "waiting"
        self._set_status(STATUS_WAITING, _MUTED)
        try:
            self.panel.orderFrontRegardless()
        except Exception:
            pass
        print("[shotbox] permission guide shown: %s near_settings=%s frame=%s"
              % (self.pane, self._last_settings is not None, self._frame_ns), flush=True)
        self.poller.start()

    def close(self, reason="closed"):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            prev = self.state
            self.state = "closed"
        self.poller.cancel()
        panel = self.panel

        def _c():
            try:
                if panel is not None:
                    panel.orderOut_(None)
            except Exception:
                pass
        mainthread.on_main(_c)
        self.panel = self.statusLab = None
        print("[shotbox] permission guide closed: %s (%s, was %s)" % (self.pane, reason, prev),
              flush=True)

    # ---------- 轮询回调（后台线程）----------
    def _hit(self):
        mainthread.on_main(self._granted)

    def _tick(self):
        """每轮顺带读一次设置窗 frame（纯 Quartz）：冷启动晚出现 / 被用户挪动 → 主线程判断要不要跟。"""
        if self.closed:
            return
        r = self.settings_fn()
        if r is None:
            return
        mainthread.on_main(lambda: self._follow(r))

    # ---------- 主线程 ----------
    def _granted(self):
        with self._lock:
            if self.closed or self.state != "waiting":
                return
            self.state = "granted"
        self._set_status(self.granted_text, _ACCENT)
        print("[shotbox] permission guide granted: %s" % self.pane, flush=True)
        t = threading.Timer(self.close_delay, lambda: mainthread.on_main(self._finish_granted))
        t.daemon = True
        t.start()

    def _finish_granted(self):
        if self._granted_fired:
            return
        self._granted_fired = True
        self.close("granted")
        if self.on_granted is not None:
            try:
                self.on_granted()
            except Exception as e:
                print("[shotbox] permission guide on_granted failed:", e, flush=True)

    def _manual(self):
        self.close("manual")
        if self.on_manual is not None:
            try:
                self.on_manual()
            except Exception as e:
                print("[shotbox] permission guide on_manual failed:", e, flush=True)

    def _reopen(self):
        if self.on_reopen is not None:
            try:
                self.on_reopen()
            except Exception as e:
                print("[shotbox] permission guide on_reopen failed:", e, flush=True)

    def on_drag_ended(self, accepted):
        """拖放结束反馈（主线程，拖源回调）。授权到手前只改状态行，不改状态机。"""
        if self.closed or self.state != "waiting":
            return
        if accepted:
            self._set_status(STATUS_DROPPED, _ACCENT)
        else:
            self._set_status(STATUS_DROP_MISSED, _WARN)

    def _reveal(self):
        """在访达中选中 App：保底路径 —— 从访达拖进列表是苹果文档写明的方式。"""
        try:
            ok = NSWorkspace.sharedWorkspace().selectFile_inFileViewerRootedAtPath_(
                self.bundle_path, "")
        except Exception as e:
            ok = False
            print("[shotbox] permission guide reveal failed:", e, flush=True)
        print("[shotbox] permission guide reveal in finder: %s -> %s" % (self.bundle_path, ok),
              flush=True)

    def _set_status(self, text, color):
        self.status_text = text
        try:
            if self.statusLab is not None:
                self.statusLab.setStringValue_(text)
                self.statusLab.setTextColor_(_rgb(color))
        except Exception:
            pass

    def _place(self, settings_cg):
        if settings_cg is not None:
            self._last_settings = settings_cg
        vis = _visible_frame_for(settings_cg, self._main_h)
        x, y = guide_origin(settings_cg, vis, self._main_h, GUIDE_W, GUIDE_H)
        self._frame_ns = (x, y, GUIDE_W, GUIDE_H)
        try:
            if self.panel is not None:
                self.panel.setFrameOrigin_((x, y))
        except Exception:
            pass

    def _follow(self, settings_cg):
        """主线程：与设置窗重叠、或设置窗动过且偏离理想位 > 40 pt → 挪过去。"""
        if self.closed or self.state == "closed":
            return
        moved = settings_cg != self._last_settings
        self._last_settings = settings_cg
        cur = self._frame_ns
        try:
            if self.panel is not None:              # 用户可能按背景拖过引导窗
                f = self.panel.frame()
                cur = (f.origin.x, f.origin.y, f.size.width, f.size.height)
        except Exception:
            pass
        if cur is None:
            return
        vis = _visible_frame_for(settings_cg, self._main_h)
        want = guide_origin(settings_cg, vis, self._main_h, GUIDE_W, GUIDE_H)
        if not should_follow(cur, want, settings_cg, self._main_h, moved):
            return
        self._place(settings_cg)
        print("[shotbox] permission guide follows settings: %s" % (self._frame_ns,), flush=True)

    def _build_window(self):
        """360×280 浮动引导窗。与 capture_scroll._panel 同款底色 / 边框 / 圆角。主线程。"""
        w, h = GUIDE_W, GUIDE_H
        panel = ShotboxGuidePanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, w, h), _BORDERLESS, NSBackingStoreBuffered, False)
        panel.setFloatingPanel_(True)   # 必须在 setLevel_ 之前：它会把层级重置成 3
        panel.setLevel_(NSFloatingWindowLevel)
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setMovableByWindowBackground_(True)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
            0.985, 0.985, 0.992, 0.99))
        cv = panel.contentView()
        try:
            panel.setCollectionBehavior_(_CAN_JOIN_ALL_SPACES)
            cv.setWantsLayer_(True)
            cv.layer().setCornerRadius_(12.0)
            cv.layer().setBorderWidth_(1.0)
            cv.layer().setBorderColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.906, 0.914, 0.929, 1.0).CGColor())
        except Exception:
            pass
        self._target = ShotboxGuideTarget.alloc().init().bind(self)
        b1, b2, b3 = (list(self.body) + ["", "", ""])[:3]

        _label(cv, (18, h - 36, w - 36, 20), self.title, 13, _rgb(_TEXT), bold=True)
        # ① 图标（拖源）+ 文案
        _dot(cv, 18, h - 80, "1")
        icon = ShotboxAppIconDragView.alloc().initWithFrame_(NSMakeRect(42, h - 108, 48, 48))
        img = NSWorkspace.sharedWorkspace().iconForFile_(self.bundle_path)
        try:
            img.setSize_((48, 48))
        except Exception:
            pass
        icon.configure(self.bundle_path, img, guide=self)
        if self.draggable:
            try:
                icon.setToolTip_("拖到系统设置的列表里")
            except Exception:
                pass
        cv.addSubview_(icon)
        _label(cv, (100, h - 110, w - 118, 48), b1, 11.5, _rgb(_TEXT), wrap=True)
        # ②
        _dot(cv, 18, h - 136, "2")
        _label(cv, (44, h - 152, w - 62, 34), b2, 11.5, _rgb(_TEXT), wrap=True)
        # ③ + 状态行
        _dot(cv, 18, h - 174, "3")
        _label(cv, (44, h - 174, w - 62, 18), b3, 11.5, _rgb(_TEXT))
        self.statusLab = _label(cv, (44, h - 194, w - 62, 18), STATUS_WAITING, 11.5,
                                _rgb(_MUTED), bold=True)
        try:        # 兜底：再长也只占一行，尾部省略，绝不折到下面的说明上
            self.statusLab.setUsesSingleLineMode_(True)
            self.statusLab.cell().setWraps_(False)
            self.statusLab.cell().setLineBreakMode_(4)      # NSLineBreakByTruncatingTail
        except Exception:
            pass
        if self.note:
            _label(cv, (18, 46, w - 36, 38), self.note, 10.5, _rgb(_MUTED), wrap=True)
        reveal = NSButton.alloc().initWithFrame_(NSMakeRect(14, 12, 112, 30))
        reveal.setTitle_("在访达中显示")
        reveal.setBezelStyle_(NSBezelStyleRounded)
        reveal.setTarget_(self._target)
        reveal.setAction_("onReveal:")
        if self.draggable:          # 「在访达中显示」是给「从访达拖」用的，不能拖就不放
            cv.addSubview_(reveal)
        manual = NSButton.alloc().initWithFrame_(NSMakeRect(w - 248, 12, 110, 30))
        manual.setTitle_(self.manual_title)
        manual.setBezelStyle_(NSBezelStyleRounded)
        manual.setTarget_(self._target)
        manual.setAction_("onManual:")
        cv.addSubview_(manual)
        reopen = NSButton.alloc().initWithFrame_(NSMakeRect(w - 134, 12, 116, 30))
        reopen.setTitle_("重新打开设置")
        reopen.setBezelStyle_(NSBezelStyleRounded)
        try:
            reopen.setBezelColor_(_rgb(_ACCENT))
        except Exception:
            pass
        reopen.setTarget_(self._target)
        reopen.setAction_("onReopen:")
        cv.addSubview_(reopen)
        return panel


def _label(cv, rect, text, size, color, bold=False, wrap=False):
    t = NSTextField.alloc().initWithFrame_(NSMakeRect(*rect))
    t.setStringValue_(text)
    t.setBezeled_(False)
    t.setDrawsBackground_(False)
    t.setEditable_(False)
    t.setSelectable_(False)
    t.setTextColor_(color)
    t.setFont_(NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size))
    if wrap:
        try:
            t.setUsesSingleLineMode_(False)
            t.cell().setWraps_(True)
            t.cell().setLineBreakMode_(0)          # NSLineBreakByWordWrapping（中文逐字换行）
        except Exception:
            pass
    cv.addSubview_(t)
    return t


def _dot(cv, x, y, num):
    """步骤号：18×18 强调色圆点 + 白色数字。"""
    v = NSView.alloc().initWithFrame_(NSMakeRect(x, y, 18, 18))
    try:
        v.setWantsLayer_(True)
        v.layer().setCornerRadius_(9.0)
        v.layer().setBackgroundColor_(_rgb(_ACCENT).CGColor())
    except Exception:
        pass
    t = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 1, 18, 15))
    t.setStringValue_(num)
    t.setBezeled_(False)
    t.setDrawsBackground_(False)
    t.setEditable_(False)
    t.setSelectable_(False)
    t.setAlignment_(NSTextAlignmentCenter)
    t.setTextColor_(NSColor.whiteColor())
    t.setFont_(NSFont.boldSystemFontOfSize_(11))
    v.addSubview_(t)
    cv.addSubview_(v)
    return v
