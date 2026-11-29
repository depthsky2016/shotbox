"""家族导流标准卡的逻辑（设置 → 通用 第一屏顶部）。

设计：_research/2026-11-29-家族导流系统设计-动态版.md 第二、三节。
本文件是 40-内部工具/gatheon-growth-kit/Family（Swift 包 GatheonFamily）的 Python 移植：
取表缓存、五条挑选规则、5 次未点轮换、不再显示、链接参数，规则与那边的单测逐条对齐（tests/test_family.py）。
Shotbox 不是 Swift / SwiftPM 工程，所以不能直接用那个包；改规则一律先改 Swift 真源与设计，再回来改这里。

隐私：取表是读一个公开静态文件（每天至多一次，失败也算一次），请求不带 Cookie 与任何标识；
遥测沿用 Shotbox 现有的匿名统计（telemetry.track_family），关了就不发，卡照常显示。
文案不出现「推荐」「热门」「限时」，不加角标红点，不弹窗。
"""
import json
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

REGISTRY_URL = "https://gatheon.com/family/v1.json"
MIN_INTERVAL = 24 * 3600
ROTATION_THRESHOLD = 5          # 主卡连续展示这么多次设置页没被点，轮到下一名
HOST_KEY = "shotbox"
BUNDLED_PATH = Path(__file__).resolve().parent / "family_v1.json"
_CN_TZ = timezone(timedelta(hours=8))
_KEY_RE = re.compile(r"^[a-z0-9-]{1,24}$")


# ---------------- 登记表 ----------------

def language_class(ui):
    """界面语言只分两类：简繁中文 → "zh"，其余 → "en"（登记表只有这两套文案）"""
    return "zh" if str(ui or "").lower().startswith("zh") else "en"


def decode(data):
    """解析登记表；结构不对抛 ValueError。"""
    r = json.loads(data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data)
    if not isinstance(r, dict) or not isinstance(r.get("products"), dict) or not isinstance(r.get("hosts"), dict):
        raise ValueError("bad registry")
    r.setdefault("version", 1)
    r.setdefault("campaigns", [])
    return r


def _prod(p):
    """补齐缺省字段（与 Swift 端 decodeIfPresent 默认值一致）"""
    return {
        "platform": p.get("platform", "mac"), "on_sale": p.get("on_sale", True), "paid": p.get("paid", False),
        "name": p.get("name") or {}, "tagline": p.get("tagline") or {}, "icon": p.get("icon") or "",
        "store_id": p.get("store_id"), "site": p.get("site") or {}, "bundle_ids": p.get("bundle_ids") or [],
        "url_scheme": p.get("url_scheme"), "languages": p.get("languages"), "regions_exclude": p.get("regions_exclude") or [],
    }


def localized(field, ui):
    return field.get(language_class(ui)) or field.get("en") or ""


# ---------------- 链接 ----------------

def link_url(host, host_platform, target, ui_language):
    """设计第三节 4：商店链接带 pt=128474688&ct=<宿主>-app&mt=8，官网链接带 utm_source=<宿主>&utm_medium=app&utm_campaign=family。
    ios / mas 宿主一律商店链接；mac 宿主指向 iOS 产品时用商店链接，其余指向官网。"""
    target = _prod(target)
    if host_platform != "mac" or target["platform"] == "ios":
        sid = target["store_id"]
        if not sid:
            return None
        return "https://apps.apple.com/app/id%s?pt=128474688&ct=%s-app&mt=8" % (sid, host)
    site = target["site"]
    base = site.get(language_class(ui_language)) or site.get("en")
    if not base:
        return None
    u = urlparse(base)
    q = parse_qsl(u.query, keep_blank_values=True) + [("utm_source", host), ("utm_medium", "app"), ("utm_campaign", "family")]
    return urlunparse(u._replace(query=urlencode(q)))


# ---------------- 用户本机状态 ----------------

class State:
    """点过「不再显示」的、主卡连续展示未点次数。"""
    def __init__(self, dismissed=None, misses=None):
        self.dismissed = set(dismissed or ())
        self.misses = dict(misses or {})

    def to_json(self):
        return {"dismissed": sorted(self.dismissed), "misses": self.misses}


class MemoryStateStore:
    def __init__(self, state=None):
        self._s = state or State()

    def load(self):
        return State(self._s.dismissed, self._s.misses)

    def save(self, state):
        self._s = State(state.dismissed, state.misses)


class FileStateStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return State(d.get("dismissed"), {k: int(v) for k, v in (d.get("misses") or {}).items()})
        except Exception:
            return State()

    def save(self, state):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state.to_json()), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            pass


# ---------------- 挑选 ----------------

def _campaign_active(c, now):
    try:
        until = datetime.strptime(c["until"], "%Y-%m-%d").replace(tzinfo=_CN_TZ)
    except Exception:
        return False
    if now >= until + timedelta(days=1):
        return False
    if c.get("from"):
        try:
            if now < datetime.strptime(c["from"], "%Y-%m-%d").replace(tzinfo=_CN_TZ):
                return False
        except Exception:
            pass
    return True


def pick(registry, host, ui_language, state, installed=lambda product: False, region=None, now=None, icon_ready=lambda key: True):
    """按设计第二节五条规则挑：
    1 去掉自己 / 平台装不了 / 语言地区不该出现；2 去掉已装；3 去掉「不再显示」；
    4 按权重排（活动置顶），主卡未点满 5 次轮下一名；5 一款不剩返回 None。
    纯函数：不改状态，展示计数由 record_impression 另记。
    返回 {"host", "position", "primary": entry, "others": [entry]}，entry = {key, name, tagline, pitch, card_line, icon, link, is_primary}。"""
    h = registry["hosts"].get(host)
    if not h or not h.get("enabled", True):
        return None
    now = now or datetime.now(_CN_TZ)
    region = region.upper() if region else None
    host_platform = h.get("platform", "mac")
    ordered = [(c["key"], int(c.get("weight", 0))) for c in h.get("candidates", [])]
    # 活动：生效期内置顶（即便不在宿主候选里也加入，仍要过下面的过滤）
    active = [c["target"] for c in registry.get("campaigns", []) if _campaign_active(c, now)]
    for t in reversed(active):
        ordered = [o for o in ordered if o[0] != t]
        ordered.insert(0, (t, 1 << 62))
    # 稳定排序：权重降序，同权重保持表内顺序
    indexed = [k for _, (k, _w) in sorted(enumerate(ordered), key=lambda a: (-a[1][1], a[0]))]

    seen, eligible = set(), []
    for key in indexed:
        if key in seen:
            continue
        seen.add(key)
        raw = registry["products"].get(key)
        if raw is None:
            continue
        p = _prod(raw)
        if key == host:
            continue                                                       # 规则 1：自己
        if not p["on_sale"]:
            continue
        if host_platform != "mac" and not p["store_id"]:
            continue                                                       # 规则 1：ios / mas 宿主只指向商店里的产品
        if p["languages"] is not None and language_class(ui_language) not in p["languages"]:
            continue                                                       # 规则 1：语言（只有英文的产品不进中文界面）
        if region and region in p["regions_exclude"]:
            continue                                                       # 规则 1：商店不在该区上架
        if installed(p):
            continue                                                       # 规则 2
        if key in state.dismissed:
            continue                                                       # 规则 3
        if not icon_ready(key):
            continue                                                       # 图标没下到不显示
        eligible.append(key)
    if not eligible:
        return None                                                        # 规则 5

    # 规则 4：主卡 = 第一个「连续未点 < 5 次」的；全部轮满则从头再来
    primary_key = next((k for k in eligible if state.misses.get(k, 0) < ROTATION_THRESHOLD), eligible[0])

    def entry(k, primary):
        p = _prod(registry["products"][k])
        link = link_url(host, host_platform, p, ui_language)
        if not link:
            return None
        # 主卡专用句（候选的可选字段 pitch，只在「这一对」且有当前语言类的值时才有）；没有就用列表句 tagline（与 Swift 真源 FamilyEntry.cardLine 一致）
        pitch = None
        if primary:
            cand = next((c for c in h.get("candidates", []) if c.get("key") == k), None)
            t = ((cand or {}).get("pitch") or {}).get(language_class(ui_language))
            if isinstance(t, str) and t:
                pitch = t
        tagline = localized(p["tagline"], ui_language)
        return {"key": k, "name": localized(p["name"], ui_language), "tagline": tagline, "pitch": pitch,
                "card_line": (pitch or tagline) if primary else tagline,
                "icon": p["icon"], "link": link, "is_primary": primary}

    main = entry(primary_key, True)
    if main is None:
        return None
    others = [e for e in (entry(k, False) for k in eligible if k != primary_key) if e]
    return {"host": host, "position": h.get("position", "top"), "primary": main, "others": others}


def all_keys(p):
    return [p["primary"]["key"]] + [e["key"] for e in p["others"]]


def record_impression(p, state, eligible_keys=None):
    """设置页打开一次且展示了主卡：主卡未点次数 +1。若全员轮满，下一次先清零重新来。"""
    keys = eligible_keys or all_keys(p)
    if all(state.misses.get(k, 0) >= ROTATION_THRESHOLD for k in keys):
        for k in keys:
            state.misses[k] = 0
    state.misses[p["primary"]["key"]] = state.misses.get(p["primary"]["key"], 0) + 1


def record_click(key, state):
    state.misses[key] = 0


def dismiss(key, state):
    state.dismissed.add(key)


# ---------------- 取表：每天至多一次 / 缓存 / 随包兜底 / 坏数据不覆盖 ----------------

def _default_fetch(url):
    from . import telemetry   # 同一套 certifi SSL context 与 UA（不带 UA 会被 Cloudflare 1010 拦）
    req = urllib.request.Request(url, headers={"User-Agent": telemetry._USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15, context=telemetry._SSL_CTX) as r:
        if r.status != 200:
            raise OSError("status %s" % r.status)
        return r.read()


class Loader:
    def __init__(self, directory, bundled=None, url=REGISTRY_URL, now=time.time, fetch=_default_fetch):
        self.directory, self.bundled, self.url, self._now, self._fetch = Path(directory), bundled, url, now, fetch
        self._lock = threading.Lock()

    @property
    def cache_file(self):
        return self.directory / "registry.json"

    @property
    def attempt_file(self):
        return self.directory / "attempt.txt"

    def current(self):
        """立即可用的表：缓存 → 随包。同步、不联网。"""
        with self._lock:
            for read in (lambda: self.cache_file.read_bytes(), lambda: self.bundled):
                try:
                    d = read()
                    if d:
                        return decode(d)
                except Exception:
                    pass
        return None

    def should_attempt(self):
        with self._lock:
            try:
                t = float(self.attempt_file.read_text(encoding="utf-8").strip())
            except Exception:
                return True
            return self._now() - t >= MIN_INTERVAL

    def refresh_if_needed(self):
        """距上次尝试不足一天则不取。返回是否真的发起了请求。"""
        if not self.should_attempt():
            return False
        with self._lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                self.attempt_file.write_text(str(self._now()), encoding="utf-8")
            except Exception:
                pass
        try:
            data = self._fetch(self.url)
            r = decode(data)                                   # 解析不过就不覆盖缓存
            if r.get("version") != 1 or not r["products"]:
                return True
            with self._lock:
                tmp = self.cache_file.with_suffix(".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, self.cache_file)
        except Exception:
            pass
        return True


# ---------------- 宿主侧接线（已装检测、图标缓存、后台取表、遥测） ----------------

def mac_installed(product):
    """Mac 上按 Bundle ID 查是否已装"""
    try:
        from AppKit import NSWorkspace
        ws = NSWorkspace.sharedWorkspace()
        return any(ws.URLForApplicationWithBundleIdentifier_(b) is not None for b in product.get("bundle_ids", []))
    except Exception:
        return False


def mac_region():
    try:
        from Foundation import NSLocale
        c = NSLocale.currentLocale().objectForKey_("kCFLocaleCountryCodeKey")
        return str(c).upper() if c else None
    except Exception:
        return None


def ui_language():
    """Shotbox 设置界面目前只有简体中文（没有英文界面），所以卡也按中文取文案；
    将来加了界面语言，只改这一处。只有英文的产品因此在这里永远不会出现。"""
    return "zh-Hans"


_PNG = b"\x89PNG\r\n\x1a\n"


class Service:
    def __init__(self, directory, bundled=None, installed=mac_installed, region=mac_region, ui=ui_language,
                 track=None, open_url=None, fetch=_default_fetch, icon_fetch=None, remote_enabled=True, now=time.time):
        self.dir = Path(directory)
        self.loader = Loader(self.dir, bundled=bundled, fetch=fetch, now=now)
        self.store = FileStateStore(self.dir / "state.json")
        self.icon_dir = self.dir / "icons"
        self._installed, self._region, self._ui = installed, region, ui
        self._track = track or (lambda *a, **k: None)
        self._open_url = open_url
        self._icon_fetch = icon_fetch or _default_fetch
        self.remote_enabled = remote_enabled
        self._refreshing = False
        self._lock = threading.Lock()

    @property
    def refreshing(self):
        with self._lock:
            return self._refreshing

    def icon_path(self, key):
        return self.icon_dir / ("%s.png" % key) if _KEY_RE.match(key or "") else None

    def current_pick(self):
        reg = self.loader.current()
        if not reg:
            return None
        return pick(reg, HOST_KEY, self._ui(), self.store.load(), installed=self._installed, region=self._region(),
                    icon_ready=lambda k: self.icon_path(k) is not None and self.icon_path(k).exists())

    def refresh_async(self):
        """后台取表 + 取图标；每天至多一次真取，图标缺的补。绝不阻塞、绝不抛。"""
        if not self.remote_enabled:
            return
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._refresh, name="shotbox-family", daemon=True).start()

    def refresh(self):
        """同步版（测试用）"""
        did = self.loader.refresh_if_needed()
        reg = self.loader.current()
        if reg:
            self._download_icons(reg, only_missing=not did)

    def _refresh(self):
        try:
            self.refresh()
        except Exception:
            pass
        finally:
            with self._lock:
                self._refreshing = False

    def _download_icons(self, reg, only_missing):
        host = reg["hosts"].get(HOST_KEY)
        if not host:
            return
        self.icon_dir.mkdir(parents=True, exist_ok=True)
        for c in host.get("candidates", []):
            p = reg["products"].get(c["key"])
            f = self.icon_path(c["key"])
            if not p or f is None:
                continue
            u = urlparse(p.get("icon") or "")
            if u.scheme != "https" or u.hostname != "gatheon.com":
                continue
            if only_missing and f.exists():
                continue
            try:
                data = self._icon_fetch(p["icon"])
                if data[:8] == _PNG:
                    tmp = f.with_suffix(".tmp")
                    tmp.write_bytes(data)
                    os.replace(tmp, f)
            except Exception:
                pass

    # —— 用户动作（服务端只信自己挑出来的 key，不信前端给的链接） ——

    def _find(self, key):
        p = self.current_pick()
        if not p:
            return None, None
        for e in [p["primary"]] + p["others"]:
            if e["key"] == key:
                return p, e
        return p, None

    def note_appeared(self):
        """设置页出现一次：主卡未点次数 +1，并记一次展示"""
        p = self.current_pick()
        if not p:
            return False
        st = self.store.load()
        record_impression(p, st)
        self.store.save(st)
        self._track("family_impression", p["primary"]["key"], p["position"], True)
        return True

    def note_expanded(self):
        p = self.current_pick()
        if not p:
            return False
        for e in p["others"]:
            self._track("family_impression", e["key"], p["position"], False)
        return True

    def click(self, key, primary=None):
        """primary：点的那一行当时在界面上是不是主卡（界面渲染之后、点击之前状态可能已轮换，以界面所见为准）；不给就按现在的挑选。"""
        p, e = self._find(key)
        if not e:
            return False
        st = self.store.load()
        record_click(key, st)
        self.store.save(st)
        self._track("family_click", key, p["position"], e["is_primary"] if primary is None else bool(primary))
        if self._open_url and urlparse(e["link"]).scheme == "https":
            self._open_url(e["link"])
        return True

    def dismiss(self, key):
        p, e = self._find(key)
        if not e:
            return False
        st = self.store.load()
        dismiss(key, st)
        self.store.save(st)
        return True


def make_service(directory, track, open_url, remote_enabled, preview_ignore=lambda: False):
    """线上（web._family）与测试共用的创建路径：随包兜底表 + 已装检测。
    预览开关 preview_ignore() 为真时候选一律当没装（config.json 的 family_preview_ignore_installed，不做界面入口）。"""
    try:
        bundled = BUNDLED_PATH.read_bytes()
    except OSError:
        bundled = None
    def installed(p):
        try:
            if preview_ignore():
                return False
        except Exception:
            pass
        return mac_installed(p)
    return Service(directory, bundled=bundled, installed=installed, track=track, open_url=open_url, remote_enabled=remote_enabled)
