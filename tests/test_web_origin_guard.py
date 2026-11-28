# -*- coding: utf-8 -*-
"""P1 修复 D2 + D3：web.py 本机 HTTP 面的 Host/Origin 校验 + /annotate?path= 路径归属校验。

D2：DNS rebinding 防护——所有请求 Host 必须是本机回环地址；非 GET/HEAD/OPTIONS 请求若带
    Origin 头，必须也是本机回环源；不带 Origin 的本机直连（curl/urllib，如 app.py 第二实例
    唤醒 show-window）照常放行；GET 只靠 Host，不查 Origin。
D3：/annotate?path= 不能读任意本机文件，只能读 config.DATA 下的文件，或库中已入库记录的路径。

09-08 复核补：CRITICAL「任意网页零交互触发滚动截图」的三层修复
    ① 浏览器跨站闸（所有方法，含 GET）：Sec-Fetch-Site / Referer；
    ② /api/shutter 收紧为 POST only（热键助手本来就用 POST）；
    ③ 无人值守参数（rect / confirm=0）需 SHOTBOX_UNATTENDED_SCROLL=1。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db
from shotbox.web import app


class _GuardTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-webguard-")
        self.old_db_path = config.DB_PATH
        self.old_data = config.DATA
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.client = app.test_client()
        self.port = config.WEB_PORT

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        config.DATA = self.old_data
        self.tmp.cleanup()


class TestHostOriginGuard(_GuardTestBase):
    """D2：Host / Origin 校验。"""

    def test_hostile_host_header_is_rejected_even_on_read_endpoint(self):
        resp = self.client.get("/health", headers={"Host": "evil.com"})
        self.assertEqual(resp.status_code, 403)

    def test_valid_host_post_without_origin_is_allowed(self):
        # 本机脚本 / urllib 直连（app.py _ask_running_to_show 就是这种调用）不带 Origin，必须放行。
        resp = self.client.post(
            "/api/discard",
            json={"ids": []},
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"discarded": 0})

    def test_post_with_hostile_origin_is_rejected(self):
        resp = self.client.post(
            "/api/discard",
            json={"ids": []},
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": "http://evil.com"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_post_with_trusted_origin_is_allowed(self):
        resp = self.client.post(
            "/api/discard",
            json={"ids": []},
            headers={
                "Host": f"127.0.0.1:{self.port}",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(resp.status_code, 200)

    def test_get_with_hostile_origin_is_allowed_since_read_endpoints_only_check_host(self):
        resp = self.client.get(
            "/health",
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": "http://evil.com"},
        )
        self.assertEqual(resp.status_code, 200)

    def test_localhost_host_form_is_also_accepted(self):
        # test_client 默认 Host 就是 localhost（无端口），既有测试套件全靠这条兼容才没有整体 403。
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)


class TestCrossSiteFetchGuard(_GuardTestBase):
    """CRITICAL①：远程网页一个 `<img src="http://127.0.0.1:5176/api/shutter?...">`
    就能让拥有屏幕录制权限的 Shotbox 静默截图 —— 这类请求不带 Origin，只有
    Sec-Fetch-Site / Referer 能识别。"""

    def _hdr(self, **extra):
        h = {"Host": "127.0.0.1:%d" % self.port}
        h.update(extra)
        return h

    def test_cross_site_get_on_shutter_is_rejected(self):
        resp = self.client.get(
            "/api/shutter",
            query_string={"mode": "scroll", "rect": "0,0,3000,2000", "auto": "1", "confirm": "0"},
            headers=self._hdr(**{"Sec-Fetch-Site": "cross-site"}))
        self.assertEqual(resp.status_code, 403)

    def test_cross_site_post_is_rejected(self):
        resp = self.client.post("/api/discard", json={"ids": []},
                                headers=self._hdr(**{"Sec-Fetch-Site": "cross-site"}))
        self.assertEqual(resp.status_code, 403)

    def test_same_site_is_also_rejected(self):
        """same-site（同注册域不同子域）对本机回环面同样是外人。"""
        resp = self.client.get("/health", headers=self._hdr(**{"Sec-Fetch-Site": "same-site"}))
        self.assertEqual(resp.status_code, 403)

    def test_same_origin_and_none_are_allowed(self):
        # same-origin = 自家 SPA 的 fetch；none = 用户在地址栏直接敲（原生窗口首帧导航）
        for v in ("same-origin", "none"):
            resp = self.client.get("/health", headers=self._hdr(**{"Sec-Fetch-Site": v}))
            self.assertEqual(resp.status_code, 200, v)

    def test_foreign_referer_is_rejected(self):
        """老浏览器不发 Sec-Fetch-Site 时的兜底。"""
        resp = self.client.get("/health", headers=self._hdr(Referer="http://evil.com/x.html"))
        self.assertEqual(resp.status_code, 403)

    def test_local_referer_is_allowed(self):
        resp = self.client.get(
            "/health",
            headers=self._hdr(Referer="http://127.0.0.1:%d/index" % self.port))
        self.assertEqual(resp.status_code, 200)

    def test_headerless_local_get_is_not_blocked_by_guard(self):
        """本机 curl / Swift 助手 / urllib 不带这两个头，照常放行（不能误伤）。"""
        self.assertEqual(self.client.get("/health", headers=self._hdr()).status_code, 200)
        # /api/shutter 已收紧为 POST only：不带头的本机 GET 不再是 403（守卫没拦），
        # 而是 405 方法不允许 —— 也就绝不会启动任何截取。
        resp = self.client.get("/api/shutter", query_string={"mode": "scroll"},
                               headers=self._hdr())
        self.assertEqual(resp.status_code, 405)


class TestUnattendedScrollGate(_GuardTestBase):
    """CRITICAL③：rect / confirm=0 是「零交互截取任意区域并入库」，
    只对显式声明 SHOTBOX_UNATTENDED_SCROLL=1 的实例开放（正式 App 从不设它）。"""

    def setUp(self):
        super().setUp()
        from shotbox import web as web_mod
        self.web = web_mod
        self.calls = []
        self.old_hook = web_mod.HOOKS.get("shutter")
        web_mod.HOOKS["shutter"] = lambda mode, **kw: self.calls.append((mode, kw))

    def tearDown(self):
        if self.old_hook is None:
            self.web.HOOKS.pop("shutter", None)
        else:
            self.web.HOOKS["shutter"] = self.old_hook
        super().tearDown()

    def _post(self, qs):
        return self.client.post("/api/shutter", query_string=qs,
                                headers={"Host": "127.0.0.1:%d" % self.port})

    def test_rect_without_env_is_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHOTBOX_UNATTENDED_SCROLL", None)
            resp = self._post({"mode": "scroll", "rect": "0,0,3000,2000", "auto": "1"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("error"), "unattended scroll capture is disabled")
        self.assertEqual(self.calls, [], "被拒的请求不许触达截图 hook")

    def test_confirm_zero_without_env_is_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHOTBOX_UNATTENDED_SCROLL", None)
            resp = self._post({"mode": "scroll", "confirm": "0"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.calls, [])

    def test_interactive_scroll_without_env_is_allowed(self):
        """不带 rect / confirm=0 的滚动截图 = 交互式框选，与热键完全一致，照常放行。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHOTBOX_UNATTENDED_SCROLL", None)
            resp = self._post({"mode": "scroll"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0][1]["rect"])
        self.assertTrue(self.calls[0][1]["confirm"])

    def test_rect_with_env_is_allowed(self):
        with mock.patch.dict(os.environ, {"SHOTBOX_UNATTENDED_SCROLL": "1"}):
            resp = self._post({"mode": "scroll", "rect": "10,20,900,700",
                               "auto": "1", "confirm": "0"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.calls), 1)
        mode, kw = self.calls[0]
        self.assertEqual(mode, "scroll")
        self.assertEqual(kw["rect"], (10.0, 20.0, 900.0, 700.0))
        self.assertFalse(kw["confirm"])

    def test_region_mode_is_unaffected(self):
        """热键助手的老路（POST /api/shutter?mode=region）零回归。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SHOTBOX_UNATTENDED_SCROLL", None)
            resp = self._post({"mode": "region"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.calls, [("region", {})])


class TestAnnotatePathAuthorization(_GuardTestBase):
    """D3：/annotate?path= 路径归属校验。"""

    def test_arbitrary_local_file_is_rejected(self):
        resp = self.client.get("/annotate", query_string={"path": "/etc/hosts"})
        self.assertEqual(resp.status_code, 403)

    def test_annotate_nonexistent_unauthorized_path_is_403_not_404(self):
        """未授权路径即使不存在也返回 403：403/404 顺序不能泄露任意本机路径是否存在（code-review 09-03）。"""
        resp = self.client.get("/annotate", query_string={"path": "/etc/definitely-not-here-20260903.png"})
        self.assertEqual(resp.status_code, 403)

    def test_file_under_config_data_is_authorized(self):
        config.DATA = Path(self.tmp.name) / "data"
        shots_dir = config.DATA / "shots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        img = shots_dir / "shot_test.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake-bytes-for-test")
        resp = self.client.get("/annotate", query_string={"path": str(img)})
        self.assertEqual(resp.status_code, 200)

    def test_path_known_to_db_but_outside_data_is_authorized(self):
        # 已入库记录的原图路径（哪怕物理上不在 config.DATA 下，比如用户 watch_dirs 里的文件）也合法。
        outside_dir = Path(self.tmp.name) / "outside-watch-dir"
        outside_dir.mkdir(parents=True, exist_ok=True)
        img = outside_dir / "watched_shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake-bytes-for-test")
        ts = "2026-09-03T00:00:00+08:00"
        db.insert({
            "content_hash": "hash-outside", "captured_at": ts, "ingested_at": ts,
            "path": str(img), "thumb_path": "", "fmt": "png", "width": 10, "height": 10,
            "ocr_text": "", "ocr_conf": 0.0, "app_bundle": "", "app_name": "",
            "window_title": "", "url": "", "title": "t", "tags": "", "category": "",
            "engine": "test", "value_grade": "normal", "junk_signals": "[]", "junk_score": 0,
            "state": "saved", "capture_route": "file", "collections": "[]",
            "context_source": "test", "url_host": "", "dominant_color": "gray",
        })
        resp = self.client.get("/annotate", query_string={"path": str(img)})
        self.assertEqual(resp.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
