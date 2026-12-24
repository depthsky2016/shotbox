"""首启窗口：一个窗口里三步，定截图键 → 允许屏幕录制 → 当场截第一张。

结构：上半部分是纯逻辑（FlowModel 状态 + Flow 流程控制，不碰 AppKit，副作用走可注入的回调，
tests/test_onboarding_window.py 直接测）；下半部分是 AppKit 外壳 Shell。
键帽、按钮、录键规则和键盘面板全部复用 hotkey_hint。
阶段落在 config.onboard_stage（key / screen / try / done），授权屏幕录制要重启一次，回来接着走。
"""
import functools
import threading

from . import capture_shutter, config, hotkey_hint, mainthread, onboarding, permissions, telemetry

TRY_TIMEOUT_S = 300.0       # 第 3 步没动静多久自己收起
DONE_HOLD_S = 1.5           # 「截好了」停多久

TITLE_KEY = "你的截图键"
SUB_KEY = "按这组键框选屏幕。截下的图自动存好，\n以后搜图里的字就能找回来。"
HINT_KEY = "想换就直接按一组新的，两个键也可以。"
STATS_LINE1 = "默认开启匿名使用统计，只记功能用了几次和失败原因，"
STATS_LINE2 = "不含截图和文字。"
STATS_LINK = "关闭统计"
STATS_OFF = "已关闭统计"
TITLE_SCREEN = "允许 Shotbox 截屏"
SUB_SCREEN = "macOS 要你点一次同意。截下的图只存在这台 Mac 上。"
OPEN_SCREEN = "去开启"
LATER = "以后再说"
TRY_PREFIX = "现在按"
TRY_SUFFIX = "截一张"
SUB_TRY = "拖一下选个区域就行。"
DONE_TEXT = "截好了。以后都这样用。"

STAGES = {1: "key", 2: "screen", 3: "try"}
_STEP_EVENT = {1: 1, 2: 2, 3: 5}      # 窗口第几步 → 埋点步号（跟内容走）
_KEY_ESC = 53
_MOD_FLAGS = (1 << 17) | (1 << 18) | (1 << 19) | (1 << 20)


# ============================================================
# 纯逻辑
# ============================================================
def initial_step(stage, granted, manual=False):
    """打开时从第几步开始。菜单重跑一律第 1 步；停在 screen / try（授权后重启回来）按授权接续。"""
    if not manual and stage in onboarding.RESUME_STAGES:
        return 3 if granted else 2
    return 1


class FlowModel:
    """当前步、按钮标题、提示行、跳过规则。pick 复用小窗同一个 PickModel。"""

    def __init__(self, current, hotkeys=None, snippets=(), granted=False, stats_off=False, step=1):
        self.pick_model = hotkey_hint.PickModel(current, hotkeys, snippets)
        self.granted = bool(granted)
        self.stats_off = bool(stats_off)
        self.step = step
        self.captured = False
        self.finished = False

    @property
    def current(self):
        return self.pick_model.current

    @property
    def new(self):
        return self.pick_model.new

    @property
    def saving(self):
        return self.pick_model.saving

    def key_label(self):
        """大键帽上显示的键。"""
        return (self.new or self.current).get("label", "")

    def changed(self):
        """录到了一组能用、且和现在不一样的键。"""
        m = self.pick_model
        if not m.new or m.kind == "taken":
            return False
        return (m.new["keyCode"], m.new["mask"]) != (m.current.get("keyCode"), m.current.get("mask"))

    def primary_title(self):
        if self.changed():
            return "用 %s" % self.new["label"]
        return "就用 %s" % self.current.get("label", "")

    def needs_save(self):
        """换了键，或现在这组被停用着（「就用」也得让它生效）。"""
        return self.changed() or self.current.get("enabled") is False

    def note(self):
        """录键区下面那一行 → (kind, 文字)。"""
        m = self.pick_model
        return (m.kind, m.text) if m.kind else ("hint", HINT_KEY)

    def pick(self, combo):
        self.pick_model.pick(combo)

    def begin_save(self):
        if self.saving:
            return False
        self.pick_model.saving = True
        return True

    def finish_save(self, ok):
        """不走 PickModel.finish_save：那里发的是截后小窗的 hotkey_hint 埋点。
        返回成功时的埋点动作（change_2 / change_3 / change_4 / change_sys / keep）。"""
        m = self.pick_model
        m.saving = False
        if not ok:
            m.kind = "failed"
            m.text = "没换成，仍是 %s" % m.current.get("label", "")
            return None
        if not self.changed():
            m.current = dict(m.current, enabled=True)
            return "keep"
        action = hotkey_hint.changed_extra(m.new).replace("changed_", "change_")
        m.current = dict(m.new, enabled=True)
        m.new, m.kind, m.text = None, "", ""
        return action

    def next_after_key(self):
        return 3 if self.granted else 2


def _guarded(fn):
    """按钮 / 回调入口：出任何异常都收场（标记走完、恢复热键、关窗），不让首启窗口卡住 App。"""
    @functools.wraps(fn)
    def wrap(self, *a, **kw):
        if self.model.finished:
            return None
        try:
            return fn(self, *a, **kw)
        except Exception as e:
            print("[shotbox] onboarding step failed:", fn.__name__, e, flush=True)
            self.abort()
            return None
    return wrap


def _run_in_thread(fn):
    threading.Thread(target=fn, name="shotbox-onboard", daemon=True).start()


def _delayed(seconds, fn):
    t = threading.Timer(seconds, lambda: mainthread.on_main(fn))
    t.daemon = True
    t.start()
    return t


class Flow:
    """流程控制。shell 是窗口外壳（render / show / hide / close / is_key / yield_front）。
    所有方法在主线程调（captured 除外，它自己切回主线程）。"""

    def __init__(self, app, model, shell, run_bg=_run_in_thread, delayed=_delayed,
                 on_main=mainthread.on_main):
        self.app, self.model, self.shell = app, model, shell
        self._run_bg, self._delayed, self._on_main = run_bg, delayed, on_main
        self._timer = None
        self._suspended = False
        self._listening = False

    # —— 进出各步 ——
    def start(self):
        self._enter(self.model.step)
        # 走过新首启的设备：截后卡片不再带「下次按…」那一行
        config.update_config(lambda c: c.update({"hotkey_hint_shown": True}))

    def restart(self, model):
        """窗口还开着时从菜单重跑：回到第 1 步。"""
        self._leave()
        self.model = model
        self._enter(model.step)

    def _enter(self, step):
        self.model.step = step
        config.update_config(lambda c: c.__setitem__("onboard_stage", STAGES[step]))
        self.shell.render(self)
        if step == 3:
            self._listen(True)
            self._timer = self._delayed(TRY_TIMEOUT_S, self.timeout)
            self.shell.yield_front()
        else:
            self.shell.show()
            if step == 1 and self.shell.is_key():    # 本来就是 key（菜单重跑）：不会再收到通知
                self.suspend(True)
        onboarding._step(_STEP_EVENT[step])

    def _leave(self):
        self._cancel_timer()
        self._listen(False)
        self._resume_hotkeys()

    def _goto(self, step):
        self._leave()
        self._enter(step)

    def _cancel_timer(self):
        t, self._timer = self._timer, None
        if t is not None:
            t.cancel()

    def _listen(self, on):
        if on == self._listening:
            return
        self._listening = on
        if on:
            capture_shutter.add_capture_listener(self.captured)
        else:
            capture_shutter.remove_capture_listener(self.captured)

    # —— 全局热键暂停（只在第 1 步录键时）——
    def suspend(self, flag):
        """键盘面板成为 / 失去 key window 时调。"""
        if not flag:
            self._resume_hotkeys()
            return
        m = self.model
        if m.finished or m.step != 1 or m.saving:
            return
        self._call_suspend(True)

    def _resume_hotkeys(self):
        if self._suspended:
            self._call_suspend(False)

    def _call_suspend(self, flag):
        fn = hotkey_hint.HOOKS.get("suspend")
        if not fn:
            return
        try:
            fn(flag)
            self._suspended = flag
        except Exception as e:
            print("[shotbox] onboarding hotkey suspend failed:", e, flush=True)

    # —— 第 1 步 ——
    @_guarded
    def key(self, key_code, flags, chars):
        if self.model.step != 1 or self.model.saving:
            return
        from .app import interpret_record_key    # 设置页录制用的同一套解释
        if key_code == _KEY_ESC and not (flags & _MOD_FLAGS):
            return
        kind, combo = interpret_record_key(key_code, flags, chars)
        if kind == "combo":
            self.model.pick(combo)
            self.shell.render(self)

    @_guarded
    def choose_system(self):
        if self.model.step != 1:
            return
        self.model.pick(hotkey_hint.SYSTEM_COMBO)
        self.shell.render(self)

    @_guarded
    def open_settings(self):
        self.shell.stay_behind()

        def _w():
            try:
                permissions.open_pane("keyboard")
            except Exception as e:
                print("[shotbox] open keyboard settings failed:", e, flush=True)
        self._run_bg(_w)

    @_guarded
    def disable_stats(self):
        if self.model.stats_off:
            return
        onboarding._step(4, "skip")        # 关之前发；发不出去不强求
        config.update_config(lambda c: c.__setitem__("telemetry_enabled", False))
        self.model.stats_off = True
        self.shell.render(self)

    @_guarded
    def confirm_key(self):
        m = self.model
        if m.step != 1 or m.saving:
            return
        if not m.needs_save():
            onboarding._step(1, "keep")
            self._goto(m.next_after_key())
            return
        combo = dict(m.new if m.changed() else m.current)
        m.begin_save()
        self.shell.render(self)

        def _w():
            ok = False
            try:
                fn = hotkey_hint.HOOKS.get("save")
                ok = bool(fn and fn(combo))
            except Exception as e:
                print("[shotbox] onboarding save hotkey failed:", e, flush=True)
            self._on_main(lambda: self._saved(m, ok))
        self._run_bg(_w)

    @_guarded
    def _saved(self, model, ok):
        if model is not self.model:
            return
        self._resume_hotkeys()             # 保存那条路会重启助手；这里再对一次状态，绝不留着暂停
        action = model.finish_save(ok)
        if action is None:
            self.shell.render(self)
            if self.shell.is_key():
                self.suspend(True)         # 还在录键，接着停
            return
        onboarding._step(1, action)
        self._goto(model.next_after_key())

    # —— 第 2 步 ——
    @_guarded
    def open_screen(self):
        if self.model.step != 2:
            return
        onboarding._step(2, "open")
        self.shell.hide()                  # 让位给引导窗和系统设置；授权到手后现有逻辑重启 App
        capture_shutter._open_screen_guide(on_dismiss=self.guide_dismissed)

    @_guarded
    def guide_dismissed(self):
        if self.model.step == 2:
            self.shell.show()

    # —— 第 2、3 步的「以后再说」——
    @_guarded
    def later(self):
        step = self.model.step
        if step not in (2, 3) or self.model.captured:
            return
        onboarding._step(_STEP_EVENT[step], "skip")
        self.finish(land=True)

    # —— 第 3 步 ——
    def captured(self, _rec=None):
        """截图线程回调。"""
        self._on_main(self._captured)

    @_guarded
    def _captured(self):
        m = self.model
        if m.step != 3 or m.captured:
            return
        m.captured = True
        self._cancel_timer()
        self._listen(False)
        onboarding._step(5, "done")
        self.shell.render(self)
        # 截成的人落到主窗口要看到刚截的那张：旧图照收，但不弹搜索示范（它会把这张盖掉）
        self._timer = self._delayed(DONE_HOLD_S, lambda: self.finish(land=True, demo=False))

    @_guarded
    def timeout(self):
        if self.model.step != 3 or self.model.captured:
            return
        onboarding._step(5, "timeout")
        self.finish(land=False, demo=False)

    # —— 收场 ——
    def finish(self, land=True, demo=True):
        if self.model.finished:
            return
        self.model.finished = True
        for step in (self._leave, self.shell.close, onboarding._mark_done):
            try:
                step()
            except Exception as e:
                print("[shotbox] onboarding finish failed:", e, flush=True)
        onboarding._step(9, "done")
        self._run_bg(lambda: self._scan_old(demo))
        if land:
            onboarding._land(self.app)

    def abort(self):
        self.finish(land=True)

    def _scan_old(self, demo):
        """桌面读得到就在后台扫旧图（放在收场时：第一张是用户自己截的，中途授权重启也不丢示范）。
        读不到不弹框，主窗口空库那一屏有「收进桌面旧截图」。后台线程。"""
        try:
            readable = permissions.desktop_readable()
            telemetry.track_permission("fda", "granted" if readable else "denied")
            if readable and self.app is not None and hasattr(self.app, "first_scan_demo"):
                self.app.first_scan_demo(wait_permission=False, demo=demo)
        except Exception as e:
            print("[shotbox] start first scan failed:", e, flush=True)


# ============================================================
# 入口
# ============================================================
_ACTIVE = None


def start(app, manual=False):
    """主线程。建不出窗口就抛异常（调用方退回提示框流程），抛之前恢复热键、撤掉监听。"""
    global _ACTIVE
    cfg = config.load_config()
    granted = permissions.screen_recording_ok()
    telemetry.track_permission("screen_recording", "granted" if granted else "denied")
    current, hotkeys, snippets = hotkey_hint.current_context()
    model = FlowModel(current, hotkeys, snippets, granted=granted,
                      stats_off=not cfg.get("telemetry_enabled", True),
                      step=initial_step(cfg.get("onboard_stage"), granted, manual))
    flow = _ACTIVE
    try:
        if flow is not None and not flow.model.finished:
            flow.restart(model)
            return flow
        flow = Flow(app, model, Shell())
        _ACTIVE = flow
        flow.start()
        return flow
    except Exception:
        if flow is not None:
            flow.model.finished = True
            for step in (flow._leave, flow.shell.close):
                try:
                    step()
                except Exception as e:
                    print("[shotbox] onboarding cleanup failed:", e, flush=True)
        _ACTIVE = None
        raise


# ============================================================
# AppKit（只在主线程）
# ============================================================
import objc  # noqa: E402
from AppKit import (  # noqa: E402
    NSApplication, NSView, NSColor, NSBezierPath, NSMakeRect, NSMakePoint,
    NSBackingStoreBuffered, NSScreen, NSEvent,
)

_hex, _text, _rounded = hotkey_hint._hex, hotkey_hint._text, hotkey_hint._rounded
_SEMI = hotkey_hint._W_SEMIBOLD
_PAD = hotkey_hint._PAD

WIN_W, TRY_W = 460.0, 360.0
KEYS_TOP, KEYS_H = 118.0, hotkey_hint.KEYS_H
NOTE_TOP = KEYS_TOP + KEYS_H + 10.0
SCREEN_H, TRY_H = 160.0, 156.0
_NONACTIVATING = 1 << 7
_LEVEL_FLOATING, _LEVEL_NORMAL = 3, 0


def window_size(step, note_kind="hint"):
    if step == 1:
        note_h = 40.0 if note_kind == "sys" else 20.0
        return WIN_W, NOTE_TOP + note_h + 14.0 + 34.0 + 16.0 + 12.0 + 34.0 + 14.0
    if step == 2:
        return WIN_W, SCREEN_H
    return TRY_W, TRY_H


def _buttons_top(note_kind):
    return NOTE_TOP + (40.0 if note_kind == "sys" else 20.0) + 14.0


class ShotboxOnboardPanel(hotkey_hint.ShotboxHintPanel):
    """与录键小窗同一套键盘处理；第 3 步不许成为 key（不抢键盘）。"""

    def canBecomeKeyWindow(self):
        return bool(getattr(self, "_key_ok", True))


class ShotboxOnboardView(NSView):
    @objc.python_method
    def setup(self, shell):
        self._shell = shell

        def btn(style, title, action, size):
            v = hotkey_hint.ShotboxHintButton.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 10))
            v.setup(style, title, action, size)
            v.setHidden_(True)
            self.addSubview_(v)
            return v

        f = lambda name: (lambda: getattr(self._shell.flow, name)())
        self.sys_link = btn("link", hotkey_hint.SYS_LINK, f("choose_system"), 13.5)
        self.settings_btn = btn("plain", hotkey_hint.OPEN_SETTINGS, f("open_settings"), 13.5)
        self.key_btn = btn("primary", "", f("confirm_key"), 14.5)
        self.stats_link = btn("link", STATS_LINK, f("disable_stats"), 12.0)
        self.open_btn = btn("primary", OPEN_SCREEN, f("open_screen"), 14.5)
        self.later_btn = btn("plain", LATER, f("later"), 14.5)
        return self

    @objc.python_method
    def refresh(self):
        m = self._shell.flow.model
        b = self.bounds()
        for v in self.subviews():
            v.setHidden_(True)

        def place(v, x, y, w, h):
            v.setFrame_(NSMakeRect(x, y, w, h))
            v.setHidden_(False)
            v.setNeedsDisplay_(True)

        def width(title, size=14.5, pad=32.0):
            return hotkey_hint.text_width(title, size, _SEMI) + pad

        right = b.size.width - _PAD
        if m.step == 1:
            kind = m.note()[0]
            y = _buttons_top(kind)
            self.key_btn.set_state(m.primary_title(), not m.saving)
            w = width(m.primary_title())
            place(self.key_btn, right - w, y, w, 34.0)
            place(self.sys_link, _PAD, y + 6.0, width(hotkey_hint.SYS_LINK, 13.5, 4.0), 22.0)
            if kind == "sys":
                sw = width(hotkey_hint.OPEN_SETTINGS, 13.5, 24.0)
                place(self.settings_btn, right - sw, NOTE_TOP + 5.0, sw, 30.0)
            if not m.stats_off:
                x = _PAD + hotkey_hint.text_width(STATS_LINE2, 12.0) + 8.0
                place(self.stats_link, x, y + 34.0 + 16.0 + 12.0 + 15.0,
                      width(STATS_LINK, 12.0, 4.0), 20.0)
        elif m.step == 2:
            ow, lw = width(OPEN_SCREEN), width(LATER)
            place(self.open_btn, right - ow, 108.0, ow, 34.0)
            place(self.later_btn, right - ow - 10.0 - lw, 108.0, lw, 34.0)
        elif not m.captured:
            lw = width(LATER)
            place(self.later_btn, right - lw, TRY_H - 16.0 - 34.0, lw, 34.0)
        self.setNeedsDisplay_(True)

    def isFlipped(self):
        return True

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    def viewDidChangeEffectiveAppearance(self):
        for v in self.subviews():
            v.setNeedsDisplay_(True)
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        flow = self._shell.flow
        if flow is None:
            return
        m = flow.model
        b = self.bounds()
        dark = hotkey_hint._is_dark(self)
        _hex(0x2A2A2E if dark else 0xFBFBFD).setFill()
        _rounded(b, 14.0).fill()
        if dark:
            NSColor.colorWithWhite_alpha_(1.0, 0.14).setStroke()
            edge = _rounded(NSMakeRect(0.25, 0.25, b.size.width - 0.5, b.size.height - 0.5), 14.0)
            edge.setLineWidth_(0.5)
            edge.stroke()
        ink = _hex(0xF5F5F7 if dark else 0x1D1D1F)
        sub = _hex(0xC7C7CC if dark else 0x55555C)
        muted = _hex(0xA1A1A8 if dark else 0x7A7A83)
        self._dots(m.step, b, dark)

        def draw(s, x, y, size, color, weight=0.0):
            _text(s, size, color, weight).drawAtPoint_(NSMakePoint(x, y))

        if m.step == 1:
            draw(TITLE_KEY, _PAD, 36.0, 18.0, ink, _SEMI)
            _text(SUB_KEY, 14.5, sub, wrap=True).drawWithRect_options_(
                NSMakeRect(_PAD, 66.0, b.size.width - 2 * _PAD, 44.0), 1)
            hotkey_hint.draw_key_area(
                NSMakeRect(_PAD, KEYS_TOP, b.size.width - 2 * _PAD, KEYS_H), m.key_label(), dark)
            kind, text = m.note()
            if kind == "sys":
                sw = self.settings_btn.frame().size.width
                text = text.replace(" 截屏", "\n截屏")     # 断在层级之间，和小窗一个样
                _text(text, 13.5, muted, wrap=True).drawWithRect_options_(
                    NSMakeRect(_PAD, NOTE_TOP + 1.0, b.size.width - 2 * _PAD - sw - 10.0, 40.0), 1)
            else:
                color = muted if kind == "hint" else _hex(0xFFC266 if dark else 0x9A5B00)
                draw(text, _PAD, NOTE_TOP, 13.5, color)
            line = _buttons_top(kind) + 34.0 + 16.0
            (NSColor.colorWithWhite_alpha_(1.0, 0.12) if dark
             else NSColor.colorWithWhite_alpha_(0.0, 0.08)).setFill()
            NSBezierPath.fillRect_(NSMakeRect(_PAD, line, b.size.width - 2 * _PAD, 1.0))
            if m.stats_off:
                draw(STATS_OFF, _PAD, line + 12.0, 12.0, muted)
            else:
                draw(STATS_LINE1, _PAD, line + 12.0, 12.0, muted)
                draw(STATS_LINE2, _PAD, line + 29.0, 12.0, muted)
        elif m.step == 2:
            draw(TITLE_SCREEN, _PAD, 36.0, 18.0, ink, _SEMI)
            draw(SUB_SCREEN, _PAD, 66.0, 14.5, sub)
        elif m.captured:
            a = _text(DONE_TEXT, 18.0, ink, _SEMI)
            a.drawAtPoint_(NSMakePoint((b.size.width - a.size().width) / 2.0,
                                       (b.size.height - a.size().height) / 2.0 + 8.0))
        else:
            self._try_title(m.current.get("label", ""), ink, dark)
            draw(SUB_TRY, _PAD, 74.0, 14.5, sub)

    @objc.python_method
    def _try_title(self, label, ink, dark):
        """「现在按 [⌘][K] 截一张」。"""
        mid, x = 50.0, _PAD
        pre = _text(TRY_PREFIX, 18.0, ink, _SEMI)
        pre.drawAtPoint_(NSMakePoint(x, mid - pre.size().height / 2.0))
        x += pre.size().width + 8.0
        for key in hotkey_hint.split_keycaps(label):
            w = hotkey_hint.cap_width(key, 28.0, 15.0, 7.0)
            hotkey_hint.draw_keycap(key, NSMakeRect(x, mid - 14.0, w, 28.0), 15.0, 7.0, dark, True)
            x += w + 5.0
        suf = _text(TRY_SUFFIX, 18.0, ink, _SEMI)
        suf.drawAtPoint_(NSMakePoint(x + 3.0, mid - suf.size().height / 2.0))

    @objc.python_method
    def _dots(self, step, b, dark):
        x = (b.size.width - (3 * 6.0 + 2 * 8.0)) / 2.0
        for i in (1, 2, 3):
            if i == step:
                _hex(0x8C85FF if dark else 0x5A52D9).setFill()
            else:
                (NSColor.colorWithWhite_alpha_(1.0, 0.22) if dark
                 else NSColor.colorWithWhite_alpha_(0.0, 0.15)).setFill()
            NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x, 14.0, 6.0, 6.0)).fill()
            x += 14.0

    @objc.python_method
    def accessibility_text(self):
        m = self._shell.flow.model
        if m.step == 1:
            return "%s %s %s" % (TITLE_KEY, m.key_label(), m.note()[1])
        if m.step == 2:
            return "%s %s" % (TITLE_SCREEN, SUB_SCREEN)
        if m.captured:
            return DONE_TEXT
        return "%s %s %s" % (TRY_PREFIX, m.current.get("label", ""), TRY_SUFFIX)


def _visible_frame():
    p = NSEvent.mouseLocation()
    screens = list(NSScreen.screens() or [])
    chosen = NSScreen.mainScreen()
    for s in screens:
        f = s.frame()
        if (f.origin.x <= p.x <= f.origin.x + f.size.width
                and f.origin.y <= p.y <= f.origin.y + f.size.height):
            chosen = s
            break
    v = chosen.visibleFrame()
    return v.origin.x, v.origin.y, v.size.width, v.size.height


def window_origin(step, vf, w, h, margin=16.0):
    """第 1、2 步居中偏上；第 3 步缩到右上角（截后卡片在底部，互不挡）。AppKit 坐标。"""
    vx, vy, vw, vh = vf
    if step == 3:
        return vx + vw - w - margin, vy + vh - h - margin
    top = vy + vh - max(margin, vh * 0.16)
    return vx + (vw - w) / 2.0, max(vy + margin, top - h)


class Shell:
    """窗口外壳：按 flow 的状态排版、摆位、上屏 / 收起。"""

    def __init__(self):
        self.flow = None
        self._activated = False
        self._placed_step = None
        w, h = window_size(1)
        panel = ShotboxOnboardPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, w, h), _NONACTIVATING, NSBackingStoreBuffered, False)
        panel.setFloatingPanel_(True)      # 必须在 setLevel_ 之前
        panel.setLevel_(_LEVEL_FLOATING)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setBecomesKeyOnlyIfNeeded_(False)
        panel.setMovableByWindowBackground_(True)
        panel.setCollectionBehavior_((1 << 0) | (1 << 8))
        view = ShotboxOnboardView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        view.setAutoresizingMask_(18)
        view.setup(self)
        panel.setContentView_(view)
        self.panel, self.view = panel, view

    def render(self, flow):
        self.flow = flow
        panel = self.panel
        if panel is None:
            return
        panel._popup = flow                # ShotboxHintPanel 把按键和 key 状态交给它
        step = flow.model.step
        w, h = window_size(step, flow.model.note()[0])
        f = panel.frame()
        if step != self._placed_step:
            x, y = window_origin(step, _visible_frame(), w, h)
            self._placed_step = step
        else:                              # 同一步里变高：顶边不动
            x, y = f.origin.x, f.origin.y + f.size.height - h
        panel.setFrame_display_(NSMakeRect(x, y, w, h), False)
        self.view.setFrame_(NSMakeRect(0, 0, w, h))
        self.view.refresh()
        self.view.setAccessibilityLabel_(self.view.accessibility_text())

    def show(self):
        """第 1、2 步：到前面来收按键。整个首启只激活 App 一次。"""
        panel = self.panel
        if panel is None:
            return
        panel._key_ok = True
        panel.setLevel_(_LEVEL_FLOATING)
        if not self._activated:
            self._activated = True
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        panel.makeKeyAndOrderFront_(None)
        panel.makeFirstResponder_(self.view)

    def yield_front(self):
        """第 3 步：留在屏幕一角，把键盘还给原来的 App。"""
        panel = self.panel
        if panel is None:
            return
        panel.orderOut_(None)
        panel._key_ok = False
        panel.setLevel_(_LEVEL_FLOATING)
        app = NSApplication.sharedApplication()
        if app.isActive():
            app.deactivate()
        panel.orderFrontRegardless()

    def stay_behind(self):
        """打开系统设置前降到普通层级，别盖住它。"""
        if self.panel is not None:
            self.panel.setLevel_(_LEVEL_NORMAL)

    def is_key(self):
        return self.panel is not None and bool(self.panel.isKeyWindow())

    def hide(self):
        if self.panel is not None:
            self.panel.orderOut_(None)

    def close(self):
        panel, self.panel = self.panel, None
        if panel is not None:
            panel._popup = None
            panel.orderOut_(None)
