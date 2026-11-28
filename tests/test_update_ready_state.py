# -*- coding: utf-8 -*-
"""Sparkle 更新到达的纯 Python 状态机：UpdateReadyState（就绪去重）+
compute_version_switch（启动时版本切换检测）。两者都不依赖 AppKit/Sparkle.framework，
可在没有打包 Sparkle 的开发环境里独立验证。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox.updater as updater


class TestUpdateReadyState(unittest.TestCase):
    def setUp(self):
        self.state = updater.UpdateReadyState()

    def test_first_ready_returns_true_and_records_version(self):
        handler = lambda: None  # noqa: E731
        is_new = self.state.mark_ready("0.9.2", handler=handler)
        self.assertTrue(is_new)
        self.assertEqual(self.state.ready_version, "0.9.2")
        self.assertIs(self.state.install_handler, handler)

    def test_same_version_repeat_callback_only_tracks_once(self):
        h1 = lambda: None  # noqa: E731
        h2 = lambda: None  # noqa: E731
        self.assertTrue(self.state.mark_ready("0.9.2", handler=h1))
        self.assertFalse(self.state.mark_ready("0.9.2", handler=h2))
        # 去重只影响「是否该 track」，install_handler 仍应刷新成最新一次收到的 block
        # （Sparkle 2.3+ 文档：终止请求可能被取消，同一 handler 可能需要重新调用）。
        self.assertIs(self.state.install_handler, h2)

    def test_new_version_after_old_tracks_again(self):
        self.assertTrue(self.state.mark_ready("0.9.2"))
        self.assertTrue(self.state.mark_ready("0.9.3"))
        self.assertEqual(self.state.ready_version, "0.9.3")

    def test_empty_version_is_ignored(self):
        self.assertFalse(self.state.mark_ready(""))
        self.assertFalse(self.state.mark_ready(None))
        self.assertIsNone(self.state.ready_version)

    def test_clear_resets_ready_version_and_handler(self):
        self.state.mark_ready("0.9.2", handler=lambda: None)
        self.state.clear()
        self.assertIsNone(self.state.ready_version)
        self.assertIsNone(self.state.install_handler)


class TestInstallNowAndReadyVersion(unittest.TestCase):
    def setUp(self):
        # 模块级单例 _ready 会被这些测试触碰，每个测试前后都重置，避免互相污染。
        self._orig_ready = updater._ready
        updater._ready = updater.UpdateReadyState()
        self.addCleanup(lambda: setattr(updater, "_ready", self._orig_ready))

    def test_ready_version_reflects_module_state(self):
        self.assertIsNone(updater.ready_version())
        updater._ready.mark_ready("0.9.2", handler=lambda: None)
        self.assertEqual(updater.ready_version(), "0.9.2")

    def test_install_now_without_pending_handler_returns_false(self):
        self.assertFalse(updater.install_now())

    def test_install_now_invokes_handler_and_returns_true(self):
        calls = []
        updater._ready.mark_ready("0.9.2", handler=lambda: calls.append(1))
        ok = updater.install_now()
        self.assertTrue(ok)
        self.assertEqual(calls, [1])

    def test_install_now_swallows_handler_exception(self):
        def boom():
            raise RuntimeError("boom")
        updater._ready.mark_ready("0.9.2", handler=boom)
        # 2026-09-18 P7-SB：失败分支新发 flow_result(update_apply, internal)——
        # patch 掉真实发送/落盘，只验证调用参数。
        with patch("shotbox.telemetry.track") as mock_track:
            ok = updater.install_now()
        self.assertFalse(ok)
        mock_track.assert_called_once_with("flow_result", extra="update_apply.internal", value=0)


class TestComputeVersionSwitch(unittest.TestCase):
    def test_first_run_no_previous_record_does_not_track(self):
        should_track, prev = updater.compute_version_switch({}, "0.9.1")
        self.assertFalse(should_track)
        self.assertEqual(prev, "")

    def test_same_version_does_not_track(self):
        cfg = {"last_seen_version": "0.9.1"}
        should_track, prev = updater.compute_version_switch(cfg, "0.9.1")
        self.assertFalse(should_track)
        self.assertEqual(prev, "0.9.1")

    def test_version_switch_tracks_with_previous_version(self):
        cfg = {"last_seen_version": "0.8.7"}
        should_track, prev = updater.compute_version_switch(cfg, "0.9.1")
        self.assertTrue(should_track)
        self.assertEqual(prev, "0.8.7")

    def test_none_cfg_treated_as_empty(self):
        should_track, prev = updater.compute_version_switch(None, "0.9.1")
        self.assertFalse(should_track)
        self.assertEqual(prev, "")


class TestNoteLaunchVersion(unittest.TestCase):
    """note_launch_version() 是 config+telemetry 的薄封装，纯逻辑已在 compute_version_switch
    里测过；这里只验证它正确调用 track 并把当前版本写回配置（config/telemetry 全 mock，
    不碰真实磁盘/网络）。"""

    def test_tracks_update_installed_on_switch_and_persists_current_version(self):
        saved = {}

        def fake_save_config(cfg):
            saved.update(cfg)

        with patch("shotbox.config.load_config", return_value={"last_seen_version": "0.8.7"}), \
             patch("shotbox.config.save_config", side_effect=fake_save_config), \
             patch("shotbox.telemetry.APP_VERSION", "0.9.1"), \
             patch("shotbox.telemetry.track") as mock_track:
            updater.note_launch_version()

        # 2026-09-18 P7-SB：版本切换同时也是 update_apply 流程的成功信号，新增
        # flow_result 打点与既有 update_installed 叠加而非替换。
        mock_track.assert_any_call("update_installed", extra="0.8.7")
        mock_track.assert_any_call("flow_result", extra="update_apply.ok", value=0)
        self.assertEqual(mock_track.call_count, 2)
        self.assertEqual(saved.get("last_seen_version"), "0.9.1")

    def test_first_run_does_not_track_but_still_persists(self):
        saved = {}

        def fake_save_config(cfg):
            saved.update(cfg)

        with patch("shotbox.config.load_config", return_value={}), \
             patch("shotbox.config.save_config", side_effect=fake_save_config), \
             patch("shotbox.telemetry.APP_VERSION", "0.9.1"), \
             patch("shotbox.telemetry.track") as mock_track:
            updater.note_launch_version()

        mock_track.assert_not_called()
        self.assertEqual(saved.get("last_seen_version"), "0.9.1")

    def test_failure_is_swallowed_silently(self):
        with patch("shotbox.config.load_config", side_effect=RuntimeError("disk gone")):
            try:
                updater.note_launch_version()
            except Exception as e:  # pragma: no cover - 失败即测试失败
                self.fail("note_launch_version leaked an exception: %r" % e)


if __name__ == "__main__":
    unittest.main(verbosity=2)
