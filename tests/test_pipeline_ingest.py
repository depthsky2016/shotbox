# -*- coding: utf-8 -*-
"""P1 修复 D5：pipeline.ingest() 端到端——精确去重（同路径二次入库返回 None）与
纯色/空白图丢弃（OCR 无文字 + 图像近均匀时返回 None）。用临时 DATA/DB + PIL 生成
的小图跑真实入库流程；OCR 用 unittest.mock 打桩，避免在测试里加载真实识别模型。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db, pipeline

_SOURCE_APP = ("com.example.Test", "Test App")  # 显式传入，绕开真机 frontmost() 依赖


class TestPipelineIngest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-pipeline-")
        self.old_db_path = config.DB_PATH
        self.old_thumbs = config.THUMBS
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        config.THUMBS = Path(self.tmp.name) / "thumbs"
        config.THUMBS.mkdir(parents=True, exist_ok=True)
        db.init()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        config.THUMBS = self.old_thumbs
        self.tmp.cleanup()

    def _make_image(self, name, color=(255, 0, 0)):
        p = Path(self.tmp.name) / name
        Image.new("RGB", (120, 90), color=color).save(p, "PNG")
        return str(p)

    def test_second_ingest_of_same_path_returns_none(self):
        path = self._make_image("dup.png")
        with patch("shotbox.pipeline.ocr.ocr_image", return_value=("hello world", 0.92)):
            first = pipeline.ingest(path, source_app=_SOURCE_APP)
            second = pipeline.ingest(path, source_app=_SOURCE_APP)
        self.assertIsNotNone(first)
        self.assertIn("id", first)
        self.assertGreater(first["id"], 0)
        self.assertIsNone(second)
        # 库里确实只有一条，不是「插入失败」而是「精确去重跳过」
        rows = db.search("hello", include_low=True)
        self.assertEqual(len(rows), 1)

    def test_blank_solid_color_image_with_no_text_is_dropped(self):
        path = self._make_image("blank.png", color=(255, 255, 255))
        with patch("shotbox.pipeline.ocr.ocr_image", return_value=("", 0.0)):
            rec = pipeline.ingest(path, source_app=_SOURCE_APP)
        self.assertIsNone(rec)
        st = db.stats()
        self.assertEqual(st["total"], 0)

    def test_non_blank_image_with_no_text_is_still_ingested(self):
        # 对照组：同样无文字，但图像不是「近均匀纯色」（此处用不同区域不同色块模拟有内容的截图），
        # 不应被 Drop——证明丢弃判据看的是「图像本身近似空白」，不是单纯「OCR 没识别出字」。
        path = Path(self.tmp.name) / "content.png"
        img = Image.new("RGB", (120, 90), color=(255, 255, 255))
        for x in range(0, 120, 10):
            for y in range(0, 90, 10):
                if (x // 10 + y // 10) % 2 == 0:
                    for dx in range(10):
                        for dy in range(10):
                            if x + dx < 120 and y + dy < 90:
                                img.putpixel((x + dx, y + dy), (0, 0, 0))
        img.save(path, "PNG")
        with patch("shotbox.pipeline.ocr.ocr_image", return_value=("", 0.0)):
            rec = pipeline.ingest(str(path), source_app=_SOURCE_APP)
        self.assertIsNotNone(rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
