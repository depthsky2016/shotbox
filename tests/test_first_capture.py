# -*- coding: utf-8 -*-
"""2026-12-07 首胜读数与首启搜索示范：
- first_capture 只在新装设备的第一张图入库时发一次，来源区分被动收录 / 首启扫描；老库升级永不发。
- scan.scan 的 newest_first / origin / on_added。
- pick_demo_word 只挑像词的、出现在多张图里的，不碰数字。
- 回退提示框的桌面旧图步：能读桌面就当场扫；点「去授权」后等授权再扫；点「暂不」什么都不做。
临时 DB / 缩略图 / 监听目录，OCR 打桩，遥测打桩（不发网络）。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db, onboarding, pipeline, scan

_SOURCE_APP = ("com.example.Test", "Test App")


class _TempLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-first-")
        self.old = (config.DB_PATH, config.THUMBS)
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        config.THUMBS = Path(self.tmp.name) / "thumbs"
        config.THUMBS.mkdir(parents=True, exist_ok=True)
        pipeline._FIRST_DONE.clear()
        db.init()
        self.n = 0

    def tearDown(self):
        config.DB_PATH, config.THUMBS = self.old
        pipeline._FIRST_DONE.clear()
        self.tmp.cleanup()

    def _img(self, folder=None, name=None):
        self.n += 1
        d = Path(folder or self.tmp.name)
        p = d / (name or f"shot-{self.n}.png")
        im = Image.new("RGB", (160, 90), color=(250, 250, 250))
        ImageDraw.Draw(im).rectangle([10 + self.n * 7 % 60, 10, 60 + self.n * 5 % 80, 50 + self.n % 30], fill=(20, 20, 20))
        im.save(p, "PNG")
        return str(p)

    @staticmethod
    def _first_calls(track):
        return [c for c in track.call_args_list if c.args and c.args[0] == "first_capture"]


class TestFirstCapture(_TempLibrary):
    def test_fresh_library_sends_once_with_route(self):
        with patch("shotbox.pipeline.ocr.ocr_image", side_effect=lambda p: (f"hello {p}", 0.9)), \
             patch("shotbox.pipeline.telemetry.track") as track:
            self.assertIsNotNone(pipeline.ingest(self._img(), source_app=_SOURCE_APP))
            self.assertIsNotNone(pipeline.ingest(self._img(), source_app=_SOURCE_APP, route="shutter"))
        calls = self._first_calls(track)
        self.assertEqual(len(calls), 1, "第二张图不能再发")
        self.assertEqual(calls[0].kwargs.get("extra"), "file")
        self.assertEqual(pipeline._read_first_state(), "done")

    def test_scan_origin_is_reported_but_route_stays_file(self):
        with patch("shotbox.pipeline.ocr.ocr_image", return_value=("timeout error", 0.9)), \
             patch("shotbox.pipeline.telemetry.track") as track:
            rec = pipeline.ingest(self._img(), source_app=_SOURCE_APP, origin="scan")
        self.assertEqual(rec["capture_route"], "file", "origin 只给遥测，不改库里的来源")
        self.assertEqual(self._first_calls(track)[0].kwargs.get("extra"), "scan")

    def test_existing_library_never_sends(self):
        with patch("shotbox.pipeline.ocr.ocr_image", side_effect=lambda p: (f"old {p}", 0.9)), \
             patch("shotbox.pipeline.telemetry.track"):
            pipeline.ingest(self._img(), source_app=_SOURCE_APP)
        # 模拟「升级前的老库」：库里已有图，但还没有状态文件
        os.remove(pipeline._first_state_path())
        pipeline._FIRST_DONE.clear()
        with patch("shotbox.pipeline.ocr.ocr_image", side_effect=lambda p: (f"new {p}", 0.9)), \
             patch("shotbox.pipeline.telemetry.track") as track:
            pipeline.ingest(self._img(), source_app=_SOURCE_APP)
        self.assertEqual(self._first_calls(track), [])
        self.assertEqual(pipeline._read_first_state(), "done")

    def test_unknown_source_falls_back_to_file(self):
        with patch("shotbox.pipeline.ocr.ocr_image", return_value=("abc words", 0.9)), \
             patch("shotbox.pipeline.telemetry.track") as track:
            pipeline.ingest(self._img(), source_app=_SOURCE_APP, origin="weird/thing")
        self.assertEqual(self._first_calls(track)[0].kwargs.get("extra"), "file")

    def test_extra_passes_telemetry_whitelist(self):
        from shotbox import telemetry
        self.assertIn("first_capture", telemetry._ALLOWED_EVENTS)
        for src in pipeline.FIRST_SOURCES:
            self.assertRegex(src, telemetry._EXTRA_RE)


class TestScanForDemo(_TempLibrary):
    def test_newest_first_origin_and_on_added(self):
        watch = Path(self.tmp.name) / "Desktop"
        watch.mkdir()
        paths = [self._img(watch, f"Screenshot {i}.png") for i in range(3)]
        now = time.time()
        for i, p in enumerate(paths):
            os.utime(p, (now - 100 + i * 10, now - 100 + i * 10))
        seen = []
        fake_cfg = dict(config.load_config(), watch_dirs=[str(watch)])
        with patch("shotbox.scan.config.load_config", return_value=fake_cfg), \
             patch("shotbox.pipeline.ocr.ocr_image", side_effect=lambda p: (f"timeout {os.path.basename(p)}", 0.9)), \
             patch("shotbox.context.frontmost", return_value=_SOURCE_APP), \
             patch("shotbox.pipeline.telemetry.track") as track:
            res = scan.scan(newest_first=True, origin="scan", on_added=lambda r: seen.append(r["path"]))
        self.assertEqual(res, {"scanned": 3, "added": 3})
        self.assertEqual([os.path.basename(p) for p in seen],
                         ["Screenshot 2.png", "Screenshot 1.png", "Screenshot 0.png"], "首启示范先收最新的")
        firsts = self._first_calls(track)
        self.assertEqual(len(firsts), 1)
        self.assertEqual(firsts[0].kwargs.get("extra"), "scan")


class TestPickDemoWord(unittest.TestCase):
    def test_prefers_word_in_more_screenshots(self):
        w, n = scan.pick_demo_word([
            "Error: connection timeout after 30s",
            "request timeout while fetching invoice",
            "invoice total 128.00",
            "timeout again",
        ])
        self.assertEqual((w, n), ("timeout", 3))

    def test_never_picks_numbers_or_ui_words(self):
        w, _ = scan.pick_demo_word(["验证码 482913", "Desktop Screenshot File", "123456 7890"])
        self.assertNotRegex(w, r"\d")
        self.assertNotIn(w.lower(), {"desktop", "screenshot", "file"})

    def test_chinese_short_runs(self):
        w, n = scan.pick_demo_word(["报销 发票 128 元", "发票 已开", "会议 纪要"])
        self.assertEqual((w, n), ("发票", 2))

    def test_empty(self):
        self.assertEqual(scan.pick_demo_word([]), ("", 0))
        self.assertEqual(scan.pick_demo_word(["", "123 456", "!!"]), ("", 0))


class TestOnboardingScanStep(unittest.TestCase):
    """回退的提示框流程里那一步（首启窗口不再询问桌面授权）。"""

    def setUp(self):
        self.app = MagicMock()
        self.rumps = MagicMock()
        self.p = [
            patch.object(onboarding, "rumps", self.rumps),
            patch.object(onboarding.telemetry, "track"),
            patch.object(onboarding.telemetry, "track_permission"),
        ]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_readable_scans_right_away_without_alert(self):
        with patch.object(onboarding.permissions, "desktop_readable", return_value=True):
            onboarding._scan_step(self.app)
        self.app.first_scan_demo.assert_called_once_with(wait_permission=False)
        self.rumps.alert.assert_not_called()

    def test_grant_path_waits_for_permission(self):
        self.rumps.alert.return_value = 1
        with patch.object(onboarding.permissions, "desktop_readable", return_value=False), \
             patch.object(onboarding.permissions, "open_pane") as pane:
            onboarding._scan_step(self.app)
        pane.assert_called_once_with("files")
        self.app.first_scan_demo.assert_called_once_with(wait_permission=True)

    def test_declined_keeps_old_behaviour(self):
        self.rumps.alert.return_value = 0
        with patch.object(onboarding.permissions, "desktop_readable", return_value=False), \
             patch.object(onboarding.permissions, "open_pane") as pane:
            onboarding._scan_step(self.app)
        pane.assert_not_called()
        self.app.first_scan_demo.assert_not_called()

    def test_no_app_is_harmless(self):
        with patch.object(onboarding.permissions, "desktop_readable", return_value=True):
            onboarding._scan_step(None)


if __name__ == "__main__":
    unittest.main()


class OnboardingOrderAndLandingTests(unittest.TestCase):
    """首启定键（2026-12-24）：一个窗口三步，屏幕录制在定键之后、截第一张之前；走完落到主窗口；
    每步的选择都打点。窗口本身用假外壳，细节见 test_onboarding_window.py。"""

    def _flow(self, screen_ok):
        from shotbox import onboarding_window as ow
        app, shell = MagicMock(), MagicMock()
        shell.is_key.return_value = False
        model = ow.FlowModel(config.default_hotkeys()["shutter_region"], config.default_hotkeys(),
                             granted=screen_ok)
        flow = ow.Flow(app, model, shell, run_bg=lambda f: f(), delayed=lambda s, f: MagicMock(),
                       on_main=lambda f: f())
        return app, shell, flow

    def _run(self, screen_ok, drive):
        order = []
        app, shell, flow = self._flow(screen_ok)
        with patch.object(onboarding.telemetry, "track") as track, \
                patch.object(onboarding.telemetry, "track_permission"), \
                patch.object(onboarding.config, "update_config"), \
                patch.object(onboarding.permissions, "desktop_readable", return_value=True), \
                patch.object(onboarding, "_mark_done", side_effect=lambda: order.append("done")), \
                patch("shotbox.capture_shutter._open_screen_guide",
                      side_effect=lambda **kw: order.append("guide")) as guide:
            flow.start()
            drive(flow)
        extras = [c.kwargs.get("extra") for c in track.call_args_list]
        return app, extras, order, guide

    def test_granted_user_shoots_first_then_lands(self):
        def drive(f):
            f.confirm_key()
            f.captured({"id": 1})
            f.finish(land=True)          # 「截好了」停一会儿后的那一下
        app, extras, order, guide = self._run(True, drive)
        self.assertEqual(extras, ["step_1", "step_1_keep", "step_5", "step_5_done", "step_9_done"])
        app.after_onboarding.assert_called_once()
        guide.assert_not_called()

    def test_open_guide_keeps_onboarding_unfinished(self):
        def drive(f):
            f.confirm_key()
            f.open_screen()
        app, extras, order, guide = self._run(False, drive)
        self.assertEqual(order, ["guide"], "授权后要重启接第 3 步，这时还不能标记走完")
        self.assertIn("step_2_open", extras)
        app.after_onboarding.assert_not_called()

    def test_skip_permission_still_lands(self):
        def drive(f):
            f.confirm_key()
            f.later()
        app, extras, order, guide = self._run(False, drive)
        self.assertIn("step_2_skip", extras)
        self.assertEqual(order, ["done"])
        guide.assert_not_called()
        app.after_onboarding.assert_called_once()

    def test_fallback_alerts_still_mark_done_before_guide(self):
        rumps, app, order = MagicMock(), MagicMock(), []
        rumps.alert.side_effect = [1, 1, 1]        # 欢迎、统计、去开启
        with patch.object(onboarding, "rumps", rumps), \
                patch.object(onboarding.telemetry, "track"), \
                patch.object(onboarding.telemetry, "track_permission"), \
                patch.object(onboarding.permissions, "screen_recording_ok", return_value=False), \
                patch.object(onboarding.permissions, "desktop_readable", return_value=True), \
                patch.object(onboarding, "_mark_done", side_effect=lambda: order.append("done")), \
                patch("shotbox.capture_shutter._open_screen_guide",
                      side_effect=lambda: order.append("guide")):
            onboarding.run_alerts(app)
        self.assertEqual(order, ["done", "guide"])
        app.after_onboarding.assert_not_called()

    def test_step_extras_pass_telemetry_regex(self):
        from shotbox import telemetry
        for e in ("step_1_keep", "step_1_change_2", "step_1_change_sys", "step_2_open", "step_4_skip",
                  "step_5_done", "step_5_skip", "step_5_timeout", "step_3_skip", "step_9_done",
                  "r0", "r1_5", "r6_20", "r21p", "fullscreen", "previous"):
            self.assertRegex(e, telemetry._EXTRA_RE)


class SearchBucketAndShutterModeTests(unittest.TestCase):
    def test_search_bucket(self):
        from shotbox import web
        self.assertEqual([web.search_bucket(n) for n in (0, 1, 5, 6, 20, 21, 900)],
                         ["r0", "r1_5", "r1_5", "r6_20", "r6_20", "r21p", "r21p"])

    def test_shutter_mode_slug(self):
        from shotbox import capture_shutter as cs
        self.assertEqual(cs.shutter_mode_slug("text"), "text")
        self.assertEqual(cs.shutter_mode_slug(None), "region")
        self.assertEqual(cs.shutter_mode_slug("weird/../x"), "region")
