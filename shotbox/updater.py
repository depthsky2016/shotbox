"""Sparkle 自动更新桥接（PyObjC）。

打包后 Sparkle.framework 嵌在 .app/Contents/Frameworks/，本模块用 NSBundle 加载它、
创建 SPUStandardUpdaterController（按 Info.plist 的 SUFeedURL/SUPublicEDKey 自动后台检查）。
_controller/_delegate 必须模块级强引用持有，否则被 GC 后定时检查/委托回调停掉
（SPUStandardUpdaterController 对 updaterDelegate 是 weak 引用，见 Sparkle 头文件）。
全程失败静默，绝不影响 app。

开发环境（build.sh 不拷 framework）下 framework 不存在 → 静默 no-op；只有 release.sh
产出的 dmg 才带 Sparkle。

更新到达（2026-09-03）：LSUIElement 常驻 App 几周不退出，Sparkle 默认「下载好、等退出时
装」的就绪提示在无 Dock 图标的 accessory App 上基本不可见。这里接 SPUUpdaterDelegate 的
`updater:willInstallUpdateOnQuit:immediateInstallationBlock:`（Sparkle 2.9.1 头文件
SPUUpdaterDelegate.h 第 440 行）：返回 YES 接管安装时机，把 immediateInstallationBlock
存住，等用户在菜单点「重启以更新」时再调用——不接管时 Sparkle 仍会按老逻辑退出时装，
但用户永远等不到「退出」。

纯逻辑状态机（UpdateReadyState / compute_version_switch）不依赖 AppKit，可脱离
Sparkle.framework 独立单测；AppKit/objc 相关 import 全部延迟到函数体内，保持模块级
import 零 AppKit 依赖（和原有风格一致）。
"""
import os
import sys

_controller = None  # 模块级强引用，防 GC 掉后台自动检查
_delegate = None    # 模块级强引用，防 GC（updaterDelegate 是 weak 引用）

# app.py 注册的回调：on_update_ready(version:str) -> None，就绪/版本变化时刷新菜单 UI
_callbacks = {"on_update_ready": None}


class UpdateReadyState:
    """『下载就绪等待安装』的纯 Python 状态机，无 AppKit 依赖，可独立单测。

    - mark_ready(version, handler)：记录就绪版本 + 本次的立即安装回调（block）。
      同一版本重复调用（Sparkle 委托方法可能被多次触发）只在首次返回 True，
      调用方据此决定是否 telemetry.track("update_ready", ...)，避免重复上报。
    - install_handler：始终指向最近一次收到的回调，即使版本号不变也会刷新
      （Sparkle 2.3+ 文档：同一 handler 可能因终止请求被取消而需要重新调用）。
    """

    def __init__(self):
        self.ready_version = None
        self.install_handler = None
        self._tracked_versions = set()

    def mark_ready(self, version, handler=None):
        version = str(version or "").strip()
        if not version:
            return False
        self.ready_version = version
        self.install_handler = handler
        if version in self._tracked_versions:
            return False
        self._tracked_versions.add(version)
        return True

    def clear(self):
        self.ready_version = None
        self.install_handler = None


_ready = UpdateReadyState()


def compute_version_switch(cfg, current_version):
    """纯函数：cfg 是当前配置 dict（读 last_seen_version 字段），current_version 是本次启动
    的版本号。返回 (should_track, previous_version)。不做任何 IO；调用方负责把
    current_version 写回 cfg["last_seen_version"] 持久化。

    首次运行（cfg 里没有记录）不算「切换」，not track——没有『上一版本』可言。
    """
    prev = str((cfg or {}).get("last_seen_version") or "").strip()
    cur = str(current_version or "").strip()
    should_track = bool(prev) and bool(cur) and prev != cur
    return should_track, prev


def ready_version():
    """当前就绪等待安装的版本号；无则 None。菜单/状态查询用，不依赖 AppKit。"""
    return _ready.ready_version


def install_now():
    """用户点击『重启以更新』：调用 Sparkle 的 immediateInstallationBlock 立即安装并重启。
    返回是否成功调用（没有就绪中的安装回调时返回 False——正常不该发生，UI 只在就绪后才显示
    这个菜单项，防御性兜底）。"""
    handler = _ready.install_handler
    if handler is None:
        return False
    try:
        handler()
        return True
    except Exception as e:
        print("[shotbox] install_now failed:", e, flush=True)
        try:
            from . import telemetry
            telemetry.track_flow("update_apply", False, "internal")
        except Exception:
            pass
        return False


def set_callbacks(on_update_ready=None):
    """app.py 启动时注册：更新就绪时的 UI 刷新回调，签名 on_update_ready(version: str) -> None。"""
    if on_update_ready is not None:
        _callbacks["on_update_ready"] = on_update_ready


def note_launch_version():
    """启动时调用一次（不依赖 Sparkle framework，dev/release 都跑）：若发现上次运行版本
    与本次不同，track update_installed(extra=上一版本号)，再把本次版本写回配置。
    全程失败静默，绝不影响启动。"""
    try:
        from . import config, telemetry
        cfg = config.load_config()
        should_track, prev = compute_version_switch(cfg, telemetry.APP_VERSION)
        if should_track:
            try:
                telemetry.track("update_installed", extra=str(prev)[:32])
            except Exception:
                pass
            # 下次启动时版本确实已切换 = 这次 Sparkle 更新安装成功（P7-SB 摩擦事件，
            # 与上面的 update_installed 打点叠加而非替换）。
            telemetry.track_flow("update_apply", True)
        ver = telemetry.APP_VERSION
        config.update_config(lambda c: c.__setitem__("last_seen_version", ver))
    except Exception as e:
        print("[shotbox] note_launch_version failed:", e, flush=True)


def _framework_path():
    # .app/Contents/MacOS/Shotbox -> ../Frameworks/Sparkle.framework
    base = os.path.dirname(sys.executable)
    p = os.path.normpath(os.path.join(base, "..", "Frameworks", "Sparkle.framework"))
    return p if os.path.exists(p) else None


def _on_will_install_on_quit(self, updater_obj, item, block):
    """SPUUpdaterDelegate: updater:willInstallUpdateOnQuit:immediateInstallationBlock:

    返回 YES（True）= 我们接管安装时机：Sparkle 停止当前更新周期，把 block 存起来，
    等我们主动调用（菜单『重启以更新』）。Sparkle 仍会在 app 真正退出时兜底安装一次
    （头文件原话：In either case Sparkle will always attempt to install the update
    when the app terminates），我们这层只是让『不退出也能提前装』变得可达。
    """
    try:
        version = item.displayVersionString()
    except Exception:
        version = ""
    try:
        is_new = _ready.mark_ready(version, handler=block)
    except Exception:
        is_new = False
    if is_new:
        try:
            from . import telemetry
            telemetry.track("update_ready", extra=str(version)[:32])
        except Exception:
            pass
    cb = _callbacks.get("on_update_ready")
    if cb:
        try:
            cb(version)
        except Exception as e:
            print("[shotbox] on_update_ready callback failed:", e, flush=True)
    return True


def _build_delegate():
    """构建遵循 SPUUpdaterDelegate 协议的 delegate 对象。

    协议必须在 Sparkle bundle load() 之后才能被 objc.protocolNamed 查到（Objective-C
    运行时注册，不是静态 bridgesupport）——查不到就不建 delegate、宁可退化成『无就绪提示』，
    也不冒错误 ABI 签名的风险：不声明协议一致性时 PyObjC 会把 BOOL 返回值/block 参数
    当泛型 id 处理，签名对不上可能导致未定义行为。经验证（本机 Sparkle 2.9.1）：声明
    protocols=[proto] 后 methodSignatureForSelector 返回的 methodReturnType 是 'B'
    （C99 bool），block 参数类型是 '@?'，与协议头文件完全一致。
    """
    global _delegate
    if _delegate is not None:  # code-review 2026-09-03 LOW-3：start_updater 部分失败后重试不重复注册同名 ObjC 类
        return _delegate
    import objc
    from Foundation import NSObject

    try:
        proto = objc.protocolNamed("SPUUpdaterDelegate")
    except Exception:
        proto = None
    if proto is None:
        print("[shotbox] SPUUpdaterDelegate protocol not found, update-ready UI disabled", flush=True)
        return None
    namespace = {
        "updater_willInstallUpdateOnQuit_immediateInstallationBlock_": _on_will_install_on_quit,
    }
    try:
        cls = type("ShotboxUpdaterDelegate", (NSObject,), namespace, protocols=[proto])
        return cls.alloc().init()
    except Exception as e:
        print("[shotbox] build updater delegate failed:", e, flush=True)
        return None


def start_updater():
    """在 rumps runloop 起来后调用：加载 Sparkle + 建 updater controller。返回 controller 或 None。"""
    global _controller, _delegate
    if _controller is not None:
        return _controller
    fp = _framework_path()
    if not fp:
        print("[shotbox] Sparkle framework absent (dev build?), updater off", flush=True)
        return None
    try:
        from Foundation import NSBundle
        import objc
        b = NSBundle.bundleWithPath_(fp)
        if b is None or not b.load():
            print("[shotbox] Sparkle bundle load failed", flush=True)
            return None
        _delegate = _build_delegate()  # 必须在 bundle.load() 之后（协议运行时才注册）
        ctrl_cls = objc.lookUpClass("SPUStandardUpdaterController")
        # startingUpdater=True：构造即启动 updater，按 plist 配置后台自动检查
        _controller = ctrl_cls.alloc().initWithStartingUpdater_updaterDelegate_userDriverDelegate_(
            True, _delegate, None)
        print("[shotbox] Sparkle updater started", flush=True)
        return _controller
    except Exception as e:
        print("[shotbox] Sparkle start failed:", e, flush=True)
        return None


def check_for_updates():
    """菜单『检查更新…』回调：手动检查（必要时先惰性起 controller）。"""
    try:
        c = _controller or start_updater()
        if c is not None:
            c.checkForUpdates_(None)
    except Exception as e:
        print("[shotbox] check_for_updates failed:", e, flush=True)
