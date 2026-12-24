# -*- coding: utf-8 -*-
"""权限引导窗（shotbox/permission_guide.py）无头验收 —— 卡 D。

覆盖：
  ① 位置算法 guide_origin：右侧够 / 右侧不够放左 / 都不够右下角 / 无设置窗；
  ② 跟随判据 should_follow：重叠必挪、设置窗动过且偏离 > 40 pt 才挪、没动不抢；
  ③ 状态行状态机：等待 → 授权 → 回调恰好一次 → 关窗；手动 / close 幂等；
  ④ 拖源 URL 指向 .app（开发态回退 /Applications/Shotbox.app）；
  ⑤ find_settings_window 按 PID / 本地化名取最大的 layer-0 窗口。

不建任何 AppKit 窗口：_build_window / _visible_frame_for / on_main 一律替身。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import permission_guide as pg  # noqa: E402

MAIN_H = 1000.0
VIS = (0.0, 0.0, 1600.0, 975.0)     # 主屏 visibleFrame（底部 Dock 已扣、顶部菜单栏 25）
W, H = pg.GUIDE_W, pg.GUIDE_H


class TestGuideOrigin(unittest.TestCase):
    def test_right_side_when_room(self):
        settings = (200.0, 100.0, 700.0, 600.0)          # CG：右边到 900
        x, y = pg.guide_origin(settings, VIS, MAIN_H, W, H)
        self.assertEqual(x, 900.0 + pg.GAP)
        # 顶边对齐：设置窗 NS 顶边 = 1000 - 100 = 900 → 引导窗 y = 900 - 280
        self.assertEqual(y, 900.0 - H)

    def test_left_side_when_right_full(self):
        settings = (800.0, 100.0, 700.0, 600.0)          # 右边到 1500，放不下 360+16
        x, _ = pg.guide_origin(settings, VIS, MAIN_H, W, H)
        self.assertEqual(x, 800.0 - pg.GAP - W)

    def test_corner_when_neither_side_fits(self):
        settings = (100.0, 100.0, 1400.0, 700.0)         # 左 100、右 1500，两边都不够
        self.assertEqual(pg.guide_origin(settings, VIS, MAIN_H, W, H),
                         (1600.0 - W - pg.MARGIN, pg.MARGIN))

    def test_corner_without_settings_window(self):
        self.assertEqual(pg.guide_origin(None, VIS, MAIN_H, W, H),
                         (1600.0 - W - pg.MARGIN, pg.MARGIN))

    def test_vertical_clamped_into_screen(self):
        settings = (200.0, 900.0, 600.0, 90.0)           # 很矮、贴屏底的窗
        _, y = pg.guide_origin(settings, VIS, MAIN_H, W, H)
        self.assertGreaterEqual(y, VIS[1] + 8.0)


class TestShouldFollow(unittest.TestCase):
    def test_overlap_always_moves(self):
        guide = (300.0, 400.0, W, H)                     # NS；转 CG = (300, 320, …)
        settings = (200.0, 100.0, 700.0, 600.0)
        self.assertTrue(pg.should_follow(guide, (916.0, 620.0), settings, MAIN_H, False))

    def test_settings_moved_far_follows(self):
        guide = (916.0, 620.0, W, H)
        self.assertTrue(pg.should_follow(guide, (1000.0, 620.0), (10, 10, 10, 10), MAIN_H, True))

    def test_small_drift_does_not_jitter(self):
        guide = (916.0, 620.0, W, H)
        self.assertFalse(pg.should_follow(guide, (940.0, 640.0), (10, 10, 10, 10), MAIN_H, True))

    def test_settings_still_user_moved_guide_is_respected(self):
        guide = (100.0, 100.0, W, H)
        self.assertFalse(pg.should_follow(guide, (916.0, 620.0), (1300, 0, 50, 50), MAIN_H,
                                          False))


class TestDragSource(unittest.TestCase):
    def test_app_bundle_path_keeps_app(self):
        self.assertEqual(pg.app_bundle_path("/Applications/Shotbox.app"),
                         "/Applications/Shotbox.app")
        self.assertEqual(pg.app_bundle_path("/tmp/x/Shotbox.app/"), "/tmp/x/Shotbox.app")

    def test_dev_mode_falls_back_to_applications(self):
        # run.py 开发态：mainBundle 是 python 解释器所在目录
        self.assertEqual(pg.app_bundle_path("/opt/homebrew/Cellar/python/bin"),
                         "/Applications/Shotbox.app")
        self.assertEqual(pg.app_bundle_path(""), "/Applications/Shotbox.app")
        # Homebrew 解释器的 mainBundle 是 Python.app：也得回退，否则拖进去的是 Python
        self.assertEqual(pg.app_bundle_path(
            "/opt/homebrew/Frameworks/Python.framework/Versions/3.14/Resources/Python.app"),
            "/Applications/Shotbox.app")

    def test_default_reads_main_bundle(self):
        p = pg.app_bundle_path()
        self.assertTrue(p.endswith(".app"))

    def test_drag_url_is_file_url_of_app(self):
        u = pg.drag_url(pg.app_bundle_path("/usr/bin"))
        self.assertEqual(u, "file:///Applications/Shotbox.app/")


class TestFindSettingsWindow(unittest.TestCase):
    def _w(self, pid, name, layer, x, y, w, h):
        return {"kCGWindowOwnerPID": pid, "kCGWindowOwnerName": name, "kCGWindowLayer": layer,
                "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}

    def test_largest_layer0_by_pid_or_localized_name(self):
        infos = [
            self._w(42, "系统设置", 0, 0, 0, 100, 100),
            self._w(42, "系统设置", 0, 10, 20, 700, 600),
            self._w(42, "系统设置", 25, 0, 0, 2000, 2000),   # 非普通层（菜单等）
            self._w(7, "微信", 0, 0, 0, 1500, 900),
        ]
        self.assertEqual(pg.find_settings_window(lambda: infos, settings_pids={42}),
                         (10.0, 20.0, 700.0, 600.0))
        self.assertEqual(pg.find_settings_window(lambda: infos, settings_pids=set()),
                         (10.0, 20.0, 700.0, 600.0), "PID 拿不到时按本地化名兜底")

    def test_none_when_absent(self):
        self.assertIsNone(pg.find_settings_window(lambda: [], settings_pids=set()))


class _FakeLabel:
    def __init__(self):
        self.text = None

    def setStringValue_(self, t):
        self.text = t

    def setTextColor_(self, c):
        pass


class _FakePanel:
    def __init__(self):
        self.closed = 0
        self.origins = []

    def orderOut_(self, _):
        self.closed += 1

    def orderFrontRegardless(self):
        pass

    def setFrameOrigin_(self, o):
        self.origins.append(tuple(o))


def _immediate(fn):
    fn()


class TestGuideStateMachine(unittest.TestCase):
    def _guide(self, poll, **kw):
        self.hits = {"granted": 0, "manual": 0, "reopen": 0}
        self.panel = _FakePanel()
        self.settings = [None]

        def build():
            g.statusLab = _FakeLabel()
            return self.panel
        g = pg.PermissionGuide(
            "辅助功能", "accessibility", ["①", "②", "③"], poll_fn=poll,
            on_granted=lambda: self.hits.__setitem__("granted", self.hits["granted"] + 1),
            on_manual=lambda: self.hits.__setitem__("manual", self.hits["manual"] + 1),
            on_reopen=lambda: self.hits.__setitem__("reopen", self.hits["reopen"] + 1),
            granted_text="✓ 已授权，开始自动滚动", interval=0.01, close_delay=0.02,
            bundle_path="/Applications/Shotbox.app",
            settings_fn=lambda: self.settings[0], **kw)
        self._patches = [
            patch.object(pg.mainthread, "on_main", side_effect=_immediate),
            patch.object(pg, "_main_height", return_value=MAIN_H),
            patch.object(pg, "_visible_frame_for", return_value=VIS),
            patch.object(g, "_build_window", side_effect=build),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])
        self.addCleanup(g.close)
        return g

    def test_waiting_then_granted_then_callback_once_then_closed(self):
        flag = threading.Event()
        g = self._guide(flag.is_set)
        g.show()
        self.assertEqual(g.state, "waiting")
        self.assertEqual(g.statusLab.text, "等待授权中…")
        self.assertTrue(g.poller.alive())
        self.assertEqual(self.hits["granted"], 0)
        status_lab = g.statusLab
        flag.set()
        g.poller.thread.join(1.0)
        self.assertFalse(g.poller.alive(), "授权后轮询退出")
        self.assertEqual(status_lab.text, "✓ 已授权，开始自动滚动")
        for _ in range(100):                          # close_delay 0.02 s 后回调
            if self.hits["granted"]:
                break
            threading.Event().wait(0.01)
        self.assertEqual(self.hits["granted"], 1)
        self.assertTrue(g.closed)
        self.assertEqual(self.panel.closed, 1)
        g._granted()                                  # 迟到的第二次命中：不再回调
        g._finish_granted()
        threading.Event().wait(0.05)
        self.assertEqual(self.hits["granted"], 1, "on_granted 至多一次")

    def test_manual_closes_and_calls_back(self):
        g = self._guide(lambda: False)
        g.show()
        g._manual()
        self.assertEqual(self.hits["manual"], 1)
        self.assertTrue(g.closed)
        g.poller.thread.join(1.0)
        self.assertFalse(g.poller.alive(), "关窗必停轮询")

    def test_reopen_keeps_window(self):
        g = self._guide(lambda: False)
        g.show()
        g._reopen()
        self.assertEqual(self.hits["reopen"], 1)
        self.assertFalse(g.closed)

    def test_close_is_idempotent(self):
        g = self._guide(lambda: False)
        g.show()
        g.close()
        g.close()
        self.assertEqual(self.panel.closed, 1)
        g._granted()
        self.assertEqual(self.hits["granted"], 0, "关了之后授权不回调")

    def test_session_stop_ends_polling(self):
        stop = threading.Event()
        g = self._guide(lambda: False, stop=stop)
        g.show()
        stop.set()
        g.poller.thread.join(1.0)
        self.assertFalse(g.poller.alive())

    def test_placed_in_corner_then_moves_when_settings_appears_overlapping(self):
        g = self._guide(lambda: False)
        g.show()
        corner = (1600.0 - W - pg.MARGIN, pg.MARGIN)
        self.assertEqual(self.panel.origins[-1], corner)
        # 设置窗冷启动后出现，盖住右下角的引导窗
        self.settings[0] = (900.0, 500.0, 700.0, 500.0)
        g.poller.cancel()
        g.poller.thread.join(1.0)
        g._tick()                                     # 假面板没有 frame()：按记录的位置判
        self.assertNotEqual(self.panel.origins[-1], corner, "重叠要挪开")
        n = len(self.panel.origins)
        g._tick()                                     # 设置窗没动、也不再重叠：不抖
        self.assertEqual(len(self.panel.origins), n)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class GuideTextFitsTests(unittest.TestCase):
    """2026-12-24 实测：状态行文案太长会折行压到说明上。所有状态行文案必须一行放得下，
    第一步的说明必须在 48 pt 高的框里放得下。窗口宽 360：状态行宽 298，第一步宽 242。"""

    def _width(self, text, size, bold):
        from AppKit import NSAttributedString, NSFont, NSFontAttributeName
        f = NSFont.boldSystemFontOfSize_(size) if bold else NSFont.systemFontOfSize_(size)
        return NSAttributedString.alloc().initWithString_attributes_(
            text, {NSFontAttributeName: f}).size().width

    def test_status_lines_fit_one_line(self):
        from shotbox import capture_scroll, permission_guide as pg
        for t in (pg.STATUS_WAITING, pg.STATUS_DROPPED, pg.STATUS_DROP_MISSED,
                  capture_scroll.GUIDE_GRANTED_TEXT):
            self.assertLessEqual(self._width(t, 11.5, True), 298.0 - 4.0, t)

    def test_first_step_fits_three_lines(self):
        from shotbox import capture_scroll, permissions
        for name in ("屏幕录制", "录屏与系统录音"):
            with mock.patch.object(permissions, "screen_pane_name", return_value=name):
                body = capture_scroll.screen_guide_body()[0]
            self.assertLessEqual(self._width(body, 11.5, False), (242.0 - 8.0) * 3 * 0.92, body)
            with mock.patch.object(permissions, "screen_pane_name", return_value=name):
                second = capture_scroll.screen_guide_body()[1]
            self.assertLessEqual(self._width(second, 11.5, False), (298.0 - 8.0) * 2 * 0.92, second)

    def test_pane_name_by_os(self):
        from shotbox import permissions
        with mock.patch("platform.mac_ver", return_value=("14.6", ("", "", ""), "")):
            self.assertEqual(permissions.screen_pane_name(), "屏幕录制")
        with mock.patch("platform.mac_ver", return_value=("27.3.1", ("", "", ""), "")):
            self.assertEqual(permissions.screen_pane_name(), "录屏与系统录音")


class RequestBeforeGuideTests(unittest.TestCase):
    """2026-12-24：开屏幕录制引导前先向系统发一次授权请求（App 才会出现在列表里）。"""

    def test_guide_requests_then_opens_pane(self):
        from shotbox import capture_scroll as cs
        order = []
        with mock.patch.object(cs.permissions, "request_screen_recording",
                               side_effect=lambda: order.append("request")), \
                mock.patch.object(cs.permissions, "open_pane",
                                  side_effect=lambda *_a, **_k: order.append("pane")), \
                mock.patch.object(cs.permission_guide, "PermissionGuide") as G, \
                mock.patch.object(cs, "close_guide"):
            cs.open_screen_guide(resume=False)
        self.assertEqual(order[:2], ["request", "pane"])
        G.return_value.show.assert_called_once()

    def test_request_never_raises(self):
        from shotbox import permissions
        self.assertIsNone(permissions.request_screen_recording(), "非打包进程不许真的发请求")
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.dict("sys.modules", {"Quartz": None}):
            self.assertIsNone(permissions.request_screen_recording())

    def test_request_calls_system_api_only_when_frozen(self):
        from shotbox import permissions
        fake = mock.MagicMock()
        fake.CGRequestScreenCaptureAccess.return_value = False
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.dict("sys.modules", {"Quartz": fake}):
            self.assertIs(permissions.request_screen_recording(), False)
        fake.CGRequestScreenCaptureAccess.assert_called_once()

    def test_request_not_called_at_import_or_startup_paths(self):
        import re
        root = Path(__file__).resolve().parents[1] / "shotbox"
        hits = [p.name for p in root.glob("*.py")
                if re.search(r"request_screen_recording\(", p.read_text(encoding="utf-8"))]
        self.assertEqual(sorted(hits), ["capture_scroll.py", "permissions.py"],
                         "授权请求只许从引导入口发，启动路径不许调（会在启动时弹系统框）")


class ScreenGuideNotDraggableTests(unittest.TestCase):
    """2026-12-24：屏幕录制这一页在 macOS 27.3.1 上不收拖放（引导窗图标、访达里的 App 都被拒），
    屏幕录制引导不再给拖源和「在访达中显示」；辅助功能引导没验过，保持原样。"""

    def test_screen_guide_is_not_draggable(self):
        from shotbox import capture_scroll as cs
        with mock.patch.object(cs.permissions, "request_screen_recording"), \
                mock.patch.object(cs.permissions, "open_pane"), \
                mock.patch.object(cs.permission_guide, "PermissionGuide") as G, \
                mock.patch.object(cs, "close_guide"):
            cs.open_screen_guide(resume=False)
        self.assertIs(G.call_args.kwargs.get("draggable"), False)

    def test_default_guide_stays_draggable(self):
        g = pg.PermissionGuide("辅助功能", "accessibility", ["a", "b", "c"],
                               poll_fn=lambda: False, on_granted=lambda: None)
        self.assertTrue(g.draggable)

    def test_drag_source_ignores_mouse_when_not_draggable(self):
        v = pg.ShotboxAppIconDragView.alloc().init()
        guide = mock.MagicMock()
        guide.draggable = False
        v._guide = guide
        v._bundle_path = "/Applications/Shotbox.app"
        with mock.patch.object(pg, "NSDraggingItem") as DI:
            v.mouseDown_(mock.MagicMock())
        DI.alloc.assert_not_called()
