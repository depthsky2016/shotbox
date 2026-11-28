# -*- coding: utf-8 -*-
"""多选复制文字（0.11.0）：/api/copy-text 接受 ids，按所选顺序合并每张图里的文字，空行分隔；没有文字的跳过。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db
from shotbox.web import app


class TestCopyTextIds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-ct-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.web = app.test_client()
        self.a = db.insert(self.record("a", "第一张的文字"))
        self.b = db.insert(self.record("b", ""))
        self.c = db.insert(self.record("c", "第三张的文字"))

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def record(self, name, ocr):
        ts = datetime.now(timezone.utc).isoformat()
        return {
            "content_hash": "h-" + name, "captured_at": ts, "ingested_at": ts,
            "path": "/tmp/%s.png" % name, "thumb_path": "/tmp/%s.jpg" % name, "fmt": "png", "width": 10, "height": 10,
            "ocr_text": ocr, "ocr_conf": 0.9, "app_bundle": "x", "app_name": "Test App",
            "window_title": "", "url": "", "title": name, "tags": "", "category": "其他", "engine": "t",
            "value_grade": "normal", "junk_signals": "[]", "junk_score": 0, "state": "saved",
            "capture_route": "file", "collections": "[]", "context_source": "none", "url_host": "",
            "dominant_color": "gray",
        }

    def test_ids_merge_in_given_order_and_skip_empty(self):
        with mock.patch("shotbox.web.actions.copy_text", return_value=True) as ct:
            r = self.web.post("/api/copy-text", json={"ids": [self.c, self.b, self.a]}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["n"], 2)
        ct.assert_called_once_with("第三张的文字\n\n第一张的文字")

    def test_ids_without_any_text_is_not_ok(self):
        with mock.patch("shotbox.web.actions.copy_text", return_value=True) as ct:
            r = self.web.post("/api/copy-text", json={"ids": [self.b]}).get_json()
        self.assertFalse(r["ok"])
        ct.assert_not_called()

    def test_single_id_still_works(self):
        with mock.patch("shotbox.web.actions.copy_text", return_value=True) as ct:
            r = self.web.post("/api/copy-text", json={"id": self.a}).get_json()
        self.assertTrue(r["ok"])
        ct.assert_called_once_with("第一张的文字")

    def test_junk_ids_ignored(self):
        with mock.patch("shotbox.web.actions.copy_text", return_value=True):
            r = self.web.post("/api/copy-text", json={"ids": ["x", None, self.a]}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["n"], 1)


if __name__ == "__main__":
    unittest.main()
