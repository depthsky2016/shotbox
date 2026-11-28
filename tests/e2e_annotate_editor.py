#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标注编辑器真机验收（可重复执行）。

跑法：
    .venv/bin/python tests/e2e_annotate_editor.py            # 全部用例 + 出界面图
    .venv/bin/python tests/e2e_annotate_editor.py --fresh    # 清掉隔离 HOME 重来

它做的事：
 1. 隔离 HOME（/tmp/shotbox-e2e-C-home）+ 独立端口 5203 + `SHOTBOX_NO_HOTKEY=1`；预写
    `telemetry_enabled=false` 并在开跑前断言遥测关闭、DATA 落在隔离 HOME —— 绝不碰 作者 的
    真实库 / 配置 / 生产遥测。
 2. 生成三张合成示例图（不含任何真实目录名或个人内容）：2x 示例界面、1960×30000 超长图、1x 小图。
 3. 拉起 tests/annotate_editor_host.py：同一进程里跑 Flask + 真实 editor.py 窗口（WKWebView），
    用进程内事件逐项验证工具、快捷键、中文输入法组字、深浅色、背景、裁剪、导出、超长图。
    不发全局 CGEvent，复制走私有剪贴板。
 4. 界面图只截自家窗口，归档到 design/2026-10-04-截图体验对标CleanShotX/C-标注/。
 5. 结束后确认正式实例 /health 仍为 ok、热键助手仍在。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOME = Path("/tmp/shotbox-e2e-C-home")
APP_PORT = 5203
DESIGN = ROOT / "design" / "2026-10-04-截图体验对标CleanShotX" / "C-标注"


def log(msg):
    print("[e2e-C] %s" % msg, flush=True)


def prepare_home(home: Path, fresh=False):
    if fresh and home.exists():
        shutil.rmtree(home, ignore_errors=True)
    cfgdir = home / "Library" / "Application Support" / "Shotbox"
    cfgdir.mkdir(parents=True, exist_ok=True)
    (home / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
    cfg = {"telemetry_enabled": False, "onboarded": True, "clipboard_enabled": False,
           "clipboard_text_enabled": False, "watch_dirs": [], "hotkeys": {}}
    (cfgdir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfgdir


def child_env(home: Path):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["SHOTBOX_WEB_PORT"] = str(APP_PORT)
    env["SHOTBOX_NO_HOTKEY"] = "1"
    env["PYTHONUTF8"] = "1"
    env.pop("__CFBundleIdentifier", None)
    return env


def assert_no_telemetry(home: Path):
    p = subprocess.run([sys.executable, "-c",
                        "from shotbox import telemetry, config;"
                        "print('DATA=' + str(config.DATA));"
                        "print('telemetry_enabled=' + str(telemetry._enabled()))"],
                       cwd=str(ROOT), env=child_env(home), capture_output=True, text=True, timeout=60)
    out = (p.stdout or "") + (p.stderr or "")
    log("遥测自检:\n" + out.strip())
    if "telemetry_enabled=False" not in out or str(home) not in out:
        raise SystemExit("隔离实例的遥测没有关闭 / DATA 没落在隔离 HOME，拒绝继续")


# ———————————— 合成示例图 ————————————
def _font(size, bold=False):
    from PIL import ImageFont
    import glob
    cands = glob.glob("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/PingFang.ttc")
    for p in cands:
        for idx in range(0, 12):
            try:
                f = ImageFont.truetype(p, size, index=idx)
            except Exception:
                break
            fam, style = f.getname()
            if fam == "PingFang SC" and style == ("Semibold" if bold else "Regular"):
                return f
    for p in ("/System/Library/Fonts/Hiragino Sans GB.ttc", "/System/Library/Fonts/STHeiti Medium.ttc"):
        try:
            return ImageFont.truetype(p, size, index=1 if bold else 0)
        except Exception:
            continue
    return ImageFont.load_default()


def make_demo(path: Path):
    """2x 合成「项目看板」界面截图（1600×1000 px = 800×500 pt，144 DPI）+ 各工具落点（图像像素）。"""
    from PIL import Image, ImageDraw
    W, H = 1600, 1000
    im = Image.new("RGB", (W, H), "#F4F5F8")
    d = ImageDraw.Draw(im)
    f = {k: _font(*v) for k, v in {"t": (30, True), "h": (44, True), "b": (26, False), "bb": (26, True),
                                   "s": (22, False), "n": (56, True)}.items()}
    # 标题栏
    d.rectangle([0, 0, W, 88], fill="#FFFFFF")
    d.line([0, 88, W, 88], fill="#E4E6EB", width=2)
    for i, c in enumerate(["#FF5F57", "#FEBC2E", "#28C840"]):
        d.ellipse([32 + i * 40, 32, 56 + i * 40, 56], fill=c)
    d.text((W // 2, 44), "项目看板", font=f["t"], fill="#1D1D1F", anchor="mm")
    # 侧栏
    d.rectangle([0, 90, 300, H], fill="#ECEEF2")
    for i, name in enumerate(["概览", "任务", "日程", "文档", "成员", "设置"]):
        y = 140 + i * 72
        if i == 0:
            d.rounded_rectangle([20, y - 26, 280, y + 26], 14, fill="#DCE3F5")
        d.ellipse([46, y - 12, 70, y + 12], fill=["#5B7CF6", "#34C759", "#FF9500", "#AF52DE", "#FF2D55", "#8E8E93"][i])
        d.text((92, y), name, font=f["b"], fill="#1D1D1F", anchor="lm")
    # 头像 + 联系方式（给模糊 / 像素化用）
    d.ellipse([1356, 118, 1436, 198], fill="#F2B8A0")
    d.ellipse([1380, 132, 1412, 164], fill="#8A5A44")
    d.rounded_rectangle([1364, 166, 1428, 198], 20, fill="#8A5A44")
    d.text((1300, 140), "林小满", font=f["bb"], fill="#1D1D1F", anchor="rm")
    d.text((1300, 176), "产品经理", font=f["s"], fill="#6E6E73", anchor="rm")
    d.text((350, 140), "本周进度", font=f["h"], fill="#1D1D1F", anchor="lm")
    contact = "邮箱 demo@example.com   电话 138 0000 0000"
    d.text((350, 196), contact, font=f["s"], fill="#6E6E73", anchor="lm")
    c_x0 = 350 + d.textlength("邮箱 ", font=f["s"])
    c_x1 = 350 + d.textlength(contact, font=f["s"])
    # 统计卡片
    cards = [("已完成", "128", "#34C759"), ("进行中", "36", "#0A84FF"), ("待处理", "12", "#FF9500")]
    for i, (lab, num, col) in enumerate(cards):
        x = 350 + i * 405
        d.rounded_rectangle([x, 250, x + 380, 420], 22, fill="#FFFFFF", outline="#E4E6EB", width=2)
        d.rounded_rectangle([x + 28, 282, x + 40, 388], 6, fill=col)
        d.text((x + 64, 300), lab, font=f["b"], fill="#6E6E73", anchor="lm")
        d.text((x + 64, 362), num, font=f["n"], fill="#1D1D1F", anchor="lm")
    # 柱状图
    d.rounded_rectangle([350, 450, 1030, 950], 22, fill="#FFFFFF", outline="#E4E6EB", width=2)
    d.text((382, 492), "每日完成数", font=f["bb"], fill="#1D1D1F", anchor="lm")
    vals = [42, 58, 51, 77, 96, 64, 70]
    for i, v in enumerate(vals):
        x = 400 + i * 88
        top = 900 - v * 3.6
        d.rounded_rectangle([x, top, x + 46, 900], 10, fill="#5B7CF6" if i != 4 else "#3456E8")
        d.text((x + 23, 924), "一二三四五六日"[i], font=f["s"], fill="#8E8E93", anchor="mm")
    # 日程列表
    d.rounded_rectangle([1060, 450, 1560, 950], 22, fill="#FFFFFF", outline="#E4E6EB", width=2)
    d.text((1092, 492), "接下来", font=f["bb"], fill="#1D1D1F", anchor="lm")
    rows = [("设计评审", "周三 14:00"), ("接口联调", "周四 10:30"), ("版本发布", "周五 18:00"), ("周会复盘", "周五 19:30")]
    for i, (a, b) in enumerate(rows):
        y = 572 + i * 92
        d.ellipse([1092, y - 9, 1110, y + 9], fill=["#FF9500", "#0A84FF", "#34C759", "#AF52DE"][i])
        d.text((1130, y), a, font=f["b"], fill="#1D1D1F", anchor="lm")
        d.text((1530, y), b, font=f["s"], fill="#8E8E93", anchor="rm")
        if i < 3:
            d.line([1092, y + 46, 1530, y + 46], fill="#EEF0F3", width=2)
    im.save(path, dpi=(144, 144))
    layout = {
        "blur": [[c_x0 - 8, 178], [c_x1 + 8, 214]],
        "pixel": [[1344, 106], [1448, 210]],
        "rect": [[744, 240], [1146, 430]],
        "arrow": [[968, 590], [1004, 440]],
        "ellipse": [[724, 522], [826, 930]],
        "line": [[1128, 598], [1240, 598]],
        "marker": [[1126, 664], [1258, 664]],
        "pen": [[1258, 752], [1272, 768], [1300, 736]],
        "nums": [[744, 240], [724, 522], [1062, 450]],
        "spot": [[336, 232], [1576, 964]],
        "text": [432, 556],
    }
    return {"path": str(path), "w": W, "h": H, "layout": layout}


def make_long(path: Path):
    from PIL import Image, ImageDraw
    W, H = 1960, 30000
    im = Image.new("RGB", (W, H), "#FFFFFF")
    d = ImageDraw.Draw(im)
    f = _font(40, True)
    fs = _font(30)
    for i in range(H // 120):
        y = i * 120
        if i % 2:
            d.rectangle([0, y, W, y + 120], fill="#F5F6F8")
        d.text((80, y + 60), "第 %d 行" % (i + 1), font=f, fill="#1D1D1F", anchor="lm")
        d.text((420, y + 60), "长截图示例 · 用于测试超长图的打开、滚动与导出", font=fs, fill="#6E6E73", anchor="lm")
    im.save(path, dpi=(144, 144), optimize=False)
    return {"path": str(path), "w": W, "h": H}


def make_small(path: Path):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (400, 300), "#FFFFFF")
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([30, 30, 370, 270], 18, fill="#EEF3FF", outline="#C9D6FF", width=2)
    d.text((200, 150), "示例 1x", font=_font(36, True), fill="#3456E8", anchor="mm")
    im.save(path)  # 无 pHYs → 1x
    return {"path": str(path), "w": 400, "h": 300}


def jiang_instance_ok():
    try:
        with urllib.request.urlopen("http://127.0.0.1:5176/health", timeout=2) as r:
            health = r.read(8).decode("utf-8", "replace")
    except Exception as e:
        health = "unreachable: %s" % e
    hk = subprocess.run(["pgrep", "-f", "shotbox-hotkey"], capture_output=True, text=True).stdout.split()
    return health, hk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--home", default=str(DEFAULT_HOME))
    ap.add_argument("--no-archive", action="store_true", help="界面图只留在隔离 HOME，不拷到 design/")
    ap.add_argument("--no-wake", action="store_true", help="不临时点亮显示器（显示器休眠时界面图会是空白）")
    args = ap.parse_args()
    home = Path(args.home)
    health0, hk0 = jiang_instance_ok()
    log("开跑前正式实例 /health=%s 热键助手=%s" % (health0, hk0))
    cfgdir = prepare_home(home, fresh=args.fresh)
    assert_no_telemetry(home)
    shots = cfgdir / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    fix = {"demo": make_demo(shots / "e2e_demo_2x.png"), "long": make_long(shots / "e2e_long_1960x30000.png"),
           "small": make_small(shots / "e2e_small_1x.png")}
    for k in fix:
        fix[k].pop("layout", None) if k != "demo" else None
    fix_path = home / "fixtures.json"
    fix_path.write_text(json.dumps(fix, ensure_ascii=False), encoding="utf-8")
    out = home / "out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    logf = home / "host.log"
    t0 = time.time()
    # 显示器休眠时 WindowServer 不合成窗口（截图全白、rAF 不触发）：跑测期间临时声明用户活动点亮屏幕，
    # 结束即撤销（只是电源断言，不改任何系统设置；锁屏状态下点亮的是锁屏界面）。
    wake = None if args.no_wake else subprocess.Popen(["caffeinate", "-d", "-u", "-t", "900"])
    time.sleep(2.0)
    try:
        with open(logf, "w") as lf:
            rc = subprocess.run([sys.executable, str(ROOT / "tests" / "annotate_editor_host.py"), str(out), str(fix_path)],
                                cwd=str(ROOT), env=child_env(home), stdout=lf, stderr=subprocess.STDOUT, timeout=600).returncode
    finally:
        if wake is not None:
            wake.terminate()
    log("宿主退出 rc=%s，用时 %.1fs，日志 %s" % (rc, time.time() - t0, logf))
    res_path = out / "host_results.json"
    if not res_path.exists():
        print(logf.read_text(encoding="utf-8", errors="replace")[-4000:])
        raise SystemExit("TERMINAL FAILED：宿主没有产出结果")
    res = json.loads(res_path.read_text(encoding="utf-8"))
    fails = [r for r in res["results"] if not r["ok"]]
    for r in res["results"]:
        extra = {k: v for k, v in r.items() if k not in ("check", "ok")}
        log("%s  %s  %s" % ("PASS" if r["ok"] else "FAIL", r["check"], json.dumps(extra, ensure_ascii=False, default=str)[:200] if extra else ""))
    log("合计 %d 项，失败 %d 项" % (len(res["results"]), len(fails)))
    if not args.no_archive:
        DESIGN.mkdir(parents=True, exist_ok=True)
        for p in sorted(out.glob("C-*.png")):
            shutil.copy2(p, DESIGN / p.name)
        log("界面图已归档 %s" % DESIGN)
    health1, hk1 = jiang_instance_ok()
    log("收尾正式实例 /health=%s 热键助手=%s" % (health1, hk1))
    if health0 == "ok" and health1 != "ok":
        log("警告：正式实例 /health 变了")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
