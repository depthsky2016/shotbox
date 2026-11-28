"""原生窗口（WKWebView）——取代「打开浏览器」：主窗口 + 独立设置窗口。

铁律：窗口/WebView 只在主线程构建（show() / show_settings() 经 mainthread.on_main 派发）。
WebKit 延迟到建窗时才 import（启动期 import 会卡死同进程 werkzeug）。
全程防御：建窗失败也不让 app 崩。
"""
from AppKit import (
    NSWindow, NSBackingStoreBuffered, NSApplication,
    NSWindowStyleMaskTitled, NSWindowStyleMaskClosable,
    NSWindowStyleMaskResizable, NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskFullSizeContentView, NSWindowTitleHidden, NSWindowZoomButton,
    NSViewWidthSizable, NSViewHeightSizable, NSColor,
)
from Foundation import NSObject, NSMakeRect, NSSize, NSURL, NSURLRequest

from . import config, mainthread, telemetry

_REGULAR = 0
_ACCESSORY = 1

_state = {"window": None, "webview": None, "delegate": None, "page": "main"}   # page：窗口里现在是 main（图库）还是 clip（剪贴板·片段）

# 主窗口：标题栏透明 + 内容铺满，红绿灯落在页面侧栏上（与设置窗口同一套写法）
_MAIN_W, _MAIN_H = 1200, 780
_MAIN_DRAG_STRIP, _MAIN_DRAG_H, _MAIN_SIDE_W = 8, 40, 208   # 最上面 8px 全宽 + 侧栏顶部 40px（红绿灯那块）按下 = 拖动窗口；中间的搜索框不拦
_main_webview_cls = None

# 独立设置窗口（方案 A）：780 × 620，宽度固定，标题栏透明 + 内容铺满，红绿灯落在页面侧栏上
_SETTINGS_SECTIONS = ("general", "capture", "keys", "ai", "privacy", "about")
_SETTINGS_W, _SETTINGS_H, _SETTINGS_MIN_H, _SETTINGS_MAX_H = 780, 620, 520, 4000
_SETTINGS_DRAG_H = 40   # 顶部这条高度内按下 = 拖动窗口（页面不要在这条里放可点控件）
_settings = {"window": None, "webview": None, "delegate": None}
_drag_webview_cls = None


class _MenuTarget(NSObject):
    """App 主菜单自定义项的 target（NSMenuItem 不持有 target，模块级持有）。"""
    def openSettings_(self, sender):
        show_settings()

    def openAbout_(self, sender):
        show_settings("about")

    def checkUpdates_(self, sender):
        try:
            from . import updater   # 延迟 import：Sparkle 框架只在需要时加载
            updater.check_for_updates()
        except Exception as e:
            print("[shotbox] check updates from menu failed:", e, flush=True)

    def findInMain_(self, sender):
        """⌘F：主窗口里把光标放进搜索框（页内 focusSearch()）；设置窗口 / 剪贴板页在前台时不处理。"""
        try:
            win, wv = _state.get("window"), _state.get("webview")
            if win is not None and wv is not None and win.isKeyWindow() and _state.get("page") == "main":
                wv.evaluateJavaScript_completionHandler_("window.focusSearch && window.focusSearch()", None)
        except Exception as e:
            print("[shotbox] find in main failed:", e, flush=True)


_menu_target = _MenuTarget.alloc().init()


def _ensure_app_menu_items(app_menu):
    """App 主菜单补「设置…」⌘, 与「关闭窗口」⌘W（幂等：按标题查重，已有就不动）。"""
    from AppKit import NSMenuItem
    pos = 0
    added = 0
    for title, action in (
        ("关于 Shotbox", "openAbout:"),
        ("检查更新…", "checkUpdates:"),
    ):
        if app_menu.indexOfItemWithTitle_(title) < 0:
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
            item.setTarget_(_menu_target)
            app_menu.insertItem_atIndex_(item, pos)
            pos += 1
            added += 1
    if added:
        app_menu.insertItem_atIndex_(NSMenuItem.separatorItem(), pos)
        pos += 1
    if app_menu.indexOfItemWithTitle_("设置…") < 0:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("设置…", "openSettings:", ",")
        item.setTarget_(_menu_target)
        app_menu.insertItem_atIndex_(item, pos)
        pos += 1
    if app_menu.indexOfItemWithTitle_("关闭窗口") < 0:
        # target 留空，沿响应链落到当前 key window（主窗口 / 设置窗口都可关）
        app_menu.insertItem_atIndex_(
            NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("关闭窗口", "performClose:", "w"), pos)
        pos += 1
    if pos and (app_menu.numberOfItems() <= pos or not app_menu.itemAtIndex_(pos).isSeparatorItem()):
        app_menu.insertItem_atIndex_(NSMenuItem.separatorItem(), pos)


def _ensure_top_menus(main_menu):
    """补「查找」（⌘F 聚焦图库搜索框）与「窗口」（⌘M 最小化 / 缩放 / 前置全部）两个顶层菜单；按标题查重，幂等。"""
    from AppKit import NSMenu, NSMenuItem, NSEventModifierFlagCommand

    def has(title):
        for i in range(main_menu.numberOfItems()):
            sub = main_menu.itemAtIndex_(i).submenu()
            if sub is not None and str(sub.title()) == title:
                return True
        return False

    if not has("查找"):
        item = NSMenuItem.alloc().init()
        main_menu.addItem_(item)
        menu = NSMenu.alloc().initWithTitle_("查找")
        find = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("查找…", "findInMain:", "f")
        find.setKeyEquivalentModifierMask_(NSEventModifierFlagCommand)
        find.setTarget_(_menu_target)
        menu.addItem_(find)
        item.setSubmenu_(menu)
    if not has("窗口"):
        item = NSMenuItem.alloc().init()
        main_menu.addItem_(item)
        menu = NSMenu.alloc().initWithTitle_("窗口")
        menu.addItemWithTitle_action_keyEquivalent_("最小化", "performMiniaturize:", "m")   # target 留空，沿响应链落到 key window
        menu.addItemWithTitle_action_keyEquivalent_("缩放", "performZoom:", "")
        menu.addItem_(NSMenuItem.separatorItem())
        menu.addItemWithTitle_action_keyEquivalent_("前置全部窗口", "arrangeInFront:", "")
        item.setSubmenu_(menu)
        try:
            NSApplication.sharedApplication().setWindowsMenu_(menu)
        except Exception:
            pass


def ensure_edit_menu():
    """建一次性标准 App / Edit 菜单挂到 NSApp.mainMenu：App 菜单（设置… ⌘, / 关闭窗口 ⌘W / 退出）+
    Edit 菜单（剪切/拷贝/粘贴/全选/撤销/重做）。

    纯菜单栏（accessory）App 默认没有这套菜单：WKWebView 内 Cmd+V/C/X/A 靠 App 菜单的
    key equivalent 派发才能路由到编辑动作，没有 Edit 菜单就静默不生效——rumps 自己的弹窗
    输入框（rumps/text_field.py 的 Editing）也踩过同一个坑，靠手动拦截 keyDown 补的；
    WKWebView 场景没法照搬同款 hack，只能在 App 层面把 Edit 菜单补上。
    幂等：没有 mainMenu 才整套新建；已有 mainMenu（别处先建了）就只在它的第一个子菜单里补缺的
    「设置…」「关闭窗口」。只需启动时调一次，主窗口、设置窗口和快速粘贴浮层的 WKWebView
    共享同一份 NSApp.mainMenu。
    """
    try:
        from AppKit import NSMenu, NSMenuItem, NSEventModifierFlagCommand, NSEventModifierFlagShift
        app = NSApplication.sharedApplication()
        main_menu = app.mainMenu()
        if main_menu is not None:
            if main_menu.numberOfItems() > 0 and main_menu.itemAtIndex_(0).submenu() is not None:
                _ensure_app_menu_items(main_menu.itemAtIndex_(0).submenu())
                _ensure_top_menus(main_menu)
                print("[shotbox] app menu items ensured:",
                      [str(i.title()) for i in main_menu.itemAtIndex_(0).submenu().itemArray()], flush=True)
            return
        main_menu = NSMenu.alloc().init()

        app_item = NSMenuItem.alloc().init()
        main_menu.addItem_(app_item)
        app_menu = NSMenu.alloc().init()
        app_menu.addItemWithTitle_action_keyEquivalent_("退出 Shotbox", "terminate:", "q")
        _ensure_app_menu_items(app_menu)
        app_item.setSubmenu_(app_menu)

        edit_item = NSMenuItem.alloc().init()
        main_menu.addItem_(edit_item)
        edit_menu = NSMenu.alloc().initWithTitle_("Edit")
        edit_menu.addItemWithTitle_action_keyEquivalent_("撤销", "undo:", "z")
        redo = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("重做", "redo:", "z")
        redo.setKeyEquivalentModifierMask_(NSEventModifierFlagCommand | NSEventModifierFlagShift)
        edit_menu.addItem_(redo)
        edit_menu.addItem_(NSMenuItem.separatorItem())
        edit_menu.addItemWithTitle_action_keyEquivalent_("剪切", "cut:", "x")
        edit_menu.addItemWithTitle_action_keyEquivalent_("拷贝", "copy:", "c")
        edit_menu.addItemWithTitle_action_keyEquivalent_("粘贴", "paste:", "v")
        edit_menu.addItemWithTitle_action_keyEquivalent_("全选", "selectAll:", "a")
        edit_item.setSubmenu_(edit_menu)
        _ensure_top_menus(main_menu)

        app.setMainMenu_(main_menu)
        print("[shotbox] edit menu installed (enables Cmd+C/V/X/A in WKWebView); app menu items:",
              [str(i.title()) for i in app_menu.itemArray()], flush=True)
    except Exception as e:
        print("[shotbox] ensure_edit_menu failed:", e, flush=True)


def _any_window_alive(exclude=None):
    """主窗口 / 设置窗口里还有没有「活着」的（可见或最小化到 Dock 的）；exclude = 正在关的那个。"""
    for w in (_state.get("window"), _settings.get("window")):
        if w is None or w is exclude:
            continue
        try:
            if w.isVisible() or w.isMiniaturized():
                return True
        except Exception:
            pass
    return False


def _revert_to_accessory_if_idle():
    """两个窗口都不在了才切回 accessory（仅菜单栏），否则设置窗口还开着时 Dock / 菜单会先消失。"""
    try:
        if not _any_window_alive():
            NSApplication.sharedApplication().setActivationPolicy_(_ACCESSORY)
    except Exception:
        pass


class _WinDelegate(NSObject):
    def windowWillClose_(self, notification):
        _state["window"] = None
        _state["webview"] = None
        _revert_to_accessory_if_idle()


def _main_webview_class():
    """主窗口的 WKWebView 子类：标题栏透明后网页盖住了标题栏，补上拖动窗口（只认顶部细条和侧栏顶部，不挡搜索框）。"""
    global _main_webview_cls
    if _main_webview_cls is None:
        import objc
        from WebKit import WKWebView

        class ShotboxMainWebView(WKWebView):
            def mouseDown_(self, event):
                try:
                    win = self.window()
                    if win is not None and event.clickCount() == 1:
                        pt = self.convertPoint_fromView_(event.locationInWindow(), None)
                        top = pt.y if self.isFlipped() else self.bounds().size.height - pt.y
                        in_strip = 0 <= top <= _MAIN_DRAG_STRIP
                        in_side = 0 <= top <= _MAIN_DRAG_H and 0 <= pt.x <= _MAIN_SIDE_W
                        if in_strip or in_side:
                            win.performWindowDragWithEvent_(event)
                            return
                except Exception as e:
                    print("[shotbox] main drag failed:", e, flush=True)
                objc.super(ShotboxMainWebView, self).mouseDown_(event)

        _main_webview_cls = ShotboxMainWebView
    return _main_webview_cls


def _build():
    from WebKit import WKWebViewConfiguration  # 延迟 import
    rect = NSMakeRect(0, 0, _MAIN_W, _MAIN_H)
    style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
             | NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
             | NSWindowStyleMaskFullSizeContentView)
    win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, style, NSBackingStoreBuffered, False)
    win.setTitle_("Shotbox")
    win.setTitleVisibility_(NSWindowTitleHidden)
    win.setTitlebarAppearsTransparent_(True)
    win.setMinSize_(NSSize(820, 560))
    win.center()
    win.setReleasedWhenClosed_(False)
    win.setBackgroundColor_(NSColor.windowBackgroundColor())   # 动态色，随系统深浅
    win.setFrameAutosaveName_("ShotboxMain")   # 位置与大小自动记忆（首次 center，之后沿用上次）

    wv = _main_webview_class().alloc().initWithFrame_configuration_(rect, WKWebViewConfiguration.alloc().init())
    wv.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
    try:
        wv.setValue_forKey_(False, "drawsBackground")   # 不画白底：深色系统下加载瞬间不闪白
    except Exception as e:
        print("[shotbox] main webview transparent bg failed:", e, flush=True)
    win.setContentView_(wv)

    deleg = _WinDelegate.alloc().init()
    win.setDelegate_(deleg)

    url = NSURL.URLWithString_(f"http://{config.WEB_HOST}:{config.WEB_PORT}/")
    wv.loadRequest_(NSURLRequest.requestWithURL_(url))

    _state["window"] = win
    _state["webview"] = wv
    _state["delegate"] = deleg
    _state["page"] = "main"


def _show_on_main(open_settings=False):
    if open_settings:   # 兼容旧调用：设置不再在主窗口里，直接开独立设置窗口
        _show_settings_on_main(None)
        return
    try:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(_REGULAR)
        if _state["window"] is None:
            _build()
        else:
            # 窗口已开：不整页重载（搜索词、筛选、滚动位置都要保留）；
            # 只在窗口里还是剪贴板页时切回图库，其余交给页内 __sbOpen（有「找同类」待处理就跳过去，否则光标回搜索框）
            win, wv = _state["window"], _state["webview"]
            if win.isMiniaturized():
                win.deminiaturize_(None)
            if _state.get("page") != "main":
                wv.loadRequest_(NSURLRequest.requestWithURL_(
                    NSURL.URLWithString_(f"http://{config.WEB_HOST}:{config.WEB_PORT}/")))
                _state["page"] = "main"
            else:
                wv.evaluateJavaScript_completionHandler_("window.__sbOpen && window.__sbOpen()", None)
        _state["window"].makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)
        try:   # 让网页成为第一响应者：页内 q.focus() 才真有光标，键盘直达网格
            _state["window"].makeFirstResponder_(_state["webview"])
        except Exception:
            pass
    except Exception as e:
        print("[shotbox] window show failed:", e, flush=True)


def show(open_settings=False, source="menu"):
    """任意线程安全：派发到主线程显示窗口。open_settings=True（旧入口）改为打开独立设置窗口。

    source：window_open 找回漏斗遥测的来源枚举（menu/hotkey/dock/overlay/url/ai），
    只入 telemetry 的 extra 字段（受控枚举，不含任何截图内容）。统一在这一个入口打点，
    避免各调用方各自 track 导致漏计。
    """
    try:
        telemetry.track("window_open", extra=str(source))
    except Exception:
        pass
    mainthread.on_main(lambda: _show_on_main(open_settings))


def _clip_on_main():
    try:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(_REGULAR)
        if _state["window"] is None:
            _build()
        url = NSURL.URLWithString_(f"http://{config.WEB_HOST}:{config.WEB_PORT}/clipboard")
        _state["webview"].loadRequest_(NSURLRequest.requestWithURL_(url))
        _state["page"] = "clip"
        if _state["window"].isMiniaturized():
            _state["window"].deminiaturize_(None)
        _state["window"].makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)
    except Exception as e:
        print("[shotbox] clipboard window failed:", e, flush=True)


def show_clipboard(source="menu"):
    """打开主窗口并导航到剪贴板/片段管理页。source 语义同 show()。"""
    try:
        telemetry.track("window_open", extra=str(source))
    except Exception:
        pass
    mainthread.on_main(_clip_on_main)


# ———————————— 独立设置窗口 ————————————
def _settings_url(section=None):
    frag = ("#" + section) if section in _SETTINGS_SECTIONS else ""
    return f"http://{config.WEB_HOST}:{config.WEB_PORT}/settings{frag}"


def _drag_webview_class():
    """WKWebView 子类：顶部 _SETTINGS_DRAG_H 高度内按下鼠标 = 拖动窗口。
    标题栏透明 + 内容铺满后，WKWebView 盖住了标题栏区域，不补这个窗口就拖不动。
    WebKit 延迟 import，类在第一次建设置窗口时才定义。"""
    global _drag_webview_cls
    if _drag_webview_cls is None:
        import objc
        from WebKit import WKWebView

        class ShotboxSettingsWebView(WKWebView):
            def mouseDown_(self, event):
                try:
                    win = self.window()
                    if win is not None and event.clickCount() == 1:
                        pt = self.convertPoint_fromView_(event.locationInWindow(), None)
                        top = pt.y if self.isFlipped() else self.bounds().size.height - pt.y
                        if 0 <= top <= _SETTINGS_DRAG_H:
                            win.performWindowDragWithEvent_(event)
                            return
                except Exception as e:
                    print("[shotbox] settings drag failed:", e, flush=True)
                objc.super(ShotboxSettingsWebView, self).mouseDown_(event)

        _drag_webview_cls = ShotboxSettingsWebView
    return _drag_webview_cls


class _SettingsWinDelegate(NSObject):
    def windowWillClose_(self, notification):
        _settings["window"] = None
        _settings["webview"] = None
        _revert_to_accessory_if_idle()

    def windowDidBecomeKey_(self, notification):
        # 窗口重新成为 key：让页面重新拉一次设置（和菜单栏「暂停收录」等保持一致）
        try:
            wv = _settings.get("webview")
            if wv is not None:
                wv.evaluateJavaScript_completionHandler_(
                    "window.__sbRefresh && window.__sbRefresh()", None)
        except Exception as e:
            print("[shotbox] settings refresh on key failed:", e, flush=True)


def _build_settings(section=None):
    from WebKit import WKWebViewConfiguration  # 延迟 import
    rect = NSMakeRect(0, 0, _SETTINGS_W, _SETTINGS_H)
    style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
             | NSWindowStyleMaskResizable | NSWindowStyleMaskFullSizeContentView)
    win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, style, NSBackingStoreBuffered, False)
    win.setTitle_("设置")
    win.setTitleVisibility_(NSWindowTitleHidden)
    win.setTitlebarAppearsTransparent_(True)
    win.setMinSize_(NSSize(_SETTINGS_W, _SETTINGS_MIN_H))
    win.setMaxSize_(NSSize(_SETTINGS_W, _SETTINGS_MAX_H))   # 宽度固定，只能拉高
    win.setReleasedWhenClosed_(False)
    win.setBackgroundColor_(NSColor.windowBackgroundColor())   # 动态色，随系统深浅
    try:
        win.standardWindowButton_(NSWindowZoomButton).setEnabled_(False)   # 宽度固定，绿灯无意义
    except Exception:
        pass
    win.center()
    win.setFrameAutosaveName_("ShotboxSettings")   # 位置与高度自动记忆（首次 center，之后沿用上次）

    wv = _drag_webview_class().alloc().initWithFrame_configuration_(rect, WKWebViewConfiguration.alloc().init())
    wv.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
    try:
        wv.setValue_forKey_(False, "drawsBackground")   # 不画白底：深色系统下加载瞬间不闪白
    except Exception as e:
        print("[shotbox] settings webview transparent bg failed:", e, flush=True)
    win.setContentView_(wv)

    deleg = _SettingsWinDelegate.alloc().init()
    win.setDelegate_(deleg)
    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(_settings_url(section))))

    _settings["window"] = win
    _settings["webview"] = wv
    _settings["delegate"] = deleg


def _show_settings_on_main(section=None):
    try:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(_REGULAR)
        if _settings["window"] is None:
            _build_settings(section)
        else:
            win = _settings["window"]
            if win.isMiniaturized():
                win.deminiaturize_(None)
            if section in _SETTINGS_SECTIONS and _settings.get("webview") is not None:
                # 已开着：不重载，只改 hash，页面按 hashchange 切分组（section 已校验为白名单，可直接拼进脚本）
                _settings["webview"].evaluateJavaScript_completionHandler_(
                    "location.hash='%s'" % section, None)
        _settings["window"].makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)
    except Exception as e:
        print("[shotbox] settings window show failed:", e, flush=True)


def show_settings(section=None, source="menu"):
    """任意线程安全：打开或聚焦设置窗口，可选跳到某个分组（general/capture/keys/ai/privacy/about）。"""
    mainthread.on_main(lambda: _show_settings_on_main(section))


def settings_window():
    """设置窗口（NSWindow）；没开着返回 None。只在主线程读（文件夹选择面板要把 sheet 挂上去）。"""
    return _settings.get("window")


def _close_settings_on_main():
    try:
        win = _settings.get("window")
        if win is not None:
            win.close()
    except Exception as e:
        print("[shotbox] settings window close failed:", e, flush=True)


def close_settings():
    """任意线程安全：关闭设置窗口（页面在无面板、未录制时按 Esc 调用）。"""
    mainthread.on_main(_close_settings_on_main)
