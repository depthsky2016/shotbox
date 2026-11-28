#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主窗口（图库）+ 剪贴板窗口前端端到端验收（0.11.0；Playwright，手动跑，不进 unittest discover）。

跑法（系统 python3，装有 playwright；浏览器用 /Applications/Chromium.app 的无头模式，可用环境变量 SHOTBOX_E2E_CHROMIUM 改）：
    python3 tests/e2e_main_ui.py [out_dir]

隔离边界（与 tests/e2e_settings_ui.py 同一写法）：
- 三个互相独立的后端，各用 ./.venv/bin/python 起子进程：HOME=/tmp/shotbox-e2e-main-{empty,rich,m7}、端口 5205 / 5206 / 5207、
  SHOTBOX_NO_HOTKEY=1，只起 Flask（web.run_web），不起菜单栏 App；绝不碰真实 ~/Library/Application Support/Shotbox；结束时只杀自己起的 PID。
- 不拉起真 App、不用系统截屏命令、不注入任何真实键鼠事件；键盘是 Playwright 往无头页面派发的合成事件。
- 会改系统剪贴板的接口（/api/copy-image、/api/copy-text）在页面层 route 拦截并回假响应，只断言「请求确实发出」。

检查项：
- 8 个状态（空库 / 有图网格 / 搜索无结果 / 详情 / 多选 / 回收站空 / 剪贴板窗口 / 右键菜单）x 浅深：
  令牌样式表已加载；深色 body 亮度 < 0.1、浅色 > 0.9；正文对比度 >= 4.5:1（次级文字 >= 3:1）；无横向溢出；
  pageerror / console error 为 0；可见文案不含禁用词（降权 / 来源路 / 评级 / OCR 全文 / ** / 『 / 框选即复制快门）；不出现真实路径。
- 状态内容：空库有 ⇧⌘2 键帽与「收进桌面旧截图」（点了发 POST /api/rescan）；无结果有「清除搜索」「去不常用找」；
  详情只有一个删除、有翻页按钮与位置计数、无「来源路」「评级」；回收站空时没有操作条；多选复制文字发 ids 并提示 N 张。
- 键盘 9 条路径各断言焦点与请求：开窗搜索框已聚焦 / ⌘F 聚焦 / ↓ 进网格 / 方向键移动 / 回车开详情 / 空格预览 /
  详情 ←→ 翻 / ⌘C 发复制请求 / Esc 逐层退；另有「菜单再点打开不丢搜索词」（__sbOpen）。
- 主窗口焦点刷新（评审 M7，沿用 e2e_settings_ui.py 的断言）：隔离库预置 260 张，滚到深处后触发 focus。
截图：8 状态 x 浅深 16 张 + 键盘选中环 2 张，存到 out_dir（默认 /tmp/shotbox-e2e-main-home/out）。
报告：out_dir/report.json（字段 failed = 失败项数）；有任何失败项退出码为 1。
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
HOME_BASE = "/tmp/shotbox-e2e-main"
PORTS = {"empty": 5205, "rich": 5206, "m7": 5207}
SCHEMES = ["light", "dark"]
VIEWPORT = {"width": 1200, "height": 780}
REAL_HOME = os.path.expanduser("~")
SEED_N = 260   # M7：隔离库里预置的示例截图数（要超过一页 200 条）
CHROMIUM = os.environ.get("SHOTBOX_E2E_CHROMIUM", "/Applications/Chromium.app/Contents/MacOS/Chromium")
BANNED = ["降权", "来源路", "评级", "OCR 全文", "**", "『", "框选即复制快门"]
OUT = (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else HOME_BASE + "-home/out")
os.makedirs(OUT, exist_ok=True)

FAILURES = []
REPORT = {"states": {}, "keyboard": {}, "behavior": {}, "shots": [], "failures": FAILURES}


def fail(msg):
    FAILURES.append(msg)
    print("  FAIL", msg, flush=True)


# ---------------------------------------------------------------- 后端
PROCS = {}


def home_of(name):
    return "%s-%s" % (HOME_BASE, name)


def _env(name):
    env = dict(os.environ, HOME=home_of(name), PYTHONUTF8="1")
    env.pop("__CFBundleIdentifier", None)
    return env


SEED_FILLER_PY = r"""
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

# 有图网格：14 张示例截图（PIL 合成的色块界面，带真缩略图文件；不含真实目录名 / 邮箱 / 联系人）
SEED_RICH_PY = r"""
import json, os, sys
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageDraw
from shotbox import config, db
db.init()
shots = os.path.join(str(config.DATA), "e2e-shots")
os.makedirs(shots, exist_ok=True)
PAL = [("#5A52D9", "#E8E6FA"), ("#23874F", "#E3F4EA"), ("#C93A31", "#FCECEA"), ("#2F6EE8", "#E5EEFF"), ("#9A5B00", "#FBF0DC"),
       ("#6D66EA", "#EEEDFC"), ("#3DB37A", "#E6F6EE")]
SIZES = [(1440, 900), (800, 360), (1100, 1500), (1280, 800), (900, 900), (1000, 640), (1200, 1100), (700, 420),
         (1440, 1000), (1000, 560), (1200, 1700), (1300, 760), (800, 800), (1440, 820)]
ITEMS = [  # 标题, App, 分钟前, 低价值?, OCR, 分类, 合集, 实体
    ("终端报错：找不到模块 chart-kit", "终端", 5, 0, "Error: Cannot find module 'chart-kit'\n  at Function.resolve (node:internal/modules)", "技术", [], []),
    ("验证码 482916", "信息", 22, 0, "你的验证码是 482916，10 分钟内有效。", "生活", ["otp"], [("otp", "482916")]),
    ("订单确认 ¥667.00", "Safari", 51, 0, "订单已确认\n订单号 20261012-0386\n无线键盘 K2  ¥ 399.00\nUSB-C 扩展坞  ¥ 268.00\n合计  ¥ 667.00", "生活", ["receipt"], [("money", "¥667.00")]),
    ("首页改版设计稿", "Figma", 80, 0, "Home v3\nHero / Features / Pricing", "设计", [], []),
    ("咖啡店位置与营业时间", "地图", 110, 0, "周一至周日 08:00 - 20:00", "生活", [], []),
    ("路由配置片段", "终端", 140, 0, "app.get('/health', (req, res) => res.send('ok'))", "技术", [], []),
    ("为什么好的工具会让你忘记它的存在", "Safari", 170, 0, "好的工具不抢戏。它安静地待在那里，需要时恰好出现。", "技术", ["link"], [("url", "https://example.com/post")]),
    ("产品群讨论记录", "信息", 200, 1, "好的，收到。", "生活", [], []),
    ("下周日程安排", "日历", 230, 0, "周三 15:00 产品评审", "生活", [], []),
    ("电子发票 ¥228.00", "邮件", 260, 0, "电子发票\n合计 ¥ 228.00", "生活", ["receipt"], [("money", "¥228.00")]),
    ("长页面：发布说明合集", "Safari", 60 * 24 * 21, 0, "Release notes", "技术", [], []),
    ("本周截图数统计", "Safari", 60 * 24 * 22, 0, "本周 42 张", "技术", [], []),
    ("待办：周报与会议室", "备忘录", 60 * 24 * 23, 0, "周报\n预订会议室", "生活", [], []),
    ("会议纪要：产品评审", "邮件", 60 * 24 * 24, 0, "结论：本周五前定稿", "生活", [], []),
]
now = datetime.now(timezone.utc)
ASSET_OF = [1, 2, 3, 5, 7, 9, 4, 6, 8, 10, 11, 12, 13, 14]   # 与效果图 mock/assets 里的示例截图一一对应（有就用，没有就合成色块）
ASSETS = os.environ.get("SHOTBOX_E2E_ASSETS", "")
# 列表按 id 倒序排「最新」：先插最旧的，最新的 id 最大
for i, (title, app, mins, low, ocr, cat, colls, ents) in reversed(list(enumerate(ITEMS, start=1))):
    w, h = SIZES[i - 1]
    fg, bg = PAL[i % len(PAL)]
    src = os.path.join(ASSETS, "%d.png" % ASSET_OF[i - 1]) if ASSETS else ""
    if src and os.path.exists(src):
        im = Image.open(src).convert("RGB")
        w, h = im.size
    else:
        im = Image.new("RGB", (w, h), bg)
        d = ImageDraw.Draw(im)
        d.rectangle([0, 0, w, 56], fill=fg)
        for k in range(6):
            y = 90 + k * 70
            if y + 40 > h:
                break
            d.rectangle([40, y, int(w * (0.35 + 0.1 * ((k + i) % 5))), y + 26], fill=fg)
            d.rectangle([40, y + 36, int(w * (0.6 + 0.05 * ((k * i) % 5))), y + 44], fill="#C9C9D3")
    p = os.path.join(shots, "e2e-%d.png" % i)
    im.save(p)
    th = im.copy()
    th.thumbnail((480, 1440))
    tp = os.path.join(shots, "e2e-%d.jpg" % i)
    th.convert("RGB").save(tp, quality=82)
    ts = (now - timedelta(minutes=mins)).isoformat()
    rid = db.insert({"content_hash": "e2e-rich-%d" % i, "captured_at": ts, "ingested_at": ts, "path": p, "thumb_path": tp,
                     "fmt": "png", "width": w, "height": h, "ocr_text": ocr, "ocr_conf": 0.9, "app_bundle": "com.example.e2e",
                     "app_name": app, "window_title": "示例窗口", "url": "", "title": title,
                     "tags": json.dumps(["示例", cat], ensure_ascii=False), "category": cat, "engine": "e2e",
                     "value_grade": "low" if low else "normal", "junk_signals": json.dumps(["重复图"] if low else [], ensure_ascii=False),
                     "junk_score": 5 if low else 0, "state": "saved", "capture_route": "file",
                     "collections": json.dumps(colls), "context_source": "cgwindow",
                     "url_host": "example.com" if "Safari" in app else "", "dominant_color": "blue"})
    if ents:
        db.insert_entities(rid, [{"etype": t, "value": v, "raw": v} for t, v in ents])
"""


def run_seed(name, code, *args):
    env = _env(name)
    assets = os.path.join(ROOT, "design", "2026-10-14-0.11.0-主窗口打磨", "mock", "assets")
    if os.path.isdir(assets):
        env["SHOTBOX_E2E_ASSETS"] = assets
    subprocess.run([os.path.join(ROOT, ".venv", "bin", "python"), "-c", code] + [str(a) for a in args],
                   cwd=ROOT, env=env, check=True, timeout=120, stdout=subprocess.DEVNULL)


def start_backend(name, seed=None):
    home = home_of(name)
    cfg_dir = os.path.join(home, "Library", "Application Support", "Shotbox")
    os.makedirs(cfg_dir, exist_ok=True)
    for d in ("Desktop", os.path.join("Pictures", "截图")):
        os.makedirs(os.path.join(home, d), exist_ok=True)
    with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"telemetry_enabled": False, "onboarded": True,
                   "watch_dirs": [os.path.join(home, "Desktop"), os.path.join(home, "Pictures", "截图")]}, f, ensure_ascii=False)
    for n in ("shotbox.db", "shotbox.db-wal", "shotbox.db-shm"):   # 隔离库每次重建，预置数据才可重复（只删隔离 HOME 里的文件）
        try:
            os.remove(os.path.join(cfg_dir, n))
        except FileNotFoundError:
            pass
    if seed:
        seed()
    log = open(os.path.join(OUT, "backend-%s.log" % name), "w", encoding="utf-8")
    env = _env(name)
    env["SHOTBOX_WEB_PORT"] = str(PORTS[name])
    env["SHOTBOX_NO_HOTKEY"] = "1"
    PROCS[name] = subprocess.Popen(
        [os.path.join(ROOT, ".venv", "bin", "python"), "-c", "from shotbox import web; web.run_web(port=%d)" % PORTS[name]],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % PORTS[name]
    deadline = time.time() + 30
    while time.time() < deadline:
        if PROCS[name].poll() is not None:
            raise RuntimeError("后端 %s 提前退出，见 %s/backend-%s.log" % (name, OUT, name))
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if r.status == 200:
                    return base
        except Exception:
            time.sleep(0.4)
    raise RuntimeError("等 /health 超时（30 秒）")


def stop_backend(name):
    p = PROCS.pop(name, None)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()


# ---------------------------------------------------------------- 页面内检查脚本
CHECK_JS = r"""
(sel) => {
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
  R.tokensLoaded = getComputedStyle(document.documentElement).getPropertyValue('--card-line').trim() !== '';
  R.overflow = [document.documentElement.scrollWidth, document.documentElement.clientWidth];
  R.bgLum = lum(parse(getComputedStyle(document.body).backgroundColor));
  R.contrastFail = [];
  R.contrastMin = { primary: 99, secondary: 99 };
  for (const [list, min, k] of [[sel.primary, 4.5, 'primary'], [sel.secondary, 3, 'secondary']]) {
    for (const s of list) for (const el of document.querySelectorAll(s)) {
      if (!vis(el) || !(el.textContent || '').trim()) continue;
      const c = ratio(el);
      R.contrastMin[k] = Math.min(R.contrastMin[k], c);
      if (c < min) R.contrastFail.push(s + ' ' + c.toFixed(2) + ' ' + el.textContent.trim().slice(0, 24));
    }
  }
  const skip = 'script, style, #dimg';
  const strs = [];
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = n.parentNode ? w.nextNode() : null) {
    const t = n.nodeValue.trim();
    if (!t) continue;
    const p = n.parentElement;
    if (!p || p.closest(skip) || !vis(p)) continue;
    strs.push(t);
  }
  for (const el of document.querySelectorAll('[aria-label],[title],[placeholder]')) {
    if (!vis(el)) continue;
    for (const a of ['aria-label', 'title', 'placeholder']) { const v = el.getAttribute(a); if (v) strs.push(v); }
  }
  R.strings = strs;
  R.text = document.body.innerText;
  return R;
}
"""

MAIN_SEL = {"primary": [".nav:not(.on)", ".card .t", ".daysep", ".empty .lbl", ".empty .sub", ".count", ".kv", "#dtitle", "button:not(.icon):not(:disabled)",
                        ".cmenu button", ".search input"],
            "secondary": [".card .sub", ".nav .n", ".sec", ".dpos", ".empty .foot", ".ocr"]}
CLIP_SEL = {"primary": [".it .ttl", ".it .body", ".top h1", ".col h2", "button"], "secondary": [".it .meta", ".hint"]}

FAKE_CLIP = {"clips": [
    {"id": 1, "content": "https://example.com/pricing", "preview": "https://example.com/pricing", "app_name": "Safari", "created_at": "2026-10-14 09:30:00", "pinned": 0,
     "ent_actions": [{"actions": [{"kind": "open_url", "value": "u", "label": "打开链接"}]}]},
    {"id": 2, "content": "下周三下午三点评审会，会议室 B 座 302", "preview": "下周三下午三点评审会，会议室 B 座 302", "app_name": "备忘录", "created_at": "2026-10-14 09:05:00", "pinned": 1, "ent_actions": []},
    {"id": 3, "content": "npm install chart-kit --save", "preview": "npm install chart-kit --save", "app_name": "终端", "created_at": "2026-10-13 22:12:00", "pinned": 0, "ent_actions": []},
], "snippets": [
    {"id": 1, "title": "会议邀请", "body": "你好，邀请你参加 {date} 的产品评审，时间待定，会前我会发议程。", "folder": "邮件", "keyword": "", "pinned": 1, "used_count": 12, "hk_label": "⌃⌘1", "ent_actions": []},
    {"id": 2, "title": "报错排查模板", "body": "现象：\n复现步骤：\n期望：\n环境：", "folder": "工作", "keyword": "", "pinned": 0, "used_count": 5, "hk_label": "", "ent_actions": []},
]}


def fulfill_json(route, obj):
    route.fulfill(status=200, content_type="application/json", body=json.dumps(obj, ensure_ascii=False))


def new_page(browser, scheme, bucket, base):
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=2, color_scheme=scheme, locale="zh-CN")
    page = ctx.new_page()
    page.on("pageerror", lambda e: bucket.append("pageerror: %s" % e))
    page.on("console", lambda m: bucket.append("console error: %s" % m.text) if m.type == "error" else None)
    # 会改系统剪贴板的接口不真打：回假响应，只断言请求发出
    page.route("**/api/copy-image", lambda r: fulfill_json(r, {"ok": True}))
    page.route("**/api/copy-text", lambda r: fulfill_json(r, {"ok": True, "n": 3}))
    return ctx, page


def collect_requests(page):
    log = []
    page.on("request", lambda r: log.append((r.method, urlsplit(r.url).path + (("?" + urlsplit(r.url).query) if urlsplit(r.url).query else ""), r.post_data)))
    return log


def sent(log, method, path, pred=None):
    out = []
    for m, pth, body in log:
        if m != method or pth.split("?")[0] != path:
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


def shot(page, name):
    page.screenshot(path=os.path.join(OUT, name))
    REPORT["shots"].append(name)
    text = page.evaluate("document.body.innerText")
    if REAL_HOME in text or "/Users/" in text:
        fail("截图 %s 出现真实路径" % name)


def check_state(page, key, scheme, sel):
    """单个状态的通用检查：令牌、明暗、对比度、溢出、文案禁用词。"""
    R = page.evaluate(CHECK_JS, sel)
    rec = {"bgLum": round(R["bgLum"], 4), "contrastMin": {k: round(v, 2) for k, v in R["contrastMin"].items()}}
    REPORT["states"]["%s-%s" % (key, scheme)] = rec
    if not R["tokensLoaded"]:
        fail("%s/%s：令牌样式表没加载（--card-line 为空）" % (key, scheme))
    if scheme == "dark" and R["bgLum"] >= 0.1:
        fail("%s/dark：body 亮度 %.3f，应 < 0.1" % (key, R["bgLum"]))
    if scheme == "light" and R["bgLum"] <= 0.9:
        fail("%s/light：body 亮度 %.3f，应 > 0.9" % (key, R["bgLum"]))
    if R["contrastFail"]:
        fail("%s/%s：对比度不足：%s" % (key, scheme, R["contrastFail"][:6]))
    if R["overflow"][0] > R["overflow"][1] + 1:
        fail("%s/%s：横向溢出 %s" % (key, scheme, R["overflow"]))
    for s in R["strings"]:
        for w in BANNED:
            if w in s:
                fail("%s/%s：文案含禁用词「%s」：%s" % (key, scheme, w, s[:40]))
    return R


# ---------------------------------------------------------------- 状态图
def states_empty(browser, base):
    for scheme in SCHEMES:
        errors = []
        ctx, page = new_page(browser, scheme, errors, base)
        log = collect_requests(page)
        try:
            page.goto(base + "/")
            page.wait_for_selector(".empty .lbl", timeout=10000)
            page.wait_for_timeout(400)
            R = check_state(page, "01-empty", scheme, MAIN_SEL)
            if "还没有截图" not in R["text"]:
                fail("空库(%s)：缺「还没有截图」" % scheme)
            if page.locator(".empty .key").count() != 3:
                fail("空库(%s)：⇧⌘2 键帽应有 3 个，实际 %d" % (scheme, page.locator(".empty .key").count()))
            if page.evaluate("document.activeElement && document.activeElement.id") != "q":
                fail("空库(%s)：开窗光标应在搜索框" % scheme)
            if page.locator(".nav", has_text="自动归类").count() or page.locator(".sec", has_text="分类").count():
                fail("空库(%s)：侧栏不该有空的分类 / 自动归类节" % scheme)
            shot(page, "01_empty_zh_%s.png" % scheme)
            if scheme == "light":
                page.locator("#eRescan").click()
                page.wait_for_timeout(500)
                if not sent(log, "POST", "/api/rescan"):
                    fail("空库：点「收进桌面旧截图」没有发 POST /api/rescan")
        except Exception as e:  # noqa: BLE001
            fail("空库(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        clean = [e for e in errors if "Failed to load resource" not in e]
        if clean:
            fail("空库(%s)有 pageerror / console error：%s" % (scheme, clean[:3]))


def open_rich(browser, scheme, base, errors):
    ctx, page = new_page(browser, scheme, errors, base)
    log = collect_requests(page)
    page.goto(base + "/")
    page.wait_for_selector("#grid .card", timeout=10000)
    page.wait_for_function("[...document.images].every(i=>i.complete)", timeout=10000)
    page.wait_for_timeout(300)
    return ctx, page, log


def states_rich(browser, base):
    for scheme in SCHEMES:
        errors = []
        # 02 有图网格
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            R = check_state(page, "02-grid", scheme, MAIN_SEL)
            if not page.evaluate("!!document.querySelector('.sec') && [...document.querySelectorAll('.sec')].some(e=>e.textContent==='自动归类')"):
                fail("网格(%s)：侧栏应有「自动归类」" % scheme)
            if page.evaluate("[...document.querySelectorAll('.sec')].some(e=>e.textContent==='智能合集'||e.textContent==='实体')"):
                fail("网格(%s)：「智能合集」「实体」应已合并" % scheme)
            if page.evaluate("[...document.querySelectorAll('.nav')].filter(e=>e.textContent.includes('验证码')||e.textContent.includes('链接')).length") != 2:
                fail("网格(%s)：验证码、链接各自只该列一次" % scheme)
            if not page.locator(".nav", has_text="不常用").count():
                fail("网格(%s)：侧栏应有「不常用」" % scheme)
            if page.locator(".brand").count():
                fail("网格(%s)：页内不该再有品牌行" % scheme)
            if "连接 AI" not in R["text"] or page.evaluate("document.getElementById('btnAI').classList.contains('pri')"):
                fail("网格(%s)：「连接 AI」应是次级按钮" % scheme)
            if page.evaluate("document.activeElement && document.activeElement.id") != "q":
                fail("网格(%s)：开窗光标应在搜索框" % scheme)
            shot(page, "02_grid_zh_%s.png" % scheme)
            # 09 键盘选中环
            page.keyboard.press("ArrowDown")
            page.wait_for_selector(".card.kf", timeout=3000)
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(200)
            shot(page, "09_kbd_zh_%s.png" % scheme)
        except Exception as e:  # noqa: BLE001
            fail("网格(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 03 搜索无结果
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            page.fill("#q", "发票 2019")
            page.wait_for_selector(".empty .lbl", timeout=5000)
            page.wait_for_timeout(300)
            R = check_state(page, "03-noresult", scheme, MAIN_SEL)
            if "没有找到「发票 2019」" not in R["text"] or not page.locator("#eClear").count() or not page.locator("#eLow").count():
                fail("无结果(%s)：缺「没有找到…」或下一步按钮" % scheme)
            if "还没有截图" in R["text"]:
                fail("无结果(%s)：不该显示空库文案" % scheme)
            shot(page, "03_noresult_zh_%s.png" % scheme)
            if scheme == "light":
                page.locator("#eClear").click()
                page.wait_for_selector("#grid .card", timeout=5000)
                if page.input_value("#q") != "":
                    fail("无结果：点「清除搜索」后搜索框应清空")
                page.fill("#q", "发票 2019")
                page.wait_for_selector("#eLow", timeout=5000)
                page.locator("#eLow").click()
                page.wait_for_function("document.querySelector('.nav.on') && document.querySelector('.nav.on').textContent.startsWith('不常用')", timeout=5000)
        except Exception as e:  # noqa: BLE001
            fail("无结果(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 04 详情
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            page.locator("#grid .card").nth(2).click()
            page.wait_for_selector("#detail.show", timeout=5000)
            page.wait_for_function("document.getElementById('dimg').complete && document.getElementById('dimg').naturalWidth>0", timeout=5000)
            page.evaluate("toast('已复制图片');clearTimeout(document.getElementById('toast')._t)")
            page.wait_for_timeout(350)
            R = check_state(page, "04-detail", scheme, MAIN_SEL)
            dels = page.evaluate("[...document.querySelectorAll('#detail button')].filter(b=>b.textContent.trim()==='删除').length")
            if dels != 1:
                fail("详情(%s)：删除入口应只有 1 个，实际 %d" % (scheme, dels))
            if "来源路" in R["text"] or "评级" in R["text"]:
                fail("详情(%s)：不该再出现「来源路」「评级」" % scheme)
            if "图里的文字" not in R["text"]:
                fail("详情(%s)：缺「图里的文字」" % scheme)
            if not re.search(r"\b3 / \d+", R["text"]):
                fail("详情(%s)：缺位置计数（3 / N）：%s" % (scheme, page.inner_text("#dpos")))
            at = page.evaluate("[...document.querySelectorAll('#dside .kv')].find(p=>p.textContent.startsWith('时间')).textContent")
            if re.search(r":\d\d:\d\d", at):
                fail("详情(%s)：时间应到分钟，实际「%s」" % (scheme, at))
            shot(page, "04_detail_zh_%s.png" % scheme)
        except Exception as e:  # noqa: BLE001
            fail("详情(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 05 多选
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            page.locator("#btnSelect").click()
            for i in (0, 2, 4):
                page.locator("#grid .card").nth(i).click()
            page.wait_for_selector("#selbar.show", timeout=3000)
            R = check_state(page, "05-multi", scheme, MAIN_SEL)
            if page.locator("#grid .card.sel").count() != 3:
                fail("多选(%s)：应选中 3 张" % scheme)
            shot(page, "05_multi_zh_%s.png" % scheme)
            if scheme == "light":
                page.locator("#selCopy").click()
                page.wait_for_timeout(500)
                posts = sent(log, "POST", "/api/copy-text", lambda d: d and len(d.get("ids") or []) == 3)
                if not posts:
                    fail("多选：复制文字应发 POST /api/copy-text 带 3 个 ids")
                else:
                    sel_ids = page.evaluate("[...S.sel]")
                    if json.loads(posts[0][2])["ids"] != sel_ids:
                        fail("多选：ids 应按所选顺序 %s，实际 %s" % (sel_ids, posts[0][2]))
                if "已复制 3 张图里的文字" not in page.inner_text("#toast"):
                    fail("多选：反馈应是「已复制 3 张图里的文字」，实际「%s」" % page.inner_text("#toast"))
        except Exception as e:  # noqa: BLE001
            fail("多选(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 06 回收站空
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            page.locator(".nav", has_text="回收站").click()
            page.wait_for_selector(".empty .lbl", timeout=5000)
            page.wait_for_timeout(300)
            R = check_state(page, "06-recycle", scheme, MAIN_SEL)
            if "回收站是空的" not in R["text"]:
                fail("回收站(%s)：缺「回收站是空的」" % scheme)
            if page.evaluate("(document.getElementById('viewbar')||{style:{display:'none'}}).style.display") != "none":
                fail("回收站(%s)：空的时候不该显示恢复 / 清空操作条" % scheme)
            shot(page, "06_recycle_zh_%s.png" % scheme)
        except Exception as e:  # noqa: BLE001
            fail("回收站(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 10 右键菜单
        ctx, page, log = open_rich(browser, scheme, base, errors)
        try:
            box = page.locator("#grid .card").nth(4).bounding_box()
            page.evaluate("openCmenu(%d,%d,%d)" % (page.evaluate("S.items[4].id"), box["x"] + 60, box["y"] + 60))
            page.wait_for_selector(".cmenu.show", timeout=3000)
            check_state(page, "10-cmenu", scheme, MAIN_SEL)
            shot(page, "10_cmenu_zh_%s.png" % scheme)
        except Exception as e:  # noqa: BLE001
            fail("右键菜单(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        # 08 剪贴板窗口
        ctx, page = new_page(browser, scheme, errors, base)
        try:
            page.route("**/api/qp/data*", lambda r: fulfill_json(r, FAKE_CLIP))
            page.goto(base + "/clipboard")
            page.wait_for_selector(".it", timeout=10000)
            page.evaluate("document.getElementById('hint') && (document.getElementById('hint').style.display='none')")
            page.hover("#clips .it:nth-child(1)")
            page.wait_for_timeout(300)
            R = check_state(page, "08-clipboard", scheme, CLIP_SEL)
            if not page.evaluate("[...document.styleSheets].some(s=>(s.href||'').endsWith('/settings/tokens.css'))"):
                fail("剪贴板(%s)：没引用 tokens.css" % scheme)
            shot(page, "08_clipboard_zh_%s.png" % scheme)
        except Exception as e:  # noqa: BLE001
            fail("剪贴板(%s)检查异常中止：%s" % (scheme, str(e)[:300]))
        finally:
            ctx.close()
        clean = [e for e in errors if "Failed to load resource" not in e]
        if clean:
            fail("状态图（%s）有 pageerror / console error：%s" % (scheme, clean[:5]))


# ---------------------------------------------------------------- 键盘 9 条路径
def check_keyboard(browser, base):
    errors = []
    ctx, page, log = open_rich(browser, "light", base, errors)
    K = REPORT["keyboard"]

    def chk(ok, msg, key=None):
        if key:
            K[key] = bool(ok)
        if not ok:
            fail("键盘：" + msg)

    def active():
        return page.evaluate("document.activeElement && document.activeElement.id || document.activeElement.tagName")

    def kf_id():
        return page.evaluate("(document.querySelector('.card.kf')||{dataset:{}}).dataset.id || null")

    def rect(cid):
        return page.evaluate("(()=>{const r=document.querySelector('.card[data-id=\"%s\"]').getBoundingClientRect();return {l:r.left,t:r.top}})()" % cid)

    try:
        ids = page.evaluate("S.items.map(i=>i.id)")
        # 1 开窗搜索框已聚焦
        chk(active() == "q", "开窗后焦点应在搜索框，实际 %s" % active(), "1-open-focus")
        # 2 ⌘F 聚焦
        page.locator("#count").click()
        chk(active() != "q", "点空白处后焦点应离开搜索框（测试前提）")
        page.keyboard.press("Meta+f")
        chk(active() == "q", "⌘F 应聚焦搜索框，实际 %s" % active(), "2-cmd-f")
        # 3 ↓ 进网格
        page.keyboard.press("ArrowDown")
        first = kf_id()
        chk(active() != "q" and first == str(ids[0]) and page.locator(".card.kf").count() == 1,
            "搜索框里 ↓ 应进网格并选中第一张(%s)，实际 kf=%s 焦点=%s" % (ids[0], first, active()), "3-down-into-grid")
        # 4 方向键按列移动
        r0 = rect(first)
        page.keyboard.press("ArrowDown")
        down = kf_id()
        r1 = rect(down) if down else {"l": 0, "t": 0}
        chk(down and down != first and abs(r1["l"] - r0["l"]) < 8 and r1["t"] > r0["t"], "↓ 应移到同列下一张（%s -> %s）" % (first, down))
        page.keyboard.press("ArrowUp")
        chk(kf_id() == first, "↑ 应回到上一张，实际 %s" % kf_id())
        page.keyboard.press("ArrowRight")
        right = kf_id()
        r2 = rect(right) if right else {"l": 0, "t": 0}
        chk(right and right != first and r2["l"] > r0["l"] + 8, "→ 应移到右边一列（%s -> %s）" % (first, right))
        page.keyboard.press("ArrowLeft")
        chk(kf_id() == first, "← 应回到左边一列，实际 %s" % kf_id())
        K["4-arrows"] = not any("↓ 应" in f or "↑ 应" in f or "→ 应" in f or "← 应" in f for f in FAILURES)
        # 5 回车开详情
        n_item = len(sent(log, "GET", "/api/item/%s" % first)) if False else len([1 for m, p, b in log if m == "GET" and p.startswith("/api/item/%s" % first)])
        page.keyboard.press("Enter")
        page.wait_for_selector("#detail.show", timeout=4000)
        got = len([1 for m, p, b in log if m == "GET" and p.startswith("/api/item/%s" % first)])
        chk(got == n_item + 1, "回车应请求 /api/item/%s（请求数 %d -> %d）" % (first, n_item, got), "5-enter-detail")
        # 6 空格预览：详情开着空格收起，再按空格重新打开
        page.keyboard.press("Space")
        page.wait_for_function("!document.getElementById('detail').classList.contains('show')", timeout=3000)
        page.keyboard.press("Space")
        page.wait_for_selector("#detail.show", timeout=4000)
        chk(True, "", "6-space-preview")
        # 7 详情 ← → 翻
        page.wait_for_function("document.getElementById('dpos').textContent.indexOf('1 / ')===0", timeout=4000)
        page.keyboard.press("ArrowRight")
        page.wait_for_function("document.getElementById('dpos').textContent.indexOf('2 / ')===0", timeout=4000)
        second = str(ids[1])
        chk(any(m == "GET" and p.startswith("/api/item/%s" % second) for m, p, b in log), "详情 → 应请求下一张 /api/item/%s" % second)
        chk(page.evaluate("S.detailId") == ids[1], "详情 → 后 detailId 应是 %s" % ids[1])
        page.keyboard.press("ArrowLeft")
        page.wait_for_function("document.getElementById('dpos').textContent.indexOf('1 / ')===0", timeout=4000)
        chk(page.evaluate("S.detailId") == ids[0], "详情 ← 后 detailId 应回到 %s" % ids[0])
        page.keyboard.press("ArrowLeft")   # 第一张再往前：不动
        page.wait_for_timeout(300)
        chk(page.evaluate("S.detailId") == ids[0] and page.evaluate("document.getElementById('dprev').disabled"), "第一张时「上一张」应禁用且不动")
        K["7-detail-arrows"] = True
        # 8 ⌘C 发复制请求（详情里）
        before = len(sent(log, "POST", "/api/copy-image"))
        page.keyboard.press("Meta+c")
        page.wait_for_timeout(700)
        posts = sent(log, "POST", "/api/copy-image")[before:]
        chk(len(posts) == 1 and json.loads(posts[0][2]).get("id") == ids[0],
            "详情里 ⌘C 应恰好发 1 次 POST /api/copy-image {id:%s}，实际 %s" % (ids[0], [p[2] for p in posts]), "8-cmd-c")
        chk("已复制图片" in page.inner_text("#toast"), "⌘C 后应提示「已复制图片」")
        # 9 Esc 逐层退：右键菜单 -> 详情 -> 选中 -> 搜索词
        page.keyboard.press("Escape")
        page.wait_for_function("!document.getElementById('detail').classList.contains('show')", timeout=3000)
        chk(kf_id() == str(ids[0]), "Esc 关详情后键盘选中环应还在 %s，实际 %s" % (ids[0], kf_id()))
        page.keyboard.press("Meta+c")   # 网格里选中环 + ⌘C 也要发请求
        page.wait_for_timeout(700)
        chk(len(sent(log, "POST", "/api/copy-image")) == before + 2, "网格里 ⌘C 应再发一次复制请求")
        box = page.locator('.card[data-id="%s"]' % ids[0]).bounding_box()
        page.evaluate("openCmenu(%d,%d,%d)" % (ids[0], box["x"] + 40, box["y"] + 40))
        page.wait_for_selector(".cmenu.show", timeout=3000)
        page.keyboard.press("Escape")
        chk(not page.evaluate("document.getElementById('cmenu').classList.contains('show')") and kf_id() == str(ids[0]), "第 1 次 Esc 应先关右键菜单、选中环保留")
        page.keyboard.press("Enter")
        page.wait_for_selector("#detail.show", timeout=4000)
        page.keyboard.press("Escape")
        page.wait_for_function("!document.getElementById('detail').classList.contains('show')", timeout=3000)
        chk(kf_id() == str(ids[0]), "第 2 次 Esc 应关详情、选中环保留")
        page.keyboard.press("Escape")
        chk(kf_id() is None and page.locator(".card.kf").count() == 0, "第 3 次 Esc 应清掉选中")
        page.locator("#q").focus()
        page.keyboard.type("订单")
        page.wait_for_function("S.q==='订单' && document.getElementById('count').textContent.length>0", timeout=4000)
        page.wait_for_timeout(500)
        n_items = len(sent(log, "GET", "/api/items"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(600)
        chk(page.input_value("#q") == "" and page.evaluate("S.q") == "" and len(sent(log, "GET", "/api/items")) > n_items,
            "第 4 次 Esc 应清掉搜索词并重取列表", "9-esc-layers")
        # 额外：菜单再点「打开」（__sbOpen）不丢搜索词、不重取列表
        page.locator("#q").focus()
        page.keyboard.type("发票")
        page.wait_for_function("S.q==='发票'", timeout=4000)
        page.wait_for_timeout(500)
        page.locator("#count").click()
        n_items = len(sent(log, "GET", "/api/items"))
        page.evaluate("window.__sbOpen()")
        page.wait_for_timeout(500)
        chk(active() == "q" and page.input_value("#q") == "发票" and len(sent(log, "GET", "/api/items")) == n_items,
            "__sbOpen 应把光标放回搜索框、保留搜索词、不重取列表", "10-reopen-keeps-state")
    except Exception as e:  # noqa: BLE001
        fail("键盘检查异常中止：%s" % str(e)[:400])
    finally:
        ctx.close()
    clean = [e for e in errors if "Failed to load resource" not in e]
    if clean:
        fail("键盘页有 pageerror / console error：%s" % clean[:3])


# ---------------------------------------------------------------- M7（沿用 e2e_settings_ui.py 的断言）
def check_main_focus(browser, base):
    errors = []
    ctx, page = new_page(browser, "light", errors, base)
    try:
        log = collect_requests(page)
        page.goto(base + "/")
        page.wait_for_selector("#grid .card", timeout=10000)
        for _ in range(12):
            page.evaluate("document.getElementById('grid').scrollTop = 1e7")
            page.wait_for_timeout(250)
            if page.evaluate("document.querySelectorAll('#grid .card').length") >= SEED_N:
                break
        loaded = page.evaluate("document.querySelectorAll('#grid .card').length")
        if loaded < SEED_N:
            fail("M7：主窗口没有把预置的 %d 张加载完（%d）" % (SEED_N, loaded))
            return
        page.evaluate("document.getElementById('grid').scrollTop = 4000")
        page.wait_for_timeout(300)
        top0 = page.evaluate("document.getElementById('grid').scrollTop")
        page.evaluate("document.querySelector('#grid .card').__mark = 1")
        page.wait_for_timeout(2100)
        n_stats0 = len(sent(log, "GET", "/api/stats"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(1200)
        page.evaluate("document.querySelector('#grid .card').__mark = 1")
        page.wait_for_timeout(2100)
        n_items1 = len(sent(log, "GET", "/api/items"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(1200)
        n_items2 = len(sent(log, "GET", "/api/items"))
        n_stats2 = len(sent(log, "GET", "/api/stats"))
        marked = page.evaluate("!!document.querySelector('#grid .card').__mark")
        top1 = page.evaluate("document.getElementById('grid').scrollTop")
        REPORT["behavior"]["focus-unchanged"] = {"items_requests_added": n_items2 - n_items1, "same_dom": marked, "scrollTop": [top0, top1]}
        if n_items2 != n_items1:
            fail("M7：资料库没变化，焦点刷新不该重新请求列表（多了 %d 次 /api/items）" % (n_items2 - n_items1))
        if n_stats2 <= n_stats0:
            fail("M7：焦点刷新应照常刷新侧栏统计（/api/stats）")
        if not marked:
            fail("M7：资料库没变化，焦点刷新不该重绘卡片")
        if abs(top1 - top0) > 2:
            fail("M7：资料库没变化，焦点刷新后滚动位置变了：%s -> %s" % (top0, top1))
        run_seed("m7", SEED_FILLER_PY, SEED_N + 1, 1)
        page.wait_for_timeout(2100)
        before_items = len(sent(log, "GET", "/api/items"))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(1500)
        after = sent(log, "GET", "/api/items")[before_items:]
        count_text = page.evaluate("document.getElementById('count').textContent")
        cards = page.evaluate("document.querySelectorAll('#grid .card').length")
        marked2 = page.evaluate("!!document.querySelector('#grid .card').__mark")
        top2 = page.evaluate("document.getElementById('grid').scrollTop")
        first = page.evaluate("(document.querySelector('#grid .card .t') || {}).textContent || ''")
        REPORT["behavior"]["focus-changed"] = {"items_requests_added": len(after), "count": count_text, "cards": cards,
                                                "re_rendered": not marked2, "scrollTop": [top0, top2], "first_card": first}
        if not after:
            fail("M7：资料库新增了一张，焦点刷新应重取列表")
        if cards != SEED_N or str(SEED_N + 1) not in count_text or str(SEED_N + 1) not in first:
            fail("M7：焦点刷新后应按已加载的 %d 条取回且最新一张(%d)排在最前，实际卡片 %d、首张「%s」、计数「%s」"
                 % (SEED_N, SEED_N + 1, cards, first, count_text))
        if marked2:
            fail("M7：资料库变了，列表应该重绘（新增的那张要出现）")
        if abs(top2 - top0) > 60:
            fail("M7：资料库变了，焦点刷新后滚动位置应保留：%s -> %s" % (top0, top2))
    except Exception as e:  # noqa: BLE001
        fail("M7 主窗口焦点刷新检查异常中止：%s" % str(e)[:300])
    finally:
        ctx.close()
    clean = [e for e in errors if "Failed to load resource" not in e]
    if clean:
        fail("M7 主窗口页有 pageerror / console error：%s" % clean[:3])


def main():
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROMIUM, headless=True, args=["--hide-scrollbars"])
            try:
                base = start_backend("empty")
                print("empty =", base, flush=True)
                states_empty(browser, base)
                stop_backend("empty")

                base = start_backend("rich", lambda: run_seed("rich", SEED_RICH_PY))
                print("rich =", base, flush=True)
                states_rich(browser, base)
                check_keyboard(browser, base)
                stop_backend("rich")

                base = start_backend("m7", lambda: run_seed("m7", SEED_FILLER_PY, 1, SEED_N))
                print("m7 =", base, flush=True)
                check_main_focus(browser, base)
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001
        fail("e2e 异常中止：%s" % e)
    finally:
        for n in list(PROCS):
            stop_backend(n)
    REPORT["failed"] = len(FAILURES)
    REPORT["ok"] = not FAILURES
    with open(os.path.join(OUT, "report.json"), "w", encoding="utf-8") as f:
        json.dump(REPORT, f, ensure_ascii=False, indent=2)
    print("\n== 结果：%s（失败 %d 项，截图 %d 张）报告 %s/report.json" % ("全绿" if REPORT["ok"] else "有失败", len(FAILURES), len(REPORT["shots"]), OUT))
    sys.exit(0 if REPORT["ok"] else 1)


if __name__ == "__main__":
    main()
