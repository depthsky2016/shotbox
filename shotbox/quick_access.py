"""截后缩略图卡片（Quick Access Overlay），对标 CleanShot X。

一次截图 = 屏幕角落滑入一张卡片：缩略图 + 下沿状态行（「存入中…」→「✓ 已存 · 可搜索」）。
悬停压暗缩略图，中间两枚大按钮「复制」「复制文字 · N 字」，四角小按钮：关闭 / 钉到屏幕 /
标注 / 丢弃。拖缩略图 = 把文件（导出的副本）拖进任何 App；双击 = 标注；右键菜单全量动作。
连截多张向上堆叠，每块屏最多 4 张。

对外接口（经 overlay.py 转发，任意线程可调，内部派主线程）：
- present_capture(path, origin_rect=None, screens=None)  截后立即弹（不等入库）
- capture_ingested(path, rec)   入库完成（rec 为 None = 没入库：重复 / 空白 / 失败）
- present(rec)                  被动 / 剪贴板路：一开始就有 id
- show(text)                    纯文字提示，样式与卡片统一

铁律：AppKit 只在主线程碰；任何异常吞掉回落系统通知，绝不让卡片把 app 带崩。
文件上半部分是纯逻辑（无 AppKit），tests/test_quick_access_*.py 直接测。
"""
import math
import os
import shutil
import threading
import time
from datetime import datetime

# ============================================================
# 纯逻辑（无 AppKit）
# ============================================================
THUMB_W = 220.0          # 缩略图区宽（pt），卡片宽 = THUMB_W + 2 * PAD，固定
THUMB_MAX_H = 150.0      # 缩略图区最高
THUMB_MIN_H = 72.0       # 缩略图区最矮（横条图也要放得下两枚大按钮）
PAD = 8.0
STATUS_H = 28.0
CARD_W = THUMB_W + 2 * PAD
MARGIN = 16.0            # 卡片距可见区边缘
GAP = 10.0               # 堆叠间距
MAX_VISIBLE = 4          # 每块屏最多同时可见
LONG_ASPECT = 2.5        # 高宽比 ≥ 2.5 视为长图（显示顶部）
TOAST_W = CARD_W

DEFAULT_SETTINGS = {"qa_position": "right", "qa_autoclose_sec": 8.0}


def normalize_settings(cfg):
    """config.json 里的两个键 → 合法值（坏值回落默认，不抛）。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    pos = str(cfg.get("qa_position") or "right").strip().lower()
    if pos not in ("right", "left"):
        pos = "right"
    raw = cfg.get("qa_autoclose_sec", DEFAULT_SETTINGS["qa_autoclose_sec"])
    try:
        sec = float(raw) if not isinstance(raw, bool) else DEFAULT_SETTINGS["qa_autoclose_sec"]
    except (TypeError, ValueError):
        sec = DEFAULT_SETTINGS["qa_autoclose_sec"]
    if sec != sec or sec < 0:            # NaN / 负数
        sec = DEFAULT_SETTINGS["qa_autoclose_sec"]
    return {"qa_position": pos, "qa_autoclose_sec": min(sec, 3600.0)}


def thumb_layout(px_w, px_h, backing=2.0, screens=None):
    """图片像素尺寸 → 缩略图区布局（pt）。

    返回 {"area_h", "draw": (x, y, w, h)（区内坐标，左下原点）, "long", "fit_px"}：
    - 长图（给了 screens ≥ 1.5，或高宽比 ≥ LONG_ASPECT）：区为 THUMB_W × THUMB_MAX_H，
      图按宽铺满、只显示顶部（解码时就裁好顶部，draw 即整区）。
    - 其余：等比放进 THUMB_W × THUMB_MAX_H，且不放大到超过原始 pt 尺寸（像素 / backing），
      区高随图（不低于 THUMB_MIN_H），图在区内居中。
    fit_px：解码缩略图时要的最长边像素数（2 倍密度）。"""
    px_w = max(1.0, float(px_w or 1))
    px_h = max(1.0, float(px_h or 1))
    backing = float(backing) if backing and backing > 0 else 1.0
    aspect = px_h / px_w
    is_long = (screens is not None and screens >= 1.5) or aspect >= LONG_ASPECT
    if is_long:
        return {"area_h": THUMB_MAX_H, "draw": (0.0, 0.0, THUMB_W, THUMB_MAX_H),
                "long": True, "fit_px": int(math.ceil(2 * THUMB_W * aspect))}
    s = min(THUMB_W / px_w, THUMB_MAX_H / px_h, 1.0 / backing)
    dw, dh = px_w * s, px_h * s
    area_h = max(THUMB_MIN_H, dh)
    return {"area_h": area_h, "draw": ((THUMB_W - dw) / 2.0, (area_h - dh) / 2.0, dw, dh),
            "long": False, "fit_px": int(math.ceil(2 * max(dw, dh)))}


def card_height(area_h, row_h=0.0):
    """row_h：卡片底部快捷键引导那一行的高度（没有那一行 = 0）。"""
    return PAD + float(area_h) + STATUS_H + float(row_h)


def estimate_screens(px_h, backing, screen_h_pt):
    """没有滚动截图给的屏数时，用「这块屏可见区高度」估一张长图有几屏。"""
    try:
        if not screen_h_pt or screen_h_pt <= 0:
            return None
        return (float(px_h) / (float(backing) or 1.0)) / float(screen_h_pt)
    except (TypeError, ValueError):
        return None


def long_label(screens):
    """「长图 · 3 屏」/「长图 · 2.4 屏」/ 屏数未知或不足一屏时只写「长图」。"""
    if screens is None or screens < 1.05:
        return "长图"
    if abs(screens - round(screens)) < 0.05:
        return "长图 · %d 屏" % int(round(screens))
    return "长图 · %.1f 屏" % screens


def stack_origins(vf, heights, position="right", margin=MARGIN, gap=GAP, card_w=CARD_W):
    """可见区 vf=(x, y, w, h)（NS 全局坐标，左下原点）里，从角落往上堆的卡片原点。
    heights 按「最新在前」排：第 0 张贴角落，越旧越靠上。"""
    vx, vy, vw, _vh = vf
    x = vx + vw - margin - card_w if position == "right" else vx + margin
    out, y = [], vy + margin
    for h in heights:
        out.append((x, y))
        y += h + gap
    return out


def visible_count(vf_h, heights, max_n=MAX_VISIBLE, margin=MARGIN, gap=GAP):
    """能完整放进可见区的张数（最新一张永远算 1），不超过 max_n。"""
    n, top = 0, margin
    for h in list(heights)[:max_n]:
        need = top + h
        if n and need > vf_h - margin:
            break
        n += 1
        top = need + gap
    return max(1, n) if heights else 0


def export_basename(epoch):
    """人话文件名：Shotbox 2026-10-04 20.15.32（与系统截图同款时刻写法）。"""
    return time.strftime("Shotbox %Y-%m-%d %H.%M.%S", time.localtime(float(epoch)))


def unique_path(directory, base, ext, exists=os.path.exists):
    p = os.path.join(directory, base + ext)
    n = 2
    while exists(p):
        p = os.path.join(directory, "%s %d%s" % (base, n, ext))
        n += 1
    return p


def epoch_of(rec, path=None):
    """rec 的拍摄时刻（ISO）→ epoch；拿不到就用文件 mtime，再不行用现在。"""
    iso = (rec or {}).get("captured_at")
    if iso:
        try:
            return datetime.fromisoformat(iso).timestamp()
        except (TypeError, ValueError):
            pass
    try:
        return os.path.getmtime(path) if path else time.time()
    except OSError:
        return time.time()


def text_count(text):
    return sum(1 for ch in (text or "") if not ch.isspace())


class CardModel:
    """一张卡片背后的状态（与视图解耦，卡片收起后仍可能活着：等入库完成再执行待丢弃）。

    ingest: "pending"（截完、入库中）/ "done"（有 id）/ "none"（入库没成：重复 / 空白 / 失败）
    """

    def __init__(self, path, rec=None, origin_rect=None, screens=None, epoch=None):
        self.path = os.path.abspath(path) if path else path
        self.origin_rect = tuple(origin_rect) if origin_rect else None
        self.screens = screens
        self.rid = None
        self.ocr_text = None
        self.ingest = "pending"
        self.discard_pending = False
        self.discarded = False
        self.created = time.time()
        self.epoch = epoch if epoch is not None else time.time()
        self.card = None          # 视图控制器（主线程）；收起后置 None
        if rec:
            self.apply_ingest(rec)

    def apply_ingest(self, rec):
        """入库结果到达。返回 "discard" = 之前点过丢弃、现在该按 id 真丢了。"""
        if rec and rec.get("id"):
            self.rid = rec.get("id")
            self.ocr_text = rec.get("ocr_text") or ""
            self.ingest = "done"
        elif self.ingest == "pending":
            self.ingest = "none"
        if self.discard_pending:
            self.discard_pending = False
            self.discarded = True
            return "discard"
        return None

    def request_discard(self):
        """点丢弃。入库还没回来 → "deferred"（记下，等 apply_ingest）；否则 "now"。"""
        if self.discarded or self.discard_pending:
            return "noop"
        if self.ingest == "pending":
            self.discard_pending = True
            return "deferred"
        self.discarded = True
        return "now"

    def text_state(self):
        """(状态, 字数)：pending 识别中 / ready 可复制 / empty 无字（隐藏）/ ondemand 点击时再识别。"""
        if self.ingest == "pending":
            return ("pending", 0)
        if self.ingest == "none":
            return ("ondemand", 0)
        n = text_count(self.ocr_text)
        return ("ready", n) if n else ("empty", 0)

    def as_rec(self):
        return {"path": self.path, "id": self.rid, "ocr_text": self.ocr_text or "",
                "origin_rect": self.origin_rect, "title": ""}

    def finished(self):
        """视图已收起、也没有待办（入库已回）→ 可以从登记表移除。"""
        return self.card is None and self.ingest != "pending"


# 登记表：path → CardModel。present_capture 在调用方线程同步登记（早于入库开始），
# capture_ingested 才一定找得到它。读写都持锁；视图字段只在主线程碰。
_MODELS = {}
_MODELS_LOCK = threading.Lock()
_MODEL_TTL = 1800.0


def _register(model):
    now = time.time()
    with _MODELS_LOCK:
        for k in [k for k, m in _MODELS.items()
                  if (m.finished() or now - m.created > _MODEL_TTL) and m.card is None]:
            _MODELS.pop(k, None)
        _MODELS[model.path] = model


def _lookup(path):
    if not path:
        return None
    with _MODELS_LOCK:
        return _MODELS.get(os.path.abspath(path))


def _forget_if_finished(model):
    with _MODELS_LOCK:
        if model.finished() and _MODELS.get(model.path) is model:
            _MODELS.pop(model.path, None)


def _settings():
    """直接读 config.json（load_config 会起 `defaults` 子进程，卡片要快）。"""
    try:
        import json
        from . import config
        raw = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    return normalize_settings(raw)


# app.py 注入：copy_text / copy_image / pin / annotate / discard / view_in_app …，入参均为 rec(dict)
CALLBACKS = {}


def _callback(key, rec):
    fn = CALLBACKS.get(key)
    if not fn:
        return False
    try:
        fn(rec)
        return True
    except Exception as e:
        print("[shotbox] quick access callback error:", key, e, flush=True)
        return False


# ============================================================
# 导出副本（拖出 / 存到桌面 / 存为…）——不碰 AppKit，任意线程可调
# ============================================================
EXPORT_KEEP_S = 7 * 86400.0   # 拖出去用过的副本留 7 天（拖进邮件草稿等可能还引用着文件）


def _exports_dir():
    from . import config
    return os.path.join(str(config.DATA), "exports")


def _prune_exports(directory, max_age=EXPORT_KEEP_S):
    try:
        now = time.time()
        for name in os.listdir(directory):
            p = os.path.join(directory, name)
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > max_age:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def export_copy(src, directory, epoch):
    """把 src 复制成 directory/「Shotbox 日期 时刻.扩展名」（重名加序号），登记为自家导出
    （被动监听目录里再看到它不重复入库）。返回新路径。"""
    from . import pipeline
    os.makedirs(directory, exist_ok=True)
    ext = os.path.splitext(src)[1].lower() or ".png"
    dest = unique_path(directory, export_basename(epoch), ext)
    pipeline.note_export(src)          # 先登记再落盘：watcher 看到新文件时一定已登记
    shutil.copy2(src, dest)
    return dest


def export_for_drag(src, epoch):
    d = _exports_dir()
    dest = export_copy(src, d, epoch)
    threading.Thread(target=_prune_exports, args=(d,), daemon=True).start()
    return dest


def save_to_desktop(src, epoch=None):
    """存到桌面（桌面多半就是被动监听目录：已登记为自家导出，不会重复入库）。"""
    epoch = epoch if epoch is not None else time.time()
    return export_copy(src, os.path.expanduser("~/Desktop"), epoch)


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


class PreExport:
    """拖出用的副本：卡片一出现就在后台导好（算 sha256 登记 + 复制大文件都不在主线程），
    拖拽开始时直接用；还没导好再同步兜底。卡片收起时，没交给过拖拽的那份删掉（从没离开过本机
    App，留着只占盘）。线程安全：get / discard 在主线程，导出在后台线程。"""

    def __init__(self, src, epoch, export=None):
        self._src, self._epoch = src, epoch
        self._export = export or export_for_drag
        self._lock = threading.Lock()
        self.state = "idle"        # idle → running → ready / failed
        self.path = None           # 后台导出的副本
        self.sync_path = None      # 后台还没好时同步兜底导出的副本
        self.handed = False        # 后台那份交给过拖拽（之后只由 7 天清理处理）
        self.abandon = False       # 后台那份已经没人要了（卡片收起 / 已同步兜底）

    def start(self):
        with self._lock:
            if self.state != "idle":
                return
            self.state = "running"
        threading.Thread(target=self._run, name="shotbox-qa-preexport", daemon=True).start()

    def _run(self):
        try:
            dest = self._export(self._src, self._epoch)
        except Exception as e:
            print("[shotbox] quick access pre-export failed:", e, flush=True)
            dest = None
        with self._lock:
            self.state = "ready" if dest else "failed"
            orphan = dest if (dest and self.abandon) else None
            self.path = None if orphan else dest
        if orphan:
            _remove_quiet(orphan)

    def get(self):
        """拖拽开始：→ 可拖出的副本路径。导出失败抛异常（调用方放弃这次拖拽）。"""
        with self._lock:
            if self.state == "ready" and self.path and os.path.exists(self.path):
                self.handed = True
                return self.path
            if self.sync_path and os.path.exists(self.sync_path):
                return self.sync_path
            if self.state in ("idle", "running"):
                self.abandon = True        # 后台那份跑完就删：这次用同步导出的
        dest = self._export(self._src, self._epoch)
        with self._lock:
            self.sync_path = dest
        return dest

    def discard(self):
        """卡片收起：后台那份若没交给过拖拽就删掉（还在导的，导完自己删）。"""
        with self._lock:
            self.abandon = True
            orphan = self.path if (self.state == "ready" and self.path and not self.handed) else None
            if orphan:
                self.path = None
        if orphan:
            _remove_quiet(orphan)


# ============================================================
# AppKit 部分（只在主线程）
# ============================================================
import objc  # noqa: E402
from AppKit import (  # noqa: E402
    NSPanel, NSView, NSColor, NSFont, NSScreen, NSEvent, NSImage, NSMenu, NSMenuItem,
    NSBezierPath, NSMakeRect, NSMakeSize, NSMakePoint, NSBackingStoreBuffered,
    NSTrackingArea, NSVisualEffectView, NSProgressIndicator, NSAnimationContext,
    NSAttributedString, NSFontAttributeName, NSForegroundColorAttributeName,
    NSParagraphStyleAttributeName, NSMutableParagraphStyle, NSGradient,
    NSDraggingItem, NSApplication, NSWorkspace, NSSavePanel, NSImageSymbolConfiguration,
    NSPointInRect, NSIntersectsRect, NSAppearanceNameAqua, NSAppearanceNameDarkAqua,
    NSGraphicsContext, NSCompositingOperationSourceOver, NSTextField,
)
from Foundation import NSObject, NSTimer, NSURL  # noqa: E402

from . import hotkey_hint, mainthread, notify  # noqa: E402

_BORDERLESS = 0
_NONACTIVATING = 1 << 7
_CB_ALL_SPACES = 1 << 0
_CB_STATIONARY = 1 << 4
_CB_IGNORES_CYCLE = 1 << 6
_CB_FULLSCREEN_AUX = 1 << 8
_LEVEL = 25                       # NSStatusWindowLevel：盖过钉图（Floating=3）
_TA_ENTERED_EXITED = 0x01
_TA_MOVED = 0x02
_TA_ACTIVE_ALWAYS = 0x80
_TA_IN_VISIBLE_RECT = 0x200
_DRAG_COPY = 1                    # NSDragOperationCopy
_MOD_CMD = 1 << 20
_KEY_ESC = 53
_RADIUS = 12.0
_THUMB_RADIUS = 7.0

T_IN, T_OUT, T_MOVE, T_FADE = 0.22, 0.18, 0.20, 0.14
COPIED_HOLD = 0.8

# 悬停期间 ⌘C 复制 / Esc 关闭：要让卡片临时成为 key（非激活面板，不激活 App），离开时交还键盘。
# 「离开后原前台 App 照常能打字」由 tests/e2e_qa_focus_handoff.py 在解锁真机上验证：
# 2026-10-05 连跑 3 次 PASS（拿 key 8 ms 内原 App 失 key、交还 20 ms 内复得、原 App 全程保持前台）。
# 再有吞字报告先把这里改回 False —— 宁可没有快捷键也不能吞用户打的字。
HOVER_KEYBOARD = True


def _rgb(r, g, b, a=1.0):
    return NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, a)


def _white(a):
    return NSColor.colorWithWhite_alpha_(1.0, a)


def _black(a):
    return NSColor.colorWithWhite_alpha_(0.0, a)


def _is_dark(view):
    try:
        best = view.effectiveAppearance().bestMatchFromAppearancesWithNames_(
            [NSAppearanceNameAqua, NSAppearanceNameDarkAqua])
        return best == NSAppearanceNameDarkAqua
    except Exception:
        return True


def _font(size, weight=0.0):
    try:
        return NSFont.systemFontOfSize_weight_(size, weight)
    except Exception:
        return NSFont.systemFontOfSize_(size)


_W_MEDIUM, _W_SEMIBOLD = 0.23, 0.3


def _attr(text, size, color, weight=0.0, mono_digits=False, center=False):
    f = (NSFont.monospacedDigitSystemFontOfSize_weight_(size, weight) if mono_digits
         else _font(size, weight))
    attrs = {NSFontAttributeName: f, NSForegroundColorAttributeName: color}
    if center:
        ps = NSMutableParagraphStyle.alloc().init()
        ps.setAlignment_(1)  # center
        attrs[NSParagraphStyleAttributeName] = ps
    return NSAttributedString.alloc().initWithString_attributes_(text or "", attrs)


def _symbol(name, size, color, weight=_W_SEMIBOLD):
    """SF Symbol 着色。color 可传列表：按层上色（如 checkmark.circle.fill = [勾, 圆]）。"""
    try:
        img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
        if img is None:
            return None
        cfg = NSImageSymbolConfiguration.configurationWithPointSize_weight_(size, weight)
        colors = list(color) if isinstance(color, (list, tuple)) else [color]
        cfg = cfg.configurationByApplyingConfiguration_(
            NSImageSymbolConfiguration.configurationWithPaletteColors_(colors))
        return img.imageWithSymbolConfiguration_(cfg)
    except Exception:
        return None


def _draw_symbol_centered(img, rect):
    if img is None:
        return
    s = img.size()
    x = rect.origin.x + (rect.size.width - s.width) / 2.0
    y = rect.origin.y + (rect.size.height - s.height) / 2.0
    img.drawInRect_fromRect_operation_fraction_(
        NSMakeRect(round(x * 2) / 2, round(y * 2) / 2, s.width, s.height),
        NSMakeRect(0, 0, 0, 0), NSCompositingOperationSourceOver, 1.0)


def _animate(duration, changes, done=None, curve="out"):
    """NSAnimationContext 包一层：curve out=缓出（滑入）/ in=缓入（滑出）/ io。"""
    try:
        from Quartz import (CAMediaTimingFunction, kCAMediaTimingFunctionEaseOut,
                            kCAMediaTimingFunctionEaseIn, kCAMediaTimingFunctionEaseInEaseOut)
        name = {"out": kCAMediaTimingFunctionEaseOut, "in": kCAMediaTimingFunctionEaseIn}.get(
            curve, kCAMediaTimingFunctionEaseInEaseOut)

        def _grp(ctx):
            ctx.setDuration_(duration)
            ctx.setTimingFunction_(CAMediaTimingFunction.functionWithName_(name))
            ctx.setAllowsImplicitAnimation_(True)
            changes()

        def _done():
            if done:
                try:
                    done()
                except Exception as e:
                    print("[shotbox] quick access anim done error:", e, flush=True)

        NSAnimationContext.runAnimationGroup_completionHandler_(_grp, _done)
    except Exception as e:
        print("[shotbox] quick access animate failed:", e, flush=True)
        try:
            changes()
        finally:
            if done:
                done()


# ---------------- 缩略图解码（后台线程，ImageIO）----------------
def _top_slice(Q, cg):
    """长图缩略图只留顶部（与缩略图区同比例），画进一张新位图再丢掉整条原图。
    不用 CGImageCreateWithImageInRect：它返回的子图保留着父图，20 屏长图的整条缩略图
    （几十 MB）会跟着卡片一直活着。"""
    tw, th = int(Q.CGImageGetWidth(cg)), int(Q.CGImageGetHeight(cg))
    ch = min(th, max(1, int(round(tw * THUMB_MAX_H / THUMB_W))))
    if ch >= th:
        return cg
    cs = Q.CGImageGetColorSpace(cg)
    if cs is None or Q.CGColorSpaceGetModel(cs) != Q.kCGColorSpaceModelRGB:
        cs = Q.CGColorSpaceCreateWithName(Q.kCGColorSpaceSRGB)
    ctx = Q.CGBitmapContextCreate(None, tw, ch, 8, 0, cs, Q.kCGImageAlphaPremultipliedLast)
    if ctx is None:
        return cg
    # CG 左下原点：整图往下挪 (th - ch)，顶部 ch 行正好落进画布
    Q.CGContextDrawImage(ctx, Q.CGRectMake(0, ch - th, tw, th), cg)
    return Q.CGBitmapContextCreateImage(ctx) or cg


def _decode(path, screens=None):
    """→ {"cg": CGImage, "px": (w, h), "backing": 1|2, "layout": thumb_layout(...)}；失败 None。
    只在调用方线程跑（不碰 AppKit 视图），PNG 全解码也不卡主线程。"""
    try:
        import Quartz as Q
        src = Q.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
        if src is None:
            return None
        props = Q.CGImageSourceCopyPropertiesAtIndex(src, 0, None) or {}
        pw = int(props.get(Q.kCGImagePropertyPixelWidth) or 0)
        ph = int(props.get(Q.kCGImagePropertyPixelHeight) or 0)
        if int(props.get(Q.kCGImagePropertyOrientation) or 1) in (5, 6, 7, 8):
            pw, ph = ph, pw
        if pw < 1 or ph < 1:
            return None
        dpi = float(props.get(Q.kCGImagePropertyDPIWidth) or 72.0)
        backing = 2.0 if dpi >= 140 else 1.0
        lay = thumb_layout(pw, ph, backing, screens)
        opts = {
            Q.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Q.kCGImageSourceCreateThumbnailWithTransform: True,
            Q.kCGImageSourceShouldCacheImmediately: True,
            Q.kCGImageSourceThumbnailMaxPixelSize: max(64, min(lay["fit_px"], 16384)),
        }
        cg = Q.CGImageSourceCreateThumbnailAtIndex(src, 0, opts)
        if cg is None:
            return None
        if lay["long"]:   # 只留顶部一块（与卡片缩略图区同比例）
            cg = _top_slice(Q, cg)
        return {"cg": cg, "px": (pw, ph), "backing": backing, "layout": lay}
    except Exception as e:
        print("[shotbox] quick access decode failed:", e, flush=True)
        return None


# ---------------- 视图 ----------------
class _QAPanel(NSPanel):
    """无边框非激活面板：只在悬停期间允许成为 key（⌘C / Esc），且绝不激活 App。"""

    def canBecomeKeyWindow(self):
        return bool(getattr(self, "_qa_key_ok", False))

    def canBecomeMainWindow(self):
        return False


class _Btn(NSView):
    """自绘按钮：kind="pill"（中间大按钮）/ "circle"（四角小按钮）。不抢焦点，首击即响应。"""

    @objc.python_method
    def setup(self, kind, title=None, symbol=None, action=None, tip=None):
        self._kind = kind
        self._title = title or ""
        self._symbol = symbol
        self._action = action
        self._enabled = True
        self._pressed = False
        if tip:
            self.setToolTip_(tip)
        try:
            self.setAccessibilityElement_(True)
            self.setAccessibilityRole_("AXButton")
            self.setAccessibilityLabel_(tip or title or "")
        except Exception:
            pass
        return self

    @objc.python_method
    def set_title(self, title, enabled=True):
        self._title = title
        self._enabled = bool(enabled)
        self.setNeedsDisplay_(True)

    def acceptsFirstMouse_(self, event):
        return True

    def isFlipped(self):
        return False

    def drawRect_(self, rect):
        b = self.bounds()
        if self._kind == "pill":
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(b.origin.x + 0.5, b.origin.y + 0.5, b.size.width - 1, b.size.height - 1),
                (b.size.height - 1) / 2.0, (b.size.height - 1) / 2.0)
            if self._enabled:
                (_white(0.78) if self._pressed else _white(0.96)).setFill()
                path.fill()
                fg = _black(0.86)
            else:                                   # 不可点（识别中…）：描边幽灵钮，一眼看出还没好
                _black(0.28).setFill()
                path.fill()
                _white(0.42).setStroke()
                path.setLineWidth_(1.0)
                path.stroke()
                fg = _white(0.82)
            s = _attr(self._title, 12.5, fg, _W_SEMIBOLD, center=True)
            sz = s.size()
            s.drawAtPoint_(NSMakePoint(b.origin.x + (b.size.width - sz.width) / 2.0,
                                       b.origin.y + (b.size.height - sz.height) / 2.0 + 0.5))
        else:
            inset = NSMakeRect(b.origin.x + 0.5, b.origin.y + 0.5,
                               b.size.width - 1.0, b.size.height - 1.0)
            path = NSBezierPath.bezierPathWithOvalInRect_(inset)
            _black(0.72 if self._pressed else 0.52).setFill()
            path.fill()
            _white(0.22).setStroke()
            path.setLineWidth_(0.5)
            path.stroke()
            _draw_symbol_centered(self._symbol, b)

    def mouseDown_(self, event):
        if not self._enabled:
            return
        self._pressed = True
        self.setNeedsDisplay_(True)

    def mouseDragged_(self, event):
        inside = NSPointInRect(self.convertPoint_fromView_(event.locationInWindow(), None),
                               self.bounds())
        if inside != self._pressed and self._enabled:
            self._pressed = inside
            self.setNeedsDisplay_(True)

    def mouseUp_(self, event):
        fire = self._pressed and self._enabled
        self._pressed = False
        self.setNeedsDisplay_(True)
        if fire and self._action:
            try:
                self._action()
            except Exception as e:
                print("[shotbox] quick access button error:", e, flush=True)


class _HoverView(NSView):
    """缩略图上的悬停层：压暗 + 两枚大按钮 + 四角小按钮；也承载「已复制」提示。
    空白处点击穿透给下面的缩略图视图（拖拽 / 双击 / 右键都在那边）。"""

    @objc.python_method
    def setup(self, card):
        self._card = card
        self._flash = None
        self.setWantsLayer_(True)
        self.layer().setBackgroundColor_(_black(0.40).CGColor())
        self.layer().setCornerRadius_(_THUMB_RADIUS)
        self.setAlphaValue_(0.0)
        b = self.bounds()
        w, h = b.size.width, b.size.height
        cs, ci = 22.0, 6.0
        sym = 10.0

        def corner(x, y, name, action, tip):
            v = _Btn.alloc().initWithFrame_(NSMakeRect(x, y, cs, cs))
            v.setup("circle", symbol=_symbol(name, sym, _white(1.0)), action=action, tip=tip)
            self.addSubview_(v)
            return v

        self._corners = [
            corner(ci, h - ci - cs, "xmark", card.on_close, "关闭"),
            corner(w - ci - cs, h - ci - cs, "pin.fill", card.on_pin, "钉到屏幕"),
            corner(ci, ci, "pencil", card.on_annotate, "标注"),
            corner(w - ci - cs, ci, "trash", card.on_discard, "丢弃"),
        ]
        self._copy = _Btn.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 28))
        self._copy.setup("pill", title="复制", action=card.on_copy, tip="复制图片（⌘C）")
        self._text = _Btn.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 28))
        self._text.setup("pill", title="复制文字", action=card.on_copy_text, tip="复制识别出的文字")
        self.addSubview_(self._copy)
        self.addSubview_(self._text)
        self.refresh()
        return self

    @objc.python_method
    def refresh(self):
        """按文字状态摆两枚大按钮（识别中 / N 字 / 无字隐藏 / 点击时再识别）。"""
        if self._card is None:
            return
        st, n = self._card.model.text_state()
        b = self.bounds()
        w, h = b.size.width, b.size.height
        pill_h, gap = 28.0, 8.0
        show_text = st != "empty"
        if st == "pending":
            self._text.set_title("识别中…", enabled=False)
        elif st == "ready":
            self._text.set_title("复制文字 · %d 字" % n, enabled=True)
        else:
            self._text.set_title("复制文字", enabled=True)
        self._text.setHidden_(not show_text)

        def pill_w(title):
            return max(92.0, _attr(title, 12.5, _black(1), _W_SEMIBOLD).size().width + 30.0)

        cw = pill_w("复制")
        tw = pill_w(self._text._title) if show_text else 0.0
        width = max(cw, tw)
        rows = 2 if show_text else 1
        total = rows * pill_h + (rows - 1) * gap
        y0 = (h - total) / 2.0
        x = round((w - width) / 2.0)
        if show_text:
            self._text.setFrame_(NSMakeRect(x, round(y0), width, pill_h))
            self._copy.setFrame_(NSMakeRect(x, round(y0 + pill_h + gap), width, pill_h))
        else:
            self._copy.setFrame_(NSMakeRect(x, round(y0), width, pill_h))
        self._copy.setHidden_(self._flash is not None)
        self._text.setHidden_(self._flash is not None or not show_text)
        for c in self._corners:
            c.setHidden_(self._flash is not None)
        self.setNeedsDisplay_(True)

    @objc.python_method
    def flash(self, text):
        self._flash = text
        self.refresh()
        self.setAlphaValue_(1.0)

    def drawRect_(self, rect):
        if not self._flash:
            return
        b = self.bounds()
        s = _attr(self._flash, 13.5, _white(1.0), _W_SEMIBOLD)
        icon = _symbol("checkmark.circle.fill", 15, [_white(1.0), _rgb(0.20, 0.78, 0.40)])
        sz = s.size()
        iw = 18.0 if icon is not None else 0.0
        bw, bh = sz.width + iw + 30.0, 32.0
        r = NSMakeRect((b.size.width - bw) / 2.0, (b.size.height - bh) / 2.0, bw, bh)
        _black(0.55).setFill()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, bh / 2, bh / 2).fill()
        x = r.origin.x + 14.0
        if icon is not None:
            _draw_symbol_centered(icon, NSMakeRect(x, r.origin.y, 16, bh))
            x += iw
        s.drawAtPoint_(NSMakePoint(x, r.origin.y + (bh - sz.height) / 2.0 + 0.5))

    def hitTest_(self, point):
        if self.alphaValue() < 0.5 or self._flash:
            return None
        v = objc.super(_HoverView, self).hitTest_(point)
        return None if v is self else v


class _ThumbView(NSView, protocols=[objc.protocolNamed("NSDraggingSource")]):
    """缩略图：画图、长图角标；拖出 = 文件副本（只许复制）；双击 = 标注；右键菜单。"""

    @objc.python_method
    def setup(self, card, image, layout, long_text):
        self._card = card
        self._image = image
        self._layout = layout
        self._long_text = long_text
        self._down = None
        self._dragging = False
        return self

    def acceptsFirstMouse_(self, event):
        return True

    def drawRect_(self, rect):
        b = self.bounds()
        dark = _is_dark(self)
        clip = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            b, _THUMB_RADIUS, _THUMB_RADIUS)
        NSGraphicsContext.saveGraphicsState()
        clip.addClip()
        (_white(0.05) if dark else _black(0.045)).setFill()
        NSBezierPath.fillRect_(b)
        if self._image is not None:
            x, y, w, h = self._layout["draw"]
            try:
                NSGraphicsContext.currentContext().setImageInterpolation_(3)  # high
            except Exception:
                pass
            self._image.drawInRect_fromRect_operation_fraction_(
                NSMakeRect(x, y, w, h), NSMakeRect(0, 0, 0, 0),
                NSCompositingOperationSourceOver, 1.0)
        if self._layout.get("long"):
            g = NSGradient.alloc().initWithStartingColor_endingColor_(_black(0.0), _black(0.38))
            g.drawInRect_angle_(NSMakeRect(0, 0, b.size.width, 40), 270.0)
            s = _attr(self._long_text, 10.5, _white(1.0), _W_SEMIBOLD)
            sz = s.size()
            r = NSMakeRect(7, 7, sz.width + 14, 18)
            _black(0.58).setFill()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, 9, 9).fill()
            s.drawAtPoint_(NSMakePoint(r.origin.x + 7, r.origin.y + (18 - sz.height) / 2 + 0.5))
        NSGraphicsContext.restoreGraphicsState()
        # 细内描边：白底截图也和卡片底色分得开
        inner = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(0.25, 0.25, b.size.width - 0.5, b.size.height - 0.5),
            _THUMB_RADIUS, _THUMB_RADIUS)
        inner.setLineWidth_(0.5)
        (_white(0.10) if dark else _black(0.10)).setStroke()
        inner.stroke()

    # —— 鼠标 ——
    def mouseDown_(self, event):
        if self._card is None:
            return
        self._down = event.locationInWindow()
        self._dragging = False
        if event.clickCount() >= 2:
            self._down = None
            self._card.on_annotate()

    def mouseDragged_(self, event):
        if self._down is None or self._dragging or self._card is None:
            return
        p = event.locationInWindow()
        if abs(p.x - self._down.x) < 4 and abs(p.y - self._down.y) < 4:
            return
        self._dragging = True
        self._card.begin_drag(self, event)

    def mouseUp_(self, event):
        self._down = None

    def menuForEvent_(self, event):
        return self._card.context_menu() if self._card is not None else None

    # —— NSDraggingSource ——
    def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
        return _DRAG_COPY      # 只许复制：绝不让访达把副本（更别说库里原图）移走

    def ignoreModifierKeysForDraggingSession_(self, session):
        return True            # ⌘ 拖也不变成「移动」

    def draggingSession_endedAtPoint_operation_(self, session, point, operation):
        self._dragging = False
        if self._card is not None:          # 拖拽途中卡片可能已被挤掉收起
            self._card.drag_ended(int(operation))


class _StatusView(NSView):
    """卡片下沿：左「存入中…」/「✓ 已存 · 可搜索」，右像素尺寸。"""

    @objc.python_method
    def setup(self, card):
        self._card = card
        self._spinner = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(11, 8, 12, 12))
        self._spinner.setStyle_(1)            # spinning
        self._spinner.setControlSize_(2)      # mini
        self._spinner.setDisplayedWhenStopped_(False)
        self.addSubview_(self._spinner)
        self.refresh()
        return self

    @objc.python_method
    def refresh(self):
        if self._card is None:
            return
        if self._card.model.ingest == "pending":
            self._spinner.startAnimation_(None)
        else:
            self._spinner.stopAnimation_(None)
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        if self._card is None:
            return
        b = self.bounds()
        m = self._card.model
        x = 11.0
        if m.ingest == "pending":
            text, x = "存入中…", 29.0
        elif m.ingest == "done":
            icon = _symbol("checkmark.circle.fill", 11, [_white(1.0), _rgb(0.20, 0.74, 0.40)])
            _draw_symbol_centered(icon, NSMakeRect(x, 0, 13, b.size.height))
            text, x = "已存 · 可搜索", 29.0
        else:
            text = "未存入图库"
        s = _attr(text, 11, NSColor.secondaryLabelColor(), _W_MEDIUM)
        sz = s.size()
        s.drawAtPoint_(NSMakePoint(x, (b.size.height - sz.height) / 2.0))
        dims = self._card.dims_text
        if dims:
            d = _attr(dims, 10.5, NSColor.tertiaryLabelColor(), 0.0, mono_digits=True)
            dsz = d.size()
            d.drawAtPoint_(NSMakePoint(b.size.width - dsz.width - 11.0,
                                       (b.size.height - dsz.height) / 2.0))


class _CardRoot(NSView):
    """卡片根视图：材质底 + 圆角细边；悬停追踪；悬停期间 ⌘C 复制 / Esc 关闭。"""

    @objc.python_method
    def setup(self, item):
        self._item = item
        self.setWantsLayer_(True)
        self.layer().setCornerRadius_(_RADIUS)
        self.layer().setMasksToBounds_(True)
        self.layer().setBorderWidth_(0.5)
        self._apply_colors()
        ta = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), _TA_ENTERED_EXITED | _TA_MOVED | _TA_ACTIVE_ALWAYS | _TA_IN_VISIBLE_RECT,
            self, None)
        self.addTrackingArea_(ta)
        return self

    @objc.python_method
    def _apply_colors(self):
        dark = _is_dark(self)
        self.layer().setBorderColor_((_white(0.16) if dark else _black(0.13)).CGColor())

    def viewDidChangeEffectiveAppearance(self):
        try:
            self._apply_colors()
            for v in self.subviews():
                v.setNeedsDisplay_(True)
        except Exception:
            pass

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    # 收起后 _item 会被置空（断环），面板摘下前仍可能收到事件：一律先判空
    def mouseEntered_(self, event):
        if self._item is not None:
            self._item.on_hover(True)

    def mouseExited_(self, event):
        if self._item is not None:
            self._item.on_hover(False)

    def mouseMoved_(self, event):
        if self._item is not None:
            self._item.on_mouse_moved()

    def performKeyEquivalent_(self, event):
        try:
            chars = (event.charactersIgnoringModifiers() or "").lower()
            if (event.modifierFlags() & _MOD_CMD) and chars == "c" and self._item is not None:
                self._item.on_copy()
                return True
        except Exception:
            pass
        return objc.super(_CardRoot, self).performKeyEquivalent_(event)

    def keyDown_(self, event):
        if self._item is None:
            return
        if event.keyCode() == _KEY_ESC:
            self._item.on_close()
            return
        # 其它键：卡片不是打字的地方 —— 立刻把键盘交还前台 App（这一下不往外冒，免得系统嘟一声）
        self._item.release_key()


def _make_panel(rect):
    panel = _QAPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, _BORDERLESS | _NONACTIVATING, NSBackingStoreBuffered, False)
    panel._qa_key_ok = False
    panel.setFloatingPanel_(True)   # 必须在 setLevel_ 之前：它会把层级重置成 3
    panel.setLevel_(_LEVEL)
    panel.setOpaque_(False)
    panel.setBackgroundColor_(NSColor.clearColor())
    panel.setHasShadow_(True)
    panel.setHidesOnDeactivate_(False)
    panel.setReleasedWhenClosed_(False)
    panel.setMovable_(False)                 # 拖缩略图是拖文件，不是拖窗口
    panel.setBecomesKeyOnlyIfNeeded_(False)
    panel.setWorksWhenModal_(True)
    panel.setAcceptsMouseMovedEvents_(True)
    try:
        panel.setAnimationBehavior_(2)       # NSWindowAnimationBehaviorNone：动画我们自己做
        panel.setCollectionBehavior_(_CB_ALL_SPACES | _CB_FULLSCREEN_AUX | _CB_IGNORES_CYCLE)
    except Exception:
        pass
    return panel


def _material_view(frame):
    ev = NSVisualEffectView.alloc().initWithFrame_(frame)
    ev.setMaterial_(6)          # popover：深浅色都自适应
    ev.setBlendingMode_(0)      # behindWindow
    ev.setState_(1)             # active（App 不激活也保持材质）
    ev.setAutoresizingMask_(18)
    return ev


def _invalidate_shadow(panel):
    try:
        panel.invalidateShadow()
    except Exception:
        pass


# ---------------- 堆叠管理 ----------------
_STACKS = {}     # screen key → [item, ...]（最新在前）


def _screen_key(screen):
    f = screen.frame()
    return (round(f.origin.x), round(f.origin.y), round(f.size.width), round(f.size.height))


def _pick_screen(origin_rect=None):
    screens = list(NSScreen.screens() or [])
    if not screens:
        return None
    if origin_rect:
        x, y, w, h = origin_rect
        c = NSMakePoint(x + w / 2.0, y + h / 2.0)
        for s in screens:
            if NSPointInRect(c, s.frame()):
                return s
    m = NSEvent.mouseLocation()
    for s in screens:
        f = s.frame()
        if f.origin.x <= m.x <= f.origin.x + f.size.width and \
                f.origin.y <= m.y <= f.origin.y + f.size.height:
            return s
    return NSScreen.mainScreen() or screens[0]


def _relayout(key, animate=True, skip=None):
    items = [it for it in _STACKS.get(key, []) if it.alive]
    _STACKS[key] = items
    if not items:
        return
    vf = items[0].vf
    n = visible_count(vf[3], [it.height for it in items])
    for it in items[n:]:
        it.close(reason="overflow")
    items = items[:n]
    _STACKS[key] = items
    origins = stack_origins(vf, [it.height for it in items], items[0].position)
    for it, (x, y) in zip(items, origins):
        if it is not skip:
            it.move_to(x, y, animate)


class _Item(NSObject):
    """卡片 / 文字提示的共用骨架：面板、进出动画、堆叠、自动收起、悬停与键盘。"""

    @objc.python_method
    def _base_init(self, screen, height, position, autoclose):
        self.alive = True
        self.panel = None
        self.root = None
        self.height = float(height)
        self.position = position
        self.autoclose = float(autoclose)
        f = screen.visibleFrame()
        self.vf = (f.origin.x, f.origin.y, f.size.width, f.size.height)
        self.screen_key = _screen_key(screen)
        self._timer = None
        self._hover = False
        self._key_taken = False
        self._prev_key = None
        self._target = None
        self._mouse_at_show = None
        self._busy = False          # 「已复制」停留期间：不再响应悬停计时

    # —— 面板 ——
    @objc.python_method
    def _open_panel(self, build_content):
        stack = _STACKS.setdefault(self.screen_key, [])
        stack.insert(0, self)
        origins = stack_origins(self.vf, [self.height], self.position)
        x, y = origins[0]
        self._target = (x, y)
        start = self._offscreen_x(x)
        panel = _make_panel(NSMakeRect(start, y, CARD_W, self.height))
        root = _CardRoot.alloc().initWithFrame_(NSMakeRect(0, 0, CARD_W, self.height))
        root.setup(self)
        root.addSubview_(_material_view(root.bounds()))
        build_content(root)
        panel.setContentView_(root)
        panel.setAlphaValue_(0.0)
        self.panel, self.root = panel, root
        self._mouse_at_show = NSEvent.mouseLocation()
        panel.orderFrontRegardless()
        _relayout(self.screen_key, animate=True, skip=self)   # 其它卡片上移；超出上限的最旧一张收起
        target = NSMakeRect(x, y, CARD_W, self.height)

        def _in():
            panel.animator().setFrame_display_(target, True)
            panel.animator().setAlphaValue_(1.0)

        # 完成回调只抓面板、不抓 self：锁屏 / 显示器睡眠时 Core Animation 不出帧，回调迟迟不来，
        # 抓着 self 就会把整张卡片一直留在内存里
        _animate(T_IN, _in, done=lambda: _invalidate_shadow(panel), curve="out")
        self._settle_later(T_IN)
        self._arm_timer()

    @objc.python_method
    def _after_in(self):
        if self.panel is not None:
            _invalidate_shadow(self.panel)

    @objc.python_method
    def _offscreen_x(self, x):
        """滑入起点：屏幕边外。那一侧紧挨着别的屏时改为短距离滑入（免得在邻屏上一闪）。"""
        vx, vy, vw, vh = self.vf
        far = (vx + vw + 6.0) if self.position == "right" else (vx - CARD_W - 6.0)
        probe = NSMakeRect(far, vy + 1, CARD_W, 10)
        for s in NSScreen.screens() or []:
            if _screen_key(s) != self.screen_key and NSIntersectsRect(probe, s.frame()):
                return x + (48.0 if self.position == "right" else -48.0)
        return far

    @objc.python_method
    def move_to(self, x, y, animate=True):
        if self.panel is None or not self.alive:
            return
        self._target = (x, y)
        r = NSMakeRect(x, y, CARD_W, self.height)
        if not animate:
            self.panel.setFrame_display_(r, True)
            return
        panel = self.panel
        _animate(T_MOVE, lambda: panel.animator().setFrame_display_(r, True), curve="io")
        self._settle_later(T_MOVE)

    # —— 动画兜底：显示器睡眠 / 锁屏时 Core Animation 不出帧，窗口动画停在起点不走完
    #    （实测：卡片一直停在屏幕外）。到点直接把窗口放到目标位置、不透明；收起的直接摘下。
    @objc.python_method
    def _settle_later(self, duration):
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            duration + 0.12, self, "settle:", None, False)

    def settle_(self, timer):
        panel = self.panel
        if not self.alive or panel is None or self._target is None:
            return
        x, y = self._target
        f = panel.frame()
        if abs(f.origin.x - x) > 0.5 or abs(f.origin.y - y) > 0.5:
            panel.setFrame_display_(NSMakeRect(x, y, CARD_W, self.height), True)
        if panel.alphaValue() < 0.99:
            panel.setAlphaValue_(1.0)
        self._after_in()

    def orderOutLater_(self, timer):
        try:
            timer.userInfo().orderOut_(None)
        except Exception:
            pass
        self._teardown()

    @objc.python_method
    def close(self, reason="close", animate=True):
        if not self.alive:
            return
        self.alive = False
        self._cancel_timer()
        self.release_key()          # 先还键盘，再做 0.18 s 的滑出
        panel = self.panel
        self.panel = None
        try:
            if self in _STACKS.get(self.screen_key, []):
                _STACKS[self.screen_key].remove(self)
        except Exception:
            pass
        self._on_closed()
        if panel is None:
            self._teardown()
        else:
            panel._qa_key_ok = False
            if not animate:
                panel.orderOut_(None)
                self._teardown()
            else:
                f = panel.frame()
                if reason == "dropped":
                    to = f
                else:
                    tx = self._offscreen_x(f.origin.x)
                    to = NSMakeRect(tx, f.origin.y, f.size.width, f.size.height)

                def _out():
                    panel.animator().setFrame_display_(to, True)
                    panel.animator().setAlphaValue_(0.0)

                wself = objc.WeakRef(self)    # 同上：动画回调不强引用卡片

                def _gone():
                    panel.orderOut_(None)
                    me = wself()
                    if me is not None:
                        me._teardown()

                _animate(T_OUT, _out, done=_gone, curve="in")
                NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    T_OUT + 0.12, self, "orderOutLater:", panel, False)
        if reason != "overflow":    # 超上限被挤掉的：外层 _relayout 正在排，别重入
            _relayout(self.screen_key, animate=True)

    @objc.python_method
    def _on_closed(self):
        pass

    @objc.python_method
    def _teardown(self):
        """面板已摘下：断开挂在 ObjC 对象上的 Python 属性互相引用形成的环（控制器 ↔ 根视图 /
        缩略图 / 悬停层 / 状态行 / 按钮回调）。PyObjC 回收不了这种环，不断开的话每张卡片连同
        解码图都永远留在内存里。只在 orderOut 之后调（滑出动画期间视图还要画），幂等。"""
        if getattr(self, "_torn", False):
            return
        self._torn = True
        self._cancel_timer()
        self._prev_key = None
        root, self.root = self.root, None
        if root is not None:
            root._item = None
            for ta in list(root.trackingAreas() or []):
                root.removeTrackingArea_(ta)
        try:
            self._detach()
        except Exception as e:
            print("[shotbox] quick access teardown failed:", e, flush=True)

    @objc.python_method
    def _detach(self):
        pass

    # —— 自动收起 ——
    @objc.python_method
    def _arm_timer(self, seconds=None):
        self._cancel_timer()
        sec = self.autoclose if seconds is None else seconds
        if not sec or sec <= 0 or not self.alive:
            return
        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            sec, self, "autoclose:", None, False)

    @objc.python_method
    def _cancel_timer(self):
        try:
            if self._timer is not None:
                self._timer.invalidate()
        except Exception:
            pass
        self._timer = None

    def autoclose_(self, timer):
        self._timer = None
        if self._hover:
            return
        self.close(reason="timeout")

    # —— 悬停与键盘 ——
    @objc.python_method
    def on_hover(self, inside):
        self._hover = bool(inside)
        if not inside:
            self.release_key()
        if self._busy or not self.alive:
            return
        if inside:
            self._cancel_timer()
        else:
            self._arm_timer()
        self._hover_changed(inside)

    @objc.python_method
    def _hover_changed(self, inside):
        pass

    @objc.python_method
    def on_mouse_moved(self):
        """真有鼠标移动才拿键盘焦点：卡片滑到静止的光标下面时不抢用户正在打的字。"""
        if not HOVER_KEYBOARD or not self._hover or self._key_taken or self.panel is None:
            return
        m = NSEvent.mouseLocation()
        s = self._mouse_at_show
        if s is not None and abs(m.x - s.x) < 2 and abs(m.y - s.y) < 2:
            return
        self._mouse_at_show = None
        self.take_key()

    @objc.python_method
    def take_key(self):
        panel = self.panel
        if panel is None or hotkey_hint.popup_is_open():
            return
        try:
            app = NSApplication.sharedApplication()
            self._prev_key = app.keyWindow() if app.isActive() else None
            panel._qa_key_ok = True
            panel.makeKeyWindow()
            panel.makeFirstResponder_(self.root)
            self._key_taken = True
        except Exception as e:
            print("[shotbox] quick access take key failed:", e, flush=True)

    @objc.python_method
    def release_key(self):
        """离开卡片：把键盘还给原前台 App（不激活任何 App）。"""
        panel = self.panel
        if panel is None or not self._key_taken:
            return
        self._key_taken = False
        panel._qa_key_ok = False
        try:
            if not panel.isKeyWindow():
                return
            prev, self._prev_key = self._prev_key, None
            if prev is not None and NSApplication.sharedApplication().isActive() and prev.isVisible():
                prev.makeKeyWindow()
            else:
                # 非激活面板交还键盘：从窗口服务器摘下再放回（不 makeKey），
                # key 焦点回到前台 App 自己的 key 窗口。同一轮 runloop 内完成，不闪。
                panel.orderOut_(None)
                panel.orderFrontRegardless()
        except Exception as e:
            print("[shotbox] quick access release key failed:", e, flush=True)

    @objc.python_method
    def on_close(self):
        self.close()

    @objc.python_method
    def on_copy(self):
        pass


_LIVE = set()


class _Toast(_Item):
    """纯文字提示（旧 overlay.show 的新样式）：与卡片同材质、同堆叠。"""

    @objc.python_method
    def present(self, text):
        screen = _pick_screen()
        if screen is None:
            raise RuntimeError("no screen")
        st = _settings()
        ps = NSMutableParagraphStyle.alloc().init()
        ps.setLineSpacing_(2.0)
        self._text = NSAttributedString.alloc().initWithString_attributes_(text, {
            NSFontAttributeName: _font(13, _W_MEDIUM),
            NSForegroundColorAttributeName: NSColor.labelColor(),
            NSParagraphStyleAttributeName: ps,
        })
        tw = TOAST_W - 28.0
        r = self._text.boundingRectWithSize_options_(NSMakeSize(tw, 400), 1 | 2)  # 多行
        h = max(44.0, math.ceil(r.size.height) + 24.0)
        secs = min(7.0, max(2.5, 2.0 + len(text) / 14.0))
        self._base_init(screen, h, st["qa_position"], secs)
        _LIVE.add(self)

        def build(root):
            f = NSTextField.wrappingLabelWithString_(text)
            f.setAttributedStringValue_(self._text)
            f.setFrame_(NSMakeRect(14, 12, tw, h - 24))
            f.setSelectable_(False)
            root.addSubview_(f)

        self._open_panel(build)

    @objc.python_method
    def take_key(self):
        pass                        # 文字提示不接键盘

    @objc.python_method
    def _on_closed(self):
        _LIVE.discard(self)


class _Card(_Item):
    """截后卡片控制器。"""

    _own_shot = False           # present_capture（自有快门）置 True

    @objc.python_method
    def present(self, model, prep):
        self.model = model
        self.prep = prep
        screen = _pick_screen(model.origin_rect)
        if screen is None:
            raise RuntimeError("no screen")
        st = _settings()
        lay = prep["layout"] if prep else thumb_layout(CARD_W, THUMB_MIN_H)
        area_h = lay["area_h"]
        # 快捷键引导：只有截后卡片（自有快门）可能带，且每台只一次
        hint = hotkey_hint.claim_row() if self._own_shot else None
        row_h = hotkey_hint.measure_row(hint, CARD_W)["height"] if hint else 0.0
        autoclose = st["qa_autoclose_sec"]
        if hint:
            autoclose = hotkey_hint.card_autoclose(autoclose)
        self._popup_open = False
        self.hint_row = None
        self._base_init(screen, card_height(area_h, row_h), st["qa_position"], autoclose)
        image = None
        if prep is not None:
            x, y, w, h = lay["draw"]
            image = NSImage.alloc().initWithCGImage_size_(prep["cg"], NSMakeSize(w, h))
            pw, ph = prep["px"]
            self.dims_text = "%d × %d" % (pw, ph)
            scr = model.screens
            if lay["long"] and scr is None:
                scr = estimate_screens(ph, prep["backing"], self.vf[3])
            long_text = long_label(scr)
        else:
            self.dims_text = ""
            long_text = ""
        self.drag_image = image
        model.card = self
        _LIVE.add(self)

        def build(root):
            tf = NSMakeRect(PAD, row_h + STATUS_H, THUMB_W, area_h)
            self.thumb = _ThumbView.alloc().initWithFrame_(tf)
            self.thumb.setup(self, image, lay, long_text)
            root.addSubview_(self.thumb)
            self.hover = _HoverView.alloc().initWithFrame_(tf)
            self.hover.setup(self)
            root.addSubview_(self.hover)
            self.status = _StatusView.alloc().initWithFrame_(NSMakeRect(0, row_h, CARD_W, STATUS_H))
            self.status.setup(self)
            root.addSubview_(self.status)
            if hint:
                self.hint_row = hotkey_hint.ShotboxHintRow.alloc().initWithFrame_(
                    NSMakeRect(0, 0, CARD_W, row_h))
                self.hint_row.setup(hint, self.on_change_hotkey)
                root.addSubview_(self.hint_row)

        self._open_panel(build)
        if hint:
            hotkey_hint.mark_shown()
        # 拖出用的副本在后台先导好：拖拽开始时主线程不再算 sha256、不复制大文件
        self._pre = PreExport(model.path, model.epoch)
        self._pre.start()

    # —— 快捷键引导 ——
    @objc.python_method
    def on_change_hotkey(self):
        if not self.alive or self.panel is None:
            return
        f = self.panel.frame()
        self.release_key()
        self._cancel_timer()
        self._popup_open = True
        try:
            hotkey_hint.open_popup(
                (f.origin.x, f.origin.y, f.size.width, f.size.height), self.vf, self.position,
                on_close=self._popup_closed, on_changed=self._hotkey_changed)
        except Exception as e:
            print("[shotbox] hotkey hint popup failed:", e, flush=True)
            self._popup_closed()

    @objc.python_method
    def _popup_closed(self):
        self._popup_open = False
        if self.alive and not self._hover:
            self._arm_timer()

    @objc.python_method
    def _hotkey_changed(self, label):
        if self.alive and self.hint_row is not None:
            self.hint_row.set_label(label)

    def autoclose_(self, timer):
        self._timer = None
        if self._hover or getattr(self, "_popup_open", False):
            return
        self.close(reason="timeout")

    # —— 状态刷新 ——
    @objc.python_method
    def refresh(self):
        if not self.alive:
            return
        try:
            self.status.refresh()
            self.hover.refresh()
        except Exception as e:
            print("[shotbox] quick access refresh failed:", e, flush=True)

    @objc.python_method
    def _hover_changed(self, inside):
        hv = self.hover
        _animate(T_FADE, lambda: hv.animator().setAlphaValue_(1.0 if inside else 0.0), curve="io")

    @objc.python_method
    def _on_closed(self):
        _LIVE.discard(self)
        m = self.model
        m.card = None
        _forget_if_finished(m)

    @objc.python_method
    def _detach(self):
        thumb, hover, status = (getattr(self, k, None) for k in ("thumb", "hover", "status"))
        self.thumb = self.hover = self.status = None
        row, self.hint_row = getattr(self, "hint_row", None), None
        if row is not None:
            row.link._action = None
        if thumb is not None:
            thumb._card = None
            thumb._image = None
        if hover is not None:
            btns = list(getattr(hover, "_corners", None) or [])
            btns += [getattr(hover, "_copy", None), getattr(hover, "_text", None)]
            for b in btns:
                if b is not None:
                    b._action = None          # 绑定方法 → 卡片
            hover._card = None
        if status is not None:
            status._card = None
        self.drag_image = None
        self.prep = None                      # 解码好的 CGImage
        pre = getattr(self, "_pre", None)
        if pre is not None:
            pre.discard()                     # 没拖出去用过的预导出副本删掉

    # —— 动作 ——
    @objc.python_method
    def _rec(self):
        return self.model.as_rec()

    @objc.python_method
    def _done_with_flash(self, text):
        """「已复制」在卡片上停留约 0.8 s 再收起。"""
        if not self.alive or self.hover is None:   # 菜单开着时卡片已收起：动作照做，不再闪提示
            return
        self._busy = True
        self._cancel_timer()
        self.release_key()
        self.hover.flash(text)
        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            COPIED_HOLD, self, "flashDone:", None, False)

    def flashDone_(self, timer):
        self._timer = None
        self.close(reason="done")

    @objc.python_method
    def on_close(self):
        self.close()

    @objc.python_method
    def on_copy(self):
        if self._busy:
            return
        if _callback("copy_image", self._rec()):
            self._done_with_flash("已复制")

    @objc.python_method
    def on_copy_text(self):
        if self._busy:
            return
        st, n = self.model.text_state()
        if st == "pending" or st == "empty":
            return
        if st == "ondemand":                    # 没入库：点击时按需识别，结果由 app 提示
            _callback("copy_text", self._rec())
            self.close(reason="done")
            return
        if _callback("copy_text", self._rec()):
            self._done_with_flash("已复制 %d 字" % n)

    @objc.python_method
    def on_pin(self):
        _callback("pin", self._rec())
        self.close(reason="done")

    @objc.python_method
    def on_annotate(self):
        _callback("annotate", self._rec())
        self.close(reason="done")

    @objc.python_method
    def on_discard(self):
        _discard(self.model)
        self.close(reason="done")

    @objc.python_method
    def on_save_desktop(self):
        try:
            save_to_desktop(self.model.path, self.model.epoch)
            self._done_with_flash("已存到桌面")
        except Exception as e:
            print("[shotbox] save to desktop failed:", e, flush=True)
            show("没能存到桌面")

    @objc.python_method
    def on_save_as(self):
        _save_as(self.model.path, self.model.epoch)
        self.close(reason="done")

    @objc.python_method
    def on_reveal(self):
        from . import actions
        actions.reveal(self.model.path)
        self.close(reason="done")

    @objc.python_method
    def on_view_in_app(self):
        _callback("view_in_app", self._rec())
        self.close(reason="done")

    # —— 拖出 ——
    @objc.python_method
    def begin_drag(self, view, event):
        try:
            pre = getattr(self, "_pre", None)
            dest = pre.get() if pre is not None else export_for_drag(self.model.path, self.model.epoch)
        except Exception as e:
            print("[shotbox] export for drag failed:", e, flush=True)
            return
        self._cancel_timer()
        item = NSDraggingItem.alloc().initWithPasteboardWriter_(NSURL.fileURLWithPath_(dest))
        x, y, w, h = view._layout["draw"]
        img = self.drag_image or NSWorkspace.sharedWorkspace().iconForFile_(dest)
        item.setDraggingFrame_contents_(NSMakeRect(x, y, w, h), img)
        view.beginDraggingSessionWithItems_event_source_([item], event, view)

    @objc.python_method
    def drag_ended(self, operation):
        if operation:              # 放下成功（Copy）→ 收起
            self.close(reason="dropped")
        elif self.alive and not self._hover:
            self._arm_timer()

    # —— 右键菜单 ——
    @objc.python_method
    def context_menu(self):
        st, n = self.model.text_state()
        has_id = bool(self.model.rid)
        text_title = {"ready": "复制文字 · %d 字" % n, "pending": "复制文字（识别中…）"}.get(st, "复制文字")
        spec = [
            ("复制", "menuCopy:", True),
            (text_title, "menuCopyText:", st in ("ready", "ondemand")),
            ("标注", "menuAnnotate:", True),
            ("钉到屏幕", "menuPin:", True),
            None,
            ("存到桌面", "menuSaveDesktop:", True),
            ("存为…", "menuSaveAs:", True),
            ("在访达中显示", "menuReveal:", True),
            ("在 Shotbox 中查看", "menuView:", has_id),
            None,
            ("丢弃", "menuDiscard:", True),
        ]
        menu = NSMenu.alloc().initWithTitle_("")
        menu.setAutoenablesItems_(False)
        for row in spec:
            if row is None:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            title, sel, enabled = row
            mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, "")
            mi.setTarget_(self)
            mi.setEnabled_(bool(enabled))
            menu.addItem_(mi)
        return menu

    def menuCopy_(self, sender):
        self.on_copy()

    def menuCopyText_(self, sender):
        self.on_copy_text()

    def menuAnnotate_(self, sender):
        self.on_annotate()

    def menuPin_(self, sender):
        self.on_pin()

    def menuSaveDesktop_(self, sender):
        self.on_save_desktop()

    def menuSaveAs_(self, sender):
        self.on_save_as()

    def menuReveal_(self, sender):
        self.on_reveal()

    def menuView_(self, sender):
        self.on_view_in_app()

    def menuDiscard_(self, sender):
        self.on_discard()


# ---------------- 丢弃 / 存为 ----------------
def _discard(model):
    """入库前点丢弃：记下、等 capture_ingested 再按 id 丢（不和入库线程抢文件）。"""
    act = model.request_discard()
    if act == "now":
        _callback("discard", model.as_rec())
    if act in ("now", "deferred"):
        show("已丢弃 · 可在回收站找回" if (model.rid or act == "deferred") else "已丢弃")


def _save_as(src, epoch):
    try:
        app = NSApplication.sharedApplication()
        prev = NSWorkspace.sharedWorkspace().frontmostApplication()
        ext = os.path.splitext(src)[1].lower() or ".png"
        sp = NSSavePanel.savePanel()
        sp.setNameFieldStringValue_(export_basename(epoch) + ext)
        sp.setCanCreateDirectories_(True)
        sp.setExtensionHidden_(False)
        try:
            from UniformTypeIdentifiers import UTType
            t = UTType.typeWithFilenameExtension_(ext.lstrip("."))
            if t is not None:
                sp.setAllowedContentTypes_([t])
        except Exception:
            pass
        sp.setLevel_(_LEVEL + 1)

        def _done(result):
            try:
                if int(result) == 1:
                    dest = sp.URL().path()
                    from . import pipeline
                    pipeline.note_export(src)
                    shutil.copy2(src, dest)
            except Exception as e:
                print("[shotbox] save as failed:", e, flush=True)
                show("没能存下这张图")
            finally:
                try:
                    if prev is not None and prev.processIdentifier() != os.getpid():
                        prev.activateWithOptions_(0)
                except Exception:
                    pass

        app.activateIgnoringOtherApps_(True)
        sp.beginWithCompletionHandler_(_done)
    except Exception as e:
        print("[shotbox] save panel failed:", e, flush=True)


# ============================================================
# 对外接口（任意线程）
# ============================================================
LAST_SHOWN_MS = []        # 最近若干次「调用 → 卡片上屏」耗时（ms），验收用


def _present_main(model, prep, t0, own_shot=False):
    try:
        card = _Card.alloc().init()
        card._own_shot = own_shot
        card.present(model, prep)
        ms = (time.perf_counter() - t0) * 1000.0
        LAST_SHOWN_MS.append(round(ms, 1))
        del LAST_SHOWN_MS[:-50]
        print("[shotbox] quick access card shown in %.0f ms" % ms, flush=True)
    except Exception as e:
        print("[shotbox] quick access present failed:", e, flush=True)
        model.card = None
        try:
            notify.notify("已截图", "已复制到剪贴板")
        except Exception:
            pass


def _spawn_present(model, own_shot=False):
    t0 = time.perf_counter()

    def _work():
        prep = _decode(model.path, model.screens)
        mainthread.on_main(lambda: _present_main(model, prep, t0, own_shot))

    threading.Thread(target=_work, name="shotbox-qa-decode", daemon=True).start()


def present_capture(path, origin_rect=None, screens=None):
    """截后立即弹卡片（不等入库 / OCR）。origin_rect=(x, y, w, h) 为这张图在屏幕上的位置
    （NS 全局 pt，左下原点）：卡片出现在那块屏，「钉到屏幕」钉回原处。screens：滚动长截图的屏数。"""
    if not path:
        return
    model = CardModel(path, origin_rect=origin_rect, screens=screens)
    _register(model)
    _spawn_present(model, own_shot=True)        # 这个入口只有自有快门 / 滚动长截图在用


def _ingested_main(path, rec):
    model = _lookup(path)
    if model is None:
        return
    if model.apply_ingest(rec) == "discard":
        _callback("discard", model.as_rec())
    if model.card is not None:
        model.card.refresh()
    _forget_if_finished(model)


def capture_ingested(path, rec):
    """入库完成：按 path 找到卡片，「存入中…」→「✓ 已存 · 可搜索」，并带上 id / OCR 文字。
    rec=None 表示没入库（重复 / 空白 / 失败）。之前点过丢弃的，此时按 id 丢弃。"""
    if not path:
        return
    mainthread.on_main(lambda: _ingested_main(path, rec))


def present(rec):
    """被动 / 剪贴板路（一开始就有 id）。同一 path 已有截后卡片时只更新它，不另弹。"""
    rec = rec or {}
    path = rec.get("path")
    if not path:
        return
    if _lookup(path) is not None:
        capture_ingested(path, rec)
        return
    model = CardModel(path, rec=rec, epoch=epoch_of(rec, path))
    _register(model)
    _spawn_present(model)


def _toast_main(text):
    try:
        _Toast.alloc().init().present(text)
    except Exception as e:
        print("[shotbox] quick access toast failed:", e, flush=True)
        try:
            notify.notify("Shotbox", str(text or ""))
        except Exception:
            pass


def show(text):
    """纯文字提示（权限引导 / 扫描完成 / 已复制…），任意线程安全。"""
    mainthread.on_main(lambda: _toast_main(str(text or "")))

