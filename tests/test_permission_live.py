# -*- coding: utf-8 -*-
"""权限撤销后的活探针（2026-10-15 卡 G）无头验收。

作者 真机：撤销屏幕录制 / 辅助功能后，进程内 preflight 仍返回 True（TCC 缓存），
Shotbox 照常「截图」，结果只有桌面或滚不动。修法：子进程查一次（无缓存），四处接线：
  ① permissions.live_check / screen_recording_ok(live) / accessibility_ok(live)；
  ② capture_scroll.start 开截前闸：屏幕录制活探针 False → 不开截、弹屏幕录制引导窗，
     授权后写 pending + 重启续截；
  ③ scroll_engine：开自动滚前、两个方向都不动准备判 not_scrollable 前各查一次辅助功能
     活探针，False → need_access；首帧整帧无纹理且屏幕录制活探针 False → need_screen；
  ④ capture_shutter 黑帧且未授权 → 同一扇屏幕录制引导窗。

绝不真建窗、绝不真重启、不弹系统框、不起真实探针子进程（subprocess.run / live_check 全替身）。
"""
from __future__ import annotations

import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "tests")):      # 借用同目录用例的替身（discover 与 -m 两种跑法都认）
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shotbox import permissions  # noqa: E402
from shotbox import scroll_engine as se  # noqa: E402
from shotbox import capture_scroll as cs  # noqa: E402
from shotbox import capture_shutter  # noqa: E402

from test_scroll_engine import FakePage, make_page, run_session  # noqa: E402
from test_scroll_capture_ui import (  # noqa: E402
    bare_session, _FakeGuide, _FakeLabel, _FakePanel, _FakeFlow, _immediate,
)

RECT = (100.0, 120.0, 800.0, 600.0)


class _Run:
    """subprocess.run 替身：记录参数，按设定返回 stdout / 抛异常。"""

    def __init__(self, out=b"1\n", rc=0, exc=None):
        self.out, self.rc, self.exc = out, rc, exc
        self.calls = []

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(args, self.rc, stdout=self.out, stderr=b"")


# ============ ① 活探针本身 ============
class TestLiveCheck(unittest.TestCase):
    def test_true_false_parsed_from_stdout(self):
        self.assertIs(permissions.live_check("screen", run=_Run(b"1\n")), True)
        self.assertIs(permissions.live_check("accessibility", run=_Run(b"0\n")), False)

    def test_timeout_garbage_and_failure_return_none(self):
        exc = subprocess.TimeoutExpired(cmd="python", timeout=2.0)
        self.assertIsNone(permissions.live_check("screen", run=_Run(exc=exc)))
        self.assertIsNone(permissions.live_check("screen", run=_Run(b"Traceback...", rc=1)))
        self.assertIsNone(permissions.live_check("screen", run=_Run(b"yes")))
        self.assertIsNone(permissions.live_check("screen", run=_Run(exc=OSError("no exe"))))

    def test_unknown_kind_does_not_spawn(self):
        r = _Run()
        self.assertIsNone(permissions.live_check("files", run=r))
        self.assertEqual(r.calls, [])

    def test_spawns_own_interpreter_with_env_and_timeout(self):
        r = _Run(b"1")
        permissions.live_check("screen", run=r)
        permissions.live_check("accessibility", run=r)
        (a1, kw1), (a2, _kw2) = r.calls
        self.assertEqual(a1[0], sys.executable, "包内要用 Contents/MacOS/python 本身")
        self.assertIn("CGPreflightScreenCaptureAccess", a1[2])
        self.assertIn("CGPreflightPostEventAccess", a2[2])
        self.assertEqual(kw1["timeout"], 2.0)
        self.assertIn("PATH", kw1["env"], "环境变量要继承")

    def test_live_flag_prefers_probe_and_falls_back(self):
        with patch.object(permissions, "live_check", return_value=False), \
                patch.object(permissions, "CGPreflightScreenCaptureAccess", lambda: True):
            self.assertFalse(permissions.screen_recording_ok(live=True), "撤销后要看到 False")
            self.assertTrue(permissions.screen_recording_ok(), "不带 live 仍是进程内值")
        with patch.object(permissions, "live_check", return_value=None), \
                patch.object(permissions, "CGPreflightScreenCaptureAccess", lambda: True):
            self.assertTrue(permissions.screen_recording_ok(live=True), "探针不可用回退进程内值")
        with patch.object(permissions, "live_check", return_value=False), \
                patch("Quartz.CGPreflightPostEventAccess", return_value=True):
            self.assertFalse(permissions.accessibility_ok(live=True))
            self.assertTrue(permissions.accessibility_ok())
        with patch.object(permissions, "live_check", return_value=None), \
                patch("Quartz.CGPreflightPostEventAccess", return_value=True):
            self.assertTrue(permissions.accessibility_ok(live=True))


# ============ ③ 引擎兜底 ============
class _StuckPage(FakePage):
    """页高 = 视口：上下都滚不动（撤销辅助功能后合成滚轮被丢弃，表现完全一样）。
    进程内 available() 恒 True（TCC 缓存）；live_available 由用例给。"""

    def __init__(self, live, **kw):
        super().__init__(make_page(300, width=480, seed=13), view_h=300, **kw)
        self.live = live
        self.live_calls = 0

    def live_available(self):
        self.live_calls += 1
        return self.live() if callable(self.live) else self.live


class TestEngineAccessProbe(unittest.TestCase):
    def _run(self, src, **kw):
        seen = []
        sess = run_session(src, scroller=src, view_h_px=300, auto=True,
                           on_status=seen.append, guard=300, **kw)
        return sess, seen

    def test_revoked_midway_reports_need_access_not_not_scrollable(self):
        """开截时活探针还说有（True），两个方向都不动时再查一次变 False → need_access。"""
        answers = iter([True, False])
        src = _StuckPage(lambda: next(answers))
        sess, seen = self._run(src)
        self.assertIn("need_access", seen)
        self.assertNotIn("not_scrollable", seen)
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(src.live_calls, 2)

    def test_revoked_before_start_skips_autoscroll(self):
        """开自动滚前活探针就是 False：不投一个滚轮事件，直接 need_access。"""
        src = _StuckPage(False)
        sess, seen = self._run(src)
        self.assertIn("need_access", seen)
        self.assertEqual(src.steps, [], "没权限还在投滚轮事件")
        self.assertEqual(sess.access, "denied")

    def test_granted_or_unknown_keeps_not_scrollable(self):
        for live in (True, None):
            src = _StuckPage(live)
            sess, seen = self._run(src)
            self.assertIn("not_scrollable", seen, "live=%r" % (live,))
            self.assertNotIn("need_access", seen)

    def test_injected_probe_overrides_scroller(self):
        src = _StuckPage(True)
        sess, seen = self._run(src, access_probe=lambda: False)
        self.assertIn("need_access", seen)
        self.assertEqual(src.live_calls, 0)

    def test_synthetic_scroller_without_live_probe_unchanged(self):
        page = make_page(300, width=480, seed=13)
        src = FakePage(page, view_h=300)          # 没有 live_available
        seen = []
        run_session(src, scroller=src, view_h_px=300, auto=True, on_status=seen.append,
                    guard=300)
        self.assertIn("not_scrollable", seen)


class _BlankPage(FakePage):
    def __init__(self, blank=True):
        page = np.full((900, 480, 3), 236, dtype=np.uint8) if blank \
            else make_page(900, width=480, seed=5)
        super().__init__(page, view_h=300)


class TestEngineScreenProbe(unittest.TestCase):
    def test_blank_first_frame_and_revoked_is_need_screen(self):
        src = _BlankPage(blank=True)
        seen = []
        sess = run_session(src, scroller=src, view_h_px=300, auto=True, on_status=seen.append,
                           screen_probe=lambda: False, guard=50)
        self.assertEqual(sess.status, "need_screen")
        self.assertEqual(sess.n_used, 0, "没权限的空帧不许进画布")
        self.assertEqual(src.steps, [], "没权限还在自动滚")

    def test_blank_first_frame_but_granted_is_legit_content(self):
        src = _BlankPage(blank=True)
        seen = []
        run_session(src, scroller=src, view_h_px=300, auto=True, on_status=seen.append,
                    screen_probe=lambda: True, guard=50)
        self.assertNotIn("need_screen", seen, "纯色页面是合法内容")
        for probe in (lambda: None, None):
            seen = []
            run_session(_BlankPage(blank=True), view_h_px=300, auto=False,
                        on_status=seen.append, screen_probe=probe, guard=20)
            self.assertNotIn("need_screen", seen)

    def test_textured_first_frame_never_probes(self):
        calls = []
        src = _BlankPage(blank=False)
        run_session(src, view_h_px=300, auto=False, guard=20,
                    screen_probe=lambda: calls.append(1) or False)
        self.assertEqual(calls, [], "有纹理的首帧不该起探针子进程")

    def test_frame_is_blank(self):
        self.assertTrue(se.frame_is_blank(np.full((200, 300, 3), 40, dtype=np.uint8)))
        self.assertFalse(se.frame_is_blank(make_page(300, width=480, seed=3)))


# ============ ② 开截前闸 + 屏幕录制引导窗 ============
class _GuideCase(unittest.TestCase):
    def setUp(self):
        _FakeGuide.instances = []
        cs._GUIDE = None
        self._patches = [
            patch.object(cs.mainthread, "on_main", side_effect=_immediate),
            patch.object(cs.permission_guide, "PermissionGuide", _FakeGuide),
            patch.object(cs.telemetry, "track_permission"),
            patch.object(cs.telemetry, "track_flow"),
            patch.object(cs.permissions, "open_pane", return_value="workspace:x"),
            patch.object(cs.permissions, "request_accessibility_prompt", return_value=False),
            patch.object(cs.capture_shutter, "relaunch", return_value=True),
            patch.object(cs, "write_pending"),
            patch.object(cs, "take_pending"),
            patch.object(cs, "_notify"),
        ]
        m = [p.start() for p in self._patches]
        self.open_pane, self.relaunch = m[4], m[6]
        self.write_pending, self.take_pending, self.notify = m[7], m[8], m[9]
        self.addCleanup(lambda: [p.stop() for p in self._patches])
        self.addCleanup(lambda: setattr(cs, "_GUIDE", None))


class _SyncThread:
    def __init__(self, target=None, args=(), **kw):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class TestStartGate(_GuideCase):
    def _start(self, live, granted=False, active=None, **kw):
        sessions = []

        class _Sess:
            @classmethod
            def alloc(cls):
                return cls()

            def init(self):
                return self

            def setup(self, **k):
                sessions.append(("setup", k))

            def begin_capture(self, ns):
                sessions.append(("begin_capture", ns))

            def begin_selection(self):
                sessions.append(("begin_selection",))
        with patch.object(cs.permissions, "live_check", return_value=live) as lc, \
                patch.object(cs, "_ScrollSession", _Sess), \
                patch.object(cs, "_active", side_effect=lambda: active if sessions else None), \
                patch.dict(capture_shutter._PREFLIGHT,
                           {"ok_until": 0.0, "revoked": False, "granted": granted}), \
                patch.object(cs.threading, "Thread", _SyncThread):
            cs.start(**kw)
        return sessions, lc

    def test_confirmed_grant_opens_before_probe_returns(self):
        order = []
        real = cs.mainthread.on_main.side_effect
        with patch.object(cs, "screen_live", side_effect=lambda: order.append("probe") or True), \
                patch.object(cs.mainthread, "on_main",
                             side_effect=lambda fn: order.append("open") or real(fn)):
            sessions, _ = self._start(True, granted=True)
        self.assertEqual(order, ["open", "probe"], "确认过授权后先出框选，不等探针")
        self.assertEqual([x[0] for x in sessions], ["setup", "begin_selection"])

    def test_late_revocation_ends_session_and_opens_guide(self):
        ended = []
        active = type("S", (), {"finish": lambda self, ok, why: ended.append((ok, why))})()
        self._start(False, granted=True, active=active, rect=RECT, auto=True)
        self.assertEqual(ended, [(False, "permission")])
        self.assertEqual(len(_FakeGuide.instances), 1)
        cs.telemetry.track_flow.assert_not_called()

    def test_revoked_screen_recording_blocks_and_opens_guide(self):
        sessions, lc = self._start(False, on_done="ON_DONE", rect=RECT, auto=True)
        lc.assert_called_once_with("screen")
        self.assertEqual(sessions, [], "没有屏幕录制还开截了")
        self.assertEqual(len(_FakeGuide.instances), 1)
        g = _FakeGuide.instances[0]
        self.assertEqual((g.name, g.pane, g.shown), (cs.permissions.screen_pane_name(), "screen", 1))
        self.assertEqual(g.kw.get("interval"), 2.0, "活探针轮询 2 s 一次")
        self.assertEqual(g.kw.get("manual_title"), "先不截了")
        self.assertEqual(len(g.body), 3)
        self.assertIn(cs.permissions.screen_pane_name(), g.body[0])
        self.assertIn("开关", g.body[0])
        self.assertIn("往下滚", g.body[0], "列表长时 Shotbox 不在首屏，要提示滚动")
        self.assertIn("+", g.body[1])
        self.assertNotIn("拖", "".join(g.body), "27.3.1 上拖图标进列表被拒，不再教拖")
        self.assertIn("开关", g.body[0])
        self.assertIn("往下滚", g.body[0], "列表长时 Shotbox 不在首屏，要提示滚动")
        self.assertIn("自动继续", g.body[2])
        self.open_pane.assert_called_with("screen")
        self.assertIs(cs._GUIDE, g)
        self.assertEqual(cs.active_status().get("reason"), "permission")

    def test_granted_or_unknown_starts_normally(self):
        for live in (True, None):
            _FakeGuide.instances = []
            sessions, _ = self._start(live, rect=RECT)
            self.assertEqual([x[0] for x in sessions], ["setup", "begin_capture"])
            self.assertEqual(_FakeGuide.instances, [])
        sessions, _ = self._start(True)
        self.assertEqual([x[0] for x in sessions], ["setup", "begin_selection"])

    def test_guide_granted_writes_pending_and_relaunches(self):
        self._start(False, on_done="ON_DONE", rect=RECT, auto=True)
        _FakeGuide.instances[0].on_granted()
        self.write_pending.assert_called_once_with(RECT, auto=True)
        self.relaunch.assert_called_once()
        args, kw = self.relaunch.call_args
        self.assertEqual(args[0], "screen_recording")
        self.assertEqual(kw.get("marker"), capture_shutter._RESTART_MARKER)
        self.assertGreaterEqual(kw.get("delay", 0), 1.0)
        self.assertIsNone(cs._GUIDE)

    def test_hotkey_path_without_rect_resumes_from_selection(self):
        """⌥⌘K 还没框选就被拦：pending 记 rect=None → 重启后从框选开始。"""
        self._start(False, auto=None)
        _FakeGuide.instances[0].on_granted()
        self.write_pending.assert_called_once_with(None, auto=None)

    def test_no_relaunch_drops_pending_and_hints(self):
        self.relaunch.return_value = False
        self._start(False, rect=RECT)
        _FakeGuide.instances[0].on_granted()
        self.take_pending.assert_called_once()
        self.assertIn("退出 Shotbox 再打开", self.notify.call_args[0][0])

    def test_poll_uses_live_probe_with_fallback(self):
        self._start(False, rect=RECT)
        g = _FakeGuide.instances[0]
        with patch.object(cs.permissions, "live_check", return_value=False):
            self.assertFalse(g.poll_fn())
        with patch.object(cs.permissions, "live_check", return_value=True):
            self.assertTrue(g.poll_fn())
        with patch.object(cs.permissions, "live_check", return_value=None), \
                patch.object(cs.permissions, "screen_recording_ok", return_value=False):
            self.assertFalse(g.poll_fn())

    def test_manual_button_just_closes(self):
        self._start(False, rect=RECT)
        g = _FakeGuide.instances[0]
        g.on_manual()
        self.assertIsNone(cs._GUIDE)
        self.relaunch.assert_not_called()


class TestScreenHandoffFromFirstFrame(_GuideCase):
    def test_need_screen_status_opens_guide_and_ends_session(self):
        s = bare_session(statusLab=_FakeLabel(), countLab=_FakeLabel(), autoBtn=_FakeLabel(),
                         on_done="ON_DONE")
        s._flow = flow = _FakeFlow()
        s.toolbar, s.outline, s.preview = _FakePanel(), _FakePanel(), _FakePanel()
        self.addCleanup(s.stop.set)
        with patch.object(cs, "NSEvent", type("E", (), {"removeMonitor_": staticmethod(
                lambda m: None)})()), \
                patch.object(cs.threading, "Thread", _SyncThread):
            s._on_status("need_screen")
        self.assertEqual(len(_FakeGuide.instances), 1)
        g = _FakeGuide.instances[0]
        self.assertEqual(g.pane, "screen")
        self.assertEqual(g.closed, 0, "会话收掉时引导窗不许跟着关")
        self.assertTrue(s.stop.is_set())
        self.assertEqual(flow.calls, [(False, "permission")])
        self.assertIsNone(s.saved_path)
        g.on_granted()
        self.write_pending.assert_called_once_with(RECT, auto=True)


class TestAccessPrefetch(unittest.TestCase):
    def test_first_ask_never_waits_then_asks_live(self):
        gate = threading.Event()

        class Sc:
            calls = 0

            def live_available(self):
                Sc.calls += 1
                if Sc.calls == 1:
                    gate.wait(2.0)
                return False
        p = cs._AccessPrefetch(Sc())
        self.assertIsNone(p(), "探针没回来：照常开滚")
        gate.set()
        self.assertIs(p(), False, "两个方向都不动时现查，撤销要看得到")

    def test_scroller_grant_is_sticky_until_live_says_revoked(self):
        class Q:
            n = 0

            def CGPreflightPostEventAccess(self):
                Q.n += 1
                return True
        sc = se.CGScroller.__new__(se.CGScroller)
        sc._q = Q()
        with patch.object(se.CGScroller, "granted", False):
            self.assertTrue(sc.available() and sc.available())
            self.assertEqual(Q.n, 1)
            with patch.object(permissions, "live_check", return_value=False):
                self.assertFalse(sc.live_available())
            self.assertFalse(se.CGScroller.granted)


class TestAccessGuidePollsLive(_GuideCase):
    def test_access_live_prefers_live_probe(self):
        class Sc:
            def __init__(self, live, avail):
                self.live, self.avail = live, avail

            def live_available(self):
                return self.live

            def available(self):
                return self.avail
        self.assertFalse(cs.access_live(Sc(False, True)), "进程内缓存 True 不能盖过活探针")
        self.assertTrue(cs.access_live(Sc(None, True)))
        self.assertTrue(cs.access_live(Sc(True, False)))

    def test_access_poller_uses_live(self):
        class Sc:
            def live_available(self):
                return False

            def available(self):
                return True
        hit = []
        p = cs.AccessPoller(Sc(), lambda: hit.append(1), threading.Event(), interval=0.01)
        self.assertFalse(p.check())
        self.assertEqual(hit, [])


# ============ ④ 普通截图黑帧 ============
class TestShutterBlackFrame(unittest.TestCase):
    def test_unauthorized_black_frame_opens_screen_guide(self):
        with patch.object(capture_shutter.permissions, "live_check", return_value=False), \
                patch.object(capture_shutter.telemetry, "track_permission"), \
                patch.object(capture_shutter, "relaunch") as rl, \
                patch.object(capture_shutter, "_notify") as nt, \
                patch.object(cs.mainthread, "on_main", side_effect=_immediate), \
                patch.object(cs, "open_screen_guide", return_value=object()) as og, \
                patch.object(capture_shutter.permissions, "open_pane") as op:
            capture_shutter._handle_black_frame()
        og.assert_called_once_with(resume=False)
        rl.assert_not_called()
        nt.assert_not_called()
        op.assert_not_called()

    def test_guide_failure_falls_back_to_text_and_pane(self):
        with patch.object(capture_shutter.permissions, "live_check", return_value=False), \
                patch.object(capture_shutter.telemetry, "track_permission"), \
                patch.object(capture_shutter, "relaunch") as rl, \
                patch.object(capture_shutter, "_notify") as nt, \
                patch.object(cs.mainthread, "on_main", side_effect=_immediate), \
                patch.object(cs, "open_screen_guide", return_value=None), \
                patch.object(capture_shutter.permissions, "open_pane") as op:
            capture_shutter._handle_black_frame()
        rl.assert_not_called()
        nt.assert_called_once()
        op.assert_called_once_with("screen")

    def test_resume_false_guide_does_not_write_pending(self):
        _FakeGuide.instances = []
        with patch.object(cs.mainthread, "on_main", side_effect=_immediate), \
                patch.object(cs.permission_guide, "PermissionGuide", _FakeGuide), \
                patch.object(cs.permissions, "open_pane"), \
                patch.object(cs.telemetry, "track_permission"), \
                patch.object(cs.capture_shutter, "relaunch", return_value=True) as rl, \
                patch.object(cs, "write_pending") as wp:
            cs.open_screen_guide(resume=False)
            _FakeGuide.instances[0].on_granted()
        wp.assert_not_called()
        rl.assert_called_once()
        cs._GUIDE = None


if __name__ == "__main__":
    unittest.main()
