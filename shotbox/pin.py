"""钉到屏幕：把一张截图浮在屏幕上层当参考（Snipaste / CleanShot 式）。

- show(path, rect=None)：rect（NS 全局 pt，左下原点）给定时钉在原位、原大小——画面像被冻在原处；
  否则居中偏上、最长不超过屏幕一半。
- 圆角 + 细边 + 阴影；悬停才显示关闭钮；缩放 / 透明度变化时显示百分比，1 s 后淡出。
- 滚轮 / 触控板捏合缩放（以光标为锚点，10%–400%）；⌥ + 滚轮或数字键 1–9、0 调透明度（10%–100%）；
  方向键微移 1 pt、⇧ 10 pt；拖动移动。
- 单击（没拖动）后才成为 key（不激活 App）：⌘C 复制、Esc 关闭；鼠标移出钉图即交还键盘；
  没处理的按键交给 super，不吞用户打的字。双击进标注。
- 右键菜单：复制 / 标注 / 存到桌面 / 透明度 / 锁定（鼠标穿透）/ 关闭 / 关闭全部钉图。
  锁定后只能从菜单栏「解锁全部钉图」解除。
- 跟随到所有桌面 / 空间。

铁律：只在主线程构建 UI（show 经 mainthread.on_main 派发）。自持有防 GC，全程兜底。
文件上半部分是纯逻辑（无 AppKit），tests/test_pin_*.py 直接测。
"""
import math

# ============================================================
# 纯逻辑
# ============================================================
MIN_SCALE, MAX_SCALE = 0.10, 4.00
MIN_ALPHA, MAX_ALPHA = 0.10, 1.00
_ARROWS = {123: (-1, 0), 124: (1, 0), 125: (0, -1), 126: (0, 1)}   # ← → ↓ ↑


def clamp_scale(s):
    return max(MIN_SCALE, min(MAX_SCALE, float(s)))


def clamp_alpha(a):
    return max(MIN_ALPHA, min(MAX_ALPHA, float(a)))


def zoom_frame(frame, base, new_scale, anchor):
    """缩放到 new_scale（相对原大小 base），光标锚点 anchor 下的那个像素不动。
    frame=(x, y, w, h) 当前窗口，坐标都是 NS 全局 pt（左下原点）。"""
    x, y, w, h = frame
    bw, bh = base
    ax, ay = anchor
    nw, nh = bw * new_scale, bh * new_scale
    rx = min(1.0, max(0.0, (ax - x) / w)) if w else 0.5
    ry = min(1.0, max(0.0, (ay - y) / h)) if h else 0.5
    return (ax - rx * nw, ay - ry * nh, nw, nh)


def wheel_factor(dy, precise):
    """滚轮增量 → 缩放倍率。dy 已统一成「往上 / 往外推 = 正」。"""
    if precise:                                # 触控板：连续小增量
        return math.exp(max(-60.0, min(60.0, dy)) * 0.006)
    return 1.1 ** max(-5.0, min(5.0, dy))      # 鼠标滚轮：一格 10%


def wheel_alpha_delta(dy, precise):
    if precise:
        return max(-0.2, min(0.2, dy * 0.004))
    return 0.05 * max(-3.0, min(3.0, dy))


def digit_alpha(ch):
    """数字键 → 透明度：1–9 = 10%–90%，0 = 100%；其它键 None。"""
    if ch and len(ch) == 1 and ch.isdigit():
        return 1.0 if ch == "0" else int(ch) / 10.0
    return None


def nudge(frame, key_code, shift=False):
    d = _ARROWS.get(int(key_code))
    if d is None:
        return None
    step = 10.0 if shift else 1.0
    x, y, w, h = frame
    return (x + d[0] * step, y + d[1] * step, w, h)


def initial_frame(px_w, px_h, backing, vf, rect=None):
    """→ (frame, base, scale)。钉图永远按图片自身 pt 尺寸（像素 / backing）等比显示，绝不拉伸。

    rect 给定（钉回原处）：以 rect 中心对齐 —— 带阴影的窗口截图比窗口框大一圈阴影边距，
    按窗口框拉伸会把图压扁；放不进可见区（如整屏截图比 visibleFrame 高出菜单栏 / 程序坞）
    才等比缩小，再整体夹进 visibleFrame（左上角的关闭钮不能落在菜单栏下面点不到）。
    否则缩到最长不超过屏幕一半，居中略偏上。"""
    backing = float(backing) if backing and backing > 0 else 1.0
    bw, bh = max(1.0, px_w / backing), max(1.0, px_h / backing)
    vx, vy, vw, vh = vf
    if rect:
        x, y, w, h = (float(v) for v in rect)
        scale = clamp_scale(min(vw / bw, vh / bh, 1.0))
        nw, nh = bw * scale, bh * scale
        nx, ny = x + (w - nw) / 2.0, y + (h - nh) / 2.0
        nx = min(max(nx, vx), vx + vw - nw)
        ny = min(max(ny, vy), vy + vh - nh)
        return (nx, ny, nw, nh), (bw, bh), scale
    scale = clamp_scale(min(vw * 0.5 / bw, vh * 0.5 / bh, 1.0))
    w, h = bw * scale, bh * scale
    x = vx + (vw - w) / 2.0
    y = vy + (vh - h) / 2.0 + vh * 0.07
    return (x, y, w, h), (bw, bh), scale


def percent_text(v):
    return "%d%%" % int(round(float(v) * 100))


# ============================================================
# AppKit 部分（只在主线程）
# ============================================================
import objc  # noqa: E402
from AppKit import (  # noqa: E402
    NSPanel, NSView, NSImage, NSColor, NSScreen, NSEvent, NSMenu, NSMenuItem, NSBezierPath,
    NSMakeRect, NSMakePoint, NSBackingStoreBuffered, NSFloatingWindowLevel, NSTrackingArea,
    NSGraphicsContext, NSCompositingOperationSourceOver, NSPointInRect,
)
from Foundation import NSObject, NSTimer  # noqa: E402

from . import mainthread  # noqa: E402
from .quick_access import (  # noqa: E402
    _Btn, _symbol, _attr, _white, _black, _is_dark, _animate, _W_SEMIBOLD,
)

_BORDERLESS = 0
_NONACTIVATING = 1 << 7
_CB_ALL_SPACES = 1 << 0
_CB_FULLSCREEN_AUX = 1 << 8
_TA_ENTERED_EXITED = 0x01
_TA_ACTIVE_ALWAYS = 0x80
_TA_IN_VISIBLE_RECT = 0x200
_MOD_CMD = 1 << 20
_MOD_SHIFT = 1 << 17
_MOD_OPTION = 1 << 19
_KEY_ESC = 53
_RADIUS = 6.0
_BADGE_HOLD = 1.0

_PINS = []  # 在世的钉图，自持有防 GC


class _PinPanel(NSPanel):
    """单击后可成为 key（不激活 App），⌘C / Esc / 方向键 / 数字键才收得到。"""

    def canBecomeKeyWindow(self):
        return True

    def canBecomeMainWindow(self):
        return False


class _Badge(NSView):
    """缩放 / 透明度百分比：深色胶囊，变化后 1 s 淡出。"""

    @objc.python_method
    def setup(self):
        self._text = ""
        self.setAlphaValue_(0.0)
        return self

    @objc.python_method
    def set_text(self, text):
        self._text = text
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        if not self._text:
            return
        b = self.bounds()
        s = _attr(self._text, 11.5, _white(1.0), _W_SEMIBOLD, mono_digits=True)
        sz = s.size()
        w = sz.width + 16.0
        r = NSMakeRect(b.size.width - w, 0, w, b.size.height)
        _black(0.62).setFill()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            r, b.size.height / 2, b.size.height / 2).fill()
        s.drawAtPoint_(NSMakePoint(r.origin.x + 8, (b.size.height - sz.height) / 2.0 + 0.5))

    def hitTest_(self, point):
        return None


class _PinView(NSView):
    @objc.python_method
    def setup(self, pin, image):
        self._pin = pin
        self._image = image
        self._down = None          # 按下时的鼠标位置（屏幕坐标）
        self._origin = None        # 按下时的窗口原点
        self._moved = False
        self.setWantsLayer_(True)
        self.layer().setCornerRadius_(_RADIUS)
        self.layer().setMasksToBounds_(True)
        self.layer().setBorderWidth_(0.5)
        self._apply_colors()
        b = self.bounds()
        cs = 22.0
        self._close = _Btn.alloc().initWithFrame_(NSMakeRect(6, b.size.height - 6 - cs, cs, cs))
        self._close.setup("circle", symbol=_symbol("xmark", 10, _white(1.0)),
                          action=pin.close, tip="关闭（Esc）")
        self._close.setAutoresizingMask_(4 | 8)      # 贴左上
        self._close.setAlphaValue_(0.0)
        self.addSubview_(self._close)
        self._badge = _Badge.alloc().initWithFrame_(
            NSMakeRect(b.size.width - 6 - 140, b.size.height - 6 - 22, 140, 22))
        self._badge.setup()
        self._badge.setAutoresizingMask_(1 | 8)      # 贴右上
        self.addSubview_(self._badge)
        ta = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            b, _TA_ENTERED_EXITED | _TA_ACTIVE_ALWAYS | _TA_IN_VISIBLE_RECT, self, None)
        self.addTrackingArea_(ta)
        return self

    @objc.python_method
    def _apply_colors(self):
        self.layer().setBorderColor_(
            (_white(0.20) if _is_dark(self) else _black(0.16)).CGColor())

    def viewDidChangeEffectiveAppearance(self):
        try:
            self._apply_colors()
        except Exception:
            pass

    def isOpaque(self):
        return False

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    def drawRect_(self, rect):
        if self._image is None:
            return
        try:
            NSGraphicsContext.currentContext().setImageInterpolation_(3)
        except Exception:
            pass
        self._image.drawInRect_fromRect_operation_fraction_(
            self.bounds(), NSMakeRect(0, 0, 0, 0), NSCompositingOperationSourceOver, 1.0)

    # —— 悬停 ——（关闭后 _pin 被置空断环，之后到的事件一律忽略）
    def mouseEntered_(self, event):
        if self._pin is not None:
            self._pin.on_hover(True)

    def mouseExited_(self, event):
        if self._pin is not None:
            self._pin.on_hover(False)

    @objc.python_method
    def show_chrome(self, on):
        c = self._close
        _animate(0.14, lambda: c.animator().setAlphaValue_(1.0 if on else 0.0), curve="io")

    # —— 鼠标 ——
    # 拖动自己挪窗口（不用 performWindowDragWithEvent_：交给窗口服务器拖，就分不清单击还是拖动）。
    # 只有「单击且没拖动」才成为 key：拖一下挪位置不该把用户正在打字的 App 的键盘抢走。
    def mouseDown_(self, event):
        if self._pin is None:
            return
        if event.clickCount() >= 2:
            self._down = None
            self._pin.annotate()
            return
        m = NSEvent.mouseLocation()
        f = self.window().frame()
        self._down = (m.x, m.y)
        self._origin = (f.origin.x, f.origin.y)
        self._moved = False

    def mouseDragged_(self, event):
        if self._down is None or self._pin is None:
            return
        m = NSEvent.mouseLocation()
        dx, dy = m.x - self._down[0], m.y - self._down[1]
        if not self._moved and abs(dx) < 3 and abs(dy) < 3:
            return
        self._moved = True
        self.window().setFrameOrigin_(NSMakePoint(self._origin[0] + dx, self._origin[1] + dy))

    def mouseUp_(self, event):
        clicked = self._down is not None and not self._moved
        self._down = None
        if clicked and self._pin is not None:
            self._pin.take_key()

    def menuForEvent_(self, event):
        return self._pin.context_menu() if self._pin is not None else None

    def scrollWheel_(self, event):
        if self._pin is None:
            return
        dy = float(event.scrollingDeltaY())
        if dy == 0:
            return
        if event.isDirectionInvertedFromDevice():
            dy = -dy                                  # 统一成「往上 / 往外推 = 正」
        precise = bool(event.hasPreciseScrollingDeltas())
        if event.modifierFlags() & _MOD_OPTION:
            self._pin.adjust_alpha(wheel_alpha_delta(dy, precise))
        else:
            self._pin.zoom_by(wheel_factor(dy, precise), NSEvent.mouseLocation())

    def magnifyWithEvent_(self, event):
        if self._pin is not None:
            self._pin.zoom_by(1.0 + float(event.magnification()), NSEvent.mouseLocation())

    # —— 键盘（key 时）——
    def performKeyEquivalent_(self, event):
        try:
            chars = (event.charactersIgnoringModifiers() or "").lower()
            if (event.modifierFlags() & _MOD_CMD) and self._pin is not None:
                if chars == "c":
                    self._pin.copy()
                    return True
                if chars == "w":
                    self._pin.close()
                    return True
        except Exception:
            pass
        return objc.super(_PinView, self).performKeyEquivalent_(event)

    def keyDown_(self, event):
        pin = self._pin
        if pin is None:
            objc.super(_PinView, self).keyDown_(event)
            return
        code = event.keyCode()
        if code == _KEY_ESC:
            pin.close()
            return
        if code in _ARROWS:
            pin.nudge(code, bool(event.modifierFlags() & _MOD_SHIFT))
            return
        a = digit_alpha(event.charactersIgnoringModifiers() or "")
        if a is not None:
            pin.set_alpha(a)
            return
        # 钉图不处理的键：不吞，交给 super（走标准响应链）；同时把键盘交还前台 App，
        # 用户接着打的字回到他原来的窗口
        pin.release_key()
        objc.super(_PinView, self).keyDown_(event)


class _Pin(NSObject):
    @objc.python_method
    def present(self, image_path, rect=None):
        self._panel = None
        self.path = image_path
        img = NSImage.alloc().initWithContentsOfFile_(image_path)
        if img is None or img.size().width < 1 or img.size().height < 1:
            raise RuntimeError("pin: bad image")
        px_w = max([r.pixelsWide() for r in img.representations()] or [img.size().width])
        px_h = max([r.pixelsHigh() for r in img.representations()] or [img.size().height])
        screen = _screen_for(rect)
        f = screen.visibleFrame()
        vf = (f.origin.x, f.origin.y, f.size.width, f.size.height)
        frame, self.base, self.scale = initial_frame(
            px_w, px_h, screen.backingScaleFactor(), vf, rect)
        self.alpha = 1.0
        self.locked = False
        self._badge_timer = None

        x, y, w, h = frame
        panel = _PinPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, w, h), _BORDERLESS | _NONACTIVATING, NSBackingStoreBuffered, False)
        panel.setFloatingPanel_(True)   # 必须在 setLevel_ 之前：它会把层级重置成 3
        panel.setLevel_(NSFloatingWindowLevel)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setBecomesKeyOnlyIfNeeded_(False)
        try:
            panel.setAnimationBehavior_(2)
            panel.setCollectionBehavior_(_CB_ALL_SPACES | _CB_FULLSCREEN_AUX)  # 跟随所有桌面
        except Exception:
            pass
        view = _PinView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        view.setup(self, img)
        view.setAutoresizingMask_(18)
        panel.setContentView_(view)
        self._panel, self._view = panel, view
        panel.orderFrontRegardless()
        panel.invalidateShadow()
        _PINS.append(self)

    # —— 状态 ——
    @objc.python_method
    def _frame(self):
        f = self._panel.frame()
        return (f.origin.x, f.origin.y, f.size.width, f.size.height)

    @objc.python_method
    def _set_frame(self, fr):
        x, y, w, h = fr
        self._panel.setFrame_display_(NSMakeRect(x, y, w, h), True)
        self._panel.invalidateShadow()

    @objc.python_method
    def zoom_by(self, factor, anchor):
        if self._panel is None or self.locked:
            return
        new = clamp_scale(self.scale * factor)
        if abs(new - self.scale) < 1e-4:
            self._badge(percent_text(new))
            return
        self._set_frame(zoom_frame(self._frame(), self.base, new, (anchor.x, anchor.y)))
        self.scale = new
        self._badge(percent_text(new))

    @objc.python_method
    def set_alpha(self, a):
        if self._panel is None:
            return
        self.alpha = clamp_alpha(a)
        self._panel.setAlphaValue_(self.alpha)
        self._badge("不透明度 " + percent_text(self.alpha))

    @objc.python_method
    def adjust_alpha(self, d):
        self.set_alpha(self.alpha + d)

    @objc.python_method
    def nudge(self, key_code, shift):
        if self._panel is None:
            return
        fr = nudge(self._frame(), key_code, shift)
        if fr:
            self._set_frame(fr)

    @objc.python_method
    def _badge(self, text):
        if self._view is None:
            return
        b = self._view._badge
        b.set_text(text)
        b.setAlphaValue_(1.0)
        try:
            if self._badge_timer is not None:
                self._badge_timer.invalidate()
        except Exception:
            pass
        self._badge_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            _BADGE_HOLD, self, "badgeFade:", None, False)

    def badgeFade_(self, timer):
        self._badge_timer = None
        b = self._view._badge if self._panel is not None else None
        if b is not None:
            _animate(0.3, lambda: b.animator().setAlphaValue_(0.0), curve="io")

    @objc.python_method
    def on_hover(self, inside):
        if self._panel is None:
            return
        if not inside:
            self.release_key()                      # 鼠标一移出钉图就把键盘还回去
        if self.locked:
            return
        self._view.show_chrome(inside)
        if inside:
            self._badge(percent_text(self.scale))

    @objc.python_method
    def take_key(self):
        if self._panel is not None and not self.locked:
            self._panel.makeKeyWindow()
            self._panel.makeFirstResponder_(self._view)

    @objc.python_method
    def release_key(self):
        """交还键盘：钉图是不激活 App 的面板，摘下再立刻放回（同一轮 runloop，不闪），key 回到
        前台 App 自己的 key 窗口；不 makeKey、不激活任何 App。待解锁实测（见交付说明）。"""
        panel = self._panel
        if panel is None or not panel.isKeyWindow():
            return
        panel.orderOut_(None)
        panel.orderFrontRegardless()

    # —— 动作 ——
    @objc.python_method
    def copy(self):
        from . import actions
        actions.copy_image(self.path)
        self._badge("已复制")

    @objc.python_method
    def annotate(self):
        from . import editor
        editor.open_editor(self.path)

    @objc.python_method
    def save_desktop(self):
        from . import quick_access
        try:
            quick_access.save_to_desktop(self.path)
            quick_access.show("已存到桌面")
        except Exception as e:
            print("[shotbox] pin save to desktop failed:", e, flush=True)
            quick_access.show("没能存到桌面")

    @objc.python_method
    def set_locked(self, on):
        if self._panel is None:
            return
        self.locked = bool(on)
        self._panel.setIgnoresMouseEvents_(self.locked)
        if self.locked:
            self._view.show_chrome(False)
            self.release_key()

    @objc.python_method
    def close(self):
        try:
            if self._badge_timer is not None:
                self._badge_timer.invalidate()
        except Exception:
            pass
        self._badge_timer = None
        try:
            if self._panel is not None:
                self._panel.orderOut_(None)
        except Exception:
            pass
        self._panel = None
        # 断环：视图 ↔ 钉图控制器（_pin / 关闭钮回调都指回来），PyObjC 回收不了这种环，
        # 不断开的话每张关掉的钉图连同原图都一直留在内存里
        view, self._view = getattr(self, "_view", None), None
        if view is not None:
            view._pin = None
            view._image = None
            close_btn = getattr(view, "_close", None)
            if close_btn is not None:
                close_btn._action = None
            try:
                for ta in list(view.trackingAreas() or []):
                    view.removeTrackingArea_(ta)
            except Exception:
                pass
        try:
            if self in _PINS:
                _PINS.remove(self)
        except Exception:
            pass

    # —— 右键菜单 ——
    @objc.python_method
    def context_menu(self):
        menu = NSMenu.alloc().initWithTitle_("")
        menu.setAutoenablesItems_(False)

        def item(title, sel, target=self, rep=None, on=False):
            mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, sel, "")
            mi.setTarget_(target)
            if rep is not None:
                mi.setRepresentedObject_(rep)
            if on:
                mi.setState_(1)
            return mi

        menu.addItem_(item("复制", "menuCopy:"))
        menu.addItem_(item("标注", "menuAnnotate:"))
        menu.addItem_(item("存到桌面", "menuSaveDesktop:"))
        sub = NSMenu.alloc().initWithTitle_("透明度")
        for pct in (100, 75, 50, 25):
            sub.addItem_(item("%d%%" % pct, "menuAlpha:", rep=pct,
                              on=abs(self.alpha * 100 - pct) < 1))
        top = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("透明度", None, "")
        top.setSubmenu_(sub)
        menu.addItem_(top)
        menu.addItem_(item("锁定（鼠标穿透）", "menuLock:"))
        menu.addItem_(NSMenuItem.separatorItem())
        menu.addItem_(item("关闭", "menuClose:"))
        menu.addItem_(item("关闭全部钉图", "menuCloseAll:"))
        return menu

    def menuCopy_(self, sender):
        self.copy()

    def menuAnnotate_(self, sender):
        self.annotate()

    def menuSaveDesktop_(self, sender):
        self.save_desktop()

    def menuAlpha_(self, sender):
        try:
            self.set_alpha(int(sender.representedObject()) / 100.0)
        except Exception:
            pass

    def menuLock_(self, sender):
        self.set_locked(True)

    def menuClose_(self, sender):
        self.close()

    def menuCloseAll_(self, sender):
        _close_all()


def _screen_for(rect):
    screens = list(NSScreen.screens() or [])
    if rect:
        x, y, w, h = rect
        c = NSMakePoint(x + w / 2.0, y + h / 2.0)
        for s in screens:
            if NSPointInRect(c, s.frame()):
                return s
    m = NSEvent.mouseLocation()
    for s in screens:
        if NSPointInRect(m, s.frame()):
            return s
    return NSScreen.mainScreen() or screens[0]


def _close_all():
    for p in list(_PINS):
        p.close()


def show(image_path, rect=None):
    """把截图钉到屏幕（任意线程安全，内部派发主线程）。rect=(x, y, w, h) 钉在原位原大小。"""
    if not image_path:
        return

    def _do():
        try:
            _Pin.alloc().init().present(image_path, rect)
        except Exception as e:
            print("[shotbox] pin failed:", e, flush=True)

    mainthread.on_main(_do)


def close_all():
    """菜单栏「关闭全部钉图」。"""
    mainthread.on_main(_close_all)


def unlock_all():
    """菜单栏「解锁全部钉图」：锁定（鼠标穿透）的钉图只能从这里解除。"""
    def _do():
        for p in list(_PINS):
            if p.locked:
                p.set_locked(False)
    mainthread.on_main(_do)
