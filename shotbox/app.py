"""菜单栏常驻 app（rumps）：前台追踪 + 被动捕获 + 原生窗口 UI 的总装配。

稳定性铁律（v0.3）：任何菜单/标题/窗口/浮层更新都经 mainthread.on_main 派发到主线程。
后台线程（捕获/扫描/Flask/剪贴板）绝不直接碰 AppKit。所有回调/线程体都 try/except 兜底。
"""
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.request

import rumps

from . import db, config, overlay, web, window, mainthread, capture_shutter, capture_scroll, actions, clipboard_store
from . import telemetry, onboarding, updater, pin, editor, palette_window, notify, logheal, capture_area, permissions, service
from .context import ForegroundTracker
from .capture import Watcher
from .capture_clipboard import ClipboardWatcher
from . import scan as scanmod
from . import hotkey_hint
from .web import run_web

def _resolve_hotkey_bin():
    import sys
    cands = []
    if getattr(sys, "frozen", False):  # 打包后：.app/Contents/Resources/shotbox-hotkey
        exedir = os.path.dirname(sys.executable)
        cands.append(os.path.join(exedir, "..", "Resources", "shotbox-hotkey"))
        cands.append(os.path.join(exedir, "shotbox-hotkey"))
    cands.append(os.path.join(str(config.ROOT), "bin", "shotbox-hotkey"))
    for c in cands:
        if os.path.exists(c):
            return os.path.abspath(c)
    return os.path.abspath(cands[-1])


HOTKEY_BIN = _resolve_hotkey_bin()


def _resolve_menubar_icon():
    import sys
    if getattr(sys, "frozen", False):  # 打包后：.app/Contents/Resources/menubar.png
        p = os.path.join(os.path.dirname(sys.executable), "..", "Resources", "menubar.png")
        if os.path.exists(p):
            return os.path.abspath(p)
    p = os.path.join(str(config.ROOT), "assets", "menubar.png")
    return os.path.abspath(p) if os.path.exists(p) else None


MENUBAR_ICON = _resolve_menubar_icon()


# ———————————— 快捷键录制：纯逻辑（不依赖 AppKit，可单测）————————————
# 流程：NSEvent（keyCode + modifierFlags + 字符）→ interpret_record_key（校验、拼 label）
#       → HotkeyRecordSession.feed（冲突判定 → 落盘 / 等决定）→ status() 给前端轮询。
# 只有「装 / 卸本地按键监听」「停 / 起热键助手」留在 Shotbox 里，经回调接进来。
RECORD_TIMEOUT_S = 8.0
PICK_TIMEOUT_S = 120   # 文件夹选择面板，HTTP 线程最多等这么久
_NS_CMD, _NS_SHIFT, _NS_OPT, _NS_CTRL = 1 << 20, 1 << 17, 1 << 19, 1 << 18   # NSEvent.modifierFlags 位

# macOS 虚拟键码 → 展示字（按物理键位，不随输入法布局变；与旧的手动选择器、默认 label 同一套写法）
_KEY_LABELS = {
    18: "1", 19: "2", 20: "3", 21: "4", 23: "5", 22: "6", 26: "7", 28: "8", 25: "9", 29: "0",
    0: "A", 11: "B", 8: "C", 2: "D", 14: "E", 3: "F", 5: "G", 4: "H", 34: "I", 38: "J", 40: "K",
    37: "L", 46: "M", 45: "N", 31: "O", 35: "P", 12: "Q", 15: "R", 1: "S", 17: "T", 32: "U",
    9: "V", 13: "W", 7: "X", 16: "Y", 6: "Z",
    41: ";", 39: "'", 43: ",", 47: ".", 44: "/", 50: "`", 27: "-", 24: "=", 33: "[", 30: "]", 42: "\\",
    49: "Space", 36: "↩", 48: "⇥", 51: "⌫", 117: "⌦", 123: "←", 124: "→", 125: "↓", 126: "↑",
    115: "Home", 119: "End", 116: "PgUp", 121: "PgDn",
    122: "F1", 120: "F2", 99: "F3", 118: "F4", 96: "F5", 97: "F6", 98: "F7", 100: "F8",
    101: "F9", 109: "F10", 103: "F11", 111: "F12",
}


def interpret_record_key(key_code, flags, chars=""):
    """录制态下一次按键 → (动作, combo)。动作：
      "cancel"  单按 Esc（不带任何修饰键）
      "ignore"  没带 ⌘ / ⌃ / ⌥ 之一（含单 ⇧、无修饰键）：吞掉，继续等
      "combo"   合法组合，combo = {keyCode, mask, label}（mask 为 Carbon 掩码，label 如 ⇧⌘1）"""
    cmd, shift = bool(flags & _NS_CMD), bool(flags & _NS_SHIFT)
    opt, ctrl = bool(flags & _NS_OPT), bool(flags & _NS_CTRL)
    mask = ((config.HK_CMD if cmd else 0) | (config.HK_SHIFT if shift else 0)
            | (config.HK_OPT if opt else 0) | (config.HK_CTRL if ctrl else 0))
    kc = int(key_code)
    if kc == 53 and mask == 0:
        return "cancel", None
    if not (mask & (config.HK_CMD | config.HK_CTRL | config.HK_OPT)):
        return "ignore", None
    key = _KEY_LABELS.get(kc)
    if key is None:
        ch = (chars or "").strip()
        key = ch.upper() if ch and ch.isascii() and ch.isprintable() else "#%d" % kc
    mods = ("⌃" if ctrl else "") + ("⌥" if opt else "") + ("⇧" if shift else "") + ("⌘" if cmd else "")
    return "combo", {"keyCode": kc, "mask": mask, "label": mods + key}


class HotkeyRecordSession:
    """按动作录制快捷键的线程安全状态机。

    state：idle / recording / saved / conflict / cancelled / timeout。
    start() 把状态同步置为 recording（HTTP 线程里就生效，前端紧接着轮询不会读到 idle）；
    feed() 由后台线程调（监听回调只决定吞不吞键，不在主线程上做 I/O）；timeout() 在计时线程；resolve() 在 HTTP 线程。
    副作用全走注入的回调，所以不碰 AppKit 也能完整测：
      get_hotkeys()  当前 hotkeys 配置（normalize_hotkeys 形状）
      get_snippets() 带独立快捷键的片段列表（id / title / hk_keycode / hk_mask / hk_label）
      commit(action, combo, disable_action, clear_snippet_id)  落盘（含停用冲突动作 / 清片段键）
      stop_listening()  卸按键监听     restart()  按当时配置重启热键助手

    锁规则（评审 M1）：_lock 只包状态变更与落盘，**绝不持锁调 stop_listening / restart**。
    restart 会取热键助手的锁，而热键看门狗是「先取助手锁、再查 is_recording」，两边持锁调对方会互等死锁。
    离开 recording 时的顺序仍是：先更新状态，再（锁外）stop_listening、restart；
    status() 在收尾（_settling）没做完时最多等 SETTLE_WAIT_S 秒，前端读到 saved 时新键已经生效。
    is_recording() 不取锁（只读一个属性），热键助手重启、主线程监听回调都用它，不会被落盘卡住。"""

    SETTLE_WAIT_S = 5.0

    def __init__(self, get_hotkeys, get_snippets, commit, stop_listening=None, restart=None):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tls = threading.local()   # 标记「本线程正在做收尾回调」：回调里再调 status() 不能等自己
        self._settling = 0              # 状态已改、锁外收尾（卸监听 / 重启助手）还没做完的次数
        self._get_hotkeys = get_hotkeys
        self._get_snippets = get_snippets
        self._commit = commit
        self._stop_listening = stop_listening
        self._restart = restart
        self._gen = 0
        self._state = "idle"
        self._action = None
        self._combo = None
        self._conflict = None
        self._error = None

    @staticmethod
    def _call(fn, *args):
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as e:
            print("[shotbox] record callback failed:", e, flush=True)

    def start(self, action):
        """开始录制 action。返回本次录制的令牌（给超时计时用）；已有录制在进行返回 None。
        正在等「替换 / 取消」决定的冲突态不算进行中：新录制直接顶掉它。"""
        if action not in {a for a, _n, _p in config.HOTKEY_ACTIONS}:
            raise ValueError("unknown hotkey action: %r" % (action,))
        with self._lock:
            if self._state == "recording":
                return None
            self._gen += 1
            self._state, self._action = "recording", action
            self._combo = self._conflict = self._error = None
            return self._gen

    def is_recording(self):
        """不取锁：单个属性读取在 CPython 里是原子的。看门狗、_start_hotkey、主线程监听都走这里。"""
        return self._state == "recording"

    def _finish_locked(self, state, combo=None, conflict=None, error=None):
        """持锁调用：只改状态并登记「锁外还有收尾」；收尾由调用方释放锁后用 _settle 做。"""
        self._state, self._combo, self._conflict, self._error = state, combo, conflict, error
        self._settling += 1

    def _settle(self, stop_listening, restart):
        """锁外：卸监听、按当时配置重启助手，做完放行等收尾的 status()。"""
        self._tls.settling = True
        try:
            if stop_listening:
                self._call(self._stop_listening)
            if restart:
                self._call(self._restart)
        finally:
            self._tls.settling = False
            with self._cond:
                self._settling -= 1
                self._cond.notify_all()

    def feed(self, key_code, flags, chars=""):
        """一次按键。返回 True = 已消费（监听里返回 None 吞掉）；False = 不在录制，放行。
        冲突判定、落盘、重启助手都在这里做，调用方应在后台线程里调（不要在主线程）。"""
        with self._lock:
            if self._state != "recording":
                return False
            try:
                kind, combo = interpret_record_key(key_code, flags, chars)
                if kind == "ignore":
                    return True
                conflict = None
                if kind == "combo":
                    conflict = config.find_hotkey_conflict(
                        self._action, combo["keyCode"], combo["mask"],
                        self._get_hotkeys() or {}, self._get_snippets() or [])
            except Exception as e:
                print("[shotbox] record feed error:", e, flush=True)
                self._finish_locked("cancelled", error="internal")
            else:
                if kind == "cancel":
                    self._finish_locked("cancelled")
                elif conflict is not None:
                    self._finish_locked("conflict", combo=combo, conflict=conflict)
                else:
                    try:
                        self._commit(self._action, combo, None, None)
                    except Exception as e:
                        print("[shotbox] record commit failed:", e, flush=True)
                        self._finish_locked("cancelled", error="save_failed")
                    else:
                        self._finish_locked("saved", combo=combo)
        self._settle(True, True)
        return True

    def timeout(self, token):
        """计时线程调：仍是这一次录制且没结束 → 超时。返回是否真的触发。"""
        with self._lock:
            if self._state != "recording" or token != self._gen:
                return False
            self._finish_locked("timeout")
        self._settle(True, True)
        return True

    def abort(self, token, error):
        """监听装不上之类的内部失败：按取消收尾，带 error。要重启助手（会做 I/O），别在主线程上调。"""
        with self._lock:
            if self._state != "recording" or token != self._gen:
                return False
            self._finish_locked("cancelled", error=error)
        self._settle(True, True)
        return True

    def resolve(self, decision):
        """冲突态下的决定。返回 {"ok": bool, "error"?: 码}。
        replace：写入新组合并启用；冲突方是动作 → 停用它，是片段 → 清掉片段键，是系统 → 直接写入。"""
        with self._lock:
            if decision not in ("replace", "cancel"):
                return {"ok": False, "error": "invalid_decision"}
            if self._state != "conflict":
                return {"ok": False, "error": "not_conflict"}
            if decision == "cancel":
                self._state, self._combo, self._conflict = "cancelled", None, None
                return {"ok": True, "state": "cancelled"}
            c = self._conflict or {}
            try:
                self._commit(self._action, self._combo,
                             c.get("action") if c.get("kind") == "action" else None,
                             c.get("snippet_id") if c.get("kind") == "snippet" else None)
            except Exception as e:
                print("[shotbox] record resolve commit failed:", e, flush=True)
                self._state, self._combo, self._conflict, self._error = "cancelled", None, None, "save_failed"
                return {"ok": False, "error": "save_failed"}
            self._state, self._conflict = "saved", None
            self._settling += 1
        self._settle(False, True)
        return {"ok": True, "state": "saved"}

    def status(self):
        with self._cond:
            if self._settling and not getattr(self._tls, "settling", False):
                self._cond.wait_for(lambda: not self._settling, timeout=self.SETTLE_WAIT_S)
            out = {"state": self._state, "action": self._action,
                   "combo": dict(self._combo) if self._combo else None,
                   "conflict": dict(self._conflict) if self._conflict else None}
            if self._error:
                out["error"] = self._error
            return out


def _commit_recorded_combo(action, combo, disable_action=None, clear_snippet_id=None):
    """录制结果落盘：hotkeys[action] = 新组合（启用）；冲突方是动作则停用，是片段则清掉它的独立快捷键。"""
    def mutate(c):
        hks = config.normalize_hotkeys(c.get("hotkeys"), c.get("hotkey"))
        config.apply_recorded_combo(hks, action, combo, disable_action)
        c["hotkeys"] = hks
    config.update_config(mutate)
    if clear_snippet_id:
        clipboard_store.set_snippet_hotkey(clear_snippet_id, 0, 0, "")


def _snippets_with_hotkey_safe():
    try:
        return clipboard_store.snippets_with_hotkey()
    except Exception as e:
        print("[shotbox] gather snippet hotkeys failed:", e, flush=True)
        return []


class Shotbox(rumps.App):
    def __init__(self):
        # 先把 App 建起来（这一步必成），图标延后「尽力而为」地设。
        # 关键：GUI 启动（Finder/Dock/open）经 LaunchServices 注入的 env 会让
        # locale.getpreferredencoding() 返回 US-ASCII，rumps 用文本模式 open() 读图标文件时
        # 触发 LookupError: unknown encoding: US-ASCII，旧写法把它放在构造器里 → 整个 app 启动崩。
        # 根治在 Info.plist 的 LSEnvironment(PYTHONUTF8=1)；这里再加一层容错，绝不让图标拖垮启动。
        super().__init__("Shotbox", title=None, quit_button=None)
        window.ensure_edit_menu()  # 建 Edit 菜单，否则 WKWebView 里 Cmd+V/C/X/A 静默不生效
        if MENUBAR_ICON:  # 单色 template 图标（取景框+下存箭头），自动适配亮/暗菜单栏
            try:
                self.template = True
                self.icon = MENUBAR_ICON
            except Exception as e:
                print("[shotbox] menubar icon load failed, fallback to emoji:", e, flush=True)
                self.title = "🅢"
        else:
            self.title = "🅢"  # 找不到图标时回落 emoji
        print("[shotbox] app __init__", flush=True)
        db.init()
        # 快捷键引导的新装判定：必须在任何入库（监听 / 扫描 / 快门）之前定
        hotkey_hint.decide_eligibility()
        hotkey_hint.HOOKS.update({"save": self.apply_region_hotkey,
                                  "suspend": self.set_hotkeys_suspended})
        # AI input gateway uses the same local SQLite database and is additive.
        from . import ai_context
        ai_context.init()
        self.tracker = ForegroundTracker()
        self.tracker.start()
        self.watcher = None
        self.clip_watcher = None
        self.hotkey_pid = None
        self._record_monitor = None   # 录制期间装的本地按键监听（仅主线程碰）
        self._record = self._make_record_session()
        self._pick_lock = threading.Lock()   # 文件夹选择面板同一时刻只开一个
        self._gkmon = None
        self._lkmon = None
        self.paused = False
        self._scanning = False
        self._lock = threading.Lock()
        self._hotkey_lock = threading.RLock()  # 与 self._lock 分开：热键 start/stop 全程持锁，
        # 内部会重入（_start_hotkey 里调 _stop_hotkey_locked），故用可重入锁，避免自锁死锁。

        self.hotkey_proc = None

        self.count_item = rumps.MenuItem("启动中…")
        self.pause_item = rumps.MenuItem("暂停收录", callback=self.toggle_pause)
        self.recent_item = rumps.MenuItem("最近捕获")  # 子菜单动态填充，点击即复制图
        # Sparkle 更新就绪后才显示（默认隐藏）：点击立即安装并重启
        self.mi_update_ready = rumps.MenuItem("重启以更新", callback=self.do_install_update)
        self.mi_update_ready.hidden = True
        # 截图动作项存实例引用：标题尾部显示当前自定义快捷键（肌肉记忆），热键变了能刷新
        self.mi_region = rumps.MenuItem("区域截图", callback=self.do_shutter)
        self.mi_window = rumps.MenuItem("窗口截图", callback=self.do_shutter_window)
        self.mi_full = rumps.MenuItem("全屏截图", callback=self.do_shutter_full)
        self.mi_text = rumps.MenuItem("截取文字", callback=self.do_shutter_text)
        self.mi_previous = rumps.MenuItem("截上次区域", callback=self.do_shutter_previous)
        self.mi_scroll = rumps.MenuItem("滚动长截图…", callback=self.do_scroll_capture)
        self.mi_open = rumps.MenuItem("打开 Shotbox 窗口", callback=self.open_window)
        self.menu = [
            self.mi_update_ready,
            self.mi_region,
            self.mi_window,
            self.mi_full,
            self.mi_text,
            self.mi_previous,
            self.mi_scroll,
            None,
            # 钉图：锁定（鼠标穿透）的钉图只能从这里解除
            rumps.MenuItem("解锁全部钉图", callback=lambda _: pin.unlock_all()),
            rumps.MenuItem("关闭全部钉图", callback=lambda _: pin.close_all()),
            None,
            self.mi_open,
            rumps.MenuItem("剪贴板 · 片段…", callback=self.do_open_clipboard),
            rumps.MenuItem("设置…", callback=self.do_open_settings),
            self.recent_item,
            rumps.MenuItem("扫描已有截图…", callback=self.do_scan),
            rumps.MenuItem("权限与引导…", callback=self.do_onboarding),
            rumps.MenuItem("检查更新…", callback=self.do_check_update),
            None,
            self.count_item,
            self.pause_item,
            None,
            rumps.MenuItem("退出 Shotbox", callback=self.quit_app),
        ]
        self._refresh_hotkey_labels()

        web.HOOKS.update({
            # /api/show-window 这一个 HOOK 同时承接『第二实例双击唤醒』和『热键"打开主窗口"
            # 动作』（该热键默认禁用，见 config.HOTKEY_ACTIONS），两者共享同一端点、
            # web.py 不透传任何调用方信息，代码层面无法区分——按第一梯队 spec 字面量固定为
            # dock（该端点绝大多数真实流量）；已在任务报告里注明这个已知局限。
            "show_window": lambda: window.show(source="dock"),
            "shutter": self.shutter_async,
            "scroll_finish": capture_scroll.finish_active,
            "scroll_cancel": capture_scroll.cancel_active,
            "scroll_status": capture_scroll.active_status,
            "rescan": self.rescan_async,
            "set_paused": self.set_paused,
            "is_paused": lambda: self.paused,
            "restart_watcher": self.restart_watcher,
            "restart_hotkey": self.restart_hotkey,
            # 设置中心（独立窗口）：按动作录制快捷键、原生文件夹选择、窗口开关、权限与资料库入口
            "record_hotkey": self.record_hotkey,
            "record_status": lambda: self._record.status(),
            "record_resolve": lambda decision: self._record.resolve(decision),
            "pick_folder": self.pick_folder,
            "open_settings_window": lambda section=None: window.show_settings(section),
            "close_settings_window": window.close_settings,
            "show_clipboard": lambda: window.show_clipboard(source="settings"),
            "reveal_data": self.reveal_data,
            "permissions_open": permissions.open_pane,
            "quit": lambda: mainthread.on_main(lambda: self.quit_app(None)),
            "close_editor": editor.close_editor,     # 标注「完成」关窗（可带 eid 指定窗口）
            "ingest_file": self._ingest_file,        # 标注「保存」入库
            "annotate_saveas": editor.save_as,       # 标注「存为文件…」：原生保存面板挂在编辑器窗口上
            "open_url": self._open_url,              # 设置页外链（官网/帮助/隐私/兄弟产品）
            "check_update": lambda: mainthread.on_main(updater.check_for_updates),  # 设置页「检查更新」
            "share": self._share,                    # 详情页一键分享（macOS 系统分享面板）
            # Quick-Paste 子系统
            "qp_palette": lambda: palette_window.open_palette(),
            "qp_paste": lambda t: palette_window.paste(t),
            "qp_paste_direct": lambda t: palette_window.paste_direct(t),
            "qp_copy": lambda t: palette_window.copy(t),
            "qp_close": lambda: palette_window.close_palette(),
            "entity_open": self._entity_open,        # 实体动作：系统打开 url/tel/mailto
        })

        # overlay 动作按钮回调（入参均为 rec dict）。经 mainthread/actions 内部派发。
        overlay.CALLBACKS.update({
            "copy_text": self._cb_copy_text,    # 没入库（无 ocr_text）→ 点击时按需 OCR
            "copy_image": lambda rec: actions.copy_image(rec.get("path") or ""),
            # 钉到屏幕：截后卡片带 origin_rect → 钉回原处原大小（画面像被冻住）
            "pin": lambda rec: pin.show(rec.get("path") or "", rect=rec.get("origin_rect")),
            "annotate": lambda rec: editor.open_editor(rec.get("path") or ""),  # 标注编辑器
            "discard": self._cb_discard,        # 有 id 进回收站；没入库的自家截图删文件
            "find_similar": self.find_similar,
            "view_in_app": self._cb_view_in_app,  # 主窗口打开这条记录的详情
        })

        threading.Thread(target=run_web, daemon=True).start()
        threading.Thread(target=self._start_watcher, daemon=True).start()
        self._start_hotkey()
        threading.Thread(target=self._hotkey_watchdog_loop, daemon=True).start()
        self.refresh_count()
        self.refresh_recent()
        threading.Thread(target=self._startup_maintenance, daemon=True).start()
        threading.Thread(target=self._prewarm_ocr, daemon=True).start()
        # 0.9.4：启动 ~60s 后补识别「OCR 为空且原图还在」的记录，并续跑被打断的全量重识别
        try:
            from . import ocr_rebuild
            ocr_rebuild.start_after_launch()
        except Exception as e:
            print("[shotbox] ocr backfill schedule failed:", e, flush=True)

        # 匿名遥测：启动事件（fire-and-forget，失败不影响 app）
        try:
            telemetry.track("app_launch")
        except Exception:
            pass
        # 更新到达：启动时比对上次运行版本，版本切换过则 track update_installed
        # （纯配置读写，不依赖 Sparkle framework，dev/release 都跑）。
        try:
            updater.note_launch_version()
        except Exception:
            pass

        # 首启引导：未走完（或屏幕录制授权后重启回来接第 3 步）则延迟 ~0.6s 在主线程拉起
        self._onboard_timer = None
        try:
            if onboarding.should_run_at_launch(config.load_config()):
                self._onboard_timer = rumps.Timer(self._fire_onboarding, 0.6)
                self._onboard_timer.start()
        except Exception as e:
            print("[shotbox] onboarding schedule failed:", e, flush=True)

        # Sparkle 自动更新：runloop 起来后再创建 controller（一次性定时器，~1.2s）
        self._sparkle_timer = None
        try:
            self._sparkle_timer = rumps.Timer(self._fire_sparkle, 1.2)
            self._sparkle_timer.start()
        except Exception as e:
            print("[shotbox] sparkle schedule failed:", e, flush=True)
        print("[shotbox] init done", flush=True)

        # 授权后自动重启续截（2026-10-15 卡 E）：引导窗授权到手会写 pending 再重启；
        # 3 分钟内的 pending → 删文件（只消费一次）→ 1.5 s 后同一区域直接接着自动滚。
        self._pending_scroll = None
        self._pending_scroll_timer = None
        try:
            self._pending_scroll = capture_scroll.take_pending()
            if self._pending_scroll:
                print("[shotbox] pending scroll found: %s" % (self._pending_scroll,), flush=True)
                self._pending_scroll_timer = rumps.Timer(self._fire_pending_scroll, 1.5)
                self._pending_scroll_timer.start()
        except Exception as e:
            print("[shotbox] pending scroll check failed:", e, flush=True)

    def _fire_pending_scroll(self, timer):
        """rumps.Timer 回调（主线程）：只跑一次。capture_scroll.start 是 App 内部直调，
        不经 /api/shutter，不受 SHOTBOX_UNATTENDED_SCROLL 闸（那个闸在 web.py）。"""
        try:
            timer.stop()
        except Exception:
            pass
        p, self._pending_scroll = self._pending_scroll, None
        if not p:
            return
        try:
            capture_scroll.start(on_done=self.on_ingest, rect=p["rect"],
                                 auto=p.get("auto", True))
        except Exception as e:
            print("[shotbox] pending scroll start failed:", e, flush=True)

    def _fire_sparkle(self, timer):
        try:
            timer.stop()
        except Exception:
            pass
        updater.set_callbacks(on_update_ready=self._on_update_ready)
        self._updater = updater.start_updater()
        # 预热框选覆盖层冷路径（首次建面板 / 字体 / CG 截屏），冷启动后第一次截图不多等 ~90 ms
        try:
            capture_area.prewarm()
            capture_shutter.prewarm()
        except Exception as e:
            print("[shotbox] area prewarm failed:", e, flush=True)

    def do_check_update(self, _):
        updater.check_for_updates()

    # ———————————— 更新就绪（Sparkle 下载好、等装）：菜单角标 + 一键立即安装 ————————————
    def _on_update_ready(self, version):
        """updater.py 的 delegate 回调（可能不在主线程），派发到主线程刷新菜单/角标。"""
        mainthread.on_main(lambda: self._set_update_ready_ui(version))

    def _set_update_ready_ui(self, version):
        try:
            self.mi_update_ready.title = ("重启以更新到 %s" % version) if version else "重启以更新"
            self.mi_update_ready.show()
            self._refresh_menubar_badge()
        except Exception as e:
            print("[shotbox] set update ready ui failed:", e, flush=True)

    def do_install_update(self, _):
        """菜单『重启以更新到 x.y.z』：立即调用 Sparkle 的安装回调（不必等用户手动退出 App）。"""
        if not updater.install_now():
            print("[shotbox] install_now: no pending update handler", flush=True)

    def _open_url(self, url):
        """在系统默认浏览器打开外链（URL 已在 web 端做 https + 域名白名单校验）。"""
        try:
            subprocess.Popen(["/usr/bin/open", str(url)])
        except Exception as e:
            print("[shotbox] open url failed:", e, flush=True)

    def _entity_open(self, url):
        """实体动作：系统打开 url/tel/mailto（scheme 已在 web 端限定 http/https/tel/mailto/facetime）。
        用户发起、针对自己内容里检测到的链接，走系统 open 路由到默认浏览器/电话/邮件。"""
        try:
            subprocess.Popen(["/usr/bin/open", str(url)])
        except Exception as e:
            print("[shotbox] entity open failed:", e, flush=True)

    def _share(self, path):
        """一键分享：唤起 macOS 系统分享面板（AirDrop/信息/邮件/存到文件…）。"""
        def _do():
            try:
                from AppKit import NSSharingServicePicker, NSMakeRect, NSMinYEdge
                from Foundation import NSURL
                if not path or not os.path.exists(str(path)):
                    return
                url = NSURL.fileURLWithPath_(str(path))
                picker = NSSharingServicePicker.alloc().initWithItems_([url])
                self._share_picker = picker   # 自持有防 GC
                win = window._state.get("window")
                view = win.contentView() if win is not None else None
                if view is not None:
                    b = view.bounds()
                    rect = NSMakeRect(b.size.width / 2.0 - 1, max(0, b.size.height - 64), 2, 2)
                    picker.showRelativeToRect_ofView_preferredEdge_(rect, view, NSMinYEdge)
                else:
                    window.show(source="share")  # 没窗口先开窗，让用户再点一次（来源=分享按钮）
            except Exception as e:
                print("[shotbox] share failed:", e, flush=True)
        mainthread.on_main(_do)

    def do_open_settings(self, _):
        """菜单「设置…」→ 打开（或聚焦）独立设置窗口，不再拉起主窗口。"""
        window.show_settings()

    def reveal_data(self):
        """设置 · 隐私与数据 ·「在访达中显示」：打开资料库所在的数据目录。"""
        try:
            subprocess.Popen(["/usr/bin/open", str(config.DATA)])
        except Exception as e:
            print("[shotbox] reveal data failed:", e, flush=True)

    def do_open_clipboard(self, _):
        """菜单「剪贴板 · 片段…」→ 打开主窗口并进入剪贴板/片段管理页。"""
        window.show_clipboard(source="menu")

    def _refresh_hotkey_labels(self):
        """菜单项标题尾部显示各动作当前启用的自定义快捷键（肌肉记忆）。仅主线程调用。"""
        try:
            hks = config.load_config().get("hotkeys") or {}
        except Exception:
            hks = {}

        def lbl(base, action):
            h = hks.get(action) or {}
            if h.get("enabled") and h.get("label"):
                return base + "    " + h["label"]
            return base
        try:
            self.mi_region.title = lbl("区域截图", "shutter_region")
            self.mi_window.title = lbl("窗口截图", "shutter_window")
            self.mi_full.title = lbl("全屏截图", "shutter_fullscreen")
            self.mi_text.title = lbl("截取文字", "capture_text")
            self.mi_previous.title = lbl("截上次区域", "capture_previous")
            self.mi_scroll.title = lbl("滚动长截图…", "scroll_capture")
            self.mi_open.title = lbl("打开 Shotbox 窗口", "open_window")
        except Exception as e:
            print("[shotbox] refresh hotkey labels failed:", e, flush=True)

    def _prewarm_ocr(self):
        """启动后台预热 RapidOCR 引擎（加载 ONNX 模型 ~1-2s），让首张截图 OCR 不卡。"""
        try:
            from . import ocr
            ocr.prewarm()
        except Exception as e:
            print("[shotbox] ocr prewarm failed:", e, flush=True)

    def _startup_maintenance(self):
        """启动维护（后台、非 UI）：清回收站过期项 + 时间衰减过期验证码降 trash + 每日清理建议。"""
        service.upgrade_plist()
        try:
            from . import decay
            db.purge_recycled(int(config.load_config().get("cleanup_days", 10)))
            decay.run()
            self.refresh_count()
        except Exception as e:
            print("[shotbox] startup maintenance failed:", e, flush=True)
        self._cleanup_digest_check()
        threading.Thread(target=self._cleanup_digest_loop, daemon=True).start()

    def _cleanup_digest_loop(self):
        """每 4 小时检查一次（跨天时才真正触发），让长期不重启的实例也能收到每日建议。"""
        while True:
            time.sleep(4 * 3600)
            self._cleanup_digest_check()

    def _cleanup_digest_check(self):
        """每日「建议删图」：一天一次，先把过期项降 trash，再统计待清理数，够多就通知建议清理，
        保持截图库轻盈。只建议、不自动删（删除权始终在用户）。失败静默。"""
        try:
            import datetime
            cfg = config.load_config()
            today = datetime.date.today().isoformat()
            if cfg.get("last_cleanup_digest") == today:
                return
            from . import decay, notify
            decay.run()
            n = len(db.cleanup_candidates(limit=2000))
            config.update_config(lambda c: c.__setitem__("last_cleanup_digest", today))
            self.refresh_count()
            if n >= 5:
                notify.notify("Shotbox · 清理建议",
                              f"有 {n} 张截图可能不再需要，点开「待清理」看看",
                              "保持你的截图库轻盈")
        except Exception as e:
            print("[shotbox] cleanup digest failed:", e, flush=True)

    # ———————————— 全局热键助手（编译版 Swift 子进程，零权限，可配置）————————————
    # 用 os.posix_spawn 而非 subprocess.Popen：后者会等内部 errpipe，长生命 GUI 子进程
    # （NSApplication 派生 XPC 持有该 fd）会让 _execute_child 永久卡死、冻结整个进程。
    def _start_hotkey(self):
        """启停全流程持锁（可重入锁，内部重入 _stop_hotkey_locked 不会自锁）：防止看门狗/
        record_hotkey/设置页保存三方并发调用时互相踩 hotkey_pid、同时 spawn 出孤儿助手。
        返回 True=按当前配置正常就绪（含『确实无激活热键』这一合法态），
        False=注册文件写入失败或助手进程起不来（调用方/其它 API 可据此感知失败）。"""
        import json
        rec = getattr(self, "_record", None)
        if rec is not None and rec.is_recording():
            # 录制期间助手必须保持停用（否则它会先把正在录的组合吃掉）；录制结束时由 restart 回调统一重起
            print("[shotbox] hotkey restart deferred: recording in progress", flush=True)
            return True
        with self._hotkey_lock:
            self._stop_hotkey_locked()
            if getattr(self, "_hk_suspended", False):
                return True     # 引导小窗正在录键，收起时再起
            try:
                # 落盘规整后的固定热键用户设置（持配置锁读改写，不冲掉别的线程同期写入）
                cfg = config.update_config(lambda c: None)
            except Exception as e:
                cfg = config.load_config()
                print("[shotbox] save hotkey config failed:", e, flush=True)
                try:
                    notify.notify("Shotbox · 热键保存失败", "设置未能写入磁盘：%s" % e)
                except Exception:
                    pass
            hks = config.normalize_hotkeys(cfg.get("hotkeys"), cfg.get("hotkey"))
            # helper 实际注册表 = 固定 enabled 热键 + 每个绑了独立键的片段（动态）。
            # 和用户 config 分离：片段热键存 snippets 表、不该混进 config.hotkeys（会被 normalize 丢弃）。
            active = {}
            for action, hk in hks.items():
                if hk.get("enabled") and hk.get("keyCode") and hk.get("mask"):
                    active[action] = {"keyCode": hk["keyCode"], "mask": hk["mask"],
                                      "path": hk["path"], "enabled": True}
            try:
                for s in clipboard_store.snippets_with_hotkey():
                    active["snip_%d" % s["id"]] = {
                        "keyCode": s["hk_keycode"], "mask": s["hk_mask"],
                        "path": "/api/qp/snippet-paste/%d" % s["id"], "enabled": True}
            except Exception as e:
                print("[shotbox] gather snippet hotkeys failed:", e, flush=True)
            if not active:
                print("[shotbox] no active hotkeys", flush=True)
                return True
            if os.environ.get("SHOTBOX_NO_HOTKEY"):
                # 开发/测试实例：不注册全局热键，避免与用户正在跑的正式实例抢同一组合键
                print("[shotbox] hotkey helper disabled by SHOTBOX_NO_HOTKEY", flush=True)
                return True
            active_path = str(config.DATA / "hotkeys_active.json")
            try:
                with open(active_path, "w", encoding="utf-8") as f:
                    json.dump({"hotkeys": active}, f, ensure_ascii=False)
            except Exception as e:
                print("[shotbox] write active hotkeys failed:", e, flush=True)
                try:
                    notify.notify("Shotbox · 热键保存失败", "无法写入热键注册文件：%s" % e)
                except Exception:
                    pass
                return False
            if not os.path.exists(HOTKEY_BIN):
                print("[shotbox] hotkey helper not found:", HOTKEY_BIN, flush=True)
                return False
            try:
                # helper 输出落日志：GUI 启动下 stderr 进黑洞，注册失败/异常退出无从查起
                hlog = os.path.expanduser("~/Library/Logs/Shotbox-hotkey.log")
                fa = [(os.POSIX_SPAWN_OPEN, 1, hlog, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644),
                      (os.POSIX_SPAWN_DUP2, 1, 2)]
                # 不能原样传 os.environ：里面的 __CFBundleIdentifier=<Bundle ID> 是
                # AppKit 用来标记"这个进程是哪个 App bundle 的实例"的内部变量，助手继承后
                # 会被 LaunchServices 登记成同一 bundleID 下的第二个运行实例（lsappinfo 可验证）。
                # 后果：主程序一旦异常退出（崩溃/强杀），孤儿助手仍让系统以为 Shotbox 在运行，
                # Dock/open 不再启动新主进程——表现为「退出后再也打不开」。
                hk_env = dict(os.environ)
                hk_env.pop("__CFBundleIdentifier", None)
                self.hotkey_pid = os.posix_spawn(
                    HOTKEY_BIN, [HOTKEY_BIN, active_path], hk_env, file_actions=fa)
                print(f"[shotbox] hotkey helper started ({len(active)} hotkeys: {list(active)}) pid={self.hotkey_pid}", flush=True)
                return True
            except Exception as e:
                print("[shotbox] hotkey helper start failed:", e, flush=True)
                return False

    # helper 是唯一持有全局热键的进程；它意外死亡（信号/内存压力/安全软件/多实例打架）
    # 主程序原本毫无感知，热键会静默失效到下次重启 app —— 看门狗每 30s 探活，死了自动重拉。
    # record_hotkey 期间 hotkey_pid 为 None，不会误拉。
    def _hotkey_alive(self):
        pid = self.hotkey_pid
        if not pid:
            return False
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)    # 顺带回收僵尸；(0,0)=仍在跑
            return done != pid
        except ChildProcessError:                     # 已被回收 → 信号 0 探活兜底
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
        except Exception:
            return True                               # 探活自身出错时不误判死亡

    def _hotkey_watchdog_loop(self):
        while True:
            time.sleep(30)
            logheal.check()  # 顺带：日志文件被清理软件删掉 / 超 20MB 时重建（自身不抛）
            self._hotkey_watchdog_tick()

    def _hotkey_watchdog_tick(self):
        """一次巡检：助手死了就重拉。持 _hotkey_lock 调 _start_hotkey，其中只会读 is_recording()（不取录制锁）。"""
        try:
            with self._hotkey_lock:
                dead = bool(self.hotkey_pid) and not self._hotkey_alive()
                if dead:
                    print("[shotbox] hotkey helper died, restarting", flush=True)
                    self._start_hotkey()  # 重入同一把锁，检查与重启原子完成
            if dead:
                mainthread.on_main(self._refresh_hotkey_labels)
        except Exception as e:
            print("[shotbox] hotkey watchdog error:", e, flush=True)

    def restart_hotkey(self):
        ok = self._start_hotkey()  # 内部已先 stop
        mainthread.on_main(self._refresh_hotkey_labels)  # 同步刷新菜单里的快捷键标签
        return ok

    # —— 快捷键引导小窗 ——
    def set_hotkeys_suspended(self, flag):
        """录键期间停掉助手（否则当前键被它先吃掉）。停 / 起要等子进程，放后台做。"""
        self._hk_suspended = bool(flag)
        threading.Thread(target=self._apply_hotkey_suspend, name="shotbox-hk-suspend",
                         daemon=True).start()

    def _apply_hotkey_suspend(self):
        with self._hotkey_lock:         # 锁内读最新标志：连续开关时终态一致
            if self._hk_suspended:
                self._stop_hotkey_locked()
            elif not self.hotkey_pid:
                self._start_hotkey()

    def apply_region_hotkey(self, combo):
        """与设置页录制保存同一条路：写 config → 重启热键助手；失败回滚。后台线程调。"""
        self._hk_suspended = False

        def read_old():
            return dict(config.load_config()["hotkeys"][hotkey_hint.ACTION])

        def restore(old):
            def mutate(c):
                hks = config.normalize_hotkeys(c.get("hotkeys"), c.get("hotkey"))
                hks[hotkey_hint.ACTION] = old
                c["hotkeys"] = hks
            config.update_config(mutate)

        return hotkey_hint.save_combo(
            combo, read_old=read_old,
            commit=lambda k: _commit_recorded_combo(hotkey_hint.ACTION, k),
            restart=self.restart_hotkey, restore=restore)

    def _make_record_session(self):
        return HotkeyRecordSession(
            get_hotkeys=lambda: config.load_config().get("hotkeys") or {},
            get_snippets=_snippets_with_hotkey_safe,
            commit=_commit_recorded_combo,
            stop_listening=lambda: mainthread.on_main(self._remove_record_monitor),
            restart=self._record_restart)

    # —— 按动作录制快捷键：原生 NSEvent 本地监听（WKWebView 收不到 ⌘W / ⌘Q 这类菜单键，网页里录不了）——
    # 状态机在 HotkeyRecordSession（纯逻辑，见文件前部）；这里只管：停 / 起热键助手、装 / 卸监听、8 秒计时。
    def record_hotkey(self, action):
        """HTTP 线程调用：开始给 action 录制。返回 True = 已开始，False = 已有录制在进行。
        状态在这里同步置为 recording，监听随后派发到主线程去装。"""
        token = self._record.start(action)
        if token is None:
            print("[shotbox] record_hotkey: already active", flush=True)
            return False
        self._stop_hotkey()   # 录制时停全局热键，避免当前键被助手拦截
        mainthread.on_main(lambda: self._install_record_monitor(token))
        t = threading.Timer(RECORD_TIMEOUT_S, lambda: self._record.timeout(token))
        t.daemon = True
        t.start()
        return True

    def _record_key_event(self, key_code, flags, chars):
        """录制监听回调（主线程）：只决定吞不吞键。录制中一律吞掉，交给后台线程做冲突判定、落盘、
        重启助手（评审 M3：这些要读配置、起子进程、fsync，不能占着主线程）；不在录制就放行。
        同时到达的几次按键各起一个线程，由状态机的锁串行；先到的把录制结束，后到的是空操作。"""
        if not self._record.is_recording():
            return False
        threading.Thread(target=self._record_feed_safe, args=(key_code, flags, chars),
                         name="shotbox-record-feed", daemon=True).start()
        return True

    def _record_feed_safe(self, key_code, flags, chars):
        try:
            self._record.feed(key_code, flags, chars)
        except Exception as e:
            print("[shotbox] record feed thread error:", e, flush=True)

    def _install_record_monitor(self, token):
        """主线程：装一次性本地按键监听。装不上就按取消收尾（恢复热键助手）。"""
        try:
            from AppKit import NSEvent

            def handler(event):
                try:
                    chars = ""
                    try:
                        chars = event.charactersIgnoringModifiers() or ""
                    except Exception:
                        pass
                    consumed = self._record_key_event(int(event.keyCode()), int(event.modifierFlags()), chars)
                except Exception as e:
                    print("[shotbox] record handler error:", e, flush=True)
                    consumed = True   # 录制态下出错也消费掉，避免提示音
                return None if consumed else event

            NSEVENT_KEYDOWN = 1 << 10  # NSEventMaskKeyDown
            self._record_monitor = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                NSEVENT_KEYDOWN, handler)
            print("[shotbox] record_hotkey: monitor installed, waiting for key", flush=True)
        except Exception as e:
            print("[shotbox] record_hotkey: install monitor failed:", e, flush=True)
            # abort 要重启热键助手（读配置、起子进程），不在主线程上做
            threading.Thread(target=self._record.abort, args=(token, "monitor_failed"),
                             name="shotbox-record-abort", daemon=True).start()
            return
        if not self._record.is_recording():   # 装监听前录制已经结束（例如超时先到）：立刻卸掉
            self._remove_record_monitor()

    def _remove_record_monitor(self):
        """主线程：卸掉录制监听（幂等）。"""
        mon, self._record_monitor = self._record_monitor, None
        if mon is None:
            return
        try:
            from AppKit import NSEvent
            NSEvent.removeMonitor_(mon)
        except Exception as e:
            print("[shotbox] removeMonitor failed:", e, flush=True)

    def _record_restart(self):
        """录制结束（保存 / 冲突待决 / 取消 / 超时）或冲突决定后：按当时配置重启热键助手并刷新菜单标签。"""
        self._start_hotkey()
        mainthread.on_main(self._refresh_hotkey_labels)

    # —— 原生文件夹选择面板（设置 · 通用 · 添加文件夹…）——
    def pick_folder(self):
        """HTTP 线程调用：弹原生 NSOpenPanel（只选文件夹、单选），最多等 PICK_TIMEOUT_S 秒。
        返回所选路径；用户取消返回 None；超时抛 TimeoutError（并关掉面板）；已有一个面板在选抛 RuntimeError('busy')。

        绝不用 runModal：它是应用级模态，会在主线程上嵌套一个最长两分钟的模态循环，期间框选遮罩、
        粘贴面板收不到鼠标，截图热键弹出的窗口被压在下面点不到（评审 M2）。
        设置窗口开着 → 面板挂在它上面当 sheet（窗口级模态，只锁设置窗口，别的窗口与热键照常）；
        设置窗口不在（如从旧入口调用）→ 独立的非模态面板（beginWithCompletionHandler），同样不占主线程。
        选择结果统一从 completionHandler 回来（都在主线程），写进 box 再放行等待的 HTTP 线程。"""
        if not self._pick_lock.acquire(blocking=False):
            raise RuntimeError("busy")
        try:
            done, box = threading.Event(), {}

            def finish(resp):
                try:
                    from AppKit import NSModalResponseOK
                    panel = box.get("panel")
                    if int(resp) == NSModalResponseOK and panel is not None and panel.URL() is not None:
                        box["path"] = str(panel.URL().path())
                except Exception as e:
                    box["error"] = e
                    print("[shotbox] pick_folder result failed:", e, flush=True)
                finally:
                    done.set()

            def run():
                try:
                    from AppKit import NSApplication, NSOpenPanel
                    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                    panel = NSOpenPanel.openPanel()
                    panel.setCanChooseFiles_(False)
                    panel.setCanChooseDirectories_(True)
                    panel.setAllowsMultipleSelection_(False)
                    panel.setCanCreateDirectories_(True)
                    panel.setPrompt_("添加")
                    panel.setMessage_("选择要收录新截图的文件夹")
                    box["panel"] = panel
                    win = window.settings_window()
                    if win is not None and win.isVisible():
                        panel.beginSheetModalForWindow_completionHandler_(win, finish)
                    else:
                        panel.beginWithCompletionHandler_(finish)
                except Exception as e:
                    box["error"] = e
                    print("[shotbox] pick_folder panel failed:", e, flush=True)
                    done.set()

            mainthread.on_main(run)
            if not done.wait(PICK_TIMEOUT_S):
                def close_panel():
                    try:
                        if box.get("panel") is not None:
                            box["panel"].cancel_(None)   # sheet / 独立面板都能收掉，completionHandler 以取消收尾
                    except Exception:
                        pass
                mainthread.on_main(close_panel)
                raise TimeoutError("pick folder timed out")
            if "error" in box:
                raise RuntimeError("pick folder failed: %s" % box["error"])
            return box.get("path")
        finally:
            self._pick_lock.release()

    def _stop_hotkey(self):
        with self._hotkey_lock:
            self._stop_hotkey_locked()

    def _stop_hotkey_locked(self):
        """假定调用方已持有 self._hotkey_lock（_start_hotkey 内部重入调用这个变体，
        避免通过可重入锁再打一次日志/走一次无意义的双重加锁路径）。"""
        pid = self.hotkey_pid
        self.hotkey_pid = None
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        # 有界回收（code-review 2026-09-03 HIGH-1）：持锁路径绝不无限等——助手若处于 T 态/被挂起，
        # 无超时 waitpid 会经由 _hotkey_lock 把主线程（record_hotkey 走 on_main）一起冻住。
        # 轮询 WNOHANG 最多 ~600ms，超时 SIGKILL 再非阻塞收一次；仍收不到留给看门狗下一轮 WNOHANG 回收。
        deadline = time.monotonic() + 0.6
        reaped = False
        while time.monotonic() < deadline:
            try:
                wpid, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                reaped = True  # 已被回收 / 非子进程
                break
            except Exception:
                break
            if wpid == pid:
                reaped = True
                break
            time.sleep(0.02)
        if not reaped:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                os.waitpid(pid, os.WNOHANG)
            except Exception:
                pass

    # ———————————— overlay 动作条回调（对「截后即时条」鲁棒：无 id/OCR 也能用）————————————
    def _cb_copy_text(self, rec):
        """复制文字：有 ocr_text 直接复制；即时条没有 → 后台按需 OCR（绝不阻塞主线程），完成再复制。"""
        txt = (rec.get("ocr_text") or "").strip()
        if txt:
            actions.copy_text(txt)
            return
        path = rec.get("path")
        if not path:
            overlay.show("图里没识别到文字")
            return

        def _work():
            try:
                from . import ocr
                t = (ocr.ocr_image(path)[0] or "").strip()
            except Exception:
                t = ""
            if t:
                actions.copy_text(t)          # 内部派发主线程
            else:
                overlay.show("图里没识别到文字")  # 主线程安全

        threading.Thread(target=_work, name="shotbox-ocr-ondemand", daemon=True).start()

    def _cb_discard(self, rec):
        """丢弃：有 id → 进回收站（10 天内可恢复，卡片提示「可在回收站找回」）；
        没入库的（重复 / 空白）→ 只删 Shotbox 自己数据目录里的截图文件，绝不碰用户目录。
        入库前点的丢弃由 quick_access 记下，等入库完成按 id 再调这里，不和入库线程抢文件。"""
        if rec.get("id"):
            db.recycle_ids([rec["id"]])
            self.refresh_count()
            self.refresh_recent()
        elif rec.get("path"):
            p = os.path.abspath(rec["path"])
            if p.startswith(os.path.abspath(str(config.DATA)) + os.sep):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _cb_view_in_app(self, rec):
        """「在 Shotbox 中查看」：经 pending-find 告诉主窗口打开哪条，再拉起窗口（重载即取走）。"""
        rid = rec.get("id")
        if rid:
            web.set_pending_find({"id": int(rid)})
        window.show(source="overlay")

    def _ingest_file(self, path):
        """标注「保存」：把标注后的图入库（后台线程），刷菜单/计数（不再弹条，由 annotate-save 自报）。"""
        def _work():
            try:
                from . import pipeline
                rec = pipeline.ingest(path, captured_epoch=time.time(), route="annotate")
                if rec:
                    self.refresh_count()
                    self.refresh_recent()
            except Exception as e:
                print("[shotbox] annotate ingest failed:", e, flush=True)
        threading.Thread(target=_work, daemon=True).start()

    # ———————————— 自有快门（区域 / 窗口 / 全屏 / 截文字 / 上次区域）————————————
    # 菜单触发时等菜单收起再冻结画面（否则冻结图里会带着正在淡出的菜单栏菜单）
    _MENU_SETTLE = 0.25

    def do_shutter(self, _):
        self.shutter_async("region", delay=self._MENU_SETTLE)

    def do_shutter_window(self, _):
        self.shutter_async("window", delay=self._MENU_SETTLE)

    def do_shutter_full(self, _):
        self.shutter_async("fullscreen", delay=self._MENU_SETTLE)

    def do_shutter_text(self, _):
        self.shutter_async("text", delay=self._MENU_SETTLE)

    def do_shutter_previous(self, _):
        self.shutter_async("previous", delay=self._MENU_SETTLE)

    def do_scroll_capture(self, _):
        """滚动长截图：选定前台窗口，用户滚动时定时截帧，拼接成长图入库。
        接 on_done=self.on_ingest：和其它三条捕获路（watcher/clipboard/shutter）一致，
        保存后才会刷新「最近捕获」菜单、弹确认条（此前未传，回调恒不执行）。"""
        try:
            capture_scroll.start(on_done=self.on_ingest)
        except Exception as e:
            print("[shotbox] scroll capture start failed:", e, flush=True)

    def shutter_async(self, mode="region", rect=None, auto=None, confirm=True, delay=0.0):
        """快门统一入口（菜单 / 热键 / /api/shutter）。

        mode=scroll 走滚动长截图：它自己就是异步的（框选 → 采样线程 → 确认窗），
        不能塞进 take_shot 那条阻塞路。auto/confirm 只有 scroll 用得上。
        rect：scroll 给定区域跳过框选直接开截；region / text 给定区域跳过覆盖层直接截
        （端到端自动化，web 层已用环境变量闸住）。其余 mode（window / fullscreen / previous）
        交给 capture_shutter.take_shot。delay：菜单触发时等菜单收起再冻结画面。"""
        t0 = time.perf_counter()     # 「热键请求 → 覆盖层可见」计时起点
        if mode == "scroll":
            capture_scroll.start(on_done=self.on_ingest, rect=rect, auto=auto,
                                 confirm=confirm)
            return

        def _run():
            capture_shutter.boost_thread()
            if delay:
                time.sleep(delay)
            capture_shutter.take_shot(self.tracker, self.on_ingest, mode=mode, rect=rect,
                                      t0=None if delay else t0)
        # 覆盖层 / screencapture 都会等到用户完成或取消 -> 必须后台线程，别卡住 runloop
        threading.Thread(target=_run, name="shotbox-shutter", daemon=True).start()

    # ———————————— 首启引导（主线程：首启窗口，建不出来退回提示框）————————————
    def _fire_onboarding(self, _timer):
        """首启 Timer 回调（主线程）：只跑一次。"""
        try:
            if self._onboard_timer is not None:
                self._onboard_timer.stop()
                self._onboard_timer = None
        except Exception:
            pass
        self._run_onboarding()

    def do_onboarding(self, _):
        """菜单「权限与引导…」：随时重跑引导（主线程）。"""
        mainthread.on_main(lambda: self._run_onboarding(manual=True))

    def _run_onboarding(self, manual=False):
        # 要不要抢焦点由引导自己定：第 3 步（授权后重启回来）不抢键盘
        try:
            onboarding.run(self, manual=manual)
        except Exception as e:
            print("[shotbox] onboarding run failed:", e, flush=True)

    def after_onboarding(self):
        """首启引导走完：把主窗口打开一次（来源记 onboarding）。只在这台机器第一次走完引导时做，
        从菜单重跑「权限与引导…」不再弹。扫描示范稍后若要弹，会在这个已开的窗口里直接搜。"""
        try:
            if config.load_config().get("onboard_landed"):
                return
            config.update_config(lambda c: c.__setitem__("onboard_landed", True))
            window.show(source="onboarding")
        except Exception as e:
            print("[shotbox] after onboarding failed:", e, flush=True)

    # ———————————— watcher 生命周期（非 UI，可在任意线程）————————————
    def _start_watcher(self):
        if self.paused:
            return
        with self._lock:
            try:
                self.watcher = Watcher(self.on_ingest, self.tracker)
                self.watcher.start()
                print("[shotbox] watcher started, dirs:", self.watcher.dirs, flush=True)
            except Exception as e:
                print("[shotbox] watcher start FAILED:", e, flush=True)
            try:
                _cfg = config.load_config()
                if _cfg.get("clipboard_enabled") or _cfg.get("clipboard_text_enabled"):
                    self.clip_watcher = ClipboardWatcher(self.on_ingest, self.tracker)
                    self.clip_watcher.start()
                    print("[shotbox] clipboard watcher started", flush=True)
            except Exception as e:
                print("[shotbox] clipboard watcher FAILED:", e, flush=True)

    def _stop_watchers(self):
        with self._lock:
            for w in (self.watcher, self.clip_watcher):
                try:
                    if w:
                        w.stop()
                except Exception:
                    pass
            self.watcher = None
            self.clip_watcher = None

    # ———————————— 捕获回调（后台线程！UI 必须派发到主线程）————————————
    def on_ingest(self, rec):
        try:
            self.refresh_count()
            self.refresh_recent()
            # 自有截图（快门 / 滚动）截完就弹过截后卡片：这里只更新那张卡片（存入中 → 已存），
            # 卡片已收起也不再另弹。被动 / 剪贴板路照旧：低价值不弹，其余弹一张同款卡片。
            # overlay.present 对同一 path 已有卡片时也只更新，不会双弹。
            if rec.get("capture_route") in ("shutter", "scroll") or rec.get("value_grade") == "low":
                overlay.capture_ingested(rec.get("path"), rec)
            else:
                overlay.present(rec)  # 整个 rec 传给 overlay（含 id/path/ocr_text），自身派发到主线程
        except Exception as e:
            print("[shotbox] on_ingest error:", e, flush=True)

    # ———————————— 菜单栏「最近捕获」（动态子菜单，点击即复制图）————————————
    def refresh_recent(self):
        """拉最近 N 张，主线程重建子菜单。on_ingest（后台线程）也会调，故派发到主线程。"""
        try:
            rows = db.recent(6)
        except Exception:
            return
        items = []
        for r in rows:
            at = (r["captured_at"] or "")[11:16]  # ISO 里的 HH:MM
            app_name = r["app_name"] or "截图"
            title = (r["title"] or "").strip()
            label = f"{at}  {app_name}" + (f"  {title[:16]}" if title else "")
            items.append((label, {
                "id": r["id"], "path": r["path"],
                "ocr_text": r["ocr_text"] or "", "thumb": r["thumb_path"],
            }))
        mainthread.on_main(lambda: self._rebuild_recent(items))

    def _rebuild_recent(self, items):
        try:
            try:
                self.recent_item.clear()  # 首次子菜单未建（_menu=None）会抛，忽略即可
            except Exception:
                pass
            if not items:
                self.recent_item.add(rumps.MenuItem("（暂无）"))  # 无 callback = 灰显
                return
            for label, rec in items:
                mi = rumps.MenuItem(label, callback=lambda s, r=rec: self._recent_copy(r))
                try:
                    if rec.get("thumb") and os.path.exists(rec["thumb"]):
                        mi.set_icon(rec["thumb"], dimensions=[40, 26])
                except Exception:
                    pass
                self.recent_item.add(mi)
            print(f"[shotbox] recent menu rebuilt: {len(items)} items", flush=True)
        except Exception as e:
            print("[shotbox] rebuild recent failed:", e, flush=True)

    def _recent_copy(self, rec):
        """点最近项：复制图到剪贴板（最常见的「再用」），并提示。"""
        try:
            actions.copy_image(rec["path"])
            overlay.show("已复制图片 · 可直接粘贴")
        except Exception as e:
            print("[shotbox] recent copy failed:", e, flush=True)

    def find_similar(self, rec):
        """『找同类』：后台算检索意图（关键词 / 同 app）-> 写 pending-find -> 拉起窗口。

        前端启动/refresh 时取走 pending-find 填进搜索框并设过滤。后台线程执行，UI 派发到主线程。
        """
        def worker():
            try:
                kw = ""
                title = (rec.get("title") or "").strip()
                if title and not title.endswith("无文字图像"):
                    kw = title[:24]
                app_name = rec.get("app_name") or rec.get("app") or ""
                web.set_pending_find({"q": kw, "app": app_name})
            except Exception as e:
                print("[shotbox] find_similar build payload error:", e, flush=True)
            mainthread.on_main(lambda: window.show(source="overlay"))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_count(self):
        try:
            st = db.stats()  # SQLite，任意线程安全（每次独立连接）
        except Exception:
            return
        txt = f"已收录 {st['total']} 张（{st['low']} 张不常用）"
        mainthread.on_main(lambda: self._set_count(txt))

    def _set_count(self, txt):
        try:
            self.count_item.title = txt
        except Exception:
            pass

    # ———————————— 菜单回调（rumps 在主线程调用）————————————
    def open_window(self, _):
        window.show(source="menu")

    def rescan_async(self):
        self.do_scan(None)

    def do_scan(self, _):
        with self._lock:
            if self._scanning:
                return
            self._scanning = True

        def worker():
            try:
                def prog(done, total, added):
                    if total and (done == total or done % 25 == 0):
                        txt = f"扫描中 {done}/{total} · 新增 {added}"
                        mainthread.on_main(lambda t=txt: self._set_count(t))
                res = scanmod.scan(progress=prog, tracker=self.tracker)
                overlay.show(f"扫描完成 · 新增 {res['added']} 张")
            except Exception as e:
                print("[shotbox] scan error:", e, flush=True)
            finally:
                self._scanning = False
                self.refresh_count()

        threading.Thread(target=worker, daemon=True).start()

    # ———————————— 首启第 3 步：扫桌面旧截图 + 搜索示范（2026-12-07）————————————
    DEMO_AFTER = 20          # 收进这么多张就先弹示范，剩下的接着在后台收
    WAIT_PERMISSION_S = 300  # 点了「去授权」后最多等 5 分钟
    WAIT_ONBOARDED_S = 600   # 引导的提示框还在屏上时不抢，最多等 10 分钟

    def first_scan_demo(self, wait_permission=False, demo=True):
        """桌面能读之后当场扫描已有截图（新的先收），引导走完后用扫到的真实词弹一次搜索示范。

        每台机器只做一次（config.first_scan_demo）；不授权就什么都不做，被动收录照常。
        demo=False：只收旧图不弹示范（首启第 3 步超时收起时，人多半不在，不弹窗口）。"""
        if config.load_config().get("first_scan_demo"):
            return

        def wait_for(cond, seconds):
            deadline = time.time() + seconds
            while not cond():
                if time.time() > deadline:
                    return False
                time.sleep(1.5)
            return True

        def show_demo(word, added):
            if not wait_for(lambda: config.load_config().get("onboarded"), self.WAIT_ONBOARDED_S):
                print("[shotbox] first scan demo: 引导一直没走完，不弹示范", flush=True)
                return
            web.set_pending_find({
                "q": word,
                "hint": f"从你桌面的旧截图里读到「{word}」，已经帮你搜出来了。想找哪张，打一个记得的词就行。",
            })
            print(f"[shotbox] first scan demo: 已弹示范（已收 {added} 张）", flush=True)
            window.show(source="demo")

        def worker():
            try:
                if wait_permission and not wait_for(permissions.desktop_readable, self.WAIT_PERMISSION_S):
                    print("[shotbox] first scan demo: 等桌面授权超时，不扫描", flush=True)
                    return
                if not wait_for(lambda: not self._scanning, 120):
                    print("[shotbox] first scan demo: 另一轮扫描一直没结束，放弃", flush=True)
                    return
                with self._lock:
                    if self._scanning or config.load_config().get("first_scan_demo"):
                        return
                    self._scanning = True
                    config.update_config(lambda c: c.__setitem__("first_scan_demo", True))
                texts, fired = [], []

                def fire():
                    if fired or not demo:
                        return
                    word, _n = scanmod.pick_demo_word(texts)
                    if not word:
                        return
                    fired.append(word)
                    threading.Thread(target=show_demo, args=(word, len(texts)), daemon=True).start()

                def on_added(rec):
                    if len(texts) < 400:
                        texts.append(rec.get("ocr_text") or "")
                    if len(texts) >= self.DEMO_AFTER:
                        fire()

                def prog(done, total, added):
                    if total and (done == total or done % 25 == 0):
                        txt = f"扫描中 {done}/{total} · 新增 {added}"
                        mainthread.on_main(lambda t=txt: self._set_count(t))
                try:
                    res = scanmod.scan(progress=prog, tracker=self.tracker, newest_first=True,
                                       origin="scan", on_added=on_added)
                finally:
                    self._scanning = False
                    self.refresh_count()
                print(f"[shotbox] first scan demo: 扫描完成 {res}", flush=True)
                fire()
                if not fired:
                    overlay.show("桌面上没找到旧截图，之后截的图会自动收进来" if not res["added"]
                                 else f"扫描完成 · 新增 {res['added']} 张")
            except Exception as e:
                print("[shotbox] first scan demo failed:", e, flush=True)

        threading.Thread(target=worker, name="shotbox-first-scan", daemon=True).start()

    def toggle_pause(self, _sender):
        self.apply_pause(not self.paused)

    def set_paused(self, paused):
        self.apply_pause(bool(paused))

    def apply_pause(self, paused):
        if paused == self.paused:
            return
        self.paused = paused
        if paused:
            self._stop_watchers()
        else:
            threading.Thread(target=self._start_watcher, daemon=True).start()
        mainthread.on_main(lambda: self._set_pause_ui(paused))

    def _set_pause_ui(self, paused):
        try:
            self.pause_item.title = "恢复收录" if paused else "暂停收录"
            self._refresh_menubar_badge()
        except Exception:
            pass

    def _menubar_badge_text(self):
        """暂停 ⏸ / 更新就绪 ⬆︎ 的菜单栏文字角标组合，两个状态互不清除对方。"""
        badge = ""
        if self.paused:
            badge += "⏸"
        try:
            if updater.ready_version():
                badge += "⬆︎"
        except Exception:
            pass
        return badge

    def _refresh_menubar_badge(self):
        """图标常驻不换，角标是补充文字；无自定义图标时回落 emoji 前缀 🅢。仅主线程调用。"""
        try:
            badge = self._menubar_badge_text()
            self.title = badge if MENUBAR_ICON else ("🅢" + badge)
        except Exception:
            pass

    def restart_watcher(self):
        """设置变更后重建 watcher（非 UI）。"""
        self._stop_watchers()
        if not self.paused:
            threading.Thread(target=self._start_watcher, daemon=True).start()

    def quit_app(self, _):
        try:
            self.tracker.stop()
            self._stop_watchers()
            self._stop_hotkey()
        except Exception:
            pass
        rumps.quit_application()


def _running_instance():
    try:
        with urllib.request.urlopen(
            f"http://{config.WEB_HOST}:{config.WEB_PORT}/health", timeout=1.0
        ) as r:
            return r.read(8) == b"ok"
    except Exception:
        return False


def _ask_running_to_show():
    """通知已在运行的实例把窗口拉到前台（本进程随后退出）。失败重试一次（更短超时）；
    仍失败不再静默——弹系统通知告知用户「App 还在跑，去菜单栏打开」，好过用户以为
    双击没反应、反复重试。这里没有运行中的 rumps.App 上下文（本进程即将退出，不会
    进 Shotbox().run()），notify.notify 内部对 rumps 不可用时会自动落到 osascript，
    走的正是这条兜底路径。"""
    url = f"http://{config.WEB_HOST}:{config.WEB_PORT}/api/show-window"
    last_err = None
    for timeout in (1.5, 1.0):
        try:
            urllib.request.urlopen(url, data=b"{}", timeout=timeout).read()
            return
        except Exception as e:
            last_err = e
            # code-review 2026-09-03 MEDIUM-1：超时意味着请求可能已送达并被处理（/api/show-window 无幂等），
            # 再发一次会让 window_open(dock) 双计数——只在连接层失败（拒绝/重置，肯定没送达）时才重试。
            reason = getattr(e, "reason", e)
            if isinstance(e, (socket.timeout, TimeoutError)) or isinstance(reason, (socket.timeout, TimeoutError)):
                break
            if not isinstance(reason, OSError):
                break
    print("[shotbox] ask running to show failed after retry:", last_err, flush=True)
    try:
        notify.notify("Shotbox 已在运行", "点一下菜单栏图标即可打开窗口")
    except Exception as e:
        print("[shotbox] ask running to show: notify fallback failed:", e, flush=True)


def main():
    # P7-SB 摩擦事件：崩溃也是事件，尽量早装，覆盖启动阶段本身的未捕获异常。
    telemetry.install_crash_hooks()
    # 已在运行 -> 让运行中的实例把窗口拉到前面，自己退出（双击幂等，不开浏览器）
    if _running_instance():
        _ask_running_to_show()
        return
    # 日志自愈：LaunchAgent 起的进程 stdout 指向 ~/Library/Logs/Shotbox.log，被清理软件删了就重建
    # （之后由热键看门狗每 30s 复查）。终端 / 管道 / 开发运行不动。
    logheal.check()
    try:
        from AppKit import NSApplication
        NSApplication.sharedApplication().setActivationPolicy_(1)  # accessory：仅菜单栏
    except Exception:
        pass
    Shotbox().run()


if __name__ == "__main__":
    main()
