# -*- coding: utf-8 -*-
"""滚动长截图 UI 层（shotbox/capture_scroll.py）09-08 代码复核修复的无头验收。

覆盖四条：
  HIGH   ① _teardown 的 NSEvent.removeMonitor_ 必须在主线程闭包里（后台线程裸调 AppKit
         = v0.2 闪退的形状；_teardown 的两个入口都在后台线程）；
  MEDIUM ② _finalize 异常分支要给用户可见提示，不能只打日志把内容咽了；
  MEDIUM ③ shutter_used 遥测只在 ingest 成功（rec 非空）时发，与 capture_shutter 对齐；
  打磨   ④ live 预览条：整张画布等比缩到条宽，装得下给全貌，装不下贴条底显示最新内容。

2026-10-14 第一性原理重做（界面层 B 节）新增：
  ⑤ 确认窗已删：_finalize 成功即 _do_save（与普通截图一致，直接进截后卡片）；
  ⑥ 首帧前等框选覆盖层离屏（wait_window_gone，≤ 150 ms）；
  ⑦ 自动滚权限说明板状态机（假 scroller / 假引擎驱动，不开真窗口）；
  ⑧ 预览刷新移出匹配线程（_on_progress 只置位，独立线程 ≤ 5 Hz）；
  ⑨ 工具条状态文案映射。

全部不碰真实库 / 不发遥测 / 不开窗：AppKit 侧的调用点一律 patch 掉，只验证行为契约。
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import capture_scroll as cs  # noqa: E402


def bare_session(**attrs):
    """造一个只带必要属性的会话对象：绕开 setup()（它会开窗、读配置、登记为活跃会话）。"""
    s = cs._ScrollSession.alloc().init()
    s.stop = threading.Event()
    s.finalizing = False
    s.on_done = None
    s.engine = None
    s.overlay = s.toolbar = s.outline = s.preview = s.accessPanel = None
    s.previewIV = s.statusLab = s.countLab = s.autoBtn = None
    s.accessBody = s.accessGrantBtn = None
    s.access_state = "unknown"
    s._access_poller = None
    s._access_poll_interval = 1.0
    s._handoff = False
    s.sel_cg = (100.0, 120.0, 800.0, 600.0)
    s._pv_dirty = threading.Event()
    s._pv_thread = None
    s._monitor = s._key_monitor = s._key_local = None
    s._cap_thread = None
    s._pending = None
    s.saved_path = None
    s.want_auto = True
    s.state = "capturing"
    s._t_start = 0.0
    for k, v in attrs.items():
        setattr(s, k, v)
    return s


class _FakeNSEvent:
    """替身：真 NSEvent 是 ObjC 类，选择器不可 patch —— 换掉模块里那个全局名即可。"""

    def __init__(self):
        self.removed = []

    def removeMonitor_(self, m):
        self.removed.append(m)


class TestTeardownRunsOnMainThread(unittest.TestCase):
    """HIGH：removeMonitor 不许在后台线程直接调。"""

    def test_remove_monitor_only_happens_inside_the_main_thread_closure(self):
        s = bare_session(_monitor="M1", _key_monitor="M2", _key_local="M3")
        deferred = []
        ev = _FakeNSEvent()
        with patch.object(cs.mainthread, "on_main", side_effect=deferred.append), \
             patch.object(cs, "NSEvent", ev):
            s._teardown()
            self.assertEqual(ev.removed, [],
                             "_teardown 在主线程闭包之外直接调了 NSEvent.removeMonitor_")
            self.assertEqual(len(deferred), 1, "关窗 + 摘监听器应该是同一个主线程闭包")
            deferred[0]()          # 模拟主线程执行那个闭包
            self.assertEqual(ev.removed, ["M1", "M2", "M3"])
        # 三个引用都被清干净，重复 teardown 不会二次 removeMonitor
        self.assertIsNone(s._monitor)
        self.assertIsNone(s._key_monitor)
        self.assertIsNone(s._key_local)

    def test_teardown_from_background_thread_defers_everything(self):
        """真的在后台线程调一次（_finalize / _do_save 的实际形态）。"""
        s = bare_session(_monitor="M1")
        deferred = []
        ev = _FakeNSEvent()
        with patch.object(cs.mainthread, "on_main", side_effect=deferred.append), \
             patch.object(cs, "NSEvent", ev):
            t = threading.Thread(target=s._teardown, name="shotbox-scroll-fin")
            t.start()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertEqual(ev.removed, [], "后台线程里直接摘了监听器")
            self.assertEqual(len(deferred), 1)

    def test_live_list_is_emptied_under_lock(self):
        """LOW：_LIVE 的增删都在 _ACTIVE_LOCK 下，且 teardown 后自持有引用被摘掉。"""
        s = bare_session()
        with cs._ACTIVE_LOCK:
            cs._LIVE.append(s)
        try:
            with patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None):
                s._teardown()
            self.assertNotIn(s, cs._LIVE)
        finally:
            with cs._ACTIVE_LOCK:
                if s in cs._LIVE:
                    cs._LIVE.remove(s)


class _BoomEngine:
    """result() 就炸的引擎：模拟拼接/落盘阶段的意外失败。"""

    n_used = 9

    def result(self):
        raise RuntimeError("boom")

    def stats(self):
        return {}


class TestFinalizeFailureIsVisible(unittest.TestCase):
    """MEDIUM②：拼好的长图在收尾阶段丢了，用户必须看到提示。"""

    def test_finalize_exception_notifies_user(self):
        s = bare_session(engine=_BoomEngine())
        # 2026-09-18 P7-SB：异常分支新发 flow_result(capture, internal)——patch 掉
        # 真实发送/落盘，这个测试本身只关心用户提示，不关心遥测调用参数。
        with patch.object(cs, "_notify") as notify, \
             patch.object(cs.telemetry, "track"), \
             patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None):
            s._finalize(True)
        self.assertEqual(s.state, "error")
        notify.assert_called_once()
        self.assertIn("失败", notify.call_args.args[0])


class TestTelemetryGatedOnIngest(unittest.TestCase):
    """MEDIUM③：ingest 失败还发 shutter_used，会让遥测里的快门数比真实入库数虚高。"""

    def _run_save(self, rec, tmp_path):
        s = bare_session(_pending=(str(tmp_path), 1, 100, 400, {}))
        with patch.object(cs.actions, "copy_image"), \
             patch.object(cs.pipeline, "ingest", return_value=rec), \
             patch.object(cs.telemetry, "track") as track, \
             patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None), \
             patch("shotbox.overlay.present_capture"):
            s._do_save()
        return s, track

    def test_no_telemetry_when_ingest_returns_none(self):
        s, track = self._run_save(None, Path("/tmp/shotbox-ui-test-none.png"))
        # shutter_used 仍只在真正入库成功时发（既有语义未变）；capture 的
        # flow_result 是本任务新增、成功/失败都发的信号——ingest 返回 None 没有
        # 异常，从「这次滚动截图流程走完了没有」角度看仍算 ok。
        called_types = [c.args[0] for c in track.call_args_list]
        self.assertNotIn("shutter_used", called_types)
        self.assertIn("flow_result", called_types)
        track.assert_called_once_with("flow_result", extra="capture.ok", value=0)
        self.assertEqual(s.state, "saved")

    def test_telemetry_sent_when_ingest_succeeds(self):
        s, track = self._run_save({"id": 1}, Path("/tmp/shotbox-ui-test-ok.png"))
        track.assert_any_call("shutter_used", extra="scroll")
        track.assert_any_call("flow_result", extra="capture.ok", value=0)
        self.assertEqual(track.call_count, 2)


def solid(h, w, rgb):
    a = np.empty((h, w, 3), dtype=np.uint8)
    a[:, :] = rgb
    return a


class TestPreviewImage(unittest.TestCase):
    """打磨④：预览条不该再是「上半截有图、下半截大片留白」。"""

    def test_short_canvas_is_shown_whole(self):
        # 画布 400 px 高、宽 480 → 缩到条宽 144（scale=0.3）后只有 120 px < 条高 300
        parts = [solid(400, 480, (10, 20, 30))]
        im = cs.preview_image(parts, None, 144, 300)
        self.assertEqual(im.size, (144, 120), "装得下的画布应整张显示，不裁不留白逻辑")

    def test_short_canvas_includes_the_fixed_header(self):
        parts = [solid(300, 480, (10, 20, 30))]
        header = solid(60, 480, (200, 30, 30))
        im = cs.preview_image(parts, header, 144, 300)
        self.assertEqual(im.size, (144, 108))            # (60+300) * 0.3
        self.assertEqual(im.getpixel((72, 2))[0], 200, "整张画布装得下时应含固定表头")

    def test_tall_canvas_fills_the_bar_and_shows_the_bottom(self):
        """旧实现固定取尾部 3200 px：480 宽的画布缩到 144 只有 960 px 高的三分之一，
        条内下方一大片留白。现在必须填满整条，且最新内容贴条底。"""
        parts = [solid(3000, 480, (10, 20, 30)),        # 早期内容
                 solid(200, 480, (240, 250, 10))]       # 最新接到的一段（黄）
        im = cs.preview_image(parts, None, 144, 300)
        self.assertEqual(im.size, (144, 300), "预览条没有被填满")
        bottom = im.getpixel((72, 299))
        self.assertGreater(bottom[0], 200, "条底显示的不是最新接到的内容")
        self.assertLess(im.getpixel((72, 0))[0], 60, "条顶应是更早的内容")

    def test_exactly_3200_tail_rule_is_gone(self):
        """回归钉子：宽 480 的画布，尾部 3200 px 缩放后只有 960 px（>300 条高），
        但旧规则在窄画布上就会露馅 —— 宽 1600 时 scale=0.09，3200 px 只剩 288 px < 300。"""
        parts = [solid(4000, 1600, (10, 20, 30)), solid(400, 1600, (240, 250, 10))]
        im = cs.preview_image(parts, None, 144, 300)
        self.assertEqual(im.size, (144, 300))

    def test_empty_parts_returns_none(self):
        self.assertIsNone(cs.preview_image([], None, 144, 300))


# ====================== 2026-10-14 重做新增 ======================
def _immediate(fn):
    fn()


class _Canvas:
    """result() 给一张足够高的画布、stats() 带新旧键的假引擎。"""

    n_used = 5
    parts = []
    header = None

    def result(self):
        return solid(300, 120, (10, 20, 30))

    def stats(self):
        return {"screens": 2.0, "segments": 3, "direction": "both", "gaps": 0}


class TestConfirmWindowIsGone(unittest.TestCase):
    """⑤ 完成即到手：不再有确认窗，_finalize 成功路径直接 _do_save。"""

    def test_confirm_window_symbols_removed(self):
        for name in ("_ConfirmWindow",):
            self.assertFalse(hasattr(cs, name), name)
        for name in ("_show_confirm", "onConfirmSave_", "onConfirmCopy_", "onConfirmRetry_",
                     "onConfirmCancel_", "_close_confirm", "_drop_pending"):
            self.assertFalse(hasattr(cs._ScrollSession, name), name)

    def test_finalize_success_goes_straight_to_save(self):
        s = bare_session(engine=_Canvas())
        saved = []
        with patch.object(cs, "SHOT_DIR", "/tmp/shotbox-ui-test-shots"), \
             patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None), \
             patch.object(s, "_do_save", side_effect=lambda: saved.append(s.state)):
            s._finalize(True)
        self.assertEqual(saved, ["saving"], "成功路径应直接 _do_save，且 state=saving")
        self.assertTrue(s._pending[0].endswith(".png"))
        try:
            Path(s._pending[0]).unlink()
        except OSError:
            pass

    def test_start_still_accepts_confirm_kwarg(self):
        """web.py / e2e 仍传 confirm=…：参数要收下但不影响流程。"""
        with patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None):
            cs.start(confirm=False)
            cs.start(confirm=True)


class TestWaitOverlayGone(unittest.TestCase):
    """⑥ 首帧前确认覆盖层离屏：id 841 首帧带着手柄与蓝边。"""

    def test_returns_true_once_window_leaves_list(self):
        seq = iter([{1, 42}, {1, 42}, {1}])
        sleeps = []
        ok = cs.wait_window_gone(42, list_fn=lambda: next(seq), sleep=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [0.01, 0.01], "每 10 ms 轮询一次")

    def test_times_out_at_150ms_and_reports_false(self):
        now = [0.0]

        def fake_sleep(d):
            now[0] += d
        ok = cs.wait_window_gone(42, list_fn=lambda: {42}, sleep=fake_sleep,
                                 clock=lambda: now[0])
        self.assertFalse(ok)
        self.assertLessEqual(now[0], 0.16 + 1e-9, "上限 150 ms")

    def test_no_window_number_means_nothing_to_wait(self):
        self.assertTrue(cs.wait_window_gone(None, list_fn=lambda: self.fail("不该查")))


class _FakeScroller:
    def __init__(self, available=False):
        self._avail = available
        self.requests = 0
        self.prepared = 0

    def available(self):
        return self._avail

    def request_access(self):
        self.requests += 1
        return False

    def prepare(self):
        self.prepared += 1

    def restore(self):
        pass


class _NewEngine:
    """新契约引擎：有 access_granted()。"""

    def __init__(self, scroller):
        self.scroller = scroller
        self.mode = "manual"
        self.granted = threading.Event()
        self.parts = []
        self.header = None

    def access_granted(self):
        self.mode = "auto"
        self.granted.set()


class _OldEngine:
    """旧引擎：没有 access_granted()，UI 要兜底 prepare() + 切自动。"""

    def __init__(self, scroller):
        self.scroller = scroller
        self.mode = "manual"


class _FakePanel:
    def __init__(self):
        self.closed = False

    def orderOut_(self, _):
        self.closed = True


class _FakeLabel:
    def __init__(self):
        self.text = None
        self.hidden = False
        self.frames = []

    def setStringValue_(self, t):
        self.text = t

    def setTextColor_(self, c):
        pass

    def setFrame_(self, r):
        self.frames.append(r)

    def setHidden_(self, h):
        self.hidden = h

    def setTitle_(self, t):
        self.text = t


class TestAccessPanelStateMachine(unittest.TestCase):
    """⑦ 无辅助功能权限不再静默降手动：弹说明板 → 去授权 → 轮询 → 当场切自动。"""

    def _session(self, engine):
        s = bare_session(engine=engine, statusLab=_FakeLabel(), countLab=_FakeLabel(),
                         autoBtn=_FakeLabel())
        s._access_poll_interval = 0.01
        self.built = []

        def build():
            p = _FakePanel()
            self.built.append(p)
            return p
        self._patches = [
            patch.object(cs.mainthread, "on_main", side_effect=_immediate),
            patch.object(s, "_build_access_panel", side_effect=build),
            # 引导窗建不出来的兜底路径（小板文案 + AccessPoller）；引导窗接线见
            # TestPermissionGuideWiring。测试里绝不真建 AppKit 窗口。
            patch.object(s, "_handoff_to_guide", return_value=False),
            patch.object(cs.telemetry, "track_permission"),
            patch.object(cs.permissions, "open_pane"),
            patch.object(cs.permissions, "request_accessibility_prompt", return_value=False),
            patch.object(cs.config, "update_config"),
        ]
        mocks = [p.start() for p in self._patches]
        self.track_perm, self.open_pane, self.update_cfg = mocks[3], mocks[4], mocks[6]
        self.addCleanup(lambda: [p.stop() for p in self._patches])
        self.addCleanup(s.stop.set)
        return s

    def test_panel_shown_once_and_toolbar_says_waiting(self):
        s = self._session(_NewEngine(_FakeScroller(False)))
        s._show_access_panel()
        s._show_access_panel()
        s._on_status("need_access")                  # 引擎也报一次：不许叠第二块板
        self.assertEqual(len(self.built), 1)
        self.assertEqual(s.access_state, "prompt")
        self.assertEqual(s.statusLab.text, "等待辅助功能授权 · 也可以直接手动滚")

    def test_grant_requests_access_polls_and_switches_to_auto(self):
        sc = _FakeScroller(False)
        eng = _NewEngine(sc)
        s = self._session(eng)
        s._show_access_panel()
        s.onAccessGrant_(None)
        self.assertEqual(sc.requests, 1, "去授权 = CGRequestPostEventAccess 一次")
        self.assertEqual(s.access_state, "waiting")
        self.assertTrue(s._access_poller.alive(), "去授权后要轮询")
        time.sleep(0.05)
        self.assertFalse(eng.granted.is_set(), "没授权前不许切自动")
        sc._avail = True
        self.assertTrue(eng.granted.wait(1.0), "授权后没调 engine.access_granted()")
        s._access_poller.thread.join(1.0)
        self.assertFalse(s._access_poller.alive(), "授权后轮询线程要退出")
        self.assertEqual(s.access_state, "granted")
        self.assertTrue(self.built[0].closed, "授权后说明板要收起")
        self.assertIsNone(s.accessPanel)
        self.track_perm.assert_any_call("accessibility", "granted")
        self.assertEqual(s.statusLab.text, "截长图中 · 上下滚动都行")
        self.assertEqual(s.autoBtn.text, "■")

    def test_second_grant_click_opens_settings_pane(self):
        sc = _FakeScroller(False)
        s = self._session(_NewEngine(sc))
        s._show_access_panel()
        s.onAccessGrant_(None)
        s.onAccessGrant_(None)
        # 10-15 作者 实测「点了打不开」：每次点都要既把 App 加进列表（request）又直接开面板
        self.assertEqual(sc.requests, 2, "每次点都要调 request，把 Shotbox 加进辅助功能列表")
        self.assertEqual(self.open_pane.call_count, 2)
        self.open_pane.assert_called_with("accessibility")

    def test_manual_dismisses_without_writing_config(self):
        sc = _FakeScroller(False)
        s = self._session(_NewEngine(sc))
        s._show_access_panel()
        s.onAccessGrant_(None)
        poller = s._access_poller
        s.onAccessManual_(None)
        poller.thread.join(1.0)
        self.assertFalse(poller.alive(), "这次手动滚 → 停轮询")
        self.assertTrue(self.built[0].closed)
        self.assertEqual(s.access_state, "manual")
        self.update_cfg.assert_not_called()
        s._on_status("need_access")                  # 引擎再报也不重弹
        self.assertEqual(len(self.built), 1)
        s.toggle_auto()                              # 用户主动点 ▶ → 强制再弹
        self.assertEqual(len(self.built), 2)

    def test_old_engine_fallback_prepares_and_switches_mode(self):
        sc = _FakeScroller(False)
        eng = _OldEngine(sc)
        s = self._session(eng)
        s._show_access_panel()
        s._on_access_granted()
        self.assertEqual(sc.prepared, 1)
        self.assertEqual(eng.mode, "auto")

    def test_poller_exits_when_session_stops(self):
        sc = _FakeScroller(False)
        s = self._session(_NewEngine(sc))
        s._show_access_panel()
        s.onAccessGrant_(None)
        poller = s._access_poller
        with patch.object(cs, "NSEvent", _FakeNSEvent()):
            s._teardown()
        poller.thread.join(1.0)
        self.assertFalse(poller.alive(), "会话结束轮询线程必须退出")

    def test_no_panel_without_scroller(self):
        s = self._session(_OldEngine(None))
        s._show_access_panel(force=True)
        self.assertEqual(self.built, [])


class _FakeGuide:
    """替身 PermissionGuide：记录构造参数，show/close 不碰 AppKit。"""
    instances = []

    def __init__(self, name, pane, body, poll_fn, on_granted, on_manual=None, on_reopen=None,
                 **kw):
        self.name, self.pane, self.body = name, pane, body
        self.poll_fn, self.on_granted = poll_fn, on_granted
        self.on_manual, self.on_reopen = on_manual, on_reopen
        self.kw = kw
        self.shown = 0
        self.closed = 0
        _FakeGuide.instances.append(self)

    def show(self):
        self.shown += 1

    def close(self, reason="closed"):
        self.closed += 1


class TestPermissionGuideWiring(unittest.TestCase):
    """卡 D + 卡 E：「去授权」→ 打开设置 + 弹引导窗，且**本次会话整个收掉**（不挡系统设置）；
    引导窗由模块持有、会话结束后仍存活：授权 → 写 pending + 重启续截；这次手动滚 → 同一区域
    重开手动会话；用户 Esc / ✕ 取消会话时引导窗也关。测试里绝不真建窗、绝不真重启。"""

    def _session(self, engine):
        _FakeGuide.instances = []
        cs._GUIDE = None
        s = bare_session(engine=engine, statusLab=_FakeLabel(), countLab=_FakeLabel(),
                         autoBtn=_FakeLabel(), on_done="ON_DONE")
        self.built = []

        def build():
            p = _FakePanel()
            self.built.append(p)
            return p
        self.flow = _FakeFlow()
        s._flow = self.flow
        self._patches = [
            patch.object(cs.mainthread, "on_main", side_effect=_immediate),
            patch.object(s, "_build_access_panel", side_effect=build),
            patch.object(cs.permission_guide, "PermissionGuide", _FakeGuide),
            patch.object(cs.telemetry, "track_permission"),
            patch.object(cs.permissions, "open_pane", return_value="workspace:x"),
            patch.object(cs.permissions, "request_accessibility_prompt", return_value=False),
            patch.object(cs.config, "update_config"),
            patch.object(cs, "NSEvent", _FakeNSEvent()),
            patch.object(cs, "start"),
            patch.object(cs.capture_shutter, "relaunch", return_value=True),
            patch.object(cs, "write_pending"),
            patch.object(cs, "take_pending"),
            patch.object(cs, "_notify"),
        ]
        mocks = [p.start() for p in self._patches]
        self.open_pane = mocks[4]
        self.start, self.relaunch = mocks[8], mocks[9]
        self.write_pending, self.take_pending, self.notify = mocks[10], mocks[11], mocks[12]
        ps = self._patches
        self.addCleanup(lambda: [p.stop() for p in ps])     # 绑定本次的补丁，别在清理时读 self
        self.addCleanup(s.stop.set)
        self.addCleanup(lambda: setattr(cs, "_GUIDE", None))
        return s

    def _grant_click(self, s):
        """点「去授权」；finish 起的收尾线程同步跑完（_finalize → _teardown）。"""
        s._show_access_panel()
        real_thread = threading.Thread

        class _SyncThread:
            """收尾线程同步跑：start() 时当场跑完 target。"""

            def __init__(self, target=None, args=(), **kw):
                self.target, self.args = target, args

            def start(self):
                t = real_thread(target=self.target, args=self.args, daemon=True)
                t.start()
                t.join(2.0)

            def is_alive(self):
                return False

        def sync_thread(*a, **kw):
            return _SyncThread(*a, **kw)
        with patch.object(cs.threading, "Thread", side_effect=sync_thread):
            s.onAccessGrant_(None)

    def test_grant_hands_off_to_guide_and_closes_session(self):
        sc = _FakeScroller(False)
        s = self._session(_NewEngine(sc))
        s.toolbar, s.outline, s.preview = _FakePanel(), _FakePanel(), _FakePanel()
        tb, ol, pv = s.toolbar, s.outline, s.preview
        self._grant_click(s)
        self.assertEqual(len(_FakeGuide.instances), 1, "去授权后要建引导窗")
        g = _FakeGuide.instances[0]
        self.assertEqual(g.shown, 1)
        self.assertEqual((g.name, g.pane), ("辅助功能", "accessibility"))
        self.assertIs(cs._GUIDE, g, "引导窗要由模块持有（会话散场后仍存活）")
        self.assertEqual(g.closed, 0, "会话收掉时引导窗不许跟着关")
        self.assertIsNone(g.kw.get("stop"), "引导窗不能挂会话的 stop（会话一停轮询就断）")
        self.assertEqual(g.kw.get("granted_text"), "✓ 已授权 · 正在重新打开 Shotbox…")
        self.assertIn("退出 Shotbox 再打开一次", g.kw.get("note", ""))
        # 会话整个收掉：小板、工具条、边框、预览全关，引擎停，流程记 permission
        self.assertTrue(self.built[0].closed, "小板要收起")
        self.assertTrue(tb.closed and ol.closed and pv.closed, "截图界面没收掉，会挡住系统设置")
        self.assertTrue(s.stop.is_set(), "引擎没停")
        self.assertTrue(s.finalizing)
        self.assertEqual(s.state, "cancelled")
        self.assertEqual(self.flow.calls, [(False, "permission")])
        self.assertIsNone(s.saved_path, "去授权不许存图")
        self.assertIsNone(s._access_poller, "引导窗自己轮询，会话不再另起 AccessPoller")
        self.assertEqual(sc.requests, 1)
        self.open_pane.assert_called_with("accessibility")
        self.assertFalse(g.poll_fn())
        sc._avail = True
        self.assertTrue(g.poll_fn(), "poll_fn 读的就是 scroller.available()")

    def test_guide_granted_writes_pending_and_relaunches(self):
        s = self._session(_NewEngine(_FakeScroller(False)))
        self._grant_click(s)
        g = _FakeGuide.instances[0]
        g.on_granted()                               # 引导窗：✓ 状态行 → 关窗 → 回调
        self.write_pending.assert_called_once_with((100.0, 120.0, 800.0, 600.0), auto=True)
        self.relaunch.assert_called_once()
        args, kw = self.relaunch.call_args
        self.assertEqual(args[0], "accessibility")
        self.assertEqual(kw.get("marker"), cs._AX_RESTART_MARKER, "防循环标记没带上")
        self.assertIn("正在重新打开", kw.get("notify", ""))
        self.assertGreaterEqual(kw.get("delay", 0), 1.0, "要先提示、约 1 s 后再重启")
        self.start.assert_not_called()
        self.assertIsNone(cs._GUIDE)

    def test_guide_granted_without_relaunch_continues_in_process(self):
        """5 分钟内已因授权重启过（防循环）：不再重启，本进程同一区域接着自动滚。"""
        s = self._session(_NewEngine(_FakeScroller(False)))
        self.relaunch.return_value = False
        self._grant_click(s)
        _FakeGuide.instances[0].on_granted()
        self.take_pending.assert_called_once()       # 没重启就别留 pending
        self.start.assert_called_once_with(on_done="ON_DONE",
                                           rect=(100.0, 120.0, 800.0, 600.0), auto=True)

    def test_guide_manual_restarts_manual_session_same_rect(self):
        s = self._session(_NewEngine(_FakeScroller(False)))
        self._grant_click(s)
        g = _FakeGuide.instances[0]
        n = self.open_pane.call_count
        g.on_reopen()
        self.assertEqual(self.open_pane.call_count, n + 1)
        g.on_manual()
        self.start.assert_called_once_with(on_done="ON_DONE",
                                           rect=(100.0, 120.0, 800.0, 600.0), auto=False)
        self.assertIsNone(cs._GUIDE)
        self.relaunch.assert_not_called()

    def test_user_cancel_closes_guide(self):
        """会话被用户 Esc / ✕ 取消时引导窗也关（去授权交接那一次除外）。"""
        s = self._session(_NewEngine(_FakeScroller(False)))
        g = _FakeGuide("辅助功能", "accessibility", [], lambda: False, lambda: None)
        cs._GUIDE = g
        with patch.object(cs.threading, "Thread"):   # 不真跑 _finalize
            s.finish(False)
        self.assertEqual(g.closed, 1)
        self.assertIsNone(cs._GUIDE)

    def test_done_or_teardown_keeps_guide(self):
        s = self._session(_NewEngine(_FakeScroller(False)))
        g = _FakeGuide("辅助功能", "accessibility", [], lambda: False, lambda: None)
        cs._GUIDE = g
        s._teardown()
        s2 = bare_session(engine=_NewEngine(_FakeScroller(False)), statusLab=_FakeLabel(),
                          countLab=_FakeLabel(), autoBtn=_FakeLabel())
        self.addCleanup(s2.stop.set)
        with patch.object(cs.threading, "Thread"):
            s2.finish(True)
        self.assertEqual(g.closed, 0)
        self.assertIs(cs._GUIDE, g)

    def test_second_handoff_replaces_previous_guide(self):
        s = self._session(_NewEngine(_FakeScroller(False)))
        old = _FakeGuide("辅助功能", "accessibility", [], lambda: False, lambda: None)
        cs._GUIDE = old
        self._grant_click(s)
        self.assertEqual(old.closed, 1)
        self.assertIs(cs._GUIDE, _FakeGuide.instances[-1])

    def test_guide_build_failure_falls_back_to_poller(self):
        sc = _FakeScroller(False)
        s = self._session(_NewEngine(sc))

        class _Boom(_FakeGuide):
            def show(self):
                raise RuntimeError("no window server")
        with patch.object(cs.permission_guide, "PermissionGuide", _Boom):
            s._show_access_panel()
            s.onAccessGrant_(None)
        self.assertIsNone(cs._GUIDE)
        self.assertFalse(s.stop.is_set(), "建不出引导窗：会话保留")
        self.assertIsNotNone(s.accessPanel, "建不出引导窗：小板留着")
        self.assertTrue(s._access_poller.alive(), "兜底 AccessPoller 要起来")


class _FakeFlow:
    def __init__(self):
        self.calls = []

    def finish(self, ok, reason=None):
        self.calls.append((ok, reason))


class TestAccessPollerUnit(unittest.TestCase):
    def test_calls_on_granted_exactly_once(self):
        sc = _FakeScroller(True)
        hits = []
        p = cs.AccessPoller(sc, lambda: hits.append(1), threading.Event(), interval=0.01)
        p.start()
        p.thread.join(1.0)
        self.assertEqual(hits, [1])
        self.assertTrue(p.granted)

    def test_cancel_stops_loop(self):
        p = cs.AccessPoller(_FakeScroller(False), lambda: None, threading.Event(), interval=5)
        p.start()
        p.cancel()
        p.thread.join(1.0)
        self.assertFalse(p.alive())


class TestPreviewOffMatchThread(unittest.TestCase):
    """⑧ 匹配线程上不再做 PIL 缩放 + PNG 编码。"""

    def test_on_progress_only_sets_flag(self):
        s = bare_session(engine=_NewEngine(None))
        with patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None), \
             patch.object(s, "_refresh_preview") as refresh:
            for _ in range(10):
                s._on_progress(s.engine)
        refresh.assert_not_called()
        self.assertTrue(s._pv_dirty.is_set())

    def test_worker_throttles_to_5hz_and_exits_on_stop(self):
        s = bare_session(engine=_NewEngine(None))
        calls = []

        def fake_refresh():
            calls.append((time.monotonic(), threading.current_thread().name))
            return True
        with patch.object(cs.mainthread, "on_main", side_effect=lambda fn: None), \
             patch.object(s, "_refresh_preview", side_effect=fake_refresh):
            s._start_preview_worker()
            t_end = time.monotonic() + 0.65
            while time.monotonic() < t_end:          # 匹配线程疯狂回调
                s._on_progress(s.engine)
                time.sleep(0.005)
            s.stop.set()
            s._pv_thread.join(1.0)
        self.assertFalse(s._pv_thread.is_alive(), "会话结束预览线程必须退出")
        self.assertGreaterEqual(len(calls), 1)
        self.assertLessEqual(len(calls), 4, "≤ 5 Hz 节流：0.65 s 内最多 4 次")
        self.assertTrue(all(n == "shotbox-scroll-preview" for _, n in calls))
        gaps = [b[0] - a[0] for a, b in zip(calls, calls[1:])]
        self.assertTrue(all(g >= 0.19 for g in gaps), gaps)


class TestStatusTexts(unittest.TestCase):
    """⑨ 文案按方案 §三；miss / bottom 不再出现。"""

    def test_mapping(self):
        self.assertNotIn("miss", cs.STATUS_TEXTS)
        self.assertNotIn("bottom", cs.STATUS_TEXTS)
        for k in ("capturing", "gap", "edge", "full", "not_scrollable", "auto_failed",
                  "need_access", "bottom_uncertain", "done", "error"):
            self.assertIn(k, cs.STATUS_TEXTS)
        self.assertEqual(cs.STATUS_TEXTS["gap"][0], "跳过了一段 · 往回滚一点就接上")
        self.assertEqual(cs.STATUS_TEXTS["gap"][1], cs._WARN)
        self.assertEqual(cs.STATUS_TEXTS["capturing"][1], cs._ACCENT)

    def test_long_warning_takes_the_count_slot(self):
        s = bare_session(statusLab=_FakeLabel(), countLab=_FakeLabel(), autoBtn=_FakeLabel())
        with patch.object(cs.mainthread, "on_main", side_effect=_immediate):
            s._on_status("auto_failed")
            self.assertTrue(s.countLab.hidden)
            self.assertEqual(s.autoBtn.text, "▶")
            s._on_status("capturing")
            self.assertFalse(s.countLab.hidden)


if __name__ == "__main__":
    unittest.main(verbosity=2)
