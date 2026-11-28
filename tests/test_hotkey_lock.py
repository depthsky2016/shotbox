# -*- coding: utf-8 -*-
"""热键并发加锁：_start_hotkey / _stop_hotkey 现在整段持 self._hotkey_lock（可重入锁），
防止看门狗 / record_hotkey / 设置页保存三方并发调用互相踩 hotkey_pid、同时 spawn 出
孤儿助手进程（0.8.6 修过的同类事故）。

用 Shotbox.__new__ 绕开 __init__ 的整套重型副作用（DB/watcher/web server/真实热键
助手…），只手动装配 _start_hotkey/_stop_hotkey 依赖的最小状态，把 config/clipboard_store/
os.posix_spawn/os.kill/os.waitpid 全部打桩，测的是这两个方法本身的并发正确性——
不是重新实现一份简化版逻辑去测，避免测试和真实实现走两条路而失去意义。
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox.app as app_mod


class TestHotkeyLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="shotbox-hotkey-test-")
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        self.fake_bin = str(Path(self.tmpdir) / "fake-hotkey-bin")
        Path(self.fake_bin).write_text("")  # 只需 os.path.exists() 为真，不会真的被执行

        self.alive = set()          # 模拟仍存活的助手 pid 集合
        self.spawn_calls = []       # 记录每次 spawn 调用，便于断言次数/顺序
        self.state_lock = threading.Lock()  # 保护 self.alive/self.spawn_calls 自身（测试桩用）
        self._next_pid = 1000

        def fake_posix_spawn(path, argv, env, file_actions=None):
            # 睡一小会儿放大竞态窗口：真实 os.posix_spawn 也不是零耗时，
            # 没有这行几乎无法在测试里稳定复现「两个线程同时通过检查」的场景。
            time.sleep(0.01)
            with self.state_lock:
                pid = self._next_pid
                self._next_pid += 1
                self.alive.add(pid)
                self.spawn_calls.append(pid)
            return pid

        def fake_kill(pid, sig):
            with self.state_lock:
                self.alive.discard(pid)

        def fake_waitpid(pid, opts):
            return (pid, 0)

        self.obj = app_mod.Shotbox.__new__(app_mod.Shotbox)
        self.obj.hotkey_pid = None
        self.obj._hotkey_lock = threading.RLock()

        patches = [
            patch.object(app_mod.config, "load_config", return_value={}),
            patch.object(app_mod.config, "normalize_hotkeys", return_value={
                "shutter_region": {"enabled": True, "keyCode": 19, "mask": 768,
                                    "path": "/api/shutter?mode=region"},
            }),
            patch.object(app_mod.config, "save_config", return_value=None),
            patch.object(app_mod.config, "DATA", Path(self.tmpdir)),
            patch.object(app_mod.clipboard_store, "snippets_with_hotkey", return_value=[]),
            patch.object(app_mod, "HOTKEY_BIN", self.fake_bin),
            patch.object(app_mod.os, "posix_spawn", side_effect=fake_posix_spawn),
            patch.object(app_mod.os, "kill", side_effect=fake_kill),
            patch.object(app_mod.os, "waitpid", side_effect=fake_waitpid),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_concurrent_start_leaves_exactly_one_alive_pid(self):
        threads = [threading.Thread(target=self.obj._start_hotkey) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
            self.assertFalse(t.is_alive(), "_start_hotkey 线程未在超时内结束，疑似死锁")

        self.assertIsNotNone(self.obj.hotkey_pid)
        # 核心断言：8 次并发 start 之后，存活集合必须恰好等于当前记录的 pid ——
        # 不能有「旧进程被覆盖引用、自己却还活着」的孤儿。
        self.assertEqual(self.alive, {self.obj.hotkey_pid})
        # 每次 start 都应该真的 spawn 一次（各自 stop 旧的、起新的），不因为加锁而漏跑。
        self.assertEqual(len(self.spawn_calls), 8)

    def test_concurrent_start_and_stop_no_orphan(self):
        threads = []
        for i in range(6):
            fn = self.obj._start_hotkey if i % 2 == 0 else self.obj._stop_hotkey
            threads.append(threading.Thread(target=fn))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
            self.assertFalse(t.is_alive(), "热键线程未在超时内结束，疑似死锁")

        if self.obj.hotkey_pid is None:
            self.assertEqual(self.alive, set())
        else:
            self.assertEqual(self.alive, {self.obj.hotkey_pid})

    def test_stop_then_start_no_deadlock_and_pid_cleared_between(self):
        self.assertTrue(self.obj._start_hotkey())
        first_pid = self.obj.hotkey_pid
        self.assertIn(first_pid, self.alive)

        self.obj._stop_hotkey()
        self.assertIsNone(self.obj.hotkey_pid)
        self.assertNotIn(first_pid, self.alive)

        self.assertTrue(self.obj._start_hotkey())
        second_pid = self.obj.hotkey_pid
        self.assertNotEqual(first_pid, second_pid)
        self.assertEqual(self.alive, {second_pid})

    def test_start_returns_false_when_write_fails(self):
        with patch("builtins.open", side_effect=OSError("disk full")), \
             patch("shotbox.app.notify.notify") as mock_notify:
            ok = self.obj._start_hotkey()
        self.assertFalse(ok)
        self.assertIsNone(self.obj.hotkey_pid)
        mock_notify.assert_called_once()

    def test_start_returns_true_when_no_active_hotkeys(self):
        with patch.object(app_mod.config, "normalize_hotkeys", return_value={
            "shutter_region": {"enabled": False, "keyCode": 19, "mask": 768,
                                "path": "/api/shutter?mode=region"},
        }):
            ok = self.obj._start_hotkey()
        self.assertTrue(ok)
        self.assertEqual(self.spawn_calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
