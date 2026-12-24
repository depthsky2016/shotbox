"""匿名 allowlist 遥测客户端 —— fire-and-forget，物理上永不外泄截图内容。

隐私设计（红线，不可破）：
- 只发受控字段：事件类型（allowlist）、桶/枚举/slug 这类 extra、数值 value、版本、OS、
  匿名 deviceId、时间戳。**永不含 ocr_text / 标题 / 路径 / 实体 value / 任何截图内容。**
- deviceId 是首次随机生成的 uuid4，持久化到 DATA 目录，非硬件指纹、不可反查个人。
- 默认开、设置可关（config.telemetry_enabled），关了直接 no-op。
- 任何故障静默吞掉：遥测自身绝不阻塞、绝不抛错到调用方、绝不影响 app。
"""
import json
import os
import platform
import queue
import re
import ssl
import sys
import threading
import time
import urllib.request
import uuid

from . import config

# —— 端点：默认为空，端点为空时不发送任何请求 ——
# 官方发行版在构建时设置端点（环境变量 SHOTBOX_TELEMETRY_ENDPOINT / SHOTBOX_OPTIN_ENDPOINT
# 会被 setup.py 写进 Info.plist，冻结后的 App 从 Info.plist 读取）。
# 自行构建、从源码运行时默认不设置端点，因此不会发送任何统计。
def _configured_endpoint(env_name, plist_key):
    v = os.environ.get(env_name, "").strip()
    if v:
        return v
    if getattr(sys, "frozen", False):
        try:
            import plistlib
            plist = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "..", "Info.plist")
            with open(plist, "rb") as f:
                return str(plistlib.load(f).get(plist_key, "") or "").strip()
        except Exception:
            return ""
    return ""


TELEMETRY_ENDPOINT = _configured_endpoint("SHOTBOX_TELEMETRY_ENDPOINT", "ShotboxTelemetryEndpoint")
OPTIN_ENDPOINT = _configured_endpoint("SHOTBOX_OPTIN_ENDPOINT", "ShotboxOptinEndpoint")
# 版本单一来源 __init__.__version__(曾硬编码,0.8.1-0.8.3 三个版本忘更 → 设置页与上报全错)
from . import __version__ as APP_VERSION  # noqa: E402

# 必须带自定义 User-Agent：默认的 "Python-urllib/x.y" 会被 Cloudflare 的
# Browser Integrity Check 按 UA 签名直接 403（error 1010），请求到不了 worker，
# 而上报是 fire-and-forget 静默吞错 —— 结果就是 App 正常却一条遥测都报不上来。
_USER_AGENT = "Shotbox/" + APP_VERSION


def _make_ssl_context():
    """py2app 冻结后 ssl 默认 cafile 指向构建机的 Homebrew 路径
    （/opt/homebrew/etc/openssl@3/cert.pem），用户机上不存在 → TLS 校验必挂。
    用 certifi 自带的 CA bundle 显式建 context，保证任何机器都能校验通过。失败回退默认。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return None


_SSL_CTX = _make_ssl_context()

# 事件 allowlist：非法 type 直接丢，杜绝随手新增事件把内容带出去
_ALLOWED_EVENTS = {
    "app_launch", "capture", "search", "collection_filter",
    "entity_copy", "shutter_used", "ocr_latency", "onboarding_step",
    # 2026-09-03 找回漏斗 + 更新到达（只发枚举/版本号，无内容）：
    #   window_open(extra=menu|hotkey|dock|overlay|share|url|ai|settings) 主窗口被打开的来源
    #   item_open(extra=search|browse|collection|recent|overlay) 详情被打开的来源（search=找回成功信号）
    #   palette_open(extra=hotkey|menu) Quick-Paste 面板弹出
    #   update_ready(extra=<新版本号>) Sparkle 已下载就绪等待重启
    #   update_installed(extra=<上一版本号>) 启动时发现版本切换
    "window_open", "item_open", "palette_open", "update_ready", "update_installed",
    # 2026-09-18 P7-SB「失败也是事件」摩擦事件（契约见
    # gatheon-analytics/docs/ops/mac-telemetry-friction-events.md）：
    #   flow_result(extra=<flow>.<ok|reason>) 核心流程一次尝试的成功/失败结果
    #   permission_result(extra=<kind>.<status>) 系统权限状态确认
    #   empty_state_shown(extra=<screen>) 某屏因无数据显示空态
    #   client_crash(extra=<异常类型 slug>) 未捕获异常，不含消息/堆栈
    "flow_result", "permission_result", "empty_state_shown", "client_crash",
    # 2026-11-29 家族导流卡（设置 → 通用 顶部）：extra=<目标 key>.<top|bottom>.<primary|more>，无任何内容
    #   family_impression 展示（主卡每次打开设置记一次；展开「全部作品」后其余各记一次）
    #   family_click 点击（右键「不再显示」不计）
    "family_impression", "family_click",
    # 2026-12-07 首胜读数：新装设备第一张截图入库（每台只一次；升级前库里已有图的设备不发）
    #   first_capture(extra=file|shutter|clipboard|scan) 来源：被动收录 / 自有快门 / 剪贴板 / 首启扫描旧图
    "first_capture",
    # 2026-12-24 首次截成后的快捷键引导（只发枚举，绝不发具体键位）
    #   hotkey_hint(extra=shown|open|kept|changed_2|changed_3|changed_4|changed_sys|failed)
    "hotkey_hint",
}

# extra 受控字符集：只许枚举/桶/slug 这类短串，过不了就丢（绝不发自由文本）
_EXTRA_RE = re.compile(r"^[A-Za-z0-9._-]{0,32}$")

_DEVICE_ID_PATH = config.DATA / "device_id"

_queue = queue.Queue(maxsize=1000)
_worker_started = False
_worker_lock = threading.Lock()
_device_id_cache = None


def _device_id():
    """匿名 deviceId：首次生成 uuid4 持久化，之后复用。失败回退到内存随机值。"""
    global _device_id_cache
    if _device_id_cache:
        return _device_id_cache
    try:
        if _DEVICE_ID_PATH.exists():
            v = _DEVICE_ID_PATH.read_text(encoding="utf-8").strip()
            if v:
                _device_id_cache = v
                return v
        v = str(uuid.uuid4())
        _DEVICE_ID_PATH.write_text(v, encoding="utf-8")
        _device_id_cache = v
        return v
    except Exception:
        # 落盘失败也不能崩；本次进程内用随机值（下次再尝试持久化）
        _device_id_cache = _device_id_cache or str(uuid.uuid4())
        return _device_id_cache


def _os_string():
    try:
        ver = platform.mac_ver()[0] or ""
        return "macOS " + ver if ver else "macOS"
    except Exception:
        return "macOS"


def _release_build():
    """只有正式安装包（py2app 冻结，sys.frozen=True）才允许发遥测。

    2026-09-07 事故：测试套件在沙箱关闭时向生产遥测写了 6 台假设备——源码运行 / 单测
    读的是真实 config（telemetry_enabled 默认 True），平时靠沙箱断网才没漏，隐患是结构性的。
    源码运行、测试一律不发；调试遥测本身时设 SHOTBOX_TELEMETRY_FORCE=1 强开。"""
    if getattr(sys, "frozen", False):
        return True
    return os.environ.get("SHOTBOX_TELEMETRY_FORCE") == "1"


def _enabled():
    """正式包 + config 开关（缺字段视为 True）同时满足才发。"""
    if not _release_build():
        return False
    try:
        return bool(config.load_config().get("telemetry_enabled", True))
    except Exception:
        return False


def _ensure_worker():
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if _worker_started:
            return
        t = threading.Thread(target=_run, name="shotbox-telemetry", daemon=True)
        t.start()
        _worker_started = True


def _post(events):
    """批量 POST，超时 5s，任何异常静默吞掉（端点未部署/断网都正常）。"""
    if not _release_build():  # 传输层第二道闸：非正式包绝不出网
        return
    if not TELEMETRY_ENDPOINT:  # 没配端点：什么都不发
        return
    try:
        body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            TELEMETRY_ENDPOINT, data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": _USER_AGENT,  # 不带会被 Cloudflare 1010 拦掉
            }, method="POST")
        with urllib.request.urlopen(req, timeout=5, context=_SSL_CTX):
            pass
    except Exception:
        pass  # 永不抛、永不阻塞主流程


def submit_optin(email):
    """用户自愿留邮箱（未来推送开发者其他产品用）：fire-and-forget POST，任何故障静默吞掉。
    与 _post() 同一套反 Cloudflare-1010 UA + certifi SSL context 处理，独立端点。
    同样只从正式包发出（开发 / 测试留的邮箱不进生产名单）。"""
    if not _release_build():
        return
    if not OPTIN_ENDPOINT:  # 没配端点：什么都不发
        return
    try:
        body = json.dumps({"email": email, "product": "shotbox"}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            OPTIN_ENDPOINT, data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": _USER_AGENT,  # 不带会被 Cloudflare 1010 拦掉
            }, method="POST")
        with urllib.request.urlopen(req, timeout=5, context=_SSL_CTX):
            pass
    except Exception:
        pass  # 永不抛、永不阻塞主流程


def _drain_batch():
    """取出当前队列里全部事件（首条阻塞等待，其余非阻塞捞干）。"""
    batch = [_queue.get()]
    while True:
        try:
            batch.append(_queue.get_nowait())
        except queue.Empty:
            break
    return batch


def _run():
    while True:
        try:
            batch = _drain_batch()
            if batch:
                _post(batch)
        except Exception:
            pass  # 后台线程绝不因单批失败退出


def _build_event(event_type, extra, value):
    """组装单条 payload。物理保证：只含受控字段，永无截图内容。"""
    ev = {
        "product": "shotbox",  # 统一家族遥测 gatheon-analytics 的产品标识（旧版无此字段，服务端默认归 shotbox）
        "type": event_type,
        "deviceId": _device_id(),
        "version": APP_VERSION,
        "os": _os_string(),
        "ts": int(time.time()),
    }
    if extra is not None:
        ev["extra"] = extra
    if value is not None:
        ev["value"] = value
    return ev


def track(event_type, extra=None, value=None):
    """记录一个匿名事件（fire-and-forget，入队即返回，绝不阻塞调用方）。

    校验链（任一不过直接 no-op）：
      ① event_type 不在 allowlist → 丢；
      ② extra 不匹配 ^[A-Za-z0-9._-]{0,32}$ → 丢（杜绝自由文本/截图内容外泄）；
      ③ value 只接 int/float，否则丢弃 value（不影响事件本身）；
      ④ telemetry_enabled=False → 直接 no-op。
    全程 try/except 兜底：遥测自身任何故障都不影响 app。
    """
    try:
        if event_type not in _ALLOWED_EVENTS:
            return
        if extra is not None:
            if not isinstance(extra, str) or not _EXTRA_RE.match(extra):
                return  # 非受控字符串直接整条丢，绝不降级发出去
        if value is not None and not isinstance(value, (int, float)):
            value = None
        if isinstance(value, bool):  # bool 是 int 子类，不当数值
            value = None
        if not _enabled():
            return
        _ensure_worker()
        try:
            _queue.put_nowait(_build_event(event_type, extra, value))
        except queue.Full:
            pass  # 队列满直接丢，绝不阻塞
    except Exception:
        pass


def flush_blocking():
    """同步发完当前队列（测试用）。无视后台线程，直接捞干 POST 一批。"""
    try:
        events = []
        while True:
            try:
                events.append(_queue.get_nowait())
            except queue.Empty:
                break
        if events:
            _post(events)
    except Exception:
        pass


# ============================================================
# P7-SB 摩擦事件（2026-09-18）：失败也是事件。
# 契约：gatheon-analytics/docs/ops/mac-telemetry-friction-events.md
# ============================================================

# flow_result 的 flow 白名单（契约里 Shotbox 必接的四条）+ 命名格式校验
_ALLOWED_FLOWS = {"engine_init", "ocr", "capture", "update_apply"}
_FLOW_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")

# reason 白名单（契约固定枚举，各 flow 共用）
_ALLOWED_REASONS = {
    "timeout", "network", "auth", "quota", "permission", "empty",
    "invalid_input", "cancelled", "unsupported", "internal", "unknown",
}

# permission_result 的 kind / status 白名单
_ALLOWED_PERMISSION_KINDS = {
    "fda", "screen_recording", "accessibility", "notifications",
    "photos", "automation", "other",
}
_ALLOWED_PERMISSION_STATUSES = {"granted", "denied", "limited", "not_determined"}

# empty_state_shown 去重：同一进程生命周期内，同一 screen 只发一次
_empty_states_seen = set()

# client_crash 的 slug 化：非受控字符换成 _，截到 32 字符
_CRASH_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]")

_crash_hooks_installed = False
_crash_hooks_lock = threading.Lock()


_FAMILY_TARGET_RE = re.compile(r"^[a-z0-9-]{1,20}$")


def track_family(kind, target, slot, primary):
    """家族导流卡的展示 / 点击：kind 只许 family_impression / family_click；
    target 必须是登记表 key 的形状、slot 只许 top / bottom，否则整条丢。自身绝不抛异常。"""
    try:
        if kind not in ("family_impression", "family_click"):
            return
        if not isinstance(target, str) or not _FAMILY_TARGET_RE.match(target) or slot not in ("top", "bottom"):
            return
        track(kind, extra="%s.%s.%s" % (target, slot, "primary" if primary else "more"))
    except Exception:
        pass


def track_flow(flow, ok, reason=None, ms=0):
    """一个核心流程一次尝试一条：成功/失败都发（失败也是事件，别再重演 0.9.2
    OCR 全废两天无人知晓）。

    extra = "<flow>.<ok 或 reason>"；flow 不在白名单（或格式不对），或失败时 reason
    不在白名单，直接整条丢——与 track() 对 extra 的校验哲学一致：非受控输入绝不
    降级发送，只丢弃（"unknown" 是契约里一个明确的合法 reason 值，供调用方在真
    分不清失败原因时主动传，不是校验失败的自动兜底值）。
    自身绝不抛异常，调用方可以裸调，不需要再包 try/except。
    """
    try:
        if not isinstance(flow, str) or flow not in _ALLOWED_FLOWS or not _FLOW_RE.match(flow):
            return
        if ok:
            suffix = "ok"
        else:
            if reason not in _ALLOWED_REASONS:
                return
            suffix = reason
        extra = "%s.%s" % (flow, suffix)
        if not _EXTRA_RE.match(extra):
            return
        value = ms if isinstance(ms, (int, float)) and not isinstance(ms, bool) else 0
        track("flow_result", extra=extra, value=value)
    except Exception:
        pass


def track_permission(kind, status):
    """权限状态确认后打点：kind / status 任一不在白名单，整条丢。
    自身绝不抛异常，调用方可以裸调。"""
    try:
        if kind not in _ALLOWED_PERMISSION_KINDS or status not in _ALLOWED_PERMISSION_STATUSES:
            return
        extra = "%s.%s" % (kind, status)
        if not _EXTRA_RE.match(extra):
            return
        track("permission_result", extra=extra)
    except Exception:
        pass


def track_empty_state(screen):
    """空态展示打点：同一进程生命周期内，同一 screen 只发一次（避免持续无结果的
    搜索、或反复刷新，把这个事件刷屏）。自身绝不抛异常，调用方可以裸调。"""
    try:
        if not isinstance(screen, str) or not _EXTRA_RE.match(screen):
            return
        if screen in _empty_states_seen:
            return
        _empty_states_seen.add(screen)
        track("empty_state_shown", extra=screen)
    except Exception:
        pass


def track_crash(top):
    """崩溃顶帧打点：top 应已由调用方截断/slug 化（见 _slugify_exc_name），这里仍
    兜底校验一遍格式，绝不发消息或堆栈原文。自身绝不抛异常，调用方可以裸调。"""
    try:
        if not isinstance(top, str) or not _EXTRA_RE.match(top):
            return
        track("client_crash", extra=top)
    except Exception:
        pass


class flow_timer:
    """`ft = telemetry.flow_timer("ocr")` 起计时；`ft.finish(ok, reason)` 上报一次
    flow_result，耗时 = 两者之间的墙钟毫秒数。同一实例只有第一次 finish() 生效，
    之后的调用（包括 __exit__ 兜底）静默 no-op —— 让多出口函数在每个 return/except
    前都能裸调 finish()，不必操心是否已经报过、会不会重复计数。

    也可当上下文管理器用：`with telemetry.flow_timer("capture") as ft: ...`——正常
    退出且没显式 finish() 过按 ok=True 收尾；有异常穿出按 ok=False, reason="internal"
    收尾（异常仍会重新抛出，__exit__ 不吞异常）。finish()/__exit__ 自身绝不抛异常，
    调用方不需要再包 try/except。
    """

    __slots__ = ("flow", "_t0", "_done")

    def __init__(self, flow):
        self.flow = flow
        self._t0 = time.perf_counter()
        self._done = False

    def finish(self, ok, reason=None):
        try:
            if self._done:
                return
            self._done = True
            ms = int((time.perf_counter() - self._t0) * 1000)
            track_flow(self.flow, ok, reason, ms)
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if not self._done:
                if exc_type is not None:
                    self.finish(False, "internal")
                else:
                    self.finish(True)
        except Exception:
            pass
        return False  # 不吞异常


def _slugify_exc_name(name):
    """把异常类型名裁成 client_crash 允许的 slug：非受控字符换成 _，截到 32 字符，
    绝不含消息/堆栈内容。"""
    try:
        s = _CRASH_SLUG_RE.sub("_", str(name or "")).strip("_")
        return s[:32] or "unknown"
    except Exception:
        return "unknown"


def install_crash_hooks():
    """安装一次 sys.excepthook + threading.excepthook：只上报异常类型名的 slug
    （≤32 字符，不含消息、不含堆栈），随后链式调用原有钩子（保留原有日志/打印
    行为，不吞、不改变原有崩溃表现）。幂等：重复调用只生效一次。自身绝不抛异常。
    """
    global _crash_hooks_installed
    try:
        if _crash_hooks_installed:
            return
        with _crash_hooks_lock:
            if _crash_hooks_installed:
                return
            _crash_hooks_installed = True

            prev_excepthook = sys.excepthook

            def _on_exc(exc_type, exc_value, exc_tb):
                try:
                    track_crash(_slugify_exc_name(getattr(exc_type, "__name__", exc_type)))
                except Exception:
                    pass
                prev_excepthook(exc_type, exc_value, exc_tb)

            sys.excepthook = _on_exc

            prev_thread_hook = threading.excepthook

            def _on_thread_exc(args):
                try:
                    track_crash(_slugify_exc_name(getattr(args.exc_type, "__name__", args.exc_type)))
                except Exception:
                    pass
                prev_thread_hook(args)

            threading.excepthook = _on_thread_exc
    except Exception:
        pass
