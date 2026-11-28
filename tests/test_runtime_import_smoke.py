# -*- coding: utf-8 -*-
"""验证 runtime 层三方依赖可加载；不启动菜单栏、捕获或真实数据库。"""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestRuntimeImports(unittest.TestCase):
    def test_runtime_modules_import(self):
        modules = (
            "shotbox.config",
            "shotbox.db",
            "shotbox.ocr",
            "shotbox.capture",
            "shotbox.capture_clipboard",
            "shotbox.capture_scroll",
            "shotbox.web",
        )
        for module in modules:
            with self.subTest(module=module):
                importlib.import_module(module)


if __name__ == "__main__":
    unittest.main(verbosity=2)
