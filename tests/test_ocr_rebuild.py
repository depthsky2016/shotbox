# -*- coding: utf-8 -*-
"""0.9.4 B2：OCR 补识别（自动）+ 全量重识别（手动）。

覆盖：补识别选取条件、不降级、用户字段不动、占位 / 空标题补齐、断点续跑、暂停 / 取消、
备份与保留 3 份、失败重试一次、崩溃中断防护、新路由跨站闸、推理闸（入库优先）、
以及一条用真引擎识别合成图的端到端。

纪律：临时 DATA / DB（不碰真实 Application Support）；除端到端那条外 OCR 全部打桩；
不发遥测（ocr_image_background 本身不打点，真引擎初始化的打点也 patch 掉）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db, ocr, ocr_rebuild  # noqa: E402
from shotbox.web import app  # noqa: E402


class _DBBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-ocr-rebuild-")
        self.dir = Path(self.tmp.name)
        self.old_db_path, self.old_data = config.DB_PATH, config.DATA
        config.DATA = self.dir / "data"
        config.DATA.mkdir()
        config.DB_PATH = config.DATA / "shotbox.db"
        db.init()
        self._yield = patch.object(ocr_rebuild, "YIELD_SEC", 0)
        self._yield.start()
        ocr_rebuild._worker_token = None
        self.ocr_calls = []
        self.ocr_map = {}

    def tearDown(self):
        self._yield.stop()
        self._wait_worker_idle()
        config.DB_PATH, config.DATA = self.old_db_path, self.old_data
        self.tmp.cleanup()

    def _wait_worker_idle(self, timeout=10):
        deadline = time.monotonic() + timeout
        while ocr_rebuild._worker_token is not None and time.monotonic() < deadline:
            time.sleep(0.02)

    # —— 造数据 ——
    def add(self, name, ocr_text="", title=None, app_name="微信", make_file=True, **over):
        p = self.dir / (name + ".png")
        if make_file:
            p.write_bytes(b"\x89PNG fake")
        rec = {
            "content_hash": name, "captured_at": "2026-09-06T10:00:00+08:00",
            "ingested_at": "2026-09-06T10:00:01+08:00", "path": str(p), "thumb_path": None,
            "dominant_color": "gray", "fmt": "png", "width": 800, "height": 600,
            "ocr_text": ocr_text, "ocr_conf": 0.9 if ocr_text else 0.0,
            "app_bundle": "com.tencent.xinWeChat", "app_name": app_name,
            "window_title": None, "url": None,
            "title": title if title is not None else ("%s · 无文字图像" % app_name),
            "tags": json.dumps(["聊天"], ensure_ascii=False), "category": "聊天",
            "engine": "heuristic", "value_grade": "normal",
            "junk_signals": "[]", "junk_score": 0, "state": "saved",
            "capture_route": "shutter", "collections": json.dumps(["chat"]),
            "context_source": "none", "url_host": None,
        }
        rec.update(over)
        rid = db.insert(rec)
        self.assertTrue(rid)
        return rid, str(p)

    def row(self, rid):
        return dict(db.get(rid))

    def fake_ocr(self, path):
        self.ocr_calls.append(path)
        v = self.ocr_map.get(path, ("", 0.0))
        if isinstance(v, Exception):
            raise v
        if callable(v):
            return v(path)
        return v

    def patched_engine(self, gen=6):
        return [patch.object(ocr_rebuild.ocr, "ocr_image_background", side_effect=self.fake_ocr),
                patch.object(ocr_rebuild.ocr, "engine_generation", return_value=gen)]

    def run_with_engine(self, fn, gen=6):
        ps = self.patched_engine(gen)
        for p in ps:
            p.start()
        try:
            return fn()
        finally:
            for p in reversed(ps):
                p.stop()

    def sql(self, q, args=()):
        """测试侧直连读写（用完即关，写即提交）。"""
        with closing(sqlite3.connect(config.DB_PATH)) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(q, args).fetchall()
            c.commit()
            return rows

    def attempt(self, rid):
        if not self.sql("SELECT 1 FROM sqlite_master WHERE name='ocr_attempts'"):
            return None
        r = self.sql("SELECT * FROM ocr_attempts WHERE shot_id=?", (rid,))
        return dict(r[0]) if r else None

    def items(self):
        return {r[0]: (r[1], r[2]) for r in
                self.sql("SELECT shot_id, status, attempts FROM ocr_rebuild_items")}

    def start_sync(self):
        """start() 但不起后台线程：备份 + 建进度表，然后在当前线程里跑循环。"""
        with patch.object(ocr_rebuild, "_spawn_worker"):
            res = ocr_rebuild.start()
        self.assertTrue(res["ok"], res)
        return res


class TestAutofillSelection(_DBBase):
    def test_fills_empty_ocr_with_original_present_and_skips_missing(self):
        a, pa = self.add("a")
        b, pb = self.add("b", make_file=False)          # 原图缺失
        c, pc = self.add("c", ocr_text="已有文字 原样")    # 已有 OCR，不是候选
        self.ocr_map[pa] = ("Hello 补上的文字\n第二行", 0.88)
        summary = self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.ocr_calls, [pa])
        self.assertEqual(summary["filled"], 1)
        self.assertEqual(summary["missing"], 1)
        self.assertEqual(self.row(a)["ocr_text"], "Hello 补上的文字\n第二行")
        self.assertAlmostEqual(self.row(a)["ocr_conf"], 0.88)
        self.assertEqual(self.row(b)["ocr_text"], "")
        self.assertIsNone(self.attempt(b), "原图缺失不记尝试（下次启动原图回来了还能补）")
        self.assertEqual(self.row(c)["ocr_text"], "已有文字 原样")

    def test_still_empty_is_not_retried_until_engine_generation_upgrades(self):
        a, pa = self.add("a")
        self.run_with_engine(ocr_rebuild.run_autofill)            # 识别后仍无字
        self.assertEqual(self.attempt(a)["result"], "empty")
        self.assertEqual(self.attempt(a)["engine_gen"], 6)
        self.run_with_engine(ocr_rebuild.run_autofill)            # 同代际：不再跑
        self.assertEqual(self.ocr_calls, [pa])
        self.run_with_engine(ocr_rebuild.run_autofill, gen=3)     # 回退到更低代际也不重跑
        self.assertEqual(self.ocr_calls, [pa])
        self.run_with_engine(ocr_rebuild.run_autofill, gen=7)     # 引擎升代：再试一次
        self.assertEqual(self.ocr_calls, [pa, pa])
        self.assertEqual(self.attempt(a)["engine_gen"], 7)

    def test_interrupted_attempt_gets_one_more_try_then_stops(self):
        """崩溃防护：处理中被打断（进程退出）→ 下次再试一次；再被打断就不再试。"""
        a, pa = self.add("a")
        ocr_rebuild._conn().close()  # 建表
        self.sql("INSERT INTO ocr_attempts VALUES (?,?,?,?,?)", (a, 6, "inflight", 1, "x"))
        self.ocr_map[pa] = ("后来识别出来了", 0.9)
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.ocr_calls, [pa])
        self.assertEqual(self.row(a)["ocr_text"], "后来识别出来了")

        b, pb = self.add("b")
        self.sql("INSERT INTO ocr_attempts VALUES (?,?,?,?,?)", (b, 6, "inflight", 2, "x"))
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertNotIn(pb, self.ocr_calls)

    def test_engine_unavailable_records_nothing(self):
        a, _ = self.add("a")
        res = self.run_with_engine(ocr_rebuild.run_autofill, gen=None)
        self.assertEqual(res, {"skipped": "engine_unavailable"})
        self.assertEqual(self.ocr_calls, [])
        self.assertIsNone(self.attempt(a))

    def test_recycled_rows_are_not_candidates(self):
        a, pa = self.add("a", state="recycled")
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.ocr_calls, [])


class TestWriteWhitelist(_DBBase):
    USER_COLS = ("tags", "category", "value_grade", "junk_signals", "junk_score", "collections",
                 "pinned", "state", "recycled_at", "engine", "app_name", "app_bundle", "path",
                 "thumb_path", "captured_at", "dominant_color", "capture_route", "window_title",
                 "url", "url_host", "context_source", "content_hash", "width", "height")

    def test_user_fields_untouched_and_real_title_kept(self):
        rid, p = self.add("u", ocr_text="旧的文字 old", title="我的重要标题",
                          tags=json.dumps(["工作", "发票"], ensure_ascii=False), category="票据",
                          value_grade="low", junk_signals=json.dumps(["极小尺寸"], ensure_ascii=False),
                          junk_score=20, collections=json.dumps(["receipt", "link"]))
        db.pin_ids([rid])                      # 置顶（pin_ids 顺带把 grade 提回 normal）
        db.set_grade_ids([rid], "low")         # 再改回 low，确认重识别不会把它「提回」
        db.insert_entities(rid, [{"etype": "money", "value": "¥1", "raw": "¥1"}])
        before = self.row(rid)
        self.ocr_map[p] = ("新识别 https://box.gatheon.com 付款 ¥128.00", 0.95)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        after = self.row(rid)
        for col in self.USER_COLS:
            self.assertEqual(after[col], before[col], col)
        self.assertEqual(after["title"], "我的重要标题")            # 非空、非占位：不动
        self.assertEqual(after["ocr_text"], "新识别 https://box.gatheon.com 付款 ¥128.00")
        self.assertEqual(after["ocr_conf"], 0.95)
        etypes = sorted((r["etype"], r["value"]) for r in db.entities_for(rid))
        self.assertIn(("url", "https://box.gatheon.com"), etypes)
        self.assertNotIn(("money", "¥1"), etypes, "实体按新文字重建，旧实体被替换")

    def test_placeholder_and_empty_titles_are_filled(self):
        a, pa = self.add("a")                                   # 占位「微信 · 无文字图像」
        b, pb = self.add("b", title="")                         # 空标题
        c, pc = self.add("c", title="微信 · 无文字图像X")         # 看着像但不是占位：不动
        for p in (pa, pb, pc):
            self.ocr_map[p] = ("第一行标题\n正文", 0.9)
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.row(a)["title"], "第一行标题")
        self.assertEqual(self.row(b)["title"], "第一行标题")
        self.assertEqual(self.row(c)["title"], "微信 · 无文字图像X")

    def test_no_downgrade_when_new_result_is_empty(self):
        rid, p = self.add("k", ocr_text="原来识别到的字")
        ents = [{"etype": "url", "value": "https://a.com", "raw": "https://a.com"}]
        db.insert_entities(rid, ents)
        self.ocr_map[p] = ("", 0.0)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(self.row(rid)["ocr_text"], "原来识别到的字")
        self.assertEqual(len(db.entities_for(rid)), 1)
        self.assertEqual(self.items()[rid][0], "kept")
        self.assertEqual(ocr_rebuild.status()["kept"], 1)

    def test_unchanged_text_writes_nothing(self):
        rid, p = self.add("s", ocr_text="一样的字")
        self.ocr_map[p] = ("一样的字", 0.5)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(self.row(rid)["ocr_conf"], 0.9)
        self.assertEqual(self.items()[rid][0], "unchanged")


class TestCollectionsAddOnly(_DBBase):
    """0.9.4 收尾：文字确实变化时按 classify_collections 重算合集，只增不减、排除 otp。"""

    def coll(self, rid):
        return json.loads(self.row(rid)["collections"])

    def test_existing_kept_and_new_appended_in_order(self):
        rid, p = self.add("a", collections=json.dumps(["design", "chat"]))
        self.ocr_map[p] = ("付款成功 https://shop.example.com/order", 0.9)
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.coll(rid), ["design", "chat", "link", "receipt"])

    def test_otp_is_never_added_back(self):
        rid, p = self.add("o", collections=json.dumps(["chat"]))
        self.ocr_map[p] = ("您的验证码是 482913，5 分钟内有效", 0.9)
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertIn("otp", [r["etype"] for r in db.entities_for(rid)], "实体照常重建（含 otp）")
        self.assertEqual(self.coll(rid), ["chat"], "但 otp 合集不由重识别加入")

    def test_unchanged_text_leaves_collections_alone(self):
        rid, p = self.add("u", ocr_text="同样 https://a.com", collections="[]")
        self.ocr_map[p] = ("同样 https://a.com", 0.9)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(self.items()[rid][0], "unchanged")
        self.assertEqual(self.row(rid)["collections"], "[]")

    def test_removed_collections_are_not_readded(self):
        """用户 / AI 移除过的合集：与文字无关的（聊天来源）和新旧文字都判得出的（链接）都不加回。"""
        a, pa = self.add("chat_removed", collections="[]")                         # 微信来源，chat 被移除
        b, pb = self.add("link_removed", ocr_text="旧 https://a.com", collections="[]")  # link 被移除
        self.ocr_map[pa] = ("普通的一段话", 0.9)
        self.ocr_map[pb] = ("新 https://a.com 多了几个字", 0.9)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(self.row(a)["ocr_text"], "普通的一段话")
        self.assertEqual(self.coll(a), [])
        self.assertEqual(self.row(b)["ocr_text"], "新 https://a.com 多了几个字")
        self.assertEqual(self.coll(b), [])

    def test_unparseable_collections_are_left_untouched(self):
        rid, p = self.add("bad", collections="not-json")
        self.ocr_map[p] = ("https://a.com", 0.9)
        self.run_with_engine(ocr_rebuild.run_autofill)
        self.assertEqual(self.row(rid)["ocr_text"], "https://a.com")
        self.assertEqual(self.row(rid)["collections"], "not-json")


class TestRebuildLifecycle(_DBBase):
    def _five(self):
        ids = []
        for i in range(5):
            rid, p = self.add("r%d" % i, ocr_text="old %d" % i)
            self.ocr_map[p] = ("new %d" % i, 0.9)
            ids.append(rid)
        return ids

    def test_backup_is_created_and_only_three_are_kept(self):
        self._five()
        made = []
        for _ in range(4):
            self.start_sync()
            made.append(ocr_rebuild.status()["backup"])
            self.assertTrue(ocr_rebuild.cancel()["ok"])
            time.sleep(0.01)
        bdir = config.DATA / "backups"
        left = sorted(p.name for p in bdir.glob("shotbox-pre-ocr-rebuild-*.db"))
        self.assertEqual(len(left), 3)
        self.assertNotIn(made[0], left, "最旧的一份被清掉")
        self.assertIn(made[-1], left)
        self.assertFalse(list(bdir.glob("*.partial")))
        with closing(sqlite3.connect(bdir / made[-1])) as c:
            self.assertEqual(c.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM screenshots").fetchone()[0], 5)

    def test_backup_failure_means_no_start(self):
        self._five()
        with patch.object(ocr_rebuild, "backup_db", side_effect=OSError("磁盘满")), \
             patch.object(ocr_rebuild, "_spawn_worker") as spawn:
            res = ocr_rebuild.start()
        self.assertFalse(res["ok"])
        self.assertIn("备份失败", res["error"])
        spawn.assert_not_called()
        self.assertEqual(ocr_rebuild.status()["status"], "idle")

    def test_pause_then_resume_only_processes_the_rest(self):
        self._five()
        self.start_sync()
        seen = []

        def ocr_then_pause(path):
            seen.append(path)
            if len(seen) == 2:
                ocr_rebuild.pause()
            return ("new " + path, 0.9)
        for p in list(self.ocr_map):
            self.ocr_map[p] = ocr_then_pause
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        st = ocr_rebuild.status()
        self.assertEqual(st["status"], "paused")
        self.assertEqual(st["processed"], 2)
        first = list(self.ocr_calls)
        with patch.object(ocr_rebuild, "_spawn_worker"):
            self.assertTrue(ocr_rebuild.resume()["ok"])
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        st = ocr_rebuild.status()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["processed"], 5)
        self.assertEqual(st["updated"], 5)
        rest = self.ocr_calls[len(first):]
        self.assertEqual(len(rest), 3)
        self.assertFalse(set(rest) & set(first), "续跑不重复处理已完成的")

    def test_restart_mid_run_resumes_from_checkpoint(self):
        """模拟进程在第 3 张识别中途退出：已完成的 2 张不重跑，处理中的那张重试。"""
        ids = self._five()
        self.start_sync()
        order = sorted(ids, reverse=True)
        self.sql("UPDATE ocr_rebuild_items SET status='updated', attempts=1 WHERE shot_id IN (?,?)",
                 order[:2])
        self.sql("UPDATE ocr_rebuild_items SET status='inflight', attempts=1 WHERE shot_id=?",
                 (order[2],))
        spawned = []
        with patch.object(ocr_rebuild, "_spawn_worker", side_effect=lambda: spawned.append(1)):
            self.assertTrue(ocr_rebuild.resume_interrupted())
        self.assertEqual(spawned, [1])
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(len(self.ocr_calls), 3)
        self.assertEqual(ocr_rebuild.status()["status"], "done")

    def test_paused_run_stays_paused_after_restart(self):
        self._five()
        self.start_sync()
        ocr_rebuild.pause()
        with patch.object(ocr_rebuild, "_spawn_worker") as spawn:
            self.assertFalse(ocr_rebuild.resume_interrupted())
        spawn.assert_not_called()

    def test_crashed_twice_on_same_item_is_marked_failed(self):
        ids = self._five()
        self.start_sync()
        self.sql("UPDATE ocr_rebuild_items SET status='inflight', attempts=2 WHERE shot_id=?",
                 (ids[0],))
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(self.items()[ids[0]][0], "failed")
        self.assertNotIn(self.row(ids[0])["path"], self.ocr_calls)
        self.assertEqual(ocr_rebuild.status()["failed"], 1)

    def test_cancel_stops_and_keeps_rest_untouched(self):
        ids = self._five()
        self.start_sync()

        def ocr_then_cancel(path):
            ocr_rebuild.cancel()
            return ("new " + path, 0.9)
        for p in list(self.ocr_map):
            self.ocr_map[p] = ocr_then_cancel
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        st = ocr_rebuild.status()
        self.assertEqual(st["status"], "cancelled")
        self.assertEqual(st["processed"], 1)
        self.assertEqual(sum(1 for i in ids if self.row(i)["ocr_text"].startswith("old")), 4)
        # 已取消：再跑循环也不会继续
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        self.assertEqual(len(self.ocr_calls), 1)

    def test_failed_items_are_retried_exactly_once(self):
        ids = self._five()
        flaky_p = self.row(ids[1])["path"]
        dead_p = self.row(ids[2])["path"]
        calls = {"flaky": 0}

        def flaky(path):
            calls["flaky"] += 1
            if calls["flaky"] == 1:
                raise RuntimeError("偶发失败")
            return ("恢复了", 0.8)
        self.ocr_map[flaky_p] = flaky
        self.ocr_map[dead_p] = RuntimeError("图坏了")
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        st = ocr_rebuild.status()
        self.assertEqual(st["status"], "done")
        self.assertEqual(self.row(ids[1])["ocr_text"], "恢复了")
        self.assertEqual(self.items()[ids[2]], ("failed", 2))
        self.assertEqual(self.ocr_calls.count(dead_p), 2)
        self.assertEqual(st["failed"], 1)
        self.assertEqual(self.row(ids[2])["ocr_text"], "old 2", "失败项保持原文字")

    def test_missing_originals_are_skipped_and_counted(self):
        self._five()
        gone, _ = self.add("gone", ocr_text="留着", make_file=False)
        self.start_sync()
        self.run_with_engine(lambda: ocr_rebuild._rebuild_loop(object()))
        st = ocr_rebuild.status()
        self.assertEqual(st["missing"], 1)
        self.assertEqual(st["total"], 6)
        self.assertEqual(self.row(gone)["ocr_text"], "留着")

    def test_real_worker_thread_runs_to_done(self):
        self._five()
        ps = self.patched_engine()
        for p in ps:
            p.start()
        try:
            self.assertTrue(ocr_rebuild.start()["ok"])
            deadline = time.monotonic() + 10
            while ocr_rebuild.status()["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.02)
            self._wait_worker_idle()
        finally:
            for p in reversed(ps):
                p.stop()
        st = ocr_rebuild.status()
        self.assertEqual((st["status"], st["updated"]), ("done", 5))
        self.assertIsNone(ocr_rebuild._worker_token)

    def test_second_start_while_active_is_refused(self):
        self._five()
        self.start_sync()
        with patch.object(ocr_rebuild, "backup_db") as bk:
            res = ocr_rebuild.start()
        self.assertFalse(res["ok"])
        bk.assert_not_called()


class TestRoutesAndOriginGuard(_DBBase):
    def setUp(self):
        super().setUp()
        self.client = app.test_client()
        self.h = {"Host": "127.0.0.1:%d" % config.WEB_PORT}

    def test_cross_site_post_is_rejected_before_anything_happens(self):
        for action in ("start", "pause", "resume", "cancel"):
            with patch.object(ocr_rebuild, "backup_db") as bk:
                r = self.client.post("/api/ocr-rebuild/" + action, json={},
                                     headers=dict(self.h, **{"Sec-Fetch-Site": "cross-site"}))
                self.assertEqual(r.status_code, 403, action)
                bk.assert_not_called()
            r = self.client.post("/api/ocr-rebuild/" + action, json={},
                                 headers=dict(self.h, Origin="http://evil.com"))
            self.assertEqual(r.status_code, 403, action)
        self.assertFalse((config.DATA / "backups").exists())

    def test_hostile_host_is_rejected(self):
        r = self.client.get("/api/ocr-rebuild/status", headers={"Host": "evil.com"})
        self.assertEqual(r.status_code, 403)

    def test_status_and_state_endpoints(self):
        self.add("a", ocr_text="x")
        r = self.client.get("/api/ocr-rebuild/status", headers=self.h)
        self.assertEqual(r.get_json(), {"status": "idle"})
        r = self.client.get("/api/ocr-rebuild/start", headers=self.h)
        self.assertEqual(r.status_code, 405, "写端点只收 POST")
        r = self.client.post("/api/ocr-rebuild/pause", json={}, headers=self.h)
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/api/ocr-rebuild/bogus", json={}, headers=self.h)
        self.assertEqual(r.status_code, 404)
        with patch.object(ocr_rebuild, "_spawn_worker"):
            r = self.client.post("/api/ocr-rebuild/start", json={},
                                 headers=dict(self.h, Origin="http://127.0.0.1:%d" % config.WEB_PORT))
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual((body["ok"], body["status"], body["total"]), (True, "running", 1))
        self.assertTrue(body["backup"].startswith("shotbox-pre-ocr-rebuild-"))
        r = self.client.post("/api/ocr-rebuild/cancel", json={}, headers=self.h)
        self.assertEqual(r.get_json()["status"], "cancelled")


class TestInferenceGate(unittest.TestCase):
    """推理闸：所有 OCR 调用串行；前台（入库）排队时后台让路。"""

    def test_foreground_waiter_beats_background_waiter(self):
        order = []
        a_in, a_release = threading.Event(), threading.Event()

        def fg_a():
            with ocr._infer_slot():
                a_in.set()
                a_release.wait(5)
                order.append("a")

        def bg_b():
            with ocr._infer_slot(background=True):
                order.append("b")

        def fg_c():
            with ocr._infer_slot():
                order.append("c")
        ta = threading.Thread(target=fg_a)
        ta.start()
        a_in.wait(5)
        tb = threading.Thread(target=bg_b)
        tb.start()
        time.sleep(0.05)
        tc = threading.Thread(target=fg_c)
        tc.start()
        time.sleep(0.05)
        a_release.set()
        for t in (ta, tb, tc):
            t.join(5)
        self.assertEqual(order, ["a", "c", "b"])

    def test_both_entry_points_run_inside_the_gate(self):
        inside = []

        class FakeEngine:
            def __call__(self, path):
                inside.append(ocr._infer_busy)
                return [([[0, 0], [10, 0], [10, 10], [0, 10]], "字", 0.9)], None
        with patch.object(ocr, "_get_engine", return_value=FakeEngine()), \
             patch.object(ocr.telemetry, "track"):
            self.assertEqual(ocr.ocr_image("x.png")[0], "字")
            self.assertEqual(ocr.ocr_image_background("x.png")[0], "字")
        self.assertEqual(inside, [True, True])
        self.assertFalse(ocr._infer_busy)

    def test_background_raises_instead_of_swallowing(self):
        class Boom:
            def __call__(self, path):
                raise ValueError("bad image")
        with patch.object(ocr, "_get_engine", return_value=Boom()):
            with self.assertRaises(ValueError):
                ocr.ocr_image_background("x.png")
        with patch.object(ocr, "_get_engine", return_value=None):
            with self.assertRaises(RuntimeError):
                ocr.ocr_image_background("x.png")

    def test_background_sends_no_telemetry(self):
        class Eng:
            def __call__(self, path):
                return [([[0, 0], [10, 0], [10, 10], [0, 10]], "字", 0.9)], None
        with patch.object(ocr, "_get_engine", return_value=Eng()), \
             patch.object(ocr.telemetry, "track") as t1, \
             patch.object(ocr.telemetry, "track_flow") as t2:
            ocr.ocr_image_background("x.png")
        t1.assert_not_called()
        t2.assert_not_called()


class TestStripFallback(unittest.TestCase):
    """细长条（宽高比 > 8）兜底：现行方式为空时才临时关掉「跳过检测」捷径重跑，已有结果零影响。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-strip-")

    def tearDown(self):
        self.tmp.cleanup()

    def img(self, w, h, name="x.png"):
        from PIL import Image
        p = os.path.join(self.tmp.name, name)
        Image.new("RGB", (w, h), "white").save(p)
        return p

    class Eng:
        """默认配置下（ratio=8）返回 first，ratio=-1 时返回 det；记录每次调用时的 ratio。"""
        def __init__(self, first, det):
            self.width_height_ratio, self.min_height = 8, 30
            self.first, self.det, self.calls = first, det, []

        def __call__(self, path):
            self.calls.append(self.width_height_ratio)
            txt = self.det if self.width_height_ratio == -1 else self.first
            return ([([[0, 0], [10, 0], [10, 10], [0, 10]], txt, 0.9)] if txt else None), None

    def test_empty_strip_is_retried_with_detection_and_ratio_restored(self):
        eng = self.Eng("", "检测出来的字")
        with patch.object(ocr, "_get_engine", return_value=eng):
            self.assertEqual(ocr.ocr_image_background(self.img(1700, 170))[0], "检测出来的字")
        self.assertEqual(eng.calls, [8, -1])
        self.assertEqual(eng.width_height_ratio, 8, "临时改的属性必须还原")

    def test_foreground_path_uses_the_same_fallback(self):
        eng = self.Eng("", "检测出来的字")
        with patch.object(ocr, "_get_engine", return_value=eng), patch.object(ocr.telemetry, "track"):
            self.assertEqual(ocr.ocr_image(self.img(1700, 170))[0], "检测出来的字")
        self.assertEqual(eng.calls, [8, -1])

    def test_existing_text_is_never_replaced(self):
        eng = self.Eng("现行方式的结果", "检测的结果")
        with patch.object(ocr, "_get_engine", return_value=eng):
            self.assertEqual(ocr.ocr_image_background(self.img(1700, 170))[0], "现行方式的结果")
        self.assertEqual(eng.calls, [8])

    def test_non_strip_or_too_short_is_not_retried(self):
        for w, h in ((800, 600), (1700, 30)):   # 普通比例；矮到检测也会被跳过
            eng = self.Eng("", "不该用到")
            with patch.object(ocr, "_get_engine", return_value=eng):
                self.assertEqual(ocr.ocr_image_background(self.img(w, h, "%dx%d.png" % (w, h)))[0], "")
            self.assertEqual(eng.calls, [8], (w, h))

    def test_real_engine_reads_a_strip_the_old_path_misses(self):
        """真引擎：1700×170 的表头条，现行「跳过检测」方式识别为空，兜底后能认出。"""
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGB", (1700, 170), "white")
        d = ImageDraw.Draw(img)
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 30)
        for x, t in ((20, "api.example.com"), (500, "203.0.113.10"), (1300, "Auto")):
            d.text((x, 67), t, fill="black", font=font)
        p = os.path.join(self.tmp.name, "strip.png")
        img.save(p)
        eng = ocr._get_engine()
        self.assertIsNotNone(eng)
        with ocr._infer_slot():
            old = ocr._to_text(eng(p)[0])[0]
        text, _ = ocr.ocr_image_background(p)
        self.assertEqual(old, "", "前提：现行方式对这张细长条识别为空")
        self.assertIn("203.0.113.10", text)
        self.assertEqual(eng.width_height_ratio, 8)


class TestRealEngineAutofill(_DBBase):
    """端到端：真引擎识别合成图，经补识别落库（证明整条链真的活着，而不只是打桩）。"""

    def test_real_engine_fills_empty_record(self):
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGB", (900, 220), "white")
        d = ImageDraw.Draw(img)
        d.text((40, 30), "Shotbox Rebuild Probe", fill="black",
               font=ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 44))
        d.text((40, 120), "补识别验证 2026", fill="black",
               font=ImageFont.truetype("/System/Library/Fonts/STHeiti Light.ttc", 44))
        rid, p = self.add("real")
        img.save(p)
        with patch("shotbox.ocr.telemetry.track"):
            summary = ocr_rebuild.run_autofill()
        self.assertEqual(summary["filled"], 1, summary)
        row = self.row(rid)
        self.assertIn("Shotbox", row["ocr_text"])
        self.assertGreater(row["ocr_conf"], 0.5)
        self.assertNotEqual(row["title"], "微信 · 无文字图像")
        att = self.attempt(rid)
        self.assertEqual((att["result"], att["engine_gen"]), ("text", ocr._engine_gen))


if __name__ == "__main__":
    unittest.main(verbosity=2)
