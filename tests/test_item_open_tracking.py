# -*- coding: utf-8 -*-
"""P1 修复 D4：找回漏斗打点——GET /api/item/<id>?src= 按白名单上报 item_open，
非法/缺失 src 一律记 browse，绝不发查询词或任何截图内容。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db
from shotbox.web import app


def _record(path_name, title):
    ts = datetime.now(timezone.utc).isoformat()
    return {
        "content_hash": f"hash-{path_name}", "captured_at": ts, "ingested_at": ts,
        "path": f"/tmp/{path_name}.png", "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png", "width": 100, "height": 100,
        "ocr_text": "item open tracking text", "ocr_conf": 0.9,
        "app_bundle": "com.example.Test", "app_name": "Test App",
        "window_title": "", "url": "", "title": title, "tags": "",
        "category": "技术", "engine": "test", "value_grade": "normal",
        "junk_signals": "[]", "junk_score": 0, "state": "saved",
        "capture_route": "file", "collections": "[]",
        "context_source": "test", "url_host": "", "dominant_color": "blue",
    }


class TestItemOpenTracking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-itemopen-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.client = app.test_client()
        self.rid = db.insert(_record("a", "item-open-token"))
        self.assertGreater(self.rid, 0)

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_whitelisted_src_search_is_tracked_verbatim(self):
        with patch("shotbox.web.telemetry.track") as mock_track:
            resp = self.client.get(f"/api/item/{self.rid}?src=search")
        self.assertEqual(resp.status_code, 200)
        mock_track.assert_called_once_with("item_open", extra="search")

    def test_whitelisted_src_collection_is_tracked_verbatim(self):
        with patch("shotbox.web.telemetry.track") as mock_track:
            resp = self.client.get(f"/api/item/{self.rid}?src=collection")
        self.assertEqual(resp.status_code, 200)
        mock_track.assert_called_once_with("item_open", extra="collection")

    def test_unlisted_src_falls_back_to_browse(self):
        with patch("shotbox.web.telemetry.track") as mock_track:
            resp = self.client.get(f"/api/item/{self.rid}?src=totally-made-up")
        self.assertEqual(resp.status_code, 200)
        mock_track.assert_called_once_with("item_open", extra="browse")

    def test_missing_src_falls_back_to_browse(self):
        with patch("shotbox.web.telemetry.track") as mock_track:
            resp = self.client.get(f"/api/item/{self.rid}")
        self.assertEqual(resp.status_code, 200)
        mock_track.assert_called_once_with("item_open", extra="browse")

    def test_search_query_text_never_leaks_into_tracked_extra(self):
        # src 不慎被塞进查询词本身也不该被当合法枚举放行——防御性验证白名单确实生效。
        with patch("shotbox.web.telemetry.track") as mock_track:
            self.client.get(f"/api/item/{self.rid}", query_string={"src": "把整段查询词塞进来"})
        mock_track.assert_called_once_with("item_open", extra="browse")

    def test_item_not_found_does_not_track(self):
        with patch("shotbox.web.telemetry.track") as mock_track:
            resp = self.client.get("/api/item/999999?src=search")
        self.assertEqual(resp.status_code, 404)
        mock_track.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
