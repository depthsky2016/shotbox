"""自有快门：全局快捷键 → 截图引擎 → 落文件 → 截后流程（复制 → 截后卡片 → 入库 → 遥测）。

两个引擎（config `capture_engine`）：
  · "shotbox"（默认）：自研框选覆盖层 capture_area —— 冻结画面、放大镜、悬停单击截窗口、
    Shift / Option / Space、截上次区域、截文字；全屏 / 上次区域不出覆盖层、不起子进程。
  · "system"：系统 screencapture -i（原路径，保留不动）。自研引擎在冻结画面 / 建覆盖层阶段
    出异常、或屏幕录制未授权（CGPreflightScreenCaptureAccess=False）时自动回退到这里；
    用户已经选完之后的异常（写盘失败、截文字异常…）不回退，只记日志 + 轻提示。

系统路径注意：-i 按「负责进程」校验屏幕录制权限（归 Shotbox），未授权时拿黑帧。策略是
**不预先硬拦**，直接尝试，靠**黑帧自检兜底**——只有真拿到黑帧才引导用户去开屏幕录制。
差异化全在快门之后：即时入库、可搜、可问、会回来找你。被动收录新图那条路零权限、完全不受影响。
"""
import json
import os
import subprocess
import tempfile
import threading
import time

from . import config, pipeline, permissions, telemetry, capture_area
from .context import frontmost, window_title_for_pid
from .imageio import open_image

SHOT_DIR = os.path.join(str(config.DATA), "shots")
SCREENCAPTURE = "/usr/sbin/screencapture"
_RESTART_MARKER = os.path.join(str(config.DATA), ".tcc_restart")  # 防自动重启循环用

# 系统引擎：截图模式 → screencapture 参数。text / previous 在系统引擎下按区域交互处理。
_MODE_ARGS = {
    "region":     ["-i", "-o", "-x", "-t", "png"],         # 区域选区
    "window":     ["-i", "-W", "-o", "-x", "-t", "png"],   # 窗口高亮选择（-i 同一交互引擎，空格可切回选区）
    "fullscreen": ["-o", "-x", "-t", "png"],               # 非交互整屏（未授权拿黑帧→黑帧防线兜底引导）
}


def _looks_black(path) -> bool:
    """自检：误走编程式无权限路径会拿到纯黑/纯色帧，绝不入库。"""
    try:
        img = open_image(path)
        if img is None:
            return True
        small = img.resize((20, 20)).convert("L")
        px = list(small.getdata())
        return min(px) == max(px)  # 全同色
    except Exception:
        return False


def _notify(msg: str):
    try:
        from . import overlay
        overlay.show(msg)
    except Exception:
        pass


_RELAUNCH_WINDOW_S = 300   # 同一原因 5 分钟内只自动重启一次（防循环）


def relaunch(reason, marker=None, notify=None, delay=0.0, window_s=_RELAUNCH_WINDOW_S):
    """重启自身让刚授的系统权限生效（屏幕录制、辅助功能共用）。

    marker：防循环标记文件；window_s 秒内已因同一原因重启过 → 不重启、返回 False，
    由调用方给「请手动退出再打开」的兜底。notify：重启前的一行提示（通知 / 浮层）。
    delay：先提示，过这么多秒再重启（让用户看清提示）。返回 True = 已发起重启。"""
    if marker:
        try:
            if os.path.exists(marker) and time.time() - os.path.getmtime(marker) < window_s:
                print("[shotbox] relaunch(%s) skipped: restarted within %ds" % (reason, window_s),
                      flush=True)
                return False
        except Exception:
            pass
        try:
            with open(marker, "w") as f:
                f.write(reason)
        except Exception:
            pass
    if notify:
        _notify(notify)
    print("[shotbox] relaunch: %s (delay %.1fs)" % (reason, delay), flush=True)
    if delay and delay > 0:
        t = threading.Timer(delay, _relaunch_for_tcc)
        t.daemon = True
        t.start()
    else:
        _relaunch_for_tcc()
    return True


def _relaunch_for_tcc():
    """重启自身让屏幕录制授权生效（macOS：授权后进程必须重启才能录屏）。
    兼容两种启动：LaunchAgent 在管 → launchctl kickstart -k 干净重启（仍受 launchd 管）；
    Finder 启动（新用户默认，无 LaunchAgent）→ 外部 helper 等本进程退出后 open 重开。"""
    from . import BUNDLE_ID
    label = BUNDLE_ID
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    if os.path.exists(plist):
        try:
            subprocess.Popen(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"])
            return  # kickstart -k 会杀掉当前实例并由 launchd 重拉
        except Exception as e:
            print("[shotbox] kickstart relaunch failed, fallback to open:", e, flush=True)
    try:
        from Foundation import NSBundle
        app = NSBundle.mainBundle().bundlePath()
    except Exception:
        app = "/Applications/Shotbox.app"
    pid = os.getpid()
    try:
        subprocess.Popen(
            ["/bin/sh", "-c",
             f'while kill -0 {pid} 2>/dev/null; do sleep 0.3; done; sleep 0.4; /usr/bin/open "{app}"'],
            start_new_session=True)
    except Exception as e:
        print("[shotbox] relaunch helper spawn failed:", e, flush=True)
        return
    time.sleep(0.9)   # 给 overlay 一点渲染时间
    os._exit(0)       # 干净退出：KeepAlive=SuccessfulExit:false 不会重拉，由上面唯一重启


def _handle_black_frame():
    """黑帧分流：① 已授权仍黑 = 旧 TCC 句柄，重启 App 才生效 → 自动重启（5 分钟内只一次，防循环）；
    ② 未授权 → 屏幕录制引导窗（与滚动截图同一扇，卡 G）：授权到手自动重启，之后再截一次。
    授权状态走活探针：进程内 preflight 撤销后仍是 True，会把「撤销」误判成①。"""
    try:
        granted = permissions.screen_recording_ok(live=True)
    except Exception:
        granted = False
    telemetry.track_permission("screen_recording", "granted" if granted else "denied")

    if granted:
        if not relaunch("screen_recording", marker=_RESTART_MARKER,
                        notify="屏幕录制已授权，正在重启 Shotbox 让它生效…"):
            _notify("屏幕录制已开但仍没拿到画面，请手动退出 Shotbox 再打开一次")
        return

    _open_screen_guide()


def _open_screen_guide(on_dismiss=None):
    """弹屏幕录制引导窗（主线程；本函数可在任意线程调）。建不出来退回原来的文字提示 + 开设置。
    on_dismiss：用户点了「先不截了」、或引导窗没建出来时在主线程回调（首启窗口据此回到第 2 步）。"""
    def _show():
        g = None
        try:
            from . import capture_scroll
            extra = {"on_dismiss": on_dismiss} if on_dismiss is not None else {}
            g = capture_scroll.open_screen_guide(resume=False, **extra)
        except Exception as e:
            print("[shotbox] screen guide from shutter failed:", e, flush=True)
        if g is None:
            _notify("没拿到画面 · 需在「%s」里允许 Shotbox（已打开设置），开启后再截一次会自动生效"
                    % permissions.screen_pane_name())
            try:
                permissions.open_pane("screen")
            except Exception:
                pass
            if on_dismiss is not None:
                on_dismiss()
    try:
        from . import mainthread
        mainthread.on_main(_show)
    except Exception as e:
        print("[shotbox] screen guide dispatch failed:", e, flush=True)



# ============ 共用：截到文件之后 ============
def _clear_restart_marker():
    """拿到正常画面 → 清重启标记（让今后真出问题还能再触发一次自动重启）。"""
    try:
        if os.path.exists(_RESTART_MARKER):
            os.remove(_RESTART_MARKER)
    except OSError:
        pass


def _capture_settings():
    """快门热路径只读 config.json 里截图相关的几个键（load_config 会起 `defaults read`
    子进程，几十毫秒，放在「热键 → 覆盖层」这段里太贵）。"""
    raw = {}
    try:
        if config.CONFIG_PATH.exists():
            raw = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        raw = {}
    return config.normalize_capture_settings(raw if isinstance(raw, dict) else {})


def _present_card(path, origin_rect=None):
    """截后卡片（B 路 overlay.present_capture(path, origin_rect=...)）；老签名不收 origin_rect 时回退无参。"""
    try:
        from . import overlay
        fn = getattr(overlay, "present_capture", None)
        if fn is None:
            return
        if origin_rect is not None:
            try:
                fn(path, origin_rect=tuple(float(v) for v in origin_rect))
                return
            except TypeError:
                pass
        fn(path)
    except Exception as e:
        print("[shotbox] present capture card failed:", e, flush=True)


def _notify_ingested(path, rec):
    """入库结束告诉卡片（rec 为 None = 没入库：去重 / 失败）。B 路未实现时静默跳过。"""
    try:
        from . import overlay
        fn = getattr(overlay, "capture_ingested", None)
        if fn is not None:
            fn(path, rec)
    except Exception as e:
        print("[shotbox] capture_ingested failed:", e, flush=True)


_SHUTTER_MODES = ("region", "window", "fullscreen", "text", "previous")


def shutter_mode_slug(mode):
    """shutter_used 的模式枚举；不认识的一律 region（与 normalize_mode 同口径）。"""
    return mode if mode in _SHUTTER_MODES else "region"


# 进程内「自有快门截成了」回调（首启第 3 步用）：入库成功后在截图线程里调，监听方自己切主线程
_CAPTURE_LISTENERS = []


def add_capture_listener(fn):
    if fn not in _CAPTURE_LISTENERS:
        _CAPTURE_LISTENERS.append(fn)


def remove_capture_listener(fn):
    try:
        _CAPTURE_LISTENERS.remove(fn)
    except ValueError:
        pass


def _notify_captured(rec):
    for fn in list(_CAPTURE_LISTENERS):
        try:
            fn(rec)
        except Exception as e:
            print("[shotbox] capture listener failed:", e, flush=True)


def finish_capture(path, source_app=None, window_title=None, context_source="none",
                   origin_rect=None, ft=None, on_done=None, copy=None, mode=None):
    """截到文件之后的唯一流程，自研引擎与系统回退共用：
    复制（after_capture_copy）→ 截后卡片 → 入库 route="shutter" → 遥测 → on_done。"""
    ft = ft or telemetry.flow_timer("capture")
    _clear_restart_marker()
    if copy is None:
        copy = _capture_settings().get("after_capture_copy", True)
    # 1) 默认复制到剪贴板（用户下一步通常是粘贴）—— 在 OCR 之前做，让粘贴即时可用
    if copy:
        # 先按字节登记为自家导出：开了「剪贴板图片收录」时，剪贴板那条路看到的就是这份 PNG
        # 原字节，命中即跳过，不会一次截图出两条记录（下面快门路入库不受登记影响）
        try:
            pipeline.note_export(path)
        except Exception:
            pass
        try:
            capture_area.copy_image(path)
        except Exception:
            pass
    # 2) 立刻弹截后卡片（基于 path，不等 ingest/OCR）
    _present_card(path, origin_rect)
    boost_thread(_QOS_DEFAULT)      # 卡片已弹，入库 / 识别文字不再占用户交互档
    # 3) 入库（来源用覆盖层出现之前抓的上下文；url_host=None）
    try:
        rec = pipeline.ingest(path, captured_epoch=time.time(),
                              route="shutter", source_app=source_app,
                              window_title=window_title, context_source=context_source,
                              url_host=None)
    except Exception as e:
        print("[shotbox] shutter ingest failed:", e, flush=True)
        _notify_ingested(path, None)
        ft.finish(False, "internal")
        return None
    _notify_ingested(path, rec)
    ft.finish(True)
    if rec:
        # 遥测：成功用了一次自有快门（只发事件，无任何截图内容）
        try:
            telemetry.track("shutter_used", extra=shutter_mode_slug(mode))
        except Exception:
            pass
        _notify_captured(rec)
        if on_done:
            try:
                on_done(rec)
            except Exception:
                pass
    return rec


def _source_context(tracker):
    """来源 App + 当前窗口标题：必须在覆盖层 / screencapture 出现之前抓（之后前台就变了）。"""
    if tracker is not None:
        source_app = tracker.app_at(time.time())
    else:
        source_app = frontmost()
    source_pid = None
    try:
        from AppKit import NSWorkspace
        fa = NSWorkspace.sharedWorkspace().frontmostApplication()
        if fa is not None:
            source_pid = int(fa.processIdentifier())
    except Exception:
        source_pid = None
    window_title = None
    try:
        window_title = window_title_for_pid(source_pid) if source_pid else None
    except Exception:
        window_title = None
    return {"source_app": source_app, "window_title": window_title,
            "context_source": "cgwindow" if window_title else "none"}


_PREFLIGHT = {"ok_until": 0.0, "revoked": False, "granted": False}

_QOS_USER_INTERACTIVE = 0x21
_QOS_DEFAULT = 0x15


def boost_thread(qos=_QOS_USER_INTERACTIVE):
    """把当前线程提到「用户交互」档：Python 线程默认档比界面线程低，整机忙时冻屏会排队。"""
    try:
        import ctypes
        ctypes.CDLL(None).pthread_set_qos_class_self_np(
            ctypes.c_uint(qos), ctypes.c_int(0))
    except Exception:
        pass


# 活探针最多占用热路径多久。探针要起一个子进程：平时约 100 ms，整机过载时 2～4 s
# （2026-12-21 实测负载 300 时覆盖层 10 s 才出来）。等不到就先冻屏出框，结果回来再核对。
LIVE_GRACE = 0.15


def _screen_live():
    """快门热路径的屏幕录制活探针（卡 G 补，约 40 ms）：True / False / None（探针不可用）。
    进程内 preflight 撤销后仍是 True，只靠它会冻结出一张只剩桌面的画面。
    活值会顺手刷新 / 清掉下面的 120 s 缓存（缓存只在探针不可用时兜底）。"""
    try:
        live = permissions.live_check("screen")
    except Exception:
        live = None
    if live is True:
        _PREFLIGHT["ok_until"] = time.monotonic() + 120.0
        _PREFLIGHT["revoked"] = False
        _PREFLIGHT["granted"] = True
    elif live is False:
        _PREFLIGHT["ok_until"] = 0.0
        _PREFLIGHT["revoked"] = True
        _PREFLIGHT["granted"] = False
    return live


class _LiveProbe:
    """后台跑一次 _screen_live，不让热路径干等子进程。value：True / False / None（未回或不可用）。"""

    def __init__(self):
        self.value = None
        self._done = threading.Event()
        self._t0 = time.monotonic()
        threading.Thread(target=self._run, name="shotbox-live-probe", daemon=True).start()

    def _run(self):
        try:
            self.value = _screen_live()
        finally:
            self._done.set()

    def settle(self):
        """本进程确认过已授权就完全不等，选完区域再核对。否则从探针启动算起最多等 LIVE_GRACE；只有上次查到已撤销、或进程内值也说没授权时才等到底
        （探针自带 2 s 超时）：这两种情况先出框没有意义。"""
        if _PREFLIGHT["granted"]:
            return self.value
        if not self._done.wait(max(0.0, LIVE_GRACE - (time.monotonic() - self._t0))):
            if _PREFLIGHT["revoked"] or not _screen_recording_ok():
                self._done.wait(permissions.LIVE_TIMEOUT + 1.0)
        return self.value


def _blocked_by_revocation(ft):
    """屏幕录制已撤销：不出图，打点 + 弹引导窗。"""
    print("[shotbox] shutter blocked: screen recording revoked (live probe)", flush=True)
    telemetry.track_permission("screen_recording", "denied")
    ft.finish(False, "permission")
    if not capture_area.unattended():
        _open_screen_guide()


def _screen_recording_ok():
    """屏幕录制授权（进程内值，活探针不可用时的兜底）：CGPreflightScreenCaptureAccess 每次
    约 8 ms（TCC 进程间调用），但 tccd 过载时会卡到近 10 s（2026-12-21 实测）。所以本进程确认过
    一次已授权就不再同步查，撤销由每次截图的后台活探针发现；未授权从不缓存，开了权限下一次立刻生效。"""
    if _PREFLIGHT["granted"] or time.monotonic() < _PREFLIGHT["ok_until"]:
        return True
    ok = permissions.screen_recording_ok()
    if ok:
        _PREFLIGHT["ok_until"] = time.monotonic() + 120.0
        _PREFLIGHT["granted"] = True
    return ok


def prewarm():
    """启动后在后台查一次授权，免得第一次按热键时同步等 tccd。只查询、不弹框。"""
    def _bg():
        try:
            _screen_recording_ok()
        except Exception as e:
            print("[shotbox] permission prewarm failed:", e, flush=True)
    threading.Thread(target=_bg, name="shotbox-perm-prewarm", daemon=True).start()


def _new_shot_path():
    path = os.path.join(SHOT_DIR, f"shot_{int(time.time() * 1000)}.png")
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    return path


# ============ 入口 ============
def take_shot(tracker=None, on_done=None, mode="region", rect=None, t0=None):
    """触发快门（阻塞至用户完成/取消，必须在后台线程调用）。

    mode：region / window / fullscreen / text / previous（未知值按 region）。
    rect：CG 全局 pt (x, y, w, h)，只对 region / text 生效 = 跳过覆盖层直接截（端到端自动化，
          web 层已用 SHOTBOX_UNATTENDED_CAPTURE 闸住）。
    用户按 Esc 取消 → 无文件产出 → 静默返回 None（不弹空浮层、不报错）。
    """
    t0 = t0 if t0 is not None else time.perf_counter()
    marks = {"thread": time.perf_counter()}
    mode = capture_area.normalize_mode(mode)
    os.makedirs(SHOT_DIR, exist_ok=True)
    ft = telemetry.flow_timer("capture")  # P7-SB 摩擦事件：整个快门流程成功/失败/取消
    probe = _LiveProbe()          # 与下面的来源窗口查询并行
    ctx = _source_context(tracker)
    marks["context"] = time.perf_counter()
    cfg = _capture_settings()

    use_area = cfg.get("capture_engine") != "system"
    live = probe.settle()
    if live is False:
        # 撤销了屏幕录制：不冻结、不出覆盖层、不起系统十字准星，直接弹屏幕录制引导窗
        _blocked_by_revocation(ft)
        return None
    ok = (live if live is not None else _screen_recording_ok()) if use_area else False
    marks["preflight"] = time.perf_counter()
    if use_area and not ok:
        if capture_area.unattended():
            # 无人值守实例绝不退回会等人点的系统交互截图
            print("[shotbox] unattended capture without screen recording permission", flush=True)
            ft.finish(False, "permission")
            return None
        use_area = False          # 未授权：走系统路径，由它的黑帧自检引导去开权限
    if use_area:
        try:
            return _take_shot_area(mode, rect, cfg, ctx, ft, on_done, t0, marks, probe)
        except capture_area.DisplayUnavailable as e:
            # 屏幕休眠 / 无屏：系统 screencapture -i 也只会挂着等人点，直接放弃
            print("[shotbox] capture skipped:", e, flush=True)
            ft.finish(False, "unsupported")
            return None
        except AfterCaptureError as e:
            # 画面已经拿到（用户已经选完）之后才失败：磁盘满 / 识别异常…… 再弹一次系统十字准星
            # 等于让用户重选一遍，只记日志 + 失败打点 + 轻提示
            print("[shotbox] area capture failed after selection:", repr(e.__cause__ or e),
                  flush=True)
            ft.finish(False, "internal")
            if mode != "text":            # 截文字的提示框已经显示失败，不再叠一条
                _notify("这张截图没能保存，请再截一次")
            return None
        except Exception as e:
            print("[shotbox] area engine failed, fallback to screencapture:", repr(e), flush=True)
            if capture_area.unattended():
                ft.finish(False, "internal")
                return None
    return _take_shot_system(mode, cfg, ctx, ft, on_done)


class AfterCaptureError(RuntimeError):
    """自研引擎在「画面已拿到」之后失败（裁剪 / 写盘 / 截文字…）：不回退系统交互截图。
    原异常在 __cause__。冻结画面 / 建覆盖层阶段的异常不包这一层，照旧回退。"""


def _take_shot_area(mode, rect, cfg, ctx, ft, on_done, t0, marks=None, probe=None):
    """自研引擎。冻结 / 覆盖层阶段的异常抛给 take_shot 回退系统路径；画面拿到之后的异常
    包成 AfterCaptureError（不回退）。"""
    if mode == "previous":
        rect = capture_area.last_rect()
        if rect is None:
            mode = "region"       # 还没有上次区域：退化为普通框选
    res = None
    if mode == "fullscreen" or (rect is not None and mode in ("region", "text", "previous")):
        # 不出覆盖层的几路也抢同一个槽：覆盖层开着时按 ⌥⌘R / 全屏，忽略，不把覆盖层截进去
        with capture_area.exclusive() as got_slot:
            if not got_slot:
                print("[shotbox] capture already in progress, %s ignored" % mode, flush=True)
                ft.finish(False, "cancelled")
                return None
            if mode == "fullscreen":
                img, scale, ns_rect, scr = capture_area.fullscreen_under_mouse()
                kind = "screen"
            else:
                got = capture_area.region_from_cg(rect)
                if got is None:
                    print("[shotbox] capture rect is off-screen:", rect, flush=True)
                    ft.finish(False, "invalid_input")
                    return None
                img, scale, ns_rect, scr = got
                kind = "region"
    else:
        res = capture_area.capture_interactive(
            mode, t0=t0, magnifier=cfg.get("capture_magnifier", True), marks=marks)
        if res is None:
            ft.finish(False, "cancelled")
            return None
    if probe is not None and probe.value is False:
        # 先出框、探针后到且说已撤销：冻结的画面只剩桌面，不保存
        _blocked_by_revocation(ft)
        return None
    try:
        return _after_capture(mode, res, cfg, ctx, ft, on_done,
                              None if res is not None else (img, scale, ns_rect, kind, scr))
    except Exception as e:
        raise AfterCaptureError(str(e)) from e


def _after_capture(mode, res, cfg, ctx, ft, on_done, shot):
    """画面已拿到（用户已选完 / 已冻结）：出图 → 截文字或写盘 → 共用截后流程。"""
    if res is not None:
        img, scale, ns_rect, kind = capture_area.render_result(
            res, shadow=cfg.get("window_capture_shadow", False))
        scr = res["screen"]
    else:
        img, scale, ns_rect, kind, scr = shot

    # 自研引擎前面已做屏幕录制预检：整屏纯色（暂停在黑帧的视频、空白幻灯片）是合法画面，照常出图，
    # 只记一行日志备查；不丢弃、不重启。系统 screencapture 路径的黑帧防线（_looks_black）保持原样。
    try:
        if capture_area.image_is_uniform(scr.image):
            print("[shotbox] area engine: whole screen is a single color (kept)", flush=True)
    except Exception:
        pass

    if mode == "text":
        capture_area.run_text_capture(img, scale, ns_rect)
        _clear_restart_marker()
        ft.finish(True)
        return None

    path = _new_shot_path()
    tw = time.perf_counter()
    capture_area.write_png(img, path, scale)
    print("[shotbox] area capture %s written in %.0f ms (%s)"
          % (kind, (time.perf_counter() - tw) * 1000, os.path.basename(path)), flush=True)
    if kind == "region" and mode == "region":
        capture_area.remember_rect(ns_rect)
    return finish_capture(path, origin_rect=ns_rect, ft=ft, on_done=on_done,
                          copy=cfg.get("after_capture_copy", True), mode=mode, **ctx)


def _take_shot_system(mode, cfg, ctx, ft, on_done):
    """系统 screencapture 路径（原实现）：spawn → 取消检测 → 黑帧自检 → 共用截后流程。"""
    sys_mode = "region" if mode in ("text", "previous") else mode
    if mode == "text":
        fd, path = tempfile.mkstemp(prefix="shotbox-text-", suffix=".png")
        os.close(fd)
        os.remove(path)           # 取消检测靠「文件是否产出」，必须先 absent
    else:
        path = _new_shot_path()

    # 系统交互式捕获：-i 交互 -o 去窗口阴影 -x 静音 -t png
    # 用 os.posix_spawn + waitpid，避开 subprocess errpipe 在 GUI 子进程上卡死
    try:
        sc_args = _MODE_ARGS.get(sys_mode, _MODE_ARGS["region"])
        pid = os.posix_spawn(
            SCREENCAPTURE, [SCREENCAPTURE, *sc_args, path], os.environ)
        os.waitpid(pid, 0)
    except Exception as e:
        print("[shotbox] screencapture failed:", e, flush=True)
        ft.finish(False, "internal")
        return None

    # 取消检测
    if not os.path.exists(path):
        ft.finish(False, "cancelled")
        return None

    # 黑帧自检：全黑/纯色 = 没拿到画面 → 丢弃 + 分流处理（不闷头入库）
    if _looks_black(path):
        print("[shotbox] shutter got black/blank frame, discarded", flush=True)
        try:
            os.remove(path)
        except OSError:
            pass
        _handle_black_frame()
        ft.finish(False, "permission")
        return None

    if mode == "text":
        try:
            capture_area.run_text_on_file(path, None)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        _clear_restart_marker()
        ft.finish(True)
        return None

    return finish_capture(path, ft=ft, on_done=on_done,
                          copy=cfg.get("after_capture_copy", True), mode=mode, **ctx)
