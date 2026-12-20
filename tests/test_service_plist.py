# -*- coding: utf-8 -*-
"""开机自启 plist：必须声明 Interactive（否则 launchd 按后台守护进程限流），老 plist 启动时升级。"""
import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shotbox import service  # noqa: E402


class TestAutostartPlist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plist = os.path.join(self.tmp.name, "a.plist")
        p = mock.patch.object(service, "PLIST", self.plist)
        p.start()
        self.addCleanup(p.stop)

    def _load(self):
        with open(self.plist, "rb") as f:
            return plistlib.load(f)

    def test_body_is_interactive(self):
        d = plistlib.loads(service._PLIST_BODY.encode())
        self.assertEqual(d["ProcessType"], "Interactive")

    def test_old_plist_upgraded_once(self):
        with open(self.plist, "w") as f:
            f.write(service._PLIST_BODY.replace(
                "  <key>ProcessType</key><string>Interactive</string>\n", ""))
        self.assertNotIn("ProcessType", self._load())
        self.assertTrue(service.upgrade_plist())
        self.assertEqual(self._load()["ProcessType"], "Interactive")
        self.assertFalse(service.upgrade_plist())

    def test_autostart_off_stays_off(self):
        self.assertFalse(service.upgrade_plist())
        self.assertFalse(os.path.exists(self.plist))


if __name__ == "__main__":
    unittest.main()
