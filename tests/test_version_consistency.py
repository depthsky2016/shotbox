# -*- coding: utf-8 -*-
"""确保运行时、包信息与 py2app 版本保持一致。"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox


class TestVersionConsistency(unittest.TestCase):
    def test_runtime_and_bundle_versions_match(self):
        setup_text = (ROOT / "setup.py").read_text(encoding="utf-8")
        bundle_version = re.search(r'"CFBundleVersion": "([^"]+)"', setup_text)
        short_version = re.search(r'"CFBundleShortVersionString": "([^"]+)"', setup_text)
        self.assertIsNotNone(bundle_version)
        self.assertIsNotNone(short_version)
        self.assertEqual(shotbox.__version__, bundle_version.group(1))
        self.assertEqual(shotbox.__version__, short_version.group(1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
