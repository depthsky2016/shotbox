"""快速粘贴浮层面板：无边框 NSPanel + WKWebView 加载 /palette。

流程（⌃⌘; 触发）：记住当前前台 app → 弹面板(可成 key、接收输入) → 用户搜索/选择 →
选中后：关面板 → 激活回原前台 app → 稍延迟发 ⌘V 粘贴。
铁律：只在主线程建/显示；全程 try/except，任何失败都不崩 app（退化成「已复制、手动粘」）。
"""
import threading

from AppKit import (
    NSPanel, NSBackingStoreBuffered, NSApplication, NSWorkspace, NSColor,
    NSWindowStyleMaskBorderless, NSWindowStyleMaskResizable,
    NSViewWidthSizable, NSViewHeightSizable, NSFloatingWindowLevel,
    NSApplicationActivateIgnoringOtherApps, NSScreen,
)
from Foundation import NSObject, NSMakeRect, NSMakePoint, NSURL, NSURLRequest  # noqa: F401

from . import config, mainthread, paste_back, telemetry

_state = {"panel": None, "webview": None, "prev": None}
_ACCESSORY = 1


class _KeyPanel(NSPanel):
    def canBecomeKeyWindow(self):
        return True


def _build():
    from WebKit import WKWebView, WKWebViewConfiguration  # 延迟 import
    rect = NSMakeRect(0, 0, 900, 210)   # 底部卡片墙：宽而扁
    style = NSWindowStyleMaskBorderless | NSWindowStyleMaskResizable
    panel = _KeyPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, style, NSBackingStoreBuffered, False)
    panel.setLevel_(NSFloatingWindowLevel)
    panel.setOpaque_(False)
    panel.setBackgroundColor_(NSColor.clearColor())
    panel.setHasShadow_(True)
    panel.setReleasedWhenClosed_(False)
    panel.setMovableByWindowBackground_(True)

    cfg = WKWebViewConfiguration.alloc().init()
    wv = WKWebView.alloc().initWithFrame_configuration_(rect, cfg)
    wv.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
    try:
        wv.setValue_forKey_(False, "drawsBackground")   # 透明背景，露 HTML 圆角
    except Exception:
        pass
    panel.setContentView_(wv)
    url = NSURL.URLWithString_(f"http://{config.WEB_HOST}:{config.WEB_PORT}/palette")
    wv.loadRequest_(NSURLRequest.requestWithURL_(url))
    _state["panel"] = panel
    _state["webview"] = wv


def _position_bottom(panel):
    """放到当前屏幕底部上方约 8% 处、水平居中（底部卡片墙）；取不到屏就回退居中。"""
    try:
        scr = NSScreen.mainScreen()
        if scr is None:
            panel.center(); return
        vf = scr.visibleFrame()
        f = panel.frame()
        x = vf.origin.x + (vf.size.width - f.size.width) / 2.0
        y = vf.origin.y + vf.size.height * 0.08
        panel.setFrameOrigin_(NSMakePoint(x, y))
    except Exception:
        try:
            panel.center()
        except Exception:
            pass


def _open_on_main():
    try:
        _state["prev"] = NSWorkspace.sharedWorkspace().frontmostApplication()
        if _state["panel"] is None:
            _build()
        else:
            try:
                _state["webview"].reload_(None)
            except Exception:
                pass
        _position_bottom(_state["panel"])
        _state["panel"].makeKeyAndOrderFront_(None)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    except Exception as e:
        print("[shotbox] palette open failed:", e, flush=True)


def _hide():
    try:
        if _state["panel"] is not None:
            _state["panel"].orderOut_(None)
        # 面板本是 accessory app 的窗口，关掉后不改激活策略（截图窗口自管）
    except Exception:
        pass


def _paste_on_main(text):
    _hide()
    prev = _state.get("prev")
    try:
        if prev is not None:
            prev.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    except Exception:
        pass
    paste_back.set_clipboard(text)
    # 延迟让焦点真正回到目标 app，再发 ⌘V（否则粘到面板/空处）
    threading.Timer(0.16, lambda: mainthread.on_main(paste_back.inject_paste)).start()


def _paste_direct_on_main(text):
    # Cmd+槽位：无面板，当前前台 app 已有焦点 → 直接设剪贴板 + ⌘V
    paste_back.paste_to_frontmost(text)


# —— 供 app.py HOOKS 调用（任意线程安全）——
def open_palette(source="hotkey"):
    """打开 Quick-Paste 面板。source：palette_open 遥测来源枚举（hotkey/menu），只入 extra。
    当前唯一调用路径是 quickpaste_palette 全局热键（/api/qp/palette），故默认值即 hotkey。"""
    try:
        telemetry.track("palette_open", extra=str(source))
    except Exception:
        pass
    mainthread.on_main(_open_on_main)


def close_palette():
    mainthread.on_main(_hide)


def paste(text):
    mainthread.on_main(lambda: _paste_on_main(text))


def paste_direct(text):
    mainthread.on_main(lambda: _paste_direct_on_main(text))


def copy(text):
    mainthread.on_main(lambda: paste_back.set_clipboard(text))
