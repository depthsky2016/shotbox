#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚动长截图真机端到端验收（可重复执行）。

跑法：
    .venv/bin/python tests/e2e_scroll_capture.py            # 全部用例
    .venv/bin/python tests/e2e_scroll_capture.py --only longtext-auto
    .venv/bin/python tests/e2e_scroll_capture.py --fresh    # 清掉隔离 HOME 重来
    .venv/bin/python tests/e2e_scroll_capture.py --out design/2026-10-14-滚动截图重做/ --shot-access-panel

它做的事：
 1. 用**隔离 HOME**（默认 /tmp/shotbox-e2e-home）+ 独立端口 + `SHOTBOX_NO_HOTKEY=1`
    起一个开发实例。隔离 HOME 里预写 `telemetry_enabled=false`，并在开跑前断言
    `telemetry._enabled()` 为 False —— 绝不碰 作者 的真实库、绝不向生产遥测发一条。
 2. 本地 http.server 提供三张测试页（tests/fixtures/scroll_pages/）。
 3. 被截对象是本仓库自带的 WKWebView 宿主窗（tests/scroll_page_host.py）：真实 WebKit
    渲染、真实滚轮处理、几何完全可控。**为什么不是 ego-browser**：滚动截图截的是屏幕
    区域，页面必须真的画在屏上；而 ego 的 Agent 任务空间按设计不占用户的可见浏览器 ——
    实测它的窗口不在当前 Space 的在屏窗口列表里，整屏取像找不到注入的定位色块
    （见 docs/metrics/2026-09-08-滚动截图重做验收.md）。所以拿它当被截对象走不通。
 4. 调 `/api/shutter?mode=scroll&rect=…&auto=…&confirm=0` 开截；手动模式由本脚本
    让宿主窗在**进程内**用 window.scrollBy 模拟人手甩动（不发任何系统事件、不碰真实鼠标键盘），再 `POST /api/scroll/finish`。
 5. 结果图跑本地 OCR（shotbox/ocr.py，同一套 RapidOCR 模型，确定性）：
    行号 1…N 全部出现、顺序正确、无重复；固定表头文字恰好出现 1 次。
 6. 每例判据（任一不满足该例 FAIL）：行号 1…N 完整各一次（逐像素签名，从最终图自上而下判，
    所以「从底往上接」的 chat-up 也按 1…200 自上而下）；fps_processed ≥ 15；edge_clean
    （结果图左右各 3 px 列 + 顶 3 行不含强调色 #4F5BD5 ± 24）；longtext-auto 的 wall ≤ 7.0 s（10-15 卡 E 放宽）；slow-render-auto 不提前 edge；
    sticky-auto 表头恰好 1 段；longtext-gap 还要在 /api/scroll/status 里抓到 status == "gap" 且之后回 capturing；
    floating-auto（10-15 卡 F）悬浮圆钮 #d6247f 在结果里 ≤ 1 份（逐像素数色段，fab_copies）。
 7. 证据落 --out（默认 design/2026-10-14-滚动截图重做/）：report.json、每例结果长图缩略
    （高 ≤ 1400 px）、三阶段界面图 s1/s2/s3（整屏 CGWindowListCreateImage 离屏取像，宿主窗与
    Shotbox 小窗口之外涂纯灰）、README.md。最后一行：`ALL PASS (N cases)` 或 `FAILED: <用例名>`。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "tests" / "fixtures" / "scroll_pages"
DEFAULT_HOME = Path("/tmp/shotbox-e2e-home")
APP_PORT = 5199
PAGE_PORT = 5198
TASK_SPACE = "shotbox 滚动截图端到端验收"
N_LINES = 200

DEFAULT_OUT = ROOT / "design" / "2026-10-14-滚动截图重做"
ACCENT_RGB = (79, 91, 213)       # 强调色 #4F5BD5：自家边框 / 覆盖层，结果图边缘不许出现
ACCENT_TOL = 24
MIN_FPS = 15.0
THUMB_MAX_H = 1400

CASES = [
    # name 用例名 / page 页面 / auto 是否自动滚 / header 期望的固定表头文字（None=该页没有）
    # cmd 手动模式下发给宿主窗的节奏指令 / pre 开截前先让宿主窗做的指令
    # wall_max 墙钟上限（shutter POST → 结果落盘，秒）/ shot_mid 滚动中途取一张界面图 / expect_gap 必须抓到 gap 再恢复
    # 10-15 卡 E 闭环节奏：十屏目标从 ≤ 4 s 放宽到 ≤ 7 s（完整优先于快）
    {"name": "longtext-auto", "page": "longtext.html", "auto": True, "header": None, "wall_max": 7.0},
    # 慢渲染页：每次滚动后 150 ms 才画到新位置（scroll-behavior:smooth + 延迟绘制），200 行齐全、不提前 edge
    {"name": "slow-render-auto", "page": "slow_render.html", "auto": True, "header": None,
     "expect_edge": True},
    {"name": "sticky-auto", "page": "sticky_header.html", "auto": True, "header": "SHOTBOXHEADER"},
    {"name": "chat-auto", "page": "chat_repeat.html", "auto": True, "header": None},
    {"name": "longtext-manual", "page": "longtext.html", "auto": False, "header": None, "cmd": "scroll"},
    {"name": "longtext-manual-updown", "page": "longtext.html", "auto": False, "header": None,
     "cmd": "scroll-updown", "shot_mid": "s2-截取中.png"},
    {"name": "chat-up", "page": "chat_repeat.html", "auto": False, "header": None,
     "pre": "scroll-to-bottom", "cmd": "scroll-up"},
    {"name": "longtext-gap", "page": "longtext.html", "auto": False, "header": None,
     "cmd": "scroll-gap", "expect_gap": True},
    # 10-15 卡 F：视口内悬浮圆钮（position:fixed，右下 1/3），结果里最多一份、行号齐全
    {"name": "floating-auto", "page": "floating_button.html", "auto": True, "header": None,
     "floating": True},
]
# 另有第 8 例 ui-shots（框选 / 权限说明板界面取证），永远排最后，见 run_ui_shots。


# ============ 小工具 ============
def log(msg):
    print("[e2e] %s" % msg, flush=True)


def http(path, method="GET", port=APP_PORT, timeout=10):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                 data=b"{}" if method == "POST" else None,
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode("utf-8", "replace")
    try:
        return json.loads(body)
    except ValueError:
        return {"raw": body}


# ============ 隔离实例 ============
def prepare_home(home: Path, fresh=False):
    if fresh and home.exists():
        shutil.rmtree(home, ignore_errors=True)
    cfgdir = home / "Library" / "Application Support" / "Shotbox"
    cfgdir.mkdir(parents=True, exist_ok=True)
    (home / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
    cfg = {
        "telemetry_enabled": False,     # 红线：测试实例一条遥测都不许发
        "onboarded": True,
        "clipboard_enabled": False,
        "clipboard_text_enabled": False,
        "scroll_autoscroll": True,
        "watch_dirs": [],
        "hotkeys": {},
    }
    (cfgdir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    return cfgdir / "config.json"


def child_env(home: Path):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["SHOTBOX_WEB_PORT"] = str(APP_PORT)
    env["SHOTBOX_NO_HOTKEY"] = "1"       # 绝不与用户正在跑的正式实例抢全局热键
    # 无人值守长截图（rect 直开 + confirm=0 跳确认窗）只对显式带这个变量的实例开放；
    # 正式 LaunchAgent / .app 永远不设它 —— 详见 web.py `_unattended_allowed`。
    env["SHOTBOX_UNATTENDED_SCROLL"] = "1"
    env["PYTHONUTF8"] = "1"
    env.pop("__CFBundleIdentifier", None)
    return env


def assert_no_telemetry(home: Path):
    """在隔离 HOME 下直接问 telemetry 模块本人：开着还是关着。"""
    p = subprocess.run(
        [sys.executable, "-c",
         "from shotbox import telemetry, config;"
         "print('DATA=' + str(config.DATA));"
         "print('telemetry_enabled=' + str(telemetry._enabled()))"],
        cwd=str(ROOT), env=child_env(home), capture_output=True, text=True, timeout=60)
    out = (p.stdout or "") + (p.stderr or "")
    ok = "telemetry_enabled=False" in out and str(home) in out
    log("遥测自检:\n" + out.strip())
    if not ok:
        raise SystemExit("隔离实例的遥测没有关闭 / DATA 没落在隔离 HOME，拒绝继续")
    return out.strip()


def start_app(home: Path):
    logf = open(home / "app.log", "ab")
    p = subprocess.Popen([sys.executable, str(ROOT / "run.py")], cwd=str(ROOT),
                         env=child_env(home), stdout=logf, stderr=subprocess.STDOUT)
    for _ in range(120):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % APP_PORT, timeout=1) as r:
                if r.read(8) == b"ok":
                    log("开发实例已就绪 pid=%d port=%d" % (p.pid, APP_PORT))
                    return p
        except Exception:
            pass
        if p.poll() is not None:
            raise SystemExit("开发实例启动失败，看 %s" % (home / "app.log"))
        time.sleep(0.5)
    raise SystemExit("开发实例 30s 内没起来")


def start_pages():
    p = subprocess.Popen([sys.executable, "-m", "http.server", str(PAGE_PORT),
                          "--directory", str(FIXTURES)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/longtext.html" % PAGE_PORT,
                                   timeout=1).read(64)
            return p
        except Exception:
            time.sleep(0.25)
    raise SystemExit("测试页服务器没起来")


# ============ 被截对象：自建 WKWebView 宿主窗 ============
def start_host(url, x=120, y=90, w=1000, h=740, timeout=30):
    """拉起宿主窗，等它把内容区的 CG 矩形报回来。返回 (进程, rect)。"""
    p = subprocess.Popen([sys.executable, str(ROOT / "tests" / "scroll_page_host.py"),
                          "--url", url, "--x", str(x), "--y", str(y),
                          "--w", str(w), "--h", str(h)],
                         cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = p.stdout.readline()
        if not line:
            if p.poll() is not None:
                raise SystemExit("宿主窗退出了：%s" % (p.stderr.read()[-1500:]))
            continue
        line = line.strip()
        if line.startswith("{"):
            rect = json.loads(line)["rect"]
            log("宿主窗就绪 pid=%d 内容区(CG pt)=%s" % (p.pid, rect))
            p.lines = queue.Queue()      # 后台线程把 stdout 行转进队列，滚动期间主线程才能边等边轮询

            def _pump(proc=p):
                for ln in proc.stdout:
                    proc.lines.put(ln)
            threading.Thread(target=_pump, daemon=True).start()
            time.sleep(1.0)          # 留一拍给首屏渲染 + 窗口动画落定
            return p, rect
    p.terminate()
    raise SystemExit("宿主窗 %ds 内没报坐标" % timeout)


def capture_rect(content_rect):
    """从内容区收进来一点：右侧躲开覆盖式滚动条，四周留 2pt 免得截到窗口圆角。"""
    x, y, w, h = content_rect
    return (round(x + 2), round(y + 2), round(w - 20), round(h - 4))


# ============ 手动模式：模拟人手滚动 ============
def send_cmd(host, cmd):
    """向宿主窗 stdin 写一条节奏指令（见 scroll_page_host.py 顶部）。不发任何系统事件。"""
    host.stdin.write(cmd + "\n")
    host.stdin.flush()


def wait_done(host, timeout=90, on_tick=None, tick=0.15):
    """等宿主窗回 {"scroll": "done"}；等待期间每 tick 秒回调一次 on_tick()（轮询 status / 取像）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            line = host.lines.get(timeout=tick)
        except queue.Empty:
            if host.poll() is not None and host.lines.empty():
                raise SystemExit("宿主窗滚动中退出了：%s" % (host.stderr.read()[-1500:]))
            if on_tick:
                on_tick()
            continue
        if '"scroll"' in line:
            msg = json.loads(line)
            if msg.get("scroll") != "done":
                raise SystemExit("宿主窗不认这条指令：%s" % line.strip())
            return
    raise SystemExit("宿主窗 %ds 内没回报滚动完成" % timeout)


def simulate_human_scroll(host, cmd="scroll", timeout=90, on_tick=None):
    send_cmd(host, cmd)
    wait_done(host, timeout=timeout, on_tick=on_tick)


# ============ 整屏离屏取像（CGWindowListCreateImage，不用 screencapture）============
GRAY = (128, 128, 128)


def _display_union():
    """所有显示器的 CG 全局 pt 并集 (x, y, w, h)。CGRectInfinite 取像的图像原点就在这里。"""
    import Quartz
    err, ids, cnt = Quartz.CGGetActiveDisplayList(16, None, None)
    rs = [Quartz.CGDisplayBounds(i) for i in ids[:cnt]]
    x0 = min(r.origin.x for r in rs)
    y0 = min(r.origin.y for r in rs)
    x1 = max(r.origin.x + r.size.width for r in rs)
    y1 = max(r.origin.y + r.size.height for r in rs)
    return (x0, y0, x1 - x0, y1 - y0)


def grab_screen():
    """整屏离屏取像 → (PIL RGB, 并集 pt 矩形)。零窗口上屏、不出声。"""
    import Quartz
    from PIL import Image
    cg = Quartz.CGWindowListCreateImage(Quartz.CGRectInfinite,
                                        Quartz.kCGWindowListOptionOnScreenOnly,
                                        Quartz.kCGNullWindowID,
                                        Quartz.kCGWindowImageDefault)
    if cg is None:
        raise RuntimeError("CGWindowListCreateImage 返回 None（没有屏幕录制权限？）")
    w, h = Quartz.CGImageGetWidth(cg), Quartz.CGImageGetHeight(cg)
    bpr = Quartz.CGImageGetBytesPerRow(cg)
    data = bytes(Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(cg)))
    im = Image.frombuffer("RGBA", (w, h), data, "raw", "BGRA", bpr, 1).convert("RGB")
    return im, _display_union()


def onscreen_windows(pids):
    """属于这些 PID 的在屏窗口 → [(x, y, w, h)]（CG 全局 pt）。"""
    import Quartz
    out = []
    infos = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly,
                                              Quartz.kCGNullWindowID) or []
    for wi in infos:
        if int(wi.get(Quartz.kCGWindowOwnerPID, -1)) in pids:
            b = wi.get(Quartz.kCGWindowBounds) or {}
            out.append((float(b.get("X", 0)), float(b.get("Y", 0)),
                        float(b.get("Width", 0)), float(b.get("Height", 0))))
    return out


def shot_masked(path, host_pid, app_pid, fallback_rect=None):
    """整屏取像后，**只保留**宿主窗 + 本 App 的非全屏小窗口（工具条 / 预览条 / 说明板），
    其余区域涂纯灰再存盘 —— 整屏图里可能有 作者 的真实窗口标题。
    全屏的框选覆盖层（面积 ≥ 屏幕一半）不保留：它下面的内容是 作者 的桌面。"""
    from PIL import Image
    im, (ux, uy, uw, uh) = grab_screen()
    scale = im.width / uw
    keep = onscreen_windows({host_pid})
    if not keep and fallback_rect:
        keep = [tuple(fallback_rect)]
    own = [r for r in onscreen_windows({app_pid}) if r[2] * r[3] < 0.5 * uw * uh]
    out = Image.new("RGB", im.size, GRAY)
    for (x, y, w, h) in keep + own:
        box = (max(0, round((x - ux) * scale)), max(0, round((y - uy) * scale)),
               min(im.width, round((x + w - ux) * scale)), min(im.height, round((y + h - uy) * scale)))
        if box[2] > box[0] and box[3] > box[1]:
            out.paste(im.crop(box), box[:2])
    out.save(path)
    return {"file": os.path.basename(str(path)), "size": list(out.size), "scale": round(scale, 3),
            "kept_host_windows": len(keep), "kept_own_windows": len(own)}


def overlay_gone(app_pid):
    """本 App 当前没有面积 ≥ 屏幕一半的在屏窗口（框选覆盖层已撤）。"""
    _, _, uw, uh = _display_union()
    return not any(r[2] * r[3] >= 0.5 * uw * uh for r in onscreen_windows({app_pid}))


# ============ 结果校验（逐像素确定性签名 + 可选 OCR 佐证）============
BAR_RGB = (201, 212, 239)      # .bar 的 #c9d4ef
HDR_RGB = (43, 47, 143)        # .hdr 的 #2b2f8f
FTR_RGB = (31, 111, 74)        # .ftr 的 #1f6f4a
FAB_RGB = (214, 36, 127)       # floating_button.html 的 .fab #d6247f
LINE_H_PX = 92                 # 每行 46 CSS px × dpr 2
HDR_H_PX = 128                 # 表头 64 CSS px × 2
FTR_H_PX = 104                 # 底栏 52 CSS px × 2


def expected_widths(n=N_LINES):
    """测试页里每一行的条宽（CSS px × 2）。i*37 % 420 在 1..200 上两两不同，
    所以「条宽序列」就是行号的指纹：少一行、多一行、错位一行，序列立刻对不上。"""
    return [(120 + (i * 37) % 420) * 2 for i in range(1, n + 1)]


def _mask(a, rgb, tol=12):
    import numpy as np
    ref = np.array(rgb, dtype=np.int16)
    return np.abs(a.astype(np.int16) - ref).max(axis=2) <= tol


def line_signature(path):
    """量长图里每条行号条的位置与宽度。纯 numpy、逐像素，无模型、无随机性。"""
    import numpy as np
    from PIL import Image
    a = np.asarray(Image.open(path).convert("RGB"))
    counts = _mask(a, BAR_RGB).sum(axis=1)
    rows = counts > 50
    runs = []
    y, H = 0, len(rows)
    while y < H:
        if rows[y]:
            y0 = y
            while y < H and rows[y]:
                y += 1
            runs.append((y0, y, int(counts[y0:y].max())))
        else:
            y += 1
    return a, runs


def band_runs(a, rgb, frac=0.6, tol=34):
    """整幅图里「≥frac 像素是该色」的**连续行段**。段数 = 这条固定 chrome 出现了几次。

    tol 要给到 34：屏幕取像走的是显示器色彩空间（本机 Display P3），
    页面里写的 #1f6f4a 截出来是 (56,109,77) —— 差 25，按 20 的容差会一行都数不到。
    """
    m = _mask(a, rgb, tol)
    hit = m.mean(axis=1) >= frac
    runs = []
    y, H = 0, len(hit)
    while y < H:
        if hit[y]:
            y0 = y
            while y < H and hit[y]:
                y += 1
            if y - y0 >= 12:
                runs.append((y0, y))
        else:
            y += 1
    return runs


def fab_copies(a, rgb=FAB_RGB, tol=34, min_px=20, min_rows=10):
    """悬浮圆钮在长图里出现几次：含 ≥ min_px 个钮色像素的行，相隔 ≤ 3 行的并成一段，
    段高 ≥ min_rows 才算一次（残缺的一截也算）。逐像素，无模型。"""
    rows = _mask(a, rgb, tol).sum(axis=1) >= min_px
    segs, y, H = [], 0, len(rows)
    while y < H:
        if rows[y]:
            y0 = last = y
            while y < H and (rows[y] or y - last <= 3):
                if rows[y]:
                    last = y
                y += 1
            if last + 1 - y0 >= min_rows:
                segs.append((y0, last + 1))
        else:
            y += 1
    return segs


def check_lines(runs, n_expected=N_LINES, width_tol=4, gap_tol=2):
    exp = expected_widths(n_expected)
    got = [r[2] for r in runs]
    starts = [r[0] for r in runs]
    spacings = [b - a for a, b in zip(starts, starts[1:])]
    bad_w = [(i + 1, got[i], exp[i]) for i in range(min(len(got), len(exp)))
             if abs(got[i] - exp[i]) > width_tol]
    bad_gap = [(i + 1, g) for i, g in enumerate(spacings) if abs(g - LINE_H_PX) > gap_tol]
    return {
        "found": len(got), "expected": n_expected,
        "width_mismatch": bad_w[:10], "width_mismatch_count": len(bad_w),
        "spacing_bad": bad_gap[:10], "spacing_bad_count": len(bad_gap),
        "first_width": got[0] if got else None, "last_width": got[-1] if got else None,
        "ok": (len(got) == n_expected and not bad_w and not bad_gap),
    }


def ocr_line_numbers(path, col_px=620, chunk=1600, overlap=160, limit_chunks=6):
    """佐证用的 OCR（尽力而为）：读长图左侧行号列的前几块，看数字是不是 1,2,3… 递增。

    注意：**不能走 shotbox/ocr.py** —— 它硬编码 PP-OCRv6 模型路径，而 venv 与
    /Applications/Shotbox.app 里都只有 v3 权重（0.9.2 的真实缺陷，见验收报告）。
    这里直接用 rapidocr 默认（v3）模型，只作旁证；主判据是上面的逐像素签名。
    """
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as e:
        return {"available": False, "reason": repr(e)}
    import tempfile
    from PIL import Image
    try:
        eng = RapidOCR()
    except Exception as e:
        return {"available": False, "reason": repr(e)}
    im = Image.open(path).convert("RGB")
    col = im.crop((0, 0, min(col_px, im.width), im.height))
    nums = []
    with tempfile.TemporaryDirectory(prefix="shotbox-e2e-ocr-") as td:
        y = 0
        i = 0
        while y < col.height and i < limit_chunks:
            y1 = min(col.height, y + chunk)
            fp = os.path.join(td, "c%02d.png" % i)
            col.crop((0, y, col.width, y1)).save(fp)
            res, _ = eng(fp)
            for item in (res or []):
                t = str(item[1])
                for m in re.finditer(r"(?<!\d)(\d{3,4})(?!\d)", t):
                    nums.append(int(m.group(1)))
            if y1 >= col.height:
                break
            y = y1 - overlap
            i += 1
    collapsed = []
    for v in nums:
        if not collapsed or collapsed[-1] != v:
            collapsed.append(v)
    return {"available": True, "numbers": collapsed[:60], "count": len(collapsed),
            "ascending": all(b > a for a, b in zip(collapsed, collapsed[1:])) if collapsed else False}


# ============ 边缘干净度 / 缩略图 ============
def edge_clean(a, tol=ACCENT_TOL):
    """结果图左右各 3 px 列与顶 3 行不含强调色 #4F5BD5 ± tol 的像素 ⇒ 首帧没带进自家界面（边框 / 覆盖层）。
    fixture 页左右都有白边，正常应全为 0。"""
    import numpy as np
    ref = np.array(ACCENT_RGB, dtype=np.int16)

    def hits(region):
        return int((np.abs(region.astype(np.int16) - ref).max(axis=2) <= tol).sum())
    left, right, top = hits(a[:, :3]), hits(a[:, -3:]), hits(a[:3, :])
    return {"clean": (left + right + top) == 0, "left": left, "right": right, "top": top}


def make_thumb(src, dst, max_h=THUMB_MAX_H):
    """结果长图缩略（高 ≤ max_h）。"""
    from PIL import Image
    im = Image.open(src).convert("RGB")
    if im.height > max_h:
        im = im.resize((max(1, round(im.width * max_h / im.height)), max_h), Image.LANCZOS)
    im.save(dst)
    return list(im.size)


# ============ 状态轮询（捕捉 gap → 恢复）============
class Poller:
    def __init__(self):
        self.stats = {}
        self.trace = []              # 引擎 status 的去重序列，如 ['capturing','gap','capturing','done']
        self.gap_seen = False
        self.recovered = False       # 见过 gap 之后又回到 capturing
        self.saved = None
        self.terminal = False        # 会话已进入 cancelled / empty / error

    def poll(self):
        try:
            st = http("/api/scroll/status", timeout=3).get("scroll") or {}
        except Exception:
            return {}
        if st.get("state") != "idle":
            self.stats = st
        s = st.get("status")
        if s and (not self.trace or self.trace[-1] != s):
            self.trace.append(s)
        if s == "gap":
            self.gap_seen = True
        elif self.gap_seen and s == "capturing":
            self.recovered = True
        if st.get("saved_path"):
            self.saved = st["saved_path"]
        if self.stats and st.get("state") in ("cancelled", "empty", "error"):
            self.terminal = True
        return st


def pick_fps(stats, wall):
    """fps_processed 优先取引擎/状态接口；没有就退到 frames_grabbed / elapsed，并标来源。"""
    if stats.get("fps_processed") is not None:
        return float(stats["fps_processed"]), "stats.fps_processed"
    fg, el = stats.get("frames_grabbed"), stats.get("elapsed")
    if fg and el and el > 0:
        return round(fg / el, 1), "stats.frames_grabbed/elapsed"
    if fg and wall > 0:
        return round(fg / wall, 1), "frames_grabbed/wall"
    return None, "unavailable"


# ============ 单个用例 ============
def run_case(case, out_dir, results_dir, app_pid, use_ocr=False, timeout=120):
    name, page, auto = case["name"], case["page"], case["auto"]
    header_text, cmd = case.get("header"), case.get("cmd")
    url = "http://127.0.0.1:%d/%s" % (PAGE_PORT, page)
    log("—— 用例 %s（%s，%s%s）——" % (name, page, "自动滚" if auto else "手动滚",
                                    ("，指令 " + cmd) if cmd else ""))
    host, content = start_host(url)
    pl = Poller()
    ui_shot = None
    wall = 0.0
    try:
        if case.get("pre"):
            send_cmd(host, case["pre"])           # 例如 chat-up：先把页面滚到底再开截
            wait_done(host, timeout=30)
            time.sleep(0.6)
        rect = capture_rect(content)
        log("截取矩形(pt): %s" % (rect,))
        t0 = time.monotonic()
        http("/api/shutter?mode=scroll&rect=%d,%d,%d,%d&auto=%d&confirm=0"
             % (rect[0], rect[1], rect[2], rect[3], 1 if auto else 0), method="POST")
        if not auto:
            time.sleep(1.2)                       # 手动模式：等引擎起好再开始「人手」
            ts = time.monotonic()
            shot_name = case.get("shot_mid")

            def tick():
                nonlocal ui_shot, shot_name
                pl.poll()
                if shot_name and time.monotonic() - ts >= 1.0:   # 滚动进行中取一张「截取中」
                    try:
                        ui_shot = shot_masked(out_dir / shot_name, host.pid, app_pid, content)
                    except Exception as e:
                        ui_shot = {"file": shot_name, "error": repr(e)}
                    shot_name = None
            send_cmd(host, cmd or "scroll")
            wait_done(host, timeout=90, on_tick=tick)
            http("/api/scroll/finish", method="POST")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pl.poll()
            if pl.saved or pl.terminal:
                break
            time.sleep(0.15)
        wall = round(time.monotonic() - t0, 2)
        if pl.saved:
            # 用例隔离：长图入库（OCR）在散场后的后台线程里继续，不等它跑完就开下一例，
            # 下一例的采样会和 OCR 抢 CPU，fps 判据量到的就不是引擎本身（10-14 第 3 次 e2e 实测）。
            # 这段等待不计入 wall。
            ing_deadline = time.monotonic() + 90
            while time.monotonic() < ing_deadline:
                try:
                    st = http("/api/scroll/status", timeout=3).get("scroll") or {}
                except Exception:
                    st = {}
                if st.get("ingest") not in ("pending",) and st.get("saved_path") == pl.saved:
                    break
                time.sleep(0.3)
    finally:
        host.terminate()
        try:
            host.wait(timeout=5)
        except Exception:
            host.kill()
    stats, saved = pl.stats, pl.saved
    if not saved or not os.path.exists(saved):
        return {"case": name, "ok": False, "error": "没拿到结果图", "stats": stats, "wall": wall,
                "status_trace": pl.trace, "ui_shot": ui_shot}
    dst = results_dir / ("%s.png" % name)
    shutil.copy2(saved, dst)
    from PIL import Image
    w, h = Image.open(dst).size
    thumb = out_dir / ("%s-thumb.png" % name)
    thumb_size = make_thumb(dst, thumb)
    log("结果图 %s  %dx%d  用时 %.2fs" % (dst, w, h, wall))
    log("引擎统计 %s" % json.dumps(stats, ensure_ascii=False))
    a, runs = line_signature(str(dst))
    seq = check_lines(runs)
    edge = edge_clean(a)
    fps, fps_src = pick_fps(stats, wall)
    res = {
        "case": name, "page": page, "auto": auto, "cmd": cmd,
        "result_png": str(dst), "thumb": thumb.name, "thumb_size": thumb_size, "size": [w, h],
        "wall": wall, "wall_engine": stats.get("elapsed"),
        "fps_processed": fps, "fps_source": fps_src,
        "edge_clean": edge["clean"], "edge_detail": edge,
        "gaps": stats.get("gaps"), "covered": stats.get("covered"),
        "direction": stats.get("direction"), "access": stats.get("access"),
        "local_changes": stats.get("local_changes"),
        "status_trace": pl.trace,
        "stats": stats, "lines": seq, "ui_shot": ui_shot,
    }
    checks = {"lines": seq["ok"], "edge_clean": edge["clean"]}
    if not auto:
        # 10-15 卡 E：自动模式是闭环节奏（每步投滚轮后先等 ≥ 120 ms、再按 50 ms 采样判稳），
        # 处理帧率被节奏本身限住，不再代表匹配吞吐；吞吐判据只对手动模式（连续采样）有意义。
        # 自动模式的帧率仍写进报告，判据换成 wall 与行号齐全。
        checks["fps_processed>=%d" % MIN_FPS] = fps is not None and fps >= MIN_FPS
    if case.get("wall_max"):
        checks["wall<=%.1f" % case["wall_max"]] = wall <= case["wall_max"]
    if header_text:
        hruns = band_runs(a, HDR_RGB)
        fruns = band_runs(a, FTR_RGB)
        res["header_runs"] = hruns
        res["footer_runs"] = fruns
        res["header_copies"] = len(hruns)
        res["footer_copies"] = len(fruns)
        # 恰好一段、贴着顶 / 贴着底、厚度接近一份 chrome（截取矩形四周内收 2pt，
        # 会各削掉 4px，所以按 ≥0.9 份算达标）
        checks["chrome_once"] = (
            len(hruns) == 1 and hruns[0][0] <= 8
            and (hruns[0][1] - hruns[0][0]) >= HDR_H_PX * 0.9
            and len(fruns) == 1 and fruns[-1][1] >= h - 8
            and (fruns[0][1] - fruns[0][0]) >= FTR_H_PX * 0.9)
    if case.get("floating"):
        segs = fab_copies(a)
        res["fab_runs"] = segs
        res["fab_copies"] = len(segs)
        res["floating_mask"] = stats.get("floating_mask")
        checks["floating_once"] = len(segs) <= 1
    if case.get("expect_edge"):
        # 不提前 edge：自动滚以 edge 收尾，且行号 1…200 齐全（lines 判据）
        res["final_status"] = stats.get("status")
        checks["ended_by_edge"] = stats.get("status") == "edge" or "edge" in (pl.trace or [])
    if case.get("expect_gap"):
        res["gap_seen"] = pl.gap_seen
        res["gap_recovered"] = pl.recovered
        checks["gap_seen_then_capturing"] = pl.gap_seen and pl.recovered
    if use_ocr:
        res["ocr"] = ocr_line_numbers(str(dst))
    res["checks"] = checks
    res["ok"] = all(checks.values())
    log("校验：行 %d/%d 条宽不符 %d 行距异常 %d  fps %s(%s) edge_clean=%s%s → %s"
        % (seq["found"], seq["expected"], seq["width_mismatch_count"], seq["spacing_bad_count"],
           fps, fps_src, edge["clean"],
           ("  固定表头 %s 段 / 固定底栏 %s 段" % (res.get("header_copies"), res.get("footer_copies")))
           if header_text else ("  悬浮钮 %s 份 掩码 %s" % (res.get("fab_copies"), res.get("floating_mask")))
           if case.get("floating") else "",
           "PASS" if res["ok"] else "FAIL(%s)" % ",".join(k for k, v in checks.items() if not v)))
    if use_ocr and res["ocr"].get("available"):
        log("OCR 旁证：前 %d 个行号 %s 递增=%s"
            % (res["ocr"]["count"], res["ocr"]["numbers"][:12], res["ocr"]["ascending"]))
    return res


# ============ 界面取证用例（退出标准 5）============
def run_ui_shots(out_dir, app_pid, shot_access):
    """s1 框选阶段：不传 rect 调 /api/shutter?mode=scroll，让覆盖层出现 → 整屏离屏取像 → 取消。
    s3 权限说明板：仅 --shot-access-panel 且辅助功能未授权时取；否则在报告里标 skipped。
    s2 截取中在 longtext-manual-updown 例的滚动途中取，见 run_case。"""
    log("—— 用例 ui-shots ——")
    host, content = start_host("http://127.0.0.1:%d/longtext.html" % PAGE_PORT)
    res = {"case": "ui-shots", "shots": {}}
    try:
        http("/api/shutter?mode=scroll", method="POST")      # 无 rect：走真实框选覆盖层
        time.sleep(0.6)
        try:
            res["shots"]["s1-框选.png"] = shot_masked(out_dir / "s1-框选.png", host.pid, app_pid, content)
        except Exception as e:
            res["shots"]["s1-框选.png"] = {"error": repr(e)}
        http("/api/scroll/cancel", method="POST")
        time.sleep(0.6)
        res["overlay_cleared_after_cancel"] = overlay_gone(app_pid)
        if not res["overlay_cleared_after_cancel"]:
            log("警告：cancel 后框选覆盖层仍在屏（进程退出时会随之消失）")

        s3 = "s3-权限说明板.png"
        if not shot_access:
            res["shots"][s3] = {"skipped": "--shot-access-panel not given"}
        else:
            acc = http("/api/permissions").get("accessibility")
            if acc is None:
                res["shots"][s3] = {"skipped": "/api/permissions has no accessibility field"}
            elif acc:
                res["shots"][s3] = {"skipped": "accessibility granted"}
            else:
                rect = capture_rect(content)
                http("/api/shutter?mode=scroll&rect=%d,%d,%d,%d&auto=1&confirm=0"
                     % (rect[0], rect[1], rect[2], rect[3]), method="POST")
                time.sleep(0.8)
                try:
                    res["shots"][s3] = shot_masked(out_dir / s3, host.pid, app_pid, content)
                except Exception as e:
                    res["shots"][s3] = {"error": repr(e)}
                http("/api/scroll/cancel", method="POST")
    finally:
        host.terminate()
        try:
            host.wait(timeout=5)
        except Exception:
            host.kill()
    s1 = res["shots"].get("s1-框选.png", {})
    res["ok"] = bool(s1.get("file")) and not s1.get("error") and (out_dir / "s1-框选.png").exists()
    log("ui-shots：%s → %s" % (json.dumps(res["shots"], ensure_ascii=False),
                              "PASS" if res["ok"] else "FAIL"))
    return res


# ============ README ============
def write_readme(out_dir, report):
    rows = []
    for r in report["cases"]:
        if r["case"] == "ui-shots":
            continue
        rows.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["case"], "PASS" if r.get("ok") else "**FAIL**", r.get("wall"), r.get("fps_processed"),
            r.get("edge_clean"), r.get("gaps"), r.get("direction"), r.get("thumb", "—")))
    shots = {}
    for r in report["cases"]:
        if r["case"] == "ui-shots":
            shots.update(r.get("shots", {}))
        if r.get("ui_shot"):
            shots[r["ui_shot"].get("file", "?")] = r["ui_shot"]
    desc = {"s1-框选.png": "框选阶段：`mode=scroll` 不带 rect，覆盖层 + 提示出现后 600 ms 整屏取像",
            "s2-截取中.png": "截取中阶段：`longtext-manual-updown` 滚动开始约 1 s 后取像（工具条 + 实时预览条）",
            "s3-权限说明板.png": "权限说明板：仅 `--shot-access-panel` 且辅助功能未授权时开截 800 ms 后取像"}
    lines = ["# 滚动截图重做 · e2e 证据（%s）" % report["when"], "",
             "由 `tests/e2e_scroll_capture.py` 一次调用生成。结论：**%s**。" % report["summary"], "",
             "## 每例结果", "",
             "| 用例 | 结果 | wall(s) | fps_processed | edge_clean | gaps | direction | 结果长图缩略 |",
             "|---|---|---|---|---|---|---|---|"] + rows + ["",
             "- 缩略图为结果长图等比缩小到高 ≤ %d px（全尺寸在隔离 HOME 的 results/ 下，不入库）。" % THUMB_MAX_H,
             "- `report.json` 含每例完整字段：wall / wall_engine / fps_processed(+来源) / edge_clean(+左右顶命中数) /"
             " gaps / covered / direction / access / local_changes / status_trace / 行号校验明细。", "",
             "## 三阶段界面截图", "",
             "取像一律 `CGWindowListCreateImage`（整屏离屏，不用 screencapture）。**宿主窗与 Shotbox 自家小窗口之外的区域"
             "已涂纯灰**（整屏图可能含真实窗口标题）；全屏的框选覆盖层本身属于「宿主窗之外」，所以 s1 里只看得到宿主窗区域，"
             "覆盖层的压暗效果与提示胶囊落在灰区之外。", ""]
    for fn in ("s1-框选.png", "s2-截取中.png", "s3-权限说明板.png"):
        v = shots.get(fn)
        if v is None:
            lines.append("- `%s`：本次未跑（%s）" % (fn, desc[fn]))
        elif v.get("skipped"):
            lines.append("- `%s`：skipped: %s（%s）" % (fn, v["skipped"], desc[fn]))
        elif v.get("error"):
            lines.append("- `%s`：取像失败 %s" % (fn, v["error"]))
        else:
            lines.append("- `%s`：%s" % (fn, desc[fn]))
    (out_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ============ 入口 ============
def main():
    ap = argparse.ArgumentParser(description="滚动长截图真机端到端验收（会在屏上拉起宿主窗，由主会话统一安排运行）")
    ap.add_argument("--home", default=str(DEFAULT_HOME))
    ap.add_argument("--out", default=str(DEFAULT_OUT),
                    help="证据输出目录：report.json、每例缩略、s1/s2/s3 界面图、README（默认 %(default)s）")
    ap.add_argument("--fresh", action="store_true", help="先清空隔离 HOME")
    ap.add_argument("--only", default=None,
                    help="只跑某个用例名（%s）" % ", ".join([c["name"] for c in CASES] + ["ui-shots"]))
    ap.add_argument("--keep-app", action="store_true", help="跑完不关开发实例")
    ap.add_argument("--shot-access-panel", action="store_true",
                    help="辅助功能未授权时，ui-shots 里再取一张权限说明板 s3（已授权则标 skipped）")
    ap.add_argument("--ocr", action="store_true", help="结果图再跑一遍 OCR 行号旁证（默认关，主判据是逐像素签名）")
    args = ap.parse_args()

    names = [c["name"] for c in CASES] + ["ui-shots"]
    only = set(x.strip() for x in args.only.split(",") if x.strip()) if args.only else None
    if only and not only <= set(names):
        raise SystemExit("--only 只能是（逗号分隔）：%s" % ", ".join(names))

    home = Path(args.home)
    prepare_home(home, fresh=args.fresh)      # --fresh 会整个删掉 home，必须先删再建 results
    results_dir = home / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    tele = assert_no_telemetry(home)

    pages = start_pages()
    app = start_app(home)
    results = []
    try:
        for case in CASES:
            if only and case["name"] not in only:
                continue
            try:
                results.append(run_case(case, out_dir, results_dir, app.pid, use_ocr=args.ocr))
            except Exception as e:
                log("用例 %s 异常：%r" % (case["name"], e))
                results.append({"case": case["name"], "ok": False, "error": repr(e)})
            try:
                http("/api/scroll/cancel", method="POST")
            except Exception:
                pass
        if not only or "ui-shots" in only:      # ui-shots 永远排最后
            try:
                results.append(run_ui_shots(out_dir, app.pid, args.shot_access_panel))
            except Exception as e:
                log("用例 ui-shots 异常：%r" % (e,))
                results.append({"case": "ui-shots", "ok": False, "error": repr(e)})
            try:
                http("/api/scroll/cancel", method="POST")
            except Exception:
                pass
    finally:
        if not args.keep_app:
            app.terminate()
            try:
                app.wait(timeout=10)
            except Exception:
                app.kill()
        pages.terminate()

    failed = [r["case"] for r in results if not r.get("ok")]
    all_pass = bool(results) and not failed
    summary = ("ALL PASS (%d cases)" % len(results)) if all_pass \
        else ("FAILED: %s" % ", ".join(failed or ["（没有跑任何用例）"]))
    report = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "home": str(home), "out": str(out_dir),
              "telemetry_selfcheck": tele, "summary": summary, "cases": results}
    suffix = "" if not args.only else "-only-%s" % args.only.replace(",", "+")
    rp = out_dir / ("report%s.json" % suffix)
    rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copy2(rp, results_dir / rp.name)
    if not args.only:
        write_readme(out_dir, report)
    for r in results:
        print("  %-24s %-5s wall=%-6s fps=%-6s edge_clean=%-5s gaps=%-4s direction=%s"
              % (r["case"], "PASS" if r.get("ok") else "FAIL", r.get("wall"), r.get("fps_processed"),
                 r.get("edge_clean"), r.get("gaps"), r.get("direction")), flush=True)
    log("报告 → %s" % rp)
    print(summary, flush=True)             # 最后一行：ALL PASS (N cases) / FAILED: …
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
