"""全局配置：路径、监听目录、OCR 语言、忽略名单。

config.json 的写入一律经 save_config（临时文件 + os.replace，原子）；「读 → 改 → 写」一律持 LOCK
（update_config / save_config_changes），否则两条线程各自 load 再 save，后写的会把先写的键冲掉。"""
import os
import json
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HOME = Path.home()
ROOT = Path(__file__).resolve().parent.parent
# 数据放标准用户目录（打包成 .app 后 bundle 内只读，数据必须放外面）。
DATA = HOME / "Library" / "Application Support" / "Shotbox"
DB_PATH = DATA / "shotbox.db"
THUMBS = DATA / "thumbs"
CONFIG_PATH = DATA / "config.json"

WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 5176


def _env_web_port(default=DEFAULT_WEB_PORT):
    """端口固定 5176；只允许用环境变量临时覆盖（开发实例/端到端脚本要与用户正在跑的
    正式实例并存，不能抢同一个端口），默认值不动。

    非法值（非数字 / 越界）**不许在 import 期把整个 App 炸掉** —— config 是所有模块的
    根依赖，这里一抛异常连菜单栏都起不来，用户只看到「打不开」。回落默认端口并打一行日志。"""
    raw = (os.environ.get("SHOTBOX_WEB_PORT") or "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except (TypeError, ValueError):
        port = None
    if port is None or not (1 <= port <= 65535):
        print("[shotbox] SHOTBOX_WEB_PORT=%r 非法，回落默认端口 %d" % (raw, default), flush=True)
        return default
    return port


WEB_PORT = _env_web_port()

# OCR 语言：中文优先，中英混排是截图主流场景
OCR_LANGS = ["zh-Hans", "zh-Hant", "en-US"]

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".heic", ".heif", ".tiff", ".tif", ".bmp", ".gif"}

# 截图系统 UI / 自身相关 bundle —— 不作为来源归因
IGNORE_SOURCE_BUNDLES = {
    "com.apple.screencaptureui",
    "com.apple.controlcenter",
    "com.apple.dock",
    "com.apple.WindowManager",
}

# 全局快捷键：完全用户自定义（设置页录制自己的组合）。默认 ⇧⌘2（和 ⇧⌘4 同手型）。
# Carbon 掩码：cmd=256 shift=512 option=2048 control=4096。keyCode 为 macOS 虚拟键码。
DEFAULT_HOTKEY = {"enabled": True, "keyCode": 19, "mask": 768, "label": "⇧⌘2"}


def normalize_hotkey(hk):
    """容错：保证 hotkey 是带 keyCode/mask/enabled/label 的 dict。"""
    if not isinstance(hk, dict):
        return dict(DEFAULT_HOTKEY)
    out = dict(DEFAULT_HOTKEY)
    out.update({k: hk[k] for k in ("enabled", "keyCode", "mask", "label") if k in hk})
    try:
        out["keyCode"] = int(out["keyCode"])
        out["mask"] = int(out["mask"])
        out["enabled"] = bool(out["enabled"])
    except Exception:
        return dict(DEFAULT_HOTKEY)
    return out


# 多功能全局热键：每个 action 一个可选热键。path = 触发时 POST 的端点（固定、不可改）；
# enabled/keyCode/mask/label 由用户在设置页录制。Carbon 掩码：cmd=256 shift=512 option=2048 control=4096。
HOTKEY_ACTIONS = [
    ("shutter_region",     "区域截图",   "/api/shutter?mode=region"),
    ("shutter_window",     "窗口截图",   "/api/shutter?mode=window"),
    ("shutter_fullscreen", "全屏截图",   "/api/shutter?mode=fullscreen"),
    ("capture_text",       "截取文字",   "/api/shutter?mode=text"),
    ("capture_previous",   "截上次区域", "/api/shutter?mode=previous"),
    ("scroll_capture",     "滚动长截图", "/api/shutter?mode=scroll"),
    ("open_window",        "打开主窗口", "/api/show-window"),
    ("quickpaste_palette", "快速粘贴面板", "/api/qp/palette"),
]
_DEFAULT_HK_COMBO = {
    "shutter_region":     {"keyCode": 19, "mask": 768,  "label": "⇧⌘2", "enabled": True},
    "shutter_window":     {"keyCode": 13, "mask": 2304, "label": "⌥⌘W", "enabled": False},
    "shutter_fullscreen": {"keyCode": 3,  "mask": 2304, "label": "⌥⌘F", "enabled": False},
    # 截取文字：⇧⌘1（与 ⇧⌘2 区域截图同手型），默认开；截上次区域：⌥⌘R（R = Repeat），默认关。
    "capture_text":       {"keyCode": 18, "mask": 768,  "label": "⇧⌘1", "enabled": True},
    "capture_previous":   {"keyCode": 15, "mask": 2304, "label": "⌥⌘R", "enabled": False},
    # 滚动长截图：⌥⌘K，默认开（2026-10-14 作者 拍板「高频需求，拆成一等入口」，
    # 推导见 docs/product-thinking.md 同日条）。与 ⌘K 截图同一家族好记；原 ⌥⌘L 与 Safari「下载」冲突。
    "scroll_capture":     {"keyCode": 40, "mask": 2304, "label": "⌥⌘K", "enabled": True},
    "open_window":        {"keyCode": 31, "mask": 2304, "label": "⌥⌘O", "enabled": False},
    # 快速粘贴面板：⌃⌘;（避开 ⌘; 拼写检查、⌘1-9 浏览器切标签冲突）
    "quickpaste_palette": {"keyCode": 41, "mask": 4352, "label": "⌃⌘;", "enabled": True},
}


def default_hotkeys():
    out = {}
    for action, _name, path in HOTKEY_ACTIONS:
        c = dict(_DEFAULT_HK_COMBO[action])
        c["path"] = path
        out[action] = c
    return out


def default_hotkeys_yielding_to_snippets(snippets=()):
    """出厂默认组合，但与片段独立快捷键撞键的默认启用动作先停用（恢复默认不动片段的键，也不能让两条重复注册）。
    返回 (hotkeys, 被停用的动作列表)，列表项 {"action", "name", "label", "snippet": 片段标题}。"""
    out = default_hotkeys()
    taken = {}
    for sn in snippets or ():
        try:
            kc, mk = int(sn.get("hk_keycode") or 0), int(sn.get("hk_mask") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if kc > 0 and mk > 0:
            taken.setdefault((kc, mk), sn.get("title") or "未命名片段")
    names = {a: n for a, n, _p in HOTKEY_ACTIONS}
    yielded = []
    for action, _n, _p in HOTKEY_ACTIONS:
        hk = out[action]
        who = taken.get((hk["keyCode"], hk["mask"]))
        if hk["enabled"] and who is not None:
            hk["enabled"] = False
            yielded.append({"action": action, "name": names[action], "label": hk["label"], "snippet": who})
    return out, yielded


# 修饰键 Carbon 掩码（与 NSEvent modifierFlags 无关，是 hotkey 助手和 config 里存的值）
HK_CMD, HK_SHIFT, HK_OPT, HK_CTRL = 256, 512, 2048, 4096

# 截图类 6 个键的出厂默认值：设置页「恢复默认」与 load_config 共用同一份。
CAPTURE_DEFAULTS = {
    "capture_engine": "shotbox",      # "shotbox" 自研框选 / "system" 系统 screencapture
    "capture_magnifier": True,        # 框选时显示放大镜
    "window_capture_shadow": False,   # 单击截窗口是否带阴影
    "after_capture_copy": True,       # 截完自动复制到剪贴板
    "qa_position": "right",           # 截后卡片位置：屏幕右下 "right" / 左下 "left"
    "qa_autoclose_sec": 8,            # 截后卡片自动收起秒数，0 = 不自动收起（悬停时暂停）
}

QA_AUTOCLOSE_DEFAULT = 8
QA_AUTOCLOSE_MAX = 3600


def normalize_qa_autoclose(v):
    """qa_autoclose_sec 读出时归一化，口径与截后卡片（quick_access.normalize_settings）一致：
    能转成数的取整数，超过 3600 封顶，NaN / 负数 / 布尔 / 乱码回 8。
    config.json 可能被手改成任何值（旧接口也放过 0～3600 的任意数），界面和 API 读出只许是整数。"""
    if isinstance(v, bool):
        return QA_AUTOCLOSE_DEFAULT
    try:
        f = float(v)
    except (TypeError, ValueError):
        return QA_AUTOCLOSE_DEFAULT
    if f != f or f < 0:
        return QA_AUTOCLOSE_DEFAULT
    return int(round(min(f, float(QA_AUTOCLOSE_MAX))))


CLEANUP_DAYS_DEFAULT = 10
CLEANUP_DAYS_MIN = 7
CLEANUP_DAYS_MAX = 90


def normalize_cleanup_days(v):
    """cleanup_days 归一化：整数且在 7～90 之内才算合法，其余（含布尔、小数、越界、乱码）回 10。
    它一个键管两件事：回收站过期后永久删除、验证码截图过期降级，所以不能让坏值悄悄变成 0 天。"""
    if isinstance(v, bool):
        return CLEANUP_DAYS_DEFAULT
    try:
        if isinstance(v, str):
            v = v.strip()
            n = int(v)
        elif isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")) or v != int(v):
                return CLEANUP_DAYS_DEFAULT
            n = int(v)
        else:
            n = int(v)
    except (TypeError, ValueError, OverflowError):
        return CLEANUP_DAYS_DEFAULT
    return n if CLEANUP_DAYS_MIN <= n <= CLEANUP_DAYS_MAX else CLEANUP_DAYS_DEFAULT


def _sys_combo(key_code, mask, label, name):
    return {"keyCode": key_code, "mask": mask, "label": label, "name": name}


# 系统常用组合表：录制到这些组合时给出提示（不阻止，「仍然使用」可覆盖）。macOS 虚拟键码。
SYSTEM_HOTKEYS = [
    _sys_combo(20, HK_CMD | HK_SHIFT, "⇧⌘3", "系统截全屏"),
    _sys_combo(21, HK_CMD | HK_SHIFT, "⇧⌘4", "系统截图"),
    _sys_combo(23, HK_CMD | HK_SHIFT, "⇧⌘5", "系统截图工具"),
    _sys_combo(49, HK_CMD, "⌘Space", "聚焦搜索"),
    _sys_combo(49, HK_CTRL, "⌃Space", "切换输入法"),
    _sys_combo(48, HK_CMD, "⌘Tab", "切换应用"),
    _sys_combo(12, HK_CMD, "⌘Q", "退出应用"),
    _sys_combo(13, HK_CMD, "⌘W", "关闭窗口"),
    _sys_combo(4, HK_CMD, "⌘H", "隐藏应用"),
    _sys_combo(46, HK_CMD, "⌘M", "最小化窗口"),
    _sys_combo(8, HK_CMD, "⌘C", "拷贝"),
    _sys_combo(9, HK_CMD, "⌘V", "粘贴"),
    _sys_combo(7, HK_CMD, "⌘X", "剪切"),
    _sys_combo(6, HK_CMD, "⌘Z", "撤销"),
    _sys_combo(0, HK_CMD, "⌘A", "全选"),
    _sys_combo(1, HK_CMD, "⌘S", "存储"),
    _sys_combo(43, HK_CMD, "⌘,", "打开设置"),
]


def find_hotkey_conflict(action, key_code, mask, hotkeys, snippets=()):
    """纯函数：action 想用 (key_code, mask)，和谁撞了？无冲突返回 None，否则
    {"kind": "action|snippet|system", "action": 冲突动作 / None, "snippet_id": 片段 id / None,
     "name": 展示名, "label": 冲突方组合的展示字}。
    优先级 action > snippet > system。只有**已启用**的其他动作才算冲突（停用的不算，也不含 action 自己）；
    片段按其独立快捷键（hk_keycode / hk_mask）算。hotkeys 是 normalize_hotkeys 的结果形状。"""
    kc, mk = int(key_code), int(mask)
    names = {a: n for a, n, _p in HOTKEY_ACTIONS}
    for a, _n, _p in HOTKEY_ACTIONS:
        if a == action:
            continue
        hk = (hotkeys or {}).get(a)
        if (isinstance(hk, dict) and hk.get("enabled")
                and int(hk.get("keyCode", -1)) == kc and int(hk.get("mask", -1)) == mk):
            return {"kind": "action", "action": a, "snippet_id": None,
                    "name": names[a], "label": hk.get("label") or ""}
    for s in snippets or ():
        try:
            if int(s.get("hk_keycode") or 0) == kc and int(s.get("hk_mask") or 0) == mk and kc > 0 and mk > 0:
                return {"kind": "snippet", "action": None, "snippet_id": s.get("id"),
                        "name": s.get("title") or "未命名片段", "label": s.get("hk_label") or ""}
        except (TypeError, ValueError, AttributeError):
            continue
    for sc in SYSTEM_HOTKEYS:
        if sc["keyCode"] == kc and sc["mask"] == mk:
            return {"kind": "system", "action": None, "snippet_id": None,
                    "name": sc["name"], "label": sc["label"]}
    return None


def validate_hotkeys_patch(patch):
    """校验 POST /api/settings 里 hotkeys 的形状：{动作: {"enabled": 布尔}}，只许改 enabled。
    合法返回 None；否则 (field, error, message)。"""
    if not isinstance(patch, dict):
        return ("hotkeys", "invalid_type", "快捷键设置的格式不对")
    known = {a for a, _n, _p in HOTKEY_ACTIONS}
    for action, v in patch.items():
        field = "hotkeys.%s" % action
        if action not in known:
            return (field, "unknown_action", "未知的快捷键动作")
        if not isinstance(v, dict):
            return (field, "invalid_type", "快捷键设置的格式不对")
        if any(k != "enabled" for k in v):
            return (field, "combo_readonly", "快捷键组合只能通过录制修改")
        if "enabled" in v and not isinstance(v["enabled"], bool):
            return (field, "invalid_type", "启用状态只能是开或关")
    return None


def merge_hotkey_enabled(current, patch):
    """按动作合并：只把 patch 里出现的动作的 enabled 改掉，其余动作和组合原样保留。返回新 dict，不改入参。"""
    out = {a: dict(hk) for a, hk in (current or {}).items()}
    for action, v in (patch or {}).items():
        if action in out and "enabled" in v:
            out[action]["enabled"] = bool(v["enabled"])
    return out


def hotkey_enable_conflict(current, patch, snippets=()):
    """patch 里把某个动作从停用改成启用时，它的组合是否和其他已启用动作 / 片段快捷键相同。
    先应用 patch 里的所有停用（同一次请求里「A 启用、B 停用」不算冲突），再按动作顺序逐个启用并检查。
    系统常用组合不阻止启用（用户录制时已经选过「仍然使用」）。无冲突返回 None，否则 (action, conflict)。"""
    work = {a: dict(hk) for a, hk in (current or {}).items()}
    for action, v in (patch or {}).items():
        if action in work and v.get("enabled") is False:
            work[action]["enabled"] = False
    for action, _n, _p in HOTKEY_ACTIONS:
        v = (patch or {}).get(action)
        if not v or v.get("enabled") is not True or action not in work:
            continue
        if not work[action].get("enabled"):
            hk = work[action]
            c = find_hotkey_conflict(action, hk.get("keyCode", 0), hk.get("mask", 0), work, snippets)
            if c and c["kind"] in ("action", "snippet"):
                return action, c
            work[action]["enabled"] = True
    return None


def apply_recorded_combo(hotkeys, action, combo, disable_action=None):
    """把录制到的组合写进 hotkeys[action]（就地修改）并启用；冲突方是动作时顺手停用它。"""
    hk = hotkeys[action]
    hk["keyCode"] = int(combo["keyCode"])
    hk["mask"] = int(combo["mask"])
    hk["label"] = str(combo.get("label") or "")
    hk["enabled"] = True
    if disable_action and disable_action in hotkeys and disable_action != action:
        hotkeys[disable_action]["enabled"] = False
    return hotkeys


def _snippet_combos():
    """片段独立热键占用的 (keyCode, mask)。只读打开库（不建表、不写 WAL）；库不在 / 读不了返回 []。"""
    try:
        if not DB_PATH.exists():
            return []
        import sqlite3
        c = sqlite3.connect(Path(DB_PATH).as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            rows = c.execute("SELECT hk_keycode, hk_mask FROM snippets "
                             "WHERE hk_keycode>0 AND hk_mask>0").fetchall()
        finally:
            c.close()
        return [(int(a), int(b)) for a, b in rows]
    except Exception:
        return []


def _yield_new_defaults(out, user_set, taken):
    """新加的默认开启动作（用户 config 里还没有这个键）若与用户已配置的任一 Shotbox 热键或片段热键
    组合相同，则默认关（不抢用户已有的键）。user_set：用户配置过的动作名；taken：额外占用的组合。"""
    fresh = [a for a in out if a not in user_set and out[a].get("enabled")]
    if not fresh:
        return out
    used = {(out[a]["keyCode"], out[a]["mask"]) for a in user_set
            if a in out and out[a].get("enabled")}
    if taken is None:
        taken = _snippet_combos()
    used.update((int(k), int(m)) for k, m in taken)
    for a in fresh:
        if (out[a]["keyCode"], out[a]["mask"]) in used:
            out[a]["enabled"] = False
    return out


def normalize_hotkeys(saved, old_single=None, taken=()):
    """合并：默认 + 用户保存（只取 enabled/keyCode/mask/label）。path 恒取默认（固定端点）。
    迁移：无 saved 但有旧单 hotkey → 作为 shutter_region。
    新加的默认开启动作若与用户已有热键撞键则默认关（_yield_new_defaults）。taken：片段热键占用的
    (keyCode, mask)；None = 需要时只读查库（load_config 用：只有存在用户还没见过的新默认动作时才查）。"""
    out = default_hotkeys()
    if not isinstance(saved, dict) or not saved:
        if old_single:
            hk = normalize_hotkey(old_single)
            out["shutter_region"].update({k: hk[k] for k in ("enabled", "keyCode", "mask", "label")})
            _yield_new_defaults(out, {"shutter_region"}, taken if taken is not None else [])
        return out
    for action in out:
        v = saved.get(action)
        if not isinstance(v, dict):
            continue
        for k in ("enabled", "keyCode", "mask", "label"):
            if k in v:
                out[action][k] = v[k]
        try:
            out[action]["keyCode"] = int(out[action]["keyCode"])
            out[action]["mask"] = int(out[action]["mask"])
            out[action]["enabled"] = bool(out[action]["enabled"])
        except Exception:
            out[action] = dict(default_hotkeys()[action])
    # 0.8.2 编号槽方案残留迁移:面板热键 ⌘1(kc18/mask256)是当时代码写入的坏值
    # (与浏览器切标签冲突,且当时无 UI 可设 → 必为残留非用户选择),重置为 ⌃⌘;
    qp = out.get("quickpaste_palette")
    if qp and qp.get("keyCode") == 18 and qp.get("mask") == 256:
        qp.update({"keyCode": 41, "mask": 4352, "label": "⌃⌘;"})
    return _yield_new_defaults(out, {a for a in out if isinstance(saved.get(a), dict)}, taken)

DATA.mkdir(parents=True, exist_ok=True)
THUMBS.mkdir(parents=True, exist_ok=True)


def default_screenshot_dir() -> str:
    """读 com.apple.screencapture location，缺失则默认 ~/Desktop。"""
    try:
        out = subprocess.run(
            ["defaults", "read", "com.apple.screencapture", "location"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        if out:
            return str(Path(os.path.expanduser(out)).resolve())
    except Exception:
        pass
    return str(HOME / "Desktop")


def _norm_rect(r):
    """last_capture_rect：4 个有限数且宽高 ≥ 4 pt 才算数，否则 None。"""
    if not isinstance(r, (list, tuple)) or len(r) != 4:
        return None
    try:
        v = [float(x) for x in r]
    except (TypeError, ValueError):
        return None
    if any(x != x or x in (float("inf"), float("-inf")) for x in v) or v[2] < 4 or v[3] < 4:
        return None
    return v


def normalize_capture_settings(cfg) -> dict:
    """截图引擎相关键的归一化（load_config 与快门热路径共用；只返回这几个键）。"""
    cfg = cfg if isinstance(cfg, dict) else {}

    def _b(key, default):
        v = cfg.get(key, default)
        return v if isinstance(v, bool) else default
    engine = cfg.get("capture_engine")
    return {
        "capture_engine": "system" if engine == "system" else "shotbox",
        "capture_magnifier": _b("capture_magnifier", True),
        "window_capture_shadow": _b("window_capture_shadow", False),
        "after_capture_copy": _b("after_capture_copy", True),
        "last_capture_rect": _norm_rect(cfg.get("last_capture_rect")),
    }


def load_config() -> dict:
    cfg = {
        "watch_dirs": [], "clipboard_enabled": False, "hotkey": dict(DEFAULT_HOTKEY),
        "clipboard_text_enabled": False,   # 剪贴板文本捕获（Quick-Paste 子系统）：默认关，opt-in
        "clipboard_exclusions": {"password": True, "otp": True, "card": True},  # 敏感类型默认全排除
        "telemetry_enabled": True,  # 匿名用量统计：默认开，设置可关（永不含截图内容）
        "scroll_autoscroll": True,  # 滚动长截图默认自动滚（框选工具条里可临时改，改了就记住）
        "onboarded": False,         # 首启引导是否已走完
        "cleanup_days": CLEANUP_DAYS_DEFAULT,  # 回收站过期永久删除 + 验证码过期降级的天数（7～90）
        "email_optin_enabled": False,   # 邮箱采集（未来推送开发者其他产品）：默认关，opt-in
        "optin_email": "",              # 用户自愿留的邮箱，仅在上面开关打开时生效
        **CAPTURE_DEFAULTS,             # 截图引擎 / 放大镜 / 窗口阴影 / 自动复制 / 截后卡片位置与停留（A 路 2026-10-04）
        "last_capture_rect": None,      # 截上次区域：CG 全局 pt [x, y, w, h]
    }
    saved = _load_saved()
    if saved:
        cfg.update(saved)
    cfg["hotkey"] = normalize_hotkey(cfg.get("hotkey"))
    cfg["hotkeys"] = normalize_hotkeys(cfg.get("hotkeys"), cfg.get("hotkey"), taken=None)
    cfg.update(normalize_capture_settings(cfg))
    cfg["cleanup_days"] = normalize_cleanup_days(cfg.get("cleanup_days"))
    d = default_screenshot_dir()
    if d not in cfg["watch_dirs"]:
        cfg["watch_dirs"] = [d] + cfg["watch_dirs"]
    # 去重 + 仅保留存在的目录
    seen, dirs = set(), []
    for x in cfg["watch_dirs"]:
        x = str(Path(os.path.expanduser(x)))
        if x not in seen:
            seen.add(x)
            dirs.append(x)
    cfg["watch_dirs"] = dirs
    return cfg


LOCK = threading.RLock()   # 包住所有 config.json「读 → 改 → 写」；可重入（update_config 内再 save）


def _read_config_text():
    return CONFIG_PATH.read_text(encoding="utf-8")


def _load_saved():
    """磁盘上的 config.json → dict；文件不存在 → {}。
    解析失败（别的写者写到一半 / 文件坏了）先等 50 ms 重读一次；仍坏 → None（调用方按默认值跑，
    且 save_config 覆盖前会把坏文件另存一份，绝不静默丢掉用户设置）。"""
    for attempt in (0, 1):
        try:
            if not CONFIG_PATH.exists():
                return {}
            data = json.loads(_read_config_text())
            if isinstance(data, dict):
                return data
            raise ValueError("config.json 顶层不是对象")
        except Exception as e:
            if attempt == 0:
                time.sleep(0.05)
                continue
            print("[shotbox] config.json 读不了，本次按默认值：%s" % e, flush=True)
    return None


def _preserve_unreadable():
    """要覆盖的 config.json 解析不了 → 先原样另存 config.json.corrupt-<时刻>，再让新内容落盘。"""
    try:
        if not CONFIG_PATH.exists():
            return
        try:
            if isinstance(json.loads(_read_config_text()), dict):
                return
        except Exception:
            pass
        bak = CONFIG_PATH.with_name(CONFIG_PATH.name + ".corrupt-" + time.strftime("%Y%m%d-%H%M%S"))
        if not bak.exists():
            shutil.copy2(str(CONFIG_PATH), str(bak))
            print("[shotbox] config.json 解析失败，已另存 %s 再写入" % bak.name, flush=True)
    except Exception as e:
        print("[shotbox] preserve unreadable config failed:", e, flush=True)


def save_config(cfg: dict) -> None:
    """原子写：同目录临时文件写完 fsync 再 os.replace —— 任何读者都看不到半截文件。"""
    # 必须显式 utf-8：打包成 .app 后默认编码退化为 ASCII，写 ⌥⌘⇧⌃ 等符号会 UnicodeEncodeError
    text = json.dumps(cfg, ensure_ascii=False, indent=2)
    with LOCK:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _preserve_unreadable()
        fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(CONFIG_PATH.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(CONFIG_PATH))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def update_config(mutate) -> dict:
    """原子「读 → 改 → 写」：持 LOCK 读最新配置 → mutate(cfg) 就地修改 → 落盘，返回写入的 cfg。
    mutate 里只许改 dict，不许做慢事（等主线程 / 网络 / 起热键助手）。"""
    with LOCK:
        cfg = load_config()
        mutate(cfg)
        save_config(cfg)
        return cfg


def save_config_changes(base: dict, cfg: dict) -> dict:
    """给「先 load、不持锁改一大段、最后存」的调用点用：只把 cfg 相对 base（load 时的快照）改过的键
    合并进磁盘上的最新配置。期间别的线程写入的其它键不会被这次保存冲掉。"""
    changed = {k: v for k, v in cfg.items() if k not in base or base[k] != v}
    return update_config(lambda cur: cur.update(changed))
