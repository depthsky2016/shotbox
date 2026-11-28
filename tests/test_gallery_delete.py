# -*- coding: utf-8 -*-
"""图库删除（2026-10-09）：删除进回收站可撤销、彻底删除后扫描不再收录、删掉的截图对 AI 不可见、页面有删除入口。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import ai_context, clipboard_store, config, db
from shotbox.web import app


class TestGalleryDelete(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-del-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        clipboard_store.init()
        ai_context.init()
        self.web = app.test_client()
        # 「用户目录」里的原图（被动收录的那种）：真实存在的文件，不在 config.DATA 下
        self.user_file = Path(self.tmp.name) / "Desktop" / "截屏 敏感.png"
        self.user_file.parent.mkdir()
        self.user_file.write_bytes(b"\x89PNG fake")
        self.sid = db.insert(self.record(str(self.user_file), "银行卡截图"))
        self.event = ai_context.record_input("screenshot", self.sid, title="银行卡截图", source="Test App")

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def record(self, path, title):
        ts = datetime.now(timezone.utc).isoformat()
        return {
            "content_hash": "hash-" + title, "captured_at": ts, "ingested_at": ts,
            "path": path, "thumb_path": path + ".jpg", "fmt": "png", "width": 10, "height": 10,
            "ocr_text": "6222 0000 1111 2222", "ocr_conf": 0.9, "app_bundle": "x", "app_name": "Test App",
            "window_title": "", "url": "", "title": title, "tags": "", "category": "其他", "engine": "t",
            "value_grade": "normal", "junk_signals": "[]", "junk_score": 0, "state": "saved",
            "capture_route": "file", "collections": "[]", "context_source": "none", "url_host": "",
            "dominant_color": "gray",
        }

    def ids_in_list(self):
        return [i["id"] for i in self.web.get("/api/items").get_json()["items"]]

    def test_delete_goes_to_recycle_and_undo_restores(self):
        r = self.web.post("/api/trash-action", json={"ids": [self.sid], "action": "clean"}).get_json()
        self.assertTrue(r["ok"])
        self.assertNotIn(self.sid, self.ids_in_list())
        self.assertEqual([i["id"] for i in self.web.get("/api/recycle").get_json()["items"]], [self.sid])
        self.web.post("/api/recycle-action", json={"ids": [self.sid], "action": "restore"})
        self.assertIn(self.sid, self.ids_in_list())

    def test_purge_keeps_user_file_but_never_reimports(self):
        self.web.post("/api/recycle-action", json={"ids": [self.sid], "action": "purge"})
        self.assertIsNone(db.get(self.sid))
        self.assertTrue(self.user_file.exists(), "用户目录原图不应被删")
        c = db.conn()
        try:
            self.assertTrue(db.exists_path(c, str(self.user_file)), "彻底删除后扫描不应再收录同一文件")
            # 同一路径出现了新文件（mtime 变了）→ 照常收录
            os.utime(self.user_file, (1_000_000_000, 1_000_000_000))
            self.assertFalse(db.exists_path(c, str(self.user_file)))
        finally:
            c.close()

    def test_deleted_shot_hidden_from_ai(self):
        client = ai_context.create_client("t", ["context.inbox.read", "context.detail.read"])
        client = ai_context.authenticate(client["token"])
        db.recycle_ids([self.sid])
        with self.assertRaises(LookupError):
            ai_context.get_item(client, "screenshot", self.sid)
        ev = ai_context.inbox(client)["events"]
        self.assertEqual(ev[0]["summary"]["title"], "")
        self.assertTrue(ev[0]["summary"]["deleted"])

    def test_page_has_delete_entries(self):
        html = self.web.get("/").get_data(as_text=True)
        for needle in ('class="cdel"', 'id="ddel"', "openCmenu(", "立即彻底删除", "已移到回收站"):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main()
