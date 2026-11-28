# -*- coding: utf-8 -*-
"""端点为空（自行构建的默认状态）时，遥测不发出任何请求。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import telemetry  # noqa: E402


class TestEmptyEndpointSendsNothing(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("SHOTBOX_TELEMETRY_FORCE")
        os.environ["SHOTBOX_TELEMETRY_FORCE"] = "1"  # 强行视为正式包，验证端点闸本身

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SHOTBOX_TELEMETRY_FORCE", None)
        else:
            os.environ["SHOTBOX_TELEMETRY_FORCE"] = self._old

    def test_post_with_empty_endpoint_makes_no_request(self):
        with patch.object(telemetry, "TELEMETRY_ENDPOINT", ""), \
             patch.object(telemetry.urllib.request, "urlopen") as mock_open:
            telemetry._post([{"type": "capture"}])
        mock_open.assert_not_called()

    def test_optin_with_empty_endpoint_makes_no_request(self):
        with patch.object(telemetry, "OPTIN_ENDPOINT", ""), \
             patch.object(telemetry.urllib.request, "urlopen") as mock_open:
            telemetry.submit_optin("a@example.com")
        mock_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
