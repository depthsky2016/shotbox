# -*- coding: utf-8 -*-
"""P1 修复 D5：db.search() 的字段覆盖 + 已知分页缺口固化。

① ocr_text / tags / app_name / category 四个字段各自独立能被 q 命中。
② 已知缺口（盘点 §三 3.1 第 8 项）：search() 默认 limit=500 且调用方（web.py /api/items）
   从不传更大 limit、也没有游标分页——超过 500 条时是静默截断，不是「没有更多结果」。
   这里先把现状固化成测试，真正的分页/游标方案留给该条目专门排期，不在本次 P1 范围内。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db


def _record(path_name, **overrides):
    ts = datetime.now(timezone.utc).isoformat()
    rec = {
        "content_hash": f"hash-{path_name}", "captured_at": ts, "ingested_at": ts,
        "path": f"/tmp/{path_name}.png", "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png", "width": 100, "height": 100,
        "ocr_text": "generic ocr text", "ocr_conf": 0.9,
        "app_bundle": "com.example.Generic", "app_name": "Generic App",
        "window_title": "", "url": "", "title": "generic title", "tags": "generic-tag",
        "category": "generic-category", "engine": "test", "value_grade": "normal",
        "junk_signals": "[]", "junk_score": 0, "state": "saved",
        "capture_route": "file", "collections": "[]",
        "context_source": "test", "url_host": "", "dominant_color": "gray",
    }
    rec.update(overrides)
    return rec


class TestDbSearchFieldCoverage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-searchfields-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_search_matches_ocr_text_field(self):
        rid = db.insert(_record("a", ocr_text="OCR-UNIQUE-MARKER-1 正文内容"))
        rows = db.search("OCR-UNIQUE-MARKER-1")
        self.assertEqual([r["id"] for r in rows], [rid])

    def test_search_matches_tags_field(self):
        rid = db.insert(_record("b", tags="TAG-UNIQUE-MARKER-2"))
        rows = db.search("TAG-UNIQUE-MARKER-2")
        self.assertEqual([r["id"] for r in rows], [rid])

    def test_search_matches_app_name_field(self):
        rid = db.insert(_record("c", app_name="APP-UNIQUE-MARKER-3"))
        rows = db.search("APP-UNIQUE-MARKER-3")
        self.assertEqual([r["id"] for r in rows], [rid])

    def test_search_matches_category_field(self):
        rid = db.insert(_record("d", category="CATEGORY-UNIQUE-MARKER-4"))
        rows = db.search("CATEGORY-UNIQUE-MARKER-4")
        self.assertEqual([r["id"] for r in rows], [rid])

    def test_search_does_not_cross_match_unrelated_marker(self):
        # 四条各带一个只出现在“自己”字段里的 marker，交叉查询任一 marker 都只应命中那一条。
        rid_ocr = db.insert(_record("e1", ocr_text="CROSSCHECK-OCR"))
        rid_tag = db.insert(_record("e2", tags="CROSSCHECK-TAG"))
        self.assertEqual([r["id"] for r in db.search("CROSSCHECK-OCR")], [rid_ocr])
        self.assertEqual([r["id"] for r in db.search("CROSSCHECK-TAG")], [rid_tag])


class TestDbSearchPaginationGap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-searchpaging-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_default_limit_silently_caps_results_at_500(self):
        total = 505
        for i in range(total):
            db.insert(_record(f"pg-{i}", title=f"pagination-gap-item-{i}"))
        # 已知缺口：q="" 不带任何过滤条件时，仍然只返回默认 limit=500 条，
        # 另外 5 条不是「不存在」而是被静默截断——调用方（/api/items）目前无从得知还有更多。
        rows = db.search(q="")
        self.assertEqual(len(rows), 500)
        # 显式传大 limit 能拿全量，证明数据确实都在，只是默认参数把它们截断了
        rows_full = db.search(q="", limit=total + 10)
        self.assertEqual(len(rows_full), total)


if __name__ == "__main__":
    unittest.main(verbosity=2)
