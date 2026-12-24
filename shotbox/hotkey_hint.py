"""第一次截成后的快捷键引导（稿：design/2026-12-24-快捷键引导 方向一）。

新装设备第一次用自有快门截成时，截后卡片底部多一行「下次按 [⇧][⌘][2] 就能截 · 换一个」；
点「换一个」弹出录键小窗。每台机器只出现一次（config：hotkey_hint_eligible / hotkey_hint_shown）。

遥测只发枚举，绝不发具体键位。录键只靠小窗自己是 key window 时收到的按键，不装任何全局监听。
文件上半部分是纯逻辑（无 AppKit），tests/test_hotkey_hint.py 直接测。
"""
import json
import threading

from . import config, telemetry

ACTION = "shutter_region"
MIN_CARD_AUTOCLOSE = 20.0          # 带这一行的卡片至少停这么久（秒）
SYSTEM_COMBO = {"keyCode": 21, "mask": config.HK_CMD | config.HK_SHIFT, "label": "⇧⌘4"}

TITLE = "按下你想用的截图键"
SUBTITLE = "两个键最顺手，比如 ⌘ 加一个字母。"
WARN_APPS = "有的 App 里也用这组键。截图时会先给 Shotbox。"
SYS_NOTE = "还要在 系统设置 › 键盘 › 键盘快捷键 › 截屏 里关掉系统的这一组"
SYS_LINK = "改用系统的 ⇧⌘4"
OPEN_SETTINGS = "打开系统设置"
ROW_PREFIX = "下次按"
ROW_SUFFIX = "就能截"
ROW_LINK = "换一个"

_MODIFIERS = "⌃⌥⇧⌘"

# app.py 注入：save(combo) -> bool（写 config + 重启热键助手，失败已回滚）；
# suspend(bool)（录键期间暂停全局热键，免得当前键被助手吃掉）
HOOKS = {}


# ============================================================
# 纯逻辑
# ============================================================
def split_keycaps(label):
    """「⇧⌘2」→ ["⇧","⌘","2"]；「⌥⌘Space」→ ["⌥","⌘","Space"]。"""
    s = str(label or "")
    i = 0
    while i < len(s) and s[i] in _MODIFIERS:
        i += 1
    return list(s[:i]) + ([s[i:]] if s[i:] else [])


def changed_extra(combo):
    """保存成功后的埋点枚举：⇧⌘4 → changed_sys，其余按几键组合（2～4，超过并入 4）。"""
    if is_system_combo(combo):
        return "changed_sys"
    return "changed_%d" % max(2, min(4, len(split_keycaps(combo.get("label")))))


# 只带 ⌘ 的这几组是复制、粘贴、撤销、全选、保存、退出、关窗、切换 App、聚焦搜索：
# 设成全局截图键会把它们从所有 App 里截走，直接不让用（撞别的 App 的普通组合只提示）。
_ESSENTIAL_CMD_KEYS = {8, 9, 7, 6, 0, 1, 12, 13, 48, 49}     # C V X Z A S Q W Tab Space
ESSENTIAL_TEXT = "这组键是复制、粘贴这类常用操作，换一组"


def is_essential_combo(combo):
    try:
        kc, mask = int(combo.get("keyCode", -1)), int(combo.get("mask", 0))
    except (TypeError, ValueError):
        return False
    if kc not in _ESSENTIAL_CMD_KEYS:
        return False
    return mask == config.HK_CMD or (kc == 6 and mask == config.HK_CMD | config.HK_SHIFT)


def is_system_combo(combo):
    return (bool(combo) and int(combo.get("keyCode", -1)) == SYSTEM_COMBO["keyCode"]
            and int(combo.get("mask", -1)) == SYSTEM_COMBO["mask"])


def classify(combo, hotkeys, snippets=()):
    """这组键要给什么提示：("taken", 文字) 被 Shotbox 自己的动作 / 片段占了（不能用）；
    ("sys", SYS_NOTE) 系统的 ⇧⌘4；("warn", WARN_APPS) 可能和别的 App 撞；("", "") 没事。
    撞键判断复用 config.find_hotkey_conflict（设置页同一份）。系统常用组合之外，只带一个
    修饰键的组合（⌘K 这类）几乎总有 App 在用，一并提示。"""
    if is_essential_combo(combo):
        return "taken", ESSENTIAL_TEXT
    c = config.find_hotkey_conflict(ACTION, combo["keyCode"], combo["mask"], hotkeys, snippets)
    if c and c["kind"] in ("action", "snippet"):
        who = ("片段「%s」" if c["kind"] == "snippet" else "「%s」") % c["name"]
        return "taken", "这个快捷键已被%s使用" % who
    if is_system_combo(combo):
        return "sys", SYS_NOTE
    if c or len(split_keycaps(combo.get("label"))) == 2:
        return "warn", WARN_APPS
    return "", ""


def should_decide(saved):
    return "hotkey_hint_eligible" not in (saved or {})


def is_eligible(onboarded, first_state):
    """新装判定：引导还没走完过、且首胜状态是 pending（库里一张图都没有）。拿不准按老用户。"""
    return (not onboarded) and first_state == "pending"


def row_label(saved):
    """这台机器现在该不该显示那一行 → 当前区域截图键的 label；None = 不显示。
    saved = config.json 原始内容。区域截图热键被停用时也不显示（按了没用）。"""
    saved = saved if isinstance(saved, dict) else {}
    if saved.get("hotkey_hint_eligible") is not True or saved.get("hotkey_hint_shown"):
        return None
    hk = (saved.get("hotkeys") or {}).get(ACTION)
    if not isinstance(hk, dict):
        hk = config.default_hotkeys()[ACTION]
    if hk.get("enabled") is False:
        return None
    return str(hk.get("label") or config.default_hotkeys()[ACTION]["label"])


def card_autoclose(seconds):
    """带那一行的卡片的自动收起秒数：至少 20 s；用户设的 0（不自动收起）照旧。"""
    return 0.0 if seconds <= 0 else max(float(seconds), MIN_CARD_AUTOCLOSE)


def row_layout(card_w, prefix_w, cap_ws, suffix_w, link_w, pad=11.0, gap=4.0):
    """一行放得下 → {"rows": 1, "height": 34}；放不下「换一个」换到第二行。"""
    used = (pad + prefix_w + gap + sum(cap_ws) + gap * max(0, len(cap_ws) - 1)
            + gap + suffix_w + 8.0 + link_w + pad)
    rows = 1 if used <= card_w else 2
    return {"rows": rows, "height": 34.0 if rows == 1 else 54.0}


class PickModel:
    """小窗状态：current = 现在的键，new = 刚录到 / 选中的键。"""

    def __init__(self, current, hotkeys=None, snippets=()):
        self.current = dict(current)
        self.hotkeys = hotkeys or {}
        self.snippets = list(snippets or ())
        self.new = None
        self.kind, self.text = "", ""
        self.saving = False
        self.done = False          # 只结算一次埋点

    def pick(self, combo):
        if self.saving or self.done:
            return
        self.new = dict(combo)
        self.kind, self.text = classify(self.new, self.hotkeys, self.snippets)

    def can_apply(self):
        if self.saving or self.done or not self.new or self.kind == "taken":
            return False
        return (self.new["keyCode"], self.new["mask"]) != (
            self.current.get("keyCode"), self.current.get("mask"))

    def keep_title(self):
        return "还用 %s" % self.current.get("label", "")

    def apply_title(self):
        return "用 %s" % self.new["label"] if self.new else "用新键"

    def keep(self):
        """还用原来的 / Esc。返回 True = 这次算数（发了 kept）。"""
        if self.saving or self.done:
            return False
        self.done = True
        telemetry.track("hotkey_hint", extra="kept")
        return True

    def begin_save(self):
        if not self.can_apply():
            return False
        self.saving = True
        return True

    def finish_save(self, ok):
        self.saving = False
        if ok:
            self.done = True
            telemetry.track("hotkey_hint", extra=changed_extra(self.new))
        else:
            self.kind = "failed"
            self.text = "没换成，仍是 %s" % self.current.get("label", "")
            telemetry.track("hotkey_hint", extra="failed")


def save_combo(combo, read_old, commit, restart, restore):
    """写 config + 重启热键助手；任一步失败 → 写回旧值并再重启一次。返回是否换成。"""
    old = read_old()
    try:
        commit(combo)
        if restart():
            return True
    except Exception as e:
        print("[shotbox] hotkey hint save failed:", e, flush=True)
    try:
        restore(old)
        restart()
    except Exception as e:
        print("[shotbox] hotkey hint rollback failed:", e, flush=True)
    return False


# ============================================================
# 配置读写
# ============================================================
_claimed = False
_claim_lock = threading.Lock()


def _read_saved():
    """只读 config.json（不走 load_config：它会起子进程，卡片要快）。"""
    try:
        raw = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def decide_eligibility():
    """启动时（任何入库之前）定一次：这台是不是新装。之后不再改。"""
    try:
        if not should_decide(_read_saved()):
            return
        from . import pipeline
        pipeline.prime_first_capture()
        saved = _read_saved()
        ok = is_eligible(bool(saved.get("onboarded")), pipeline._read_first_state())
        config.update_config(lambda c: c.update({"hotkey_hint_eligible": ok}))
    except Exception as e:
        print("[shotbox] hotkey hint eligibility failed:", e, flush=True)


def claim_row():
    """卡片要上屏时调：该显示就返回 label 并记「出现过」，否则 None。进程内只给一次。"""
    global _claimed
    try:
        with _claim_lock:
            if _claimed:
                return None
            label = row_label(_read_saved())
            if label is None:
                return None
            _claimed = True
        return label
    except Exception as e:
        print("[shotbox] hotkey hint claim failed:", e, flush=True)
        return None


def mark_shown():
    """那一行真的上屏了：落标志 + 埋点。写盘放后台（load_config 会起子进程）。"""
    telemetry.track("hotkey_hint", extra="shown")

    def _w():
        try:
            config.update_config(lambda c: c.update({"hotkey_hint_shown": True}))
        except Exception as e:
            print("[shotbox] hotkey hint mark shown failed:", e, flush=True)

    t = threading.Thread(target=_w, name="shotbox-hint-mark", daemon=True)
    t.start()
    return t


def current_context():
    """→ (当前区域截图热键, 全部热键, 带独立键的片段)。"""
    saved = _read_saved()
    hks = config.normalize_hotkeys(saved.get("hotkeys"), saved.get("hotkey"), taken=[])
    try:
        from . import clipboard_store
        snippets = clipboard_store.snippets_with_hotkey()
    except Exception:
        snippets = []
    return dict(hks[ACTION]), hks, snippets


# ============================================================
# AppKit（只在主线程）
# ============================================================
import objc  # noqa: E402
from AppKit import (  # noqa: E402
    NSPanel, NSView, NSColor, NSFont, NSBezierPath, NSMakeRect, NSMakePoint,
    NSBackingStoreBuffered, NSAttributedString, NSFontAttributeName,
    NSForegroundColorAttributeName, NSParagraphStyleAttributeName, NSMutableParagraphStyle,
    NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua, NSShadow, NSGradient,
    NSGraphicsContext,
)

from . import mainthread  # noqa: E402

POP_W = 392.0
_PAD = 22.0
_W_REGULAR, _W_MEDIUM, _W_SEMIBOLD = 0.0, 0.23, 0.3
_KEY_ESC = 53
_NS_KEYDOWN = 10


def _hex(v, a=1.0):
    return NSColor.colorWithSRGBRed_green_blue_alpha_(
        ((v >> 16) & 255) / 255.0, ((v >> 8) & 255) / 255.0, (v & 255) / 255.0, a)


def _font(size, weight=_W_REGULAR):
    return NSFont.systemFontOfSize_weight_(size, weight)


def _text(s, size, color, weight=_W_REGULAR, wrap=False):
    attrs = {NSFontAttributeName: _font(size, weight), NSForegroundColorAttributeName: color}
    if wrap:
        ps = NSMutableParagraphStyle.alloc().init()
        ps.setLineSpacing_(2.0)
        attrs[NSParagraphStyleAttributeName] = ps
    return NSAttributedString.alloc().initWithString_attributes_(s, attrs)


def text_width(s, size, weight=_W_REGULAR):
    return float(_text(s, size, NSColor.blackColor(), weight).size().width)


def _draw_text_centered(a, rect):
    sz = a.size()
    a.drawAtPoint_(NSMakePoint(rect.origin.x + (rect.size.width - sz.width) / 2.0,
                               rect.origin.y + (rect.size.height - sz.height) / 2.0))


def _rounded(rect, r):
    return NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, r, r)


def cap_width(key, min_w, size, pad):
    return max(min_w, text_width(key, size, _W_SEMIBOLD) + pad * 2)


def draw_keycap(key, rect, size, radius, dark, flipped):
    """稿里的 .kc / .kc.d：上下渐变、下沿 1pt 影、0.5 描边。"""
    x, y, w, h = rect.origin.x, rect.origin.y, rect.size.width, rect.size.height
    drop = NSMakeRect(x, y + (1 if flipped else -1), w, h)
    NSColor.colorWithWhite_alpha_(0.0, 0.5 if dark else 0.28).setFill()
    _rounded(drop, radius).fill()
    top, bot = (0x6B6B70, 0x55555A) if dark else (0xFFFFFF, 0xECECF2)
    path = _rounded(rect, radius)
    NSGradient.alloc().initWithStartingColor_endingColor_(_hex(top), _hex(bot)) \
        .drawInBezierPath_angle_(path, 90.0 if flipped else 270.0)
    (NSColor.colorWithWhite_alpha_(1.0, 0.16) if dark
     else NSColor.colorWithWhite_alpha_(0.0, 0.22)).setStroke()
    path.setLineWidth_(0.5)
    path.stroke()
    _draw_text_centered(_text(key, size, NSColor.whiteColor() if dark else _hex(0x1D1D1F),
                              _W_SEMIBOLD), rect)


def _is_dark(view):
    try:
        best = view.effectiveAppearance().bestMatchFromAppearancesWithNames_(
            [NSAppearanceNameAqua, NSAppearanceNameDarkAqua])
        return best == NSAppearanceNameDarkAqua
    except Exception:
        return True


class ShotboxHintButton(NSView):
    """自绘按钮 style：link（稿 .tl/.lnk）/ plain（.btn）/ primary（.btn.pri）。"""

    @objc.python_method
    def setup(self, style, title, action, size=14.5):
        self._style, self._title, self._action = style, title, action
        self._size = size
        self._enabled = True
        self._pressed = False
        self.setAccessibilityElement_(True)
        self.setAccessibilityRole_("AXButton")
        self.setAccessibilityLabel_(title)
        return self

    @objc.python_method
    def set_state(self, title, enabled=True):
        self._title, self._enabled = title, bool(enabled)
        self.setAccessibilityLabel_(title)
        self.setNeedsDisplay_(True)

    def acceptsFirstMouse_(self, event):
        return True

    def isFlipped(self):
        return True

    def drawRect_(self, rect):
        b = self.bounds()
        press = 0.75 if self._pressed else 1.0
        if self._style == "link":
            color = _hex(0xB3ADFF, press) if _is_dark(self) else _hex(0x5A52D9, press)
            a = _text(self._title, self._size, color, _W_SEMIBOLD)
            a.drawAtPoint_(NSMakePoint(b.size.width - a.size().width if self._right() else 0.0,
                                       (b.size.height - a.size().height) / 2.0))
            return
        if self._style == "primary":
            _hex(0x5A52D9, press if self._enabled else 0.4).setFill()
            fg = NSColor.whiteColor()
        elif _is_dark(self):
            _hex(0x5A5A60 if self._pressed else 0x48484E).setFill()
            fg = _hex(0xF5F5F7)
        else:
            _hex(0xDEDEE4 if self._pressed else 0xE9E9EE).setFill()
            fg = _hex(0x1D1D1F)
        _rounded(b, 8.0).fill()
        _draw_text_centered(_text(self._title, self._size, fg, _W_SEMIBOLD), b)

    @objc.python_method
    def _right(self):
        return bool(getattr(self, "_align_right", False))

    def mouseDown_(self, event):
        if self._enabled:
            self._pressed = True
            self.setNeedsDisplay_(True)

    def mouseUp_(self, event):
        fire = self._pressed and self._enabled
        self._pressed = False
        self.setNeedsDisplay_(True)
        p = self.convertPoint_fromView_(event.locationInWindow(), None)
        b = self.bounds()
        if fire and self._action and 0 <= p.x <= b.size.width and 0 <= p.y <= b.size.height:
            try:
                self._action()
            except Exception as e:
                print("[shotbox] hotkey hint button error:", e, flush=True)


# —— 卡片底部那一行 ——
ROW_FONT, CAP_FONT, CAP_H = 12.0, 11.0, 20.0


def _cap_widths(keys):
    return [cap_width(k, CAP_H, CAP_FONT, 5.0) for k in keys]


def measure_row(label, card_w):
    return row_layout(card_w, text_width(ROW_PREFIX, ROW_FONT),
                      _cap_widths(split_keycaps(label)), text_width(ROW_SUFFIX, ROW_FONT),
                      text_width(ROW_LINK, ROW_FONT, _W_SEMIBOLD))


class ShotboxHintRow(NSView):
    """「下次按 [⇧][⌘][2] 就能截　换一个」。"""

    @objc.python_method
    def setup(self, label, on_change):
        self._label = label
        self._rows = measure_row(label, self.bounds().size.width)["rows"]
        w = self.bounds().size.width
        lw = text_width(ROW_LINK, ROW_FONT, _W_SEMIBOLD) + 6.0
        y = (self.bounds().size.height - 22.0) / 2.0 if self._rows == 1 else 29.0
        self.link = ShotboxHintButton.alloc().initWithFrame_(NSMakeRect(w - 11.0 - lw, y, lw, 22.0))
        self.link.setup("link", ROW_LINK, on_change, ROW_FONT)
        self.link._align_right = True
        self.addSubview_(self.link)
        self.setAccessibilityLabel_("%s %s %s" % (ROW_PREFIX, label, ROW_SUFFIX))
        return self

    @objc.python_method
    def set_label(self, label):
        self._label = label
        self.setNeedsDisplay_(True)

    def isFlipped(self):
        return True

    def drawRect_(self, rect):
        dark = _is_dark(self)
        b = self.bounds()
        (NSColor.colorWithWhite_alpha_(1.0, 0.14) if dark
         else NSColor.colorWithWhite_alpha_(0.0, 0.10)).setFill()
        NSBezierPath.fillRect_(NSMakeRect(0, 0, b.size.width, 0.5))
        fg = NSColor.colorWithWhite_alpha_(1.0, 0.92) if dark else _hex(0x1D1D1F)
        mid = b.size.height / 2.0 if self._rows == 1 else 17.0
        x = 11.0
        pre = _text(ROW_PREFIX, ROW_FONT, fg)
        pre.drawAtPoint_(NSMakePoint(x, mid - pre.size().height / 2.0))
        x += pre.size().width + 4.0
        keys = split_keycaps(self._label)
        for key, w in zip(keys, _cap_widths(keys)):
            draw_keycap(key, NSMakeRect(x, mid - CAP_H / 2.0, w, CAP_H), CAP_FONT, 5.0, dark, True)
            x += w + 4.0
        suf = _text(ROW_SUFFIX, ROW_FONT, fg)
        suf.drawAtPoint_(NSMakePoint(x, mid - suf.size().height / 2.0))


def draw_key_area(area, label, dark):
    """录键区：浅底 + 强调色描边，里面居中一排大键帽（小窗与首启窗口共用）。只在翻转坐标的视图里用。"""
    _hex(0x1C1C1F if dark else 0xF0F0F5).setFill()
    _rounded(area, 12.0).fill()
    _hex(0x8C85FF if dark else 0x5A52D9).setStroke()
    ring = _rounded(NSMakeRect(area.origin.x + 0.75, area.origin.y + 0.75,
                               area.size.width - 1.5, area.size.height - 1.5), 11.25)
    ring.setLineWidth_(1.5)
    ring.stroke()
    keys = split_keycaps(label)
    if not keys:
        return
    ws = [cap_width(k, 54.0, 27.0, 12.0) for k in keys]
    plus = _text("+", 20.0, _hex(0x9A9AA3))
    pw = plus.size().width
    total = sum(ws) + (len(keys) - 1) * (pw + 20.0)
    x = area.origin.x + (area.size.width - total) / 2.0
    cy = area.origin.y + area.size.height / 2.0
    for i, (key, w) in enumerate(zip(keys, ws)):
        if i:
            plus.drawAtPoint_(NSMakePoint(x + 10.0, cy - plus.size().height / 2.0 - 1.0))
            x += pw + 20.0
        draw_keycap(key, NSMakeRect(x, cy - 27.0, w, 54.0), 27.0, 12.0, dark, True)
        x += w


# —— 录键小窗 ——
KEYS_TOP = 89.0               # 22 上内距 + 标题 27 + 4 + 副文 22 + 14
KEYS_H = 96.0
HINT_TOP = KEYS_TOP + KEYS_H + 10.0


def popup_height(kind):
    """提示区一行 20；⇧⌘4 的两行说明 + 按钮要 40。"""
    return HINT_TOP + (40.0 if kind == "sys" else 20.0) + 16.0 + 34.0 + 18.0


class ShotboxHintPopView(NSView):
    @objc.python_method
    def setup(self, popup):
        self._popup = popup

        def btn(style, title, action, size):
            v = ShotboxHintButton.alloc().initWithFrame_(NSMakeRect(0, 0, 10, 10))
            v.setup(style, title, action, size)
            self.addSubview_(v)
            return v

        self.sys_link = btn("link", SYS_LINK, popup.choose_system, 13.5)
        self.keep_btn = btn("plain", popup.model.keep_title(), popup.keep, 14.5)
        self.apply_btn = btn("primary", popup.model.apply_title(), popup.apply, 14.5)
        self.settings_btn = btn("plain", OPEN_SETTINGS, popup.open_settings, 13.5)
        self.refresh()
        return self

    @objc.python_method
    def refresh(self):
        m = self._popup.model
        b = self.bounds()
        y = b.size.height - 18.0 - 34.0
        self.apply_btn.set_state(m.apply_title(), m.can_apply())
        self.keep_btn.set_state(m.keep_title(), not m.saving)
        aw = text_width(m.apply_title(), 14.5, _W_SEMIBOLD) + 32.0
        kw = text_width(m.keep_title(), 14.5, _W_SEMIBOLD) + 32.0
        ax = b.size.width - _PAD - aw
        self.apply_btn.setFrame_(NSMakeRect(ax, y, aw, 34.0))
        self.keep_btn.setFrame_(NSMakeRect(ax - 10.0 - kw, y, kw, 34.0))
        self.sys_link.setFrame_(NSMakeRect(
            _PAD, y + 6.0, text_width(SYS_LINK, 13.5, _W_SEMIBOLD) + 4.0, 22.0))
        sw = text_width(OPEN_SETTINGS, 13.5, _W_SEMIBOLD) + 24.0
        self.settings_btn.setFrame_(NSMakeRect(b.size.width - _PAD - sw, HINT_TOP + 5.0, sw, 30.0))
        self.settings_btn.setHidden_(m.kind != "sys")
        self.setNeedsDisplay_(True)

    def isFlipped(self):
        return True

    def acceptsFirstResponder(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    def drawRect_(self, rect):
        m = self._popup.model
        b = self.bounds()
        _hex(0xFBFBFD).setFill()
        _rounded(b, 14.0).fill()
        ink, sub = _hex(0x1D1D1F), _hex(0x55555C)
        _text(TITLE, 18.0, ink, _W_SEMIBOLD).drawAtPoint_(NSMakePoint(_PAD, _PAD + 2.0))
        _text(SUBTITLE, 14.5, sub).drawAtPoint_(NSMakePoint(_PAD, 54.0))
        area = NSMakeRect(_PAD, KEYS_TOP, b.size.width - 2 * _PAD, KEYS_H)
        draw_key_area(area, m.new["label"] if m.new else "", False)
        if m.kind == "sys":
            sw = self.settings_btn.frame().size.width
            a = _text(m.text, 13.5, _hex(0x7A7A83), wrap=True)
            a.drawWithRect_options_(NSMakeRect(_PAD, HINT_TOP + 1.0,
                                               b.size.width - 2 * _PAD - sw - 10.0, 40.0), 1)
        elif m.text:
            _text(m.text, 13.5, _hex(0x9A5B00)).drawAtPoint_(NSMakePoint(_PAD, HINT_TOP))


class ShotboxHintPanel(NSPanel):
    """非激活面板：点了「换一个」才成为 key 收按键；不激活 App，关掉后键盘自然回到原 App。"""

    def canBecomeKeyWindow(self):
        return True

    def canBecomeMainWindow(self):
        return False

    def sendEvent_(self, event):
        if int(event.type()) == _NS_KEYDOWN and self._feed(event):
            return
        objc.super(ShotboxHintPanel, self).sendEvent_(event)

    def performKeyEquivalent_(self, event):
        # ⌘ 组合先走这里（早于主菜单的 ⌘W / ⌘Q / ⌘V）
        if int(event.type()) == _NS_KEYDOWN and self._feed(event):
            return True
        return objc.super(ShotboxHintPanel, self).performKeyEquivalent_(event)

    @objc.python_method
    def _feed(self, event):
        popup = getattr(self, "_popup", None)
        if popup is None:
            return False
        try:
            popup.key(int(event.keyCode()), int(event.modifierFlags()),
                      event.charactersIgnoringModifiers() or "")
        except Exception as e:
            print("[shotbox] hotkey hint key error:", e, flush=True)
        return True

    def becomeKeyWindow(self):
        objc.super(ShotboxHintPanel, self).becomeKeyWindow()
        popup = getattr(self, "_popup", None)
        if popup is not None:
            popup.suspend(True)

    def resignKeyWindow(self):
        objc.super(ShotboxHintPanel, self).resignKeyWindow()
        popup = getattr(self, "_popup", None)
        if popup is not None:
            popup.suspend(False)


def popup_origin(anchor, vf, w, h, position="right", gap=10.0, margin=8.0):
    """小窗左下角：优先在卡片正上方、与卡片外侧边对齐；上方放不下就放到卡片内侧旁边。
    anchor / vf = (x, y, w, h)，AppKit 全局坐标。"""
    ax, ay, aw, ah = anchor
    vx, vy, vw, vh = vf
    x = ax + aw - w if position == "right" else ax
    y = ay + ah + gap
    if y + h > vy + vh - margin:
        x = ax - gap - w if position == "right" else ax + aw + gap
        y = ay
    x = min(max(x, vx + margin), vx + vw - margin - w)
    y = min(max(y, vy + margin), vy + vh - margin - h)
    return x, y


_OPEN = None          # 同一时刻只有一个小窗


def popup_is_open():
    return _OPEN is not None


class Popup:
    def __init__(self, model, on_close=None, on_changed=None):
        self.model = model
        self.on_close = on_close          # 小窗收起（任何原因）
        self.on_changed = on_changed      # 换成功：参数 = 新 label
        self.panel = self.view = None
        self.closed = False
        self._anchor_bottom = 0.0

    def build(self, x, y):
        h = popup_height(self.model.kind)
        panel = ShotboxHintPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, POP_W, h), 1 << 7, NSBackingStoreBuffered, False)
        panel.setFloatingPanel_(True)
        panel.setLevel_(26)               # 比截后卡片（25）高一层
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setBecomesKeyOnlyIfNeeded_(False)
        panel.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameAqua))  # 稿是白底
        panel.setCollectionBehavior_((1 << 0) | (1 << 8) | (1 << 6))
        view = ShotboxHintPopView.alloc().initWithFrame_(NSMakeRect(0, 0, POP_W, h))
        view.setAutoresizingMask_(18)
        view.setup(self)
        panel.setContentView_(view)
        self.panel, self.view = panel, view
        self._anchor_bottom = y
        return panel

    def show(self):
        self.panel._popup = self
        self.panel.makeKeyAndOrderFront_(None)
        self.panel.makeFirstResponder_(self.view)

    def suspend(self, flag):
        fn = HOOKS.get("suspend")
        if fn and not (flag and (self.closed or self.model.saving)):
            try:
                fn(bool(flag))
            except Exception as e:
                print("[shotbox] hotkey hint suspend failed:", e, flush=True)

    def _refresh(self):
        if self.panel is None:
            return
        h = popup_height(self.model.kind)
        f = self.panel.frame()
        if abs(f.size.height - h) > 0.5:
            self.panel.setFrame_display_(NSMakeRect(f.origin.x, f.origin.y, POP_W, h), True)
            self.view.setFrame_(NSMakeRect(0, 0, POP_W, h))
        self.view.refresh()

    # —— 输入 ——
    def key(self, key_code, flags, chars):
        from .app import interpret_record_key    # 设置页录制用的同一套解释
        if key_code == _KEY_ESC and not (flags & ((1 << 20) | (1 << 17) | (1 << 19) | (1 << 18))):
            self.keep()
            return
        kind, combo = interpret_record_key(key_code, flags, chars)
        if kind == "combo":
            self.model.pick(combo)
            self._refresh()

    def choose_system(self):
        self.model.pick(SYSTEM_COMBO)
        self._refresh()

    def open_settings(self):
        def _w():
            try:
                from . import permissions
                permissions.open_pane("keyboard")
            except Exception as e:
                print("[shotbox] open keyboard settings failed:", e, flush=True)
        threading.Thread(target=_w, name="shotbox-hint-settings", daemon=True).start()

    def keep(self):
        if self.model.keep():
            self.close()

    def apply(self):
        if not self.model.begin_save():
            return
        self._refresh()
        combo = dict(self.model.new)

        def _w():
            ok = False
            try:
                fn = HOOKS.get("save")
                ok = bool(fn and fn(combo))
            except Exception as e:
                print("[shotbox] hotkey hint apply failed:", e, flush=True)
            mainthread.on_main(lambda: self._saved(ok))

        threading.Thread(target=_w, name="shotbox-hint-save", daemon=True).start()

    def _saved(self, ok):
        self.model.finish_save(ok)
        if ok:
            if self.on_changed:
                self.on_changed(self.model.new["label"])
            self.close()
            return
        self._refresh()
        if self.panel is not None and self.panel.isKeyWindow():
            self.suspend(True)          # 保存时恢复过热键，接着录要再停一次

    def close(self):
        global _OPEN
        if self.closed:
            return
        self.closed = True
        if _OPEN is self:
            _OPEN = None
        panel, self.panel, self.view = self.panel, None, None
        if panel is not None:
            panel._popup = None
            panel.orderOut_(None)
        self.suspend(False)
        if self.on_close:
            self.on_close()


def open_popup(anchor, vf, position="right", on_close=None, on_changed=None):
    """卡片点了「换一个」：在卡片旁弹小窗。主线程。已经开着就只拉到前面。"""
    global _OPEN
    if _OPEN is not None:
        _OPEN.show()
        return _OPEN
    current, hotkeys, snippets = current_context()
    popup = Popup(PickModel(current, hotkeys, snippets), on_close, on_changed)
    x, y = popup_origin(anchor, vf, POP_W, popup_height(""), position)
    popup.build(x, y)
    _OPEN = popup
    telemetry.track("hotkey_hint", extra="open")
    popup.show()
    return popup
