# -*- coding: utf-8 -*-
"""授权后自动重启续截（2026-10-15 卡 E）的无头验收。

① pending_scroll.json：写 / 读 / 过期 / 坏文件 / 只消费一次；
② capture_shutter.relaunch：防循环标记（5 分钟内同一原因只重启一次）、先提示后重启、
   屏幕录制黑帧分流仍走同一个函数；
③ app 启动侧：有 pending → 1.5 s 后同一区域 capture_scroll.start(auto=True)，只一次。

绝不真重启：_relaunch_for_tcc 一律 patch 掉；pending 文件写在临时目录。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import capture_scroll as cs  # noqa: E402
from shotbox import capture_shutter  # noqa: E402

RECT = (100.0, 120.0, 800.0, 600.0)


class TestPendingFile(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="shotbox-pending-")
        self.path = os.path.join(self.dir, "pending_scroll.json")

    def tearDown(self):
        for f in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, f))
        os.rmdir(self.dir)

    def test_write_then_take_roundtrip(self):
        d = cs.write_pending(RECT, auto=True, path=self.path, now=1000.0)
        self.assertEqual(d, {"rect": list(RECT), "auto": True, "ts": 1000.0})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["rect"], list(RECT))
        got = cs.take_pending(path=self.path, now=1010.0)
        self.assertEqual(got, {"rect": RECT, "auto": True})

    def test_consumed_only_once(self):
        cs.write_pending(RECT, path=self.path, now=1000.0)
        self.assertIsNotNone(cs.take_pending(path=self.path, now=1001.0))
        self.assertFalse(os.path.exists(self.path), "读完要删（防重启循环）")
        self.assertIsNone(cs.take_pending(path=self.path, now=1002.0))

    def test_expired_is_dropped(self):
        cs.write_pending(RECT, path=self.path, now=1000.0)
        self.assertIsNone(cs.take_pending(path=self.path, now=1000.0 + 181))
        self.assertFalse(os.path.exists(self.path), "过期也要删")

    def test_within_three_minutes_is_kept(self):
        cs.write_pending(RECT, auto=False, path=self.path, now=1000.0)
        got = cs.take_pending(path=self.path, now=1000.0 + 179)
        self.assertEqual(got, {"rect": RECT, "auto": False})

    def test_garbage_file_is_dropped(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertIsNone(cs.take_pending(path=self.path))
        self.assertFalse(os.path.exists(self.path))
        with open(self.path, "w") as f:
            json.dump({"rect": [0, 0, 5, 5], "ts": time.time()}, f)
        self.assertIsNone(cs.take_pending(path=self.path), "太小的区域不续截")

    def test_missing_file(self):
        self.assertIsNone(cs.take_pending(path=self.path))

    def test_no_rect_means_resume_from_selection(self):
        """卡 G：⌥⌘K 还没框选就被屏幕录制闸拦下 → rect=None、auto=None（按设置）原样往返。"""
        cs.write_pending(None, auto=None, path=self.path, now=1000.0)
        self.assertEqual(cs.take_pending(path=self.path, now=1001.0),
                         {"rect": None, "auto": None})

    def test_default_path_is_under_data_dir(self):
        self.assertEqual(os.path.dirname(cs.PENDING_PATH), str(cs.config.DATA))
        self.assertEqual(os.path.basename(cs.PENDING_PATH), "pending_scroll.json")


class TestRelaunch(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="shotbox-relaunch-")
        self.marker = os.path.join(self.dir, ".ax_restart")
        self._p = [patch.object(capture_shutter, "_relaunch_for_tcc"),
                   patch.object(capture_shutter, "_notify")]
        self.do_relaunch, self.notify = [p.start() for p in self._p]
        self.addCleanup(lambda: [p.stop() for p in self._p])

    def tearDown(self):
        for f in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, f))
        os.rmdir(self.dir)

    def test_first_relaunch_marks_and_restarts(self):
        self.assertTrue(capture_shutter.relaunch("accessibility", marker=self.marker,
                                                 notify="正在重新打开"))
        self.do_relaunch.assert_called_once()
        self.notify.assert_called_once_with("正在重新打开")
        self.assertTrue(os.path.exists(self.marker))

    def test_second_within_window_is_refused(self):
        capture_shutter.relaunch("accessibility", marker=self.marker)
        self.assertFalse(capture_shutter.relaunch("accessibility", marker=self.marker))
        self.assertEqual(self.do_relaunch.call_count, 1, "5 分钟内重复重启 = 循环")

    def test_stale_marker_allows_relaunch(self):
        open(self.marker, "w").close()
        old = time.time() - 400
        os.utime(self.marker, (old, old))
        self.assertTrue(capture_shutter.relaunch("accessibility", marker=self.marker))
        self.do_relaunch.assert_called_once()

    def test_delay_schedules_instead_of_immediate(self):
        with patch.object(capture_shutter.threading, "Timer") as timer:
            self.assertTrue(capture_shutter.relaunch("accessibility", marker=self.marker,
                                                     delay=1.0))
        timer.assert_called_once()
        self.assertEqual(timer.call_args[0][0], 1.0)
        self.assertIs(timer.call_args[0][1], capture_shutter._relaunch_for_tcc)
        timer.return_value.start.assert_called_once()
        self.do_relaunch.assert_not_called()

    def test_black_frame_path_uses_shared_relaunch(self):
        with patch.object(capture_shutter.permissions, "screen_recording_ok", return_value=True), \
                patch.object(capture_shutter.telemetry, "track_permission"), \
                patch.object(capture_shutter, "relaunch", return_value=False) as rl:
            capture_shutter._handle_black_frame()
        rl.assert_called_once()
        self.assertEqual(rl.call_args[0][0], "screen_recording")
        self.assertEqual(rl.call_args[1]["marker"], capture_shutter._RESTART_MARKER)
        self.assertIn("手动退出", self.notify.call_args[0][0])


class TestAppConsumesPending(unittest.TestCase):
    """app 启动侧：_fire_pending_scroll 只跑一次、同一区域、auto=True。"""

    def test_fire_pending_starts_once(self):
        from shotbox import app as app_mod

        class _Timer:
            def __init__(self):
                self.stopped = 0

            def stop(self):
                self.stopped += 1

        fake = type("A", (), {})()
        fake._pending_scroll = {"rect": RECT, "auto": True}
        fake.on_ingest = "ON_INGEST"
        t = _Timer()
        with patch.object(app_mod.capture_scroll, "start") as start:
            app_mod.Shotbox._fire_pending_scroll(fake, t)
            app_mod.Shotbox._fire_pending_scroll(fake, t)
        start.assert_called_once_with(on_done="ON_INGEST", rect=RECT, auto=True)
        self.assertEqual(t.stopped, 2)


if __name__ == "__main__":
    unittest.main()
