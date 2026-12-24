"""权限探测 + 设置面板深链 —— 零副作用查询，绝不弹系统授权框。

定位（守零门槛红线）：被动路（监听桌面新图 + 系统快门 -i）本就零权限；
这里的探测只为「可选增强」服务（自有快门要屏幕录制、扫旧图要桌面访问），
任一缺失都不阻断 app 常驻与新图收录。
"""
import os
import subprocess
import sys

try:
    from Quartz import CGPreflightScreenCaptureAccess
except Exception:  # pragma: no cover
    CGPreflightScreenCaptureAccess = None


# —— 活探针（2026-10-15 卡 G）——
# 进程内的 CGPreflightScreenCaptureAccess / CGPreflightPostEventAccess 带 TCC 缓存：
# 用户在系统设置里撤销权限后，本进程仍返回 True，事件被系统静默丢弃、帧里只剩桌面。
# 起一个子进程查：子进程的 TCC 归属（responsible process）与本 App 相同，但没有进程内缓存。
# 用 ctypes 直接调 CoreGraphics，不 import Quartz（PyObjC 冷启动约 220 ms，ctypes 约 40 ms）。
_LIVE_FN = {"screen": "CGPreflightScreenCaptureAccess",
            "accessibility": "CGPreflightPostEventAccess"}
_LIVE_CODE = ("import ctypes as c;"
              "g=c.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics');"
              "f=g.%s;f.restype=c.c_bool;print(int(f()))")
LIVE_TIMEOUT = 2.0


def live_check(kind, timeout=LIVE_TIMEOUT, run=None):
    """子进程查一次权限（无缓存）。kind ∈ {'screen', 'accessibility'}。

    返回 True / False；子进程起不来、超时、输出不认识 → None（调用方回退进程内值）。
    sys.executable：py2app 包内是 Contents/MacOS/python，开发态是 .venv/bin/python；
    环境变量原样继承（包内 python 靠它找到 stdlib）。"""
    fn = _LIVE_FN.get(kind)
    if fn is None:
        return None
    try:
        r = (run or subprocess.run)([sys.executable, "-c", _LIVE_CODE % fn],
                                    capture_output=True, timeout=timeout, env=os.environ.copy())
        out = (r.stdout or b"").strip()
        if isinstance(out, bytes):
            out = out.decode("ascii", "ignore")
        if r.returncode != 0 or out not in ("0", "1"):
            print("[shotbox] live permission check %s unusable: rc=%s out=%r"
                  % (kind, r.returncode, out[:40]), flush=True)
            return None
        return out == "1"
    except Exception as e:
        print("[shotbox] live permission check %s failed: %s" % (kind, e), flush=True)
        return None


def screen_recording_ok(live=False) -> bool:
    """屏幕录制是否已授权（preflight 只查询、不弹框、不副作用）。失败一律 False。

    live=True：先走活探针（撤销后能查到 False），探针不可用再回退进程内值。"""
    if live:
        r = live_check("screen")
        if r is not None:
            return r
    if CGPreflightScreenCaptureAccess is None:
        return False
    try:
        return bool(CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def accessibility_ok(live=False) -> bool:
    """「辅助功能」是否已授权（滚动长截图的自动滚要靠它投递合成滚轮事件）。

    CGPreflightPostEventAccess 只查询、不弹框；失败一律 False。live=True 同上。"""
    if live:
        r = live_check("accessibility")
        if r is not None:
            return r
    try:
        from Quartz import CGPreflightPostEventAccess
        return bool(CGPreflightPostEventAccess())
    except Exception:
        return False


def desktop_readable() -> bool:
    """桌面是否可读。

    macOS 桌面/文稿属 TCC 保护目录，没有静默查询 API，只能用探针：
    试 listdir + 读一个文件头字节，能读返 True；PermissionError / 任何异常返 False。
    """
    desktop = os.path.expanduser("~/Desktop")
    try:
        names = os.listdir(desktop)
    except Exception:
        return False
    # 空桌面也算可读（listdir 没被 TCC 拦就说明有权限）
    for name in names:
        p = os.path.join(desktop, name)
        try:
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    f.read(1)
                return True
        except PermissionError:
            return False
        except Exception:
            continue
    return True


# 系统设置「隐私与安全性」各面板深链。macOS 13+ 两种写法都有机器只认其一，逐个试。
_PANES = {
    "screen": ["x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
               "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_ScreenCapture"],
    "files": ["x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
              "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles"],
    "accessibility": ["x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                      "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_Accessibility"],
    # 键盘设置（快捷键引导「改用系统的 ⇧⌘4」用；打不开时 open_pane 退到系统设置首页）
    "keyboard": ["x-apple.systempreferences:com.apple.Keyboard-Settings.extension"],
}


def _settings_frontmost():
    """把系统设置拉到最前：我们的工具条 / 说明板都是浮动层，设置窗口开在后面用户会以为没开。"""
    try:
        from AppKit import NSRunningApplication, NSWorkspace
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
            "com.apple.systempreferences")
        for a in apps:
            a.activateWithOptions_(1 << 1)      # NSApplicationActivateIgnoringOtherApps
            return True
    except Exception:
        pass
    return False


def _workspace_open(url: str) -> bool:
    """NSWorkspace.openURL（可被测试替换，避免单测真的拉起系统设置）。"""
    from AppKit import NSWorkspace
    from Foundation import NSURL
    return bool(NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url)))


def open_pane(which: str) -> str:
    """打开系统设置对应隐私面板。which ∈ {'screen','files','accessibility','keyboard'}。

    返回走通的路径名（'workspace:<url>' / 'open:<url>' / 'app'），全失败返回 ''。
    顺序：NSWorkspace.openURL（App 进程内最稳）→ `open <url>` → 只开系统设置 App。
    每一步都 print 一行，用户说「打不开」时日志里能看到卡在哪。
    """
    urls = _PANES.get(which) or []
    if not urls:
        return ""
    done = ""
    for u in urls:
        try:
            if _workspace_open(u):
                done = "workspace:" + u
                break
        except Exception:
            continue
    if not done:
        for u in urls:
            try:
                r = subprocess.run(["open", u], timeout=5, capture_output=True)
                if r.returncode == 0:
                    done = "open:" + u
                    break
            except Exception:
                continue
    if not done:
        try:
            r = subprocess.run(["open", "-b", "com.apple.systempreferences"], timeout=5,
                               capture_output=True)
            if r.returncode == 0:
                done = "app"
        except Exception:
            pass
    front = False
    if done:
        import time as _t
        for _ in range(8):                  # 设置 App 冷启动要几百毫秒才出现在运行列表里
            if _settings_frontmost():
                front = True
                break
            _t.sleep(0.15)
    print("[shotbox] open settings pane %s -> %s (front=%s)" % (which, done or "FAILED", front),
          flush=True)
    return done


def request_accessibility_prompt() -> bool:
    """AXIsProcessTrustedWithOptions(prompt=True)：辅助功能权限的标准申请 API ——
    把本 App 挂进「辅助功能」列表并（首次）弹系统框。CGRequestPostEventAccess 在
    10-15 真机上返回 False 且列表里没出现 Shotbox，所以两个都调。返回当前是否已信任。"""
    try:
        import ctypes
        import objc
        from Foundation import NSDictionary
        lib = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        fn = lib.AXIsProcessTrustedWithOptions
        fn.restype = ctypes.c_bool
        fn.argtypes = [ctypes.c_void_p]
        opts = NSDictionary.dictionaryWithObject_forKey_(True, "AXTrustedCheckOptionPrompt")
        ok = bool(fn(objc.pyobjc_id(opts)))
        print("[shotbox] AXIsProcessTrustedWithOptions(prompt) ->", ok, flush=True)
        return ok
    except Exception as e:
        print("[shotbox] AXIsProcessTrustedWithOptions failed:", e, flush=True)
        return False


def screen_pane_name():
    """系统设置里「屏幕录制」那一页现在叫什么。macOS 15 起改名为「录屏与系统录音」
    （2026-12-24 在 27.3.1 上实测）；更早的系统仍叫「屏幕录制」。取不到版本按新名字。"""
    try:
        import platform
        major = int((platform.mac_ver()[0] or "0").split(".")[0])
    except Exception:
        major = 99
    return "屏幕录制" if 0 < major < 15 else "录屏与系统录音"


def request_screen_recording():
    """向系统发一次屏幕录制的授权请求（主进程里调，立即返回）。

    作用不在返回值，在副作用：系统会把 Shotbox 记进「录屏与系统录音」的列表（开关关着），
    没记录过的还会弹一次系统自己的提示框。用户于是只剩「打开开关」这一步，不用点 + 去文件框里找 App。
    2026-12-24 在 macOS 27.3.1 上用独立标识的探针包实测过：会弹框、会进列表、返回 False。
    已有记录（开过又关、或点过拒绝）时系统什么都不做，所以引导窗仍要自己打开设置页。
    只许在用户明确要去授权的时候调（点了「去开启」、按快捷键发现没授权），启动时绝不调。"""
    import sys
    if not getattr(sys, "frozen", False):
        # 只从打包后的 App 发：源码运行和单测的进程身份是 python，发了会替 python 去要权限
        return None
    try:
        from Quartz import CGRequestScreenCaptureAccess
    except Exception as e:
        print("[shotbox] screen recording request unavailable:", e, flush=True)
        return None
    try:
        r = bool(CGRequestScreenCaptureAccess())
        print("[shotbox] screen recording requested -> %s" % r, flush=True)
        return r
    except Exception as e:
        print("[shotbox] screen recording request failed:", e, flush=True)
        return None
