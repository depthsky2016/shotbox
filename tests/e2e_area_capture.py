#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自研框选引擎：开发实例真机端到端验收 + 「热键请求 → 覆盖层可见」时延实测。

跑法：
    .venv/bin/python tests/e2e_area_capture.py              # 模式验收 + 20 次时延
    .venv/bin/python tests/e2e_area_capture.py --runs 20 --skip-modes

安全边界（与 tests/e2e_scroll_capture.py 同一套）：
 · 隔离 HOME（/tmp/shotbox-e2e-A-home）+ 独立端口 5201 + SHOTBOX_NO_HOTKEY=1；
   预写 telemetry_enabled=false 并断言遥测关闭；绝不碰 作者 的真实库 / 配置。
 · 复制全部落到具名剪贴板（SHOTBOX_E2E_PASTEBOARD），不动系统剪贴板。
 · 模式验收阶段冻结画面用合成桌面图（SHOTBOX_CAPTURE_FIXTURE），产物不含真实屏幕。
 · 时延阶段覆盖层真上屏：SHOTBOX_CAPTURE_AUTOCANCEL_MS 让它 ≤ 0.35 s 自己收起，
   不发任何全局鼠标 / 键盘事件；冻结图只在内存里，取消后即丢弃。
 · 结束后确认正式实例 5176 /health=ok、热键助手仍在。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOME = Path("/tmp/shotbox-e2e-A-home")
PORT = 5201
PB_NAME = "fyi.jiang.shotbox.e2e.A"
DATA = HOME / "Library" / "Application Support" / "Shotbox"
SHOTS = DATA / "shots"


def log(msg):
    print("[e2e-A] %s" % msg, flush=True)


RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    log("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def http(path, method="POST", timeout=10):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path),
                                 data=b"{}" if method == "POST" else None, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def prepare_home(fresh=True):
    if fresh and HOME.exists():
        shutil.rmtree(HOME, ignore_errors=True)
    DATA.mkdir(parents=True, exist_ok=True)
    (HOME / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
    cfg = {"telemetry_enabled": False, "onboarded": True, "clipboard_enabled": False,
           "clipboard_text_enabled": False, "watch_dirs": [], "hotkeys": {}}
    (DATA / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                      encoding="utf-8")


def child_env(extra=None):
    env = dict(os.environ)
    env.update({
        "HOME": str(HOME), "SHOTBOX_WEB_PORT": str(PORT), "SHOTBOX_NO_HOTKEY": "1",
        "SHOTBOX_UNATTENDED_CAPTURE": "1", "SHOTBOX_E2E_PASTEBOARD": PB_NAME,
        "PYTHONUTF8": "1",
    })
    env.pop("__CFBundleIdentifier", None)
    env.pop("SHOTBOX_CAPTURE_FIXTURE", None)
    env.pop("SHOTBOX_CAPTURE_AUTOCANCEL_MS", None)
    env.update(extra or {})
    return env


def assert_no_telemetry():
    p = subprocess.run([sys.executable, "-c",
                        "from shotbox import telemetry, config;"
                        "print('DATA=' + str(config.DATA));"
                        "print('telemetry_enabled=' + str(telemetry._enabled()))"],
                       cwd=str(ROOT), env=child_env(), capture_output=True, text=True, timeout=60)
    out = (p.stdout or "") + (p.stderr or "")
    if "telemetry_enabled=False" not in out or str(HOME) not in out:
        raise SystemExit("隔离实例遥测没关 / DATA 不在隔离 HOME：\n" + out)
    log("遥测自检通过：" + " ".join(out.split()))


def start_app(extra_env, logname):
    logf = open(HOME / logname, "ab")
    p = subprocess.Popen([sys.executable, str(ROOT / "run.py")], cwd=str(ROOT),
                         env=child_env(extra_env), stdout=logf, stderr=subprocess.STDOUT)
    for _ in range(120):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % PORT, timeout=1) as r:
                if r.read(8) == b"ok":
                    log("开发实例就绪 pid=%d port=%d (%s)" % (p.pid, PORT, logname))
                    time.sleep(2.0)       # 等 OCR 预热 / 启动维护跑完，别和第一次截图抢
                    return p
        except Exception:
            pass
        if p.poll() is not None:
            raise SystemExit("开发实例起不来，看 %s" % (HOME / logname))
        time.sleep(0.5)
    p.terminate()
    raise SystemExit("开发实例 60s 内没起来")


def stop_app(p):
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def shots():
    return sorted(SHOTS.glob("shot_*.png")) if SHOTS.exists() else []


def wait_new_shot(before, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = [p for p in shots() if p not in before]
        if new:
            time.sleep(0.2)
            return new[-1]
        time.sleep(0.1)
    return None


def pasteboard():
    from AppKit import NSPasteboard
    return NSPasteboard.pasteboardWithName_(PB_NAME)


def pb_clear():
    pasteboard().clearContents()


def pb_types():
    return [str(t) for t in (pasteboard().types() or [])]


def pb_text():
    from AppKit import NSPasteboardTypeString
    return pasteboard().stringForType_(NSPasteboardTypeString)


def wait_pb(pred, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.15)
    return False


def png_info(p):
    from PIL import Image
    with Image.open(p) as im:
        return im.size, im.info.get("dpi"), bool(im.info.get("icc_profile"))


def frontmost():
    """当前前台 App 的名字（lsappinfo 是权威源；本进程没跑 runloop，NSWorkspace 的值可能是旧的）。"""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True,
                             timeout=3).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True,
                             text=True, timeout=3).stdout
        m = re.search(r'"([^"]+)"', out)
        return m.group(1) if m else asn
    except Exception as e:
        return "ERR %s" % e


def activate(name):
    """把前台还给用户原来的 App（不发键鼠事件）。从源码跑的开发实例启动时会自己抢成前台，
    不还回去的话「焦点交还」测的是 Python → Python，恒为真。"""
    subprocess.run(["osascript", "-e", 'tell application "%s" to activate' % name.replace('"', '')],
                   capture_output=True, timeout=5)
    time.sleep(0.8)


# ============ 阶段 1：模式验收（合成桌面图）============
def phase_modes(screen_pt, scale):
    from tests.area_capture_fixture import make_fixture
    fx = HOME / "fixture.png"
    info = make_fixture(str(fx), int(screen_pt[0]), int(screen_pt[1]), scale)
    W = info["windows"]
    p = start_app({"SHOTBOX_CAPTURE_FIXTURE": str(fx)}, "app-modes.log")
    try:
        # 1) 区域 rect=
        before = shots()
        pb_clear()
        st, js = http("/api/shutter?mode=region&rect=200,150,400,300")
        shot = wait_new_shot(before)
        ok = shot is not None
        size, dpi, icc = png_info(shot) if ok else (None, None, None)
        check("region rect → shots/", ok and size == (int(400 * scale), int(300 * scale)),
              "status=%s size=%s dpi=%s" % (st, size, dpi))
        check("region PNG dpi = 72×scale", ok and abs(dpi[0] - 72 * scale) < 0.5, str(dpi))
        check("region copied (named pasteboard has PNG)",
              wait_pb(lambda: "public.png" in pb_types(), 5), str(pb_types()))
        # 2) 截上次区域
        time.sleep(1.0)
        # 2026-10-04：上次区域改存独立小文件，不再每截一张就改写 config.json
        lr_path = DATA / "last_capture_rect.json"
        lr = json.loads(lr_path.read_text(encoding="utf-8")) if lr_path.exists() else None
        check("last_capture_rect persisted", lr == [200.0, 150.0, 400.0, 300.0], str(lr))
        before = shots()
        st, js = http("/api/shutter?mode=previous")
        shot2 = wait_new_shot(before)
        size2 = png_info(shot2)[0] if shot2 else None
        check("previous → same rect", shot2 is not None and size2 == size, "size=%s" % (size2,))
        if shot and shot2:
            from PIL import ImageChops, Image
            same = ImageChops.difference(Image.open(shot).convert("RGB"),
                                         Image.open(shot2).convert("RGB")).getbbox() is None
            check("previous pixels identical", same)
        # 3) 全屏（不出覆盖层、不起子进程）
        before = shots()
        st, js = http("/api/shutter?mode=fullscreen")
        shot3 = wait_new_shot(before)
        size3 = png_info(shot3)[0] if shot3 else None
        check("fullscreen = screen px", size3 == (int(screen_pt[0] * scale), int(screen_pt[1] * scale)),
              "size=%s" % (size3,))
        # 4) 截文字（不进 shots、不入库）
        before = shots()
        pb_clear()
        dt = W["doc_text"]
        st, js = http("/api/shutter?mode=text&rect=%d,%d,%d,%d" % tuple(int(v) for v in dt))
        got = wait_pb(lambda: bool(pb_text()), 20)
        txt = pb_text() or ""
        check("text → OCR copied", got and "截取文字" in txt.replace(" ", ""),
              "chars=%d first=%r" % (len(txt), txt.splitlines()[0] if txt else ""))
        check("text not saved to shots/", wait_new_shot(before, 1.0) is None)
        # 5) 二维码优先
        pb_clear()
        st, js = http("/api/shutter?mode=text&rect=%d,%d,%d,%d" % tuple(int(v) for v in W["qr_card"]))
        wait_pb(lambda: bool(pb_text()), 20)
        check("text → QR payload first", pb_text() == info["qr_text"], repr(pb_text()))
        # 6) 屏外 rect：不产出
        before = shots()
        st, js = http("/api/shutter?mode=region&rect=-9000,-9000,100,100")
        check("off-screen rect → nothing", wait_new_shot(before, 1.5) is None, "status=%s" % st)
        # 7) 非法 rect → 400
        st, js = http("/api/shutter?mode=region&rect=1,2,3")
        check("malformed rect → 400", st == 400, "status=%s" % st)
        # 入库核对：区域 / 上次区域 / 全屏 三张 route=shutter
        time.sleep(3.0)
        con = sqlite3.connect(str(DATA / "shotbox.db"))
        n = con.execute("select count(*) from captures where capture_route='shutter'").fetchone()[0] \
            if _has_table(con, "captures") else _count_any(con)
        con.close()
        # 区域 + 全屏入库；上次区域与区域逐像素相同，被入库管线去重（预期行为）
        check("ingested route=shutter (region + fullscreen; previous deduped)", n == 2,
              "rows=%s" % n)
        return {"region": str(shot), "previous": str(shot2), "fullscreen": str(shot3),
                "size": size, "dpi": dpi, "icc": icc}
    finally:
        stop_app(p)


def _has_table(con, name):
    return con.execute("select 1 from sqlite_master where type='table' and name=?",
                       (name,)).fetchone() is not None


def _count_any(con):
    for t in ("items", "screenshots", "captures"):
        if _has_table(con, t):
            cols = [r[1] for r in con.execute("pragma table_info(%s)" % t)]
            if "capture_route" in cols:
                return con.execute("select count(*) from %s where capture_route='shutter'" % t
                                   ).fetchone()[0]
    return -1


# ============ 阶段 2：时延（真冻结、真上屏，自动收起）============
def phase_latency(runs, extra_modes=("window", "text"), fixture=None):
    """fixture=None：真冻结（CGDisplayCreateImage），屏幕必须醒着；
    fixture=<png>：冻结图换成合成图，只量「建窗 + 首帧绘制」这段（屏幕休眠时也能跑）。"""
    env = {"SHOTBOX_CAPTURE_AUTOCANCEL_MS": "300"}
    logname = "app-latency.log"
    if fixture:
        env["SHOTBOX_CAPTURE_FIXTURE"] = str(fixture)
        logname = "app-latency-fixture.log"
    user_app = frontmost()
    p = start_app(env, logname)
    logp = HOME / logname
    focus_ok = 0
    try:
        plan = ["region"] * runs + list(extra_modes)
        for i, mode in enumerate(plan):
            if frontmost() != user_app:
                activate(user_app)
            f0 = frontmost()
            st, js = http("/api/shutter?mode=%s" % mode)
            time.sleep(0.15)           # 覆盖层在屏上（自动收起在 0.3 s）
            fm = frontmost()
            time.sleep(0.95)
            f1 = frontmost()
            if f0 == fm == f1 == user_app:
                focus_ok += 1
            else:
                log("focus changed run %d: %s → %s → %s (want %s)" % (i, f0, fm, f1, user_app))
        time.sleep(0.5)
    finally:
        stop_app(p)
    log("前台 App：%s" % user_app)
    lines = logp.read_text(encoding="utf-8", errors="replace").splitlines()
    pat = re.compile(r"area overlay visible ([\d.]+) ms \(frozen at ([\d.-]+) ms, mode=(\w+)"
                     r".*key=(\w+), active=(\w+)")
    rows = [pat.search(l) for l in lines]
    rows = [(float(m.group(1)), float(m.group(2)), m.group(3), m.group(4), m.group(5))
            for m in rows if m]
    reg = [r for r in rows if r[2] == "region"][:runs]
    vis = [r[0] for r in reg]
    frz = [r[1] for r in reg]
    res = {}
    if vis:
        q = sorted(vis)
        res = {
            "n": len(vis), "median_ms": round(statistics.median(vis), 1),
            "p90_ms": round(q[min(len(q) - 1, int(round(0.9 * (len(q) - 1))))], 1),
            "min_ms": round(q[0], 1), "max_ms": round(q[-1], 1),
            "first_ms": round(vis[0], 1),
            "median_frozen_ms": round(statistics.median(frz), 1),
            "warm_median_ms": round(statistics.median(vis[1:]), 1) if len(vis) > 1 else None,
            "all": [round(v, 1) for v in vis],
            "other_modes": [(r[2], round(r[0], 1)) for r in rows if r[2] != "region"],
            "key_window": sorted(set(r[3] for r in rows)), "app_active": sorted(set(r[4] for r in rows)),
            "focus_restored": "%d/%d" % (focus_ok, len(rows) if rows else 0),
        }
    check("latency samples collected", len(vis) == runs, "got %d" % len(vis))
    if vis:
        check("median ≤ 120 ms", res["median_ms"] <= 120, "median=%.1f p90=%.1f" %
              (res["median_ms"], res["p90_ms"]))
        check("front app unchanged before / during / after overlay", focus_ok == runs + len(extra_modes),
              "%s (%s)" % (res["focus_restored"], user_app))
        check("overlay key window every run", res["key_window"] == ["True"], str(res["key_window"]))
    fb = [l for l in lines if "could not become key" in l or "global Esc monitor installed" in l]
    check("no activation fallback / global Esc monitor", not fb, "; ".join(fb[:2]))
    errs = [l for l in lines if "Traceback" in l or "fallback to screencapture" in l]
    check("no tracebacks / fallbacks in latency log", not errs, "; ".join(errs[:3]))
    return res


def check_prod():
    try:
        with urllib.request.urlopen("http://127.0.0.1:5176/health", timeout=3) as r:
            health = r.read(8).decode()
    except Exception as e:
        health = "ERR %s" % e
    helper = subprocess.run(["pgrep", "-f", "shotbox-hotkey"], capture_output=True, text=True).stdout.split()
    check("prod 5176 /health ok", health == "ok", health)
    check("prod hotkey helper alive", bool(helper), " ".join(helper))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--skip-modes", action="store_true")
    ap.add_argument("--skip-latency", action="store_true")
    ap.add_argument("--fixture-latency", action="store_true",
                    help="时延阶段用合成冻结图（屏幕休眠时量建窗 + 首帧这段）")
    args = ap.parse_args()
    import Quartz
    b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    screen_pt = (float(b.size.width), float(b.size.height))
    mode = Quartz.CGDisplayCopyDisplayMode(Quartz.CGMainDisplayID())
    scale = float(Quartz.CGDisplayModeGetPixelWidth(mode)) / screen_pt[0]
    log("main screen %sx%s pt @%.0fx" % (screen_pt[0], screen_pt[1], scale))
    prepare_home(fresh=True)
    assert_no_telemetry()
    out = {"screen_pt": screen_pt, "scale": scale}
    try:
        if not args.skip_modes:
            out["modes"] = phase_modes(screen_pt, scale)
        if not args.skip_latency:
            fx = None
            if args.fixture_latency:
                from tests.area_capture_fixture import make_fixture
                fx = HOME / "fixture.png"
                if not fx.exists():
                    make_fixture(str(fx), int(screen_pt[0]), int(screen_pt[1]), scale)
            else:
                if Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()):
                    raise SystemExit("主屏休眠中：真冻结时延要在屏幕醒着时量（或加 --fixture-latency）")
            out["latency"] = phase_latency(args.runs, fixture=fx)
    finally:
        check_prod()
    out["results"] = RESULTS
    (HOME / "e2e_area_results.json").write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                                encoding="utf-8")
    log("结果：%s" % (HOME / "e2e_area_results.json"))
    if "latency" in out:
        log("时延：%s" % json.dumps(out["latency"], ensure_ascii=False))
    bad = [r for r in RESULTS if not r["ok"]]
    log("%d/%d passed" % (len(RESULTS) - len(bad), len(RESULTS)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
