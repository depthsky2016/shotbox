"""窗口层级回归：框选覆盖层必须真的盖在推送、菜单和别家置顶窗口之上。

0.10.0 ~ 0.12.1 的线上 bug：setLevel_(1000) 之后又调 setFloatingPanel_(True)，后者会把层级
改回 3（NSFloatingWindowLevel）。覆盖层因此低于菜单（101）、通知横幅（23）、Zapthen 胶囊（101）
和所有后置顶的窗口：画面被盖住，鼠标按在那些窗口上时覆盖层收不到事件。
"""
import ast
import os
import unittest

from AppKit import NSBackingStoreBuffered, NSPanel, NSMakeRect

from shotbox import capture_area as ca
from shotbox import capture_scroll, quick_access

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shotbox")
NOTIFICATION_LAYER = 23       # 通知中心
MENU_LAYER = 101              # 菜单、Zapthen 胶囊
SCREEN_SAVER_LAYER = 1000     # Zapthen 遮罩、Claude 桌面版置顶窗


class TestAppKitPremise(unittest.TestCase):
    def test_floating_flag_resets_level(self):
        """AppKit 行为本身：这条变了，下面的调用顺序约束才可以放宽。"""
        p = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(-30000, -30000, 10, 10), 0, NSBackingStoreBuffered, True)
        p.setLevel_(1000)
        p.setFloatingPanel_(True)
        self.assertEqual(p.level(), 3)


class TestAreaOverlayLevel(unittest.TestCase):
    def test_overlay_above_everything_it_must_cover(self):
        frozen = ca.FrozenScreen.__new__(ca.FrozenScreen)
        frozen.frame = (-30000.0, -30000.0, 100.0, 80.0)
        frozen.image = None
        frozen.sx = frozen.sy = 2.0
        frozen.px_w, frozen.px_h = 200, 160
        s = ca.ShotboxAreaSession.alloc().init().setup(
            "region", [frozen], [], lambda r: None, show=False)
        try:
            s.build()
            self.assertEqual(len(s.panels), 1)
            level = s.panels[0].level()
            self.assertGreater(level, NOTIFICATION_LAYER)
            self.assertGreater(level, MENU_LAYER)
            self.assertGreater(level, SCREEN_SAVER_LAYER)
            self.assertEqual(level, ca._OVERLAY_LEVEL)
        finally:
            s.cancel()


class TestLevelCallOrder(unittest.TestCase):
    """同一个面板上 setFloatingPanel_ 不许排在 setLevel_ 之后（全源码静态扫）。"""

    def test_no_floating_flag_after_set_level(self):
        bad = []
        for name in sorted(os.listdir(SRC)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(SRC, name)
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                seen = {}
                calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                         and isinstance(n.func, ast.Attribute)
                         and n.func.attr in ("setLevel_", "setFloatingPanel_")]
                for c in sorted(calls, key=lambda n: n.lineno):
                    target = ast.dump(c.func.value)
                    if c.func.attr == "setLevel_":
                        seen[target] = c.lineno
                    elif target in seen:
                        bad.append("%s:%d" % (name, c.lineno))
        self.assertEqual(bad, [])

    def test_scroll_outline_and_card_constants(self):
        self.assertGreater(capture_scroll._SCREENSAVER_LEVEL, SCREEN_SAVER_LAYER)
        self.assertEqual(quick_access._LEVEL, 25)


if __name__ == "__main__":
    unittest.main()
