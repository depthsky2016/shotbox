# -*- coding: utf-8 -*-
"""Isolated regression tests for Shotbox Personal Input Layer."""
from __future__ import annotations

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


class TestAiPersonalInputLayer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-ai-context-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        clipboard_store.init()
        ai_context.init()
        self.web = app.test_client()
        self.shot_id = db.insert(self.record("initial", "Initial screenshot"))
        self.event_id = ai_context.record_input(
            "screenshot", self.shot_id, title="Initial screenshot", source="Test App"
        )
        self.scopes = [
            "context.inbox.read",
            "context.search",
            "context.detail.read",
            "context.manage.apply",
            "context.manage.auto",
        ]
        self.pairing = ai_context.create_client("Regression AI", self.scopes)
        self.headers = {"Authorization": "Bearer " + self.pairing["token"]}

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def record(self, path_name, title):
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
            "ocr_text": "private text used only for explicit item detail",
            "ocr_conf": 0.99,
            "app_bundle": "com.example.Test",
            "app_name": "Test App",
            "window_title": "Test Window",
            "url": "",
            "title": title,
            "tags": "[]",
            "category": "",
            "engine": "test",
            "value_grade": "normal",
            "junk_signals": "[]",
            "junk_score": 0,
            "state": "saved",
            "capture_route": "file",
            "collections": "[]",
            "context_source": "test",
            "url_host": "",
            "dominant_color": "blue",
        }

    def test_context_api_requires_bearer_and_blocks_untrusted_browser_origin(self):
        missing = self.web.get("/context/v1/manifest")
        self.assertEqual(missing.status_code, 403)

        hostile = self.web.get(
            "/context/v1/manifest",
            headers={**self.headers, "Origin": "https://evil.example"},
        )
        self.assertEqual(hostile.status_code, 403)

        manifest = self.web.get("/context/v1/manifest", headers=self.headers)
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest.get_json()["api_version"], "v1")
        self.assertNotIn("token", manifest.get_json())

    def test_incremental_inbox_detail_automatic_management_and_undo(self):
        inbox = self.web.get("/context/v1/inbox?cursor=0", headers=self.headers)
        self.assertEqual(inbox.status_code, 200)
        event = inbox.get_json()["events"][0]
        self.assertEqual(event["cursor"], self.event_id)
        self.assertNotIn("ocr_text", event["summary"])

        detail = self.web.get(
            f"/context/v1/items/screenshot/{self.shot_id}", headers=self.headers
        )
        self.assertEqual(detail.status_code, 200)
        self.assertIn("private text", detail.get_json()["ocr_text"])

        apply = self.web.post(
            "/context/v1/operations",
            headers=self.headers,
            json={
                "target_type": "screenshot",
                "target_id": self.shot_id,
                "action": "add_tags",
                "values": {"tags": ["project", "review"]},
                "event_cursor": self.event_id,
                "automatic": True,
                "reason": "new input belongs to the project review set",
            },
        )
        self.assertEqual(apply.status_code, 200)
        operation = apply.get_json()["operation_id"]
        row = db.get(self.shot_id)
        self.assertEqual(ai_context._load_json(row["tags"], []), ["project", "review"])

        undo = self.web.post(
            f"/context/v1/operations/{operation}/undo", headers=self.headers
        )
        self.assertEqual(undo.status_code, 200)
        self.assertEqual(ai_context._load_json(db.get(self.shot_id)["tags"], []), [])

    def test_automatic_management_rejects_wrong_event_and_client_revocation(self):
        wrong_event = self.web.post(
            "/context/v1/operations",
            headers=self.headers,
            json={
                "target_type": "screenshot",
                "target_id": self.shot_id,
                "action": "set_category",
                "values": {"category": "work"},
                "event_cursor": self.event_id + 100,
                "automatic": True,
            },
        )
        self.assertEqual(wrong_event.status_code, 400)
        self.assertTrue(ai_context.revoke_client(self.pairing["id"]))
        denied = self.web.get("/context/v1/inbox", headers=self.headers)
        self.assertEqual(denied.status_code, 403)

    def test_sensitive_clip_needs_extra_scope(self):
        clip_id = clipboard_store.add_clip(kind="text", content="secret note", sensitive=True)
        event_id = ai_context.record_input("clip", clip_id, title="secret note", source="Test App")
        inbox = self.web.get(f"/context/v1/inbox?cursor={event_id - 1}", headers=self.headers)
        self.assertEqual(inbox.status_code, 200)
        self.assertEqual(inbox.get_json()["events"][0]["summary"]["title"], "Sensitive clipboard item")
        denied = self.web.get(f"/context/v1/items/clip/{clip_id}", headers=self.headers)
        self.assertEqual(denied.status_code, 403)

        privileged = ai_context.create_client(
            "Sensitive-capable AI",
            ["context.detail.read", "context.sensitive.read"],
        )
        ok = self.web.get(
            f"/context/v1/items/clip/{clip_id}",
            headers={"Authorization": "Bearer " + privileged["token"]},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["content"], "secret note")

    def test_in_app_ai_settings_overview_pair_and_revoke(self):
        overview = self.web.get("/api/ai/overview")
        self.assertEqual(overview.status_code, 200)
        payload = overview.get_json()
        self.assertTrue(payload["ok"])
        self.assertIn("context.manage.auto", [scope["key"] for scope in payload["scopes"]])
        self.assertIn("context.manage.auto", payload["default_scopes"])

        pair = self.web.post(
            "/api/ai/pair",
            json={
                "name": "Settings Regression AI",
                "scopes": ["context.inbox.read", "context.search", "context.manage.apply"],
            },
        )
        self.assertEqual(pair.status_code, 200)
        created = pair.get_json()
        self.assertTrue(created["ok"])
        self.assertIn("token", created)
        self.assertEqual(created["http"]["base_url"], "http://127.0.0.1:5176/context/v1")
        self.assertIn("command", created["mcp"])

        clients = self.web.get("/api/ai/overview").get_json()["clients"]
        listed = next(client for client in clients if client["id"] == created["client"]["id"])
        self.assertNotIn("token", listed)
        self.assertIsNone(listed["revoked_at"])

        revoked = self.web.post(f"/api/ai/clients/{listed['id']}/revoke")
        self.assertEqual(revoked.status_code, 200)
        self.assertTrue(revoked.get_json()["ok"])
        missing = self.web.post(f"/api/ai/clients/{listed['id']}/revoke")
        self.assertEqual(missing.status_code, 404)

    def test_ai_settings_are_discoverable_in_main_ui(self):
        from shotbox.web import SPA_HTML

        self.assertIn('id="btnAI"', SPA_HTML)
        self.assertIn("连接 AI", SPA_HTML)
        # 设置中心已搬到独立窗口（shotbox/ui/settings）：主窗口的「连接 AI」只负责打开它并跳到 AI 接入分组
        self.assertIn("/api/settings-window/open", SPA_HTML)
        self.assertIn("showSettingsWin('ai')", SPA_HTML)

    def test_mcp_adapter_imports_without_leaking_token_parameters(self):
        from shotbox.ai_mcp import mcp

        self.assertEqual(mcp.name, "Shotbox Personal Input")
        self.assertNotIn("SHOTBOX_CONTEXT_TOKEN", str(mcp))


if __name__ == "__main__":
    unittest.main(verbosity=2)
