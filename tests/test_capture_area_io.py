# -*- coding: utf-8 -*-
"""自研框选引擎（无需屏幕）：PNG 写出尺寸 / DPI / 色彩空间回读、纯色判定、放大镜取色、
新热键与配置键归一化、/api/shutter 新 mode 白名单与 rect 闸门、截后共用流程与引擎路由。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import Quartz  # noqa: E402
from PIL import Image  # noqa: E402

from shotbox import capture_area as ca, capture_shutter as cs, config  # noqa: E402


def _solid_cgimage(w, h, rgba=(10, 132, 255, 255), cs_name=None):
    cs_ = Quartz.CGColorSpaceCreateWithName(cs_name or Quartz.kCGColorSpaceSRGB)
    ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, 0, cs_, Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(ctx, *(c / 255.0 for c in rgba))
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
    return ctx, Quartz.CGBitmapContextCreateImage(ctx)


class TestPngOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-area-png-")

    def tearDown(self):
        self.tmp.cleanup()

    def test_retina_png_dpi_size_and_icc(self):
        _ctx, img = _solid_cgimage(600, 400, cs_name=Quartz.kCGColorSpaceDisplayP3)
        p = os.path.join(self.tmp.name, "a.png")
        ca.write_png(img, p, 2.0)
        with Image.open(p) as im:
            self.assertEqual(im.size, (600, 400))
            dpi = im.info.get("dpi")
            self.assertIsNotNone(dpi)
            self.assertAlmostEqual(dpi[0], 144, delta=0.5)
            self.assertAlmostEqual(dpi[1], 144, delta=0.5)
            self.assertTrue(im.info.get("icc_profile"), "色彩空间（ICC）必须保留")
        self.assertFalse(os.path.exists(p + ".part"), "临时文件必须原子改名掉")

    def test_non_retina_dpi_72(self):
        _ctx, img = _solid_cgimage(50, 40)
        p = os.path.join(self.tmp.name, "b.png")
        ca.write_png(img, p, 1.0)
        with Image.open(p) as im:
            self.assertAlmostEqual(im.info["dpi"][0], 72, delta=0.5)

    def test_dpi_for_scale(self):
        self.assertEqual(ca.dpi_for_scale(2), 144.0)
        self.assertEqual(ca.dpi_for_scale(1.5), 108.0)

    def test_crop_from_frozen_screen(self):
        _ctx, img = _solid_cgimage(3600, 2250)
        scr = ca.FrozenScreen(1, (0, 0, 1800, 1125), img)
        self.assertAlmostEqual(scr.sx, 2.0)
        out, px = ca.crop(scr, (100, 100, 300.25, 200))
        self.assertEqual(px, (200, 1650, 601, 400))
        self.assertEqual(Quartz.CGImageGetWidth(out), 601)
        self.assertEqual(Quartz.CGImageGetHeight(out), 400)
        with self.assertRaises(ValueError):
            ca.crop(scr, (5000, 5000, 10, 10))

    def test_uniform_detection(self):
        _ctx, img = _solid_cgimage(200, 100, (0, 0, 0, 255))
        self.assertTrue(ca.image_is_uniform(img))
        ctx, _ = _solid_cgimage(200, 100, (255, 255, 255, 255))
        Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, 100, 100))
        self.assertFalse(ca.image_is_uniform(Quartz.CGBitmapContextCreateImage(ctx)))

    def test_sample_pixels_center_and_edge(self):
        ctx, _ = _solid_cgimage(100, 100, (255, 255, 255, 255))
        Quartz.CGContextSetRGBFillColor(ctx, 10 / 255.0, 132 / 255.0, 1.0, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(40, 40, 20, 20))   # 中间一块蓝
        scr = ca.FrozenScreen(1, (0, 0, 50, 50), Quartz.CGBitmapContextCreateImage(ctx))
        _img, rgb = ca.sample_pixels(scr, 50, 50)
        self.assertEqual(ca.hex_color(*rgb), "#0A84FF")
        _img, rgb = ca.sample_pixels(scr, 0, 0)                           # 角上：屏外格子不崩
        self.assertEqual(ca.hex_color(*rgb), "#FFFFFF")


class TestConfigKeys(unittest.TestCase):
    def test_new_hotkey_actions(self):
        acts = {a: p for a, _n, p in config.HOTKEY_ACTIONS}
        self.assertEqual(acts["capture_text"], "/api/shutter?mode=text")
        self.assertEqual(acts["capture_previous"], "/api/shutter?mode=previous")
        hk = config.default_hotkeys()
        self.assertEqual((hk["capture_text"]["keyCode"], hk["capture_text"]["mask"]), (18, 768))
        self.assertTrue(hk["capture_text"]["enabled"])
        self.assertEqual(hk["capture_text"]["label"], "⇧⌘1")
        self.assertEqual((hk["capture_previous"]["keyCode"], hk["capture_previous"]["mask"]),
                         (15, 2304))
        self.assertFalse(hk["capture_previous"]["enabled"])

    def test_old_saved_hotkeys_gain_new_actions(self):
        saved = {"shutter_region": {"enabled": True, "keyCode": 19, "mask": 768, "label": "⇧⌘2"}}
        out = config.normalize_hotkeys(saved)
        self.assertIn("capture_text", out)
        self.assertEqual(out["capture_text"]["path"], "/api/shutter?mode=text")
        # 用户改过的组合保留，path 恒为固定端点
        saved["capture_text"] = {"enabled": False, "keyCode": 17, "mask": 2304, "label": "⌥⌘T",
                                 "path": "/evil"}
        out = config.normalize_hotkeys(saved)
        self.assertFalse(out["capture_text"]["enabled"])
        self.assertEqual(out["capture_text"]["keyCode"], 17)
        self.assertEqual(out["capture_text"]["path"], "/api/shutter?mode=text")

    def test_new_default_yields_to_existing_user_hotkey(self):
        """⇧⌘1 截取文字默认开；老用户已把某个 Shotbox 热键配成 ⇧⌘1 → 新动作默认关，不抢。"""
        saved = {"shutter_region": {"enabled": True, "keyCode": 18, "mask": 768, "label": "⇧⌘1"}}
        out = config.normalize_hotkeys(saved)
        self.assertFalse(out["capture_text"]["enabled"])
        self.assertEqual((out["capture_text"]["keyCode"], out["capture_text"]["mask"]), (18, 768))
        self.assertTrue(out["shutter_region"]["enabled"])
        # 用户那个热键是关着的：不算占用，新动作照常默认开
        saved["shutter_region"]["enabled"] = False
        self.assertTrue(config.normalize_hotkeys(saved)["capture_text"]["enabled"])

    def test_new_default_yields_to_snippet_hotkey(self):
        saved = {"shutter_region": {"enabled": True, "keyCode": 19, "mask": 768, "label": "⇧⌘2"}}
        self.assertFalse(config.normalize_hotkeys(saved, taken=[(18, 768)])["capture_text"]["enabled"])
        self.assertTrue(config.normalize_hotkeys(saved, taken=[(18, 2304)])["capture_text"]["enabled"])
        # load_config 路径（taken=None）只读查片段表
        with mock.patch.object(config, "_snippet_combos", return_value=[(18, 768)]) as sc:
            out = config.normalize_hotkeys(saved, taken=None)
        sc.assert_called_once()
        self.assertFalse(out["capture_text"]["enabled"])

    def test_user_choice_for_new_action_is_kept(self):
        """用户自己在设置页开过 / 关过的新动作，不再按撞键规则改动。"""
        saved = {"shutter_region": {"enabled": True, "keyCode": 18, "mask": 768, "label": "⇧⌘1"},
                 "capture_text": {"enabled": True, "keyCode": 18, "mask": 768, "label": "⇧⌘1"}}
        self.assertTrue(config.normalize_hotkeys(saved, taken=[(18, 768)])["capture_text"]["enabled"])

    def test_old_single_hotkey_conflict(self):
        out = config.normalize_hotkeys(None, {"enabled": True, "keyCode": 18, "mask": 768,
                                              "label": "⇧⌘1"})
        self.assertEqual(out["shutter_region"]["keyCode"], 18)
        self.assertFalse(out["capture_text"]["enabled"])
        self.assertTrue(config.normalize_hotkeys(None)["capture_text"]["enabled"])

    def test_snippet_combos_reads_db_read_only(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "lib db.sqlite"
            c = sqlite3.connect(str(dbp))
            c.execute("CREATE TABLE snippets(id INTEGER PRIMARY KEY, hk_keycode INTEGER, hk_mask INTEGER)")
            c.executemany("INSERT INTO snippets(hk_keycode, hk_mask) VALUES (?, ?)",
                          [(18, 768), (0, 0), (5, 256)])
            c.commit()
            c.close()
            with mock.patch.object(config, "DB_PATH", dbp):
                self.assertEqual(sorted(config._snippet_combos()), [(5, 256), (18, 768)])
            with mock.patch.object(config, "DB_PATH", Path(td) / "missing.db"):
                self.assertEqual(config._snippet_combos(), [])
            self.assertFalse((Path(td) / "missing.db").exists(), "只读查询不许建库")

    def test_capture_settings_defaults_and_normalization(self):
        d = config.normalize_capture_settings({})
        self.assertEqual(d, {"capture_engine": "shotbox", "capture_magnifier": True,
                             "window_capture_shadow": False, "after_capture_copy": True,
                             "last_capture_rect": None})
        d = config.normalize_capture_settings({
            "capture_engine": "system", "capture_magnifier": False,
            "window_capture_shadow": True, "after_capture_copy": False,
            "last_capture_rect": [10, 20, 300, 200]})
        self.assertEqual(d["capture_engine"], "system")
        self.assertFalse(d["capture_magnifier"])
        self.assertTrue(d["window_capture_shadow"])
        self.assertFalse(d["after_capture_copy"])
        self.assertEqual(d["last_capture_rect"], [10.0, 20.0, 300.0, 200.0])
        bad = config.normalize_capture_settings({
            "capture_engine": "weird", "capture_magnifier": "no", "after_capture_copy": 0,
            "last_capture_rect": [1, 2, 3, 2]})
        self.assertEqual(bad["capture_engine"], "shotbox")
        self.assertTrue(bad["capture_magnifier"])
        self.assertTrue(bad["after_capture_copy"])
        self.assertIsNone(bad["last_capture_rect"])
        for r in ("x", [1, 2, 3], [1, 2, "a", 4], [0, 0, float("nan"), 10], None):
            self.assertIsNone(config.normalize_capture_settings({"last_capture_rect": r})
                              ["last_capture_rect"])

    def test_load_config_has_capture_keys(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(json.dumps({"capture_engine": "system", "last_capture_rect": [0, 0, 2, 2]}),
                         encoding="utf-8")
            with mock.patch.object(config, "CONFIG_PATH", p), \
                    mock.patch.object(config, "default_screenshot_dir", return_value=td):
                cfg = config.load_config()
        self.assertEqual(cfg["capture_engine"], "system")
        self.assertTrue(cfg["capture_magnifier"])
        self.assertFalse(cfg["window_capture_shadow"])
        self.assertTrue(cfg["after_capture_copy"])
        self.assertIsNone(cfg["last_capture_rect"])
        self.assertIn("capture_text", cfg["hotkeys"])


class TestApiShutter(unittest.TestCase):
    def setUp(self):
        from shotbox import web
        self.web = web
        self.client = web.app.test_client()
        self.calls = []
        self.old = web.HOOKS.get("shutter")
        web.HOOKS["shutter"] = lambda mode, **kw: self.calls.append((mode, kw))

    def tearDown(self):
        if self.old is None:
            self.web.HOOKS.pop("shutter", None)
        else:
            self.web.HOOKS["shutter"] = self.old

    def _post(self, qs, env=None):
        with mock.patch.dict(os.environ, env or {}, clear=False):
            if not env:
                os.environ.pop("SHOTBOX_UNATTENDED_CAPTURE", None)
            return self.client.post("/api/shutter", query_string=qs,
                                    headers={"Host": "127.0.0.1:%d" % config.WEB_PORT})

    def test_new_modes_pass_through(self):
        for m in ("text", "previous", "window", "fullscreen", "region"):
            self.assertEqual(self._post({"mode": m}).status_code, 200)
        self.assertEqual([c[0] for c in self.calls],
                         ["text", "previous", "window", "fullscreen", "region"])
        self.assertTrue(all(c[1] == {} for c in self.calls), "无 rect 时不带任何 kwargs（零回归）")

    def test_unknown_mode_falls_back_to_region(self):
        for m in ("evil", "TEXT ", ""):
            self._post({"mode": m})
        self.assertEqual([c[0] for c in self.calls], ["region", "text", "region"])

    def test_get_is_not_allowed(self):
        r = self.client.get("/api/shutter", query_string={"mode": "text"},
                            headers={"Host": "127.0.0.1:%d" % config.WEB_PORT})
        self.assertEqual(r.status_code, 405)
        self.assertEqual(self.calls, [])

    def test_rect_without_env_is_rejected(self):
        for m in ("region", "text"):
            r = self._post({"mode": m, "rect": "10,20,300,200"})
            self.assertEqual(r.status_code, 403)
            self.assertEqual(r.get_json()["error"], "unattended capture is disabled")
        self.assertEqual(self.calls, [], "被拒的请求不许触达截图 hook")

    def test_scroll_env_does_not_open_capture_gate(self):
        r = self._post({"mode": "region", "rect": "10,20,300,200"},
                       env={"SHOTBOX_UNATTENDED_SCROLL": "1"})
        self.assertEqual(r.status_code, 403)

    def test_rect_with_env_is_passed(self):
        env = {"SHOTBOX_UNATTENDED_CAPTURE": "1"}
        r = self._post({"mode": "text", "rect": "10,20,4,4"}, env=env)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [("text", {"rect": (10.0, 20.0, 4.0, 4.0)})])

    def test_rect_invalid_with_env_is_400(self):
        env = {"SHOTBOX_UNATTENDED_CAPTURE": "1"}
        for bad in ("1,2,3", "a,b,c,d", "0,0,3,100", "0,0,nan,10", "0,0,30000,10"):
            r = self._post({"mode": "region", "rect": bad}, env=env)
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.calls, [])

    def test_rect_ignored_for_other_modes(self):
        r = self._post({"mode": "window", "rect": "10,20,300,200"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [("window", {})])

    def test_scroll_rect_min_unchanged(self):
        env = {"SHOTBOX_UNATTENDED_SCROLL": "1"}
        self._post({"mode": "scroll", "rect": "0,0,30,30", "confirm": "0"}, env=env)
        self.assertEqual(self.calls[-1][1]["rect"], None, "滚动截图的 40×60 下限不变")


class _FakeOverlay:
    def __init__(self, accepts_origin=True):
        self.cards = []
        self.ingested = []
        self.accepts_origin = accepts_origin

    def present_capture(self, path, **kw):
        if kw and not self.accepts_origin:
            raise TypeError("unexpected keyword argument 'origin_rect'")
        self.cards.append((path, kw))

    def capture_ingested(self, path, rec):
        self.ingested.append((path, rec))


class TestFinishCapture(unittest.TestCase):
    def _run(self, overlay, copy=True, rec={"id": 1}, ingest_exc=None):
        calls = {"copy": [], "track": [], "done": []}
        ft = mock.Mock()

        def _ingest(*a, **kw):
            calls["ingest_kw"] = kw
            if ingest_exc:
                raise ingest_exc
            return rec
        import shotbox
        # finish_capture 内 `from . import overlay` 取的是包属性：换成假卡片（B 路接口约定）
        with mock.patch.object(shotbox, "overlay", overlay, create=True), \
                mock.patch.object(cs.capture_area, "copy_image",
                                  side_effect=lambda p: calls["copy"].append(p)), \
                mock.patch.object(cs.pipeline, "ingest", side_effect=_ingest), \
                mock.patch.object(cs.telemetry, "track",
                                  side_effect=lambda *a, **k: calls["track"].append(a)):
            out = cs.finish_capture("/tmp/x.png", source_app="Notes", window_title="t",
                                    context_source="cgwindow", origin_rect=(1, 2, 3, 4),
                                    ft=ft, on_done=lambda r: calls["done"].append(r),
                                    copy=copy)
        return out, calls, ft

    def test_full_flow_order_and_args(self):
        ov = _FakeOverlay()
        out, calls, ft = self._run(ov)
        self.assertEqual(out, {"id": 1})
        self.assertEqual(calls["copy"], ["/tmp/x.png"])
        self.assertEqual(ov.cards, [("/tmp/x.png", {"origin_rect": (1.0, 2.0, 3.0, 4.0)})])
        self.assertEqual(ov.ingested, [("/tmp/x.png", {"id": 1})])
        self.assertEqual(calls["ingest_kw"]["route"], "shutter")
        self.assertEqual(calls["ingest_kw"]["source_app"], "Notes")
        self.assertIn(("shutter_used",), calls["track"])
        self.assertEqual(calls["done"], [{"id": 1}])
        ft.finish.assert_called_once_with(True)

    def test_old_overlay_signature_falls_back(self):
        ov = _FakeOverlay(accepts_origin=False)
        self._run(ov)
        self.assertEqual(ov.cards, [("/tmp/x.png", {})])

    def test_no_copy_when_disabled(self):
        with mock.patch.object(cs.pipeline, "note_export") as ne:
            out, calls, _ = self._run(_FakeOverlay(), copy=False)
        self.assertEqual(calls["copy"], [])
        ne.assert_not_called()

    def test_registers_own_export_before_copy(self):
        """复制到剪贴板前先按字节登记：开了剪贴板图片收录时不会一次截图两条记录。"""
        order = []
        with mock.patch.object(cs.pipeline, "note_export",
                               side_effect=lambda p: order.append(("note", p))), \
                mock.patch.object(cs.capture_area, "copy_image",
                                  side_effect=lambda p: order.append(("copy", p))), \
                mock.patch.object(cs.pipeline, "ingest", return_value=None), \
                mock.patch.object(cs, "_present_card"), mock.patch.object(cs, "_notify_ingested"):
            cs.finish_capture("/tmp/x.png", ft=mock.Mock(), copy=True)
        self.assertEqual(order, [("note", "/tmp/x.png"), ("copy", "/tmp/x.png")])

    def test_dedup_rec_none(self):
        ov = _FakeOverlay()
        out, calls, ft = self._run(ov, rec=None)
        self.assertIsNone(out)
        self.assertEqual(ov.ingested, [("/tmp/x.png", None)])
        self.assertNotIn(("shutter_used",), calls["track"])
        ft.finish.assert_called_once_with(True)

    def test_ingest_failure(self):
        ov = _FakeOverlay()
        out, calls, ft = self._run(ov, ingest_exc=RuntimeError("db"))
        self.assertIsNone(out)
        self.assertEqual(ov.ingested, [("/tmp/x.png", None)])
        ft.finish.assert_called_once_with(False, "internal")


class TestEngineRouting(unittest.TestCase):
    def _take(self, engine="shotbox", granted=True, area=None, unattended=False, mode="region"):
        ctx = {"source_app": None, "window_title": None, "context_source": "none"}
        settings = config.normalize_capture_settings({"capture_engine": engine})
        with mock.patch.object(cs, "_source_context", return_value=ctx), \
                mock.patch.object(cs, "_capture_settings", return_value=settings), \
                mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": False}), \
                mock.patch.object(cs.permissions, "live_check", return_value=None), \
                mock.patch.object(cs.permissions, "screen_recording_ok", return_value=granted), \
                mock.patch.object(cs.capture_area, "unattended", return_value=unattended), \
                mock.patch.object(cs, "_take_shot_area", side_effect=area or (lambda *a: "area")), \
                mock.patch.object(cs, "_take_shot_system", return_value="system") as sysm, \
                mock.patch.object(cs.os, "makedirs"):
            return cs.take_shot(mode=mode), sysm

    def test_default_uses_area_engine(self):
        self.assertEqual(self._take()[0], "area")

    def test_system_engine(self):
        out, sysm = self._take(engine="system")
        self.assertEqual(out, "system")

    def test_no_permission_falls_back_to_system(self):
        self.assertEqual(self._take(granted=False)[0], "system")

    def test_area_exception_falls_back_to_system(self):
        def boom(*a):
            raise RuntimeError("freeze failed")
        out, sysm = self._take(area=boom, mode="text")
        self.assertEqual(out, "system")
        self.assertEqual(sysm.call_args[0][0], "text", "回退时 mode 原样交给系统路径")

    def test_display_asleep_does_not_fall_back(self):
        def asleep(*a):
            raise ca.DisplayUnavailable("asleep")
        out, sysm = self._take(area=asleep)
        self.assertIsNone(out)
        sysm.assert_not_called()

    def test_unattended_never_falls_back_to_interactive(self):
        out, sysm = self._take(granted=False, unattended=True)
        self.assertIsNone(out)
        sysm.assert_not_called()

    def _take_live(self, live, engine="shotbox", mode="region", unattended=False):
        ctx = {"source_app": None, "window_title": None, "context_source": "none"}
        settings = config.normalize_capture_settings({"capture_engine": engine})
        ft = mock.Mock()
        with mock.patch.object(cs, "_source_context", return_value=ctx), \
                mock.patch.object(cs, "_capture_settings", return_value=settings), \
                mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": False}), \
                mock.patch.object(cs.permissions, "live_check", return_value=live) as lc, \
                mock.patch.object(cs.permissions, "screen_recording_ok", return_value=True) as inproc, \
                mock.patch.object(cs.capture_area, "unattended", return_value=unattended), \
                mock.patch.object(cs.capture_area, "capture_interactive") as overlay, \
                mock.patch.object(cs.capture_area, "fullscreen_under_mouse") as frozen, \
                mock.patch.object(cs, "_take_shot_system", return_value="system") as sysm, \
                mock.patch.object(cs, "_open_screen_guide") as guide, \
                mock.patch.object(cs.telemetry, "flow_timer", return_value=ft), \
                mock.patch.object(cs.telemetry, "track_permission"), \
                mock.patch.object(cs.os, "makedirs"):
            out = cs.take_shot(mode=mode)
        return out, dict(lc=lc, inproc=inproc, overlay=overlay, frozen=frozen, sysm=sysm,
                         guide=guide, ft=ft)

    def test_revoked_shortcut_shows_guide_without_overlay(self):
        """卡 G 补：撤销屏幕录制后 ⌘K（进程内缓存仍说已授权）→ 不冻结、不出覆盖层、
        不走系统十字准星，直接弹屏幕录制引导窗。四种模式、两个引擎都一样。"""
        for engine in ("shotbox", "system"):
            for mode in ("region", "text", "window", "fullscreen"):
                out, m = self._take_live(False, engine=engine, mode=mode)
                self.assertIsNone(out)
                m["lc"].assert_called_once_with("screen")
                m["overlay"].assert_not_called()
                m["frozen"].assert_not_called()
                m["sysm"].assert_not_called()
                m["inproc"].assert_not_called()
                m["guide"].assert_called_once_with()
                m["ft"].finish.assert_called_once_with(False, "permission")
        out, m = self._take_live(False, unattended=True)
        self.assertIsNone(out)
        m["guide"].assert_not_called()      # 无人值守实例不弹窗

    def test_live_true_skips_inprocess_and_none_falls_back(self):
        out, m = self._take_live(True)
        m["overlay"].assert_called_once()
        m["inproc"].assert_not_called()
        m["guide"].assert_not_called()
        out, m = self._take_live(None)      # 探针超时：回退进程内值（这里 True）照常出覆盖层
        m["inproc"].assert_called_once()
        m["overlay"].assert_called_once()

    def _slow(self, value, inproc=True, revoked=False, granted=False):
        """探针 0.6 s 才回（过载）；覆盖层替身停到探针回来。返回 (出框耗时, 出图次数, 引导窗)。"""
        gate = threading.Event()
        shown = []
        t0 = time.perf_counter()

        def slow_probe(_kind):
            time.sleep(0.6)
            return value

        def overlay(*a, **kw):
            shown.append(time.perf_counter() - t0)
            gate.wait(1.0)
            return {"kind": "region"}

        ctx = {"source_app": None, "window_title": None, "context_source": "none"}
        real = cs._screen_live

        def live():
            try:
                return real()
            finally:
                threading.Timer(0.05, gate.set).start()
        with mock.patch.object(cs, "_source_context", return_value=ctx), \
                mock.patch.object(cs, "_capture_settings",
                                  return_value=config.normalize_capture_settings({})), \
                mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": revoked, "granted": granted}), \
                mock.patch.object(cs, "_screen_live", side_effect=live), \
                mock.patch.object(cs.permissions, "live_check", side_effect=slow_probe), \
                mock.patch.object(cs.permissions, "screen_recording_ok", return_value=inproc), \
                mock.patch.object(cs.capture_area, "unattended", return_value=False), \
                mock.patch.object(cs.capture_area, "capture_interactive", side_effect=overlay), \
                mock.patch.object(cs, "_after_capture", return_value={"id": 1}) as after, \
                mock.patch.object(cs, "_open_screen_guide") as guide, \
                mock.patch.object(cs.telemetry, "flow_timer", return_value=mock.Mock()), \
                mock.patch.object(cs.telemetry, "track_permission"), \
                mock.patch.object(cs.os, "makedirs"):
            cs.take_shot(mode="region")
        return shown, after, guide

    def test_slow_probe_does_not_hold_overlay(self):
        shown, after, guide = self._slow(True)
        self.assertLess(shown[0], 0.5, "过载时探针慢，覆盖层不许跟着等")
        after.assert_called_once()
        guide.assert_not_called()

    def test_confirmed_grant_never_queries_tcc_again(self):
        with mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": True}), \
                mock.patch.object(cs.permissions, "screen_recording_ok") as pf:
            self.assertTrue(cs._screen_recording_ok())
            pf.assert_not_called()

    def test_confirmed_grant_skips_grace_and_still_catches_revocation(self):
        shown, after, guide = self._slow(True, granted=True)
        self.assertLess(shown[0], 0.12, "确认过授权后不该再等 LIVE_GRACE")
        after.assert_called_once()
        shown, after, guide = self._slow(False, granted=True)
        after.assert_not_called()
        guide.assert_called_once()

    def test_slow_probe_revoked_discards_shot(self):
        shown, after, guide = self._slow(False)
        self.assertEqual(len(shown), 1)
        after.assert_not_called()
        guide.assert_called_once()

    def test_known_revoked_or_inproc_denied_waits_for_probe(self):
        for kw in ({"revoked": True}, {"inproc": False}):
            shown, after, guide = self._slow(False, **kw)
            self.assertEqual(shown, [], kw)
            guide.assert_called_once()

    def test_live_value_refreshes_fallback_cache(self):
        with mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": False}):
            with mock.patch.object(cs.permissions, "live_check", return_value=True):
                self.assertTrue(cs._screen_live())
            self.assertGreater(cs._PREFLIGHT["ok_until"], 0.0)
            with mock.patch.object(cs.permissions, "live_check", return_value=False):
                self.assertFalse(cs._screen_live())
            self.assertEqual(cs._PREFLIGHT["ok_until"], 0.0, "撤销后缓存要清掉")

    def test_preflight_cache_only_caches_granted(self):
        with mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": False}):
            with mock.patch.object(cs.permissions, "screen_recording_ok",
                                   return_value=False) as pf:
                self.assertFalse(cs._screen_recording_ok())
                self.assertFalse(cs._screen_recording_ok())
                self.assertEqual(pf.call_count, 2, "未授权不缓存：开了权限下一次立刻生效")
            with mock.patch.object(cs.permissions, "screen_recording_ok",
                                   return_value=True) as pf:
                self.assertTrue(cs._screen_recording_ok())
                self.assertTrue(cs._screen_recording_ok())
                self.assertEqual(pf.call_count, 1, "已授权缓存，热路径省一次 TCC 调用")

    def test_previous_without_last_rect_becomes_region(self):
        seen = {}

        def fake_interactive(mode, **kw):
            seen["mode"] = mode
            return None
        with mock.patch.object(cs.capture_area, "last_rect", return_value=None), \
                mock.patch.object(cs.capture_area, "capture_interactive",
                                  side_effect=fake_interactive):
            ft = mock.Mock()
            out = cs._take_shot_area("previous", None, config.normalize_capture_settings({}),
                                     {}, ft, None, 0.0)
        self.assertIsNone(out)
        self.assertEqual(seen["mode"], "region")
        ft.finish.assert_called_once_with(False, "cancelled")


class TestAreaEngineStages(unittest.TestCase):
    """真走 _take_shot_area（冻结 / 覆盖层打桩）：纯色整屏照常出图不重启；选完之后的异常不回退系统
    十字准星；冻结阶段异常照旧回退；全屏 / 截上次区域抢不到截图槽就忽略。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-area-stages-")
        _ctx, self.img = _solid_cgimage(40, 30, rgba=(0, 0, 0, 255))   # 整屏纯黑（暂停的视频）
        self.scr = ca.FrozenScreen(1, (0.0, 0.0, 20.0, 15.0), self.img)
        self.ft = mock.Mock()
        ctx = {"source_app": None, "window_title": None, "context_source": "none"}
        self.calls = {"finish": [], "notify": []}
        patches = [
            mock.patch.object(cs, "_source_context", return_value=ctx),
            mock.patch.object(cs, "_capture_settings",
                              return_value=config.normalize_capture_settings({})),
            mock.patch.dict(cs._PREFLIGHT, {"ok_until": 0.0, "revoked": False, "granted": False}),
            mock.patch.object(cs.permissions, "live_check", return_value=None),
            mock.patch.object(cs.permissions, "screen_recording_ok", return_value=True),
            mock.patch.object(cs.capture_area, "unattended", return_value=False),
            mock.patch.object(cs.telemetry, "flow_timer", return_value=self.ft),
            mock.patch.object(cs, "SHOT_DIR", self.tmp.name),
            mock.patch.object(cs, "_handle_black_frame"),
            mock.patch.object(cs.capture_area, "remember_rect"),
            mock.patch.object(cs, "_notify", side_effect=self.calls["notify"].append),
            mock.patch.object(cs, "finish_capture",
                              side_effect=lambda path, **kw: self.calls["finish"].append(path)
                              or {"id": 7}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.system = mock.patch.object(cs, "_take_shot_system", return_value="system").start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.tmp.cleanup()

    def _region_res(self):
        return {"kind": "region", "screen": self.scr, "view_rect": (2.0, 2.0, 10.0, 8.0)}

    def test_uniform_screen_is_kept_not_restarted(self):
        with mock.patch.object(cs.capture_area, "capture_interactive", return_value=self._region_res()):
            out = cs.take_shot(mode="region")
        self.assertEqual(out, {"id": 7})
        self.assertEqual(len(self.calls["finish"]), 1, "纯色整屏是合法画面，照常出图")
        self.assertTrue(os.path.isfile(self.calls["finish"][0]))
        cs._handle_black_frame.assert_not_called()
        self.system.assert_not_called()

    def test_uniform_fullscreen_is_kept(self):
        with mock.patch.object(cs.capture_area, "fullscreen_under_mouse",
                               return_value=(self.img, 2.0, self.scr.frame, self.scr)):
            out = cs.take_shot(mode="fullscreen")
        self.assertEqual(out, {"id": 7})
        cs._handle_black_frame.assert_not_called()

    def test_failure_after_selection_does_not_fall_back(self):
        with mock.patch.object(cs.capture_area, "capture_interactive", return_value=self._region_res()), \
                mock.patch.object(cs.capture_area, "write_png", side_effect=OSError(28, "No space left")):
            out = cs.take_shot(mode="region")
        self.assertIsNone(out)
        self.system.assert_not_called()
        self.ft.finish.assert_called_with(False, "internal")
        self.assertEqual(len(self.calls["notify"]), 1, "要给一条轻提示")

    def test_text_failure_after_selection_no_fallback_no_extra_notice(self):
        with mock.patch.object(cs.capture_area, "capture_interactive", return_value=self._region_res()), \
                mock.patch.object(cs.capture_area, "run_text_capture", side_effect=RuntimeError("ocr")):
            out = cs.take_shot(mode="text")
        self.assertIsNone(out)
        self.system.assert_not_called()
        self.assertEqual(self.calls["notify"], [], "截文字的提示框已经显示失败")

    def test_failure_while_freezing_still_falls_back(self):
        with mock.patch.object(cs.capture_area, "capture_interactive",
                               side_effect=RuntimeError("CGDisplayCreateImage 返回空")):
            out = cs.take_shot(mode="region")
        self.assertEqual(out, "system")

    def test_fullscreen_and_previous_ignored_while_overlay_open(self):
        self.assertTrue(ca._BUSY.acquire(blocking=False))
        try:
            with mock.patch.object(cs.capture_area, "fullscreen_under_mouse") as fs, \
                    mock.patch.object(cs.capture_area, "region_from_cg") as rg, \
                    mock.patch.object(cs.capture_area, "last_rect", return_value=(0, 0, 50, 50)):
                self.assertIsNone(cs.take_shot(mode="fullscreen"))
                self.assertIsNone(cs.take_shot(mode="previous"))
                self.assertIsNone(cs._take_shot_area("region", (0, 0, 50, 50), {}, {}, self.ft,
                                                     None, 0.0))
            fs.assert_not_called()
            rg.assert_not_called()
            self.ft.finish.assert_called_with(False, "cancelled")
            self.system.assert_not_called()
        finally:
            ca._BUSY.release()
        # 槽空出来以后照常截
        with mock.patch.object(cs.capture_area, "fullscreen_under_mouse",
                               return_value=(self.img, 2.0, self.scr.frame, self.scr)):
            self.assertEqual(cs.take_shot(mode="fullscreen"), {"id": 7})
        self.assertTrue(ca._BUSY.acquire(blocking=False), "截完要放开截图槽")
        ca._BUSY.release()


class TestPrewarmNoScreenCapture(unittest.TestCase):
    def test_prewarm_does_not_grab_screen(self):
        """macOS 15+ 启动时截屏会弹屏幕录制周期确认框：预热只做 UI 冷路径和窗口列表。"""
        import threading
        with mock.patch.object(ca.Quartz, "CGDisplayCreateImageForRect") as a, \
                mock.patch.object(ca.Quartz, "CGDisplayCreateImage") as b, \
                mock.patch.object(ca, "snapshot_windows", return_value=[]) as sw:
            ca.prewarm()
            for t in threading.enumerate():
                if t.name == "shotbox-area-prewarm":
                    t.join(5)
        a.assert_not_called()
        b.assert_not_called()
        sw.assert_called()


if __name__ == "__main__":
    unittest.main()


class DimLayerPathTests(unittest.TestCase):
    """2026-12-24：上屏时压暗与悬停高亮走合成器图层；离屏渲染仍在 drawRect 里画，两条路判定同源。"""

    def _session(self, layers):
        import Quartz
        from AppKit import NSApplication
        NSApplication.sharedApplication()
        cs_ = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
        ctx = Quartz.CGBitmapContextCreate(None, 400, 300, 8, 0, cs_,
                                           Quartz.kCGImageAlphaPremultipliedLast)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        scr = ca.FrozenScreen(0, (0.0, 0.0, 200.0, 150.0), img)
        s = ca.ShotboxAreaSession.alloc().init().setup(
            "region", [scr], [(1, (20.0, 20.0, 100.0, 80.0), 0)], None, show=False, layers=layers)
        s.visible_ms = 0.0
        s.show()
        self.addCleanup(lambda: (setattr(s, "ended", True), s.close()))
        return s, s.views[0]

    def test_offscreen_default_has_no_layers(self):
        s, v = self._session(None)
        self.assertIsNone(v._dim_layer)
        self.assertIsNone(v._hover_layer)

    def test_layers_follow_hover_then_selection(self):
        s, v = self._session(True)
        self.assertIsNotNone(v._dim_layer)
        v._update(lambda: setattr(v, "_hover", (20.0, 50.0, 100.0, 80.0)))   # 悬停在窗口上
        self.assertEqual(v._dim_key[0], "round")
        self.assertFalse(v._hover_layer.isHidden())
        def _drag():
            v._down = v._anchor = (10.0, 140.0)
            v._dragging = v._moved = True
            v._hover = None
            v._cur = (120.0, 40.0)
            v._recompute_sel()
        v._update(_drag)
        self.assertEqual(v._dim_key[0], "rect")
        self.assertEqual(tuple(v._dim_key[1]), tuple(v._sel))
        self.assertTrue(v._hover_layer.isHidden())

    def test_hover_not_in_dirty_rect_when_layered(self):
        s, v = self._session(True)
        v._loupe = None
        v._hover = (20.0, 50.0, 100.0, 80.0)
        self.assertIsNone(v._chrome_rect(), "图层路径下悬停高亮不该再让 drawRect 重画大片区域")
        s2, v2 = self._session(False)
        v2._loupe = None
        v2._hover = (20.0, 50.0, 100.0, 80.0)
        self.assertIsNotNone(v2._chrome_rect())
