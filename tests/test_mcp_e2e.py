# -*- coding: utf-8 -*-
"""Real MCP client end-to-end regression test (WS-E).

Drives an isolated Shotbox instance (own temp HOME/DB/port, never the real
running app) with the official MCP Python SDK's stdio client talking to a
real `python -m shotbox.ai_mcp` OS subprocess, paired through the real Flask
HTTP `/api/ai/pair` route. This formalizes the loop described in
docs/ai-input-layer.md / docs/ai-plugin-contract.md:

  页面配对 -> 粘贴配置 -> 新增输入 -> AI 读到 -> 自动整理 -> 最后访问更新 -> 撤销

Full narrative report (commands, matrix, findings) lives in
docs/metrics/2026-09-03-0.9-mcp-e2e.md.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import ai_context, clipboard_store, config, db
from shotbox import web as shotbox_web

from mcp import StdioServerParameters
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = sorted([
    "shotbox_today_inbox",
    "shotbox_changes_since",
    "shotbox_search",
    "shotbox_get_item",
    "shotbox_apply_management",
    "shotbox_undo_management",
])


def _free_port() -> int:
    """Pick an OS-assigned free loopback port so we never collide with the
    real running Shotbox.app (port 5176)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _record(path_name: str, title: str, ocr_text: str) -> dict:
    ts = datetime.now(timezone.utc).isoformat()
    return {
        "content_hash": f"hash-{path_name}",
        "captured_at": ts,
        "ingested_at": ts,
        "path": f"/tmp/{path_name}.png",
        "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png",
        "width": 120,
        "height": 80,
        "ocr_text": ocr_text,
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


def _http_json(method: str, url: str, payload: dict | None = None, token: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, (json.loads(body) if body else {})


class TestMcpRealClientEndToEnd(unittest.IsolatedAsyncioTestCase):
    """Each test gets its own isolated HTTP server (real TCP socket, real
    Flask app) and spawns its own real `shotbox.ai_mcp` subprocess — no
    mocking of the MCP protocol, the HTTP routes, or the SQLite state."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-mcp-e2e-")
        self.tmp_home = Path(self.tmp.name) / "home"
        self.data_dir = self.tmp_home / "Library" / "Application Support" / "Shotbox"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Same isolation technique as tests/test_ai_context.py, extended to
        # also cover WEB_PORT (real socket) and the subprocess's own HOME
        # (shotbox.config recomputes DATA/DB_PATH from Path.home() at import
        # time in the child interpreter, so both processes must agree on it).
        self._old_config = {
            "DATA": config.DATA,
            "DB_PATH": config.DB_PATH,
            "THUMBS": config.THUMBS,
            "CONFIG_PATH": config.CONFIG_PATH,
            "WEB_PORT": config.WEB_PORT,
        }
        config.DATA = self.data_dir
        config.DB_PATH = self.data_dir / "shotbox.db"
        config.THUMBS = self.data_dir / "thumbs"
        config.CONFIG_PATH = self.data_dir / "config.json"
        config.THUMBS.mkdir(parents=True, exist_ok=True)
        self.port = _free_port()
        config.WEB_PORT = self.port
        self.base_url = f"http://127.0.0.1:{self.port}"

        db.init()
        clipboard_store.init()
        ai_context.init()

        self.shot_id = db.insert(_record(
            "s1", "会议纪要草稿", "项目 Aurora 里程碑评审 会议纪要 关键行动项"
        ))
        self.event_id = ai_context.record_input(
            "screenshot", self.shot_id, title="会议纪要草稿", source="Test App"
        )
        self.other_shot_id = db.insert(_record("s2", "无关截图", "今天天气不错"))
        ai_context.record_input(
            "screenshot", self.other_shot_id, title="无关截图", source="Test App"
        )

        # Real werkzeug server (same factory run_web() uses internally) bound
        # to a real loopback socket in a background thread — a genuine HTTP
        # peer for /api/ai/pair, /api/ai/overview, /context/v1/*.
        from werkzeug.serving import make_server
        self.srv = make_server(config.WEB_HOST, self.port, shotbox_web.app, threaded=True)
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv_thread.join(timeout=5)
        config.DATA = self._old_config["DATA"]
        config.DB_PATH = self._old_config["DB_PATH"]
        config.THUMBS = self._old_config["THUMBS"]
        config.CONFIG_PATH = self._old_config["CONFIG_PATH"]
        config.WEB_PORT = self._old_config["WEB_PORT"]
        self.tmp.cleanup()

    def _pair(self, name: str, scopes: list[str]) -> dict:
        status, paired = _http_json(
            "POST", self.base_url + "/api/ai/pair", {"name": name, "scopes": scopes}
        )
        self.assertEqual(status, 200, paired)
        self.assertTrue(paired["ok"], paired)
        return paired

    def _stdio_params(self, token: str) -> StdioServerParameters:
        env = dict(os.environ)
        env["HOME"] = str(self.tmp_home)
        env["SHOTBOX_CONTEXT_TOKEN"] = token
        return StdioServerParameters(
            command=sys.executable, args=["-m", "shotbox.ai_mcp"], cwd=str(ROOT), env=env,
        )

    async def test_pair_paste_ingest_read_manage_undo_revoke_lifecycle(self):
        """页面配对 -> 粘贴配置 -> 新增输入 -> AI 读到 -> 自动整理 -> 最后访问更新 -> 撤销。"""
        status, overview_before = _http_json("GET", self.base_url + "/api/ai/overview")
        self.assertEqual(status, 200)
        self.assertNotIn("token", json.dumps(overview_before))  # pairing route never leaks a token via listing

        paired = self._pair("e2e-real-client", [
            "context.inbox.read", "context.search", "context.detail.read",
            "context.manage.apply", "context.manage.auto",
        ])
        token = paired["token"]
        client_id = paired["client"]["id"]
        self.assertEqual(paired["http"]["base_url"], f"http://127.0.0.1:{self.port}/context/v1")
        self.assertIn("command", paired["mcp"])

        clients = _http_json("GET", self.base_url + "/api/ai/overview")[1]["clients"]
        me = next(c for c in clients if c["id"] == client_id)
        self.assertIsNone(me["last_used_at"])

        params = self._stdio_params(token)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init_result = await session.initialize()
                self.assertEqual(init_result.server_info.name, "Shotbox Personal Input")

                tools = await session.list_tools()
                self.assertEqual(sorted(t.name for t in tools.tools), EXPECTED_TOOLS)

                inbox = await session.call_tool("shotbox_today_inbox", {"limit": 50})
                self.assertFalse(inbox.is_error, inbox.content)
                self.assertEqual(inbox.structured_content["events"][0]["cursor"], self.event_id)

                search = await session.call_tool("shotbox_search", {"query": "Aurora"})
                self.assertFalse(search.is_error, search.content)
                found_ids = [item["id"] for item in search.structured_content["items"]]
                self.assertIn(self.shot_id, found_ids)
                self.assertNotIn(self.other_shot_id, found_ids)

                detail = await session.call_tool(
                    "shotbox_get_item", {"item_type": "screenshot", "item_id": self.shot_id}
                )
                self.assertFalse(detail.is_error, detail.content)
                self.assertIn("ocr_text", detail.structured_content)
                # No context.image.read scope was granted -> no local file path leaks out.
                self.assertNotIn("image_path", detail.structured_content)

                apply = await session.call_tool(
                    "shotbox_apply_management",
                    {
                        "target_type": "screenshot", "target_id": self.shot_id,
                        "action": "add_tags", "values": {"tags": ["项目评审"]},
                        "reason": "e2e regression", "event_cursor": self.event_id,
                        "automatic": True,
                    },
                )
                self.assertFalse(apply.is_error, apply.content)
                operation_id = apply.structured_content["operation_id"]

                # Confirm the write is visible through the *other* transport
                # too (real HTTP context API) -- same db file, both adapters.
                status, item = _http_json(
                    "GET",
                    self.base_url + f"/context/v1/items/screenshot/{self.shot_id}",
                    token=token,
                )
                self.assertEqual(status, 200)
                self.assertEqual(item["tags"], ["项目评审"])

                undo = await session.call_tool(
                    "shotbox_undo_management", {"operation_id": operation_id}
                )
                self.assertFalse(undo.is_error, undo.content)
                self.assertEqual(ai_context._load_json(db.get(self.shot_id)["tags"], None), [])

                # MCP tool calls authenticate through the same ai_context.authenticate()
                # path as HTTP, so last_used_at must now be populated for this client.
                clients_after = _http_json("GET", self.base_url + "/api/ai/overview")[1]["clients"]
                me_after = next(c for c in clients_after if c["id"] == client_id)
                self.assertIsNotNone(me_after["last_used_at"])

                status, revoked = _http_json(
                    "POST", self.base_url + f"/api/ai/clients/{client_id}/revoke"
                )
                self.assertEqual(status, 200)
                self.assertTrue(revoked["ok"])

                # Revocation must be enforced per-call (ai_mcp._client() re-
                # authenticates on every tool invocation), so this *same*,
                # still-open stdio session must be cut off on its very next
                # call -- not just newly-started sessions. Verifies the
                # settings UI's "immediate revoke" claim (docs/ai-settings-ux.md).
                same_session_after_revoke = await session.call_tool(
                    "shotbox_search", {"query": "Aurora"}
                )
                self.assertTrue(same_session_after_revoke.is_error)

        # A brand new process launched with the now-revoked token must also
        # be refused (covers a client that restarts after being revoked).
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                blocked = await session.call_tool("shotbox_search", {"query": "Aurora"})
                self.assertTrue(blocked.is_error)

    async def test_scope_enforcement_blocks_undeclared_tool_capabilities(self):
        """Search-only 客户端可以搜索，但读正文和整理都必须被拒绝（最小授权边界）。"""
        paired = self._pair("e2e-search-only-client", ["context.search"])
        token = paired["token"]

        async with stdio_client(self._stdio_params(token)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                search = await session.call_tool("shotbox_search", {"query": "Aurora"})
                self.assertFalse(search.is_error, search.content)

                detail = await session.call_tool(
                    "shotbox_get_item", {"item_type": "screenshot", "item_id": self.shot_id}
                )
                self.assertTrue(detail.is_error)

                manage = await session.call_tool(
                    "shotbox_apply_management",
                    {
                        "target_type": "screenshot", "target_id": self.shot_id,
                        "action": "add_tags", "values": {"tags": ["x"]},
                    },
                )
                self.assertTrue(manage.is_error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
