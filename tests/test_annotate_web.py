# -*- coding: utf-8 -*-
"""标注编辑器的 HTTP 面：/annotate、/annotate/image 授权，/api/annotate-save 各 action 分发。

原生动作（剪贴板 / 钉图 / 卡片提示 / 保存面板 / 关窗 / 入库）全部换成记录桩，不碰系统剪贴板与屏幕。
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox  # noqa: E402
from shotbox import annotate_page, config, db, web  # noqa: E402
from shotbox.web import app  # noqa: E402


def _png(w=40, h=30, dpi=None):
    from PIL import Image
    buf = io.BytesIO()
    kw = {"dpi": (dpi, dpi)} if dpi else {}
    Image.new("RGB", (w, h), "#3456E8").save(buf, "PNG", **kw)
    return buf.getvalue()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-annotate-")
        self.old = (config.DB_PATH, config.DATA)
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        config.DATA = Path(self.tmp.name) / "data"
        (config.DATA / "shots").mkdir(parents=True)
        db.init()
        self.client = app.test_client()
        self.host = {"Host": "127.0.0.1:%d" % config.WEB_PORT}
        self.img = config.DATA / "shots" / "shot_2x.png"
        self.img.write_bytes(_png(400, 300, dpi=144))

    def tearDown(self):
        config.DB_PATH, config.DATA = self.old
        self.tmp.cleanup()


class TestAnnotateRoutes(_Base):
    def test_page_authorized_200_without_inline_image(self):
        r = self.client.get("/annotate", query_string={"path": str(self.img), "eid": "e7"}, headers=self.host)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertNotIn("data:image", html)          # 不再 base64 内嵌原图
        self.assertIn("/annotate/image?", html)
        boot = json.loads(html.split("const BOOT=", 1)[1].split(";\n", 1)[0])
        self.assertEqual((boot["w"], boot["h"], boot["scale"], boot["dpi"]), (400, 300, 2, 144))
        self.assertEqual(boot["eid"], "e7")
        self.assertEqual(boot["name"], "shot_2x.png")

    def test_page_unauthorized_403(self):
        r = self.client.get("/annotate", query_string={"path": "/etc/hosts"}, headers=self.host)
        self.assertEqual(r.status_code, 403)

    def test_image_unauthorized_403_even_if_missing(self):
        for p in ("/etc/hosts", "/etc/definitely-not-here-20261004.png", ""):
            r = self.client.get("/annotate/image", query_string={"path": p}, headers=self.host)
            self.assertEqual(r.status_code, 403, p)

    def test_image_authorized_but_missing_404(self):
        r = self.client.get("/annotate/image", query_string={"path": str(config.DATA / "shots" / "nope.png")},
                            headers=self.host)
        self.assertEqual(r.status_code, 404)

    def test_image_authorized_200_streams_original_bytes(self):
        r = self.client.get("/annotate/image", query_string={"path": str(self.img)}, headers=self.host)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "image/png")
        self.assertEqual(r.get_data(), self.img.read_bytes())

    def test_image_known_to_db_outside_data_200(self):
        outside = Path(self.tmp.name) / "watched" / "w.png"
        outside.parent.mkdir()
        outside.write_bytes(_png())
        ts = "2026-10-04T00:00:00+08:00"
        db.insert({
            "content_hash": "h-annotate", "captured_at": ts, "ingested_at": ts, "path": str(outside),
            "thumb_path": "", "fmt": "png", "width": 40, "height": 30, "ocr_text": "", "ocr_conf": 0.0,
            "app_bundle": "", "app_name": "", "window_title": "", "url": "", "title": "t", "tags": "",
            "category": "", "engine": "test", "value_grade": "normal", "junk_signals": "[]", "junk_score": 0,
            "state": "saved", "capture_route": "file", "collections": "[]", "context_source": "test",
            "url_host": "", "dominant_color": "gray",
        })
        for route in ("/annotate", "/annotate/image"):
            r = self.client.get(route, query_string={"path": str(outside)}, headers=self.host)
            self.assertEqual(r.status_code, 200, route)

    def test_cross_site_fetch_of_image_is_blocked(self):
        r = self.client.get("/annotate/image", query_string={"path": str(self.img)},
                            headers=dict(self.host, **{"Sec-Fetch-Site": "cross-site"}))
        self.assertEqual(r.status_code, 403)


class TestAnnotateSaveDispatch(_Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.hooks = {
            "ingest_file": lambda p: self.calls.append(("ingest", p)),
            "close_editor": lambda eid=None: self.calls.append(("close", eid)),
            "annotate_saveas": lambda p, eid, name: self.calls.append(("saveas", p, eid, name)),
        }
        pin_stub = types.SimpleNamespace(show=lambda p: self.calls.append(("pin", p)))
        ov_stub = types.SimpleNamespace(show=lambda t: self.calls.append(("overlay", t)))
        self.patches = [
            mock.patch.dict(web.HOOKS, self.hooks, clear=True),
            mock.patch.object(web.actions, "copy_image", side_effect=lambda p: self.calls.append(("copy", p)) or True),
            mock.patch.dict(sys.modules, {"shotbox.pin": pin_stub, "shotbox.overlay": ov_stub}),
            mock.patch.object(shotbox, "pin", pin_stub, create=True),
            mock.patch.object(shotbox, "overlay", ov_stub, create=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        super().tearDown()

    def _post(self, action, body=None, **q):
        q.update(action=action)
        return self.client.post("/api/annotate-save", query_string=q, data=body if body is not None else _png(),
                                headers=dict(self.host, **{"Content-Type": "image/png"}))

    def _kinds(self):
        return [c[0] for c in self.calls]

    def test_copy_writes_temp_and_copies(self):
        r = self._post("copy", eid="e1", scale="2")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._kinds(), ["copy"])
        out = self.calls[0][1]
        self.assertIn(os.sep + "annotate-tmp" + os.sep, out)
        self.assertEqual(annotate_page.image_info(out)["dpi"], 144)   # 2x 图写回 144 DPI

    def test_save_ingests_into_shots(self):
        r = self._post("save", eid="e1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._kinds(), ["ingest"])
        self.assertIn(os.sep + "shots" + os.sep, self.calls[0][1])
        self.assertTrue(os.path.isfile(self.calls[0][1]))

    def test_pin(self):
        self.assertEqual(self._post("pin").status_code, 200)
        self.assertEqual(self._kinds(), ["pin"])

    def test_saveas_hands_file_to_native_panel(self):
        r = self._post("saveas", eid="e3", name="订单页.png")
        self.assertEqual(r.status_code, 200)
        kind, path, eid, name = self.calls[0]
        self.assertEqual((kind, eid, name), ("saveas", "e3", "订单页 标注.png"))
        self.assertTrue(os.path.isfile(path))

    def test_saveas_without_native_hook_is_501(self):
        web.HOOKS.pop("annotate_saveas")
        self.assertEqual(self._post("saveas").status_code, 501)

    def test_done_copies_saves_and_closes(self):
        r = self._post("done", eid="e9")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._kinds(), ["copy", "ingest", "overlay", "close"])
        self.assertEqual(self.calls[-1], ("close", "e9"))
        self.assertEqual(self.calls[0][1], self.calls[1][1])  # 复制与入库是同一张图

    def test_unknown_action_400(self):
        self.assertEqual(self._post("explode").status_code, 400)
        self.assertEqual(self.calls, [])

    def test_non_png_body_400(self):
        self.assertEqual(self._post("copy", body=b"GIF89a....").status_code, 400)
        self.assertEqual(self.calls, [])

    def test_legacy_json_data_url_still_works(self):
        data = "data:image/png;base64," + base64.b64encode(_png()).decode()
        r = self.client.post("/api/annotate-save", json={"action": "copy", "data": data}, headers=self.host)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._kinds(), ["copy"])

    def test_cross_origin_post_blocked(self):
        r = self.client.post("/api/annotate-save", query_string={"action": "copy"}, data=_png(),
                             headers=dict(self.host, **{"Content-Type": "image/png", "Origin": "https://evil.example"}))
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.calls, [])

    def test_editor_close_passes_eid(self):
        r = self.client.post("/api/editor-close", json={"eid": "e4"}, headers=self.host)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [("close", "e4")])

    def test_oversized_png_body_413(self):
        with mock.patch.object(web, "_ANNOTATE_MAX_BYTES", 64):
            r = self._post("copy", body=_png(400, 300))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.calls, [])

    def test_oversized_legacy_json_413(self):
        data = "data:image/png;base64," + base64.b64encode(_png(400, 300)).decode()
        with mock.patch.object(web, "_ANNOTATE_MAX_BYTES", 64):
            r = self.client.post("/api/annotate-save", json={"action": "copy", "data": data},
                                 headers=self.host)
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.calls, [])

    def test_chunked_oversized_body_413(self):
        """没有 Content-Length（分块上传）也按上限截断。"""
        body = _png(400, 300)
        with mock.patch.object(web, "_ANNOTATE_MAX_BYTES", 64):
            r = self.client.post("/api/annotate-save", query_string={"action": "copy"},
                                 input_stream=io.BytesIO(body),
                                 environ_overrides={"wsgi.input_terminated": True},  # 服务器已解分块
                                 headers=dict(self.host, **{"Content-Type": "image/png",
                                                            "Transfer-Encoding": "chunked"}))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.calls, [])


class TestAnnotateImageExtensions(_Base):
    """/annotate/image 只放行图片扩展名：DATA 下的库文件 / 配置虽在授权目录里，也不能借这里读走。"""

    def test_non_image_in_data_is_403(self):
        for name in ("shotbox.db", "config.json", "notes.txt", "noext"):
            p = config.DATA / name
            p.write_bytes(b"secret")
            r = self.client.get("/annotate/image", query_string={"path": str(p)}, headers=self.host)
            self.assertEqual(r.status_code, 403, name)

    def test_image_extensions_allowed(self):
        for ext in (".png", ".JPG", ".jpeg", ".webp", ".gif", ".tiff", ".bmp"):
            p = config.DATA / ("img" + ext)
            p.write_bytes(_png())
            r = self.client.get("/annotate/image", query_string={"path": str(p)}, headers=self.host)
            self.assertEqual(r.status_code, 200, ext)


if __name__ == "__main__":
    unittest.main(verbosity=2)
