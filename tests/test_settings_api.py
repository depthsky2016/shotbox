# -*- coding: utf-8 -*-
"""设置中心后端（契约：docs/research/2026-10-05-设置中心实现契约.md 第三、四节）：

- /api/settings 的读写、整体校验、按动作合并、409 冲突；
- 三种恢复默认范围；原生文件夹选择钩子；权限；资料库位置；设置窗口开关；/settings 静态页；open-url 白名单；
- 快捷键冲突判定、录制按键解释与录制状态机（纯逻辑，不碰 AppKit）。

隔离：临时 DB / 临时配置 / 临时数据目录；系统截图位置指向临时目录；LaunchAgent、遥测、
全部 HOOK 都是替身，绝不碰真实 HOME 里的 Shotbox 数据、不写 LaunchAgents、不发网络请求。
"""
from __future__ import annotations

import json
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

from shotbox import ai_context, clipboard_store, config, db
import shotbox.app as app_mod
import shotbox.web as web

# 修饰键（NSEvent.modifierFlags 位，录制纯函数的入参）与 Carbon 掩码
NS_CMD, NS_SHIFT, NS_OPT, NS_CTRL = 1 << 20, 1 << 17, 1 << 19, 1 << 18
CMD, SHIFT, OPT, CTRL = config.HK_CMD, config.HK_SHIFT, config.HK_OPT, config.HK_CTRL

ALL_ACTIONS = [a for a, _n, _p in config.HOTKEY_ACTIONS]
_ORIG_UI_DIR = web._SETTINGS_UI_DIR   # 导入时的真实静态目录（用例里会被临时目录替换）


class _Base(unittest.TestCase):
    """临时 DB + 临时配置 + 临时系统截图目录；HOOK / LaunchAgent / 遥测全部替身。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-settings-api-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        self.data = root / "data"
        self.data.mkdir()
        self.shots = root / "Screenshots"
        self.shots.mkdir()
        for attr, val in (("DB_PATH", self.data / "shotbox-test.db"), ("DATA", self.data),
                          ("CONFIG_PATH", self.data / "config.json")):
            p = mock.patch.object(config, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(config, "default_screenshot_dir", lambda: str(self.shots))
        p.start()
        self.addCleanup(p.stop)
        db.init()
        clipboard_store.init()
        ai_context.init()

        self.service = mock.patch.object(web, "service").start()
        self.service.enabled.return_value = False
        self.addCleanup(mock.patch.stopall)
        self.submit_optin = mock.patch.object(web.telemetry, "submit_optin").start()

        self.calls = {"restart_hotkey": 0, "restart_watcher": 0, "set_paused": [], "open_url": [],
                      "permissions_open": [], "reveal_data": 0, "open_settings_window": [],
                      "close_settings_window": 0, "show_clipboard": 0}
        self.paused = False
        calls = self.calls

        def set_paused(v):
            self.paused = bool(v)
            calls["set_paused"].append(bool(v))

        def bump(name):
            def _f(*_a, **_k):
                calls[name] += 1
                return True
            return _f

        self.hooks = {
            "is_paused": lambda: self.paused,
            "set_paused": set_paused,
            "restart_hotkey": bump("restart_hotkey"),
            "restart_watcher": bump("restart_watcher"),
            "open_url": lambda url: calls["open_url"].append(url),
            "permissions_open": lambda pane: calls["permissions_open"].append(pane) or True,
            "reveal_data": bump("reveal_data"),
            "open_settings_window": lambda section=None: calls["open_settings_window"].append(section),
            "close_settings_window": bump("close_settings_window"),
            "show_clipboard": bump("show_clipboard"),
        }
        p = mock.patch.dict(web.HOOKS, self.hooks, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.client = web.app.test_client()

    # -- 小工具 --
    def get(self):
        r = self.client.get("/api/settings")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def post(self, body, path="/api/settings"):
        return self.client.post(path, json=body)

    def disk(self):
        """磁盘上的 config.json 原文（没有文件返回 {}）。"""
        p = config.CONFIG_PATH
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def seed(self, mutate):
        config.update_config(mutate)

    def set_combo(self, action, key_code, mask, label, enabled):
        def m(c):
            c["hotkeys"][action].update({"keyCode": key_code, "mask": mask, "label": label, "enabled": enabled})
        self.seed(m)

    def add_snippet_with_hotkey(self, title, key_code, mask, label):
        sid = clipboard_store.add_snippet(title=title, body="x")
        clipboard_store.set_snippet_hotkey(sid, key_code, mask, label)
        return sid

    def assert_failure(self, resp, status, field=None, error=None):
        self.assertEqual(resp.status_code, status, resp.get_data(as_text=True))
        b = resp.get_json()
        self.assertIs(b["ok"], False)
        for k in ("field", "error", "message"):
            self.assertTrue(b.get(k), "失败响应缺 %s：%s" % (k, b))
        if field is not None:
            self.assertEqual(b["field"], field)
        if error is not None:
            self.assertEqual(b["error"], error)
        return b


# ============================== 配置层：cleanup_days、死键、冲突判定（纯函数）==============================
class TestConfigPure(_Base):
    def test_cleanup_days_normalize(self):
        for good in (7, 10, 30, 90):
            self.assertEqual(config.normalize_cleanup_days(good), good)
        for bad in (0, 6, 91, 1000, -5, True, False, None, "abc", 10.5, [], {}):
            self.assertEqual(config.normalize_cleanup_days(bad), 10, repr(bad))

    def test_load_config_normalizes_bad_cleanup_days_from_disk(self):
        config.CONFIG_PATH.write_text(json.dumps({"cleanup_days": 3}), encoding="utf-8")
        self.assertEqual(config.load_config()["cleanup_days"], 10)
        config.CONFIG_PATH.write_text(json.dumps({"cleanup_days": 45}), encoding="utf-8")
        self.assertEqual(config.load_config()["cleanup_days"], 45)

    def test_dead_key_auto_cleanup_enabled_not_in_defaults(self):
        self.assertNotIn("auto_cleanup_enabled", config.load_config())

    def test_capture_defaults_table_matches_load_config_defaults(self):
        cfg = config.load_config()
        for k, v in config.CAPTURE_DEFAULTS.items():
            self.assertEqual(cfg[k], v, k)
        self.assertEqual(set(config.CAPTURE_DEFAULTS), {
            "capture_engine", "capture_magnifier", "window_capture_shadow",
            "after_capture_copy", "qa_position", "qa_autoclose_sec"})

    def test_conflict_with_enabled_action(self):
        hks = config.default_hotkeys()   # capture_text 默认 ⇧⌘1 且启用
        c = config.find_hotkey_conflict("shutter_window", 18, SHIFT | CMD, hks)
        self.assertEqual(c, {"kind": "action", "action": "capture_text", "snippet_id": None,
                             "name": "截取文字", "label": "⇧⌘1"})

    def test_disabled_action_is_not_a_conflict(self):
        hks = config.default_hotkeys()
        hks["capture_text"]["enabled"] = False
        self.assertIsNone(config.find_hotkey_conflict("shutter_window", 18, SHIFT | CMD, hks))

    def test_action_never_conflicts_with_itself(self):
        hks = config.default_hotkeys()
        self.assertIsNone(config.find_hotkey_conflict("capture_text", 18, SHIFT | CMD, hks))

    def test_conflict_with_snippet_hotkey(self):
        hks = config.default_hotkeys()
        sn = [{"id": 7, "title": "签名", "hk_keycode": 14, "hk_mask": OPT | CMD, "hk_label": "⌥⌘E"}]
        c = config.find_hotkey_conflict("shutter_window", 14, OPT | CMD, hks, sn)
        self.assertEqual((c["kind"], c["snippet_id"], c["name"], c["label"]), ("snippet", 7, "签名", "⌥⌘E"))
        self.assertIsNone(c["action"])

    def test_conflict_with_system_combos(self):
        hks = config.default_hotkeys()
        for kc, mask, label in ((20, SHIFT | CMD, "⇧⌘3"), (21, SHIFT | CMD, "⇧⌘4"), (23, SHIFT | CMD, "⇧⌘5"),
                                (49, CMD, "⌘Space"), (49, CTRL, "⌃Space"), (48, CMD, "⌘Tab"),
                                (12, CMD, "⌘Q"), (13, CMD, "⌘W"), (4, CMD, "⌘H"), (46, CMD, "⌘M"),
                                (8, CMD, "⌘C"), (9, CMD, "⌘V"), (7, CMD, "⌘X"), (6, CMD, "⌘Z"),
                                (0, CMD, "⌘A"), (1, CMD, "⌘S"), (43, CMD, "⌘,")):
            c = config.find_hotkey_conflict("shutter_window", kc, mask, hks)
            self.assertIsNotNone(c, label)
            self.assertEqual((c["kind"], c["label"]), ("system", label))
            self.assertIsNone(c["action"])
            self.assertIsNone(c["snippet_id"])

    def test_conflict_priority_action_over_snippet_over_system(self):
        hks = config.default_hotkeys()
        hks["open_window"].update({"keyCode": 12, "mask": CMD, "label": "⌘Q", "enabled": True})   # 动作占了 ⌘Q
        sn = [{"id": 1, "title": "片", "hk_keycode": 12, "hk_mask": CMD, "hk_label": "⌘Q"}]
        self.assertEqual(config.find_hotkey_conflict("shutter_window", 12, CMD, hks, sn)["kind"], "action")
        hks["open_window"]["enabled"] = False
        self.assertEqual(config.find_hotkey_conflict("shutter_window", 12, CMD, hks, sn)["kind"], "snippet")
        self.assertEqual(config.find_hotkey_conflict("shutter_window", 12, CMD, hks, [])["kind"], "system")

    def test_merge_hotkey_enabled_only_touches_enabled_of_named_actions(self):
        cur = config.default_hotkeys()
        merged = config.merge_hotkey_enabled(cur, {"shutter_window": {"enabled": True}})
        self.assertTrue(merged["shutter_window"]["enabled"])
        for a in ALL_ACTIONS:
            if a != "shutter_window":
                self.assertEqual(merged[a], cur[a], a)
        self.assertEqual({k: v for k, v in merged["shutter_window"].items() if k != "enabled"},
                         {k: v for k, v in cur["shutter_window"].items() if k != "enabled"})
        self.assertFalse(cur["shutter_window"]["enabled"], "入参不能被改")

    def test_enable_conflict_ignores_disables_in_same_patch(self):
        cur = config.default_hotkeys()
        cur["shutter_window"].update({"keyCode": 18, "mask": SHIFT | CMD, "label": "⇧⌘1"})   # 与启用中的 capture_text 同组合
        patch = {"shutter_window": {"enabled": True}}
        self.assertEqual(config.hotkey_enable_conflict(cur, patch)[0], "shutter_window")
        patch["capture_text"] = {"enabled": False}   # 同一次请求里把对方停用 → 不算冲突
        self.assertIsNone(config.hotkey_enable_conflict(cur, patch))


# ============================== 录制：按键解释 + 状态机（纯逻辑）==============================
class TestRecordKeyInterpret(unittest.TestCase):
    def test_no_modifier_is_swallowed_and_keeps_waiting(self):
        self.assertEqual(app_mod.interpret_record_key(0, 0, "a"), ("ignore", None))
        self.assertEqual(app_mod.interpret_record_key(36, 0, "\r"), ("ignore", None))

    def test_shift_alone_does_not_count(self):
        self.assertEqual(app_mod.interpret_record_key(18, NS_SHIFT, "!"), ("ignore", None))

    def test_plain_escape_cancels(self):
        self.assertEqual(app_mod.interpret_record_key(53, 0, "\x1b"), ("cancel", None))

    def test_valid_combos(self):
        kind, combo = app_mod.interpret_record_key(18, NS_SHIFT | NS_CMD, "!")
        self.assertEqual(kind, "combo")
        self.assertEqual(combo, {"keyCode": 18, "mask": SHIFT | CMD, "label": "⇧⌘1"})
        _, combo = app_mod.interpret_record_key(41, NS_CTRL | NS_CMD, ";")
        self.assertEqual((combo["mask"], combo["label"]), (4352, "⌃⌘;"))
        _, combo = app_mod.interpret_record_key(13, NS_OPT | NS_CMD, "w")
        self.assertEqual((combo["mask"], combo["label"]), (2304, "⌥⌘W"))
        _, combo = app_mod.interpret_record_key(49, NS_CMD, " ")
        self.assertEqual(combo["label"], "⌘Space")
        _, combo = app_mod.interpret_record_key(122, NS_OPT, "")
        self.assertEqual(combo["label"], "⌥F1")

    def test_option_shift_combo_is_valid_but_shift_cmd_is_too(self):
        self.assertEqual(app_mod.interpret_record_key(0, NS_OPT | NS_SHIFT, "a")[0], "combo")
        self.assertEqual(app_mod.interpret_record_key(0, NS_CTRL, "a")[0], "combo")

    def test_unknown_key_falls_back_to_chars_then_code(self):
        self.assertEqual(app_mod.interpret_record_key(110, NS_CMD, "x")[1]["label"], "⌘X")
        self.assertEqual(app_mod.interpret_record_key(110, NS_CMD, "")[1]["label"], "⌘#110")


class _SessionHarness:
    """HotkeyRecordSession + 全替身回调，记录调用顺序以及离开 recording 时的状态。"""

    def __init__(self, hotkeys=None, snippets=None):
        self.hotkeys = hotkeys if hotkeys is not None else config.default_hotkeys()
        self.snippets = snippets or []
        self.events = []
        self.commits = []
        self.fail_commit = False
        self.session = app_mod.HotkeyRecordSession(
            get_hotkeys=lambda: self.hotkeys, get_snippets=lambda: self.snippets,
            commit=self._commit, stop_listening=self._stop, restart=self._restart)

    def _commit(self, *a):
        if self.fail_commit:
            raise OSError("disk full")
        self.commits.append(a)

    def _stop(self):
        self.events.append(("stop", self.session.status()["state"]))

    def _restart(self):
        self.events.append(("restart", self.session.status()["state"]))

    def key(self, kc, flags, chars=""):
        return self.session.feed(kc, flags, chars)


class TestRecordSession(unittest.TestCase):
    def test_idle_before_any_recording_and_unknown_action_rejected(self):
        h = _SessionHarness()
        self.assertEqual(h.session.status(), {"state": "idle", "action": None, "combo": None, "conflict": None})
        self.assertFalse(h.key(0, NS_CMD), "不在录制时放行按键")
        with self.assertRaises(ValueError):
            h.session.start("not_an_action")

    def test_start_is_visible_immediately_and_second_start_is_busy(self):
        h = _SessionHarness()
        token = h.session.start("shutter_window")
        self.assertTrue(token)
        self.assertEqual(h.session.status()["state"], "recording")
        self.assertEqual(h.session.status()["action"], "shutter_window")
        self.assertIsNone(h.session.start("scroll_capture"))

    def test_modifierless_and_shift_only_keys_are_swallowed_and_recording_continues(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        self.assertTrue(h.key(0, 0, "a"))
        self.assertTrue(h.key(18, NS_SHIFT, "!"))
        self.assertEqual(h.session.status()["state"], "recording")
        self.assertEqual(h.events, [])
        self.assertEqual(h.commits, [])

    def test_escape_cancels_without_saving(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        self.assertTrue(h.key(53, 0, "\x1b"))
        self.assertEqual(h.session.status()["state"], "cancelled")
        self.assertEqual(h.commits, [])
        self.assertEqual(h.events, [("stop", "cancelled"), ("restart", "cancelled")])

    def test_valid_combo_without_conflict_is_saved_then_listener_removed_and_helper_restarted(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        self.assertTrue(h.key(13, NS_OPT | NS_CTRL, "w"))   # ⌃⌥W 不撞任何东西
        st = h.session.status()
        self.assertEqual(st["state"], "saved")
        self.assertEqual(st["combo"], {"keyCode": 13, "mask": OPT | CTRL, "label": "⌃⌥W"})
        self.assertIsNone(st["conflict"])
        self.assertEqual(h.commits, [("shutter_window", {"keyCode": 13, "mask": OPT | CTRL, "label": "⌃⌥W"}, None, None)])
        # 先更新状态，再卸监听、重启助手（前端读到 saved 时新键已生效）
        self.assertEqual(h.events, [("stop", "saved"), ("restart", "saved")])

    def test_action_conflict_is_reported_and_not_written(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        self.assertTrue(h.key(18, NS_SHIFT | NS_CMD, "!"))   # ⇧⌘1 = 截取文字
        st = h.session.status()
        self.assertEqual(st["state"], "conflict")
        self.assertEqual(st["conflict"]["kind"], "action")
        self.assertEqual(st["conflict"]["action"], "capture_text")
        self.assertEqual(st["combo"]["label"], "⇧⌘1")
        self.assertEqual(h.commits, [], "冲突待决时不写入")
        self.assertEqual(h.events, [("stop", "conflict"), ("restart", "conflict")], "冲突时按旧配置先恢复助手")

    def test_resolve_replace_disables_conflicting_action_and_restarts_helper(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        h.key(18, NS_SHIFT | NS_CMD, "!")
        h.events.clear()
        res = h.session.resolve("replace")
        self.assertEqual(res, {"ok": True, "state": "saved"})
        self.assertEqual(h.commits, [("shutter_window", {"keyCode": 18, "mask": SHIFT | CMD, "label": "⇧⌘1"},
                                      "capture_text", None)])
        self.assertEqual(h.session.status()["state"], "saved")
        self.assertEqual(h.events, [("restart", "saved")])

    def test_resolve_replace_for_snippet_clears_snippet_and_for_system_just_writes(self):
        h = _SessionHarness(snippets=[{"id": 9, "title": "签名", "hk_keycode": 14, "hk_mask": OPT | CMD, "hk_label": "⌥⌘E"}])
        h.session.start("shutter_window")
        h.key(14, NS_OPT | NS_CMD, "e")
        self.assertEqual(h.session.status()["conflict"]["kind"], "snippet")
        h.session.resolve("replace")
        self.assertEqual(h.commits[-1][2:], (None, 9))
        h2 = _SessionHarness()
        h2.session.start("shutter_window")
        h2.key(20, NS_SHIFT | NS_CMD, "#")   # ⇧⌘3 系统截图
        self.assertEqual(h2.session.status()["conflict"]["kind"], "system")
        h2.session.resolve("replace")
        self.assertEqual(h2.commits[-1][2:], (None, None))
        self.assertEqual(h2.session.status()["state"], "saved")

    def test_resolve_cancel_never_writes(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        h.key(18, NS_SHIFT | NS_CMD, "!")
        self.assertEqual(h.session.resolve("cancel"), {"ok": True, "state": "cancelled"})
        self.assertEqual(h.commits, [])
        self.assertEqual(h.session.status()["state"], "cancelled")

    def test_resolve_outside_conflict_state_is_rejected(self):
        h = _SessionHarness()
        self.assertEqual(h.session.resolve("replace"), {"ok": False, "error": "not_conflict"})
        h.session.start("shutter_window")
        self.assertEqual(h.session.resolve("replace"), {"ok": False, "error": "not_conflict"})
        self.assertEqual(h.session.resolve("nope"), {"ok": False, "error": "invalid_decision"})

    def test_new_recording_may_supersede_a_pending_conflict(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        h.key(18, NS_SHIFT | NS_CMD, "!")
        self.assertTrue(h.session.start("scroll_capture"))
        self.assertEqual(h.session.status()["state"], "recording")
        self.assertIsNone(h.session.status()["conflict"])

    def test_timeout_only_fires_for_the_current_recording(self):
        h = _SessionHarness()
        t1 = h.session.start("shutter_window")
        h.key(53, 0, "")   # 取消，结束第一次
        t2 = h.session.start("scroll_capture")
        self.assertFalse(h.session.timeout(t1), "旧录制的计时器不能结束新录制")
        self.assertEqual(h.session.status()["state"], "recording")
        self.assertTrue(h.session.timeout(t2))
        self.assertEqual(h.session.status()["state"], "timeout")
        self.assertFalse(h.session.timeout(t2))

    def test_commit_failure_ends_as_cancelled_with_error(self):
        h = _SessionHarness()
        h.fail_commit = True
        h.session.start("shutter_window")
        h.key(13, NS_OPT | NS_CTRL, "w")
        st = h.session.status()
        self.assertEqual((st["state"], st.get("error")), ("cancelled", "save_failed"))

    def test_abort_when_listener_cannot_be_installed(self):
        h = _SessionHarness()
        t = h.session.start("shutter_window")
        self.assertTrue(h.session.abort(t, "monitor_failed"))
        self.assertEqual(h.session.status()["error"], "monitor_failed")
        self.assertEqual(h.events, [("stop", "cancelled"), ("restart", "cancelled")])

    def test_status_is_consistent_under_concurrent_polling(self):
        h = _SessionHarness()
        h.session.start("shutter_window")
        seen, stop = set(), threading.Event()

        def poll():
            while not stop.is_set():
                seen.add(h.session.status()["state"])

        th = threading.Thread(target=poll)
        th.start()
        h.key(13, NS_OPT | NS_CTRL, "w")
        stop.set()
        th.join()
        self.assertTrue(seen <= {"recording", "saved"}, seen)


class TestCommitRecordedCombo(_Base):
    """真实落盘路径（临时配置）：replace 后冲突动作停用且已落盘；冲突片段的快捷键被清掉。"""

    def test_replace_action_conflict_persists_to_disk(self):
        app_mod._commit_recorded_combo(
            "shutter_window", {"keyCode": 18, "mask": SHIFT | CMD, "label": "⇧⌘1"}, "capture_text", None)
        hk = self.disk()["hotkeys"]
        self.assertEqual((hk["shutter_window"]["keyCode"], hk["shutter_window"]["mask"],
                          hk["shutter_window"]["label"], hk["shutter_window"]["enabled"]), (18, 768, "⇧⌘1", True))
        self.assertFalse(hk["capture_text"]["enabled"])
        self.assertTrue(hk["shutter_region"]["enabled"], "其他动作不受影响")
        # 经 GET 读回一致
        got = self.get()["hotkeys"]
        self.assertTrue(got["shutter_window"]["enabled"])
        self.assertFalse(got["capture_text"]["enabled"])

    def test_replace_snippet_conflict_clears_snippet_hotkey(self):
        sid = self.add_snippet_with_hotkey("签名", 14, OPT | CMD, "⌥⌘E")
        app_mod._commit_recorded_combo(
            "shutter_window", {"keyCode": 14, "mask": OPT | CMD, "label": "⌥⌘E"}, None, sid)
        self.assertEqual(clipboard_store.snippets_with_hotkey(), [])
        self.assertTrue(self.disk()["hotkeys"]["shutter_window"]["enabled"])


# ============================== GET / POST /api/settings ==============================
class TestSettingsGet(_Base):
    def test_get_has_contract_fields(self):
        s = self.get()
        self.assertIs(s["ok"], True)
        for k in ("watch_dirs", "clipboard_enabled", "clipboard_text_enabled", "clipboard_exclusions",
                  "telemetry_enabled", "email_optin_enabled", "optin_email", "autostart", "paused", "hotkeys",
                  "capture_engine", "capture_magnifier", "after_capture_copy", "window_capture_shadow",
                  "qa_position", "qa_autoclose_sec", "version", "cleanup_days", "system_screenshot_dir",
                  "data_dir", "library_total", "hotkey_actions", "snippet_hotkeys", "defaults"):
            self.assertIn(k, s)
        self.assertEqual(s["cleanup_days"], 10)
        self.assertEqual(s["system_screenshot_dir"], str(self.shots))
        self.assertEqual(s["data_dir"], str(self.data))
        self.assertEqual(s["library_total"], 0)
        self.assertEqual([x["action"] for x in s["hotkey_actions"]], ALL_ACTIONS)
        self.assertEqual(s["hotkey_actions"][0], {"action": "shutter_region", "name": "区域截图"})
        self.assertEqual(set(s["hotkeys"]), set(ALL_ACTIONS))
        for hk in s["hotkeys"].values():
            self.assertTrue({"keyCode", "mask", "label", "enabled", "path"} <= set(hk))
        self.assertEqual(s["defaults"]["capture"], dict(config.CAPTURE_DEFAULTS))
        self.assertEqual(s["defaults"]["hotkeys"]["shutter_region"],
                         {"keyCode": 19, "mask": 768, "label": "⇧⌘2", "enabled": True})
        self.assertEqual(set(s["defaults"]["hotkeys"]), set(ALL_ACTIONS))
        self.assertNotIn("hotkey", s, "旧的单键 hotkey 不再对外")

    def test_library_total_and_snippet_hotkeys(self):
        sid = self.add_snippet_with_hotkey("签名", 14, OPT | CMD, "⌥⌘E")
        self.assertEqual(self.get()["snippet_hotkeys"], [{"id": sid, "title": "签名", "label": "⌥⌘E"}])


class TestSettingsPostValidation(_Base):
    def test_partial_update_changes_only_named_keys(self):
        before = self.get()
        r = self.post({"capture_engine": "system"})
        self.assertEqual(r.status_code, 200)
        after = r.get_json()
        self.assertIs(after["ok"], True)
        self.assertEqual(after["capture_engine"], "system")
        for k in ("capture_magnifier", "after_capture_copy", "qa_position", "qa_autoclose_sec",
                  "telemetry_enabled", "cleanup_days", "hotkeys", "watch_dirs"):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(self.disk()["capture_engine"], "system")

    def test_valid_values_are_accepted_and_persisted(self):
        body = {"capture_engine": "shotbox", "capture_magnifier": False, "window_capture_shadow": True,
                "after_capture_copy": False, "qa_position": "left", "qa_autoclose_sec": 15,
                "telemetry_enabled": False, "clipboard_enabled": True, "clipboard_text_enabled": True,
                "cleanup_days": 30}
        r = self.post(body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = r.get_json()
        for k, v in body.items():
            self.assertEqual(s[k], v, k)
            self.assertEqual(self.disk()[k], v, k)

    def test_qa_autoclose_all_choices_accepted(self):
        for v in (0, 5, 8, 15):
            self.assertEqual(self.post({"qa_autoclose_sec": v}).status_code, 200, v)

    def test_cleanup_days_valid_range(self):
        for v in (7, 10, 30, 90):
            r = self.post({"cleanup_days": v})
            self.assertEqual(r.status_code, 200, v)
            self.assertEqual(r.get_json()["cleanup_days"], v)
            self.assertEqual(self.disk()["cleanup_days"], v)

    def test_invalid_values_get_400_with_field_and_message_and_nothing_written(self):
        self.post({"capture_magnifier": True})   # 先让配置文件存在
        snapshot = self.disk()
        cases = [
            ("capture_engine", "x"), ("capture_engine", None), ("qa_position", "top"),
            ("qa_autoclose_sec", 7), ("qa_autoclose_sec", "8"), ("qa_autoclose_sec", True), ("qa_autoclose_sec", 8.5),
            ("cleanup_days", 6), ("cleanup_days", 91), ("cleanup_days", 0), ("cleanup_days", -1),
            ("cleanup_days", "10"), ("cleanup_days", 10.5), ("cleanup_days", True), ("cleanup_days", None),
            ("telemetry_enabled", "yes"), ("telemetry_enabled", 1), ("clipboard_enabled", None),
            ("autostart", "on"), ("paused", 0), ("capture_magnifier", "false"),
            ("optin_email", "abc"), ("optin_email", "a@b"), ("optin_email", 5),
            ("clipboard_exclusions", "x"), ("clipboard_exclusions", {"nope": True}),
            ("clipboard_exclusions", {"password": "no"}),
            ("watch_dirs", "x"), ("watch_dirs", [1]),
            ("hotkeys", []), ("hotkeys", {"nope": {"enabled": True}}), ("hotkeys", {"capture_text": True}),
            ("hotkeys", {"capture_text": {"enabled": "yes"}}),
        ]
        for key, val in cases:
            with self.subTest(key=key, val=val):
                b = self.assert_failure(self.post({key: val}), 400)
                self.assertTrue(b["field"].startswith(key), b)
        self.assertEqual(self.disk(), snapshot, "任何一次 400 都不许写入")
        self.assertEqual(self.service.enable.call_count + self.service.disable.call_count, 0)

    def test_one_invalid_among_valid_rejects_whole_request(self):
        before = self.get()
        r = self.post({"capture_magnifier": False, "qa_position": "left", "cleanup_days": 1000})
        self.assert_failure(r, 400, field="cleanup_days", error="invalid_value")
        after = self.get()
        self.assertEqual(after["capture_magnifier"], before["capture_magnifier"])
        self.assertEqual(after["qa_position"], before["qa_position"])
        self.assertEqual(self.calls["restart_hotkey"] + self.calls["restart_watcher"], 0)

    def test_invalid_json_body_is_400(self):
        r = self.client.post("/api/settings", data="{oops", content_type="application/json")
        self.assert_failure(r, 400, field="body")
        r = self.client.post("/api/settings", json=[1, 2])
        self.assert_failure(r, 400, field="body")

    def test_empty_post_is_a_noop_returning_full_structure(self):
        r = self.client.post("/api/settings")
        self.assertEqual(r.status_code, 200)
        self.assertIn("defaults", r.get_json())

    def test_email_optin_valid_submits_once_and_blank_clears(self):
        r = self.post({"email_optin_enabled": True, "optin_email": " me@example.com "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["optin_email"], "me@example.com")
        self.submit_optin.assert_called_once_with("me@example.com")
        self.post({"optin_email": "me@example.com"})   # 值没变：不重复提交
        self.assertEqual(self.submit_optin.call_count, 1)
        self.assertEqual(self.post({"optin_email": ""}).status_code, 200)

    def test_clipboard_exclusions_partial_merge_keeps_other_kinds(self):
        r = self.post({"clipboard_exclusions": {"card": False}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["clipboard_exclusions"], {"password": True, "otp": True, "card": False})
        r = self.post({"clipboard_exclusions": {"password": False, "otp": True, "card": True}})   # 剪贴板页整包写法
        self.assertEqual(r.get_json()["clipboard_exclusions"], {"password": False, "otp": True, "card": True})

    def test_paused_and_autostart_are_runtime_not_config(self):
        r = self.post({"paused": True, "autostart": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls["set_paused"], [True])
        self.assertTrue(r.get_json()["paused"])
        self.service.enable.assert_called_once_with()
        self.assertNotIn("paused", self.disk())
        self.assertNotIn("autostart", self.disk())
        self.post({"autostart": False})
        self.service.disable.assert_called_once_with()

    def test_autostart_failure_fails_whole_request_before_writing(self):
        self.service.enable.side_effect = OSError("denied")
        r = self.post({"autostart": True, "capture_engine": "system"})
        self.assert_failure(r, 500, field="autostart")
        self.assertEqual(self.get()["capture_engine"], "shotbox")


class TestSettingsHotkeys(_Base):
    def test_partial_merge_keeps_other_actions_and_combos(self):
        before = self.get()["hotkeys"]
        r = self.post({"hotkeys": {"shutter_window": {"enabled": True}}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        after = r.get_json()["hotkeys"]
        self.assertTrue(after["shutter_window"]["enabled"])
        for a in ALL_ACTIONS:
            if a != "shutter_window":
                self.assertEqual(after[a], before[a], a)
        self.assertEqual((after["shutter_window"]["keyCode"], after["shutter_window"]["mask"],
                          after["shutter_window"]["label"]), (13, 2304, "⌥⌘W"))
        self.assertEqual(self.calls["restart_hotkey"], 1)
        self.assertTrue(self.disk()["hotkeys"]["shutter_window"]["enabled"])
        # 再单独停用另一个：shutter_window 仍保持启用
        r = self.post({"hotkeys": {"capture_text": {"enabled": False}}})
        after = r.get_json()["hotkeys"]
        self.assertFalse(after["capture_text"]["enabled"])
        self.assertTrue(after["shutter_window"]["enabled"])
        self.assertEqual(after["capture_text"]["label"], "⇧⌘1")

    def test_noop_patch_does_not_restart_helper(self):
        self.post({"hotkeys": {"shutter_region": {"enabled": True}}})   # 默认就是启用
        self.assertEqual(self.calls["restart_hotkey"], 0)

    def test_combo_fields_are_read_only(self):
        for bad in ({"keyCode": 1}, {"mask": 256}, {"label": "x"}, {"enabled": True, "keyCode": 1}):
            self.assert_failure(self.post({"hotkeys": {"shutter_window": bad}}), 400, error="combo_readonly")
        self.assertEqual(self.get()["hotkeys"]["shutter_window"]["keyCode"], 13)

    def test_enabling_a_clashing_action_returns_409_with_conflict_and_writes_nothing(self):
        self.set_combo("shutter_window", 18, SHIFT | CMD, "⇧⌘1", False)   # 与已启用的 capture_text 同组合
        before = self.disk()
        r = self.post({"hotkeys": {"shutter_window": {"enabled": True}}})
        b = self.assert_failure(r, 409, field="hotkeys.shutter_window", error="conflict")
        self.assertEqual(b["conflict"], {"kind": "action", "action": "capture_text", "snippet_id": None,
                                         "name": "截取文字", "label": "⇧⌘1"})
        self.assertEqual(self.disk(), before)
        self.assertEqual(self.calls["restart_hotkey"], 0)

    def test_enabling_a_clashing_snippet_hotkey_returns_409(self):
        sid = self.add_snippet_with_hotkey("签名", 14, OPT | CMD, "⌥⌘E")
        self.set_combo("shutter_window", 14, OPT | CMD, "⌥⌘E", False)
        b = self.assert_failure(self.post({"hotkeys": {"shutter_window": {"enabled": True}}}), 409, error="conflict")
        self.assertEqual((b["conflict"]["kind"], b["conflict"]["snippet_id"], b["conflict"]["name"]),
                         ("snippet", sid, "签名"))

    def test_enable_one_and_disable_its_rival_in_one_request_is_allowed(self):
        self.set_combo("shutter_window", 18, SHIFT | CMD, "⇧⌘1", False)
        r = self.post({"hotkeys": {"shutter_window": {"enabled": True}, "capture_text": {"enabled": False}}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        hk = r.get_json()["hotkeys"]
        self.assertTrue(hk["shutter_window"]["enabled"])
        self.assertFalse(hk["capture_text"]["enabled"])

    def test_enabling_a_system_combo_is_not_blocked(self):
        self.set_combo("shutter_window", 20, SHIFT | CMD, "⇧⌘3", False)   # 录制时已经选过「仍然使用」
        self.assertEqual(self.post({"hotkeys": {"shutter_window": {"enabled": True}}}).status_code, 200)


class TestSettingsWatchDirs(_Base):
    def test_system_dir_cannot_be_removed(self):
        extra = self.root / "extra"
        extra.mkdir()
        self.assertEqual(self.post({"watch_dirs": [str(self.shots), str(extra)]}).status_code, 200)
        before = self.disk()
        b = self.assert_failure(self.post({"watch_dirs": [str(extra)]}), 400,
                                field="watch_dirs", error="system_dir_required")
        self.assertIn("系统截图位置", b["message"])
        self.assert_failure(self.post({"watch_dirs": []}), 400, error="system_dir_required")
        self.assertEqual(self.disk(), before)
        self.assertEqual(self.get()["watch_dirs"], [str(self.shots), str(extra)])

    def test_add_and_remove_dir_restarts_watcher(self):
        extra = self.root / "extra"
        extra.mkdir()
        r = self.post({"watch_dirs": [str(self.shots), str(extra)]})
        self.assertEqual(r.get_json()["watch_dirs"], [str(self.shots), str(extra)])
        self.assertEqual(self.calls["restart_watcher"], 1)
        r = self.post({"watch_dirs": [str(self.shots)]})
        self.assertEqual(r.get_json()["watch_dirs"], [str(self.shots)])
        self.assertEqual(self.calls["restart_watcher"], 2)

    def test_new_dir_must_exist_but_already_configured_missing_dir_can_stay(self):
        gone = self.root / "usb-drive"
        gone.mkdir()
        self.post({"watch_dirs": [str(self.shots), str(gone)]})
        gone.rmdir()   # 外接盘拔了
        other = self.root / "other"
        other.mkdir()
        # 已在配置里的失踪目录不拦（否则用户连别的目录都没法改）
        self.assertEqual(self.post({"watch_dirs": [str(self.shots), str(gone), str(other)]}).status_code, 200)
        # 新增的不存在目录要拦
        self.assert_failure(self.post({"watch_dirs": [str(self.shots), str(self.root / "nope")]}), 400,
                            field="watch_dirs", error="invalid_dir")

    def test_duplicates_collapse(self):
        extra = self.root / "extra"
        extra.mkdir()
        r = self.post({"watch_dirs": [str(self.shots), str(extra), str(extra), str(self.shots)]})
        self.assertEqual(r.get_json()["watch_dirs"], [str(self.shots), str(extra)])

    def test_pick_hook_adds_dir_and_restarts_watcher(self):
        picked = self.root / "picked"
        picked.mkdir()
        web.HOOKS["pick_folder"] = lambda: str(picked)
        r = self.post({}, "/api/watch-dirs/pick")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        b = r.get_json()
        self.assertIs(b["ok"], True)
        self.assertEqual(b["path"], str(picked))
        self.assertIn(str(picked), b["settings"]["watch_dirs"])
        self.assertIn(str(picked), self.get()["watch_dirs"])
        self.assertEqual(self.calls["restart_watcher"], 1)
        # 同一个目录再选一次：不重复、不重启
        r = self.post({}, "/api/watch-dirs/pick")
        self.assertEqual(self.get()["watch_dirs"].count(str(picked)), 1)
        self.assertEqual(self.calls["restart_watcher"], 1)

    def test_pick_cancelled_timeout_and_busy(self):
        web.HOOKS["pick_folder"] = lambda: None
        r = self.post({}, "/api/watch-dirs/pick")
        self.assertEqual((r.status_code, r.get_json()), (200, {"ok": False, "cancelled": True}))

        def timeout():
            raise TimeoutError("x")

        web.HOOKS["pick_folder"] = timeout
        self.assert_failure(self.post({}, "/api/watch-dirs/pick"), 504, error="timeout")

        def busy():
            raise RuntimeError("busy")

        web.HOOKS["pick_folder"] = busy
        self.assert_failure(self.post({}, "/api/watch-dirs/pick"), 409, error="busy")
        self.assertEqual(self.get()["watch_dirs"], [str(self.shots)])


# ============================== 恢复默认 ==============================
class TestSettingsReset(_Base):
    def customize(self):
        extra = self.root / "extra"
        extra.mkdir()
        self.post({"capture_engine": "system", "capture_magnifier": False, "window_capture_shadow": True,
                   "after_capture_copy": False, "qa_position": "left", "qa_autoclose_sec": 15})
        self.post({"telemetry_enabled": False, "email_optin_enabled": True, "optin_email": "me@example.com",
                   "clipboard_enabled": True, "clipboard_text_enabled": True,
                   "clipboard_exclusions": {"card": False}, "cleanup_days": 30,
                   "watch_dirs": [str(self.shots), str(extra)], "autostart": True, "paused": True})
        self.set_combo("shutter_window", 18, SHIFT | CMD, "⇧⌘1", True)
        self.set_combo("capture_text", 12, CMD | SHIFT, "⇧⌘Q", False)
        self.client_row = ai_context.create_client("My AI", ["context.search"])
        self.sid = self.add_snippet_with_hotkey("签名", 14, OPT | CMD, "⌥⌘E")

    CAPTURE_KEYS = tuple(config.CAPTURE_DEFAULTS)
    UNTOUCHED = ("telemetry_enabled", "email_optin_enabled", "optin_email", "watch_dirs", "clipboard_enabled",
                 "clipboard_text_enabled", "clipboard_exclusions", "cleanup_days", "autostart", "paused")

    def assert_untouched(self, before, after):
        for k in self.UNTOUCHED:
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(after["snippet_hotkeys"], before["snippet_hotkeys"])
        self.assertEqual([c["id"] for c in ai_context.list_clients()], [self.client_row["id"]])

    def test_reset_all(self):
        self.customize()
        self.service.enabled.return_value = True
        before = self.get()
        r = self.post({"scope": "all"}, "/api/settings/reset")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        b = r.get_json()
        self.assertIs(b["ok"], True)
        after = b["settings"]
        for k in self.CAPTURE_KEYS:
            self.assertEqual(after[k], config.CAPTURE_DEFAULTS[k], k)
        for a, d in config.default_hotkeys().items():
            got = after["hotkeys"][a]
            self.assertEqual({k: got[k] for k in ("keyCode", "mask", "label", "enabled")},
                             {k: d[k] for k in ("keyCode", "mask", "label", "enabled")}, a)
        self.assert_untouched(before, after)
        self.assertEqual(after["telemetry_enabled"], False)   # 用户关掉的统计不能被重置悄悄打开
        self.assertEqual(self.get()["hotkeys"], after["hotkeys"], "落盘后读回一致")
        self.assertEqual(self.calls["restart_hotkey"] >= 1, True)

    def test_reset_capture_only(self):
        self.customize()
        before = self.get()
        restarts = self.calls["restart_hotkey"]
        after = self.post({"scope": "capture"}, "/api/settings/reset").get_json()["settings"]
        for k in self.CAPTURE_KEYS:
            self.assertEqual(after[k], config.CAPTURE_DEFAULTS[k], k)
        self.assertEqual(after["hotkeys"], before["hotkeys"], "快捷键不动")
        self.assert_untouched(before, after)
        self.assertEqual(self.calls["restart_hotkey"], restarts, "只重置截图键不重启热键助手")

    def test_reset_hotkeys_only(self):
        self.customize()
        before = self.get()
        restarts = self.calls["restart_hotkey"]
        after = self.post({"scope": "hotkeys"}, "/api/settings/reset").get_json()["settings"]
        for k in self.CAPTURE_KEYS:
            self.assertEqual(after[k], before[k], k)
        self.assertTrue(after["hotkeys"]["shutter_region"]["enabled"])
        self.assertFalse(after["hotkeys"]["shutter_window"]["enabled"])
        self.assertEqual(after["hotkeys"]["shutter_window"]["label"], "⌥⌘W")
        self.assertEqual(after["hotkeys"]["capture_text"]["label"], "⇧⌘1")
        self.assertTrue(after["hotkeys"]["capture_text"]["enabled"])
        self.assert_untouched(before, after)
        self.assertEqual(self.calls["restart_hotkey"], restarts + 1)

    def test_reset_invalid_scope(self):
        before = self.disk()
        for body in ({"scope": "everything"}, {"scope": None}, {}, {"scope": ["all"]}):
            self.assert_failure(self.post(body, "/api/settings/reset"), 400, field="scope", error="invalid_scope")
        self.assertEqual(self.disk(), before)


# ============================== 权限 / 资料库位置 / 设置窗口 / open-url ==============================
class TestSettingsMisc(_Base):
    def test_permissions_structure(self):
        with mock.patch.object(web.permissions, "screen_recording_ok", return_value=True), \
                mock.patch.object(web.permissions, "desktop_readable", return_value=False), \
                mock.patch.object(web.permissions, "accessibility_ok", return_value=False):
            r = self.client.get("/api/permissions")
        self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True, "screen_recording": True, "desktop_files": False, "accessibility": False}))
        with mock.patch.object(web.permissions, "screen_recording_ok", return_value=False), \
                mock.patch.object(web.permissions, "desktop_readable", return_value=True), \
                mock.patch.object(web.permissions, "accessibility_ok", return_value=True):
            self.assertEqual(self.client.get("/api/permissions").get_json(),
                             {"ok": True, "screen_recording": False, "desktop_files": True, "accessibility": True})

    def test_permissions_use_live_probe(self):
        """卡 G：撤销后进程内 preflight 仍是 True，/api/permissions 要报活探针的值。"""
        live = {"screen": False, "accessibility": False}
        with mock.patch.object(web.permissions, "live_check", side_effect=lambda k: live[k]) as lc, \
                mock.patch.object(web.permissions, "CGPreflightScreenCaptureAccess", lambda: True), \
                mock.patch("Quartz.CGPreflightPostEventAccess", return_value=True), \
                mock.patch.object(web.permissions, "desktop_readable", return_value=True):
            body = self.client.get("/api/permissions").get_json()
            self.assertEqual((body["screen_recording"], body["accessibility"]), (False, False))
            self.assertEqual(sorted(c.args[0] for c in lc.call_args_list),
                             ["accessibility", "screen"])
            live.update(screen=None, accessibility=None)          # 探针不可用 → 回退进程内值
            body = self.client.get("/api/permissions").get_json()
            self.assertEqual((body["screen_recording"], body["accessibility"]), (True, True))

    def test_permissions_open(self):
        for pane in ("screen", "files"):
            self.assertEqual(self.post({"pane": pane}, "/api/permissions/open").get_json(), {"ok": True})
        self.assertEqual(self.calls["permissions_open"], ["screen", "files"])
        for bad in ({"pane": "mic"}, {"pane": None}, {}):
            self.assert_failure(self.post(bad, "/api/permissions/open"), 400, field="pane")
        self.assertEqual(self.calls["permissions_open"], ["screen", "files"])

    def test_reveal_data(self):
        self.assertEqual(self.post({}, "/api/reveal-data").get_json(), {"ok": True})
        self.assertEqual(self.calls["reveal_data"], 1)

    def test_settings_window_open_and_close(self):
        self.assertEqual(self.post({"section": "ai"}, "/api/settings-window/open").get_json(), {"ok": True})
        self.assertEqual(self.post({}, "/api/settings-window/open").get_json(), {"ok": True})
        self.assertEqual(self.post({"section": "nonsense"}, "/api/settings-window/open").status_code, 200)
        self.assertEqual(self.calls["open_settings_window"], ["ai", None, None])
        self.assertEqual(self.post({}, "/api/settings-window/close").get_json(), {"ok": True})
        self.assertEqual(self.calls["close_settings_window"], 1)

    def test_clipboard_window_open(self):
        self.assertEqual(self.post({}, "/api/clipboard-window/open").get_json(), {"ok": True})
        self.assertEqual(self.calls["show_clipboard"], 1)
        web.HOOKS.pop("show_clipboard", None)
        self.assert_failure(self.post({}, "/api/clipboard-window/open"), 503, field="window")

    def test_open_url_allows_exact_contact_mailto_only(self):
        ok = self.post({"url": "mailto:shotbox@gatheon.com"}, "/api/open-url")
        self.assertEqual((ok.status_code, ok.get_json()), (200, {"ok": True}))
        self.assertEqual(self.calls["open_url"], ["mailto:shotbox@gatheon.com"])
        for bad in ("mailto:evil@example.com", "mailto:shotbox@gatheon.com?subject=hi",
                    "mailto:shotbox@gatheon.com,evil@example.com", "mailto:", "mailto:other@gatheon.com",
                    "http://box.gatheon.com", "https://evil.com", "javascript:alert(1)", ""):
            r = self.post({"url": bad}, "/api/open-url")
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.post({"url": "https://box.gatheon.com/privacy"}, "/api/open-url").status_code, 200)
        self.assertEqual(self.calls["open_url"], ["mailto:shotbox@gatheon.com", "https://box.gatheon.com/privacy"])


class TestSettingsPage(_Base):
    def setUp(self):
        super().setUp()
        self.ui = self.root / "ui"
        self.ui.mkdir()
        p = mock.patch.object(web, "_SETTINGS_UI_DIR", self.ui)
        p.start()
        self.addCleanup(p.stop)

    def test_page_and_static_files(self):
        (self.ui / "index.html").write_text("<!doctype html><html><body>设置</body></html>", encoding="utf-8")
        (self.ui / "tokens.css").write_text(":root{}", encoding="utf-8")
        (self.ui / "settings.css").write_text("body{}", encoding="utf-8")
        (self.ui / "settings.js").write_text("void 0", encoding="utf-8")
        (self.ui / "app-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content_type.startswith("text/html") and "utf-8" in r.content_type.lower(), r.content_type)
        self.assertIn("设置", r.get_data(as_text=True))
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        for name, ctype in (("tokens.css", "text/css"), ("settings.css", "text/css"), ("settings.js", "javascript"), ("app-icon.png", "image/png")):
            rr = self.client.get("/settings/" + name)
            self.assertEqual(rr.status_code, 200, name)
            self.assertIn(ctype, rr.content_type)

    def test_missing_files_are_404_not_500(self):
        self.assertEqual(self.client.get("/settings").status_code, 404)
        self.assertEqual(self.client.get("/settings/settings.css").status_code, 404)

    def test_only_whitelisted_names_are_served(self):
        (self.ui / "index.html").write_text("x", encoding="utf-8")
        (self.ui / "secret.txt").write_text("nope", encoding="utf-8")
        for name in ("secret.txt", "index.html", "..%2Fweb.py", "%2e%2e%2fapp.py", "settings.css/../secret.txt"):
            self.assertEqual(self.client.get("/settings/" + name).status_code, 404, name)

    def test_real_ui_dir_default_points_inside_package(self):
        self.assertEqual(_ORIG_UI_DIR, Path(web.__file__).resolve().parent / "ui" / "settings")


# ============================== 录制接口（经 HOOK）==============================
class TestRecordEndpoints(_Base):
    def test_record_validates_action_and_passes_it_to_hook(self):
        started = []
        web.HOOKS["record_hotkey"] = lambda action: started.append(action) or True
        self.assertEqual(self.post({"action": "shutter_window"}, "/api/hotkey/record").get_json(), {"ok": True})
        self.assertEqual(started, ["shutter_window"])
        for bad in ({"action": "nope"}, {"action": None}, {"action": ["a"]}, {}):
            self.assert_failure(self.post(bad, "/api/hotkey/record"), 400, field="action", error="invalid_action")
        self.assertEqual(started, ["shutter_window"])

    def test_record_busy_is_409(self):
        web.HOOKS["record_hotkey"] = lambda action: False
        self.assert_failure(self.post({"action": "shutter_window"}, "/api/hotkey/record"), 409, error="busy")

    def test_old_parameterless_record_is_rejected(self):
        web.HOOKS["record_hotkey"] = lambda action: True
        self.assert_failure(self.post({}, "/api/hotkey/record"), 400, error="invalid_action")

    def test_status_passthrough_and_idle_default(self):
        self.assertEqual(self.client.get("/api/hotkey/record/status").get_json()["state"], "idle")
        st = {"state": "conflict", "action": "shutter_window",
              "combo": {"keyCode": 18, "mask": 768, "label": "⇧⌘1"},
              "conflict": {"kind": "action", "action": "capture_text", "snippet_id": None,
                           "name": "截取文字", "label": "⇧⌘1"}}
        web.HOOKS["record_status"] = lambda: dict(st)
        got = self.client.get("/api/hotkey/record/status").get_json()
        for k, v in st.items():
            self.assertEqual(got[k], v)

    def test_resolve_paths(self):
        web.HOOKS["record_resolve"] = lambda d: {"ok": True, "state": "saved" if d == "replace" else "cancelled"}
        b = self.post({"decision": "replace"}, "/api/hotkey/record/resolve").get_json()
        self.assertIs(b["ok"], True)
        self.assertIn("hotkeys", b["settings"])
        self.assertEqual(self.post({"decision": "cancel"}, "/api/hotkey/record/resolve").status_code, 200)
        self.assert_failure(self.post({"decision": "maybe"}, "/api/hotkey/record/resolve"), 400, error="invalid_decision")
        web.HOOKS["record_resolve"] = lambda d: {"ok": False, "error": "not_conflict"}
        self.assert_failure(self.post({"decision": "replace"}, "/api/hotkey/record/resolve"), 409, error="not_conflict")

    def test_end_to_end_replace_through_real_session_and_disk(self):
        """真实 HotkeyRecordSession + 真实落盘（只替身掉监听与助手）：录 ⇧⌘1 给窗口截图 → 冲突 → 替换 → capture_text 停用。"""
        restarts = []
        session = app_mod.HotkeyRecordSession(
            get_hotkeys=lambda: config.load_config()["hotkeys"],
            get_snippets=clipboard_store.snippets_with_hotkey,
            commit=app_mod._commit_recorded_combo,
            stop_listening=lambda: None, restart=lambda: restarts.append(1))
        web.HOOKS.update({"record_hotkey": lambda a: session.start(a) is not None,
                          "record_status": session.status, "record_resolve": session.resolve})
        self.assertEqual(self.post({"action": "shutter_window"}, "/api/hotkey/record").status_code, 200)
        self.assertEqual(self.client.get("/api/hotkey/record/status").get_json()["state"], "recording")
        self.assert_failure(self.post({"action": "scroll_capture"}, "/api/hotkey/record"), 409, error="busy")
        session.feed(18, NS_SHIFT | NS_CMD, "!")   # 主线程监听里收到 ⇧⌘1
        st = self.client.get("/api/hotkey/record/status").get_json()
        self.assertEqual((st["state"], st["conflict"]["action"], st["combo"]["label"]),
                         ("conflict", "capture_text", "⇧⌘1"))
        self.assertTrue(self.get()["hotkeys"]["capture_text"]["enabled"], "冲突待决时尚未写入")
        self.assertEqual(self.get()["hotkeys"]["shutter_window"]["label"], "⌥⌘W")
        b = self.post({"decision": "replace"}, "/api/hotkey/record/resolve").get_json()
        hk = b["settings"]["hotkeys"]
        self.assertEqual((hk["shutter_window"]["label"], hk["shutter_window"]["enabled"]), ("⇧⌘1", True))
        self.assertFalse(hk["capture_text"]["enabled"])
        disk = self.disk()["hotkeys"]
        self.assertFalse(disk["capture_text"]["enabled"])
        self.assertEqual(disk["shutter_window"]["mask"], 768)
        self.assertEqual(len(restarts), 2, "冲突时按旧配置恢复一次，替换后按新配置再重启一次")


# ============================== 评审修复（2026-10-05）：服务端半边 ==============================
class TestReviewFixes(_Base):
    # —— M4：敏感内容三个勾选按项合并，两次单项写入互不覆盖 ——
    def test_exclusion_single_item_posts_never_clobber_other_items(self):
        self.post({"clipboard_exclusions": {"otp": False}})
        r = self.post({"clipboard_exclusions": {"card": False}})
        self.assertEqual(r.get_json()["clipboard_exclusions"], {"password": True, "otp": False, "card": False})
        self.post({"clipboard_exclusions": {"card": True}})        # 以任意顺序到达都只动自己那一项
        self.post({"clipboard_exclusions": {"otp": True}})
        self.assertEqual(self.get()["clipboard_exclusions"], {"password": True, "otp": True, "card": True})
        self.assertEqual(self.disk()["clipboard_exclusions"], {"password": True, "otp": True, "card": True})

    def test_exclusion_concurrent_single_item_posts_all_land(self):
        errors = []

        def flip(name):
            try:
                c = web.app.test_client()
                for _ in range(5):
                    for v in (False, True, False):
                        r = c.post("/api/settings", json={"clipboard_exclusions": {name: v}})
                        assert r.status_code == 200, r.get_data(as_text=True)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ths = [threading.Thread(target=flip, args=(n,)) for n in ("password", "otp", "card")]
        for t in ths:
            t.start()
        for t in ths:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(self.get()["clipboard_exclusions"], {"password": False, "otp": False, "card": False})

    # —— M6：恢复默认快捷键时让位于片段快捷键 ——
    def test_reset_hotkeys_yields_to_a_snippet_hotkey_and_reports_it(self):
        self.add_snippet_with_hotkey("签名", 41, CTRL | CMD, "⌃⌘;")   # 占了「快速粘贴面板」的默认组合
        self.set_combo("quickpaste_palette", 31, CMD | OPT, "⌥⌘O", True)
        b = self.post({"scope": "hotkeys"}, "/api/settings/reset").get_json()
        hk = b["settings"]["hotkeys"]
        self.assertEqual((hk["quickpaste_palette"]["label"], hk["quickpaste_palette"]["enabled"]), ("⌃⌘;", False))
        self.assertEqual(b["hotkeys_disabled"], [{"action": "quickpaste_palette", "name": "快速粘贴面板",
                                                  "label": "⌃⌘;", "snippet": "签名"}])
        self.assertEqual(self.disk()["hotkeys"]["quickpaste_palette"]["enabled"], False)
        self.assertEqual(self.get()["snippet_hotkeys"], [{"id": 1, "title": "签名", "label": "⌃⌘;"}],
                         "片段的快捷键不受恢复默认影响")
        self.assertFalse(b["settings"]["defaults"]["hotkeys"]["quickpaste_palette"]["enabled"],
                         "有效默认值同样让位，恢复后「恢复默认」入口不再显示成有改动")
        for a in ("shutter_region", "capture_text"):
            self.assertTrue(hk[a]["enabled"], a)

    def test_reset_all_yields_too_and_no_collision_reports_empty_list(self):
        self.add_snippet_with_hotkey("截图备忘", 19, SHIFT | CMD, "⇧⌘2")   # 占了「区域截图」的默认组合
        b = self.post({"scope": "all"}, "/api/settings/reset").get_json()
        self.assertFalse(b["settings"]["hotkeys"]["shutter_region"]["enabled"])
        self.assertEqual([d["action"] for d in b["hotkeys_disabled"]], ["shutter_region"])
        self.assertEqual(b["hotkeys_disabled"][0]["snippet"], "截图备忘")
        clean = self.post({"scope": "capture"}, "/api/settings/reset").get_json()
        self.assertEqual(clean["hotkeys_disabled"], [])

    def test_default_hotkeys_yielding_to_snippets_is_pure(self):
        before = config.default_hotkeys()
        out, yielded = config.default_hotkeys_yielding_to_snippets(
            [{"id": 1, "title": "甲", "hk_keycode": 41, "hk_mask": CTRL | CMD, "hk_label": "⌃⌘;"},
             {"id": 2, "title": "无键", "hk_keycode": 0, "hk_mask": 0, "hk_label": ""}])
        self.assertEqual(config.default_hotkeys(), before, "不改出厂默认表")
        self.assertEqual([y["action"] for y in yielded], ["quickpaste_palette"])
        self.assertEqual(config.default_hotkeys_yielding_to_snippets([])[1], [])

    # —— L1：watch_dirs 新增项必须是完整路径 ——
    def test_watch_dirs_rejects_new_relative_path_but_keeps_legacy_entries(self):
        before = self.disk()
        b = self.assert_failure(self.post({"watch_dirs": [str(self.shots), "tests"]}), 400,
                                field="watch_dirs", error="invalid_dir")
        self.assertIn("完整", b["message"])
        self.assert_failure(self.post({"watch_dirs": [str(self.shots), "../x"]}), 400, error="invalid_dir")
        self.assertEqual(self.disk(), before, "拒绝时一个字都不写")
        # 老配置里已经有的相对路径条目：用户移除别的文件夹时要能原样带回去，不能把人卡死
        self.seed(lambda c: c.__setitem__("watch_dirs", [str(self.shots), "legacy-rel"]))
        other = self.root / "other"
        other.mkdir()
        r = self.post({"watch_dirs": [str(self.shots), "legacy-rel", str(other)]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["watch_dirs"], [str(self.shots), "legacy-rel", str(other)])

    def test_watch_dirs_new_absolute_path_is_normalized(self):
        (self.root / "d" / "x").mkdir(parents=True)
        r = self.post({"watch_dirs": [str(self.shots), str(self.root / "d" / "x" / "..")]})
        self.assertEqual(r.get_json()["watch_dirs"], [str(self.shots), str(self.root / "d")])

    # —— L2：qa_autoclose_sec 读出归一化 ——
    def test_qa_autoclose_is_normalized_on_read(self):
        for raw, want in (("<b>x</b>", 8), (99999, 3600), (7.6, 8), (15.0, 15), (True, 8), ("5", 5),
                          (None, 8), (-3, 8), (0, 0), (8, 8)):
            self.seed(lambda c, v=raw: c.__setitem__("qa_autoclose_sec", v))
            got = self.get()["qa_autoclose_sec"]
            self.assertEqual((type(got), got), (int, want), repr(raw))

    # —— L4：打开系统设置失败要如实返回 ——
    def test_permissions_open_reports_failure(self):
        web.HOOKS["permissions_open"] = lambda pane: False
        b = self.assert_failure(self.post({"pane": "screen"}, "/api/permissions/open"), 500,
                                field="pane", error="open_failed")
        self.assertIn("没能打开", b["message"])

    def test_open_pane_checks_the_exit_status(self):
        import shotbox.permissions as perms
        # NSWorkspace 路径在单测里一律替换掉（否则会真的拉起系统设置）；前置也不做
        with mock.patch.object(perms, "_workspace_open", return_value=False), \
             mock.patch.object(perms, "_settings_frontmost", return_value=True):
            with mock.patch.object(perms.subprocess, "run", return_value=mock.Mock(returncode=0)):
                self.assertTrue(perms.open_pane("screen").startswith("open:"))
            # `open <url>` 全失败 → 退到只开系统设置 App；连 App 都开不了才是 ''
            with mock.patch.object(perms.subprocess, "run", return_value=mock.Mock(returncode=1)):
                self.assertEqual(perms.open_pane("screen"), "")
            with mock.patch.object(perms.subprocess, "run", side_effect=OSError("no open")):
                self.assertEqual(perms.open_pane("files"), "")
        with mock.patch.object(perms, "_workspace_open", return_value=True), \
             mock.patch.object(perms, "_settings_frontmost", return_value=True):
            self.assertTrue(perms.open_pane("accessibility").startswith("workspace:"))
        self.assertEqual(perms.open_pane("mic"), "")

    # —— L5：launchctl 不占配置锁，且有超时 ——
    def test_autostart_runs_outside_the_config_lock_and_write_still_lands(self):
        owned = []
        self.service.enable.side_effect = lambda: owned.append(config.LOCK._is_owned())
        r = self.post({"autostart": True, "capture_engine": "system"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(owned, [False], "service.enable 不能在持有配置锁时执行")
        self.assertEqual(self.disk()["capture_engine"], "system")
        self.assertNotIn("autostart", self.disk())

    def test_slow_launchctl_does_not_block_other_config_writers(self):
        entered, release = threading.Event(), threading.Event()

        def slow_enable():
            entered.set()
            release.wait(5)
        self.service.enable.side_effect = slow_enable
        th = threading.Thread(target=lambda: web.app.test_client().post("/api/settings", json={"autostart": True}), daemon=True)
        th.start()
        self.assertTrue(entered.wait(3))
        t0 = time.time()
        config.update_config(lambda c: c.__setitem__("scroll_autoscroll", False))
        self.assertLess(time.time() - t0, 0.5, "别的写配置的人被 launchctl 挡住了")
        release.set()
        th.join(5)

    def test_autostart_is_rolled_back_when_the_recheck_fails(self):
        """锁外这段时间配置被别处改成让本次请求不合法（这里：另一个动作占了同组合），开机启动退回去再失败。"""
        self.set_combo("shutter_window", 13, CMD | OPT, "⌥⌘W", False)

        def enable_and_race():
            self.set_combo("capture_text", 13, CMD | OPT, "⌥⌘W", True)   # 别处把 capture_text 改到同一个组合并启用
        self.service.enable.side_effect = enable_and_race
        r = self.post({"autostart": True, "hotkeys": {"shutter_window": {"enabled": True}}})
        self.assert_failure(r, 409, error="conflict")
        self.service.disable.assert_called_once_with()   # was_on 为假 → 退回「关」
        self.assertFalse(self.disk()["hotkeys"]["shutter_window"]["enabled"])

    def test_launchctl_bootstrap_has_a_timeout_and_a_hang_is_not_fatal(self):
        import shotbox.service as svc
        plist = self.root / "LaunchAgents" / "x.plist"
        calls = []

        def hang(cmd, **kw):
            calls.append(kw.get("timeout"))
            raise svc.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        with mock.patch.object(svc, "PLIST", str(plist)), mock.patch.object(svc.subprocess, "run", hang):
            self.assertTrue(svc.enable())
        self.assertEqual(calls, [svc.BOOTSTRAP_TIMEOUT_S])
        self.assertTrue(plist.exists(), "plist 已写好，下次登录照常拉起")

    # —— L9：统计收录数出错时不给数字 ——
    def test_library_total_is_none_when_count_fails(self):
        with mock.patch.object(web.db, "conn", side_effect=RuntimeError("db locked")):
            self.assertIsNone(self.get()["library_total"])
        self.assertEqual(self.get()["library_total"], 0)

    # —— M7：主窗口焦点刷新用的轻量指标 ——
    def test_stats_exposes_latest_id_for_the_focus_refresh_signature(self):
        with mock.patch.object(web, "_ensure_color_backfill"), mock.patch.object(web, "_ensure_thumb_regen"):
            st0 = self.client.get("/api/stats").get_json()
            self.assertEqual((st0["total"], st0["latest_id"]), (0, 0))
            ts = "2026-10-05T10:00:00+00:00"
            rid = db.insert({
                "content_hash": "h1", "captured_at": ts, "ingested_at": ts, "path": "/tmp/a.png", "thumb_path": "/tmp/a.jpg",
                "fmt": "png", "width": 10, "height": 10, "ocr_text": "x", "ocr_conf": 0.9, "app_bundle": "a", "app_name": "A",
                "window_title": "", "url": "", "title": "t", "tags": "", "category": "技术", "engine": "t",
                "value_grade": "normal", "junk_signals": "[]", "junk_score": 0, "state": "saved", "capture_route": "file",
                "collections": "[]", "context_source": "t", "url_host": "", "dominant_color": "blue"})
            st1 = self.client.get("/api/stats").get_json()
        self.assertEqual((st1["total"], st1["latest_id"]), (1, rid))

    def test_main_window_script_has_the_gated_focus_refresh(self):
        html = web.SPA_HTML
        self.assertIn("async function reloadLoaded()", html)
        self.assertIn("S.statsSig=", html)
        self.assertIn("if(sig===S.listSig)return;", html, "资料库没变化就不刷新列表")
        self.assertNotIn("Promise.resolve(loadStats()).then(()=>loadItems())", html, "旧的每次焦点都整页重取已删除")


# ============================== 原生壳里不依赖显示的部分 ==============================
class TestNativeMenuItems(unittest.TestCase):
    def test_app_menu_gets_settings_and_close_items_idempotently(self):
        from AppKit import NSMenu
        import shotbox.window as window
        menu = NSMenu.alloc().init()
        menu.addItemWithTitle_action_keyEquivalent_("退出 Shotbox", "terminate:", "q")
        window._ensure_app_menu_items(menu)
        window._ensure_app_menu_items(menu)   # 再来一次不重复
        items = [(str(i.title()), str(i.keyEquivalent()), str(i.action() or "")) for i in menu.itemArray()]
        self.assertEqual(items, [("关于 Shotbox", "", "openAbout:"), ("检查更新…", "", "checkUpdates:"), ("", "", ""),
                                 ("设置…", ",", "openSettings:"), ("关闭窗口", "w", "performClose:"),
                                 ("", "", ""), ("退出 Shotbox", "q", "terminate:")])
        self.assertIs(menu.itemAtIndex_(0).target(), window._menu_target)
        self.assertIs(menu.itemAtIndex_(3).target(), window._menu_target)
        self.assertIsNone(menu.itemAtIndex_(4).target(), "关闭窗口走响应链，不绑 target")

    def test_top_menus_find_and_window_idempotently(self):
        from AppKit import NSMenu, NSMenuItem
        import shotbox.window as window
        main = NSMenu.alloc().init()
        main.addItem_(NSMenuItem.alloc().init())
        window._ensure_top_menus(main)
        window._ensure_top_menus(main)   # 再来一次不重复
        subs = {str(main.itemAtIndex_(i).submenu().title()): main.itemAtIndex_(i).submenu()
                for i in range(main.numberOfItems()) if main.itemAtIndex_(i).submenu() is not None}
        self.assertEqual(sorted(subs), ["查找", "窗口"])
        find = subs["查找"].itemAtIndex_(0)
        self.assertEqual((str(find.title()), str(find.keyEquivalent()), str(find.action())), ("查找…", "f", "findInMain:"))
        win_items = [(str(i.title()), str(i.keyEquivalent()), str(i.action() or "")) for i in subs["窗口"].itemArray()]
        self.assertIn(("最小化", "m", "performMiniaturize:"), win_items)

    def test_main_window_still_exposes_open_settings_compat_flag(self):
        import inspect
        import shotbox.window as window
        self.assertIn("open_settings", inspect.signature(window.show).parameters)
        self.assertTrue(callable(window.show_settings) and callable(window.close_settings))


if __name__ == "__main__":
    unittest.main(verbosity=2)
