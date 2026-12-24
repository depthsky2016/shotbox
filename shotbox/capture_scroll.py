"""滚动长截图（0.9.3 重做，对标 CleanShot X 的 Scrolling Capture）。

方案：docs/research/2026-09-07-滚动截图对标CleanShot重做方案.md（已拍板）。

三段式：
  S1 框选 —— 鼠标所在屏压暗、悬停高亮窗口、单击选窗口 / 拖拽自定义、
            8 手柄可拖 + 框内拖移、工具条「开始截长图 ⏎ / 自动滚动 / 取消 esc」。
  S2 截取 —— 细边框（点击穿透）+ 紧凑工具条 + 竖向 live 预览条。
            帧全部由 scroll_engine 在**进程内**用 CoreGraphics 截（25 ms/帧，20 fps），
            不再有 screencapture 子进程、不再有临时 PNG。
  S3 完成 —— 2026-10-14 删确认窗：完成即走与普通截图完全一致的后续
            （复制剪贴板 → 截后卡片 → 入库 → 遥测），方案
            docs/research/2026-10-14-滚动截图第一性原理重做方案.md §三 S3。

判断逻辑（画布定位 / 到边 / gap / 固定表头底栏）全在 scroll_engine，
本文件只负责画窗口、转发按钮、把结果落盘 —— UI 与状态机分家，状态机才测得动。

铁律：UI 只在主线程（mainthread.on_main）；自持有防 GC；全程 try/except。
"""
import json
import os
import threading
import time

import objc
from AppKit import (
    NSPanel, NSWindow, NSView, NSButton, NSTextField, NSColor, NSFont, NSImageView, NSImage,
    NSBezierPath, NSScreen, NSMakeRect, NSMakePoint, NSZeroRect,
    NSBackingStoreBuffered, NSFloatingWindowLevel, NSStatusWindowLevel, NSBezelStyleRounded,
    NSCompositingOperationCopy, NSEvent,
)
from Foundation import NSObject

from . import config, mainthread, pipeline, telemetry, actions, scroll_engine, permissions
from . import permission_guide, capture_shutter

SHOT_DIR = os.path.join(str(config.DATA), "shots")

_BORDERLESS = 0
_NONACTIVATING = 1 << 7
_CAN_JOIN_ALL_SPACES = 1 << 0
_SCREENSAVER_LEVEL = 1001     # 框选覆盖层：比屏保级高一级，与 capture_area 一致
_HANDLE_HIT = 11.0            # 手柄命中半径（pt）
_CLICK_SLOP = 4.0             # 位移小于这个视作「单击」= 选中悬停窗口
_SEL_BAR_W = 348.0            # 框选工具条底板尺寸（10 + 132 + 10 + 92 + 10 + 84 + 10）
_SEL_BAR_H = 56.0             # 40 按钮行 + 16 灰字提示行「向上或向下滚都行」
_ACCESS_W, _ACCESS_H = 300.0, 110.0   # 自动滚权限说明板
_OVERLAY_GONE_TIMEOUT = 0.15  # 首帧前等框选覆盖层离屏的上限（s）
_PREVIEW_MIN_INTERVAL = 0.2   # 预览刷新节流：≤ 5 Hz

_ACCENT = (0.353, 0.322, 0.851)    # 靛蓝 #5A52D9
_WARN = (0.86, 0.42, 0.09)         # 橙 #DB6B17
_TEXT = (0.122, 0.102, 0.075)      # 暖黑 #1F1A13
_MUTED = (0.431, 0.400, 0.357)     # 暖灰 #6E665B

_LIVE = []          # 自持有防 GC（增删一律经 _ACTIVE_LOCK：setup 在主线程、
                    # _retire 可能在 shotbox-scroll-fin / -save 后台线程）
_ACTIVE = None      # 当前会话（供 /api/scroll/finish|cancel|status）
_LAST = {"state": "idle"}   # 上一次会话的收尾快照：会话对象散场后仍能查到结果路径
_ACTIVE_LOCK = threading.Lock()
_GUIDE = None       # 「辅助功能」引导窗：去授权时会话已收掉（不挡系统设置），引导窗由模块持有、
                    # 自己的回调收尾（授权 → 重启续截；这次手动滚 → 同一区域重开手动会话）

# —— 授权后自动重启续截（2026-10-15 卡 E：作者 真机「授权之后要退出再打开，不然权限不生效」）——
PENDING_PATH = os.path.join(str(config.DATA), "pending_scroll.json")
PENDING_MAX_AGE = 180.0          # 重启后 3 分钟内还认这次续截；过期只删
_AX_RESTART_MARKER = os.path.join(str(config.DATA), ".ax_restart")   # 防重启循环（5 分钟一次）
_RELAUNCH_DELAY = 1.0            # 提示「正在重新打开」之后多久重启
GUIDE_GRANTED_TEXT = "✓ 已授权 · 正在重新打开 Shotbox…"
GUIDE_NOTE = ("列表里已有 Shotbox 但开关没反应：先选中按 − 删掉，再重新添加\n"
              "开关打开了仍没反应：退出 Shotbox 再打开一次")
GUIDE_BODY = ["把这个图标拖进设置里的列表，或点列表下方的 +，选 /Applications/Shotbox.app",
              "打开 Shotbox 右边的开关（可能要输密码或 Touch ID）",
              "打开后 Shotbox 会自动重新打开，接着截这块区域"]
# —— 屏幕录制引导（2026-10-15 卡 G：撤销屏幕录制后截出来只有桌面，开截前活探针拦下）——
def screen_guide_body():
    """屏幕录制引导三步。开引导前已向系统发过授权请求（permissions.request_screen_recording），
    Shotbox 会出现在列表里，第一步只剩打开开关；第二步是它没出现时的退路（点 +）。
    2026-12-24 在 macOS 27.3.1 实测：拖图标进列表 3 次都被拒，所以不再教拖。面板名跟系统版本走。"""
    # 「往下滚」：设置页打开时列表停在顶部，App 多的机器上 Shotbox 排在一屏之外
    # （2026-12-24 探针实测：条目在，但首屏看不到，约要滚一屏）。
    return ["在「%s」列表里往下滚，找到 Shotbox，打开右边的开关（可能要输密码或 Touch ID）"
            % permissions.screen_pane_name(),
            "列表里没有 Shotbox：点列表下方的 +，选「应用程序」里的 Shotbox",
            "回到这里会自动继续，Shotbox 会自己重新打开"]


SCREEN_GUIDE_BODY = screen_guide_body()
SCREEN_GUIDE_NOTE = ("列表里已有 Shotbox 但开关没反应：先选中按 − 删掉，再重新添加\n"
                     "系统提示「退出并重新打开」时点「稍后」即可，Shotbox 会自己重开")
SCREEN_POLL_INTERVAL = 2.0       # 活探针是子进程（约 40 ms），2 s 一次足够跟手


def _rgb(t, a=1.0):
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(t[0], t[1], t[2], a)


def _notify(msg):
    try:
        from . import overlay
        overlay.show(msg)
    except Exception:
        print("[shotbox]", msg, flush=True)


def preview_image(parts, header, pw, ivh):
    """把当前画布缩成预览条里的那张图（纯 numpy + PIL，无 AppKit，可无头验证）。

    规则：整张画布等比缩到条宽 `pw`。
      · 缩完高度 ≤ 条高 `ivh` → 整图返回（NSImageView 顶对齐显示，用户看到全貌）；
      · 缩完超过条高 → 只留**底部**那 ivh 像素，最新接到的内容贴条底。
    只取「填满这条预览所需」的尾部分段，长会话不必每 2 帧 vstack 整张三万像素画布。
    """
    if not parts:
        return None
    import numpy as np
    from PIL import Image as _PImage
    pw = max(1, int(pw))
    ivh = max(1, int(ivh))
    scale = pw / float(parts[0].shape[1])
    need_px = int(ivh / scale) + 2          # 填满整条预览所需的源像素高度
    tail, acc = [], 0
    for seg in reversed(parts):
        tail.append(seg)
        acc += seg.shape[0]
        if acc >= need_px:
            break
    segs = list(reversed(tail))
    if len(segs) == len(parts) and header is not None and header.shape[0]:
        segs.insert(0, header)              # 整张画布装得下时，固定表头也是画布的一部分
    cv = np.vstack(segs) if len(segs) > 1 else segs[0]
    new_h = max(1, int(cv.shape[0] * scale))
    im = _PImage.fromarray(cv).resize((pw, new_h))
    if new_h > ivh:
        im = im.crop((0, new_h - ivh, pw, new_h))       # 超出 → 只留底部
    return im


# ============ 坐标换算：AppKit 全局（左下原点）↔ CG 全局（主屏左上原点）============
def _main_height():
    """主屏（含菜单栏、原点在 (0,0) 的那块）高度 —— CG 全局坐标翻转的基准。"""
    try:
        return float(NSScreen.screens()[0].frame().size.height)
    except Exception:
        return float(NSScreen.mainScreen().frame().size.height)


def ns_to_cg(rect):
    """(x, y, w, h) AppKit 全局 → CG 全局（截图/滚轮事件用的那套）。"""
    x, y, w, h = [float(v) for v in rect]
    return (x, _main_height() - (y + h), w, h)


def cg_to_ns(rect):
    """(x, y, w, h) CG 全局 → AppKit 全局（摆窗口用的那套）。互逆。"""
    x, y, w, h = [float(v) for v in rect]
    return (x, _main_height() - (y + h), w, h)


def _screen_for_point_ns(p):
    """鼠标所在的那块屏（多屏时框选必须开在这块，不能永远用主屏）。"""
    try:
        for s in NSScreen.screens():
            f = s.frame()
            if f.origin.x <= p.x <= f.origin.x + f.size.width and \
               f.origin.y <= p.y <= f.origin.y + f.size.height:
                return s
    except Exception:
        pass
    return NSScreen.mainScreen()


def _on_screen_windows():
    """在屏普通窗口（front→back），返回 [(win_number, cg_rect)]。零屏幕录制权限。"""
    out = []
    try:
        import Quartz
        me = os.getpid()
        info = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []
        for w in info:
            try:
                if int(w.get("kCGWindowLayer", 1)) != 0:
                    continue
                if int(w.get("kCGWindowOwnerPID", -1)) == me:
                    continue
                b = w.get("kCGWindowBounds") or {}
                r = (float(b.get("X", 0)), float(b.get("Y", 0)),
                     float(b.get("Width", 0)), float(b.get("Height", 0)))
                if r[2] < 80 or r[3] < 80:
                    continue
                out.append((int(w.get("kCGWindowNumber", 0)), r))
            except Exception:
                continue
    except Exception as e:
        print("[shotbox] window list failed:", e, flush=True)
    return out


def _onscreen_window_numbers():
    """当前在屏的全部窗口号（含自家）。纯 Quartz，后台线程可调。"""
    import Quartz
    info = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
    return {int(w.get("kCGWindowNumber", 0)) for w in info}


def wait_window_gone(win_num, timeout=_OVERLAY_GONE_TIMEOUT, interval=0.01,
                     list_fn=None, sleep=time.sleep, clock=time.monotonic):
    """轮询直到 win_num 不在屏（True）或超时（False，调用方照样继续）。

    id 841 首帧带着选区手柄与蓝边：orderOut_ 只是把请求交给窗口服务器，紧接着截首帧时
    合成器还没把覆盖层撤掉。必须在后台线程调用（最多阻塞 timeout 秒）。"""
    if not win_num:
        return True
    list_fn = list_fn or _onscreen_window_numbers
    deadline = clock() + timeout
    while True:
        try:
            if int(win_num) not in list_fn():
                return True
        except Exception:
            return False
        if clock() >= deadline:
            return False
        sleep(interval)


class AccessPoller(permission_guide.Poller):
    """「去授权」后每 interval 秒查一次 scroller.available()；True → on_granted() 一次后退出。

    会话 stop 事件置位或 cancel() 都让线程退出。纯 threading，无 AppKit，可无头测。
    2026-10-15 起是引导窗建不出来时的兜底；正常路径由 permission_guide 的引导窗自己轮询。"""

    def __init__(self, scroller, on_granted, stop, interval=1.0):
        self.scroller = scroller
        super().__init__(lambda: access_live(scroller), on_granted, stop=stop,
                         interval=interval, name="shotbox-scroll-access")


def access_live(scroller):
    """辅助功能是否真的在：真滚动器先走活探针（进程内 preflight 撤销后仍 True），
    探针不可用 / 合成滚动器 → scroller.available()。"""
    fn = getattr(scroller, "live_available", None)
    r = None
    if fn is not None:
        try:
            r = fn()
        except Exception:
            r = None
    return bool(scroller.available()) if r is None else bool(r)


def screen_live():
    """屏幕录制活探针：True / False / None（探针不可用）。顺手刷新快门那边的授权记录。"""
    return capture_shutter._screen_live()


class _AccessPrefetch:
    """辅助功能活探针：会话一建就在后台查，开始滚动时不等它。

    引擎第一次问：查完了给结果，没查完给 None（照常开滚）。之后再问（两个方向都不动时）
    现查一次，撤销了仍会走授权引导。"""

    def __init__(self, scroller):
        self.scroller = scroller
        self.value = None
        self._asked = False
        threading.Thread(target=self._run, name="shotbox-access-prefetch", daemon=True).start()

    def _run(self):
        self.value = self.scroller.live_available()

    def __call__(self):
        if not self._asked:
            self._asked = True
            return self.value
        return self.scroller.live_available()


# ============ 授权后重启续截：pending 文件 ============
def write_pending(rect, auto=True, path=None, now=None):
    """记下「重启后接着截哪块」：{"rect": [x, y, w, h]（CG 全局、左上原点）, "auto", "ts"}。

    rect=None：还没框选（热键一按就被屏幕录制闸拦下）→ 重启后从框选开始；
    auto=None：重启后按设置里的默认自动滚开关。"""
    p = path or PENDING_PATH
    d = {"rect": None if rect is None else [float(v) for v in rect],
         "auto": None if auto is None else bool(auto),
         "ts": float(time.time() if now is None else now)}
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, p)
    return d


def take_pending(path=None, now=None, max_age=PENDING_MAX_AGE):
    """读出并删掉 pending（只消费一次，防重启循环）。过期 / 坏文件只删，返回 None；
    有效返回 {"rect": (x, y, w, h), "auto": bool}。"""
    p = path or PENDING_PATH
    if not os.path.exists(p):
        return None
    d = None
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        print("[shotbox] pending scroll unreadable:", e, flush=True)
    finally:
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        rect = None if d["rect"] is None else tuple(float(v) for v in d["rect"])
        age = float(time.time() if now is None else now) - float(d["ts"])
    except Exception:
        return None
    if rect is not None and (len(rect) != 4 or rect[2] < 40 or rect[3] < 60):
        return None
    if age < -5 or age > max_age:
        print("[shotbox] pending scroll expired (age %.0fs), dropped" % age, flush=True)
        return None
    a = d.get("auto", True)
    return {"rect": rect, "auto": None if a is None else bool(a)}


# ============ 「辅助功能」引导窗（会话结束后仍存活）============
def _guide():
    with _ACTIVE_LOCK:
        return _GUIDE


def _drop_guide(g):
    global _GUIDE
    with _ACTIVE_LOCK:
        if _GUIDE is g:
            _GUIDE = None


def close_guide(reason="closed"):
    global _GUIDE
    with _ACTIVE_LOCK:
        g, _GUIDE = _GUIDE, None
    if g is not None:
        try:
            g.close(reason)
        except Exception:
            pass


def open_access_guide(poll_fn, rect, on_done=None, interval=1.0):
    """主线程：弹引导窗接管授权后半程。rect = 这次框的区域（CG），授权 / 手动都接着截它。
    成功返回引导窗，建不出来返回 None（调用方退回小板 + AccessPoller）。"""
    global _GUIDE
    close_guide("replaced")
    holder = {}
    try:
        g = permission_guide.PermissionGuide(
            "辅助功能", "accessibility", list(GUIDE_BODY),
            poll_fn=poll_fn,
            on_granted=lambda: _guide_granted(holder.get("g"), rect, on_done),
            on_manual=lambda: _guide_manual(holder.get("g"), rect, on_done),
            on_reopen=_guide_reopen,
            granted_text=GUIDE_GRANTED_TEXT,
            note=GUIDE_NOTE,
            stop=None,                     # 不挂会话的 stop：会话已收掉，引导窗还要接着轮询
            interval=interval,
            close_delay=0.6)
        holder["g"] = g
        g.show()
    except Exception as ex:
        print("[shotbox] permission guide failed:", ex, flush=True)
        return None
    with _ACTIVE_LOCK:
        _GUIDE = g
    return g


def _guide_granted(g, rect, on_done):
    """引导窗看到授权（主线程）：记下区域 → 提示 → 1 s 后重启；重启后 app.py 接着自动滚。
    5 分钟内已因此重启过（防循环）→ 不再重启，就在本进程里接着截，并提示可手动重开。"""
    _drop_guide(g)
    telemetry.track_permission("accessibility", "granted")
    try:
        write_pending(rect, auto=True)
    except Exception as e:
        print("[shotbox] write pending scroll failed:", e, flush=True)
    ok = False
    try:
        ok = capture_shutter.relaunch("accessibility", marker=_AX_RESTART_MARKER,
                                      notify="已授权，正在重新打开 Shotbox 继续截长图…",
                                      delay=_RELAUNCH_DELAY)
    except Exception as e:
        print("[shotbox] relaunch failed:", e, flush=True)
    if not ok:
        take_pending()                     # 不重启就别留着，免得下次启动误续截
        _notify("已授权 · 如果自动滚没反应，请退出 Shotbox 再打开一次")
        start(on_done=on_done, rect=rect, auto=True)


def _guide_manual(g, rect, on_done):
    """这次手动滚：同一区域重开一次手动会话。"""
    _drop_guide(g)
    start(on_done=on_done, rect=rect, auto=False)


def _guide_reopen():
    try:
        permissions.open_pane("accessibility")
    except Exception as ex:
        print("[shotbox] reopen accessibility pane failed:", ex, flush=True)


# ============ 「屏幕录制」引导窗（卡 G）============
def _screen_poll():
    r = screen_live()
    return permissions.screen_recording_ok() if r is None else r


def open_screen_guide(rect=None, auto=None, on_done=None, resume=True,
                      interval=SCREEN_POLL_INTERVAL, on_dismiss=None):
    """主线程：屏幕录制没授权 → 打开设置的屏幕录制面板 + 弹引导窗。

    resume=True（滚动截图）：授权到手写 pending（rect=None 就从框选开始）→ 重启 → 启动续截；
    resume=False（普通截图）：只重启，用户再按一次快捷键。屏幕录制必须重启才生效。
    成功返回引导窗；建不出来返回 None（调用方退回文字提示）。"""
    global _GUIDE
    close_guide("replaced")
    # 先向系统发授权请求：Shotbox 进列表（开关关着），没记录过的会弹一次系统自己的框
    permissions.request_screen_recording()
    try:
        permissions.open_pane("screen")
    except Exception as ex:
        print("[shotbox] open screen pane failed:", ex, flush=True)
    holder = {}
    try:
        g = permission_guide.PermissionGuide(
            permissions.screen_pane_name(), "screen", screen_guide_body(),
            poll_fn=_screen_poll,
            on_granted=lambda: _screen_granted(holder.get("g"), rect, auto, on_done, resume),
            on_manual=lambda: (_drop_guide(holder.get("g")),
                               on_dismiss() if on_dismiss is not None else None),
            on_reopen=_screen_reopen,
            granted_text=GUIDE_GRANTED_TEXT,
            note=SCREEN_GUIDE_NOTE,
            stop=None,
            interval=interval,
            close_delay=0.6,
            manual_title="先不截了", draggable=False)
        holder["g"] = g
        g.show()
    except Exception as ex:
        print("[shotbox] screen permission guide failed:", ex, flush=True)
        return None
    with _ACTIVE_LOCK:
        _GUIDE = g
    print("[shotbox] screen recording guide opened (resume=%s rect=%s)" % (resume, rect),
          flush=True)
    return g


def _screen_granted(g, rect, auto, on_done, resume):
    """屏幕录制引导窗看到授权（主线程）：写 pending → 提示 → 1 s 后重启 → 启动续截。
    5 分钟内已因屏幕录制重启过（防循环）→ 不重启，提示手动退出再打开。"""
    _drop_guide(g)
    telemetry.track_permission("screen_recording", "granted")
    if resume:
        try:
            write_pending(rect, auto=auto)
        except Exception as e:
            print("[shotbox] write pending scroll failed:", e, flush=True)
    ok = False
    try:
        ok = capture_shutter.relaunch(
            "screen_recording", marker=capture_shutter._RESTART_MARKER,
            notify=("已授权，正在重新打开 Shotbox 继续截长图…" if resume
                    else "已授权，正在重新打开 Shotbox，之后再截一次即可"),
            delay=_RELAUNCH_DELAY)
    except Exception as e:
        print("[shotbox] relaunch failed:", e, flush=True)
    if not ok:
        if resume:
            take_pending()
        _notify("屏幕录制已授权 · 请退出 Shotbox 再打开一次，才能截到画面")


def _screen_reopen():
    try:
        permissions.open_pane("screen")
    except Exception as ex:
        print("[shotbox] reopen screen pane failed:", ex, flush=True)


# ============ S1：框选覆盖层 ============
class _KeyableWindow(NSWindow):
    """borderless 窗默认不能成为 key window → 收不到 keyDown。覆写放开。"""

    def canBecomeKeyWindow(self):
        return True

    def canBecomeMainWindow(self):
        return True


class _SelView(NSView):
    """压暗覆盖层：悬停高亮窗口 / 拖拽框选 / 8 手柄微调 / 框内拖移。"""

    def initWithFrame_(self, frame):
        self = objc.super(_SelView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.session = None
        self._down = None          # 按下点（view 坐标）
        self._cur = None
        self._sel = None           # 已确定的选区（view 坐标）
        self._drag_mode = None     # 'new' / 'move' / 0..7 手柄
        self._base = None          # move/resize 起始选区
        self._hover = None         # 悬停窗口矩形（view 坐标）
        self._moved = False
        return self

    def isFlipped(self):
        return False               # 左下原点，与 AppKit 屏幕坐标一致

    def acceptsFirstResponder(self):
        return True

    # ---------- 几何 ----------
    @objc.python_method
    def _drag_rect(self):
        if not self._down or not self._cur:
            return NSZeroRect
        x = min(self._down.x, self._cur.x)
        y = min(self._down.y, self._cur.y)
        return NSMakeRect(x, y, abs(self._cur.x - self._down.x), abs(self._cur.y - self._down.y))

    @objc.python_method
    def _handles(self, r):
        x, y, w, h = r.origin.x, r.origin.y, r.size.width, r.size.height
        return [(x, y), (x + w / 2, y), (x + w, y),
                (x, y + h / 2), (x + w, y + h / 2),
                (x, y + h), (x + w / 2, y + h), (x + w, y + h)]

    @objc.python_method
    def _hit_handle(self, p):
        if not self._sel:
            return None
        for i, (hx, hy) in enumerate(self._handles(self._sel)):
            if abs(p.x - hx) <= _HANDLE_HIT and abs(p.y - hy) <= _HANDLE_HIT:
                return i
        return None

    @objc.python_method
    def _resize(self, i, p):
        b = self._base
        x0, y0 = b.origin.x, b.origin.y
        x1, y1 = x0 + b.size.width, y0 + b.size.height
        if i in (0, 3, 5):
            x0 = p.x
        if i in (2, 4, 7):
            x1 = p.x
        if i in (0, 1, 2):
            y0 = p.y
        if i in (5, 6, 7):
            y1 = p.y
        return NSMakeRect(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))

    # ---------- 鼠标 ----------
    def mouseMoved_(self, ev):
        if self._sel is not None:
            return
        p = self.convertPoint_fromView_(ev.locationInWindow(), None)
        r = None
        if self.session is not None:
            r = self.session.window_rect_at(p)
        if (r is None) != (self._hover is None) or (r and self._hover and
                                                   tuple(r) != tuple(self._hover)):
            self._hover = r
            self.setNeedsDisplay_(True)

    def mouseDown_(self, ev):
        p = self.convertPoint_fromView_(ev.locationInWindow(), None)
        self._down = p
        self._cur = p
        self._moved = False
        h = self._hit_handle(p)
        if h is not None:
            self._drag_mode, self._base = h, self._sel
        elif self._sel is not None and _pt_in(self._sel, p):
            self._drag_mode, self._base = "move", self._sel
        else:
            self._drag_mode, self._base = "new", None
            self._sel = None
            if self.session is not None:
                self.session.selection_cleared()
        self.setNeedsDisplay_(True)

    def mouseDragged_(self, ev):
        p = self.convertPoint_fromView_(ev.locationInWindow(), None)
        self._cur = p
        if abs(p.x - self._down.x) > _CLICK_SLOP or abs(p.y - self._down.y) > _CLICK_SLOP:
            self._moved = True
        if self._drag_mode == "move" and self._base is not None:
            dx, dy = p.x - self._down.x, p.y - self._down.y
            self._sel = NSMakeRect(self._base.origin.x + dx, self._base.origin.y + dy,
                                   self._base.size.width, self._base.size.height)
        elif isinstance(self._drag_mode, int) and self._base is not None:
            self._sel = self._resize(self._drag_mode, p)
        self.setNeedsDisplay_(True)

    def mouseUp_(self, ev):
        p = self.convertPoint_fromView_(ev.locationInWindow(), None)
        if self._drag_mode == "new":
            if not self._moved:
                # 单击 = 选中悬停的那个窗口整框（CleanShot 的招牌交互）
                r = self.session.window_rect_at(p) if self.session is not None else None
                self._sel = NSMakeRect(r[0], r[1], r[2], r[3]) if r else None
            else:
                r = self._drag_rect()
                self._sel = r if (r.size.width >= 40 and r.size.height >= 60) else None
        self._down = self._cur = None
        self._drag_mode = self._base = None
        self._hover = None
        if self._sel is not None and self.session is not None:
            self.session.selection_changed(self._sel)
        self.setNeedsDisplay_(True)

    def keyDown_(self, ev):
        kc = int(ev.keyCode())
        if self.session is None:
            return
        if kc == 53:                       # Esc
            self.session.cancel_selection()
        elif kc in (36, 76):               # Return / Enter
            self.session.start_capture()

    # ---------- 绘制 ----------
    def drawRect_(self, rect):
        from AppKit import NSRectFillUsingOperation
        bounds = self.bounds()
        NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.35).set()
        NSBezierPath.fillRect_(bounds)
        r = self._sel if self._sel is not None else self._drag_rect()
        if (r is None or r.size.width < 2 or r.size.height < 2) and self._hover:
            hr = NSMakeRect(*self._hover)
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.10).set()
            NSBezierPath.fillRect_(hr)
            _rgb(_ACCENT, 0.9).set()
            bp = NSBezierPath.bezierPathWithRect_(hr)
            bp.setLineWidth_(2.0)
            bp.stroke()
        if r is None or r.size.width < 2 or r.size.height < 2:
            self._hint(bounds, "拖拽框选要长截的区域，或单击一个窗口整框选中 · Esc 取消")
            return
        NSColor.clearColor().set()
        NSRectFillUsingOperation(r, NSCompositingOperationCopy)
        _rgb(_ACCENT).set()
        bp = NSBezierPath.bezierPathWithRect_(r)
        bp.setLineWidth_(1.5)
        bp.stroke()
        if self._sel is not None:
            for (hx, hy) in self._handles(r):
                hr = NSMakeRect(hx - 4.0, hy - 4.0, 8.0, 8.0)
                NSColor.whiteColor().set()
                NSBezierPath.bezierPathWithRect_(hr).fill()
                _rgb(_ACCENT).set()
                NSBezierPath.bezierPathWithRect_(hr).stroke()
        self._size_tag(r)

    @objc.python_method
    def _text(self, s, size, color, bold=False):
        from AppKit import NSAttributedString, NSForegroundColorAttributeName, NSFontAttributeName
        f = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)
        return NSAttributedString.alloc().initWithString_attributes_(
            s, {NSForegroundColorAttributeName: color, NSFontAttributeName: f})

    @objc.python_method
    def _hint(self, bounds, text):
        try:
            s = self._text(text, 15, NSColor.whiteColor())
            sz = s.size()
            s.drawAtPoint_(NSMakePoint((bounds.size.width - sz.width) / 2, bounds.size.height * 0.62))
        except Exception:
            pass

    @objc.python_method
    def _size_tag(self, r):
        try:
            s = self._text("%d × %d" % (int(r.size.width), int(r.size.height)),
                           12, NSColor.whiteColor(), bold=True)
            y = r.origin.y + r.size.height + 5
            if y + 16 > self.bounds().size.height:
                y = r.origin.y - 18
            s.drawAtPoint_(NSMakePoint(r.origin.x + 3, y))
        except Exception:
            pass


def _pt_in(r, p):
    return (r.origin.x <= p.x <= r.origin.x + r.size.width and
            r.origin.y <= p.y <= r.origin.y + r.size.height)


# ============ 工具条状态文案（方案 §三 S2）============
STATUS_TEXTS = {
    "capturing": ("截长图中 · 上下滚动都行", _ACCENT),
    "gap": ("跳过了一段 · 往回滚一点就接上", _WARN),
    "edge": ("到边了 · 正在收尾", _ACCENT),
    "full": ("已到长度上限 · 正在收尾", _WARN),
    "not_scrollable": ("这个区域不滚动 · 手动滚或重新框选", _WARN),
    "auto_failed": ("这个窗口不响应自动滚动 · 请手动滚", _WARN),
    "need_access": ("等待辅助功能授权 · 也可以直接手动滚", _WARN),
    "need_screen": ("没有屏幕录制权限 · 已打开引导", _WARN),
    "bottom_uncertain": ("像是到边了 · 点完成或继续滚", _WARN),
    "done": ("正在保存…", _ACCENT),
    "error": ("截取失败（屏幕录制权限或显示器变化）", _WARN),
}


# ============ 会话 ============
class _ScrollSession(NSObject):

    # ---------- 生命周期 ----------
    @objc.python_method
    def setup(self, on_done=None, auto=None, confirm=True):
        # confirm：确认窗已删（2026-10-14），参数保留只为兼容 web.py / e2e 的调用，忽略。
        cfg = {}
        try:
            cfg = config.load_config()
        except Exception:
            cfg = {}
        self.on_done = on_done
        self.want_auto = bool(cfg.get("scroll_autoscroll", True)) if auto is None else bool(auto)
        self.stop = threading.Event()
        self.finalizing = False
        self.overlay = self.selview = self.selBar = None
        self.outline = self.toolbar = self.preview = self.accessPanel = None
        self.previewIV = self.statusLab = self.countLab = self.autoBtn = None
        self.sel_ns = None          # 选区（AppKit 全局）
        self.sel_cg = None          # 选区（CG 全局）
        self.engine = None
        self.hints = scroll_engine.HintCounter()
        self._monitor = None
        self._key_monitor = None
        self._key_local = None
        self._cap_thread = None
        self._pv_dirty = threading.Event()   # 预览「需要刷新」标志（匹配线程只置位）
        self._pv_thread = None
        self.access_state = "unknown"        # ok / prompt / waiting / granted / manual
        self._access_poller = None
        self._access_poll_interval = 1.0
        self._handoff = False                # 去授权：本次会话已交给引导窗收尾
        self._pending = None        # (path, segments, w, h, stats)
        self._ingest = None         # None / pending / done / skipped / failed（状态接口给自动化用）
        self.saved_path = None
        self.state = "selecting"
        self._t_start = time.monotonic()
        self._flow = telemetry.flow_timer("capture")  # P7-SB：整个滚动截图流程成功/失败/取消
        with _ACTIVE_LOCK:
            _LIVE.append(self)
        _set_active(self)

    @objc.python_method
    def _flow_timer(self):
        """惰性拿 self._flow：单测里的 bare_session() 绕开 setup() 直接构造实例，
        不会有这个属性，这里兜底新建一个（只影响耗时统计的起点，不影响事件本身
        是否发出，flow_timer.finish() 本身也绝不抛异常）。"""
        ft = getattr(self, "_flow", None)
        if ft is None:
            ft = telemetry.flow_timer("capture")
            self._flow = ft
        return ft

    # ---------- S1 ----------
    @objc.python_method
    def begin_selection(self):
        p = NSEvent.mouseLocation()
        scr = _screen_for_point_ns(p)
        f = scr.frame()
        self.screen_origin = (float(f.origin.x), float(f.origin.y))
        win = _KeyableWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            f, _BORDERLESS, NSBackingStoreBuffered, False)
        win.setLevel_(_SCREENSAVER_LEVEL)
        win.setOpaque_(False)
        win.setBackgroundColor_(NSColor.clearColor())
        win.setReleasedWhenClosed_(False)
        win.setIgnoresMouseEvents_(False)
        win.setAcceptsMouseMovedEvents_(True)
        try:
            win.setCollectionBehavior_(_CAN_JOIN_ALL_SPACES)
        except Exception:
            pass
        view = _SelView.alloc().initWithFrame_(NSMakeRect(0, 0, f.size.width, f.size.height))
        view.session = self
        win.setContentView_(view)
        self.overlay = win
        self.selview = view
        self._build_sel_toolbar(view)
        win.makeKeyAndOrderFront_(None)
        try:
            from AppKit import NSApplication
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            win.makeFirstResponder_(view)
        except Exception:
            pass

    @objc.python_method
    def _build_sel_toolbar(self, view):
        """选区旁的紧凑工具条：开始 ⏎ / 自动滚动 / 取消 esc。默认隐藏，框好才出现。

        三个控件放进一块不透明圆角底板里 —— 直接贴在压暗层上时，复选框自身没有背景，
        底下网页的文字会从它中间透出来，看着像几个按钮糊在一起（首轮界面截图实证）。
        """
        bar = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, _SEL_BAR_W, _SEL_BAR_H))
        bar.setWantsLayer_(True)
        bar.layer().setBackgroundColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
            0.985, 0.985, 0.992, 1.0).CGColor())
        bar.layer().setCornerRadius_(10.0)
        bar.layer().setBorderWidth_(1.0)
        bar.layer().setBorderColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
            0.906, 0.914, 0.929, 1.0).CGColor())
        bar.setHidden_(True)
        view.addSubview_(bar)
        self.selBar = bar
        by = _SEL_BAR_H - 35                 # 按钮行贴上，下面留一行灰字
        start = NSButton.alloc().initWithFrame_(NSMakeRect(10, by, 132, 30))
        start.setTitle_("开始截长图 ⏎")
        start.setBezelStyle_(NSBezelStyleRounded)
        start.setKeyEquivalent_("\r")
        start.setTarget_(self)
        start.setAction_("onStart:")
        auto = NSButton.alloc().initWithFrame_(NSMakeRect(152, by, 92, 30))
        auto.setTitle_("自动滚动")
        try:
            auto.setButtonType_(3)          # NSButtonTypeSwitch（复选框）
        except Exception:
            pass
        auto.setState_(1 if self.want_auto else 0)
        auto.setTarget_(self)
        auto.setAction_("onToggleAuto:")
        cancel = NSButton.alloc().initWithFrame_(NSMakeRect(254, by, 84, 30))
        cancel.setTitle_("取消 esc")
        cancel.setBezelStyle_(NSBezelStyleRounded)
        cancel.setTarget_(self)
        cancel.setAction_("onSelCancel:")
        self.selBtns = [start, auto, cancel]
        for b in self.selBtns:
            bar.addSubview_(b)
        tip = self._label(bar, NSMakeRect(10, 5, _SEL_BAR_W - 20, 15),
                          "向上或向下滚都行", 11, _rgb(_MUTED))
        try:
            from AppKit import NSTextAlignmentCenter
            tip.setAlignment_(NSTextAlignmentCenter)
        except Exception:
            pass

    @objc.python_method
    def window_rect_at(self, p_view):
        """view 坐标点 → 命中的最前窗口矩形（view 坐标）；没命中返回 None。"""
        ox, oy = self.screen_origin
        gx, gy = p_view.x + ox, p_view.y + oy
        mh = _main_height()
        cx, cy = gx, mh - gy
        for _num, (x, y, w, h) in _on_screen_windows():
            if x <= cx <= x + w and y <= cy <= y + h:
                nx, ny, nw, nh = cg_to_ns((x, y, w, h))
                return (nx - ox, ny - oy, nw, nh)
        return None

    @objc.python_method
    def selection_cleared(self):
        try:
            if getattr(self, "selBar", None) is not None:
                self.selBar.setHidden_(True)
        except Exception:
            pass

    @objc.python_method
    def selection_changed(self, r):
        """把工具条摆到选区正下方；下面放不下就放上面，都放不下才压进选区内。"""
        try:
            bounds = self.selview.bounds()
            bx = r.origin.x + (r.size.width - _SEL_BAR_W) / 2.0
            by = r.origin.y - _SEL_BAR_H - 8
            if by < 8:
                by = r.origin.y + r.size.height + 8
            if by + _SEL_BAR_H > bounds.size.height - 8:
                by = max(8, r.origin.y + 8)
            bx = max(8, min(bx, bounds.size.width - _SEL_BAR_W - 8))
            self.selBar.setFrameOrigin_(NSMakePoint(bx, by))
            self.selBar.setHidden_(False)
            self.selview.setNeedsDisplay_(True)
        except Exception as e:
            print("[shotbox] selection toolbar layout failed:", e, flush=True)

    def onToggleAuto_(self, sender):
        self.want_auto = bool(sender.state())
        try:
            want = self.want_auto
            config.update_config(lambda c: c.__setitem__("scroll_autoscroll", want))
        except Exception:
            pass

    def onSelCancel_(self, sender):
        self.cancel_selection()

    def onStart_(self, sender):
        self.start_capture()

    @objc.python_method
    def cancel_selection(self):
        self._flow_timer().finish(False, "cancelled")
        self._close_windows()
        self._retire()

    @objc.python_method
    def start_capture(self):
        r = getattr(self.selview, "_sel", None) if self.selview is not None else None
        if r is None or r.size.width < 40 or r.size.height < 60:
            return
        ox, oy = self.screen_origin
        ns = (r.origin.x + ox, r.origin.y + oy, r.size.width, r.size.height)
        win_num = None
        try:
            win_num = int(self.overlay.windowNumber()) if self.overlay is not None else None
        except Exception:
            win_num = None
        self.state = "starting"
        self._close_windows()      # 主线程内直接执行（orderOut_）

        # 首帧之前确认覆盖层真的已离屏（≤ 150 ms），否则选区手柄 / 蓝边会被截进长图首帧。
        # 轮询放后台线程，主线程不阻塞；确认后再回主线程建窗、开引擎。
        def _arm():
            t0 = time.monotonic()
            gone = wait_window_gone(win_num)
            if not gone:
                print("[shotbox] scroll overlay still on screen after %d ms, starting anyway"
                      % int((time.monotonic() - t0) * 1000), flush=True)
            if not self.stop.is_set():
                mainthread.on_main(lambda: self.begin_capture(ns))
        threading.Thread(target=_arm, name="shotbox-scroll-arm", daemon=True).start()

    # ---------- S2 ----------
    @objc.python_method
    def _backing_scale(self):
        """选区所在屏的每 point 像素数（Retina=2）。滚轮事件用 point，帧用像素。"""
        try:
            x, y, w, h = self.sel_ns
            scr = _screen_for_point_ns(NSMakePoint(x + w / 2.0, y + h / 2.0))
            return float(scr.backingScaleFactor()) or 1.0
        except Exception:
            return 1.0

    @objc.python_method
    def begin_capture(self, ns_rect):
        self.sel_ns = tuple(float(v) for v in ns_rect)
        self.sel_cg = ns_to_cg(self.sel_ns)
        self._scale = self._backing_scale()
        self.state = "capturing"
        self._t_start = time.monotonic()
        self._build_outline()
        self._build_toolbar()
        self._build_preview()
        self._install_scroll_monitor()
        self._install_key_monitor()
        below = None
        try:
            below = int(self.outline.windowNumber()) if self.outline is not None else None
        except Exception:
            below = None
        try:
            # 新帧源按 PID 排除自家窗口；旧引擎没有 exclude_pid 参数时退回 below_window。
            source = scroll_engine.CGFrameSource(self.sel_cg, below_window=below,
                                                 exclude_pid=os.getpid())
        except TypeError:
            source = scroll_engine.CGFrameSource(self.sel_cg, below_window=below)
        # 滚动器总是建：起步没勾自动滚，中途点 ▶ 也要能走授权流程。
        scroller = None
        try:
            scroller = scroll_engine.CGScroller(self.sel_cg, scale=self._scale)
        except Exception as e:
            print("[shotbox] scroller unavailable:", e, flush=True)
        granted = False
        try:
            granted = bool(scroller.available()) if scroller is not None \
                else permissions.accessibility_ok()
        except Exception:
            granted = False
        # 会话开始就记一次权限状态（原来只在点 ▶ 时记，没点过的人永远看不到）
        telemetry.track_permission("accessibility", "granted" if granted else "denied")
        self.access_state = "ok" if granted else "unknown"
        self.engine = scroll_engine.ScrollCaptureSession(
            source, auto=self.want_auto, scroller=scroller, hints=self.hints,
            stop=self.stop, on_progress=self._on_progress, on_status=self._on_status,
            access_probe=None if scroller is None else _AccessPrefetch(scroller),
            screen_probe=screen_live)
        self._start_preview_worker()
        self._cap_thread = threading.Thread(target=self._run_engine, name="shotbox-scroll",
                                            daemon=True)
        self._cap_thread.start()
        if self.want_auto and not granted:
            self._show_access_panel()

    @objc.python_method
    def _run_engine(self):
        capture_shutter.boost_thread()
        try:
            self.engine.run()
        except Exception as e:
            print("[shotbox] scroll engine crashed:", e, flush=True)
        if self.engine is not None and self.engine.status in ("edge", "full") \
                and not self.stop.is_set():
            time.sleep(0.1)           # 到边后留一瞬让最后一帧的预览刷出来（结果直接进卡片，不必久等）
            mainthread.on_main(lambda: self.finish(True))

    @objc.python_method
    def _build_outline(self):
        """细边框（点击穿透）：既让用户知道在截哪儿，又是帧源的「排除自家窗口」基准。"""
        try:
            x, y, w, h = self.sel_ns
            win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(x - 2, y - 2, w + 4, h + 4), _BORDERLESS, NSBackingStoreBuffered, False)
            win.setLevel_(NSFloatingWindowLevel)
            win.setOpaque_(False)
            win.setBackgroundColor_(NSColor.clearColor())
            win.setIgnoresMouseEvents_(True)
            win.setReleasedWhenClosed_(False)
            v = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w + 4, h + 4))
            v.setWantsLayer_(True)
            v.layer().setBorderWidth_(2.0)
            v.layer().setBorderColor_(_rgb(_ACCENT, 0.95).CGColor())
            v.layer().setCornerRadius_(2.0)
            win.setContentView_(v)
            try:
                win.setCollectionBehavior_(_CAN_JOIN_ALL_SPACES)
            except Exception:
                pass
            win.orderFrontRegardless()
            self.outline = win
        except Exception as e:
            print("[shotbox] outline failed:", e, flush=True)
            self.outline = None

    @objc.python_method
    def _panel(self, rect, radius=12.0):
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, _BORDERLESS | _NONACTIVATING, NSBackingStoreBuffered, False)
        # 比边框窗高一层：CGWindowListCreateImage 用 BelowWindow(边框窗) 取画面，
        # 层级更高的自家浮窗天然被排除在帧之外（也就不会被截进长图里）。
        panel.setFloatingPanel_(True)   # 必须在 setLevel_ 之前：它会把层级重置成 3
        panel.setLevel_(NSStatusWindowLevel)
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
            0.985, 0.985, 0.992, 0.99))
        try:
            panel.setCollectionBehavior_(_CAN_JOIN_ALL_SPACES)
            cv = panel.contentView()
            cv.setWantsLayer_(True)
            cv.layer().setCornerRadius_(radius)
            cv.layer().setBorderWidth_(1.0)
            cv.layer().setBorderColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.906, 0.914, 0.929, 1.0).CGColor())
        except Exception:
            pass
        return panel

    @objc.python_method
    def _label(self, cv, rect, text, size, color, bold=False):
        t = NSTextField.alloc().initWithFrame_(rect)
        t.setStringValue_(text)
        t.setBezeled_(False)
        t.setDrawsBackground_(False)
        t.setEditable_(False)
        t.setSelectable_(False)
        t.setTextColor_(color)
        t.setFont_(NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size))
        cv.addSubview_(t)
        return t

    @objc.python_method
    def _build_toolbar(self):
        """紧凑工具条：状态 · 已接 N 屏 · 自动 ▶/■ · 完成 ⏎ · ✕。摆在选区外，绝不遮内容。"""
        try:
            x, y, w, h = self.sel_ns
            tw, th = 396.0, 40.0
            vf = _screen_for_point_ns(NSMakePoint(x + w / 2, y + h / 2)).visibleFrame()
            tx = x + (w - tw) / 2.0
            ty = y - th - 10
            if ty < vf.origin.y + 6:
                ty = y + h + 10
            if ty + th > vf.origin.y + vf.size.height - 6:
                ty = vf.origin.y + 8
            tx = max(vf.origin.x + 8, min(tx, vf.origin.x + vf.size.width - tw - 8))
            self._tb_rect = (tx, ty, tw, th)
            panel = self._panel(NSMakeRect(tx, ty, tw, th), radius=10.0)
            cv = panel.contentView()
            self.statusLab = self._label(cv, NSMakeRect(14, 11, 168, 18),
                                         "截长图中 · 上下滚动都行", 12.5, _rgb(_ACCENT))
            try:
                self.statusLab.cell().setLineBreakMode_(4)     # NSLineBreakByTruncatingTail
            except Exception:
                pass
            self.countLab = self._label(cv, NSMakeRect(184, 11, 74, 18),
                                        "已接 0 屏", 12, _rgb(_MUTED))
            ab = NSButton.alloc().initWithFrame_(NSMakeRect(258, 6, 44, 28))
            ab.setTitle_("■" if self.want_auto else "▶")
            ab.setBezelStyle_(NSBezelStyleRounded)
            ab.setTarget_(self)
            ab.setAction_("onAuto:")
            cv.addSubview_(ab)
            self.autoBtn = ab
            done = NSButton.alloc().initWithFrame_(NSMakeRect(304, 6, 60, 28))
            done.setTitle_("完成 ⏎")
            done.setBezelStyle_(NSBezelStyleRounded)
            done.setTarget_(self)
            done.setAction_("onDone:")
            cv.addSubview_(done)
            x_btn = NSButton.alloc().initWithFrame_(NSMakeRect(364, 6, 26, 28))
            x_btn.setTitle_("✕")
            x_btn.setBezelStyle_(NSBezelStyleRounded)
            x_btn.setTarget_(self)
            x_btn.setAction_("onCancel:")
            cv.addSubview_(x_btn)
            panel.orderFrontRegardless()
            self.toolbar = panel
        except Exception as e:
            print("[shotbox] toolbar failed:", e, flush=True)
            self.toolbar = None

    @objc.python_method
    def _build_preview(self):
        """竖向 live 预览条（作者 06-26 点名要的形态）：底对齐显示最近接到的内容。"""
        try:
            x, y, w, h = self.sel_ns
            vf = _screen_for_point_ns(NSMakePoint(x + w / 2, y + h / 2)).visibleFrame()
            pw = 160.0
            ph = min(max(h, 320.0), vf.size.height * 0.82)
            px = x + w + 14
            if px + pw > vf.origin.x + vf.size.width - 8:
                px = x - pw - 14
            px = max(vf.origin.x + 8, min(px, vf.origin.x + vf.size.width - pw - 8))
            py = y + h - ph
            py = max(vf.origin.y + 8, min(py, vf.origin.y + vf.size.height - ph - 8))
            panel = self._panel(NSMakeRect(px, py, pw, ph))
            cv = panel.contentView()
            self._label(cv, NSMakeRect(10, ph - 23, pw - 20, 16),
                        "预览 · 滚到哪接到哪", 11, _rgb(_MUTED))
            iv = NSImageView.alloc().initWithFrame_(NSMakeRect(8, 8, pw - 16, ph - 30))
            try:
                iv.setImageScaling_(3)        # ProportionallyUpOrDown
                iv.setImageAlignment_(1)      # Top
            except Exception:
                pass
            iv.setImageFrameStyle_(0)
            cv.addSubview_(iv)
            self.preview = panel
            self.previewIV = iv
            self._iv_w = int(pw - 16)
            self._iv_h = int(ph - 30)
            panel.orderFrontRegardless()
        except Exception as e:
            print("[shotbox] preview failed:", e, flush=True)
            self.preview = self.previewIV = None

    # ---------- 自动滚权限说明板 ----------
    @objc.python_method
    def _build_access_panel(self):
        """工具条正下方 300×110 的说明板（层级与工具条相同，帧源按 PID 排除）。主线程调用。"""
        x, y, w, h = self.sel_ns
        tx, ty, tw, th = getattr(self, "_tb_rect", None) or (x + (w - 396.0) / 2.0,
                                                               y - 50.0, 396.0, 40.0)
        vf = _screen_for_point_ns(NSMakePoint(x + w / 2, y + h / 2)).visibleFrame()
        px = tx + (tw - _ACCESS_W) / 2.0
        py = ty - _ACCESS_H - 8
        # 工具条在选区上方、或下面放不下 → 板子摆到工具条上面
        if ty > y or py < vf.origin.y + 6:
            py = ty + th + 8
        px = max(vf.origin.x + 8, min(px, vf.origin.x + vf.size.width - _ACCESS_W - 8))
        panel = self._panel(NSMakeRect(px, py, _ACCESS_W, _ACCESS_H))
        cv = panel.contentView()
        self._label(cv, NSMakeRect(14, _ACCESS_H - 32, _ACCESS_W - 28, 18),
                    "自动滚动需要「辅助功能」权限", 13, _rgb(_TEXT), bold=True)
        self.accessBody = self._label(cv, NSMakeRect(14, _ACCESS_H - 56, _ACCESS_W - 28, 18),
                                      "Shotbox 只用它替你滚动页面，不读取任何内容",
                                      11.5, _rgb(_MUTED))
        manual = NSButton.alloc().initWithFrame_(NSMakeRect(_ACCESS_W - 210, 12, 106, 30))
        manual.setTitle_("这次手动滚")
        manual.setBezelStyle_(NSBezelStyleRounded)
        manual.setTarget_(self)
        manual.setAction_("onAccessManual:")
        cv.addSubview_(manual)
        grant = NSButton.alloc().initWithFrame_(NSMakeRect(_ACCESS_W - 100, 12, 88, 30))
        grant.setTitle_("去授权")
        grant.setBezelStyle_(NSBezelStyleRounded)
        try:
            grant.setBezelColor_(_rgb(_ACCENT))        # 主按钮（10.12.2+）
        except Exception:
            pass
        grant.setTarget_(self)
        grant.setAction_("onAccessGrant:")
        cv.addSubview_(grant)
        self.accessGrantBtn = grant
        panel.orderFrontRegardless()
        return panel

    @objc.python_method
    def _show_access_panel(self, force=False):
        """无辅助功能权限且想自动滚 → 弹说明板。force=True（用户点 ▶）无视「这次手动滚」。主线程。"""
        if getattr(self, "accessPanel", None) is not None:
            return
        st = getattr(self, "access_state", "unknown")
        if st == "granted" or (st == "manual" and not force):
            return
        e = getattr(self, "engine", None)
        if e is None or getattr(e, "scroller", None) is None:
            return
        try:
            self.accessPanel = self._build_access_panel()
        except Exception as ex:
            print("[shotbox] access panel failed:", ex, flush=True)
            self.accessPanel = None
            return
        self.access_state = "prompt"
        self._on_status("need_access")

    @objc.python_method
    def _close_access_panel(self):
        p = getattr(self, "accessPanel", None)
        self.accessPanel = None
        self.accessBody = self.accessGrantBtn = None
        if p is not None:
            try:
                p.orderOut_(None)
            except Exception:
                pass

    def onAccessGrant_(self, sender):
        e = self.engine
        sc = getattr(e, "scroller", None) if e is not None else None
        if sc is None:
            return
        # 每次点都做两件事（作者 10-15 实测「点了根本打不开，几次都失败」）：
        # ① CGRequestPostEventAccess：把 Shotbox 加进「辅助功能」列表（系统弹窗只出第一次，
        #    之后静默返回，但列表项已经在了）；② 直接把系统设置打开到辅助功能面板并拉到最前。
        # 只靠 ① 的话，第二次起用户看到的就是「什么都没发生」。
        req = None
        try:
            req = bool(sc.request_access())
        except Exception as ex:
            print("[shotbox] CGRequestPostEventAccess failed:", ex, flush=True)
        try:
            permissions.request_accessibility_prompt()   # 标准 AX 申请：把 App 挂进列表
        except Exception:
            pass
        opened = ""
        try:
            opened = permissions.open_pane("accessibility")
        except Exception as ex:
            print("[shotbox] open accessibility pane failed:", ex, flush=True)
        print("[shotbox] access grant clicked: request=%s pane=%s" % (req, opened or "FAILED"),
              flush=True)
        self.access_state = "waiting"
        # 引导窗接管后半程（卡 D）；卡 E：截图界面整个收掉，不然挡住用户在系统设置里操作。
        # 授权到手 → 重启续截；这次手动滚 → 同一区域重开手动会话。建不出引导窗才退回
        # 小板文案 + AccessPoller（会话保留，授权后当场切自动）。
        if self._handoff_to_guide():
            return
        try:
            if getattr(self, "accessBody", None) is not None:
                self.accessBody.setStringValue_(
                    "在「辅助功能」列表里打开 Shotbox 的开关；没有就点 + 添加 /Applications/Shotbox.app"
                    if opened else
                    "没能自动打开系统设置：请手动到 隐私与安全性 › 辅助功能 打开 Shotbox")
            if getattr(self, "accessGrantBtn", None) is not None:
                self.accessGrantBtn.setTitle_("再开设置")
        except Exception:
            pass
        poller = getattr(self, "_access_poller", None)
        if poller is None or not poller.alive():
            poller = AccessPoller(sc, lambda: mainthread.on_main(self._on_access_granted),
                                  self.stop, interval=getattr(self, "_access_poll_interval", 1.0))
            self._access_poller = poller
            poller.start()

    @objc.python_method
    def _handoff_to_guide(self):
        """去授权：弹引导窗 → 结束本次会话（关 outline / toolbar / preview / 小板，引擎停、
        鼠标还原，flow_result=permission，不存图不弹卡片），只留引导窗。主线程。成功 True。"""
        e = getattr(self, "engine", None)
        sc = getattr(e, "scroller", None) if e is not None else None
        rect = getattr(self, "sel_cg", None)
        if sc is None or rect is None:
            return False
        g = open_access_guide(lambda: access_live(sc), tuple(rect), on_done=self.on_done,
                              interval=getattr(self, "_access_poll_interval", 1.0))
        if g is None:
            return False
        self._handoff = True
        self._stop_access_poll()
        self._close_access_panel()
        print("[shotbox] scroll session handed off to accessibility guide: rect=%s"
              % (tuple(int(v) for v in rect),), flush=True)
        self.finish(False, reason="permission")
        return True

    def onAccessManual_(self, sender):
        """这次手动滚：收板、停轮询，不写配置（下次仍问）。"""
        self._stop_access_poll()
        self._close_access_panel()
        self.access_state = "manual"
        self._on_status("capturing")

    @objc.python_method
    def _stop_access_poll(self):
        p = getattr(self, "_access_poller", None)
        if p is not None:
            p.cancel()

    @objc.python_method
    def _on_access_granted(self):
        """轮询看到权限到手（主线程）：当场切自动滚，不让用户重来。"""
        if self.stop.is_set() or getattr(self, "access_state", "") == "granted":
            return
        self.access_state = "granted"
        self._close_access_panel()
        e = self.engine
        if e is not None:
            fn = getattr(e, "access_granted", None)
            try:
                if callable(fn):
                    fn()                                 # 新引擎：自己 prepare() + 切自动
                else:
                    sc = getattr(e, "scroller", None)    # 旧引擎兜底
                    if sc is not None:
                        sc.prepare()
                    e.mode = "auto"
            except Exception as ex:
                print("[shotbox] access_granted failed:", ex, flush=True)
        telemetry.track_permission("accessibility", "granted")
        try:
            if self.autoBtn is not None:
                self.autoBtn.setTitle_("■")
        except Exception:
            pass
        self._on_status("capturing")

    # ---------- 输入监听 ----------
    @objc.python_method
    def _install_scroll_monitor(self):
        """滚轮 delta = 权威外部测量。空白页/冷启动没有像素锚，它是引擎唯一先验。"""
        def _h(ev):
            try:
                # scrollingDeltaY 是 point，引擎算的是画布像素 —— Retina 上差 2 倍，
                # 提示不换算等于给引擎喂一个系统性偏小的先验。
                self.hints.add(-float(ev.scrollingDeltaY()) * self._scale)
            except Exception:
                pass
            return ev
        try:
            from AppKit import NSEventMaskScrollWheel
            self._monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                NSEventMaskScrollWheel, _h)
        except Exception as e:
            print("[shotbox] scroll monitor unavailable:", e, flush=True)
            self._monitor = None

    @objc.python_method
    def _install_key_monitor(self):
        """Return 完成 / Esc 取消 / Space 切自动。需辅助功能权限；没有就靠工具条按钮兜底。"""
        def _handle(ev):
            try:
                kc = int(ev.keyCode())
            except Exception:
                return
            if kc in (36, 76):
                mainthread.on_main(lambda: self.finish(True))
            elif kc == 53:
                mainthread.on_main(lambda: self.finish(False))
            elif kc == 49:
                mainthread.on_main(self.toggle_auto)

        try:
            from AppKit import NSEventMaskKeyDown
            self._key_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                NSEventMaskKeyDown, lambda ev: _handle(ev))
            self._key_local = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                NSEventMaskKeyDown, lambda ev: (_handle(ev), ev)[1])
        except Exception as e:
            print("[shotbox] key monitor unavailable:", e, flush=True)

    # ---------- 引擎回调（后台线程 → 主线程）----------
    @objc.python_method
    def _on_progress(self, sess):
        """匹配线程回调：只更新计数、给预览线程置「需要刷新」标志，绝不在这里缩图编码
        （原来每两帧在截帧线程上 PIL 缩放 + PNG 编码，采样率掉到 10～12 fps）。"""
        mainthread.on_main(self._update_counts)
        ev = getattr(self, "_pv_dirty", None)
        if ev is not None:
            ev.set()

    @objc.python_method
    def _start_preview_worker(self):
        t = getattr(self, "_pv_thread", None)
        if t is not None and t.is_alive():
            return
        self._pv_thread = threading.Thread(target=self._preview_loop,
                                           name="shotbox-scroll-preview", daemon=True)
        self._pv_thread.start()

    @objc.python_method
    def _preview_loop(self):
        """独立预览线程：≤ 5 Hz 取 engine.parts / header 生成 PNG，主线程只 setImage_。
        会话 stop 置位即退出。"""
        dirty, stop = self._pv_dirty, self.stop
        while not stop.is_set():
            if not dirty.wait(0.25):
                continue
            if stop.is_set():
                break
            dirty.clear()
            if not self._refresh_preview():
                dirty.set()                 # 引擎正改 parts 时快照失败：下一拍重试
            stop.wait(_PREVIEW_MIN_INTERVAL)

    @objc.python_method
    def _on_status(self, st):
        t, c = STATUS_TEXTS.get(st, ("截长图中", _ACCENT))
        # 估算 12.5 pt 下的宽度（全角 ≈ 字号，其余 ≈ 0.4 字号）；放不进 168 pt 就占计数位
        long_text = sum(12.5 if ord(ch) > 0x2E80 else 5.0 for ch in t) > 166

        def _u():
            try:
                if self.statusLab is not None:
                    self.statusLab.setStringValue_(t)
                    self.statusLab.setTextColor_(_rgb(c))
                    # 长提示占用「已接 N 屏」的位置，不截断成半句话
                    self.statusLab.setFrame_(NSMakeRect(14, 11, 242 if long_text else 168, 18))
                if getattr(self, "countLab", None) is not None:
                    self.countLab.setHidden_(long_text)
                if st in ("auto_failed", "need_access", "not_scrollable") \
                        and self.autoBtn is not None:
                    self.autoBtn.setTitle_("▶")
            except Exception:
                pass
            if st == "need_access":
                self._show_access_panel()
            elif st == "need_screen":
                self._screen_handoff()
        mainthread.on_main(_u)

    @objc.python_method
    def _screen_handoff(self):
        """首帧兜底判出屏幕录制被撤（卡 G）：弹屏幕录制引导窗，收掉本次会话（不存图、
        不出「没接到内容」），授权后重启续截同一区域。主线程。"""
        if self.finalizing:
            return
        rect = getattr(self, "sel_cg", None)
        open_screen_guide(rect=tuple(rect) if rect is not None else None,
                          auto=getattr(self, "want_auto", None), on_done=self.on_done)
        self._handoff = True
        self.finish(False, reason="permission")

    @objc.python_method
    def _update_counts(self):
        try:
            if self.countLab is not None and self.engine is not None:
                self.countLab.setStringValue_("已接 %.1f 屏" % self.engine.screens)
        except Exception:
            pass

    @objc.python_method
    def _refresh_preview(self):
        """预览 = 整张画布等比缩到条宽 —— 预览显示的就是最终结果，不是另算一份。

        缩放后**装得下**：整图显示（顶对齐，用户看到全貌）；
        **装不下**：显示底部，最新接到的内容贴条底。
        旧实现固定取尾部 3200 px 再缩：缩完往往只占预览条上半截，下面一大片留白，
        看着像「没接上」（fable 亲审截图实证）。取多少像素得由「填满这条预览」倒算。
        """
        e = self.engine
        if self.previewIV is None or e is None or not e.parts:
            return True
        try:
            import io
            pw = max(40, int(getattr(self, "_iv_w", 144)))
            ivh = max(40, int(getattr(self, "_iv_h", 300)))
            # 快照：引擎线程可能正在两端追加 parts
            im = preview_image(list(e.parts), e.header, pw, ivh)
            if im is None:
                return True
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            data = buf.getvalue()

            def _set():
                try:
                    from Foundation import NSData
                    nsd = NSData.dataWithBytes_length_(data, len(data))
                    img = NSImage.alloc().initWithData_(nsd)
                    if img is not None and self.previewIV is not None:
                        self.previewIV.setImage_(img)
                except Exception:
                    pass
            mainthread.on_main(_set)
            return True
        except Exception as ex:
            print("[shotbox] preview refresh failed:", ex, flush=True)
            return False

    # ---------- 工具条动作 ----------
    def onDone_(self, sender):
        self.finish(True)

    def onCancel_(self, sender):
        self.finish(False)

    def onAuto_(self, sender):
        self.toggle_auto()

    @objc.python_method
    def toggle_auto(self):
        e = self.engine
        if e is None:
            return
        if e.mode == "auto":
            e.mode = "manual"
            # 用户主动停自动滚 → 鼠标当场还原到 prepare() 之前的位置，不等会话结束
            # （会话可能还要手动滚很久，鼠标一直被钉在选区中心就是坏了）。
            sc = e.scroller
            if sc is not None:
                try:
                    sc.restore()
                except Exception:
                    pass
            title = "▶"
        else:
            sc = e.scroller
            available = bool(sc is not None and sc.available())
            # CGPreflightPostEventAccess 对应系统设置里的「辅助功能」权限。
            telemetry.track_permission("accessibility", "granted" if available else "denied")
            if not available:
                self._show_access_panel(force=True)     # 说明板里的「去授权」才弹系统框
                self._on_status("need_access")
                return
            try:
                sc.prepare()
            except Exception:
                pass
            e.mode = "auto"
            e._downstepped = False
            e.bottom_streak = 0
            title = "■"
        try:
            if self.autoBtn is not None:
                self.autoBtn.setTitle_(title)
        except Exception:
            pass

    # ---------- 收尾 ----------
    @objc.python_method
    def finish(self, ok, reason="cancelled"):
        """reason 只对 ok=False 有意义：cancelled = 用户 Esc / ✕（顺带关掉引导窗）；
        permission = 去授权交给引导窗（引导窗留着）。"""
        if self.finalizing:
            return
        self.finalizing = True
        self.stop.set()
        self._stop_access_poll()
        if not ok and reason == "cancelled" and not getattr(self, "_handoff", False):
            close_guide("session cancelled")
        self._on_status("done" if ok else "capturing")
        threading.Thread(target=self._finalize, args=(ok, reason),
                         name="shotbox-scroll-fin", daemon=True).start()

    @objc.python_method
    def _finalize(self, ok, reason="cancelled"):
        # 先 join 截帧线程再收窗口：0.9.2 的 rmtree 与截帧线程赛跑就是这么来的
        t = self._cap_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        try:
            if not ok:
                self.state = "cancelled"
                self._flow_timer().finish(False, reason or "cancelled")
                self._teardown()
                return
            canvas = self.engine.result() if self.engine is not None else None
            if canvas is None or (self.engine is not None and self.engine.n_used < 2):
                _notify("没接到内容 —— 要在框住的区域里滚动，至少滚过一屏")
                self.state = "empty"
                self._flow_timer().finish(False, "empty")
                self._teardown()
                return
            from PIL import Image as _PImage
            os.makedirs(SHOT_DIR, exist_ok=True)
            out = os.path.join(SHOT_DIR, "longshot_%d.png" % int(time.time() * 1000))
            _PImage.fromarray(canvas).save(out)
            st = self.engine.stats()
            st["wall"] = round(time.monotonic() - self._t_start, 2)
            self._pending = (out, st["segments"], int(canvas.shape[1]), int(canvas.shape[0]), st)
            print("[shotbox] scroll done:", st, flush=True)
            # 完成即到手：与普通截图一样直接进截后卡片，不再弹确认窗
            self.state = "saving"
            mainthread.on_main(self._close_windows)
            self._do_save()
        except Exception as e:
            print("[shotbox] scroll finalize failed:", e, flush=True)
            # 与「没接到内容」那条分支一致：拼好的长图在这里丢了，用户必须知道，
            # 否则表现为「点了完成什么都没发生」。
            _notify("长截图保存失败，请重试")
            self.state = "error"
            self._flow_timer().finish(False, "internal")
            self._teardown()

    # ---------- S3 完成 ----------
    @objc.python_method
    def _do_save(self):
        """与普通截图（capture_shutter）完全一致的截后流程 —— 一致性就是顺手。"""
        try:
            path, n_seg, iw, ih, st = self._pending
            try:
                actions.copy_image(path)
            except Exception:
                pass
            from . import overlay
            try:
                # 截后卡片：缩略图显示长图顶部 +「长图 · N 屏」；入库后同一张卡片变「已存 · 可搜索」
                overlay.present_capture(path, screens=(st or {}).get("screens"))
            except Exception:
                pass
            # 长图已落盘、卡片已出 = 对用户来说已经「到手」：先散场（释放「进行中」的位、
            # /api/scroll/status 立即给出结果路径），入库（长图 OCR 冷启动可达十几秒）在本线程继续。
            # 否则入库期间再按一次长截图会被拒「已经有一次在进行中」。
            self.saved_path = path
            self.state = "saved"
            self._ingest = "pending"
            self._teardown()
            rec = None
            try:
                rec = pipeline.ingest(path, captured_epoch=time.time(), route="scroll",
                                      source_app=None, window_title=None,
                                      context_source="scroll", url_host=None)
            except Exception as e:
                print("[shotbox] scroll ingest failed:", e, flush=True)
                self._ingest = "failed"
                self._flow_timer().finish(False, "internal")
            try:
                overlay.capture_ingested(path, rec)   # rec=None：没入库（重复 / 空白 / 失败）
            except Exception:
                pass
            self._ingest = "done" if rec else ("failed" if self._ingest == "failed" else "skipped")
            _mark_ingest(path, self._ingest)
            if rec:
                # 与 capture_shutter 一致：入库成功才算「用了一次快门」，
                # 否则遥测里的 shutter_used 会比真实入库数虚高。
                try:
                    telemetry.track("shutter_used", extra="scroll")
                except Exception:
                    pass
            self.saved_path = path
            self.state = "saved"
            # ingest 异常时上面已经 finish(False)；正常路径（含 rec 为 None 但未抛异常，
            # 例如去重/纯色丢弃）在这里才算流程本身走完，finish() 只有第一次生效。
            self._flow_timer().finish(True)
            if rec and self.on_done:
                try:
                    self.on_done(rec)
                except Exception:
                    pass
        except Exception as e:
            print("[shotbox] scroll save failed:", e, flush=True)
            self.state = "error"
            self._flow_timer().finish(False, "internal")
        finally:
            self._teardown()

    # ---------- 拆窗 ----------
    @objc.python_method
    def _close_windows(self):
        def _c():
            for a in ("overlay", "toolbar", "outline", "preview", "accessPanel"):
                try:
                    w = getattr(self, a, None)
                    if w is not None:
                        w.orderOut_(None)
                except Exception:
                    pass
            self.overlay = self.selview = self.selBar = None
            self.toolbar = self.outline = self.preview = self.accessPanel = None
            self.previewIV = self.statusLab = self.countLab = self.autoBtn = None
            self.accessBody = self.accessGrantBtn = None
        mainthread.on_main(_c)

    @objc.python_method
    def _teardown(self):
        """关窗 + 摘监听器 —— 整体一个主线程闭包。

        铁律（mainthread.py）：任何 AppKit 调用只能在主线程。`_teardown` 的两个正常入口
        （`_finalize` 的 shotbox-scroll-fin 线程、`_do_save` 的 shotbox-scroll-save 线程）
        都在后台线程，原来的 `NSEvent.removeMonitor_` 循环是**裸的后台 AppKit 调用**，
        正是 v0.2 那类随机闪退的形状。关窗与摘监听器放同一个闭包，顺序也才有保证。"""
        self.stop.set()
        self._stop_access_poll()

        def _shut():
            # on_main 在主线程内是直接执行，这两个内部再调 on_main 也不会二次派发。
            self._close_windows()
            for attr in ("_monitor", "_key_monitor", "_key_local"):
                try:
                    m = getattr(self, attr, None)
                    if m is not None:
                        NSEvent.removeMonitor_(m)
                except Exception:
                    pass
                setattr(self, attr, None)
        mainthread.on_main(_shut)
        self._retire()

    @objc.python_method
    def _retire(self):
        _clear_active(self)
        try:
            with _ACTIVE_LOCK:
                if self in _LIVE:
                    _LIVE.remove(self)
        except Exception:
            pass

    # ---------- 状态查询（/api/scroll/status）----------
    @objc.python_method
    def snapshot(self):
        d = {"state": self.state, "auto": self.want_auto}
        if self.engine is not None:
            d.update(self.engine.stats())
        if self.saved_path:
            d["saved_path"] = self.saved_path
        if getattr(self, "_ingest", None):
            d["ingest"] = self._ingest
        if self._pending:
            d["result_path"] = self._pending[0]
        return d


# ============ 模块级入口 ============
def _set_active(s):
    global _ACTIVE, _LAST
    with _ACTIVE_LOCK:
        _ACTIVE = s
        _LAST = {"state": "idle"}     # 新会话开始：上一轮的快照作废，别让调用方读到隔夜数据


def _clear_active(s):
    global _ACTIVE, _LAST
    snap = None
    try:
        snap = s.snapshot()
    except Exception:
        snap = None
    with _ACTIVE_LOCK:
        if _ACTIVE is s:
            _ACTIVE = None
            if snap:
                _LAST = snap


def _mark_ingest(path, state):
    """入库在散场之后才结束：把结果回写进收尾快照，自动化据此知道 OCR 跑完了。"""
    global _LAST
    with _ACTIVE_LOCK:
        if _LAST.get("saved_path") == path:
            _LAST = dict(_LAST, ingest=state)


def _active():
    with _ACTIVE_LOCK:
        return _ACTIVE


def start(on_done=None, rect=None, auto=None, confirm=True):
    """开始一次滚动长截图。

    rect：给定 (x, y, w, h)（屏幕 point、左上原点，与 screencapture -R 同一套）
          就跳过框选直接开截 —— 端到端自动化与 AI 插件「截这个区域的长图」的入口。
    auto：None 取 config.scroll_autoscroll；confirm 已忽略（确认窗 2026-10-14 删除，
          完成即进截后卡片；参数保留兼容 web.py / e2e）。
    """
    global _LAST
    with _ACTIVE_LOCK:
        if _ACTIVE is None:
            # 同步作废上一轮快照：真正建会话要等主线程，这段空窗里 /api/scroll/status
            # 不能还把上一张长图当成「这一次」的结果交给调用方（e2e 实测踩到）。
            _LAST = {"state": "starting"}
    t0 = time.perf_counter()

    def _gate():
        """开截前闸（卡 G）：屏幕录制活探针明确 False → 不开截，直接弹屏幕录制引导窗。
        进程内 preflight 撤销后仍是 True，只靠它会截出一张只有桌面的空长图。
        探针平时约 100 ms、整机忙时几秒：本进程确认过已授权就先开截，探针后到且说已撤销
        再收掉会话。探针不可用（None）照常开截。"""
        global _LAST
        capture_shutter.boost_thread()
        early = capture_shutter._PREFLIGHT["granted"]
        if early:
            mainthread.on_main(_do)
        ok = screen_live()
        if ok is False:
            print("[shotbox] scroll capture blocked: screen recording revoked (live probe)",
                  flush=True)
            telemetry.track_permission("screen_recording", "denied")
            if not early:             # 已开截的由会话自己收尾时记
                telemetry.track_flow("capture", False, "permission")
            with _ACTIVE_LOCK:
                if _ACTIVE is None:
                    _LAST = {"state": "cancelled", "reason": "permission"}

            def _guide_or_hint():
                s = _active() if early else None
                if s is not None:
                    s.finish(False, "permission")
                if open_screen_guide(rect=rect, auto=auto, on_done=on_done) is None:
                    _notify("需要在「%s」里允许 Shotbox（已打开设置），开启后再截一次" % permissions.screen_pane_name())
            mainthread.on_main(_guide_or_hint)
            return
        if not early:
            mainthread.on_main(_do)

    def _do():
        try:
            if _active() is not None:
                _notify("已经有一次滚动截图在进行中")
                return
            s = _ScrollSession.alloc().init()
            s.setup(on_done=on_done, auto=auto, confirm=confirm)
            if rect:
                s.begin_capture(cg_to_ns(tuple(float(v) for v in rect)))
            else:
                s.begin_selection()
            print("[shotbox] scroll %s ready %.0f ms" % (
                "capture" if rect else "selection", (time.perf_counter() - t0) * 1000), flush=True)
        except Exception as e:
            print("[shotbox] scroll start failed:", e, flush=True)
            _notify("滚动截图启动失败")
            # 会话对象可能还没造出来（或造出来了但没来得及产生任何终态事件），
            # 直接发一条模块级的，不依赖某个 session 实例。
            telemetry.track_flow("capture", False, "internal")
    threading.Thread(target=_gate, name="shotbox-scroll-gate", daemon=True).start()


def finish_active():
    s = _active()
    if s is None:
        return False
    mainthread.on_main(lambda: s.finish(True))
    return True


def cancel_active():
    s = _active()
    if s is None:
        return False
    mainthread.on_main(lambda: s.finish(False))
    return True


def active_status():
    """当前会话快照；会话已散场则给最后一次的收尾快照（含结果路径），供自动化取结果。"""
    s = _active()
    if s is not None:
        return s.snapshot()
    with _ACTIVE_LOCK:
        return dict(_LAST)
