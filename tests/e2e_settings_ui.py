#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设置中心前端端到端验收（Playwright，手动跑，不进 unittest discover）。

跑法（用系统 python3，装有 playwright 与 chromium；.venv 里没有 playwright）：
    python3 tests/e2e_settings_ui.py [out_dir]                    # 起隔离的真实后端再测
    python3 tests/e2e_settings_ui.py [out_dir] --base-url URL     # 对已在跑的服务测（如开发期 mock）

默认模式的隔离边界（与 tests/e2e_quick_access.py 同一写法）：
- 用 ./.venv/bin/python 起子进程，HOME=/tmp/shotbox-e2e-settings-home、端口 5204、SHOTBOX_NO_HOTKEY=1、
  PYTHONUTF8=1，只起 Flask（web.run_web），不起菜单栏 App；预写隔离配置（遥测关、收录文件夹用示例目录）。
- 绝不碰真实 ~/Library/Application Support/Shotbox；结束时只杀自己起的那个 PID。

检查项（视口 780x620，6 组 x 浅深两态，深浅用 color_scheme 模拟，不靠 ?theme）：
- pageerror / console error 为 0；内容区无横向溢出；每个设置行高度 >= 44px；
- 设置行标签对比度 >= 4.5:1、说明文字 >= 3:1（计算后的前景色，逐级向上合成背景色，WCAG 相对亮度）；
- 深色 body 背景亮度 < 0.1、浅色 > 0.9；侧栏恰好 6 个 data-k；每组内 data-key 不重复，累计覆盖契约列表全部键；
- 全部可见字符串跑文案规则（汉字旁无 ASCII 标点、汉字与字母数字间有半角空格、禁用词、说明单行不超过 40 个汉字）；
- 行为：切换开关后 500ms 内 GET /api/settings 反映新值且无 toast；POST /api/settings 强制 500 时控件回滚并出现行内错误。
- 请求断言（评审 L10）：录制 / 冲突 / AI 配对这些状态不只截图，还断言「请求确实发出」——录制发 POST /api/hotkey/record
  并轮询 status；冲突态点「替换 / 取消」发 resolve，切到别的分组或按 Esc 发 cancel；配对发 POST /api/ai/pair。
- 评审回归（M4 / M5 / M6 / L2 / L3 / L7）：敏感内容胶囊只发改动的那一项；读请求晚到不覆盖刚保存的值、5 秒轮询 / 焦点刷新去重；
  恢复默认撞片段键时在快捷键页提示；录制因内部错误结束有提示；连接配置未复制时 Esc 不关；下拉文案转义。
- 主窗口焦点刷新（评审 M7）：隔离库里预置 260 张，滚到深处后触发 focus：资料库没变化不重取列表、滚动位置不动；
  新增一张后再触发 focus：按已加载条数一次取回、卡片重绘、滚动位置保留。
截图：6 组 x 浅深 12 张 + 8 个状态 x 浅深 16 张，存到 out_dir（默认 /tmp/shotbox-e2e-settings-home/out）。
报告：out_dir/report.json；有任何失败项退出码为 1。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = "/tmp/shotbox-e2e-settings-home"
PORT = 5204
PAGES = ["general", "capture", "keys", "ai", "privacy", "about"]
SCHEMES = ["light", "dark"]
VIEWPORT = {"width": 780, "height": 620}
REAL_HOME = os.path.expanduser("~")
SEED_N = 260   # 隔离库里预置的示例截图数（主窗口焦点刷新测试要超过一页 200 条）

REQUIRED_KEYS = (
    ["watch_dirs", "clipboard_enabled", "clipboard_text_enabled",
     "clipboard_exclusions.password", "clipboard_exclusions.otp", "clipboard_exclusions.card",
     "telemetry_enabled", "email_optin_enabled", "optin_email", "autostart", "paused"]
    + ["hotkeys." + a for a in ["shutter_region", "shutter_window", "shutter_fullscreen", "capture_text",
                                "capture_previous", "scroll_capture", "open_window", "quickpaste_palette"]]
    + ["capture_engine", "capture_magnifier", "window_capture_shadow", "after_capture_copy",
       "qa_position", "qa_autoclose_sec", "cleanup_days"]
)
BANNED = ["请", "您", "哦", "轻松", "一键", "强大"]


def parse_args(argv):
    out, base, i = None, None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--base-url":
            base = argv[i + 1]
            i += 2
            continue
        if a.startswith("--base-url="):
            base = a.split("=", 1)[1]
        elif not a.startswith("--") and out is None:
            out = a
        i += 1
    return out or os.path.join(HOME, "out"), base


OUT, BASE_URL = parse_args(sys.argv[1:])
os.makedirs(OUT, exist_ok=True)


# ---------------------------------------------------------------- 后端（默认模式）
BACKEND = {"proc": None}


def start_backend():
    cfg_dir = os.path.join(HOME, "Library", "Application Support", "Shotbox")
    os.makedirs(cfg_dir, exist_ok=True)
    for d in ("Desktop", os.path.join("Pictures", "截图")):
        os.makedirs(os.path.join(HOME, d), exist_ok=True)
    with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"telemetry_enabled": False, "onboarded": True,
                   "watch_dirs": [os.path.join(HOME, "Desktop"), os.path.join(HOME, "Pictures", "截图")]}, f, ensure_ascii=False)
    env = dict(os.environ, HOME=HOME, SHOTBOX_WEB_PORT=str(PORT), SHOTBOX_NO_HOTKEY="1", PYTHONUTF8="1")
    env.pop("__CFBundleIdentifier", None)
    for name in ("shotbox.db", "shotbox.db-wal", "shotbox.db-shm"):   # 隔离库每次重建，预置数据才可重复（只删隔离 HOME 里的文件）
        try:
            os.remove(os.path.join(cfg_dir, name))
        except FileNotFoundError:
            pass
    seed_library(1, SEED_N)
    log = open(os.path.join(OUT, "backend.log"), "w", encoding="utf-8")
    BACKEND["proc"] = subprocess.Popen(
        [os.path.join(ROOT, ".venv", "bin", "python"), "-c", "from shotbox import web; web.run_web(port=%d)" % PORT],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % PORT
    deadline = time.time() + 30
    while time.time() < deadline:
        if BACKEND["proc"].poll() is not None:
            raise RuntimeError("后端进程提前退出，见 %s/backend.log" % OUT)
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if r.status == 200:
                    return base
        except Exception:
            time.sleep(0.4)
    raise RuntimeError("等 /health 超时（30 秒）")


SEED_PY = r"""
import sys
from datetime import datetime, timezone
from shotbox import db
db.init()
start, n = int(sys.argv[1]), int(sys.argv[2])
ts = datetime.now(timezone.utc).isoformat()
for i in range(start, start + n):
    db.insert({"content_hash": "e2e-%d" % i, "captured_at": ts, "ingested_at": ts, "path": "/tmp/e2e-%d.png" % i,
               "thumb_path": "/tmp/e2e-%d.jpg" % i, "fmt": "png", "width": 120, "height": 80, "ocr_text": "e2e seed %d" % i,
               "ocr_conf": 0.9, "app_bundle": "com.example.e2e", "app_name": "E2E", "window_title": "", "url": "",
               "title": "示例截图 %d" % i, "tags": "", "category": "技术", "engine": "e2e", "value_grade": "normal",
               "junk_signals": "[]", "junk_score": 0, "state": "saved", "capture_route": "file", "collections": "[]",
               "context_source": "e2e", "url_host": "", "dominant_color": "blue"})
"""


def seed_library(start, n):
    """往隔离库（HOME=/tmp/shotbox-e2e-settings-home）里插 n 条示例记录；只写隔离 HOME，不碰真实库。"""
    env = dict(os.environ, HOME=HOME, PYTHONUTF8="1")
    env.pop("__CFBundleIdentifier", None)
    subprocess.run([os.path.join(ROOT, ".venv", "bin", "python"), "-c", SEED_PY, str(start), str(n)],
                   cwd=ROOT, env=env, check=True, timeout=60, stdout=subprocess.DEVNULL)


def stop_backend():
    p = BACKEND["proc"]
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()


# ---------------------------------------------------------------- 页面内检查脚本
CHECK_JS = r"""
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const parse = (c) => {
    let m = c.match(/^rgba?\(([^)]+)\)/);
    if (m) { const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; }
    m = c.match(/^color\(srgb ([^)]+)\)/);
    if (m) { const p = m[1].split(/[ \/]+/).filter(Boolean).map(Number); return { r: p[0] * 255, g: p[1] * 255, b: p[2] * 255, a: p.length > 3 ? p[3] : 1 }; }
    return null;
  };
  const over = (f, b) => ({ r: f.r * f.a + b.r * (1 - f.a), g: f.g * f.a + b.g * (1 - f.a), b: f.b * f.a + b.b * (1 - f.a), a: 1 });
  const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
  const lum = (c) => 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
  const bgOf = (el) => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) {
      const c = parse(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0) { layers.push(c); if (c.a >= 1) break; }
    }
    let base = { r: 255, g: 255, b: 255, a: 1 };
    for (let i = layers.length - 1; i >= 0; i--) base = over(layers[i], base);
    return base;
  };
  const opacityOf = (el) => { let o = 1; for (let n = el; n; n = n.parentElement) o *= parseFloat(getComputedStyle(n).opacity); return o; };
  const ratio = (el) => {
    const bg = bgOf(el), f = parse(getComputedStyle(el).color);
    const fg = over({ r: f.r, g: f.g, b: f.b, a: f.a * opacityOf(el) }, bg);
    const a = lum(fg), b = lum(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  };
  const R = {};
  const sc = document.getElementById('scroll');
  R.overflow = { scrollWidth: sc.scrollWidth, clientWidth: sc.clientWidth, doc: [document.documentElement.scrollWidth, document.documentElement.clientWidth] };
  R.rowHeightFail = [...document.querySelectorAll('.row')].filter(vis)
    .filter((e) => e.getBoundingClientRect().height < 43.99)
    .map((e) => (e.dataset.key || (e.querySelector('.lbl') || {}).textContent || '?') + ' ' + e.getBoundingClientRect().height.toFixed(1));
  R.rowCount = [...document.querySelectorAll('.row')].filter(vis).length;
  R.contrastFail = [];
  R.contrastMin = { lbl: 99, sub: 99 };
  for (const [sel, min, k] of [['.row .lbl', 4.5, 'lbl'], ['.row .sub', 3, 'sub']]) {
    for (const el of document.querySelectorAll(sel)) {
      if (!vis(el) || el.closest('.row.disabled')) continue;
      const c = ratio(el);
      R.contrastMin[k] = Math.min(R.contrastMin[k], c);
      if (c < min) R.contrastFail.push(sel + ' ' + c.toFixed(2) + ' ' + el.textContent.trim().slice(0, 24));
    }
  }
  R.bgLum = lum(parse(getComputedStyle(document.body).backgroundColor));
  R.bgColor = getComputedStyle(document.body).backgroundColor;
  R.navCount = document.querySelectorAll('[data-k]').length;
  R.navActive = [...document.querySelectorAll('.side a.on')].map((a) => a.dataset.k);
  R.keys = [...document.querySelectorAll('[data-key]')].map((e) => e.dataset.key);
  R.bodyText = document.body.innerText;
  // 可见字符串（用户数据：路径、等宽块、输入框值不参与文案规则）
  const skip = '.path, .code, .mono, input, textarea, script, style';
  const strs = [];
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    const t = n.nodeValue.trim();
    if (!t) continue;
    const p = n.parentElement;
    if (!p || p.closest(skip)) continue;
    if (p.tagName !== 'OPTION' && !vis(p)) continue;
    strs.push(t);
  }
  for (const el of document.querySelectorAll('[aria-label],[title],[placeholder]')) {
    if (el.closest('.path, .code, .mono') || !vis(el)) continue;
    for (const a of ['aria-label', 'title', 'placeholder']) {
      const v = el.getAttribute(a);
      if (v && v.indexOf('/') < 0) strs.push(v);
    }
  }
  R.strings = strs;
  R.longLines = [];
  for (const el of document.querySelectorAll('.sub, .foot, .sheet-hd p, .intro p, .once, .cloud-note, .notice')) {
    if (!vis(el) || el.closest('.path, .code, .mono') || el.classList.contains('mono')) continue;
    for (const line of el.innerHTML.split(/<br\s*\/?>/i)) {
      const d = document.createElement('div'); d.innerHTML = line;
      const han = (d.textContent.match(/[一-鿿]/g) || []).length;
      if (han > 40) R.longLines.push(han + ' ' + d.textContent.trim().slice(0, 30));
    }
  }
  return R;
}
"""

RE_ASCII_PUNCT = re.compile(r"[一-鿿][,.;:!?()\[\]\"']|[,.;:!?()\[\]\"'][一-鿿]")
RE_SPACE = re.compile(r"[一-鿿][A-Za-z0-9]|[A-Za-z0-9][一-鿿]")


def copy_violations(strings):
    bad = []
    for s in strings:
        if RE_ASCII_PUNCT.search(s):
            bad.append(("汉字旁 ASCII 标点", s))
        if RE_SPACE.search(s):
            bad.append(("汉字与字母数字之间缺半角空格", s))
        for w in BANNED:
            if w in s:
                bad.append(("禁用词 " + w, s))
    return bad


# ---------------------------------------------------------------- 主流程
FAILURES = []
REPORT = {"base_url": None, "pages": {}, "behavior": {}, "states": [], "shots": [], "failures": FAILURES}


def fail(msg):
    FAILURES.append(msg)
    print("  FAIL", msg, flush=True)


def get_json(path):
    with urllib.request.urlopen(REPORT["base_url"] + path, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def new_page(browser, scheme, bucket):
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=2, color_scheme=scheme, locale="zh-CN")
    page = ctx.new_page()
    page.on("pageerror", lambda e: bucket.append("pageerror: %s" % e))
    page.on("console", lambda m: bucket.append("console error: %s" % m.text) if m.type == "error" else None)
    return ctx, page


def open_settings(page, key, wait_perms=True, fresh=False):
    if fresh:   # 同一文档里只改 hash 不会重新加载页面；要换掉页内状态 / fetch 包装就先离开再进
        page.goto("about:blank")
    page.goto("%s/settings#%s" % (REPORT["base_url"], key))
    page.wait_for_selector("body[data-ready='1']", timeout=10000)
    if key == "privacy" and wait_perms:
        try:
            page.wait_for_function("!document.body.innerText.includes('检测中')", timeout=4000)
        except Exception:
            pass
    page.wait_for_timeout(450)


def shot(page, name):
    path = os.path.join(OUT, name)
    page.screenshot(path=path)
    REPORT["shots"].append(name)
    text = page.evaluate("document.body.innerText")
    if REAL_HOME in text or "/Users/" in text:
        fail("截图 %s 出现真实路径" % name)
    return path


def collect_requests(page):
    """记下页面发出的全部请求：(方法, 路径, 请求体原文)。"""
    log = []
    page.on("request", lambda r: log.append((r.method, urlsplit(r.url).path, r.post_data)))
    return log


def sent(log, method, path, pred=None):
    out = []
    for m, pth, body in log:
        if m != method or pth != path:
            continue
        if pred is not None:
            try:
                data = json.loads(body) if body else None
            except ValueError:
                data = None
            if not pred(data):
                continue
        out.append((m, pth, body))
    return out


def check_pages(browser):
    all_keys = set()
    for scheme in SCHEMES:
        errors = []
        ctx, page = new_page(browser, scheme, errors)
        for key in PAGES + ["ai+client"]:
            tag = "%s/%s" % (scheme, key)
            print("检查", tag, flush=True)
            if key == "ai+client":       # AI 页再测一遍「已有连接」形态（真实后端默认没有客户端）
                page.route("**/api/ai/overview", lambda r: fulfill_json(r, FAKE_AI))
                open_settings(page, "ai")
            else:
                open_settings(page, key)
            R = page.evaluate(CHECK_JS)
            item = {
                "overflow": R["overflow"], "rows": R["rowCount"], "rowHeightFail": R["rowHeightFail"],
                "contrastMin": R["contrastMin"], "contrastFail": R["contrastFail"], "bgLum": round(R["bgLum"], 4),
                "navCount": R["navCount"], "navActive": R["navActive"], "keys": R["keys"],
            }
            if R["overflow"]["scrollWidth"] > R["overflow"]["clientWidth"]:
                fail("%s 内容区横向溢出 %s" % (tag, R["overflow"]))
            if R["overflow"]["doc"][0] > R["overflow"]["doc"][1]:
                fail("%s 页面横向溢出 %s" % (tag, R["overflow"]["doc"]))
            if R["rowHeightFail"]:
                fail("%s 设置行高度不足 44：%s" % (tag, R["rowHeightFail"]))
            if R["contrastFail"]:
                fail("%s 对比度不足：%s" % (tag, R["contrastFail"]))
            if scheme == "dark" and not R["bgLum"] < 0.1:
                fail("%s 深色 body 背景亮度 %.3f 不小于 0.1" % (tag, R["bgLum"]))
            if scheme == "light" and not R["bgLum"] > 0.9:
                fail("%s 浅色 body 背景亮度 %.3f 不大于 0.9" % (tag, R["bgLum"]))
            if R["navCount"] != 6:
                fail("%s 侧栏 data-k 数量 %d，应为 6" % (tag, R["navCount"]))
            if R["navActive"] != [key.split("+")[0]]:
                fail("%s 当前分组高亮 %s，应为 [%s]" % (tag, R["navActive"], key.split("+")[0]))
            dup = sorted({k for k in R["keys"] if R["keys"].count(k) > 1})
            if dup:
                fail("%s data-key 重复：%s" % (tag, dup))
            all_keys.update(R["keys"])
            if key == "ai+client":
                page.unroute("**/api/ai/overview")
            bad = copy_violations(R["strings"])
            item["copyViolations"] = bad
            for rule, s in bad:
                fail("%s 文案规则「%s」：%s" % (tag, rule, s))
            for ln in R["longLines"]:
                fail("%s 说明单行超过 40 个汉字：%s" % (tag, ln))
            item["longLines"] = R["longLines"]
            REPORT["pages"][tag] = item
            shot(page, "page-%s-%s.png" % (key.replace("+", "-"), scheme))
        if errors:
            fail("%s 有 %d 条 pageerror / console error：%s" % (scheme, len(errors), errors[:5]))
        REPORT["pages"]["errors-" + scheme] = errors
        ctx.close()
    missing = [k for k in REQUIRED_KEYS if k not in all_keys]
    REPORT["pages"]["keys_missing"] = missing
    REPORT["pages"]["keys_total"] = len(all_keys)
    if missing:
        fail("data-key 未覆盖：%s" % missing)


def check_behavior(browser):
    errors = []
    ctx, page = new_page(browser, "light", errors)
    open_settings(page, "capture")
    sw = page.locator('[data-key="after_capture_copy"] .sw')
    before = get_json("/api/settings")["after_capture_copy"]
    # 1) 切换后 500ms 内反映到 GET，且无 toast
    sw.click()
    page.wait_for_timeout(500)
    after = get_json("/api/settings")["after_capture_copy"]
    toast = page.query_selector('.toast, [class*="toast"], [role="alert"]')
    REPORT["behavior"]["toggle"] = {"before": before, "after": after, "toast": bool(toast)}
    if after == before:
        fail("切换 after_capture_copy 后 500ms 内 GET /api/settings 未反映新值（%s）" % after)
    if toast:
        fail("成功切换后页面出现 toast / alert 元素")
    sw.click()                       # 还原
    page.wait_for_timeout(500)
    if get_json("/api/settings")["after_capture_copy"] != before:
        fail("还原 after_capture_copy 失败")
    # 2) POST /api/settings 强制 500：控件回滚 + 行内错误
    def handler(route):
        if route.request.method == "POST":
            route.fulfill(status=500, content_type="application/json",
                          body=json.dumps({"ok": False, "field": "after_capture_copy", "error": "boom", "message": "没能保存，已恢复原值"}, ensure_ascii=False))
        else:
            route.continue_()
    page.route("**/api/settings", handler)
    orig = sw.get_attribute("aria-checked")
    sw.click()
    page.wait_for_timeout(700)
    now = page.locator('[data-key="after_capture_copy"] .sw').get_attribute("aria-checked")
    err_loc = page.locator('[data-key="after_capture_copy"] .row-err')
    err_txt = err_loc.inner_text() if err_loc.count() else ""
    REPORT["behavior"]["rollback"] = {"original": orig, "after_500": now, "error_text": err_txt}
    if now != orig:
        fail("POST 返回 500 后开关没有回到原值（%s -> %s）" % (orig, now))
    if not err_txt.strip():
        fail("POST 返回 500 后该行没有出现错误说明")
    page.unroute("**/api/settings", handler)
    page.wait_for_timeout(300)
    clean = [e for e in errors if "Failed to load resource" not in e]   # 强制 500 本身会让浏览器记一条
    if clean:
        fail("行为测试页有 pageerror / console error：%s" % clean[:3])
    ctx.close()


FAKE_AI = {"ok": True, "http_base_url": "http://127.0.0.1:5176/context/v1",
           "scopes": [{"key": k, "label": k, "detail": "", "default": i < 5} for i, k in enumerate(
               ["context.inbox.read", "context.search", "context.detail.read", "context.manage.apply",
                "context.manage.auto", "context.sensitive.read", "context.image.read"])],
           "default_scopes": ["context.inbox.read", "context.search", "context.detail.read", "context.manage.apply", "context.manage.auto"],
           "clients": [{"id": 1, "name": "Claude Desktop", "created_at": "2026-10-05T12:28:42+08:00", "revoked_at": None, "last_used_at": None,
                        "scopes": ["context.inbox.read", "context.search", "context.detail.read", "context.manage.apply", "context.manage.auto"]}]}
FAKE_PAIR = {"ok": True, "client": {"id": 2, "name": "Claude Desktop"}, "token": "demo",
             "mcp": {"command": "/Applications/Shotbox.app/Contents/Resources/shotbox-mcp", "args": [], "env": {"SHOTBOX_CONTEXT_TOKEN": "••••••••"}},
             "http": {"base_url": "http://127.0.0.1:5176/context/v1", "authorization": "Bearer ••••••••"}}
FAKE_OCR = {"status": "running", "total": 1284, "processed": 312, "updated": 140, "unchanged": 100, "empty": 5, "kept": 0,
            "failed": 0, "missing": 0, "skipped": 0, "started_at": "2026-10-05T12:00:00+08:00", "finished_at": None, "backup": "library-backup.db"}


def fulfill_json(route, data, status=200):
    route.fulfill(status=status, content_type="application/json", body=json.dumps(data, ensure_ascii=False))


def paused_route(route):
    if route.request.method != "GET":
        return route.continue_()
    resp = route.fetch()
    data = resp.json()
    data["paused"] = True
    route.fulfill(response=resp, body=json.dumps(data, ensure_ascii=False), headers={"content-type": "application/json"})


# 把 fetch 包一层：第一个 GET /api/settings 的响应晚 900ms 才交给页面（服务端是立刻读的，读到的是发出时的值）；顺便计数
SLOW_FETCH_JS = """
() => {
  window.__slow = 0; window.__gets = 0;
  if (window.__fetchPatched) return;
  window.__fetchPatched = true;
  const orig = window.fetch.bind(window);
  window.fetch = (u, o) => {
    const p = orig(u, o), isGet = !o || !o.method || o.method === 'GET';
    if (isGet && String(u).indexOf('/api/settings') === 0 && String(u).indexOf('/api/settings-') !== 0) {
      window.__gets++;
      if (window.__slow > 0) { window.__slow--; return p.then((r) => new Promise((res) => setTimeout(() => res(r), 900))); }
    }
    return p;
  };
}
"""


def check_conflict_flow(browser):
    """冲突态的三条出口都要把决定发给后端：点取消 / 点替换 / 切到别的分组（离开等于取消）/ 按 Esc。"""
    conflict = {"state": "conflict", "action": "shutter_window", "combo": {"keyCode": 18, "mask": 768, "label": "⇧⌘1"},
                "conflict": {"kind": "action", "action": "capture_text", "snippet_id": None, "name": "截取文字", "label": "⇧⌘1"}}

    def setup(page, settings_after=None):
        page.route("**/api/hotkey/record", lambda r: fulfill_json(r, {"ok": True}) if r.request.method == "POST" else r.continue_())
        page.route("**/api/hotkey/record/status", lambda r: fulfill_json(r, conflict))
        page.route("**/api/hotkey/record/resolve", lambda r: fulfill_json(
            r, {"ok": True, "state": "saved" if json.loads(r.request.post_data)["decision"] == "replace" else "cancelled",
                "settings": settings_after or get_json("/api/settings")}))

    def enter(page):
        page.locator('[data-key="hotkeys.shutter_window"] .hk').click()
        page.wait_for_selector(".notice", timeout=4000)

    cases = [
        ("点取消", lambda p: p.locator('[data-act="resolve"][data-d="cancel"]').click(), "cancel"),
        ("点替换", lambda p: p.locator('[data-act="resolve"][data-d="replace"]').click(), "replace"),
        ("切到别的分组", lambda p: p.locator('.side a[data-k="capture"]').click(), "cancel"),
        ("按 Esc", lambda p: p.keyboard.press("Escape"), "cancel"),
    ]
    errors = []
    ctx, page = new_page(browser, "light", errors)
    try:
        for label, act, want in cases:
            page.unroute_all()
            setup(page)
            open_settings(page, "keys")
            log = collect_requests(page)
            enter(page)
            act(page)
            page.wait_for_timeout(500)
            got = sent(log, "POST", "/api/hotkey/record/resolve", lambda b, w=want: b == {"decision": w})
            REPORT["behavior"]["conflict-" + label] = len(got)
            if len(got) != 1:
                fail("冲突态「%s」没有发出 resolve {decision:%s}（实际 %s）" % (label, want, [x for x in log if "resolve" in x[1]]))
    finally:
        ctx.close()
    clean = [e for e in errors if "Failed to load resource" not in e]
    if clean:
        fail("冲突流程页有 pageerror / console error：%s" % clean[:3])


def check_regressions(browser):
    """评审回归：M4 / M5 / M6 / L2 / L3 / L7（后端半边在 tests/test_settings_api.py）。"""
    errors = []
    ctx, page = new_page(browser, "light", errors)
    try:
        # —— M4：敏感内容胶囊只发改动的那一项，连点两个互不覆盖 ——
        open_settings(page, "general")
        orig = get_json("/api/settings")["clipboard_exclusions"]
        log = collect_requests(page)
        for n in ("otp", "card"):
            page.locator('[data-key="clipboard_exclusions.%s"]' % n).click()    # 连点，不等第一个返回
        page.wait_for_timeout(700)
        bodies = [json.loads(b) for _m, _p, b in sent(log, "POST", "/api/settings")]
        REPORT["behavior"]["chip-bodies"] = bodies
        want = [{"clipboard_exclusions": {"otp": not orig["otp"]}}, {"clipboard_exclusions": {"card": not orig["card"]}}]
        if sorted(map(json.dumps, bodies)) != sorted(map(json.dumps, want)):
            fail("敏感内容胶囊应各自只发改动的那一项：%s" % bodies)
        now = get_json("/api/settings")["clipboard_exclusions"]
        if now != dict(orig, otp=not orig["otp"], card=not orig["card"]):
            fail("连点两个胶囊后服务端状态不是两次点击的叠加：%s" % now)
        for n in ("otp", "card"):    # 还原
            page.locator('[data-key="clipboard_exclusions.%s"]' % n).click()
        page.wait_for_timeout(600)
        if get_json("/api/settings")["clipboard_exclusions"] != orig:
            fail("还原敏感内容勾选失败")

        # —— M5：读请求晚到不覆盖刚保存的值 ——
        open_settings(page, "capture", fresh=True)
        page.evaluate(SLOW_FETCH_JS)
        sw = page.locator('[data-key="after_capture_copy"] .sw')
        before = get_json("/api/settings")["after_capture_copy"]
        page.evaluate("() => { window.__slow = 1; window.__sbRefresh(); }")     # 一个「保存前」发出、900ms 后才回来的读
        page.wait_for_timeout(60)
        sw.click()
        page.wait_for_timeout(1500)
        shown = sw.get_attribute("aria-checked")
        REPORT["behavior"]["stale-read"] = {"before": before, "shown": shown, "server": get_json("/api/settings")["after_capture_copy"]}
        if shown != str(not before).lower():
            fail("晚到的读覆盖了刚保存的值：开关显示 %s，应为 %s" % (shown, str(not before).lower()))
        sw.click()
        page.wait_for_timeout(500)
        if get_json("/api/settings")["after_capture_copy"] != before:
            fail("还原 after_capture_copy 失败")

        # —— M5：刷新去重（上一轮没回来就不发下一轮；焦点触发的刷新补一次）——
        open_settings(page, "capture", fresh=True)
        page.evaluate(SLOW_FETCH_JS)
        page.evaluate("() => { window.__slow = 1; window.__sbRefresh(); window.__sbRefresh(); window.__sbRefresh(); }")
        page.wait_for_timeout(2300)
        gets = page.evaluate("window.__gets")
        REPORT["behavior"]["refresh-dedupe-gets"] = gets
        if gets != 2:
            fail("连续 3 次刷新应合并成 2 次 GET /api/settings（一次在途 + 一次补发），实际 %s" % gets)

        # —— M6：恢复默认撞了片段快捷键 → 快捷键页提示 ——
        settings_now = get_json("/api/settings")
        disabled = [{"action": "quickpaste_palette", "name": "快速粘贴面板", "label": "⌃⌘;", "snippet": "签名"}]
        page.route("**/api/settings/reset", lambda r: fulfill_json(r, {"ok": True, "settings": settings_now, "hotkeys_disabled": disabled}))
        open_settings(page, "privacy")
        page.evaluate("document.getElementById('scroll').scrollTop = 1e6")
        page.locator('[data-act="reset-all"]').click()
        page.wait_for_selector(".sheet")
        body = page.locator("#sh-d").inner_text()
        if "撞" not in body or "停用" not in body:
            fail("恢复默认确认面板没有说明撞键的默认动作会先停用：%s" % body)
        page.locator('[data-act="sheet-ok"]').click()
        page.wait_for_selector(".sheet", state="detached", timeout=4000)
        page.locator('.side a[data-k="keys"]').click()
        page.wait_for_selector(".notice.warn", timeout=4000)
        note = page.locator(".notice.warn").first.inner_text().strip()
        REPORT["behavior"]["reset-note"] = note
        if "快速粘贴面板" not in note or "签名" not in note or "已先停用" not in note:
            fail("恢复默认后快捷键页没有提示被停用的动作：%s" % note)
        for rule, text in copy_violations([note, body]):
            fail("恢复默认提示文案规则「%s」：%s" % (rule, text))
        page.locator('.side a[data-k="capture"]').click()
        page.locator('.side a[data-k="keys"]').click()
        page.wait_for_timeout(300)
        if page.locator(".notice.warn").count():
            fail("离开快捷键页后提示应清掉")
        page.unroute("**/api/settings/reset")

        # —— L3：录制因内部错误结束要给提示 ——
        page.route("**/api/hotkey/record", lambda r: fulfill_json(r, {"ok": True}) if r.request.method == "POST" else r.continue_())
        page.route("**/api/hotkey/record/status", lambda r: fulfill_json(r, {"state": "cancelled", "action": "shutter_window", "error": "internal"}))
        open_settings(page, "keys")
        page.locator('[data-key="hotkeys.shutter_window"] .hk').click()
        page.wait_for_selector('[data-key="hotkeys.shutter_window"] .row-err', timeout=4000)
        msg = page.locator('[data-key="hotkeys.shutter_window"] .row-err').inner_text().strip()
        REPORT["behavior"]["rec-error"] = msg
        if "没能录制" not in msg:
            fail("录制因内部错误结束时没有提示：%s" % msg)
        for rule, text in copy_violations([msg]):
            fail("录制错误提示文案规则「%s」：%s" % (rule, text))
        page.unroute("**/api/hotkey/record")
        page.unroute("**/api/hotkey/record/status")

        # —— L2：下拉文案转义（后端已归一化，这里模拟脏数据直达前端）——
        def dirty(route):
            if route.request.method != "GET":
                return route.continue_()
            resp = route.fetch()
            data = resp.json()
            data["qa_autoclose_sec"] = "<b>x</b>"
            route.fulfill(response=resp, body=json.dumps(data, ensure_ascii=False), headers={"content-type": "application/json"})
        page.route("**/api/settings", dirty)
        open_settings(page, "capture", fresh=True)
        if page.locator('select option b, .seg b').count():
            fail("qa_autoclose_sec 里的标签被当成 HTML 渲染进了下拉")
        opts = page.locator('[data-key="qa_autoclose_sec"] select option').all_inner_texts()
        if not any("<b>x</b>" in o for o in opts):
            fail("脏数据应按原文显示（转义后），实际选项 %s" % opts)
        page.unroute("**/api/settings", dirty)

        # —— L7：连接配置里的密钥只显示一次，没复制过时 Esc 不直接关 ——
        page.route("**/api/ai/overview", lambda r: fulfill_json(r, FAKE_AI))
        page.route("**/api/ai/pair", lambda r: fulfill_json(r, FAKE_PAIR))
        open_settings(page, "ai")
        page.locator('[data-act="pair-open"]').click()
        page.locator('[data-act="pair-go"]').click()
        page.wait_for_selector(".code", timeout=4000)
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        still = page.locator(".code").count()
        focus_done = page.evaluate("document.activeElement && document.activeElement.dataset && document.activeElement.dataset.f")
        REPORT["behavior"]["config-esc"] = {"still_open": bool(still), "focus": focus_done}
        if not still:
            fail("连接配置还没复制，Esc 就把面板关了（密钥只显示一次）")
        if focus_done != "sheet:done":
            fail("Esc 后焦点应移到「完成」，实际 %s" % focus_done)
        page.locator('[data-act="cfg-copy"]').click()
        page.wait_for_timeout(300)
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        if page.locator(".code").count():
            fail("复制过之后 Esc 应能关闭连接配置面板")
    except Exception as e:  # noqa: BLE001
        fail("评审回归检查异常中止：%s" % str(e)[:300])
    finally:
        ctx.close()
    clean = [e for e in errors if "Failed to load resource" not in e]
    if clean:
        fail("评审回归页有 pageerror / console error：%s" % clean[:3])


def check_main_focus(browser):
    """评审 M7：主窗口重新获得焦点——资料库没变化不重取列表、不丢滚动位置；有变化时按已加载条数取回并保留位置。"""
    errors = []
    ctx, page = new_page(browser, "light", errors)
    try:
        log = collect_requests(page)
        page.goto(REPORT["base_url"] + "/")
        page.wait_for_selector("#grid .card", timeout=10000)
        # 滚到底，把分页全部加载出来（首页 200 条 + 余下 60 条）
        for _ in range(12):
            page.evaluate("document.getElementById('grid').scrollTop = 1e7")
            page.wait_for_timeout(250)
            if page.evaluate("document.querySelectorAll('#grid .card').length") >= SEED_N:
                break
        loaded = page.evaluate("document.querySelectorAll('#grid .card').length")
        if loaded < SEED_N:
            fail("主窗口没有把预置的 %d 张加载完（%d）" % (SEED_N, loaded))
            return
        page.evaluate("document.getElementById('grid').scrollTop = 4000")
        page.wait_for_timeout(300)
        top0 = page.evaluate("document.getElementById('grid').scrollTop")
        page.evaluate("document.querySelector('#grid .card').__mark = 1")
        page.wait_for_timeout(2100)                      # 过 2 秒节流
        n_items0 = len(sent(log, "GET", "/api/items"))
        n_stats0 = len(sent(log, "GET", "/api/stats"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")      # 第一次：listSig 还没建立，会重取一次并建立指标
        page.wait_for_timeout(1200)
        page.evaluate("document.querySelector('#grid .card').__mark = 1")
        page.wait_for_timeout(2100)
        n_items1 = len(sent(log, "GET", "/api/items"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")      # 第二次：资料库没变
        page.wait_for_timeout(1200)
        n_items2 = len(sent(log, "GET", "/api/items"))
        n_stats2 = len(sent(log, "GET", "/api/stats"))
        marked = page.evaluate("!!document.querySelector('#grid .card').__mark")
        top1 = page.evaluate("document.getElementById('grid').scrollTop")
        REPORT["behavior"]["focus-unchanged"] = {"items_requests_added": n_items2 - n_items1, "stats_requests_added": n_stats2 - n_stats0,
                                                  "same_dom": marked, "scrollTop": [top0, top1]}
        if n_items2 != n_items1:
            fail("资料库没变化，焦点刷新不该重新请求列表（多了 %d 次 /api/items）" % (n_items2 - n_items1))
        if n_stats2 <= n_stats0:
            fail("焦点刷新应照常刷新侧栏统计（/api/stats）")
        if not marked:
            fail("资料库没变化，焦点刷新不该重绘卡片")
        if abs(top1 - top0) > 2:
            fail("资料库没变化，焦点刷新后滚动位置变了：%s -> %s" % (top0, top1))

        # 新增一张 → 再触发 focus：一次（分块）取回已加载的 260+1 张，位置保留
        seed_library(SEED_N + 1, 1)
        page.wait_for_timeout(2100)
        before_items = len(sent(log, "GET", "/api/items"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(1500)
        after = sent(log, "GET", "/api/items")[before_items:]
        count_text = page.evaluate("document.getElementById('count').textContent")
        cards = page.evaluate("document.querySelectorAll('#grid .card').length")
        marked2 = page.evaluate("!!document.querySelector('#grid .card').__mark")
        top2 = page.evaluate("document.getElementById('grid').scrollTop")
        REPORT["behavior"]["focus-changed"] = {"items_requests_added": len(after), "count": count_text, "cards": cards,
                                                "re_rendered": not marked2, "scrollTop": [top0, top2]}
        if not after:
            fail("资料库新增了一张，焦点刷新应重取列表")
        first = page.evaluate("(document.querySelector('#grid .card .t') || {}).textContent || ''")
        REPORT["behavior"]["focus-changed"]["first_card"] = first
        # 「按已加载条数」取回：仍是 260 张，最新那张挤到最前，计数更新为 261（最后一张滚到底时分页补上）
        if cards != SEED_N or str(SEED_N + 1) not in count_text or str(SEED_N + 1) not in first:
            fail("焦点刷新后应按已加载的 %d 条取回且最新一张(%d)排在最前，实际卡片 %d、首张「%s」、计数「%s」"
                 % (SEED_N, SEED_N + 1, cards, first, count_text))
        if marked2:
            fail("资料库变了，列表应该重绘（新增的那张要出现）")
        if abs(top2 - top0) > 60:
            fail("资料库变了，焦点刷新后滚动位置应保留：%s -> %s" % (top0, top2))
    except Exception as e:  # noqa: BLE001
        fail("主窗口焦点刷新检查异常中止：%s" % str(e)[:300])
    finally:
        ctx.close()
    clean = [e for e in errors if "Failed to load resource" not in e]
    if clean:
        fail("主窗口页有 pageerror / console error：%s" % clean[:3])



def state_pages(browser):
    errors_by_scheme = {}
    for scheme in SCHEMES:
        errors = []
        errors_by_scheme[scheme] = errors

        def run(name, setup, act, key, scroll_bottom=False, check=None):
            ctx, page = new_page(browser, scheme, errors)
            log = collect_requests(page)
            try:
                setup(page)
                open_settings(page, key)
                act(page)
                if scroll_bottom:
                    page.evaluate("document.getElementById('scroll').scrollTop = 1e6")
                page.wait_for_timeout(700)
                if check:
                    check(page, log)
                shot(page, "state-%s-%s.png" % (name, scheme))
                REPORT["states"].append("%s/%s" % (name, scheme))
                print("状态图", name, scheme, flush=True)
            except Exception as e:  # noqa: BLE001
                fail("状态图 %s/%s 失败：%s" % (name, scheme, str(e)[:200]))
            finally:
                ctx.close()

        rec_ok = lambda p: p.route("**/api/hotkey/record", lambda r: fulfill_json(r, {"ok": True}))

        def rec_setup(state):
            def f(p):
                rec_ok(p)
                p.route("**/api/hotkey/record/status", lambda r: fulfill_json(r, state))
            return f

        conflict = {"state": "conflict", "action": "shutter_window", "combo": {"keyCode": 18, "mask": 768, "label": "⇧⌘1"},
                    "conflict": {"kind": "action", "action": "capture_text", "snippet_id": None, "name": "截取文字", "label": "⇧⌘1"}}
        def chk(cond, msg):
            if not cond:
                fail("%s/%s：%s" % (name_now[0], scheme, msg))
        name_now = [""]

        def check_rec(action, with_poll=True):
            def f(p, log):
                name_now[0] = "录制请求"
                chk(len(sent(log, "POST", "/api/hotkey/record", lambda b: b == {"action": action})) == 1,
                    "点键帽后没有发出 POST /api/hotkey/record {action:%s}（实际 %s）" % (action, [x for x in log if "hotkey" in x[1]]))
                if with_poll:
                    chk(len(sent(log, "GET", "/api/hotkey/record/status")) >= 1, "没有轮询 /api/hotkey/record/status")
            return f

        def check_ai_overview(p, log):
            name_now[0] = "AI 状态请求"
            chk(len(sent(log, "GET", "/api/ai/overview")) >= 1, "AI 页没有请求 /api/ai/overview")

        def check_ai_pair(p, log):
            name_now[0] = "AI 配对请求"
            posts = sent(log, "POST", "/api/ai/pair")
            chk(len(posts) == 1, "点「生成连接配置」后没有发出 POST /api/ai/pair（实际 %d 次）" % len(posts))
            if posts:
                body = json.loads(posts[0][2])
                chk(body.get("name") == "Claude Desktop" and len(body.get("scopes") or []) == 5,
                    "配对请求体不对：%s" % body)

        run("keys-recording", rec_setup({"state": "recording"}),
            lambda p: p.locator('[data-key="hotkeys.shutter_fullscreen"] .hk').click(), "keys",
            check=check_rec("shutter_fullscreen"))
        run("keys-conflict", rec_setup(conflict),
            lambda p: (p.locator('[data-key="hotkeys.shutter_window"] .hk').click(), p.wait_for_selector(".notice", timeout=4000)), "keys",
            check=check_rec("shutter_window"))
        ai_one = lambda p: p.route("**/api/ai/overview", lambda r: fulfill_json(r, FAKE_AI))
        run("ai-pair", ai_one, lambda p: (p.locator('[data-act="pair-open"]').click(), p.wait_for_selector(".sheet")), "ai",
            check=check_ai_overview)

        def ai_cfg_setup(p):
            ai_one(p)
            p.route("**/api/ai/pair", lambda r: fulfill_json(r, FAKE_PAIR))
        run("ai-config", ai_cfg_setup,
            lambda p: (p.locator('[data-act="pair-open"]').click(), p.locator('[data-act="pair-go"]').click(), p.wait_for_selector(".code", timeout=4000)), "ai",
            check=check_ai_pair)
        run("ai-empty", lambda p: p.route("**/api/ai/overview", lambda r: fulfill_json(r, dict(FAKE_AI, clients=[]))), lambda p: None, "ai")
        run("privacy-ocr", lambda p: p.route("**/api/ocr-rebuild/status", lambda r: fulfill_json(r, FAKE_OCR)), lambda p: None, "privacy", scroll_bottom=True)
        run("privacy-reset", lambda p: None,
            lambda p: (p.evaluate("document.getElementById('scroll').scrollTop = 1e6"), p.locator('[data-act="reset-all"]').click(), p.wait_for_selector(".sheet")), "privacy")
        run("general-paused", lambda p: p.route("**/api/settings", paused_route), lambda p: None, "general")
    for scheme, errors in errors_by_scheme.items():
        if errors:
            fail("状态图（%s）有 pageerror / console error：%s" % (scheme, errors[:5]))


def main():
    from playwright.sync_api import sync_playwright
    try:
        REPORT["base_url"] = BASE_URL.rstrip("/") if BASE_URL else start_backend()
        print("base_url =", REPORT["base_url"], flush=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                check_pages(browser)
                check_behavior(browser)
                check_conflict_flow(browser)
                check_regressions(browser)
                check_main_focus(browser)
                state_pages(browser)
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001
        fail("e2e 异常中止：%s" % e)
    finally:
        stop_backend()
    REPORT["ok"] = not FAILURES
    with open(os.path.join(OUT, "report.json"), "w", encoding="utf-8") as f:
        json.dump(REPORT, f, ensure_ascii=False, indent=2)
    print("\n== 结果：%s（失败 %d 项，截图 %d 张）报告 %s/report.json" % ("全绿" if REPORT["ok"] else "有失败", len(FAILURES), len(REPORT["shots"]), OUT))
    sys.exit(0 if REPORT["ok"] else 1)


if __name__ == "__main__":
    main()
