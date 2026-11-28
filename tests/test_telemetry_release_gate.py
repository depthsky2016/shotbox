# -*- coding: utf-8 -*-
"""0.9.4 B1：遥测只从正式安装包（sys.frozen）发出。

起因：09-07 测试套件在沙箱关闭时向生产遥测写了 6 台假设备——源码运行 / 单测读的是
真实 config（telemetry_enabled 默认 True），平时只是碰巧被沙箱断网挡住。

纪律：本文件里任何「会发送」的路径都把 urllib.request.urlopen 打桩，并把后台发送线程
的启动（_ensure_worker）也打桩——绝不让一条请求真的出网，也不留后台线程在补丁撤掉后
拿真实 urlopen 补发。设备 ID 也打桩，不读写真实 DATA/device_id。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import telemetry


def _drain_queue():
    while True:
        try:
            telemetry._queue.get_nowait()
        except Exception:
            return


class _Base(unittest.TestCase):
    def setUp(self):
        _drain_queue()
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("SHOTBOX_TELEMETRY_FORCE", None)
        self._frozen_saved = getattr(sys, "frozen", None)
        if hasattr(sys, "frozen"):
            del sys.frozen

    def tearDown(self):
        if self._frozen_saved is not None:
            sys.frozen = self._frozen_saved
        elif hasattr(sys, "frozen"):
            del sys.frozen
        self._env.stop()
        _drain_queue()


class TestSourceRunNeverTouchesNetwork(_Base):
    def test_enabled_is_false_when_not_frozen_even_if_config_says_on(self):
        with patch.object(telemetry.config, "load_config", return_value={"telemetry_enabled": True}):
            self.assertFalse(telemetry._enabled())

    def test_track_does_not_hit_network_when_not_frozen(self):
        with patch.object(telemetry.config, "load_config", return_value={"telemetry_enabled": True}), \
             patch.object(telemetry.urllib.request, "urlopen") as mock_open, \
             patch.object(telemetry, "_ensure_worker") as mock_worker:
            telemetry.track("app_launch")
            telemetry.track_flow("ocr", True, ms=12)
            telemetry.flush_blocking()
        mock_open.assert_not_called()
        mock_worker.assert_not_called()
        self.assertEqual(telemetry._queue.qsize(), 0)

    def test_transport_layer_refuses_when_not_frozen(self):
        """第二道闸：就算有人绕过 track() 直接调 _post / submit_optin，也不出网。"""
        with patch.object(telemetry, "TELEMETRY_ENDPOINT", "https://telemetry.invalid/api/telemetry"), \
             patch.object(telemetry.urllib.request, "urlopen") as mock_open:
            telemetry._post([{"type": "app_launch"}])
            telemetry.submit_optin("someone@example.com")
        mock_open.assert_not_called()


class TestReleaseBuildAndForce(_Base):
    def test_frozen_build_respects_config_switch(self):
        sys.frozen = "macosx_app"
        with patch.object(telemetry.config, "load_config", return_value={"telemetry_enabled": True}):
            self.assertTrue(telemetry._enabled())
        with patch.object(telemetry.config, "load_config", return_value={"telemetry_enabled": False}):
            self.assertFalse(telemetry._enabled())

    def test_force_env_enables_and_event_shape_is_unchanged(self):
        os.environ["SHOTBOX_TELEMETRY_FORCE"] = "1"
        with patch.object(telemetry.config, "load_config", return_value={"telemetry_enabled": True}), \
             patch.object(telemetry, "_device_id", return_value="dev-test"), \
             patch.object(telemetry, "_ensure_worker"), \
             patch.object(telemetry, "TELEMETRY_ENDPOINT", "https://telemetry.invalid/api/telemetry"), \
             patch.object(telemetry.urllib.request, "urlopen") as mock_open:
            telemetry.track("capture", extra="shutter")
            telemetry.flush_blocking()
        mock_open.assert_called_once()
        req = mock_open.call_args.args[0]
        import json
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(len(body["events"]), 1)
        ev = body["events"][0]
        self.assertEqual(ev["type"], "capture")
        self.assertEqual(ev["extra"], "shutter")
        self.assertEqual(ev["deviceId"], "dev-test")
        self.assertEqual(set(ev), {"product", "type", "deviceId", "version", "os", "ts", "extra"})

    def test_force_only_accepts_exact_one(self):
        os.environ["SHOTBOX_TELEMETRY_FORCE"] = "true"
        self.assertFalse(telemetry._release_build())


if __name__ == "__main__":
    unittest.main(verbosity=2)
