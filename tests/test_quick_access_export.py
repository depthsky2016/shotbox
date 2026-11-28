# -*- coding: utf-8 -*-
"""截后卡片「存到桌面 / 拖出 / 存为」不产生重复记录。

桌面通常就是被动监听目录：导出的副本落进去会被 watcher 再入库。pipeline 原有 dhash 去重
只看最近 80 条，且与快门路入库线程有竞态（截完立刻存到桌面时原图还在 OCR、未落库）。
这里用临时 DB + 真实 pipeline.ingest（OCR 打桩）验证：副本按字节被识别为自家导出、被动路跳过；
内容不同的新图照常入库；快门路的原图不受影响。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db, pipeline  # noqa: E402
from shotbox import quick_access as qa  # noqa: E402

_SRC = ("com.example.Test", "Test App")


def _img(path, seed):
    im = Image.new("RGB", (240, 160), (250, 250, 250))
    d = ImageDraw.Draw(im)
    for i in range(6):
        d.rectangle([10 + i * 35, 20 + (seed * 7 + i * 13) % 90, 35 + i * 35, 140], fill=(20 * i, 90, 160))
    im.save(path, "PNG")
    return path


class TestExportNoDuplicate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-qa-export-")
        t = Path(self.tmp.name)
        self.old = (config.DB_PATH, config.THUMBS, config.DATA)
        config.DB_PATH = t / "db.sqlite"
        config.THUMBS = t / "thumbs"
        config.DATA = t / "data"
        config.THUMBS.mkdir()
        (config.DATA / "shots").mkdir(parents=True)
        self.desktop = t / "Desktop"
        self.desktop.mkdir()
        db.init()
        pipeline._EXPORTS.clear()
        self.ocr = patch("shotbox.pipeline.ocr.ocr_image", return_value=("订单 12345 已发货", 0.9))
        self.ocr.start()

    def tearDown(self):
        self.ocr.stop()
        pipeline._EXPORTS.clear()
        config.DB_PATH, config.THUMBS, config.DATA = self.old
        self.tmp.cleanup()

    def _count(self):
        return db.stats()["total"]

    def test_save_to_desktop_after_ingest(self):
        shot = _img(str(config.DATA / "shots" / "shot_1.png"), 1)
        self.assertIsNotNone(pipeline.ingest(shot, route="shutter", source_app=_SRC))
        with patch.dict(os.environ, {"HOME": self.tmp.name}):
            dest = qa.save_to_desktop(shot, epoch=1791116132.0)
        self.assertEqual(os.path.dirname(dest), str(self.desktop))
        self.assertTrue(os.path.basename(dest).startswith("Shotbox 2026-10-04 "))
        # watcher 看到桌面新文件 → 被动路入库：跳过
        self.assertIsNone(pipeline.ingest(dest, route="file", source_app=_SRC))
        self.assertEqual(self._count(), 1)

    def test_save_before_original_ingest_no_race(self):
        """截完立刻存到桌面：原图还没入库。副本先被 watcher 处理也不会多出一条，原图照常入库。"""
        shot = _img(str(config.DATA / "shots" / "shot_2.png"), 2)
        dest = qa.export_copy(shot, str(self.desktop), 1791116132.0)
        self.assertIsNone(pipeline.ingest(dest, route="file", source_app=_SRC))
        self.assertIsNotNone(pipeline.ingest(shot, route="shutter", source_app=_SRC))
        self.assertEqual(self._count(), 1)

    def test_drag_export_lands_in_data_and_is_registered(self):
        shot = _img(str(config.DATA / "shots" / "shot_3.png"), 3)
        dest = qa.export_for_drag(shot, 1791116132.0)
        self.assertEqual(os.path.dirname(dest), str(config.DATA / "exports"))
        self.assertTrue(pipeline.is_own_export(dest))
        # 访达把它拷到桌面（字节相同）→ 被动路跳过
        dropped = str(self.desktop / os.path.basename(dest))
        Path(dropped).write_bytes(Path(dest).read_bytes())
        self.assertIsNone(pipeline.ingest(dropped, route="file", source_app=_SRC))

    def test_different_image_still_ingested(self):
        shot = _img(str(config.DATA / "shots" / "shot_4.png"), 4)
        qa.export_copy(shot, str(self.desktop), 1791116132.0)
        other = _img(str(self.desktop / "Screenshot other.png"), 9)
        self.assertIsNotNone(pipeline.ingest(other, route="file", source_app=_SRC))

    def test_registration_expires(self):
        shot = _img(str(config.DATA / "shots" / "shot_5.png"), 5)
        pipeline.note_export(shot, now=1000.0)
        self.assertTrue(pipeline.is_own_export(shot, now=1000.0 + pipeline.EXPORT_TTL - 1))
        self.assertFalse(pipeline.is_own_export(shot, now=1000.0 + pipeline.EXPORT_TTL + 1))

    def test_name_collision_gets_suffix(self):
        shot = _img(str(config.DATA / "shots" / "shot_6.png"), 6)
        a = qa.export_copy(shot, str(self.desktop), 1791116132.0)
        b = qa.export_copy(shot, str(self.desktop), 1791116132.0)
        self.assertNotEqual(a, b)
        self.assertTrue(b.endswith(" 2.png"))

    def test_clipboard_route_skips_shutter_copy(self):
        """开了「剪贴板图片收录」：快门复制到剪贴板的那份 PNG（同字节）被剪贴板路看到 → 跳过，
        即使快门路还没入库完（竞态），一次截图也只有一条记录。"""
        shot = _img(str(config.DATA / "shots" / "shot_7.png"), 7)
        pipeline.note_export(shot)                       # finish_capture 在复制前登记
        clip_dir = config.DATA / "clipboard"
        clip_dir.mkdir()
        clip = str(clip_dir / "clip_1.png")
        Path(clip).write_bytes(Path(shot).read_bytes())  # 剪贴板路写下的是原字节
        self.assertIsNone(pipeline.ingest(clip, route="clipboard", source_app=_SRC))
        self.assertIsNotNone(pipeline.ingest(shot, route="shutter", source_app=_SRC))
        self.assertEqual(self._count(), 1)

    def test_clipboard_route_other_image_still_ingested(self):
        shot = _img(str(config.DATA / "shots" / "shot_8.png"), 8)
        pipeline.note_export(shot)
        clip = _img(str(config.DATA / "clip_other.png"), 11)
        self.assertIsNotNone(pipeline.ingest(clip, route="clipboard", source_app=_SRC))


class TestPreExport(unittest.TestCase):
    """拖出用副本的后台预导出（2026-10-04 复核 LOW-8）：拖拽开始时不在主线程算 sha256 / 复制大文件；
    没完成时同步兜底；没交给拖拽的副本收起时删掉；exports/ 按 7 天清理。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-preexport-")
        self.dir = Path(self.tmp.name)
        self.src = str(self.dir / "src.png")
        Path(self.src).write_bytes(b"png-bytes")
        self.n = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _export(self, src, epoch):
        self.n += 1
        dest = str(self.dir / ("copy%d.png" % self.n))
        Path(dest).write_bytes(Path(src).read_bytes())
        return dest

    def _wait(self, pre):
        for _ in range(200):
            if pre.state not in ("idle", "running"):
                return
            time.sleep(0.01)

    def test_ready_copy_is_handed_and_kept(self):
        pre = qa.PreExport(self.src, 0.0, export=self._export)
        pre.start()
        self._wait(pre)
        p = pre.get()
        self.assertEqual(p, str(self.dir / "copy1.png"))
        self.assertEqual(pre.get(), p, "同一张卡片再拖一次复用同一份")
        pre.discard()
        self.assertTrue(os.path.exists(p), "交给过拖拽的副本不能删（对方 App 可能还引用着）")
        self.assertEqual(self.n, 1)

    def test_unused_copy_deleted_on_discard(self):
        pre = qa.PreExport(self.src, 0.0, export=self._export)
        pre.start()
        self._wait(pre)
        p = pre.path
        self.assertTrue(os.path.exists(p))
        pre.discard()
        self.assertFalse(os.path.exists(p))

    def test_not_ready_falls_back_to_sync_and_orphan_is_removed(self):
        gate = threading.Event()

        def slow(src, epoch):
            gate.wait(5)
            return self._export(src, epoch)
        pre = qa.PreExport(self.src, 0.0, export=slow)
        pre.start()
        threading.Timer(0.05, gate.set).start()      # 同步兜底那次也会等到放行
        p = pre.get()
        self.assertTrue(os.path.exists(p))
        self._wait(pre)
        self.assertEqual(sorted(os.listdir(self.dir)), sorted([os.path.basename(p), "src.png"]),
                         "后台那份没人用，导完自己删；同步兜底那份留着")
        self.assertEqual(pre.get(), p)

    def test_discard_while_running_removes_result(self):
        gate = threading.Event()

        def slow(src, epoch):
            gate.wait(5)
            return self._export(src, epoch)
        pre = qa.PreExport(self.src, 0.0, export=slow)
        pre.start()
        pre.discard()
        gate.set()
        self._wait(pre)
        self.assertEqual(sorted(os.listdir(self.dir)), ["src.png"])

    def test_export_failure_falls_back(self):
        def boom(src, epoch):
            raise OSError("disk full")
        pre = qa.PreExport(self.src, 0.0, export=boom)
        pre.start()
        self._wait(pre)
        self.assertEqual(pre.state, "failed")
        with self.assertRaises(OSError):
            pre.get()

    def test_prune_keeps_a_week(self):
        d = self.dir / "exports"
        d.mkdir()
        old, fresh = d / "old.png", d / "fresh.png"
        old.write_bytes(b"x")
        fresh.write_bytes(b"x")
        t = time.time()
        os.utime(old, (t - 8 * 86400, t - 8 * 86400))
        os.utime(fresh, (t - 2 * 86400, t - 2 * 86400))
        qa._prune_exports(str(d))
        self.assertEqual(sorted(os.listdir(d)), ["fresh.png"])


if __name__ == "__main__":
    unittest.main()
