# -*- coding: utf-8 -*-
"""第一次截成后的快捷键引导：显示判定、卡片高度、键帽拆分、枚举、撞键提示、保存与回滚、热键暂停。
临时 config / 库，遥测与热键助手打桩，不起任何子进程、不上屏。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import app as appmod  # noqa: E402
from shotbox import config, db, hotkey_hint as hh, pipeline, quick_access as qa, telemetry  # noqa: E402

K = {"keyCode": 40, "mask": config.HK_CMD, "label": "⌘K"}
CUR = {"enabled": True, "keyCode": 19, "mask": 768, "label": "⇧⌘2"}


class TestPure(unittest.TestCase):
    def test_split_keycaps(self):
        self.assertEqual(hh.split_keycaps("⇧⌘2"), ["⇧", "⌘", "2"])
        self.assertEqual(hh.split_keycaps("⌥⌘Space"), ["⌥", "⌘", "Space"])
        self.assertEqual(hh.split_keycaps(""), [])

    def test_changed_extra(self):
        self.assertEqual(hh.changed_extra(K), "changed_2")
        self.assertEqual(hh.changed_extra(CUR), "changed_3")
        self.assertEqual(hh.changed_extra({"keyCode": 1, "mask": 1, "label": "⌃⌥⇧⌘S"}), "changed_4")
        self.assertEqual(hh.changed_extra(hh.SYSTEM_COMBO), "changed_sys")
        for e in ("shown", "open", "kept", "changed_2", "changed_3", "changed_4", "changed_sys", "failed"):
            self.assertRegex(e, telemetry._EXTRA_RE)
        self.assertIn("hotkey_hint", telemetry._ALLOWED_EVENTS)

    def test_row_label(self):
        ok = {"hotkey_hint_eligible": True}
        self.assertEqual(hh.row_label(ok), config.default_hotkeys()["shutter_region"]["label"])
        self.assertEqual(hh.row_label(dict(ok, hotkeys={"shutter_region": K})), "⌘K")
        self.assertIsNone(hh.row_label(dict(ok, hotkey_hint_shown=True)))
        self.assertIsNone(hh.row_label(dict(ok, hotkeys={"shutter_region": dict(K, enabled=False)})))
        self.assertIsNone(hh.row_label({"hotkey_hint_eligible": False}))
        self.assertIsNone(hh.row_label({}))

    def test_eligibility_rule(self):
        self.assertTrue(hh.is_eligible(False, "pending"))
        self.assertFalse(hh.is_eligible(True, "pending"))
        self.assertFalse(hh.is_eligible(False, "done"))
        self.assertFalse(hh.is_eligible(False, ""))

    def test_card_height_and_autoclose(self):
        self.assertEqual(qa.card_height(100), qa.PAD + 100 + qa.STATUS_H)
        self.assertEqual(qa.card_height(100, 34), qa.card_height(100) + 34)
        self.assertEqual(hh.card_autoclose(8), 20.0)
        self.assertEqual(hh.card_autoclose(60), 60.0)
        self.assertEqual(hh.card_autoclose(0), 0.0)

    def test_row_layout_wraps_when_too_wide(self):
        self.assertEqual(hh.row_layout(236, 36, [20, 20, 20], 36, 36)["rows"], 1)
        self.assertEqual(hh.row_layout(236, 36, [20] * 4 + [45], 36, 36), {"rows": 2, "height": 54.0})
        for label in ("⇧⌘2", "⌘K"):
            self.assertEqual(hh.measure_row(label, qa.CARD_W)["rows"], 1, label)

    def test_popup_origin_prefers_above_and_stays_on_screen(self):
        vf = (0, 0, 1440, 875)
        x, y = hh.popup_origin((1188, 16, 236, 220), vf, 392, 283)
        self.assertEqual((x, y), (1188 + 236 - 392, 246))
        x, y = hh.popup_origin((1188, 500, 236, 220), vf, 392, 283)
        self.assertEqual((x, y), (1188 - 10 - 392, 500))
        x, y = hh.popup_origin((16, 16, 236, 220), vf, 392, 283, position="left")
        self.assertEqual((x, y), (16, 246))


class TestModel(unittest.TestCase):
    def setUp(self):
        p = patch.object(telemetry, "track")
        self.track = p.start()
        self.addCleanup(p.stop)
        self.m = hh.PickModel(CUR, config.default_hotkeys())

    def extras(self):
        return [c.kwargs.get("extra") for c in self.track.call_args_list]

    def test_initial_and_warning(self):
        self.assertFalse(self.m.can_apply())
        self.assertEqual(self.m.keep_title(), "还用 ⇧⌘2")
        self.m.pick(K)
        self.assertEqual((self.m.kind, self.m.text), ("warn", hh.WARN_APPS))
        self.assertTrue(self.m.can_apply())
        self.assertEqual(self.m.apply_title(), "用 ⌘K")

    def test_no_warning_for_three_key_combo(self):
        self.m.pick({"keyCode": 40, "mask": 768, "label": "⇧⌘K"})
        self.assertEqual(self.m.kind, "")

    def test_system_choice_and_same_as_current(self):
        self.m.pick(hh.SYSTEM_COMBO)
        self.assertEqual((self.m.kind, self.m.text), ("sys", hh.SYS_NOTE))
        self.m.pick(CUR)
        self.assertFalse(self.m.can_apply())

    def test_taken_by_own_action_or_snippet_blocks(self):
        self.m.pick({"keyCode": 18, "mask": 768, "label": "⇧⌘1"})
        self.assertEqual(self.m.kind, "taken")
        self.assertIn("截取文字", self.m.text)
        self.assertFalse(self.m.can_apply())
        m = hh.PickModel(CUR, config.default_hotkeys(),
                         [{"id": 1, "title": "签名", "hk_keycode": 40, "hk_mask": 256}])
        m.pick(K)
        self.assertEqual(m.kind, "taken")

    def test_kept_once(self):
        self.assertTrue(self.m.keep())
        self.assertFalse(self.m.keep())
        self.assertEqual(self.extras(), ["kept"])

    def test_save_success_and_failure_events(self):
        self.m.pick(K)
        self.assertTrue(self.m.begin_save())
        self.assertFalse(self.m.begin_save())
        self.assertFalse(self.m.keep())
        self.m.finish_save(False)
        self.assertEqual(self.m.text, "没换成，仍是 ⇧⌘2")
        self.assertTrue(self.m.begin_save())
        self.m.finish_save(True)
        self.assertEqual(self.extras(), ["failed", "changed_2"])
        for c in self.track.call_args_list:
            self.assertNotIn("⌘", json.dumps(c.kwargs, ensure_ascii=False))


class TestSaveCombo(unittest.TestCase):
    def _run(self, restart, commit=None):
        m = MagicMock()
        m.restart.side_effect = restart
        if commit:
            m.commit.side_effect = commit
        ok = hh.save_combo(K, lambda: CUR, m.commit, m.restart, m.restore)
        return ok, m

    def test_success_does_not_restore(self):
        ok, m = self._run([True])
        self.assertTrue(ok)
        m.commit.assert_called_once_with(K)
        m.restore.assert_not_called()

    def test_restart_failure_rolls_back(self):
        ok, m = self._run([False, True])
        self.assertFalse(ok)
        m.restore.assert_called_once_with(CUR)
        self.assertEqual(m.restart.call_count, 2)

    def test_write_failure_rolls_back(self):
        ok, m = self._run([True], commit=OSError("disk full"))
        self.assertFalse(ok)
        m.restore.assert_called_once_with(CUR)


class _TempConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-hint-")
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        for name, val in (("CONFIG_PATH", d / "config.json"), ("DB_PATH", d / "t.db"),
                          ("THUMBS", d / "thumbs"), ("DATA", d)):
            p = patch.object(config, name, val)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(telemetry, "track")
        self.track = p.start()
        self.addCleanup(p.stop)
        pipeline._FIRST_DONE.clear()
        self.addCleanup(pipeline._FIRST_DONE.clear)
        hh._claimed = False
        self.addCleanup(setattr, hh, "_claimed", False)
        db.init()

    def saved(self):
        return json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))


class TestEligibilityAndOnce(_TempConfig):
    def test_new_install_shows_exactly_once(self):
        hh.decide_eligibility()
        self.assertIs(self.saved()["hotkey_hint_eligible"], True)
        self.assertEqual(hh.claim_row(), "⇧⌘2")
        self.assertIsNone(hh.claim_row())
        hh.mark_shown().join(5)
        hh._claimed = False             # 重启进程
        self.assertIsNone(hh.claim_row())
        self.assertEqual(self.track.call_args.kwargs, {"extra": "shown"})

    def test_upgraded_user_never(self):
        config.save_config({"onboarded": True})
        hh.decide_eligibility()
        self.assertIs(self.saved()["hotkey_hint_eligible"], False)
        self.assertIsNone(hh.claim_row())

    def test_done_state_never_and_decision_is_sticky(self):
        (Path(self.tmp.name) / "first_capture_state").write_text("done", encoding="utf-8")
        hh.decide_eligibility()
        self.assertIs(self.saved()["hotkey_hint_eligible"], False)
        os.remove(Path(self.tmp.name) / "first_capture_state")
        pipeline._FIRST_DONE.clear()
        hh.decide_eligibility()
        self.assertIs(self.saved()["hotkey_hint_eligible"], False)

    def test_apply_region_hotkey_writes_and_rolls_back(self):
        fake = MagicMock()
        fake.restart_hotkey.return_value = True
        self.assertTrue(appmod.Shotbox.apply_region_hotkey(fake, K))
        hk = self.saved()["hotkeys"]["shutter_region"]
        self.assertEqual((hk["label"], hk["enabled"]), ("⌘K", True))
        fake.restart_hotkey.side_effect = [False, True]
        self.assertFalse(appmod.Shotbox.apply_region_hotkey(fake, hh.SYSTEM_COMBO))
        self.assertEqual(self.saved()["hotkeys"]["shutter_region"]["label"], "⌘K")


class TestPopup(unittest.TestCase):
    def setUp(self):
        for target, name in ((telemetry, "track"),):
            p = patch.object(target, name)
            self.track = p.start()
            self.addCleanup(p.stop)
        self.suspend = MagicMock()
        self.save = MagicMock(return_value=True)
        p = patch.dict(hh.HOOKS, {"suspend": self.suspend, "save": self.save}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(hh.mainthread, "on_main", side_effect=lambda fn: fn())
        p.start()
        self.addCleanup(p.stop)
        self.closed, self.changed = MagicMock(), MagicMock()
        self.pop = hh.Popup(hh.PickModel(CUR, config.default_hotkeys()), self.closed, self.changed)

    def _join(self):
        import threading
        for t in threading.enumerate():
            if t.name == "shotbox-hint-save":
                t.join(5)

    def test_key_records_and_escape_keeps(self):
        self.pop.key(40, 1 << 20, "k")
        self.assertEqual(self.pop.model.new["label"], "⌘K")
        self.pop.key(40, 0, "k")                     # 没修饰键：忽略
        self.assertEqual(self.pop.model.new["label"], "⌘K")
        self.pop.key(53, 0, "")
        self.assertTrue(self.pop.closed)
        self.closed.assert_called_once()
        self.save.assert_not_called()
        self.assertEqual(self.track.call_args.kwargs, {"extra": "kept"})
        self.suspend.assert_called_with(False)

    def test_apply_saves_and_closes(self):
        self.pop.apply()                             # 还没录到：什么都不做
        self.save.assert_not_called()
        self.pop.key(40, 1 << 20, "k")
        self.pop.apply()
        self._join()
        self.save.assert_called_once()
        self.changed.assert_called_once_with("⌘K")
        self.assertTrue(self.pop.closed)

    def test_apply_failure_stays_open(self):
        self.save.return_value = False
        self.pop.choose_system()
        self.pop.apply()
        self._join()
        self.assertFalse(self.pop.closed)
        self.assertEqual(self.pop.model.text, "没换成，仍是 ⇧⌘2")
        self.changed.assert_not_called()


class TestHotkeySuspend(unittest.TestCase):
    def _fake(self, suspended, pid):
        fake = MagicMock()
        fake._hk_suspended, fake.hotkey_pid = suspended, pid
        return fake

    def test_apply_suspend_state(self):
        fake = self._fake(True, 12)
        appmod.Shotbox._apply_hotkey_suspend(fake)
        fake._stop_hotkey_locked.assert_called_once()
        fake = self._fake(False, None)
        appmod.Shotbox._apply_hotkey_suspend(fake)
        fake._start_hotkey.assert_called_once()
        fake = self._fake(False, 12)
        appmod.Shotbox._apply_hotkey_suspend(fake)
        fake._start_hotkey.assert_not_called()

    def test_start_hotkey_stays_stopped_while_suspended(self):
        fake = self._fake(True, None)
        fake._record = None
        with patch.object(config, "update_config") as upd:
            self.assertTrue(appmod.Shotbox._start_hotkey(fake))
        upd.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class EssentialComboTests(unittest.TestCase):
    """⌘C / ⌘V 这类不许设成全局截图键（设上会把复制粘贴从所有 App 里截走）。"""

    def test_cmd_v_is_refused(self):
        from shotbox import config, hotkey_hint as hh
        m = hh.PickModel({"keyCode": 19, "mask": config.HK_CMD | config.HK_SHIFT, "label": "⇧⌘2"})
        m.pick({"keyCode": 9, "mask": config.HK_CMD, "label": "⌘V"})
        self.assertEqual(m.kind, "taken")
        self.assertEqual(m.text, hh.ESSENTIAL_TEXT)
        self.assertFalse(m.can_apply())

    def test_cmd_k_and_shift_cmd_v_still_allowed(self):
        from shotbox import config, hotkey_hint as hh
        self.assertFalse(hh.is_essential_combo({"keyCode": 40, "mask": config.HK_CMD}))
        self.assertFalse(hh.is_essential_combo({"keyCode": 9, "mask": config.HK_CMD | config.HK_SHIFT}))
        self.assertTrue(hh.is_essential_combo({"keyCode": 6, "mask": config.HK_CMD | config.HK_SHIFT}))
