"""自研框选引擎（2026-10-04，对标 CleanShot X；方案见
docs/research/2026-10-04-截图体验对标CleanShotX全面方案.md 第二节 A、E）。

按热键的那一瞬间把每块屏的原生像素冻住（CGDisplayCreateImage），覆盖层显示这张静止图：
截到的就是看到的（悬停菜单、tooltip 不会因为出现覆盖层而消失），放大镜直接读这张图，
松手直接从冻结图裁剪，零等待。

  · 每块屏一个无边框面板，层级盖过菜单栏和 Dock，跨 Space；选区外压暗 35%；十字光标。
  · 放大镜：光标旁 15×15 像素、每像素 8 pt 的网格（最近邻），中心像素描边，
    下方「x, y · #RRGGBB」；靠边自动翻到另一侧；按 C 复制该 HEX，不结束会话。
  · 悬停高亮窗口，单击（位移 < 4 pt）= 截该窗口（CGWindowListCreateImage 只含该窗口，
    干净无遮挡）；单击空桌面 = 截该屏整屏。
  · 拖拽 = 区域：尺寸标签（pt），Shift 正方形、Option 从中心、按住 Space 平移、
    Esc / 右键取消。松手即截。最小 4×4 pt，否则按单击处理。
  · 模式：region / window（只悬停 + 单击）/ text（同 region，顶部提示）。
    fullscreen 与 previous 不出覆盖层，由 capture_shutter 直接取冻结图。

本模块只负责「冻结 → 交互 → 出一张 CGImage」和「截文字」的识别与提示；截到文件之后的
流程（复制 → 截后卡片 → 入库 → 遥测）在 capture_shutter.finish_capture，两条引擎共用。

铁律：AppKit 只在主线程（mainthread.on_main）；冻结 / 裁剪 / 写盘 / 识别在调用方后台线程；
自持有防 GC；异常都抛回 capture_shutter，冻结 / 建覆盖层阶段的由它回退系统 screencapture -i。
"""
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager

import objc
import Quartz
from AppKit import (
    NSApplication, NSAttributedString, NSBezierPath, NSColor, NSCursor, NSEvent, NSFont,
    NSFontAttributeName, NSForegroundColorAttributeName, NSGraphicsContext, NSMakePoint,
    NSMakeRect, NSMakeSize, NSPanel, NSPasteboard, NSPasteboardTypeString, NSScreen, NSShadow,
    NSTrackingArea, NSView, NSWorkspace, NSBackingStoreBuffered, NSZeroRect,
)
from Foundation import NSObject, NSURL

from . import config, mainthread

# ============ 常量 ============
_BORDERLESS = 0
_NONACTIVATING = 1 << 7
# canJoinAllSpaces | stationary | ignoresCycle | fullScreenAuxiliary：任何 Space、全屏 App 上都能出现
_COLLECTION = (1 << 0) | (1 << 4) | (1 << 6) | (1 << 8)
# 比 NSScreenSaverWindowLevel（1000）高一级：菜单、通知、Dock 都在它之下；Zapthen 遮罩、Claude 桌面版
# 也用 1000，同层时后出现的会盖过覆盖层，所以不能取等。
_OVERLAY_LEVEL = 1001
_TOAST_LEVEL = 101             # NSPopUpMenuWindowLevel：截文字提示浮在普通窗口与菜单栏之上

_DIM_ALPHA = 0.35
_CLICK_SLOP = 4.0              # 位移小于它 = 单击
_MIN_SEL = 4.0                 # 选区最小边长（pt），更小按单击处理

_LOUPE_CELLS = 15              # 放大镜网格边长（像素数，奇数 → 有唯一中心像素）
_LOUPE_CELL = 8.0              # 每像素放大成 8 pt
_LOUPE_SIZE = _LOUPE_CELLS * _LOUPE_CELL
_LOUPE_GAP = 6.0               # 放大镜与信息条间距
_LOUPE_INFO_H = 24.0
_LOUPE_OFFSET = 22.0           # 放大镜离光标的距离

_ACCENT = (0.039, 0.518, 1.0)  # 系统蓝 #0A84FF
_PNG_FILTER_NONE = 0x08        # IMAGEIO_PNG_FILTER_NONE
_HOVER_RADIUS = 10.0           # 悬停高亮圆角（macOS 窗口有圆角，直角框会在四角漏出去）

_SHIFT = 1 << 17
_OPTION = 1 << 19
_KC_ESC, _KC_SPACE, _KC_C = 53, 49, 8

HINTS = {"text": "框选要识别的文字", "window": "单击要截的窗口"}
MODES = ("region", "window", "fullscreen", "text", "previous")

_LIVE = []                     # 自持有：会话 / 提示浮窗
_BUSY = threading.Lock()       # 同一时刻只开一个覆盖层
LATENCIES = []                 # 本进程每次「请求 → 覆盖层可见」耗时（ms），供实测统计


def _log(msg):
    print("[shotbox] " + msg, flush=True)


@contextmanager
def exclusive():
    """非阻塞抢「同一时刻只截一张」的槽（与覆盖层共用 _BUSY）。yield 是否抢到：
    覆盖层开着时按全屏 / 截上次区域，抢不到就忽略，绝不把覆盖层截进去。"""
    got = _BUSY.acquire(blocking=False)
    try:
        yield got
    finally:
        if got:
            _BUSY.release()


def _later(delay, fn):
    """daemon 定时器：到点把 fn 派到主线程。非 daemon 的 threading.Timer 会拖住进程退出。"""
    t = threading.Timer(delay, lambda: mainthread.on_main(fn))
    t.daemon = True
    t.start()
    return t


# ============ 开发 / 端到端专用开关（正式包永不设 SHOTBOX_UNATTENDED_CAPTURE）============
def unattended():
    return (os.environ.get("SHOTBOX_UNATTENDED_CAPTURE") or "").strip() == "1"


def _dev_env(name):
    return (os.environ.get(name) or "").strip() if unattended() else ""


def normalize_mode(mode):
    m = str(mode or "").strip().lower()
    return m if m in MODES else "region"


# ============ 纯几何（无 AppKit，可单测）============
# 约定：view 坐标 = 覆盖层视图坐标，左下原点、单位 pt；bounds = (x, y, w, h)。
def clamp_point(p, bounds):
    bx, by, bw, bh = bounds
    return (min(max(float(p[0]), bx), bx + bw), min(max(float(p[1]), by), by + bh))


def selection_rect(anchor, cur, bounds, shift=False, option=False):
    """按下点 anchor + 当前点 cur → 选区 (x, y, w, h)，全程夹在 bounds 内。

    Shift：正方形（边长取两向位移的大者，再按到屏边的余量收）；
    Option：anchor 是中心；两者可叠加（以 anchor 为中心的正方形）。"""
    bx, by, bw, bh = bounds
    ax, ay = clamp_point(anchor, bounds)
    cx, cy = clamp_point(cur, bounds)
    if option:
        hw, hh = abs(cx - ax), abs(cy - ay)
        if shift:
            hw = hh = max(hw, hh)
        hw = min(hw, ax - bx, bx + bw - ax)
        hh = min(hh, ay - by, by + bh - ay)
        if shift:
            hw = hh = min(hw, hh)
        return (ax - hw, ay - hh, 2 * hw, 2 * hh)
    dx, dy = cx - ax, cy - ay
    if shift:
        sx = 1.0 if dx >= 0 else -1.0
        sy = 1.0 if dy >= 0 else -1.0
        side = max(abs(dx), abs(dy))
        avail_x = (bx + bw - ax) if sx > 0 else (ax - bx)
        avail_y = (by + bh - ay) if sy > 0 else (ay - by)
        side = min(side, avail_x, avail_y)
        dx, dy = sx * side, sy * side
    x0, x1 = sorted((ax, ax + dx))
    y0, y1 = sorted((ay, ay + dy))
    return (x0, y0, x1 - x0, y1 - y0)


def translate_clamped(rect, dx, dy, bounds):
    """Space 平移：整个选区挪 (dx, dy)，碰到屏边就停在屏边（尺寸不变）。"""
    x, y, w, h = rect
    bx, by, bw, bh = bounds
    nx = min(max(x + dx, bx), bx + bw - w)
    ny = min(max(y + dy, by), by + bh - h)
    return (nx, ny, w, h)


def anchor_after_move(rect, sign_x, sign_y, option=False):
    """Space 松开后，按平移后的选区反推新的按下点，让接下来的拖拽从这里继续。"""
    x, y, w, h = rect
    if option:
        return (x + w / 2.0, y + h / 2.0)
    return (x if sign_x >= 0 else x + w, y if sign_y >= 0 else y + h)


def is_click(down, up, slop=_CLICK_SLOP):
    return abs(up[0] - down[0]) < slop and abs(up[1] - down[1]) < slop


def big_enough(rect, min_side=_MIN_SEL):
    return rect[2] >= min_side and rect[3] >= min_side


def ns_to_cg(rect, main_h):
    """(x, y, w, h) AppKit 全局（左下原点）→ CG 全局（主屏左上原点）。互逆。"""
    x, y, w, h = [float(v) for v in rect]
    return (x, float(main_h) - (y + h), w, h)


def cg_to_ns(rect, main_h):
    x, y, w, h = [float(v) for v in rect]
    return (x, float(main_h) - (y + h), w, h)


def _rnd(v):
    return int(math.floor(v + 0.5))


def view_rect_to_px(rect, view_h, sx, sy, img_w, img_h):
    """view 坐标选区（pt，左下原点）→ 冻结图像素矩形（左上原点），四边各自四舍五入后夹图内。

    四边独立取整（而不是 x、w 分别取整）：相邻两次框选的公共边永远落在同一像素列上。"""
    x, y, w, h = [float(v) for v in rect]
    top = float(view_h) - (y + h)
    x0 = min(max(_rnd(x * sx), 0), img_w)
    x1 = min(max(_rnd((x + w) * sx), 0), img_w)
    y0 = min(max(_rnd(top * sy), 0), img_h)
    y1 = min(max(_rnd((top + h) * sy), 0), img_h)
    return (x0, y0, max(0, x1 - x0), max(0, y1 - y0))


def point_to_px(p, view_h, sx, sy, img_w, img_h):
    """view 坐标点 → 光标所在像素（左上原点，夹在图内）。"""
    px = int(math.floor(float(p[0]) * sx))
    py = int(math.floor((float(view_h) - float(p[1])) * sy))
    return (min(max(px, 0), img_w - 1), min(max(py, 0), img_h - 1))


def loupe_block_origin(cursor, block_w, block_h, bounds, offset=_LOUPE_OFFSET):
    """放大镜块（放大镜 + 信息条）左下角：默认在光标右下，碰右边翻到左边、碰底翻到上面。"""
    bx, by, bw, bh = bounds
    cx, cy = cursor
    x = cx + offset
    if x + block_w > bx + bw:
        x = cx - offset - block_w
    y = cy - offset - block_h
    if y < by:
        y = cy + offset
    x = min(max(x, bx), bx + bw - block_w)
    y = min(max(y, by), by + bh - block_h)
    return (x, y)


def size_label_origin(sel, lw, lh, bounds, gap=6.0):
    """尺寸标签左下角：贴选区下沿居中；下面放不下放上沿；都放不下压进选区底部。"""
    bx, by, bw, bh = bounds
    x, y, w, h = sel
    lx = x + (w - lw) / 2.0
    lx = min(max(lx, bx + 4), bx + bw - lw - 4)
    ly = y - gap - lh
    if ly < by + 4:
        ly = y + h + gap
        if ly + lh > by + bh - 4:
            ly = y + gap
    return (lx, ly)


def dpi_for_scale(scale):
    return 72.0 * float(scale)


def hex_color(r, g, b):
    return "#%02X%02X%02X" % (int(r) & 255, int(g) & 255, int(b) & 255)


def text_char_count(text):
    """「已复制 N 字」的 N：不算空白和换行。"""
    return sum(1 for ch in (text or "") if not ch.isspace())


def first_line_preview(text, limit=24):
    for line in (text or "").splitlines():
        s = line.strip()
        if s:
            return s if len(s) <= limit else s[:limit] + "…"
    return ""


def toast_origin(sel_ns, tw, th, vis, gap=10.0):
    """截文字提示框左下角（AppKit 全局）：选区正下方居中；放不下放上方；再不行压进选区底部。"""
    x, y, w, h = sel_ns
    vx, vy, vw, vh = vis
    tx = min(max(x + (w - tw) / 2.0, vx + 8), vx + vw - tw - 8)
    ty = y - gap - th
    if ty < vy + 8:
        ty = y + h + gap
        if ty + th > vy + vh - 8:
            ty = max(vy + 8, y + gap)
    return (tx, ty)


# ============ 屏幕快照（后台线程安全：只用 Quartz）============
class FrozenScreen(object):
    """一块屏的冻结画面。frame 为 AppKit 全局 pt（左下原点）。"""

    def __init__(self, display_id, frame, image, index=0):
        self.display_id = int(display_id)
        self.frame = tuple(float(v) for v in frame)
        self.image = image
        self.index = index
        self.px_w = int(Quartz.CGImageGetWidth(image))
        self.px_h = int(Quartz.CGImageGetHeight(image))
        self.sx = self.px_w / max(1.0, self.frame[2])
        self.sy = self.px_h / max(1.0, self.frame[3])

    @property
    def scale(self):
        return self.sx

    def bounds(self):
        return (0.0, 0.0, self.frame[2], self.frame[3])

    def contains_ns(self, gx, gy):
        x, y, w, h = self.frame
        return x <= gx <= x + w and y <= gy <= y + h


def main_height():
    try:
        return float(Quartz.CGDisplayBounds(Quartz.CGMainDisplayID()).size.height)
    except Exception:
        return 0.0


def cursor_cg():
    """鼠标位置（CG 全局）。CGEvent 查询，任意线程可用。"""
    try:
        p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return (float(p.x), float(p.y))
    except Exception:
        return (0.0, 0.0)


class DisplayUnavailable(RuntimeError):
    """显示器休眠 / 没有可截取的屏：不回退系统 screencapture -i（它会一直等人点）。"""


def _displays():
    """[(display_id, CG 全局 bounds)]，主屏在前。优先活动列表；活动列表为空（如内建屏休眠）
    时退到在线列表——开发用合成图时照常可用，真实冻结则由 freeze_screens 判休眠。"""
    err, ids, n = Quartz.CGGetActiveDisplayList(16, None, None)
    ids = list(ids or [])[: int(n or 0)]
    if not ids:
        err, ids, n = Quartz.CGGetOnlineDisplayList(16, None, None)
        ids = list(ids or [])[: int(n or 0)]
    main = Quartz.CGMainDisplayID()
    ids.sort(key=lambda d: 0 if d == main else 1)
    out = []
    for d in ids:
        b = Quartz.CGDisplayBounds(d)
        out.append((int(d), (float(b.origin.x), float(b.origin.y),
                             float(b.size.width), float(b.size.height))))
    return out


def _display_px(did, b):
    """显示器像素尺寸（不截图）：显示模式的像素宽高；取不到按 2x 估。"""
    try:
        m = Quartz.CGDisplayCopyDisplayMode(did)
        return int(Quartz.CGDisplayModeGetPixelWidth(m)), int(Quartz.CGDisplayModeGetPixelHeight(m))
    except Exception:
        return int(b[2] * 2), int(b[3] * 2)


_FIXTURE = {}


def _fixture_image(px_w, px_h):
    """开发专用：SHOTBOX_CAPTURE_FIXTURE=<png> 时用合成桌面图替代真实冻结画面
    （出界面图不含 作者 的真实屏幕）。尺寸不符就缩放到该屏像素尺寸。"""
    path = _dev_env("SHOTBOX_CAPTURE_FIXTURE")
    if not path or not os.path.exists(path):
        return None
    key = (path, px_w, px_h)
    if key in _FIXTURE:
        return _FIXTURE[key]
    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
    img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None) if src else None
    if img is None:
        return None
    if Quartz.CGImageGetWidth(img) != px_w or Quartz.CGImageGetHeight(img) != px_h:
        cs = Quartz.CGImageGetColorSpace(img) or Quartz.CGColorSpaceCreateWithName(
            Quartz.kCGColorSpaceSRGB)
        ctx = Quartz.CGBitmapContextCreate(None, px_w, px_h, 8, 0, cs,
                                           Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationHigh)
        Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, px_w, px_h), img)
        img = Quartz.CGBitmapContextCreateImage(ctx)
    _FIXTURE[key] = img
    return img


def freeze_screens(only_cg_point=None):
    """冻住所有屏（或只冻 CG 全局点所在那块）。返回 [FrozenScreen]，主屏在前。"""
    mh = main_height()
    fixture = bool(_dev_env("SHOTBOX_CAPTURE_FIXTURE"))
    out = []
    for i, (did, b) in enumerate(_displays()):
        if only_cg_point is not None:
            px, py = only_cg_point
            if not (b[0] <= px < b[0] + b[2] and b[1] <= py < b[1] + b[3]):
                continue
        img = None
        if fixture:
            img = _fixture_image(*_display_px(did, b))
        if img is None:
            img = Quartz.CGDisplayCreateImage(did)
        if img is None:
            if Quartz.CGDisplayIsAsleep(did):
                raise DisplayUnavailable("显示器 %d 休眠中" % did)
            raise RuntimeError("CGDisplayCreateImage(%d) 返回空" % did)
        out.append(FrozenScreen(did, cg_to_ns(b, mh), img, index=i))
    if not out and only_cg_point is not None:
        return freeze_screens(None)[:1]
    if not out:
        raise DisplayUnavailable("没有可用的显示器")
    return out


_HOVER_LAYERS = set(range(0, 20)) | {101}   # 普通 / 浮动 / 模态面板 + 弹出菜单


def snapshot_windows():
    """在屏窗口快照（front → back）：[(window_id, cg_rect, layer)]，排除本进程。零权限。"""
    out = []
    try:
        me = os.getpid()
        info = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []
        for w in info:
            try:
                layer = int(w.get("kCGWindowLayer", 0))
                if layer not in _HOVER_LAYERS:
                    continue
                if int(w.get("kCGWindowOwnerPID", -1)) == me:
                    continue
                if float(w.get("kCGWindowAlpha", 1.0)) <= 0.01:
                    continue
                b = w.get("kCGWindowBounds") or {}
                r = (float(b.get("X", 0)), float(b.get("Y", 0)),
                     float(b.get("Width", 0)), float(b.get("Height", 0)))
                if r[2] < 24 or r[3] < 24:
                    continue
                out.append((int(w.get("kCGWindowNumber", 0)), r, layer))
            except Exception:
                continue
    except Exception as e:
        _log("window snapshot failed: %s" % e)
    return out


def window_at(windows, cg_point):
    """最前一个包含该点的窗口 → (wid, cg_rect)；没有返回 None。"""
    px, py = cg_point
    for wid, (x, y, w, h), _layer in windows:
        if x <= px <= x + w and y <= py <= y + h:
            return wid, (x, y, w, h)
    return None


# ============ 出图 ============
def crop(screen, view_rect):
    """从冻结图裁出 view 坐标选区 → (CGImage, 实际 px 矩形)。"""
    px = view_rect_to_px(view_rect, screen.frame[3], screen.sx, screen.sy,
                         screen.px_w, screen.px_h)
    if px[2] < 1 or px[3] < 1:
        raise ValueError("选区为空")
    img = Quartz.CGImageCreateWithImageInRect(screen.image, Quartz.CGRectMake(*px))
    if img is None:
        raise RuntimeError("裁剪失败")
    return img, px


def window_image(wid, shadow=False):
    opts = Quartz.kCGWindowImageBestResolution
    if not shadow:
        opts |= Quartz.kCGWindowImageBoundsIgnoreFraming
    return Quartz.CGWindowListCreateImage(Quartz.CGRectNull,
                                          Quartz.kCGWindowListOptionIncludingWindow,
                                          int(wid), opts)


def write_png(image, path, scale):
    """CGImageDestination 写 PNG：DPI = 72×scale（与系统截图一致），保留色彩空间（ICC）。
    先写同目录临时文件再原子改名：别人永远看不到半张图。"""
    tmp = path + ".part"
    dest = Quartz.CGImageDestinationCreateWithURL(NSURL.fileURLWithPath_(tmp), "public.png", 1,
                                                  None)
    if dest is None:
        raise RuntimeError("CGImageDestinationCreateWithURL 失败")
    dpi = dpi_for_scale(scale)
    Quartz.CGImageDestinationAddImage(dest, image, {
        Quartz.kCGImagePropertyDPIWidth: dpi,
        Quartz.kCGImagePropertyDPIHeight: dpi,
        # 不做 PNG 行滤波：界面类截图实测编码快 3.5 倍、文件反而更小（1640×1120：10 ms / 117 KB
        # 对默认自适应 35 ms / 135 KB）；整屏渐变壁纸 60 ms 对 180 ms，体积 +12%。
        Quartz.kCGImagePropertyPNGDictionary: {
            Quartz.kCGImagePropertyPNGCompressionFilter: _PNG_FILTER_NONE},
    })
    if not Quartz.CGImageDestinationFinalize(dest):
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError("PNG 写入失败")
    os.replace(tmp, path)
    return path


def image_is_uniform(image, n=16):
    """整张图缩到 n×n 灰度后是否全同色：整屏纯色 = 没拿到画面（权限句柄失效）。"""
    try:
        buf = bytearray(n * n)
        ctx = Quartz.CGBitmapContextCreate(buf, n, n, 8, n, Quartz.CGColorSpaceCreateDeviceGray(),
                                           Quartz.kCGImageAlphaNone)
        Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationLow)
        Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, n, n), image)
        return min(buf) == max(buf)
    except Exception:
        return False


def sample_pixels(screen, px, py, n=_LOUPE_CELLS):
    """以 (px, py) 为中心取 n×n 像素（sRGB）。返回 (CGImage, (r, g, b))。屏外格子为深灰。"""
    half = n // 2
    buf = bytearray(n * n * 4)
    cs = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    ctx = Quartz.CGBitmapContextCreate(buf, n, n, 8, n * 4, cs,
                                       Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(ctx, 0.16, 0.16, 0.17, 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, n, n))
    x0, y0 = px - half, py - half
    cx0, cy0 = max(0, x0), max(0, y0)
    cx1, cy1 = min(screen.px_w, x0 + n), min(screen.px_h, y0 + n)
    if cx1 > cx0 and cy1 > cy0:
        part = Quartz.CGImageCreateWithImageInRect(
            screen.image, Quartz.CGRectMake(cx0, cy0, cx1 - cx0, cy1 - cy0))
        if part is not None:
            ox, oy = cx0 - x0, cy0 - y0           # 在 n×n 网格里的偏移（左上原点）
            w, h = cx1 - cx0, cy1 - cy0
            Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationNone)
            Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(ox, n - oy - h, w, h), part)
    off = (half * n + half) * 4
    rgb = (buf[off], buf[off + 1], buf[off + 2])
    return Quartz.CGBitmapContextCreateImage(ctx), rgb


# ============ 剪贴板（端到端时改写到具名剪贴板，绝不动 作者 的系统剪贴板）============
def _test_pasteboard():
    name = _dev_env("SHOTBOX_E2E_PASTEBOARD")
    return NSPasteboard.pasteboardWithName_(name) if name else None


def copy_text(text):
    pb = _test_pasteboard()
    if pb is None:
        from . import actions
        return actions.copy_text(text)

    def _do():
        pb.clearContents()
        pb.setString_forType_(text or "", NSPasteboardTypeString)
    mainthread.on_main(_do)
    return True


def copy_image(path):
    from . import actions
    pb = _test_pasteboard()
    if pb is None:
        return actions.copy_image(path)
    if not (path and os.path.exists(path)):
        return False
    mainthread.on_main(lambda: actions._do_copy_image(path, pb=pb))
    return True


# ============ 绘制小工具 ============
def _rgba(t, a=1.0):
    return NSColor.colorWithSRGBRed_green_blue_alpha_(t[0], t[1], t[2], a)


def _white(a):
    return NSColor.colorWithCalibratedWhite_alpha_(1.0, a)


def _black(a):
    return NSColor.colorWithCalibratedWhite_alpha_(0.0, a)


def _font(size, weight=0.0, mono=False):
    try:
        if mono:
            return NSFont.monospacedDigitSystemFontOfSize_weight_(size, weight)
        return NSFont.systemFontOfSize_weight_(size, weight)
    except Exception:
        return NSFont.systemFontOfSize_(size)


def _astr(s, size, color, weight=0.0, mono=False):
    return NSAttributedString.alloc().initWithString_attributes_(
        s, {NSForegroundColorAttributeName: color,
            NSFontAttributeName: _font(size, weight, mono)})


def _rr(x, y, w, h, r):
    return NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, w, h), r, r)


def _with_shadow(blur, dy, alpha, fn):
    NSGraphicsContext.saveGraphicsState()
    try:
        sh = NSShadow.alloc().init()
        sh.setShadowBlurRadius_(blur)
        sh.setShadowOffset_(NSMakeSize(0, dy))
        sh.setShadowColor_(_black(alpha))
        sh.set()
        fn()
    finally:
        NSGraphicsContext.restoreGraphicsState()


def _pill(x, y, w, h, alpha=0.78):
    """深色半透明药丸底板 + 发丝级亮边。"""
    path = _rr(x, y, w, h, min(h / 2.0, 7.0))
    _with_shadow(8.0, -2.0, 0.28, lambda: (_black(alpha).set(), path.fill()))
    _white(0.14).set()
    edge = _rr(x + 0.25, y + 0.25, w - 0.5, h - 0.5, min(h / 2.0, 7.0))
    edge.setLineWidth_(0.5)
    edge.stroke()


def _union(rects):
    rs = [r for r in rects if r is not None and r[2] > 0 and r[3] > 0]
    if not rs:
        return None
    x0 = min(r[0] for r in rs)
    y0 = min(r[1] for r in rs)
    x1 = max(r[0] + r[2] for r in rs)
    y1 = max(r[1] + r[3] for r in rs)
    return (x0, y0, x1 - x0, y1 - y0)


def _inflate(r, d):
    if r is None:
        return None
    return (r[0] - d, r[1] - d, r[2] + 2 * d, r[3] + 2 * d)


# ============ 覆盖层视图 ============
class ShotboxAreaPanel(NSPanel):
    """无边框 + 不激活面板：不抢前台 App 的激活态也能成为 key window 收键盘。"""

    def canBecomeKeyWindow(self):
        return True

    def canBecomeMainWindow(self):
        return False


class ShotboxAreaFrozenView(NSView):
    """底图：冻结画面。上屏走 layer.contents（零拷贝、零重绘）；离屏缓存渲染走 drawRect_。"""

    def initWithFrame_(self, frame):
        self = objc.super(ShotboxAreaFrozenView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._img = None
        return self

    @objc.python_method
    def set_image(self, img, scale):
        self._img = img
        self.setWantsLayer_(True)
        try:
            ly = self.layer()
            ly.setContentsGravity_("resize")
            ly.setContentsScale_(float(scale))
            ly.setContents_(img)
        except Exception as e:
            _log("frozen layer setup failed: %s" % e)

    def wantsUpdateLayer(self):
        return True

    def updateLayer(self):
        try:
            if self._img is not None:
                self.layer().setContents_(self._img)
        except Exception:
            pass

    def isOpaque(self):
        return True

    def drawRect_(self, rect):
        if self._img is None:
            return
        ctx = NSGraphicsContext.currentContext().CGContext()
        b = self.bounds()
        Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, b.size.width, b.size.height),
                                  self._img)


class ShotboxAreaView(NSView):
    """交互层：压暗 / 悬停高亮 / 拖拽选区 / 尺寸标签 / 放大镜 / 提示条。"""

    def initWithFrame_(self, frame):
        self = objc.super(ShotboxAreaView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.session = None
        self.screen = None
        self._anchor = None        # 按下点（view 坐标）
        self._cur = None
        self._down = None
        self._dragging = False
        self._moved = False
        self._sel = None           # 当前选区 (x, y, w, h)
        self._hover = None         # 悬停窗口 (view rect)
        self._mouse = None         # 光标（view 坐标），None = 不在本屏
        self._shift = False
        self._option = False
        self._space = None         # Space 平移起点：(选区, 鼠标点, sign_x, sign_y)
        self._loupe = None         # 放大镜绘制参数
        self._copied_until = 0.0
        self._copied_hex = None
        self._drawn = False
        self._dim_layer = None     # 上屏时压暗层走 CAShapeLayer（合成器挖洞），不在 drawRect 里填
        self._hover_layer = None
        self._dim_key = None
        return self

    def isFlipped(self):
        return False

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, ev):
        return True

    @objc.python_method
    def _dim_hole(self):
        """压暗层上要挖的洞：("rect", 选区) / ("round", 悬停窗口) / None。与 _draw 的判定同源。"""
        sel = self._sel if (self._sel is not None and self._moved) else None
        if sel is not None and (sel[2] <= 0 or sel[3] <= 0):
            sel = None
        if sel is not None:
            return ("rect", tuple(sel))
        if self._hover is not None:
            return ("round", tuple(self._hover))
        return None

    @objc.python_method
    def _sync_dim(self):
        """把压暗层的洞同步到当前状态。拖选时每次鼠标事件只改一条路径，整屏压暗由合成器画，
        不再让 drawRect 每帧用 CPU 重填选区那么大一片（Retina 上大选区一帧 6～11 ms）。"""
        ly = self._dim_layer
        if ly is None:
            return
        hole = self._dim_hole()
        if hole == self._dim_key:
            return
        self._dim_key = hole
        b = self.bounds()
        path = Quartz.CGPathCreateMutable()
        Quartz.CGPathAddRect(path, None, Quartz.CGRectMake(0, 0, b.size.width, b.size.height))
        if hole is not None:
            x, y, w, h = hole[1]
            r = Quartz.CGRectMake(x, y, w, h)
            if hole[0] == "round" and w > 2 * _HOVER_RADIUS and h > 2 * _HOVER_RADIUS:
                Quartz.CGPathAddRoundedRect(path, None, r, _HOVER_RADIUS, _HOVER_RADIUS)
            else:
                Quartz.CGPathAddRect(path, None, r)
        hl = getattr(self, "_hover_layer", None)
        hp = None
        if hl is not None and hole is not None and hole[0] == "round":
            x, y, w, h = hole[1]
            if w > 2 * _HOVER_RADIUS and h > 2 * _HOVER_RADIUS:
                hp = Quartz.CGPathCreateWithRoundedRect(
                    Quartz.CGRectMake(x + 1, y + 1, w - 2, h - 2), _HOVER_RADIUS - 1,
                    _HOVER_RADIUS - 1, None)
            else:
                hp = Quartz.CGPathCreateWithRect(Quartz.CGRectMake(x + 1, y + 1, max(0.0, w - 2),
                                                                   max(0.0, h - 2)), None)
        Quartz.CATransaction.begin()
        Quartz.CATransaction.setDisableActions_(True)     # 不要 0.25 s 的隐式动画：洞必须跟手
        try:
            ly.setPath_(path)
            if hl is not None:
                hl.setPath_(hp)
                hl.setHidden_(hp is None)
        finally:
            Quartz.CATransaction.commit()

    def isOpaque(self):
        return False

    @objc.python_method
    def install_tracking(self):
        opts = 0x01 | 0x02 | 0x04 | 0x80 | 0x200   # 进出 | 移动 | 光标 | 始终 | 随可见区
        ta = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(NSZeroRect, opts, self,
                                                                         None)
        self.addTrackingArea_(ta)

    def resetCursorRects(self):
        try:
            self.addCursorRect_cursor_(self.bounds(), NSCursor.crosshairCursor())
        except Exception:
            pass

    def cursorUpdate_(self, ev):
        NSCursor.crosshairCursor().set()

    # ---------- 状态 → 需要重画的区域 ----------
    @objc.python_method
    def _chrome_rect(self):
        rs = []
        if self._sel is not None:
            rs.append(_inflate(self._sel, 3))
            rs.append(self._label_rect())
        if self._hover is not None and self._dim_layer is None:
            rs.append(_inflate(self._hover, 4))     # 上屏时悬停高亮是图层，不占重画区
        if self._loupe is not None:
            rs.append(_inflate(self._loupe["block"], 24))   # 含阴影
        return _union(rs)

    @objc.python_method
    def _update(self, fn):
        before = self._chrome_rect()
        fn()
        after = self._chrome_rect()
        self._sync_dim()
        r = _union([before, after])
        if r is not None:
            self.setNeedsDisplayInRect_(NSMakeRect(*_inflate(r, 2)))

    @objc.python_method
    def _point(self, ev):
        p = self.convertPoint_fromView_(ev.locationInWindow(), None)
        return (float(p.x), float(p.y))

    @objc.python_method
    def _mods(self, ev):
        try:
            f = int(ev.modifierFlags())
        except Exception:
            f = 0
        self._shift = bool(f & _SHIFT)
        self._option = bool(f & _OPTION)

    @objc.python_method
    def _recompute_sel(self):
        if self._space is not None:
            base, m0, _sx, _sy = self._space
            self._sel = translate_clamped(base, self._cur[0] - m0[0], self._cur[1] - m0[1],
                                          self.screen.bounds())
            return
        self._sel = selection_rect(self._anchor, self._cur, self.screen.bounds(),
                                   shift=self._shift, option=self._option)

    @objc.python_method
    def _set_mouse(self, p):
        self._mouse = p
        s = self.session
        if s is None or self.screen is None:
            return
        # 悬停窗口：只在没拖的时候
        hv = None
        if not self._dragging and s.mode in ("region", "window", "text"):
            hv = s.hover_rect(self.screen, p)
        self._hover = hv
        self._loupe = s.loupe_for(self, p) if s.loupe_on() else None

    # ---------- 鼠标 ----------
    def mouseEntered_(self, ev):
        try:
            if self.session is not None:
                self.session.view_entered(self)
            NSCursor.crosshairCursor().set()
        except Exception:
            pass

    def mouseExited_(self, ev):
        if self._dragging:
            return
        self._update(lambda: (setattr(self, "_mouse", None), setattr(self, "_hover", None),
                              setattr(self, "_loupe", None)))

    def mouseMoved_(self, ev):
        p = self._point(ev)
        NSCursor.crosshairCursor().set()     # 后台 App 的光标矩形不一定生效，移动时补一次
        self._update(lambda: self._set_mouse(p))

    def mouseDown_(self, ev):
        p = self._point(ev)
        self._mods(ev)
        if self.session is not None:
            self.session.view_entered(self)

        def _f():
            self._down = p
            self._anchor = clamp_point(p, self.screen.bounds())
            self._cur = p
            self._dragging = True
            self._moved = False
            self._sel = None
            self._space = None
            self._set_mouse(p)
        self._update(_f)

    def mouseDragged_(self, ev):
        if not self._dragging:
            return
        p = self._point(ev)
        self._mods(ev)
        mode = self.session.mode if self.session is not None else "region"

        def _f():
            self._cur = p
            if not is_click(self._down, p):
                self._moved = True
            if mode != "window" and self._moved:
                self._hover = None
                self._recompute_sel()
            self._mouse = p
            self._loupe = (self.session.loupe_for(self, clamp_point(p, self.screen.bounds()))
                           if self.session is not None and self.session.loupe_on() else None)
        self._update(_f)

    def mouseUp_(self, ev):
        if not self._dragging:
            return
        p = self._point(ev)
        self._mods(ev)
        self._dragging = False
        s = self.session
        if s is None:
            return
        sel = self._sel if (self._moved and s.mode != "window") else None
        if sel is not None and big_enough(sel):
            s.finish_region(self.screen, sel)
        else:
            s.finish_click(self.screen, clamp_point(p, self.screen.bounds()))

    def rightMouseDown_(self, ev):
        if self.session is not None:
            self.session.cancel()

    # ---------- 键盘 ----------
    def keyDown_(self, ev):
        if self.session is not None:
            self.session.key_down(ev)

    def keyUp_(self, ev):
        if self.session is not None:
            self.session.key_up(ev)

    def flagsChanged_(self, ev):
        if self.session is not None:
            self.session.flags_changed(ev)

    @objc.python_method
    def handle_flags(self, ev):
        self._mods(ev)
        if self._dragging and self._moved and self._space is None:
            self._update(self._recompute_sel)

    @objc.python_method
    def space(self, down):
        if not (self._dragging and self._moved and self._sel is not None):
            return
        if down and self._space is None:
            sx = 1.0 if self._cur[0] >= self._anchor[0] else -1.0
            sy = 1.0 if self._cur[1] >= self._anchor[1] else -1.0
            self._space = (self._sel, self._cur, sx, sy)
        elif not down and self._space is not None:
            _base, _m0, sx, sy = self._space
            self._space = None
            self._anchor = anchor_after_move(self._sel, sx, sy, option=self._option)

    @objc.python_method
    def copy_color(self):
        if self._loupe is None:
            return None
        hx = self._loupe["hex"]
        copy_text(hx)
        self._copied_hex = hx
        self._copied_until = time.monotonic() + 1.2
        self._update(lambda: None)

        def _clear():
            if time.monotonic() >= self._copied_until:
                self._update(lambda: None)
        _later(1.25, _clear)
        return hx

    # ---------- 绘制 ----------
    @objc.python_method
    def _label_text(self):
        return "%d × %d" % (_rnd(self._sel[2]), _rnd(self._sel[3]))

    @objc.python_method
    def _label_rect(self):
        if self._sel is None:
            return None
        s = _astr(self._label_text(), 12, _white(1), 0.23, mono=True)
        sz = s.size()
        lw, lh = sz.width + 16, 22.0
        lx, ly = size_label_origin(self._sel, lw, lh, self.screen.bounds())
        return (lx, ly, lw, lh)

    def drawRect_(self, rect):
        try:
            self._draw()
        except Exception as e:
            _log("area draw failed: %s" % e)
        if not self._drawn:
            self._drawn = True
            if self.session is not None:
                self.session.first_draw(self)

    @objc.python_method
    def _draw(self):
        b = self.bounds()
        sel = self._sel if (self._sel is not None and self._moved) else None
        if sel is not None and (sel[2] <= 0 or sel[3] <= 0):
            sel = None
        # 压暗层：上屏时由 CAShapeLayer 画（_sync_dim）；离屏缓存渲染（出图 / 预热 / 测试）没有
        # 那一层，仍在这里用奇偶填充挖洞，两条路画出来的结果一致
        if self._dim_layer is None:
            dim = NSBezierPath.bezierPathWithRect_(b)
            if sel is not None:
                dim.appendBezierPathWithRect_(NSMakeRect(*sel))
            elif self._hover is not None:
                dim.appendBezierPath_(_rr(*self._hover, _HOVER_RADIUS))
            dim.setWindingRule_(1)              # NSWindingRuleEvenOdd
            _black(_DIM_ALPHA).set()
            dim.fill()
        if sel is not None:
            # 双层发丝边：外圈浅黑托底（亮背景上也看得清），内圈白线
            _black(0.28).set()
            o = NSBezierPath.bezierPathWithRect_(NSMakeRect(sel[0] - 1, sel[1] - 1,
                                                            sel[2] + 2, sel[3] + 2))
            o.setLineWidth_(1.0)
            o.stroke()
            _white(0.95).set()
            i = NSBezierPath.bezierPathWithRect_(NSMakeRect(sel[0] + 0.5, sel[1] + 0.5,
                                                            sel[2] - 1, sel[3] - 1))
            i.setLineWidth_(1.0)
            i.stroke()
            self._draw_size_label()
        elif self._hover is not None and self._dim_layer is None:
            # 悬停窗口：不压暗 + 淡淡一层强调色 + 2 pt 圆角描边（贴合 macOS 窗口圆角）
            # （上屏时同样的高亮由 _hover_layer 画）
            hx, hy, hw, hh = self._hover
            _rgba(_ACCENT, 0.10).set()
            _rr(hx, hy, hw, hh, _HOVER_RADIUS).fill()
            _rgba(_ACCENT, 0.95).set()
            bp = _rr(hx + 1, hy + 1, hw - 2, hh - 2, _HOVER_RADIUS - 1)
            bp.setLineWidth_(2.0)
            bp.stroke()
        if self.session is not None:
            hint = HINTS.get(self.session.mode)
            if hint:
                self._draw_hint(hint)
        if self._loupe is not None:
            self._draw_loupe()

    @objc.python_method
    def _draw_size_label(self):
        lr = self._label_rect()
        if lr is None:
            return
        _pill(*lr, alpha=0.76)
        s = _astr(self._label_text(), 12, _white(0.98), 0.23, mono=True)
        sz = s.size()
        s.drawAtPoint_(NSMakePoint(lr[0] + (lr[2] - sz.width) / 2.0,
                                   lr[1] + (lr[3] - sz.height) / 2.0))

    @objc.python_method
    def _hint_rect(self, text):
        s = _astr(text, 13, _white(1), 0.3)
        sz = s.size()
        w, h = sz.width + 32, 32.0
        b = self.bounds()
        return s, (b.size.width / 2.0 - w / 2.0, b.size.height - 58 - h, w, h)

    @objc.python_method
    def _draw_hint(self, text):
        s, (x, y, w, h) = self._hint_rect(text)
        _pill(x, y, w, h, alpha=0.74)
        sz = s.size()
        s.drawAtPoint_(NSMakePoint(x + (w - sz.width) / 2.0, y + (h - sz.height) / 2.0))

    @objc.python_method
    def _draw_loupe(self):
        lp = self._loupe
        lx, ly = lp["loupe"][0], lp["loupe"][1]
        size = _LOUPE_SIZE
        path = _rr(lx, ly, size, size, 12.0)
        _with_shadow(16.0, -5.0, 0.42, lambda: (_black(1).set(), path.fill()))
        NSGraphicsContext.saveGraphicsState()
        try:
            path.addClip()
            ctx = NSGraphicsContext.currentContext().CGContext()
            Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationNone)
            Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(lx, ly, size, size), lp["image"])
            # 像素网格
            _black(0.14).set()
            grid = NSBezierPath.bezierPath()
            for k in range(1, _LOUPE_CELLS):
                v = k * _LOUPE_CELL
                grid.moveToPoint_(NSMakePoint(lx + v, ly))
                grid.lineToPoint_(NSMakePoint(lx + v, ly + size))
                grid.moveToPoint_(NSMakePoint(lx, ly + v))
                grid.lineToPoint_(NSMakePoint(lx + size, ly + v))
            grid.setLineWidth_(0.5)
            grid.stroke()
        finally:
            NSGraphicsContext.restoreGraphicsState()
        # 中心像素：白框 + 外圈黑描，任何底色都醒目
        c = (_LOUPE_CELLS // 2) * _LOUPE_CELL
        _black(0.55).set()
        ob = NSBezierPath.bezierPathWithRect_(NSMakeRect(lx + c - 1, ly + c - 1,
                                                         _LOUPE_CELL + 2, _LOUPE_CELL + 2))
        ob.setLineWidth_(1.0)
        ob.stroke()
        _white(1.0).set()
        ib = NSBezierPath.bezierPathWithRect_(NSMakeRect(lx + c + 0.5, ly + c + 0.5,
                                                         _LOUPE_CELL - 1, _LOUPE_CELL - 1))
        ib.setLineWidth_(1.0)
        ib.stroke()
        # 外边
        _white(0.85).set()
        edge = _rr(lx + 0.5, ly + 0.5, size - 1, size - 1, 11.5)
        edge.setLineWidth_(1.0)
        edge.stroke()
        # 信息条：色块 + 「x, y · #RRGGBB」；按 C 后短暂变「已复制 #RRGGBB」
        ix, iy, iw, ih = lp["info"]
        _pill(ix, iy, iw, ih, alpha=0.8)
        copied = self._copied_hex is not None and time.monotonic() < self._copied_until
        s = lp["copied_str"] if copied else lp["info_str"]
        sz = s.size()
        sw = 10.0
        tx = ix + (iw - (sw + 7 + sz.width)) / 2.0
        r, g, bb = lp["rgb"]
        NSColor.colorWithSRGBRed_green_blue_alpha_(r / 255.0, g / 255.0, bb / 255.0, 1.0).set()
        sp = _rr(tx, iy + (ih - sw) / 2.0, sw, sw, 2.5)
        sp.fill()
        _white(0.55).set()
        sp.setLineWidth_(0.75)
        sp.stroke()
        s.drawAtPoint_(NSMakePoint(tx + sw + 7, iy + (ih - sz.height) / 2.0))


def _make_dim_layer(content, w, h, scale=2.0):
    """在冻结底图与交互层之间插一个只承载 CAShapeLayer 的视图：整屏 35% 压暗 + 奇偶挖洞。
    建不出来返回 None（交互层退回在 drawRect 里画压暗）。"""
    try:
        host = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        ly = Quartz.CAShapeLayer.layer()
        ly.setFrame_(Quartz.CGRectMake(0, 0, w, h))
        ly.setContentsScale_(float(scale))      # 形状层按 contentsScale 栅格化：不设就是 1x，圆角发虚
        ly.setFillRule_("even-odd")
        ly.setFillColor_(Quartz.CGColorCreateGenericRGB(0.0, 0.0, 0.0, _DIM_ALPHA))
        ly.setStrokeColor_(None)
        ly.setActions_({"path": None, "position": None, "bounds": None, "contents": None})
        host.setLayer_(ly)
        host.setWantsLayer_(True)
        content.addSubview_(host)
        return ly
    except Exception as e:
        _log("dim layer setup failed: %s" % e)
        return None


def _make_hover_layer(parent, w, h, scale=2.0):
    """悬停窗口高亮：10% 强调色铺底 + 2 pt 圆角描边，挂在压暗层上面。"""
    try:
        r, g, b = _ACCENT
        ly = Quartz.CAShapeLayer.layer()
        ly.setFrame_(Quartz.CGRectMake(0, 0, w, h))
        ly.setFillColor_(Quartz.CGColorCreateGenericRGB(r, g, b, 0.10))
        ly.setStrokeColor_(Quartz.CGColorCreateGenericRGB(r, g, b, 0.95))
        ly.setLineWidth_(2.0)
        ly.setContentsScale_(float(scale))
        ly.setHidden_(True)
        ly.setActions_({"path": None, "hidden": None, "position": None, "bounds": None})
        parent.addSublayer_(ly)
        return ly
    except Exception as e:
        _log("hover layer setup failed: %s" % e)
        return None


# ============ 会话 ============
class ShotboxAreaSession(NSObject):

    @objc.python_method
    def setup(self, mode, screens, windows, on_end, t0=None, magnifier=True, show=True,
              layers=None):
        self.mode = mode if mode in ("region", "window", "text") else "region"
        self.screens = screens
        self.windows = windows or []
        self.on_end = on_end
        self.t0 = t0 if t0 is not None else time.perf_counter()
        self.t_frozen = None
        self.magnifier = bool(magnifier)
        self.show_on_screen = bool(show)
        # 压暗层走合成器图层：上屏默认开；离屏渲染默认关（基准脚本可显式开来量新路径的绘制成本）
        self.use_layers = bool(show) if layers is None else bool(layers)
        self.panels = []
        self.views = []
        self.active = None
        self.ended = False
        self.prev_app = None
        self.activated = False
        self.visible_ms = None
        self._mh = main_height()
        self._timers = []
        _LIVE.append(self)
        return self

    # ---------- 构建 ----------
    @objc.python_method
    def build(self):
        for scr in self.screens:
            x, y, w, h = scr.frame
            frame = NSMakeRect(x, y, w, h)
            panel = ShotboxAreaPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                frame, _BORDERLESS | _NONACTIVATING, NSBackingStoreBuffered, False)
            panel.setFloatingPanel_(True)   # 必须在 setLevel_ 之前：它会把层级重置成 3
            panel.setLevel_(_OVERLAY_LEVEL)
            panel.setOpaque_(True)
            panel.setHasShadow_(False)
            panel.setHidesOnDeactivate_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setAcceptsMouseMovedEvents_(True)
            panel.setIgnoresMouseEvents_(False)
            panel.setBecomesKeyOnlyIfNeeded_(False)
            try:
                panel.setCollectionBehavior_(_COLLECTION)
                panel.setAnimationBehavior_(2)      # NSWindowAnimationBehaviorNone：出现零动画
            except Exception:
                pass
            panel.setFrame_display_(frame, False)
            content = panel.contentView()
            content.setWantsLayer_(True)
            fv = ShotboxAreaFrozenView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
            fv.set_image(scr.image, scr.sx)
            content.addSubview_(fv)
            dim = None
            if self.use_layers:
                dim = _make_dim_layer(content, w, h, scr.sx)
            av = ShotboxAreaView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
            av.session = self
            av.screen = scr
            av.setWantsLayer_(True)
            av._dim_layer = dim
            av._hover_layer = _make_hover_layer(dim, w, h, scr.sx) if dim is not None else None
            av.install_tracking()
            content.addSubview_(av)
            self.panels.append(panel)
            self.views.append(av)
        # 初始光标位置：放大镜 / 悬停高亮一出来就在
        cx, cy = cursor_cg()
        gx, gy = cx, self._mh - cy
        for v in self.views:
            if v.screen.contains_ns(gx, gy):
                self.active = v
                v._set_mouse((gx - v.screen.frame[0], gy - v.screen.frame[1]))
        if self.active is None and self.views:
            self.active = self.views[0]
        for v in self.views:
            v._sync_dim()

    @objc.python_method
    def show(self):
        self.build()
        if not self.show_on_screen:
            return
        try:
            self.prev_app = NSWorkspace.sharedWorkspace().frontmostApplication()
        except Exception:
            self.prev_app = None
        for p in self.panels:
            p.orderFrontRegardless()
        # 先只 makeKey、不激活 App：非激活面板（NSPanel + NonactivatingPanel）在后台 App 里也能
        # 成为 key window 收键盘。以前无条件激活 Shotbox 会连带把主窗口提到前面（覆盖层一收，
        # 主窗口就盖在用户原来的 App 上）。只有确实没拿到 key（Esc 会落到下层 App）才激活兜底。
        key = self.panels[self.views.index(self.active)] if self.active in self.views else None
        if key is not None:
            key.makeKeyWindow()
            key.makeFirstResponder_(self.active)
            if not key.isKeyWindow():
                self._activate_fallback(key)
        NSCursor.crosshairCursor().set()
        self.t_shown = time.perf_counter()
        ms = _dev_env("SHOTBOX_CAPTURE_AUTOCANCEL_MS")
        if ms:
            try:
                self._timers.append(_later(max(50, int(ms)) / 1000.0, self.cancel))
            except ValueError:
                pass
        # 兜底：10 分钟无结果自动收起，绝不让覆盖层永远挂在屏上
        self._timers.append(_later(600, self.cancel))
        self._timers.append(_later(0.15, self._ensure_keys))

    @objc.python_method
    def _activate_fallback(self, key):
        """面板没能成为 key：激活本 App 兜底，且只用 NSRunningApplication 激活本进程、不带
        NSApplicationActivateAllWindows（不把主窗口等其它窗口一起提到前面）。激活是异步的，
        _ensure_keys 0.15 s 后再 makeKey 一次。覆盖层盖住了菜单栏，菜单栏切换用户看不见；
        结束时 close() 把焦点还给原前台 App。"""
        try:
            from AppKit import NSRunningApplication
            if NSApplication.sharedApplication().isActive():
                return
            NSRunningApplication.currentApplication().activateWithOptions_(1 << 1)  # IgnoringOtherApps
            self.activated = True
            key.makeKeyWindow()
            _log("area overlay could not become key without activation; activated app")
        except Exception as e:
            _log("activate fallback failed: %s" % e)

    @objc.python_method
    def _ensure_keys(self):
        """系统没让面板成为 key window（激活被拒）时，Esc 到不了我们：退而装一个全局按键
        监听只认 Esc 取消（需要辅助功能授权；没授权时它不触发，右键 / 10 分钟兜底仍在）。"""
        if self.ended or any(p.isKeyWindow() for p in self.panels):
            return
        try:
            if self.active in self.views:            # 激活是异步的：激活落定后再要一次 key
                p = self.panels[self.views.index(self.active)]
                p.makeKeyWindow()
                p.makeFirstResponder_(self.active)
                if p.isKeyWindow():
                    return
        except Exception:
            pass
        try:
            def _h(ev):
                if int(ev.keyCode()) == _KC_ESC:
                    mainthread.on_main(self.cancel)
            self._gmon = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(1 << 10, _h)
            _log("area overlay is not key window; global Esc monitor installed")
        except Exception as e:
            _log("global Esc monitor failed: %s" % e)

    @objc.python_method
    def first_draw(self, view):
        if self.visible_ms is not None:
            return
        self.visible_ms = (time.perf_counter() - self.t0) * 1000.0
        frz = ((self.t_frozen - self.t0) * 1000.0) if self.t_frozen else -1
        LATENCIES.append(self.visible_ms)
        try:
            key = any(p.isKeyWindow() for p in self.panels)
            active = bool(NSApplication.sharedApplication().isActive())
        except Exception:
            key = active = None
        stages = ""
        try:
            m = dict(getattr(self, "marks", None) or {})
            m["shown"] = getattr(self, "t_shown", None)
            stages = " ".join("%s=%.1f" % (k, (v - self.t0) * 1000.0)
                              for k, v in sorted(m.items(), key=lambda kv: kv[1] or 0) if v)
        except Exception:
            pass
        _log("area overlay visible %.1f ms (frozen at %.1f ms, mode=%s, screens=%d, key=%s, "
             "active=%s) [%s]" % (self.visible_ms, frz, self.mode, len(self.screens), key, active,
                                  stages))

    # ---------- 查询 ----------
    @objc.python_method
    def loupe_on(self):
        return self.magnifier and self.mode in ("region", "text")

    @objc.python_method
    def hover_rect(self, screen, p):
        gx, gy = p[0] + screen.frame[0], p[1] + screen.frame[1]
        hit = window_at(self.windows, (gx, self._mh - gy))
        if hit is None:
            return None
        nx, ny, nw, nh = cg_to_ns(hit[1], self._mh)
        return (nx - screen.frame[0], ny - screen.frame[1], nw, nh)

    @objc.python_method
    def loupe_for(self, view, p):
        scr = view.screen
        px, py = point_to_px(p, scr.frame[3], scr.sx, scr.sy, scr.px_w, scr.px_h)
        img, rgb = sample_pixels(scr, px, py)
        hx = hex_color(*rgb)
        info_str = _astr("%d, %d  ·  %s" % (int(p[0]), int(scr.frame[3] - p[1]), hx),
                         11.5, _white(0.96), 0.23, mono=True)
        copied_str = _astr("已复制 %s" % hx, 11.5, _white(0.96), 0.3, mono=True)
        tw = max(info_str.size().width, copied_str.size().width)
        info_w = max(_LOUPE_SIZE, tw + 10 + 7 + 22)
        block_w = info_w
        block_h = _LOUPE_SIZE + _LOUPE_GAP + _LOUPE_INFO_H
        bx, by = loupe_block_origin(p, block_w, block_h, scr.bounds())
        loupe = (bx + (block_w - _LOUPE_SIZE) / 2.0, by + _LOUPE_INFO_H + _LOUPE_GAP,
                 _LOUPE_SIZE, _LOUPE_SIZE)
        info = (bx, by, info_w, _LOUPE_INFO_H)
        return {"image": img, "rgb": rgb, "hex": hx, "loupe": loupe, "info": info,
                "block": (bx, by, block_w, block_h), "info_str": info_str,
                "copied_str": copied_str}

    # ---------- 事件路由 ----------
    @objc.python_method
    def view_entered(self, view):
        if self.active is view:
            return
        old = self.active
        self.active = view
        if old is not None and not old._dragging:
            old._update(lambda: (setattr(old, "_mouse", None), setattr(old, "_hover", None),
                                 setattr(old, "_loupe", None)))
        try:
            i = self.views.index(view)
            if self.show_on_screen:
                self.panels[i].makeKeyWindow()
                self.panels[i].makeFirstResponder_(view)
        except Exception:
            pass

    @objc.python_method
    def key_down(self, ev):
        kc = int(ev.keyCode())
        if kc == _KC_ESC:
            self.cancel()
            return
        v = self.active
        if v is None:
            return
        if kc == _KC_SPACE:
            if not ev.isARepeat():
                v.space(True)
            return
        try:
            ch = (ev.charactersIgnoringModifiers() or "").lower()
        except Exception:
            ch = ""
        if kc == _KC_C or ch == "c":
            if not ev.isARepeat():
                v.copy_color()

    @objc.python_method
    def key_up(self, ev):
        if int(ev.keyCode()) == _KC_SPACE and self.active is not None:
            self.active.space(False)

    @objc.python_method
    def flags_changed(self, ev):
        if self.active is not None:
            self.active.handle_flags(ev)

    # ---------- 结束 ----------
    @objc.python_method
    def finish_region(self, screen, view_rect):
        self._end({"kind": "region", "screen": screen, "view_rect": tuple(view_rect)})

    @objc.python_method
    def finish_click(self, screen, p):
        if self.mode in ("region", "window", "text"):
            gx, gy = p[0] + screen.frame[0], p[1] + screen.frame[1]
            hit = window_at(self.windows, (gx, self._mh - gy))
            if hit is not None:
                self._end({"kind": "window", "screen": screen, "wid": hit[0],
                           "cg_rect": hit[1]})
                return
        self._end({"kind": "screen", "screen": screen})

    @objc.python_method
    def cancel(self):
        self._end(None)

    @objc.python_method
    def _end(self, result):
        if self.ended:
            return
        self.ended = True
        self.close()
        cb, self.on_end = self.on_end, None
        try:
            if cb is not None:
                cb(result)
        finally:
            try:
                _LIVE.remove(self)
            except ValueError:
                pass

    @objc.python_method
    def close(self):
        for t in getattr(self, "_timers", []):
            t.cancel()
        self._timers = []
        gm = getattr(self, "_gmon", None)
        if gm is not None:
            try:
                NSEvent.removeMonitor_(gm)
            except Exception:
                pass
            self._gmon = None
        for p in self.panels:
            try:
                p.orderOut_(None)
            except Exception:
                pass
        for v in self.views:
            v.session = None
        self.panels = []
        self.views = []
        self.active = None
        # 冻结图（每块屏几十 MB）不再挂在会话上：结果里要用的那块屏已经交给 on_end 的结果
        self.screens = []
        self.windows = []
        if self.activated:
            self.activated = False
            try:
                prev = self.prev_app
                if prev is not None and int(prev.processIdentifier()) != os.getpid() \
                        and not prev.isTerminated():
                    prev.activateWithOptions_(0)
                else:
                    NSApplication.sharedApplication().deactivate()
            except Exception as e:
                _log("restore focus failed: %s" % e)


def capture_interactive(mode, t0=None, magnifier=True, timeout=660, marks=None):
    """后台线程调用：冻结 → 主线程开覆盖层 → 等用户。返回结果 dict；取消返回 None。

    结果：{"kind": "region", "screen", "view_rect"} / {"kind": "window", "screen", "wid",
    "cg_rect"} / {"kind": "screen", "screen"}。冻结 / 建窗失败直接抛异常（调用方回退系统）。"""
    if not _BUSY.acquire(blocking=False):
        _log("area capture already in progress, ignored")
        return None
    try:
        t0 = t0 if t0 is not None else time.perf_counter()
        marks = dict(marks or {})
        marks["busy"] = time.perf_counter()
        screens = freeze_screens()
        marks["freeze"] = time.perf_counter()
        windows = snapshot_windows()
        t_frozen = marks["windows"] = time.perf_counter()
        done = threading.Event()
        box = {}

        def _on_end(res):
            box["res"] = res
            done.set()

        def _show():
            try:
                s = ShotboxAreaSession.alloc().init().setup(
                    mode, screens, windows, _on_end, t0=t0, magnifier=magnifier)
                s.t_frozen = t_frozen
                s.marks = marks
                s.marks["main"] = time.perf_counter()
                box["session"] = s
                s.show()
            except Exception as e:
                box["err"] = e
                try:
                    s = box.pop("session", None)
                    if s is not None:
                        s.ended = True
                        s.on_end = None     # 断 会话 → _on_end → box → 会话 的环（PyObjC 回收不了）
                        s.close()           # 连同冻结图一起放掉
                        try:
                            _LIVE.remove(s)
                        except ValueError:
                            pass
                except Exception:
                    pass
                done.set()
        mainthread.on_main(_show)
        if not done.wait(timeout):
            s = box.get("session")
            if s is not None:
                mainthread.on_main(s.cancel)
            return None
        if "err" in box:
            raise box["err"]
        return box.get("res")
    finally:
        _BUSY.release()


def prewarm():
    """App 启动后调一次（任意线程）：预热「热键 → 覆盖层」的冷路径——首次建 NSPanel / 加载字体
    （主线程离屏建一个 8×8 的假会话并画一帧）、窗口列表快照。
    不在启动时截屏（CGDisplayCreateImage*）：macOS 15+ 会因此在启动时弹屏幕录制的周期确认框，
    用户什么都没做就被问权限。首次真截屏多花的几十毫秒留给第一次按热键。"""
    def _bg():
        try:
            snapshot_windows()
        except Exception as e:
            _log("area prewarm (cg) failed: %s" % e)

    def _main():
        try:
            cs_ = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
            ctx = Quartz.CGBitmapContextCreate(None, 16, 16, 8, 0, cs_,
                                               Quartz.kCGImageAlphaPremultipliedLast)
            img = Quartz.CGBitmapContextCreateImage(ctx)
            scr = FrozenScreen(0, (0.0, 0.0, 8.0, 8.0), img)
            s = ShotboxAreaSession.alloc().init().setup("text", [scr], [], None, show=False)
            s.visible_ms = 0.0          # 不记时延、不打「覆盖层可见」日志
            s.show()
            v = s.views[0]
            v._sel, v._moved = (1.0, 1.0, 4.0, 4.0), True
            v._loupe = s.loupe_for(v, (4.0, 4.0))
            content = v.superview()
            rep = content.bitmapImageRepForCachingDisplayInRect_(content.bounds())
            content.cacheDisplayInRect_toBitmapImageRep_(content.bounds(), rep)
            s.ended = True
            s.close()
            try:
                _LIVE.remove(s)
            except ValueError:
                pass
        except Exception as e:
            _log("area prewarm (ui) failed: %s" % e)
    threading.Thread(target=_bg, name="shotbox-area-prewarm", daemon=True).start()
    mainthread.on_main(_main)


def render_result(res, shadow=False):
    """会话结果 → (CGImage, scale, AppKit 全局 rect, 结果类型)。后台线程调用。"""
    scr = res["screen"]
    mh = main_height()
    kind = res["kind"]
    if kind == "region":
        img, _px = crop(scr, res["view_rect"])
        x, y, w, h = res["view_rect"]
        return img, scr.sx, (x + scr.frame[0], y + scr.frame[1], w, h), "region"
    if kind == "window":
        ns = cg_to_ns(res["cg_rect"], mh)
        img = None
        try:
            img = window_image(res["wid"], shadow=shadow)
        except Exception as e:
            _log("window image failed: %s" % e)
        if img is not None and Quartz.CGImageGetWidth(img) > 1:
            return img, scr.sx, ns, "window"
        # 窗口截不到（已关闭等）：退回冻结图上的同一矩形
        vr = (ns[0] - scr.frame[0], ns[1] - scr.frame[1], ns[2], ns[3])
        bx, by, bw, bh = scr.bounds()
        x0, y0 = max(vr[0], bx), max(vr[1], by)
        x1, y1 = min(vr[0] + vr[2], bw), min(vr[1] + vr[3], bh)
        img, _px = crop(scr, (x0, y0, x1 - x0, y1 - y0))
        return img, scr.sx, (x0 + scr.frame[0], y0 + scr.frame[1], x1 - x0, y1 - y0), "window"
    return scr.image, scr.sx, scr.frame, "screen"


def region_from_cg(cg_rect):
    """给定 CG 全局矩形（rect= 直截 / 截上次区域）：冻住所在屏并裁剪。
    返回 (CGImage, scale, AppKit 全局 rect, FrozenScreen)；矩形整个落在屏外返回 None。"""
    x, y, w, h = [float(v) for v in cg_rect]
    screens = freeze_screens(only_cg_point=(x + w / 2.0, y + h / 2.0))
    scr = screens[0]
    mh = main_height()
    nx, ny, nw, nh = cg_to_ns((x, y, w, h), mh)
    vx, vy = nx - scr.frame[0], ny - scr.frame[1]
    bx, by, bw, bh = scr.bounds()
    x0, y0 = max(vx, bx), max(vy, by)
    x1, y1 = min(vx + nw, bw), min(vy + nh, bh)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    img, _px = crop(scr, (x0, y0, x1 - x0, y1 - y0))
    return img, scr.sx, (x0 + scr.frame[0], y0 + scr.frame[1], x1 - x0, y1 - y0), scr


def fullscreen_under_mouse():
    """鼠标所在屏整屏 → (CGImage, scale, AppKit 全局 rect, FrozenScreen)。不出覆盖层、不起子进程。"""
    scr = freeze_screens(only_cg_point=cursor_cg())[0]
    return scr.image, scr.sx, scr.frame, scr


# ============ 截上次区域 ============
# 单独一个小文件（DATA/last_capture_rect.json），不再每截一张就把整个 config.json 读改写一遍：
# 那条路要起 `defaults` 子进程，还会和设置页保存抢同一个文件。老版本存在 config 里的值只读兜底。
_LAST = {"rect": None}
_LAST_LOCK = threading.Lock()


def _last_rect_path():
    return os.path.join(str(config.DATA), "last_capture_rect.json")


def _write_last_rect(cg):
    import json
    path = _last_rect_path()
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cg, f)
    os.replace(tmp, path)


def remember_rect(ns_rect):
    """记住上次区域（CG 全局 pt，左上原点，与 rect= 同一套）：内存立即生效，后台落小文件。"""
    cg = [round(v, 2) for v in ns_to_cg(ns_rect, main_height())]
    with _LAST_LOCK:
        _LAST["rect"] = cg

    def _persist():
        with _LAST_LOCK:
            if _LAST["rect"] != cg:
                return            # 已被更新的一次覆盖
            try:
                _write_last_rect(cg)
            except Exception as e:
                _log("save last_capture_rect failed: %s" % e)
    threading.Thread(target=_persist, name="shotbox-last-rect", daemon=True).start()
    return cg


def last_rect():
    with _LAST_LOCK:
        if _LAST["rect"] is not None:
            return tuple(_LAST["rect"])
    import json
    r = None
    try:
        with open(_last_rect_path(), encoding="utf-8") as f:
            r = config.normalize_capture_settings({"last_capture_rect": json.load(f)})[
                "last_capture_rect"]
    except (OSError, ValueError):
        r = None
    if r is None:                 # 老版本存在 config.json 里的（只读兜底，不再写回）
        try:
            r = config.normalize_capture_settings(
                json.loads(config.CONFIG_PATH.read_text(encoding="utf-8")))["last_capture_rect"]
        except Exception:
            r = None
    return tuple(r) if r else None


# ============ 截文字 ============
def _barcode_job(path):
    """后台起 Vision 二维码 / 条码识别，返回 (线程, 结果盒)。首次调用要加载模型（实测 0.1–1.3 s），
    所以和 OCR 并行跑，总耗时取两者较大者而不是相加。"""
    box = {"out": []}

    def _run():
        try:
            import Vision
            # options 必须传 None：传 Python 空 dict 会抛 NSInvalidArgumentException「key does not exist」
            handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
                NSURL.fileURLWithPath_(path), None)
            req = Vision.VNDetectBarcodesRequest.alloc().init()
            ok = handler.performRequests_error_([req], None)
            if isinstance(ok, tuple):
                ok = ok[0]
            if not ok:
                return
            seen = []
            for obs in (req.results() or []):
                s = obs.payloadStringValue()
                if s and str(s) not in seen:
                    seen.append(str(s))
            box["out"] = seen
        except Exception as e:
            _log("barcode detect failed: %s" % e)
    t = threading.Thread(target=_run, name="shotbox-barcode", daemon=True)
    t.start()
    return t, box


def detect_barcodes(path, timeout=3.0):
    """Vision 识别二维码 / 条码 → [payload]。硬超时：系统框架卡住也不拖垮流程。"""
    t, box = _barcode_job(path)
    t.join(timeout)
    if t.is_alive():
        _log("barcode detect timed out")
        return []
    return box["out"]


def run_text_capture(image, scale, ns_rect):
    """截文字（自研引擎）：临时 PNG（不进 shots、不入库）→ 识别 → 复制 → 提示 → 删临时文件。
    后台线程调用；返回 (类型, 复制的文本)。"""
    toast = Toast.present(ns_rect, "识别文字…", None, state="busy")
    fd, path = tempfile.mkstemp(prefix="shotbox-text-", suffix=".png")
    os.close(fd)
    try:
        write_png(image, path, scale)
        return run_text_on_file(path, ns_rect, toast=toast)
    except Exception:
        toast.update("没有识别到文字", None, state="empty")
        raise
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def run_text_on_file(path, ns_rect, toast=None, barcode_timeout=3.0):
    """对一张图做「截文字」：二维码优先 → 本地 OCR → 复制 → 选区旁提示。不删文件（调用方负责）。
    二维码识别与 OCR 并行；有二维码就复制解码内容，否则复制 OCR 文字。"""
    if toast is None:
        toast = Toast.present(ns_rect, "识别文字…", None, state="busy")
    t0 = time.monotonic()
    bt, bbox = _barcode_job(path)
    from . import ocr
    try:
        text, _conf = ocr.ocr_image(path)
    except Exception:
        toast.update("没有识别到文字", None, state="empty")   # 「识别文字…」不能一直挂着
        raise
    text = (text or "").strip()
    bt.join(max(0.0, barcode_timeout - (time.monotonic() - t0)))
    codes = [] if bt.is_alive() else bbox["out"]
    if codes:
        payload = "\n".join(codes)
        copy_text(payload)
        title = "已复制二维码内容" if len(codes) == 1 else "已复制 %d 个二维码内容" % len(codes)
        toast.update(title, first_line_preview(payload), state="ok")
        return "barcode", payload
    if not text:
        toast.update("没有识别到文字", None, state="empty")
        return "empty", ""
    copy_text(text)
    toast.update("已复制 %d 字" % text_char_count(text), first_line_preview(text), state="ok")
    return "text", text


# ============ 截文字提示浮窗 ============
class ShotboxAreaToastView(NSView):
    def initWithFrame_(self, frame):
        self = objc.super(ShotboxAreaToastView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.title = ""
        self.sub = None
        self.state = "busy"
        return self

    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        try:
            self._draw()
        except Exception as e:
            _log("toast draw failed: %s" % e)

    @objc.python_method
    def _draw(self):
        b = self.bounds()
        pad = Toast.SHADOW_PAD
        x, y = pad, pad
        w, h = b.size.width - 2 * pad, b.size.height - 2 * pad
        path = _rr(x, y, w, h, 12.0)
        _with_shadow(18.0, -6.0, 0.35,
                     lambda: (NSColor.colorWithSRGBRed_green_blue_alpha_(0.11, 0.11, 0.12, 0.92)
                              .set(), path.fill()))
        _white(0.12).set()
        edge = _rr(x + 0.5, y + 0.5, w - 1, h - 1, 11.5)
        edge.setLineWidth_(1.0)
        edge.stroke()
        # 状态图标
        ic = 18.0
        icx, icy = x + 14, y + (h - ic) / 2.0
        if self.state == "ok":
            NSColor.colorWithSRGBRed_green_blue_alpha_(0.19, 0.82, 0.35, 1.0).set()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(icx, icy, ic, ic)).fill()
            _white(1).set()
            ck = NSBezierPath.bezierPath()
            ck.moveToPoint_(NSMakePoint(icx + 5.0, icy + 9.2))
            ck.lineToPoint_(NSMakePoint(icx + 7.9, icy + 6.2))
            ck.lineToPoint_(NSMakePoint(icx + 13.2, icy + 12.0))
            ck.setLineWidth_(2.0)
            ck.setLineCapStyle_(1)
            ck.setLineJoinStyle_(1)
            ck.stroke()
        elif self.state == "empty":
            _white(0.28).set()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(icx, icy, ic, ic)).fill()
            _white(0.92).set()
            dash = NSBezierPath.bezierPath()
            dash.moveToPoint_(NSMakePoint(icx + 5.5, icy + ic / 2.0))
            dash.lineToPoint_(NSMakePoint(icx + ic - 5.5, icy + ic / 2.0))
            dash.setLineWidth_(2.0)
            dash.setLineCapStyle_(1)
            dash.stroke()
        else:
            _white(0.85).set()
            for k in range(3):
                NSBezierPath.bezierPathWithOvalInRect_(
                    NSMakeRect(icx + 2 + k * 5.5, icy + ic / 2.0 - 1.75, 3.5, 3.5)).fill()
        tx = icx + ic + 10
        t = _astr(self.title, 13, _white(0.98), 0.4)
        if self.sub:
            s = _astr(self.sub, 12, _white(0.62), 0.0)
            th, sh = t.size().height, s.size().height
            gap = 2.0
            top = y + (h + th + sh + gap) / 2.0
            t.drawAtPoint_(NSMakePoint(tx, top - th))
            s.drawAtPoint_(NSMakePoint(tx, top - th - gap - sh))
        else:
            t.drawAtPoint_(NSMakePoint(tx, y + (h - t.size().height) / 2.0))


class Toast(object):
    """选区旁的「已复制 N 字」小提示：不激活、点击穿透、自动淡出。任意线程可调。"""
    SHADOW_PAD = 16.0
    _live = []

    def __init__(self, ns_rect):
        self.ns_rect = ns_rect
        self.panel = None
        self.view = None
        self._gen = 0

    @classmethod
    def present(cls, ns_rect, title, sub=None, state="busy"):
        t = cls(ns_rect)
        cls._live.append(t)
        mainthread.on_main(lambda: t._show(title, sub, state))
        return t

    @staticmethod
    def measure(title, sub):
        tw = _astr(title, 13, _white(1), 0.4).size().width
        sw = _astr(sub, 12, _white(1), 0.0).size().width if sub else 0
        w = min(440.0, max(150.0, 14 + 18 + 10 + max(tw, sw) + 18))
        h = 54.0 if sub else 38.0
        return w, h

    def _frame(self, w, h):
        pad = self.SHADOW_PAD
        rect = self.ns_rect
        if rect is None:
            m = NSEvent.mouseLocation()
            rect = (m.x, m.y, 1, 1)
        cx, cy = rect[0] + rect[2] / 2.0, rect[1] + rect[3] / 2.0
        vis = None
        for s in NSScreen.screens():
            f = s.frame()
            if f.origin.x <= cx <= f.origin.x + f.size.width and \
                    f.origin.y <= cy <= f.origin.y + f.size.height:
                v = s.visibleFrame()
                vis = (v.origin.x, v.origin.y, v.size.width, v.size.height)
                break
        if vis is None:
            v = NSScreen.mainScreen().visibleFrame()
            vis = (v.origin.x, v.origin.y, v.size.width, v.size.height)
        tx, ty = toast_origin(rect, w, h, vis)
        return NSMakeRect(tx - pad, ty - pad, w + 2 * pad, h + 2 * pad)

    def _show(self, title, sub, state):
        try:
            w, h = self.measure(title, sub)
            fr = self._frame(w, h)
            p = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                fr, _BORDERLESS | _NONACTIVATING, NSBackingStoreBuffered, False)
            p.setLevel_(_TOAST_LEVEL)
            p.setOpaque_(False)
            p.setBackgroundColor_(NSColor.clearColor())
            p.setHasShadow_(False)
            p.setIgnoresMouseEvents_(True)
            p.setHidesOnDeactivate_(False)
            p.setReleasedWhenClosed_(False)
            try:
                p.setCollectionBehavior_(_COLLECTION)
            except Exception:
                pass
            v = ShotboxAreaToastView.alloc().initWithFrame_(
                NSMakeRect(0, 0, fr.size.width, fr.size.height))
            v.title, v.sub, v.state = title, sub, state
            p.setContentView_(v)
            p.orderFrontRegardless()
            self.panel, self.view = p, v
            if state != "busy":
                self._schedule_close()
        except Exception as e:
            _log("toast show failed: %s" % e)

    def update(self, title, sub=None, state="ok"):
        def _do():
            if self.panel is None:
                self._show(title, sub, state)
                return
            try:
                w, h = self.measure(title, sub)
                self.panel.setFrame_display_(self._frame(w, h), False)
                self.view.setFrame_(NSMakeRect(0, 0, w + 2 * self.SHADOW_PAD,
                                               h + 2 * self.SHADOW_PAD))
                self.view.title, self.view.sub, self.view.state = title, sub, state
                self.view.setNeedsDisplay_(True)
                self.panel.setAlphaValue_(1.0)
                self._schedule_close()
            except Exception as e:
                _log("toast update failed: %s" % e)
        mainthread.on_main(_do)

    def _schedule_close(self, delay=2.4):
        self._gen += 1
        gen = self._gen
        _later(delay, lambda: self._close(gen))

    def _close(self, gen):
        if gen != self._gen or self.panel is None:
            return
        p = self.panel
        try:
            from AppKit import NSAnimationContext

            def _anim(ctx):
                ctx.setDuration_(0.22)
                p.animator().setAlphaValue_(0.0)
            NSAnimationContext.runAnimationGroup_completionHandler_(
                _anim, lambda: self._final_close(gen))
        except Exception:
            self._final_close(gen)

    def _final_close(self, gen):
        if gen != self._gen or self.panel is None:
            return
        try:
            self.panel.orderOut_(None)
        except Exception:
            pass
        self.panel = self.view = None
        try:
            Toast._live.remove(self)
        except ValueError:
            pass
