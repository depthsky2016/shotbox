# -*- coding: utf-8 -*-
"""快捷键录制与文件夹选择的接线（Shotbox 这一侧）：评审 M1 / M2 / M3 / L10 的回归用例。

test_settings_api.py 里的 HotkeyRecordSession 用例只覆盖状态机本身（全替身回调）；这里覆盖它接进 Shotbox 之后的部分：
- 录制状态机的锁与热键助手的锁（_hotkey_lock）不能互等（M1，原本会永久死锁，退出时 App 也会卡死）；
- 主线程监听回调只决定吞不吞键，冲突判定 / 落盘 / 重启助手在后台线程（M3）；
- record_hotkey 停助手、装监听、8 秒超时都走通；录制中 _start_hotkey 延后；装监听失败按取消收尾（L10）；
- 文件夹选择面板：设置窗口开着挂 sheet、不在时用非模态面板、绝不 runModal；超时会收掉面板（M2）。

用 Shotbox.__new__ 绕开 __init__ 的重型副作用（参照 tests/test_hotkey_lock.py）；AppKit 的面板 / 监听用替身，
主线程派发 mainthread.on_main 换成「记下来、不执行」的记录器；配置、数据库在临时目录里，不碰真实 HOME。
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import clipboard_store, config, db
import shotbox.app as app_mod

NS_CMD, NS_SHIFT, NS_OPT, NS_CTRL = 1 << 20, 1 << 17, 1 << 19, 1 << 18


def wait_until(pred, timeout=3.0, step=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


class _WiringBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="shotbox-record-wiring-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        data = root / "data"
        data.mkdir()
        for attr, val in (("DB_PATH", data / "shotbox-test.db"), ("DATA", data), ("CONFIG_PATH", data / "config.json")):
            p = mock.patch.object(config, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(config, "default_screenshot_dir", lambda: str(root))
        p.start()
        self.addCleanup(p.stop)
        db.init()
        clipboard_store.init()

        fake_bin = root / "fake-hotkey-bin"
        fake_bin.write_text("")
        self.alive, self.spawned = set(), []
        self._pid = 2000
        self._pid_lock = threading.Lock()

        def fake_spawn(path, argv, env, file_actions=None):
            with self._pid_lock:
                self._pid += 1
                self.alive.add(self._pid)
                self.spawned.append(self._pid)
                return self._pid

        def fake_kill(pid, sig):
            with self._pid_lock:
                self.alive.discard(pid)

        for target, name, repl in ((app_mod, "HOTKEY_BIN", str(fake_bin)),
                                   (app_mod.os, "posix_spawn", fake_spawn),
                                   (app_mod.os, "kill", fake_kill),
                                   (app_mod.os, "waitpid", lambda pid, opts: (pid, 0))):
            p = mock.patch.object(target, name, repl)
            p.start()
            self.addCleanup(p.stop)

        self.main_calls = []   # 派发到主线程的任务：只记下来，不执行（单测里没有主线程 runloop）
        p = mock.patch.object(app_mod.mainthread, "on_main", lambda fn: self.main_calls.append(fn))
        p.start()
        self.addCleanup(p.stop)

        obj = app_mod.Shotbox.__new__(app_mod.Shotbox)
        obj.hotkey_pid = None
        obj._hotkey_lock = threading.RLock()
        obj._record_monitor = None
        obj._pick_lock = threading.Lock()
        obj._record = obj._make_record_session()
        self.obj = obj
        self.addCleanup(self._release_helper)

    def _release_helper(self):
        # 用例失败（死锁）时锁可能被卡住的线程占着：别在清理里陪着卡死，等 1 秒拿不到就放弃
        if self.obj._hotkey_lock.acquire(timeout=1):
            try:
                self.obj._stop_hotkey_locked()
            finally:
                self.obj._hotkey_lock.release()

    def state(self):
        return self.obj._record.status()["state"]


class TestRecordLocking(_WiringBase):
    def test_resolve_and_watchdog_restart_do_not_deadlock(self):
        """评审 M1：冲突待决时助手意外退出，看门狗（持 _hotkey_lock → 查 is_recording）与「替换」
        （写配置 → 重启助手）重叠。旧实现一个持录制锁等助手锁、一个持助手锁等录制锁，永久互等。"""
        obj = self.obj
        gate = threading.Event()
        real_commit = app_mod._commit_recorded_combo

        def slow_commit(*a):          # 「替换」写配置期间，让看门狗先拿到助手锁
            gate.set()
            time.sleep(0.3)
            return real_commit(*a)

        with mock.patch.object(app_mod, "_commit_recorded_combo", slow_commit):
            obj._record = obj._make_record_session()
        self.assertTrue(obj._start_hotkey())
        obj._record.start("shutter_window")
        self.assertTrue(obj._record.feed(18, NS_SHIFT | NS_CMD, "!"))   # ⇧⌘1 = 截取文字 → 冲突，按旧配置重启助手
        self.assertEqual(self.state(), "conflict")

        results = []
        with mock.patch.object(obj, "_hotkey_alive", return_value=False):   # 助手「死了」
            t_res = threading.Thread(target=lambda: results.append(obj._record.resolve("replace")), daemon=True)
            t_dog = threading.Thread(target=lambda: (gate.wait(3), obj._hotkey_watchdog_tick()), daemon=True)
            t_res.start()
            t_dog.start()
            t_res.join(4)
            t_dog.join(4)
            self.assertFalse(t_res.is_alive(), "resolve 线程卡住：录制锁与助手锁互等")
            self.assertFalse(t_dog.is_alive(), "看门狗线程卡住：录制锁与助手锁互等")
        self.assertEqual(results, [{"ok": True, "state": "saved"}])

        st = []
        t_st = threading.Thread(target=lambda: st.append(obj._record.status()), daemon=True)
        t_st.start()
        t_st.join(2)
        self.assertFalse(t_st.is_alive(), "status() 卡住")
        self.assertEqual(st[0]["state"], "saved")
        self.assertIsNotNone(obj.hotkey_pid)
        self.assertEqual(self.alive, {obj.hotkey_pid}, "只剩一个助手进程，没有孤儿")
        disk = config.load_config()["hotkeys"]
        self.assertEqual((disk["shutter_window"]["label"], disk["shutter_window"]["enabled"]), ("⇧⌘1", True))
        self.assertFalse(disk["capture_text"]["enabled"])

    def test_is_recording_never_waits_for_a_slow_commit(self):
        """评审 M3 的前提：录制中落盘可能很慢，主线程监听与助手重启读 is_recording() 不能被它挡住。"""
        obj = self.obj
        in_commit, release = threading.Event(), threading.Event()

        def slow_commit(*a):
            in_commit.set()
            release.wait(5)

        with mock.patch.object(app_mod, "_commit_recorded_combo", slow_commit):
            obj._record = obj._make_record_session()
        obj._record.start("shutter_window")
        t = threading.Thread(target=lambda: obj._record.feed(13, NS_OPT | NS_CTRL, "w"), daemon=True)   # ⌃⌥W 无冲突
        t.start()
        self.assertTrue(in_commit.wait(3))
        t0 = time.time()
        self.assertTrue(obj._record.is_recording())
        self.assertLess(time.time() - t0, 0.2, "is_recording 被落盘挡住")
        release.set()
        t.join(3)
        self.assertFalse(obj._record.is_recording())

    def test_status_waits_for_helper_restart_before_reporting_saved(self):
        """前端读到 saved 时新键已经生效：收尾（重启助手）没做完，status() 不返回。"""
        in_restart, release = threading.Event(), threading.Event()

        def slow_restart():
            in_restart.set()
            release.wait(5)

        sess = app_mod.HotkeyRecordSession(
            get_hotkeys=lambda: config.default_hotkeys(), get_snippets=lambda: [],
            commit=lambda *a: None, stop_listening=None, restart=slow_restart)
        sess.start("shutter_window")
        t = threading.Thread(target=lambda: sess.feed(13, NS_OPT | NS_CTRL, "w"), daemon=True)
        t.start()
        self.assertTrue(in_restart.wait(3))
        got = []
        poll = threading.Thread(target=lambda: got.append(sess.status()["state"]), daemon=True)
        poll.start()
        poll.join(0.3)
        self.assertTrue(poll.is_alive(), "重启助手还没做完，status() 就返回了")
        release.set()
        poll.join(3)
        t.join(3)
        self.assertEqual(got, ["saved"])


class _FakeEvent:
    def __init__(self, key_code, flags, chars=""):
        self._k, self._f, self._c = key_code, flags, chars

    def keyCode(self):
        return self._k

    def modifierFlags(self):
        return self._f

    def charactersIgnoringModifiers(self):
        return self._c


def _fake_nsevent(fail=False):
    """NSEvent 替身：收下本地监听的 handler，记录 removeMonitor。"""
    class FakeNSEvent:
        handler = None
        removed = []

        @staticmethod
        def addLocalMonitorForEventsMatchingMask_handler_(mask, handler):
            if fail:
                raise RuntimeError("no monitor")
            FakeNSEvent.handler = handler
            return "MONITOR"

        @staticmethod
        def removeMonitor_(m):
            FakeNSEvent.removed.append(m)
    return FakeNSEvent


class TestRecordWiring(_WiringBase):
    def test_key_event_is_swallowed_on_main_but_processed_off_main(self):
        """评审 M3：监听回调（主线程）只返回「吞不吞」；feed 在别的线程里跑。"""
        obj = self.obj
        self.assertFalse(obj._record_key_event(13, NS_OPT | NS_CTRL, "w"), "不在录制：放行")
        obj._record.start("shutter_window")
        seen = {}
        done = threading.Event()

        def slow_feed(kc, flags, chars):
            seen["thread"] = threading.current_thread()
            time.sleep(0.3)
            done.set()
            return True

        with mock.patch.object(obj._record, "feed", slow_feed):
            t0 = time.time()
            self.assertTrue(obj._record_key_event(13, NS_OPT | NS_CTRL, "w"))
            self.assertLess(time.time() - t0, 0.15, "监听回调等了 feed")
            self.assertTrue(done.wait(3))
        self.assertIsNot(seen["thread"], threading.main_thread())
        self.assertIsNot(seen["thread"], threading.current_thread())

    def test_record_hotkey_stops_helper_installs_monitor_and_times_out(self):
        obj = self.obj
        self.assertTrue(obj._start_hotkey())
        self.assertEqual(len(self.alive), 1)
        with mock.patch.object(app_mod, "RECORD_TIMEOUT_S", 0.4):
            self.assertTrue(obj.record_hotkey("shutter_window"))
            self.assertFalse(obj.record_hotkey("scroll_capture"), "已有录制在进行")
            self.assertEqual(self.alive, set(), "录制期间助手停用")
            self.assertIsNone(obj.hotkey_pid)
            self.assertEqual(self.state(), "recording")
            self.assertEqual(len(self.main_calls), 1, "监听经主线程派发安装")
            self.assertTrue(wait_until(lambda: self.state() == "timeout"))
        self.assertTrue(wait_until(lambda: len(self.alive) == 1), "超时后助手按当时配置重启")
        self.assertEqual(self.alive, {obj.hotkey_pid})
        self.assertGreaterEqual(len(self.main_calls), 3, "卸监听、刷新菜单标签也都经主线程派发")

    def test_start_hotkey_is_deferred_while_recording(self):
        obj = self.obj
        obj._record.start("shutter_window")
        self.assertTrue(obj._start_hotkey())
        self.assertEqual(self.spawned, [], "录制中不起助手，免得它先把正在录的组合吃掉")
        self.assertIsNone(obj.hotkey_pid)

    def test_monitor_handler_swallows_while_recording_and_passes_events_after_conflict(self):
        """真实装监听的路径：替身 NSEvent 收下 handler，喂几次按键。"""
        import AppKit
        obj = self.obj
        fake = _fake_nsevent()
        with mock.patch.object(AppKit, "NSEvent", fake):
            token = obj._record.start("shutter_window")
            obj._install_record_monitor(token)
        handler = fake.handler
        self.assertIsNotNone(obj._record_monitor)
        # 不带 ⌘ ⌃ ⌥：吞掉、继续等
        self.assertIsNone(handler(_FakeEvent(0, 0, "a")))
        self.assertEqual(self.state(), "recording")
        # ⇧⌘1 撞「截取文字」：吞掉，后台线程判出冲突
        self.assertIsNone(handler(_FakeEvent(18, NS_SHIFT | NS_CMD, "!")))
        self.assertTrue(wait_until(lambda: self.state() == "conflict"))
        ev = _FakeEvent(13, NS_OPT | NS_CTRL, "w")
        self.assertIs(handler(ev), ev, "已不在录制：事件原样放行")

    def test_monitor_handler_saves_a_clean_combo_and_removes_listener(self):
        import AppKit
        obj = self.obj
        fake = _fake_nsevent()
        with mock.patch.object(AppKit, "NSEvent", fake):
            token = obj._record.start("shutter_window")
            obj._install_record_monitor(token)
            self.assertIsNone(fake.handler(_FakeEvent(13, NS_OPT | NS_CTRL, "w")))   # ⌃⌥W
            self.assertTrue(wait_until(lambda: self.state() == "saved"))   # status() 在收尾做完后才返回 saved
            # 收尾里的「卸监听」经主线程派发（单测里只记录）：手动跑一遍派发队列
            for fn in list(self.main_calls):
                if getattr(fn, "__func__", None) is app_mod.Shotbox._remove_record_monitor:
                    fn()
        self.assertEqual(fake.removed, ["MONITOR"])
        self.assertIsNone(obj._record_monitor)
        hk = config.load_config()["hotkeys"]["shutter_window"]
        self.assertEqual((hk["label"], hk["enabled"]), ("⌃⌥W", True))
        self.assertEqual(len(self.alive), 1, "保存后助手按新配置重启")

    def test_monitor_install_failure_aborts_off_main_and_restores_helper(self):
        import AppKit
        obj = self.obj
        with mock.patch.object(AppKit, "NSEvent", _fake_nsevent(fail=True)):
            token = obj._record.start("shutter_window")
            obj._install_record_monitor(token)
        self.assertTrue(wait_until(lambda: self.state() == "cancelled"))
        self.assertEqual(obj._record.status()["error"], "monitor_failed")
        self.assertEqual(len(self.alive), 1, "取消收尾后恢复热键助手")


class _FakePanel:
    """NSOpenPanel 替身：runModal 一旦被调用就失败（应用级模态是评审 M2 要消灭的）。"""
    instances = []

    def __init__(self):
        self.handler = None
        self.mode = None
        self.sheet_window = None
        self.cancelled = False
        self.chosen = None
        _FakePanel.instances.append(self)

    @classmethod
    def openPanel(cls):
        return cls()

    def __getattr__(self, name):
        if name.startswith("set"):
            return lambda *a, **k: None
        raise AttributeError(name)

    def runModal(self):
        raise AssertionError("pick_folder 不许用 runModal（应用级模态）")

    def beginSheetModalForWindow_completionHandler_(self, win, handler):
        self.mode, self.sheet_window, self.handler = "sheet", win, handler

    def beginWithCompletionHandler_(self, handler):
        self.mode, self.handler = "panel", handler

    def cancel_(self, sender):
        self.cancelled = True
        if self.handler:
            self.handler(0)

    def URL(self):
        class U:
            def __init__(self, p):
                self._p = p

            def path(self):
                return self._p
        return U(self.chosen) if self.chosen else None


class _FakeWindow:
    def __init__(self, visible=True):
        self._v = visible

    def isVisible(self):
        return self._v


class TestPickFolder(_WiringBase):
    def setUp(self):
        super().setUp()
        _FakePanel.instances = []
        import AppKit
        # 派发到主线程：测试里直接在当前线程同步执行
        p = mock.patch.object(app_mod.mainthread, "on_main", lambda fn: fn())
        p.start()
        self.addCleanup(p.stop)
        for name, repl in (("NSOpenPanel", _FakePanel),):
            q = mock.patch.object(AppKit, name, repl)
            q.start()
            self.addCleanup(q.stop)
        q = mock.patch.object(AppKit, "NSApplication", mock.Mock())   # activateIgnoringOtherApps_ 之类的调用全吞掉
        q.start()
        self.addCleanup(q.stop)

    def _pick_in_thread(self):
        out = {}

        def run():
            try:
                out["path"] = self.obj.pick_folder()
            except Exception as e:  # noqa: BLE001
                out["exc"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: bool(_FakePanel.instances) and _FakePanel.instances[-1].handler is not None))
        return t, out, _FakePanel.instances[-1]

    def test_sheet_on_the_settings_window_when_it_is_open(self):
        win = _FakeWindow(True)
        with mock.patch.object(app_mod.window, "settings_window", lambda: win):
            t, out, panel = self._pick_in_thread()
            self.assertEqual(panel.mode, "sheet")
            self.assertIs(panel.sheet_window, win, "面板挂在设置窗口上（窗口级模态）")
            panel.chosen = "/tmp/shots"
            panel.handler(1)   # NSModalResponseOK
            t.join(3)
        self.assertEqual(out, {"path": "/tmp/shots"})

    def test_standalone_modeless_panel_when_no_settings_window(self):
        with mock.patch.object(app_mod.window, "settings_window", lambda: None):
            t, out, panel = self._pick_in_thread()
            self.assertEqual(panel.mode, "panel", "没有设置窗口：独立的非模态面板，不是 runModal")
            panel.handler(0)   # 取消
            t.join(3)
        self.assertEqual(out, {"path": None})

    def test_hidden_settings_window_falls_back_to_standalone_panel(self):
        with mock.patch.object(app_mod.window, "settings_window", lambda: _FakeWindow(False)):
            t, out, panel = self._pick_in_thread()
            self.assertEqual(panel.mode, "panel")
            panel.handler(0)
            t.join(3)

    def test_second_pick_is_busy_while_first_is_open(self):
        with mock.patch.object(app_mod.window, "settings_window", lambda: _FakeWindow(True)):
            t, out, panel = self._pick_in_thread()
            with self.assertRaises(RuntimeError) as cm:
                self.obj.pick_folder()
            self.assertIn("busy", str(cm.exception))
            panel.handler(0)
            t.join(3)

    def test_timeout_closes_the_panel_and_raises(self):
        with mock.patch.object(app_mod.window, "settings_window", lambda: _FakeWindow(True)), \
                mock.patch.object(app_mod, "PICK_TIMEOUT_S", 0.2):
            t0 = time.time()
            with self.assertRaises(TimeoutError):
                self.obj.pick_folder()
            self.assertLess(time.time() - t0, 2)
        self.assertTrue(_FakePanel.instances[-1].cancelled, "超时要把面板（sheet）收掉")
        # 收掉之后锁已释放，可以再开一个
        with mock.patch.object(app_mod.window, "settings_window", lambda: None):
            t, out, panel = self._pick_in_thread()
            panel.handler(0)
            t.join(3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
