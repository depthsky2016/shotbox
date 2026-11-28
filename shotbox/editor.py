"""标注编辑器窗口（原生 NSWindow + WKWebView，加载 Flask /annotate?path=&eid=）。

窗口：按图片 pt 尺寸开（不超过鼠标所在屏 visibleFrame 的 85%，最小 640×460，居中）；
标题栏透明、内容铺满，页面工具条就放在标题栏位置（红绿灯垂直居中、左侧留位）；
可同时开多张图，每张一个窗口（同一路径再次打开只是拉到前台）。

原生桥（WKScriptMessageHandler「shotboxEditor」）：
  ready（首屏画出，打耗时）/ chrome（顶栏高度 + 按钮区域，空白处可拖动窗口）/
  dirty（有未保存改动，点红灯先在页面里确认）/ close。
触控板捏合、智能缩放（双指轻点两下）由 WKWebView 子类转给页面。

铁律：窗口 / WebView 只在主线程构建（open_editor / close_editor / save_as 都经 mainthread.on_main）。
WebKit 延迟到建窗时才 import。全程防御，建窗失败不让 app 崩。自持有防 GC。
"""
import json
import os
import shutil
import time
import urllib.parse

import objc
from AppKit import (
    NSWindow, NSBackingStoreBuffered, NSApplication, NSColor, NSEvent, NSScreen, NSToolbar,
    NSWindowStyleMaskTitled, NSWindowStyleMaskClosable, NSWindowStyleMaskResizable,
    NSWindowStyleMaskMiniaturizable, NSWindowStyleMaskFullSizeContentView,
    NSViewWidthSizable, NSViewHeightSizable, NSSavePanel,
)
from Foundation import NSObject, NSMakeRect, NSSize, NSURL, NSURLRequest, NSUserDefaults, NSPointInRect

from . import config, mainthread

_REGULAR = 0
_ACCESSORY = 1
_TITLE_HIDDEN = 1               # NSWindowTitleHidden
_TOOLBAR_UNIFIED = 1            # NSWindowToolbarStyleUnified
_FULLSCREEN_MASK = 1 << 14      # NSWindowStyleMaskFullScreen
_TABBING_DISALLOWED = 2         # NSWindowTabbingModeDisallowed

# 与 annotate_page 的版式一致：顶栏 48 + 样式栏 40；画布四周留白 28
TOOLBAR_H = 48
CHROME_H = 88
STAGE_PAD = 28
MIN_W, MIN_H = 640, 460
MAX_FRAC = 0.85
DEFAULT_W, DEFAULT_H = 1100, 740
CASCADE = 26

_EDITORS = {}        # eid -> _Editor（自持有防 GC）
_SEQ = [0]
_WV_CLASS = []       # 延迟定义的 WKWebView 子类（ObjC 类名全局唯一，只能定义一次）
last_ready_ms = None  # 最近一次「调用 → 首屏画出」耗时（毫秒），供自测脚本读取


# ———————————— 纯函数：窗口尺寸 ————————————
def window_size(img_w, img_h, scale, visible_w, visible_h):
    """按图片 pt 尺寸算窗口内容区尺寸（pt）：图 + 工具条 + 四周留白，
    不超过可见区域的 85%，不小于 640×460（屏幕比这还小时以屏幕为准）。读不出尺寸用默认 1100×740。"""
    try:
        scale = float(scale) if scale and float(scale) > 0 else 1.0
    except (TypeError, ValueError):
        scale = 1.0
    max_w, max_h = visible_w * MAX_FRAC, visible_h * MAX_FRAC
    if not img_w or not img_h or img_w <= 0 or img_h <= 0:
        w, h = DEFAULT_W, DEFAULT_H
    else:
        w = img_w / scale + 2 * STAGE_PAD
        h = img_h / scale + CHROME_H + 2 * STAGE_PAD
    w = max(min(w, max_w), min(MIN_W, visible_w))
    h = max(min(h, max_h), min(MIN_H, visible_h))
    return int(round(w)), int(round(h))


def window_frame(img_w, img_h, scale, visible, offset=0):
    """visible=(x, y, w, h)（屏幕坐标，左下原点）→ 居中的窗口内容区 (x, y, w, h)；
    offset 为多开时的级联偏移（向右下），不越出可见区域。"""
    vx, vy, vw, vh = visible
    w, h = window_size(img_w, img_h, scale, vw, vh)
    x = vx + (vw - w) / 2.0 + offset
    y = vy + (vh - h) / 2.0 - offset
    x = min(max(x, vx), vx + max(0, vw - w))
    y = min(max(y, vy), vy + max(0, vh - h))
    return int(round(x)), int(round(y)), w, h


def _mouse_screen_visible():
    try:
        loc = NSEvent.mouseLocation()
        for s in NSScreen.screens() or []:
            if NSPointInRect(loc, s.frame()):
                f = s.visibleFrame()
                return (f.origin.x, f.origin.y, f.size.width, f.size.height)
        f = NSScreen.mainScreen().visibleFrame()
        return (f.origin.x, f.origin.y, f.size.width, f.size.height)
    except Exception:
        return (0.0, 0.0, 1440.0, 900.0)


def _editor_url(path, eid):
    qs = urllib.parse.urlencode({"path": path, "eid": eid})
    return NSURL.URLWithString_(f"http://{config.WEB_HOST}:{config.WEB_PORT}/annotate?{qs}")


# ———————————— WKWebView 子类：空白顶栏拖窗口、首次点击即生效、捏合缩放 ————————————
def _webview_class():
    if _WV_CLASS:
        return _WV_CLASS[0]
    from WebKit import WKWebView

    class ShotboxEditorWebView(WKWebView):
        def acceptsFirstMouse_(self, event):
            return True

        @objc.python_method
        def _sb_top_point(self, event):
            p = self.convertPoint_fromView_(event.locationInWindow(), None)
            y = p.y if self.isFlipped() else self.bounds().size.height - p.y
            return p.x, y

        def mouseDown_(self, event):
            ed = getattr(self, "_sb_editor", None)
            try:
                if ed is not None:
                    x, y = self._sb_top_point(event)
                    if y < ed.tb and not ed.in_nodrag(x, y):
                        win = self.window()
                        if event.clickCount() >= 2:
                            act = NSUserDefaults.standardUserDefaults().stringForKey_("AppleActionOnDoubleClick")
                            if act == "Minimize":
                                win.performMiniaturize_(None)
                            elif act != "None":
                                win.performZoom_(None)
                        else:
                            win.performWindowDragWithEvent_(event)
                        return
            except Exception as e:
                print("[shotbox] editor drag failed:", e, flush=True)
            objc.super(ShotboxEditorWebView, self).mouseDown_(event)

        def magnifyWithEvent_(self, event):
            x, y = self._sb_top_point(event)
            self.evaluateJavaScript_completionHandler_(
                "window.SB&&SB.pinch(%f,%f,%f)" % (float(event.magnification()), x, y), None)

        def smartMagnifyWithEvent_(self, event):
            x, y = self._sb_top_point(event)
            self.evaluateJavaScript_completionHandler_("window.SB&&SB.smartZoom(%f,%f)" % (x, y), None)

    _WV_CLASS.append(ShotboxEditorWebView)
    return ShotboxEditorWebView


# ———————————— 单个编辑器窗口 ————————————
class _Editor(NSObject):
    """一张图一个窗口：窗口代理 + 脚本消息处理 + 状态。"""

    @objc.python_method
    def setup(self, eid, path, t_call):
        self.eid = eid
        self.path = path
        self.t_call = t_call
        self.tb = TOOLBAR_H
        self.nodrag = []
        self.dirty = False
        self.window = None
        self.webview = None
        self.ucc = None
        self.lights_right = 92
        return self

    @objc.python_method
    def in_nodrag(self, x, y):
        for r in self.nodrag:
            try:
                rx, ry, rw, rh = r
                if rx - 2 <= x <= rx + rw + 2 and ry - 2 <= y <= ry + rh + 2:
                    return True
            except Exception:
                continue
        return False

    @objc.python_method
    def build(self, offset=0):
        from WebKit import WKWebViewConfiguration, WKUserScript
        from . import annotate_page
        info = annotate_page.image_info(self.path)
        x, y, w, h = window_frame(info["w"], info["h"], info["scale"], _mouse_screen_visible(), offset)
        style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable
                 | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskFullSizeContentView)
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, w, h), style, NSBackingStoreBuffered, False)
        win.setReleasedWhenClosed_(False)
        win.setTitle_("标注 · " + os.path.basename(self.path))
        win.setTitleVisibility_(_TITLE_HIDDEN)
        win.setTitlebarAppearsTransparent_(True)
        win.setContentMinSize_(NSSize(MIN_W, MIN_H))
        win.setBackgroundColor_(NSColor.windowBackgroundColor())
        try:
            win.setTabbingMode_(_TABBING_DISALLOWED)
        except Exception:
            pass
        try:  # 空工具栏把标题栏撑到 48 pt，红绿灯随后居中到页面顶栏
            tb = NSToolbar.alloc().initWithIdentifier_("shotbox.annotate")
            tb.setShowsBaselineSeparator_(False)
            win.setToolbar_(tb)
            win.setToolbarStyle_(_TOOLBAR_UNIFIED)
        except Exception:
            pass

        cfg = WKWebViewConfiguration.alloc().init()
        ucc = cfg.userContentController()
        ucc.addScriptMessageHandler_name_(self, "shotboxEditor")
        boot = {"eid": self.eid, "tb": TOOLBAR_H, "lights": self.lights_right}
        ucc.addUserScript_(WKUserScript.alloc().initWithSource_injectionTime_forMainFrameOnly_(
            "window.SB_NATIVE=%s;" % json.dumps(boot), 0, True))  # 0 = AtDocumentStart
        try:
            if not getattr(__import__("sys"), "frozen", False):  # 仅开发运行可开 Web 检查器
                cfg.preferences().setValue_forKey_(True, "developerExtrasEnabled")
        except Exception:
            pass
        wv = _webview_class().alloc().initWithFrame_configuration_(win.contentView().bounds(), cfg)
        wv.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        try:
            wv.setValue_forKey_(False, "drawsBackground")  # 页面画出来之前透出窗口底色，深色模式不闪白
        except Exception:
            pass
        wv._sb_editor = self
        win.setContentView_(wv)
        win.setDelegate_(self)
        self.window, self.webview, self.ucc = win, wv, ucc
        self.layout_lights()
        wv.loadRequest_(NSURLRequest.requestWithURL_(_editor_url(self.path, self.eid)))

    @objc.python_method
    def layout_lights(self):
        """红绿灯在 48 pt 顶栏里垂直居中、左缩进与上缩进一致；把实际右缘告诉页面留位。"""
        win = self.window
        if win is None:
            return
        try:
            if win.styleMask() & _FULLSCREEN_MASK:
                return
            btns = [win.standardWindowButton_(i) for i in (0, 1, 2)]
            if any(b is None for b in btns):
                return
            container = btns[0].superview()
            ch = container.frame().size.height
            f0, f1 = btns[0].frame(), btns[1].frame()
            gap = max(18.0, f1.origin.x - f0.origin.x)
            bh = f0.size.height
            top = (self.tb - bh) / 2.0
            y = top if container.isFlipped() else ch - top - bh
            if y < 0:
                return
            x0 = round(top)
            for i, b in enumerate(btns):
                b.setFrameOrigin_((x0 + i * gap, y))
            right = int(x0 + 2 * gap + btns[2].frame().size.width + 15)
            if right != self.lights_right:
                self.lights_right = right
                self.js("window.SB&&SB.setChrome(%d,%d)" % (self.tb, right))
        except Exception as e:
            print("[shotbox] editor lights layout failed:", e, flush=True)

    @objc.python_method
    def js(self, src):
        try:
            if self.webview is not None:
                self.webview.evaluateJavaScript_completionHandler_(src, None)
        except Exception:
            pass

    @objc.python_method
    def focus(self):
        try:
            self.window.makeKeyAndOrderFront_(None)
            if self.window.firstResponder() is not self.webview:
                self.window.makeFirstResponder_(self.webview)
        except Exception:
            pass

    @objc.python_method
    def close(self):
        try:
            if self.window is not None:
                self.window.close()
        except Exception:
            pass

    # —— WKScriptMessageHandler ——
    def userContentController_didReceiveScriptMessage_(self, ucc, message):
        global last_ready_ms
        try:
            body = message.body()
            kind = body.get("type") if hasattr(body, "get") else None
            if kind == "ready":
                ms = int((time.perf_counter() - self.t_call) * 1000)
                last_ready_ms = ms
                print("[shotbox] editor ready in %d ms (ok=%s, %sx%s)" % (
                    ms, body.get("ok"), body.get("w"), body.get("h")), flush=True)
                self.layout_lights()
            elif kind == "chrome":
                try:
                    self.tb = float(body.get("tb") or TOOLBAR_H)
                except (TypeError, ValueError):
                    self.tb = TOOLBAR_H
                self.nodrag = [tuple(float(v) for v in r) for r in (body.get("noDrag") or [])]
            elif kind == "dirty":
                self.dirty = bool(body.get("v"))
            elif kind == "close":
                self.dirty = False
                self.close()
        except Exception as e:
            print("[shotbox] editor message failed:", e, flush=True)

    # —— NSWindowDelegate ——
    def windowShouldClose_(self, sender):
        if self.dirty:  # 有没导出过的改动：交给页面问一句（存入图库 / 不保存 / 取消）
            self.js("window.SB&&SB.requestClose()")
            return False
        return True

    def windowDidBecomeKey_(self, notification):
        try:
            if self.window.firstResponder() is not self.webview:
                self.window.makeFirstResponder_(self.webview)
        except Exception:
            pass
        self.layout_lights()

    def windowDidResignKey_(self, notification):
        self.layout_lights()

    def windowDidResize_(self, notification):
        self.layout_lights()

    def windowDidEnterFullScreen_(self, notification):
        self.js("window.SB&&SB.setFullscreen(true)")

    def windowDidExitFullScreen_(self, notification):
        self.js("window.SB&&SB.setFullscreen(false)")
        self.layout_lights()

    def windowWillClose_(self, notification):
        try:
            if self.ucc is not None:
                self.ucc.removeScriptMessageHandlerForName_("shotboxEditor")  # 断开 ucc → self 的强引用环
        except Exception:
            pass
        try:
            if self.webview is not None:
                self.webview._sb_editor = None
        except Exception:
            pass
        _EDITORS.pop(self.eid, None)
        self.window = self.webview = self.ucc = None
        if not _EDITORS:
            try:
                from . import window as _w
                if _w._state.get("window") is None:  # 主窗也没开 → 回 accessory（收 Dock 图标）
                    NSApplication.sharedApplication().setActivationPolicy_(_ACCESSORY)
            except Exception:
                pass


def _front_editor(eid=None):
    if eid and eid in _EDITORS:
        return _EDITORS[eid]
    for ed in _EDITORS.values():
        try:
            if ed.window is not None and ed.window.isKeyWindow():
                return ed
        except Exception:
            continue
    return list(_EDITORS.values())[-1] if _EDITORS else None


def _open(path, t_call):
    try:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(_REGULAR)
        same = next((ed for ed in _EDITORS.values() if ed.path == path), None)
        if same is not None:
            same.focus()
        else:
            _SEQ[0] += 1
            eid = "e%d" % _SEQ[0]
            ed = _Editor.alloc().init().setup(eid, path, t_call)
            ed.build(offset=CASCADE * (len(_EDITORS) % 6))
            _EDITORS[eid] = ed
            ed.focus()
        app.activateIgnoringOtherApps_(True)
    except Exception as e:
        print("[shotbox] editor open failed:", e, flush=True)


def _close(eid=None):
    ed = _front_editor(eid)
    if ed is not None:
        ed.dirty = False
        ed.close()


def _save_as(src, eid, suggested):
    ed = _front_editor(eid)
    try:
        panel = NSSavePanel.savePanel()
        panel.setNameFieldStringValue_(suggested or "标注.png")
        panel.setCanCreateDirectories_(True)
        try:
            panel.setAllowedFileTypes_(["png"])
        except Exception:
            pass

        def _done(resp):
            if int(resp) != 1:  # NSModalResponseOK
                return
            try:
                dest = panel.URL().path()
                shutil.copyfile(src, dest)
                if ed is not None:
                    ed.js("window.SB&&SB.saved(%s)" % json.dumps(os.path.basename(dest)))
            except Exception as e:
                print("[shotbox] annotate save-as failed:", e, flush=True)
                if ed is not None:
                    ed.js("window.SB&&SB.toast(%s,true)" % json.dumps("没能存到这个位置"))

        if ed is not None and ed.window is not None:
            panel.beginSheetModalForWindow_completionHandler_(ed.window, _done)
        else:
            _done(panel.runModal())
    except Exception as e:
        print("[shotbox] annotate save panel failed:", e, flush=True)


# ———————————— 对外接口（任意线程安全）————————————
def open_editor(path):
    """打开标注窗口（同一张图已开着则拉到前台）。"""
    if path:
        t_call = time.perf_counter()
        mainthread.on_main(lambda: _open(path, t_call))


def close_editor(eid=None):
    """关闭指定（或当前）标注窗口，不再询问。"""
    mainthread.on_main(lambda: _close(eid))


def save_as(src_path, eid=None, suggested=None):
    """标注图「存为文件…」：原生保存面板挂在对应编辑器窗口上，选好位置后复制过去。"""
    if src_path:
        mainthread.on_main(lambda: _save_as(src_path, eid, suggested))
