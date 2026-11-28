# -*- coding: utf-8 -*-
"""config.json 读改写（2026-10-04 复核 MEDIUM-3）：原子写、并发读改写不丢键、半截 / 坏文件不导致重置、
「截上次区域」改存独立小文件、设置页保存只合并改过的键。全部在临时目录里跑，不碰真实配置。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config  # noqa: E402


class _TmpConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-config-")
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "config.json"
        for p in (mock.patch.object(config, "CONFIG_PATH", self.path),
                  mock.patch.object(config, "DATA", self.dir),
                  mock.patch.object(config, "DB_PATH", self.dir / "missing.db"),
                  mock.patch.object(config, "default_screenshot_dir", return_value=str(self.dir))):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _disk(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class TestAtomicSave(_TmpConfig):
    def test_save_is_atomic_and_leaves_no_temp(self):
        config.save_config({"a": 1, "label": "⇧⌘1"})
        self.assertEqual(self._disk(), {"a": 1, "label": "⇧⌘1"})
        self.assertEqual(sorted(os.listdir(self.dir)), ["config.json"])

    def test_failed_serialization_keeps_old_file(self):
        config.save_config({"keep": True})
        with self.assertRaises(TypeError):
            config.save_config({"bad": object()})
        self.assertEqual(self._disk(), {"keep": True})
        self.assertEqual(sorted(os.listdir(self.dir)), ["config.json"])

    def test_replace_failure_cleans_temp_and_keeps_old(self):
        config.save_config({"keep": 1})
        with mock.patch.object(config.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                config.save_config({"keep": 2})
        self.assertEqual(self._disk(), {"keep": 1})
        self.assertEqual(sorted(os.listdir(self.dir)), ["config.json"])


class TestConcurrentUpdate(_TmpConfig):
    def test_parallel_updates_lose_no_keys(self):
        config.save_config({"seed": 0})
        n = 24
        start = threading.Barrier(n)
        errors = []

        def worker(i):
            try:
                start.wait(5)
                config.update_config(lambda c: c.__setitem__("k%02d" % i, i))
            except Exception as e:      # pragma: no cover - 失败即测试失败
                errors.append(e)
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        self.assertEqual(errors, [])
        disk = self._disk()
        self.assertEqual(disk["seed"], 0)
        for i in range(n):
            self.assertEqual(disk.get("k%02d" % i), i, "并发读改写丢了 k%02d" % i)

    def test_save_changes_merges_only_changed_keys(self):
        """设置页：先 load、改一段、再存 —— 期间别的线程写入的键不能被冲掉。"""
        config.save_config({"telemetry_enabled": True})
        cfg = config.load_config()
        base = json.loads(json.dumps(cfg))
        config.update_config(lambda c: c.__setitem__("onboarded", True))   # 「别的线程」同期写
        cfg["telemetry_enabled"] = False                                     # 设置页的改动
        config.save_config_changes(base, cfg)
        disk = self._disk()
        self.assertTrue(disk["onboarded"], "别的线程同期写入的键被设置页保存冲掉了")
        self.assertFalse(disk["telemetry_enabled"])


class TestCorruptFile(_TmpConfig):
    def test_half_written_file_is_retried(self):
        """读到半截（别的写者正写）→ 50 ms 后重读一次拿到完整内容，不回落默认值。"""
        full = json.dumps({"telemetry_enabled": False, "qa_position": "left"})
        with mock.patch.object(config, "_read_config_text", side_effect=[full[:17], full]):
            self.path.write_text(full, encoding="utf-8")   # exists() 为真
            cfg = config.load_config()
        self.assertFalse(cfg["telemetry_enabled"])
        self.assertEqual(cfg["qa_position"], "left")

    def test_persistently_corrupt_file_is_preserved_before_overwrite(self):
        broken = '{"telemetry_enabled": false, "watch_dirs": ["/x"'
        self.path.write_text(broken, encoding="utf-8")
        cfg = config.load_config()                       # 坏文件：本次按默认值跑
        self.assertTrue(cfg["telemetry_enabled"])
        config.update_config(lambda c: c.__setitem__("onboarded", True))
        baks = [p for p in self.dir.iterdir() if p.name.startswith("config.json.corrupt-")]
        self.assertEqual(len(baks), 1, "覆盖坏文件前要原样另存一份")
        self.assertEqual(baks[0].read_text(encoding="utf-8"), broken)
        self.assertTrue(self._disk()["onboarded"])

    def test_non_dict_top_level_treated_as_unreadable(self):
        self.path.write_text("[1, 2]", encoding="utf-8")
        self.assertIsNone(config._load_saved())


class TestLastCaptureRectFile(_TmpConfig):
    def setUp(self):
        super().setUp()
        from shotbox import capture_area
        self.ca = capture_area
        p = mock.patch.dict(capture_area._LAST, {"rect": None})
        p.start()
        self.addCleanup(p.stop)

    def test_remember_writes_small_file_not_config(self):
        config.save_config({"telemetry_enabled": False})
        before = self.path.read_bytes()
        with mock.patch.object(self.ca, "main_height", return_value=1000.0), \
                mock.patch.object(self.ca.threading, "Thread") as th:
            th.side_effect = lambda target, **kw: mock.Mock(start=target)
            cg = self.ca.remember_rect((200.0, 550.0, 400.0, 300.0))
        self.assertEqual(cg, [200.0, 150.0, 400.0, 300.0])
        self.assertEqual(self.path.read_bytes(), before, "截一张图不该再改写 config.json")
        disk = json.loads((self.dir / "last_capture_rect.json").read_text(encoding="utf-8"))
        self.assertEqual(disk, [200.0, 150.0, 400.0, 300.0])
        self.ca._LAST["rect"] = None                      # 模拟重启：内存里没有
        self.assertEqual(self.ca.last_rect(), (200.0, 150.0, 400.0, 300.0))

    def test_legacy_value_in_config_still_read(self):
        config.save_config({"last_capture_rect": [10, 20, 300, 200]})
        self.assertEqual(self.ca.last_rect(), (10.0, 20.0, 300.0, 200.0))

    def test_bad_rect_file_ignored(self):
        (self.dir / "last_capture_rect.json").write_text('[1, 2, 3]', encoding="utf-8")
        self.assertIsNone(self.ca.last_rect())


if __name__ == "__main__":
    unittest.main()
