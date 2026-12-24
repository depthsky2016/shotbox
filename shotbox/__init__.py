"""Shotbox — 截图即保存 (Screenshot is Save).

被动截图保存层：不自造快门，坐在所有截图工具下面，
把你用主流方式截的图自动 OCR + 富化 + 入库，变成可搜索的资产。
"""
__version__ = "0.12.12"

import os as _os
import sys as _sys


def _detect_bundle_id():
    """打包后取 Info.plist 里的 Bundle ID；从源码运行用环境变量或默认值。
    官方版与自行构建版的 Bundle ID 不同，LaunchAgent label 等跟随它。"""
    if getattr(_sys, "frozen", False):
        try:
            from Foundation import NSBundle
            bid = NSBundle.mainBundle().bundleIdentifier()
            if bid:
                return str(bid)
        except Exception:
            pass
    return _os.environ.get("SHOTBOX_BUNDLE_ID", "dev.local.shotbox")


BUNDLE_ID = _detect_bundle_id()
