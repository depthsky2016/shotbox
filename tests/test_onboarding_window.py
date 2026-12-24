# -*- coding: utf-8 -*-
"""首启窗口（首启定键，2026-12-24）：状态、保存与失败、授权重启续接、截成回调、超时、异常兜底。
窗口外壳用假对象，不建 AppKit 窗口；配置写临时目录；遥测打桩。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import capture_shutter, config, hotkey_hint, onboarding, onboarding_window as ow

K = {"keyCode": 40, "mask": config.HK_CMD, "label": "⌘K"}
C = {"keyCode": 8, "mask": config.HK_CMD, "label": "⌘C"}
CMD = 1 << 20


def _model(granted=True, step=1, current=None, **kw):
    return ow.FlowModel(current or config.default_hotkeys()["shutter_region"],
                        config.default_hotkeys(), granted=granted, step=step, **kw)


class TestModel(unittest.TestCase):
    def test_titles_and_keys(self):
        m = _model()
        self.assertEqual(m.primary_title(), "就用 ⇧⌘2")
        self.assertEqual(m.note(), ("hint", ow.HINT_KEY))
        m.pick(K)
        self.assertEqual((m.primary_title(), m.key_label()), ("用 ⌘K", "⌘K"))
        self.assertEqual(m.note(), ("warn", hotkey_hint.WARN_APPS))
        m.pick(C)                                   # 复制：不能用，主按钮回到原键
        self.assertFalse(m.changed())
        self.assertEqual(m.primary_title(), "就用 ⇧⌘2")
        self.assertEqual(m.note()[0], "taken")
        m.pick(hotkey_hint.SYSTEM_COMBO)
        self.assertEqual(m.note(), ("sys", hotkey_hint.SYS_NOTE))
        self.assertEqual(m.primary_title(), "用 ⇧⌘4")

    def test_save_result(self):
        m = _model()
        m.pick(K)
        self.assertTrue(m.begin_save())
        self.assertFalse(m.begin_save())
        self.assertIsNone(m.finish_save(False))
        self.assertEqual(m.note(), ("failed", "没换成，仍是 ⇧⌘2"))
        m.begin_save()
        self.assertEqual(m.finish_save(True), "change_2")
        self.assertEqual(m.current["label"], "⌘K")

    def test_disabled_current_needs_save(self):
        m = _model(current=dict(config.default_hotkeys()["shutter_region"], enabled=False))
        self.assertTrue(m.needs_save())
        m.begin_save()
        self.assertEqual(m.finish_save(True), "keep")

    def test_initial_step_and_launch_rule(self):
        self.assertEqual(ow.initial_step(None, True), 1)
        self.assertEqual(ow.initial_step("key", True), 1)
        self.assertEqual(ow.initial_step("screen", True), 3)      # 授权后重启回来
        self.assertEqual(ow.initial_step("screen", False), 2)
        self.assertEqual(ow.initial_step("try", True), 3)
        self.assertEqual(ow.initial_step("try", True, manual=True), 1)
        run = onboarding.should_run_at_launch
        self.assertTrue(run({}))
        self.assertTrue(run({"onboarded": True, "onboard_stage": "try"}))
        self.assertTrue(run({"onboarded": True, "onboard_stage": "screen"}))
        self.assertFalse(run({"onboarded": True}))                # 老用户
        self.assertFalse(run({"onboarded": True, "onboard_stage": "done"}))

    def test_window_origin(self):
        vf = (0.0, 0.0, 1440.0, 870.0)
        x, y = ow.window_origin(1, vf, 460.0, 368.0)
        self.assertEqual(x, 490.0)
        self.assertGreater(y + 184.0, 435.0, "居中偏上")
        self.assertEqual(ow.window_origin(3, vf, 360.0, 156.0), (1064.0, 698.0))


class _Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-onboard-")
        self.save = MagicMock(return_value=True)
        self.suspends = []
        self.timers = []
        patches = [
            patch.object(config, "CONFIG_PATH", Path(self.tmp.name) / "config.json"),
            patch.dict(hotkey_hint.HOOKS, {"save": self.save, "suspend": self.suspends.append}),
            patch.object(onboarding.telemetry, "track"),
            patch.object(onboarding.telemetry, "track_permission"),
            patch.object(ow.permissions, "desktop_readable", return_value=True),
        ]
        for x in patches:
            x.start()
            self.addCleanup(x.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(capture_shutter._CAPTURE_LISTENERS.clear)
        self.addCleanup(setattr, ow, "_ACTIVE", None)

    def extras(self):
        return [c.kwargs.get("extra") for c in onboarding.telemetry.track.call_args_list]

    def cfg(self):
        return config.load_config()

    def _delayed(self, seconds, fn):
        t = MagicMock()
        t.seconds, t.fn = seconds, fn
        self.timers.append(t)
        return t

    def flow(self, **kw):
        self.app, self.shell = MagicMock(), MagicMock()
        self.shell.is_key.return_value = False
        f = ow.Flow(self.app, _model(**kw), self.shell, run_bg=lambda fn: fn(),
                    delayed=self._delayed, on_main=lambda fn: fn())
        f.start()
        return f


class TestFlow(_Env):
    def test_start_marks_stage_and_hides_card_row(self):
        self.flow()
        self.assertEqual(self.cfg()["onboard_stage"], "key")
        self.assertTrue(self.cfg()["hotkey_hint_shown"])
        self.assertFalse(self.cfg()["onboarded"])
        self.assertEqual(self.extras(), ["step_1"])

    def test_record_and_save_then_try(self):
        f = self.flow()
        f.suspend(True)                       # 窗口成为 key
        f.key(40, CMD, "k")
        self.assertEqual(f.model.primary_title(), "用 ⌘K")
        f.confirm_key()
        self.save.assert_called_once()
        self.assertEqual(self.save.call_args.args[0]["label"], "⌘K")
        self.assertEqual(f.model.step, 3)     # 已授权：第 2 步整步跳过
        self.assertEqual(self.suspends[-1], False)
        self.assertEqual(self.cfg()["onboard_stage"], "try")
        self.assertEqual(self.extras(), ["step_1", "step_1_change_2", "step_5"])
        self.shell.yield_front.assert_called_once()

    def test_save_failure_stays_and_resuspends(self):
        self.save.return_value = False
        f = self.flow()
        self.shell.is_key.return_value = True
        f.suspend(True)
        f.key(40, CMD, "k")
        f.confirm_key()
        self.assertEqual(f.model.step, 1)
        self.assertEqual(f.model.note(), ("failed", "没换成，仍是 ⇧⌘2"))
        self.assertEqual(self.suspends[-1], True)
        self.assertEqual(self.extras(), ["step_1"])

    def test_save_exception_is_a_failure(self):
        self.save.side_effect = RuntimeError("boom")
        f = self.flow()
        f.key(40, CMD, "k")
        f.confirm_key()
        self.assertEqual((f.model.step, f.model.note()[0]), (1, "failed"))

    def test_suspend_only_while_recording(self):
        f = self.flow(granted=False)
        f.suspend(True)
        f.suspend(False)
        self.assertEqual(self.suspends, [True, False])
        f.confirm_key()
        f.suspend(True)                       # 第 2 步成为 key 不停热键
        self.assertEqual(self.suspends, [True, False])

    def test_system_combo_saves_and_reports_sys(self):
        f = self.flow()
        f.choose_system()
        f.confirm_key()
        self.assertIn("step_1_change_sys", self.extras())

    def test_close_stats(self):
        order = []
        onboarding.telemetry.track.side_effect = lambda *a, **k: order.append(
            (k.get("extra"), self.cfg().get("telemetry_enabled", True)))
        f = self.flow()
        f.disable_stats()
        f.disable_stats()
        self.assertIn(("step_4_skip", True), order, "关之前发")
        self.assertFalse(self.cfg()["telemetry_enabled"])
        self.assertTrue(f.model.stats_off)
        self.assertEqual([e for e, _ in order].count("step_4_skip"), 1)

    def test_open_screen_guide_then_dismiss_returns(self):
        f = self.flow(granted=False)
        f.confirm_key()
        with patch.object(capture_shutter, "_open_screen_guide") as guide:
            f.open_screen()
        self.shell.hide.assert_called_once()
        self.assertEqual(self.cfg()["onboard_stage"], "screen")
        self.assertIn("step_2_open", self.extras())
        shown = self.shell.show.call_count
        guide.call_args.kwargs["on_dismiss"]()
        self.assertEqual(self.shell.show.call_count, shown + 1)

    def test_capture_callback_finishes_and_lands(self):
        f = self.flow(step=3)
        capture_shutter._notify_captured({"id": 1})
        self.assertTrue(f.model.captured)
        self.assertEqual(capture_shutter._CAPTURE_LISTENERS, [])
        self.timers[0].cancel.assert_called_once()
        self.assertEqual(self.timers[-1].seconds, ow.DONE_HOLD_S)
        self.app.after_onboarding.assert_not_called()
        self.timers[-1].fn()
        self.shell.close.assert_called_once()
        self.app.after_onboarding.assert_called_once()
        self.app.first_scan_demo.assert_called_once_with(wait_permission=False, demo=False)   # 截成的人要看到刚截的那张，不弹搜索示范
        self.assertEqual((self.cfg()["onboarded"], self.cfg()["onboard_stage"]), (True, "done"))
        self.assertEqual(self.extras(), ["step_5", "step_5_done", "step_9_done"])

    def test_timeout_closes_without_landing(self):
        self.flow(step=3)
        self.assertEqual(self.timers[0].seconds, ow.TRY_TIMEOUT_S)
        self.timers[0].fn()
        self.shell.close.assert_called_once()
        self.app.after_onboarding.assert_not_called()
        self.app.first_scan_demo.assert_called_once_with(wait_permission=False, demo=False)
        self.assertIn("step_5_timeout", self.extras())
        self.assertEqual(capture_shutter._CAPTURE_LISTENERS, [])

    def test_later_on_try(self):
        f = self.flow(step=3)
        f.later()
        f.later()
        self.app.after_onboarding.assert_called_once()
        self.assertEqual(self.extras(), ["step_5", "step_5_skip", "step_9_done"])

    def test_unreadable_desktop_asks_nothing(self):
        with patch.object(ow.permissions, "desktop_readable", return_value=False), \
                patch.object(ow.permissions, "open_pane") as pane:
            f = self.flow(step=3)
            f.later()
        pane.assert_not_called()
        self.app.first_scan_demo.assert_not_called()
        self.assertFalse([e for e in self.extras() if e.startswith("step_3")])

    def test_exception_in_a_step_aborts_safely(self):
        f = self.flow()
        f.suspend(True)
        self.shell.render.side_effect = RuntimeError("draw failed")
        f.key(40, CMD, "k")
        self.assertTrue(f.model.finished)
        self.assertEqual(self.suspends[-1], False)
        self.assertTrue(self.cfg()["onboarded"])
        self.shell.close.assert_called_once()


class TestEntry(_Env):
    def _start(self, stage=None, granted=True, manual=False, shell=None):
        if stage:
            config.update_config(lambda c: c.__setitem__("onboard_stage", stage))
        shell = shell or MagicMock()
        shell.is_key.return_value = False
        with patch.object(ow, "Shell", return_value=shell), \
                patch.object(ow.permissions, "screen_recording_ok", return_value=granted), \
                patch.object(ow.threading, "Timer"):
            return ow.start(MagicMock(), manual=manual)

    def test_resume_after_permission_restart_goes_to_try(self):
        f = self._start(stage="screen")
        self.assertEqual(f.model.step, 3)
        self.assertEqual(self.extras(), ["step_5"])

    def test_menu_rerun_restarts_from_step_1(self):
        f = self._start(stage="try")
        g = self._start(manual=True)
        self.assertIs(f, g)
        self.assertEqual(g.model.step, 1)
        self.assertEqual(capture_shutter._CAPTURE_LISTENERS, [])

    def test_build_failure_falls_back_to_alerts(self):
        with patch.object(ow, "Shell", side_effect=RuntimeError("no window")), \
                patch.object(ow.permissions, "screen_recording_ok", return_value=True), \
                patch.object(onboarding, "rumps", MagicMock()), \
                patch.object(onboarding, "run_alerts") as alerts:
            onboarding.run(MagicMock())
        alerts.assert_called_once()

    def test_show_failure_restores_hotkeys_then_falls_back(self):
        shell = MagicMock()
        holder = {}

        def show():
            holder["flow"] = ow._ACTIVE
            ow._ACTIVE.suspend(True)
            raise RuntimeError("show failed")
        shell.show.side_effect = show
        with patch.object(ow, "Shell", return_value=shell), \
                patch.object(ow.permissions, "screen_recording_ok", return_value=True), \
                patch.object(onboarding, "rumps", MagicMock()), \
                patch.object(onboarding, "run_alerts") as alerts:
            onboarding.run(MagicMock())
        self.assertEqual(self.suspends, [True, False])
        shell.close.assert_called_once()
        alerts.assert_called_once()

    def test_resume_build_failure_marks_done_without_replaying(self):
        config.update_config(lambda c: c.__setitem__("onboard_stage", "try"))
        app = MagicMock()
        with patch.object(ow, "Shell", side_effect=RuntimeError("no window")), \
                patch.object(ow.permissions, "screen_recording_ok", return_value=True), \
                patch.object(onboarding, "rumps", MagicMock()), \
                patch.object(onboarding, "run_alerts") as alerts:
            onboarding.run(app)
        alerts.assert_not_called()
        app.after_onboarding.assert_called_once()
        self.assertEqual(self.cfg()["onboard_stage"], "done")


class TestShutterHook(unittest.TestCase):
    def test_finish_capture_notifies_only_on_success(self):
        got = []
        capture_shutter.add_capture_listener(got.append)
        self.addCleanup(capture_shutter._CAPTURE_LISTENERS.clear)
        with patch.object(capture_shutter, "_present_card"), \
                patch.object(capture_shutter, "_notify_ingested"), \
                patch.object(capture_shutter, "_clear_restart_marker"), \
                patch.object(capture_shutter, "boost_thread"), \
                patch.object(capture_shutter.telemetry, "track"), \
                patch.object(capture_shutter.pipeline, "ingest", side_effect=[{"id": 1}, None]):
            capture_shutter.finish_capture("/nonexistent.png", ft=MagicMock(), copy=False)
            capture_shutter.finish_capture("/nonexistent.png", ft=MagicMock(), copy=False)
        self.assertEqual(got, [{"id": 1}])


if __name__ == "__main__":
    unittest.main()
