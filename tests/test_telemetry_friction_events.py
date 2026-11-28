# -*- coding: utf-8 -*-
"""P7-SB「失败也是事件」摩擦事件原语单测：telemetry.py 新增的 track_flow /
track_permission / track_empty_state / track_crash 四个包装函数、flow_timer
计时器、sys.excepthook / threading.excepthook 安装。

契约见 gatheon-analytics/docs/ops/mac-telemetry-friction-events.md。

纪律：全程 patch shotbox.telemetry.track（同 tests/test_funnel_tracking.py 等既有
写法），不碰真实网络/磁盘/设备 ID 文件。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import telemetry


class TestTrackFlowShape(unittest.TestCase):
    """事件形状：extra = "<flow>.<ok|reason>"，value = ms。"""

    def test_ok_shape(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", True, ms=123)
        mock_track.assert_called_once_with("flow_result", extra="ocr.ok", value=123)

    def test_failure_shape_with_known_reason(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("engine_init", False, "internal", ms=42)
        mock_track.assert_called_once_with("flow_result", extra="engine_init.internal", value=42)

    def test_ms_defaults_to_zero(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("capture", True)
        mock_track.assert_called_once_with("flow_result", extra="capture.ok", value=0)

    def test_non_numeric_ms_falls_back_to_zero(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", True, ms="not-a-number")
        mock_track.assert_called_once_with("flow_result", extra="ocr.ok", value=0)

    def test_ok_true_ignores_any_reason_argument(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", True, reason="internal")
        mock_track.assert_called_once_with("flow_result", extra="ocr.ok", value=0)


class TestTrackFlowDropsIllegalInput(unittest.TestCase):
    """非法 flow / reason 一律整条丢，绝不降级发送（与 track() 对 extra 的既有
    校验哲学一致："unknown" 是契约里一个明确合法的 reason 值，不是校验失败的
    自动兜底）。"""

    def test_unknown_flow_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("not_a_real_flow", True)
        mock_track.assert_not_called()

    def test_flow_not_matching_naming_pattern_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("Engine-Init", True)
        mock_track.assert_not_called()

    def test_illegal_reason_on_failure_is_dropped_not_downgraded(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", False, "totally_made_up_reason")
        mock_track.assert_not_called()

    def test_missing_reason_on_failure_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", False)
        mock_track.assert_not_called()

    def test_explicit_unknown_reason_is_a_legal_value(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_flow("ocr", False, "unknown")
        mock_track.assert_called_once_with("flow_result", extra="ocr.unknown", value=0)


class TestTrackPermission(unittest.TestCase):
    def test_shape(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_permission("screen_recording", "granted")
        mock_track.assert_called_once_with("permission_result", extra="screen_recording.granted")

    def test_unknown_kind_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_permission("bogus_kind", "granted")
        mock_track.assert_not_called()

    def test_unknown_status_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_permission("fda", "bogus_status")
        mock_track.assert_not_called()


class TestTrackEmptyState(unittest.TestCase):
    def setUp(self):
        self._saved = set(telemetry._empty_states_seen)
        telemetry._empty_states_seen.clear()

    def tearDown(self):
        telemetry._empty_states_seen.clear()
        telemetry._empty_states_seen.update(self._saved)

    def test_shape(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_empty_state("items")
        mock_track.assert_called_once_with("empty_state_shown", extra="items")

    def test_same_screen_only_fires_once_per_process(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_empty_state("search")
            telemetry.track_empty_state("search")
            telemetry.track_empty_state("search")
        mock_track.assert_called_once_with("empty_state_shown", extra="search")

    def test_different_screens_each_fire_once(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_empty_state("items")
            telemetry.track_empty_state("search")
        self.assertEqual(mock_track.call_count, 2)

    def test_invalid_screen_is_dropped(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_empty_state("has spaces/not-a-slug!!")
        mock_track.assert_not_called()


class TestTrackCrash(unittest.TestCase):
    def test_shape(self):
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_crash("RuntimeError")
        mock_track.assert_called_once_with("client_crash", extra="RuntimeError")

    def test_message_like_string_is_dropped(self):
        """调用方应已 slug 化；万一没有，含空格/冒号等的原始消息在这里也要被拦。"""
        with patch.object(telemetry, "track") as mock_track:
            telemetry.track_crash("something bad happened: file not found")
        mock_track.assert_not_called()


class TestSlugifyExcName(unittest.TestCase):
    """client_crash 的 top 截断与 slug 化。"""

    def test_truncates_to_32_chars(self):
        name = "A" * 50
        result = telemetry._slugify_exc_name(name)
        self.assertEqual(len(result), 32)
        self.assertEqual(result, "A" * 32)

    def test_replaces_illegal_characters_with_underscore(self):
        result = telemetry._slugify_exc_name("Foo Bar: Baz!")
        self.assertRegex(result, r"^[A-Za-z0-9._-]+$")
        self.assertEqual(result, "Foo_Bar__Baz")

    def test_empty_or_none_becomes_unknown(self):
        self.assertEqual(telemetry._slugify_exc_name(""), "unknown")
        self.assertEqual(telemetry._slugify_exc_name(None), "unknown")

    def test_result_always_passes_extra_validation(self):
        for name in ("A" * 80, "", None, "Weird!@#$%^&*() Name", 123):
            with self.subTest(name=name):
                self.assertTrue(telemetry._EXTRA_RE.match(telemetry._slugify_exc_name(name)))


class TestFlowTimer(unittest.TestCase):
    def test_finish_reports_flow_ok_and_a_measured_ms(self):
        with patch.object(telemetry, "track_flow") as mock_flow:
            ft = telemetry.flow_timer("ocr")
            ft.finish(True)
        mock_flow.assert_called_once()
        args = mock_flow.call_args.args
        self.assertEqual(args[0], "ocr")
        self.assertTrue(args[1])
        self.assertIsNone(args[2])
        self.assertIsInstance(args[3], int)
        self.assertGreaterEqual(args[3], 0)

    def test_second_finish_is_a_no_op(self):
        """多出口函数在每个 return/except 前都能裸调 finish()，只有第一次生效。"""
        with patch.object(telemetry, "track_flow") as mock_flow:
            ft = telemetry.flow_timer("ocr")
            ft.finish(True)
            ft.finish(False, "internal")  # 不该覆盖/追加第一次的结果
            ft.finish(False, "empty")
        mock_flow.assert_called_once_with("ocr", True, None, ANY)

    def test_context_manager_normal_exit_without_explicit_finish_defaults_to_ok(self):
        with patch.object(telemetry, "track_flow") as mock_flow:
            with telemetry.flow_timer("capture"):
                pass
        mock_flow.assert_called_once_with("capture", True, None, ANY)

    def test_context_manager_exception_reports_internal_and_still_reraises(self):
        with patch.object(telemetry, "track_flow") as mock_flow:
            with self.assertRaises(RuntimeError):
                with telemetry.flow_timer("capture"):
                    raise RuntimeError("boom")
        mock_flow.assert_called_once_with("capture", False, "internal", ANY)

    def test_context_manager_respects_explicit_finish_inside_the_block(self):
        with patch.object(telemetry, "track_flow") as mock_flow:
            with telemetry.flow_timer("ocr") as ft:
                ft.finish(False, "empty")
        mock_flow.assert_called_once_with("ocr", False, "empty", ANY)

    def test_finish_itself_never_raises_even_if_track_flow_blows_up(self):
        with patch.object(telemetry, "track_flow", side_effect=RuntimeError("boom")):
            ft = telemetry.flow_timer("ocr")
            ft.finish(True)  # 不应向外抛出


class TestInstallCrashHooks(unittest.TestCase):
    """sys.excepthook / threading.excepthook 安装 + 链式调用原有钩子。"""

    def setUp(self):
        self._saved_installed = telemetry._crash_hooks_installed
        self._saved_sys_hook = sys.excepthook
        self._saved_thread_hook = threading.excepthook
        telemetry._crash_hooks_installed = False

    def tearDown(self):
        telemetry._crash_hooks_installed = self._saved_installed
        sys.excepthook = self._saved_sys_hook
        threading.excepthook = self._saved_thread_hook

    def test_installs_only_once(self):
        telemetry.install_crash_hooks()
        hook_after_first = sys.excepthook
        telemetry.install_crash_hooks()
        self.assertIs(sys.excepthook, hook_after_first)

    def test_sys_excepthook_tracks_then_chains_to_previous_hook(self):
        seen = []
        sys.excepthook = lambda *a: seen.append(a)
        telemetry.install_crash_hooks()
        with patch.object(telemetry, "track_crash") as mock_crash:
            sys.excepthook(ValueError, ValueError("boom"), None)
        mock_crash.assert_called_once_with("ValueError")
        self.assertEqual(len(seen), 1, "原有 sys.excepthook 必须被链式调用，不能被吞掉")

    def test_threading_excepthook_tracks_then_chains_to_previous_hook(self):
        seen = []
        threading.excepthook = lambda args: seen.append(args)
        telemetry.install_crash_hooks()

        class _Args:
            exc_type = KeyError
            exc_value = KeyError("x")
            exc_traceback = None
            thread = None

        with patch.object(telemetry, "track_crash") as mock_crash:
            threading.excepthook(_Args())
        mock_crash.assert_called_once_with("KeyError")
        self.assertEqual(len(seen), 1, "原有 threading.excepthook 必须被链式调用，不能被吞掉")

    def test_hook_failure_in_tracking_does_not_block_the_chained_original_hook(self):
        seen = []
        sys.excepthook = lambda *a: seen.append(a)
        telemetry.install_crash_hooks()
        with patch.object(telemetry, "track_crash", side_effect=RuntimeError("boom")):
            sys.excepthook(ValueError, ValueError("boom"), None)
        self.assertEqual(len(seen), 1, "遥测自身出错也不能拖累原有崩溃日志行为")


if __name__ == "__main__":
    unittest.main(verbosity=2)
