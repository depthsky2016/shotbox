# -*- coding: utf-8 -*-
"""Retrieval Reliability 0.9：临时 SQLite 上的 DB 与 Web 冒烟测试。"""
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
from shotbox.web import app


class TestDatabaseAndWebSmoke(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-rr09-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.client = app.test_client()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def record(self, path_name, title, grade="normal"):
        timestamp = datetime.now(timezone.utc).isoformat()
        return {
            "content_hash": f"hash-{path_name}",
            "captured_at": timestamp,
            "ingested_at": timestamp,
            "path": f"/tmp/{path_name}.png",
            "thumb_path": f"/tmp/{path_name}.jpg",
            "fmt": "png",
            "width": 120,
            "height": 80,
            "ocr_text": "indexed searchable text",
            "ocr_conf": 0.99,
            "app_bundle": "com.example.Test",
            "app_name": "Test App",
            "window_title": "Test Window",
            "url": "",
            "title": title,
            "tags": "test, searchable",
            "category": "技术",
            "engine": "test",
            "value_grade": grade,
            "junk_signals": "[]",
            "junk_score": 0,
            "state": "saved",
            "capture_route": "file",
            "collections": "[]",
            "context_source": "test",
            "url_host": "",
            "dominant_color": "blue",
        }

    def test_database_search_respects_low_value_visibility(self):
        normal_id = db.insert(self.record("normal", "normal-search-token"))
        low_id = db.insert(self.record("low", "low-search-token", grade="low"))
        self.assertGreater(normal_id, 0)
        self.assertGreater(low_id, 0)

        default_rows = db.search("normal-search-token")
        self.assertEqual([row["id"] for row in default_rows], [normal_id])
        self.assertEqual(db.search("low-search-token"), [])
        inclusive_rows = db.search("low-search-token", include_low=True)
        self.assertEqual([row["id"] for row in inclusive_rows], [low_id])

    def test_web_health_and_items_api_use_isolated_database(self):
        normal_id = db.insert(self.record("api", "api-search-token"))
        self.assertGreater(normal_id, 0)

        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_data(as_text=True), "ok")

        response = self.client.get("/api/items?q=api-search-token")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["id"], normal_id)
        self.assertEqual(payload["items"][0]["title"], "api-search-token")


if __name__ == "__main__":
    unittest.main(verbosity=2)
