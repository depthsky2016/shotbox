# -*- coding: utf-8 -*-
"""P1 修复 D1：db.py 连接生命周期安全性。

覆盖两件事：
① 异常路径 —— SQL 执行中途抛异常时，异常必须原样向上传播，且连接必须被关闭
   （不泄漏连接 / WAL 锁）；写路径异常时不得提交（commit 未被调用）。
   用 unittest.mock.patch 把 sqlite3.connect 换成一个记录 close()/commit() 调用次数、
   且可对指定 SQL 片段抛异常的假连接对象来断言，不依赖真实数据库。
② 正常路径 —— insert / search / delete 等行为与重构前完全一致（真实临时 SQLite）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db


def _record(path_name, title, grade="normal"):
    ts = datetime.now(timezone.utc).isoformat()
    return {
        "content_hash": f"hash-{path_name}", "captured_at": ts, "ingested_at": ts,
        "path": f"/tmp/{path_name}.png", "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png", "width": 120, "height": 80,
        "ocr_text": "connection safety searchable text", "ocr_conf": 0.9,
        "app_bundle": "com.example.Test", "app_name": "Test App",
        "window_title": "", "url": "", "title": title, "tags": "",
        "category": "技术", "engine": "test", "value_grade": grade,
        "junk_signals": "[]", "junk_score": 0, "state": "saved",
        "capture_route": "file", "collections": "[]",
        "context_source": "test", "url_host": "", "dominant_color": "blue",
    }


class _FakeCursor:
    def __init__(self, rows=None, lastrowid=1, rowcount=1):
        self._rows = rows or []
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _RecordingConnection:
    """记录 close()/commit() 调用次数的假连接；可配置指定 SQL 片段命中即抛异常。"""

    def __init__(self, fail_sql_substring=None):
        self.closed = False
        self.commit_calls = 0
        self.row_factory = None
        self._fail = fail_sql_substring

    def execute(self, sql, params=()):
        if self._fail and self._fail in sql:
            raise sqlite3.OperationalError("simulated failure: " + self._fail)
        return _FakeCursor()

    def executemany(self, sql, rows):
        if self._fail and self._fail in sql:
            raise sqlite3.OperationalError("simulated failure: " + self._fail)
        return _FakeCursor()

    def executescript(self, script):
        return _FakeCursor()

    def commit(self):
        self.commit_calls += 1

    def close(self):
        self.closed = True


class TestDbConnectionSafetyExceptionPath(unittest.TestCase):
    """① 异常路径：不依赖真实数据库，全用假连接断言 close()/commit() 行为。"""

    def _patched_connect(self, fail_sql_substring):
        holder = {}

        def factory(*args, **kwargs):
            c = _RecordingConnection(fail_sql_substring)
            holder["conn"] = c
            return c

        return patch("shotbox.db.sqlite3.connect", side_effect=factory), holder

    def test_read_query_exception_propagates_and_closes_connection(self):
        patcher, holder = self._patched_connect("FROM screenshots WHERE id=")
        with patcher:
            with self.assertRaises(sqlite3.OperationalError):
                db.get(1)
        self.assertTrue(holder["conn"].closed, "读路径异常后连接必须已关闭")

    def test_write_query_exception_propagates_closes_and_does_not_commit(self):
        patcher, holder = self._patched_connect("UPDATE screenshots SET state=")
        with patcher:
            with self.assertRaises(sqlite3.OperationalError):
                db.set_state(1, "recycled")
        self.assertTrue(holder["conn"].closed, "写路径异常后连接必须已关闭")
        self.assertEqual(holder["conn"].commit_calls, 0, "异常路径绝不能提交")

    def test_bulk_action_exception_propagates_and_closes_connection(self):
        # pin_ids / recycle_ids / restore_ids / set_grade_ids 都走 _bulk，覆盖一条即覆盖全部。
        patcher, holder = self._patched_connect("UPDATE screenshots SET pinned=1")
        with patcher:
            with self.assertRaises(sqlite3.OperationalError):
                db.pin_ids([1, 2])
        self.assertTrue(holder["conn"].closed)
        self.assertEqual(holder["conn"].commit_calls, 0)

    def test_insert_exception_propagates_and_closes_connection(self):
        patcher, holder = self._patched_connect("INSERT OR IGNORE INTO screenshots")
        with patcher:
            with self.assertRaises(sqlite3.OperationalError):
                db.insert(_record("x", "x"))
        self.assertTrue(holder["conn"].closed)
        self.assertEqual(holder["conn"].commit_calls, 0)

    def test_delete_ids_exception_propagates_and_closes_connection(self):
        patcher, holder = self._patched_connect("DELETE FROM entities WHERE shot_id IN")
        with patcher:
            with self.assertRaises(sqlite3.OperationalError):
                db.delete_ids([1])
        self.assertTrue(holder["conn"].closed)


class TestDbConnectionSafetyNormalPath(unittest.TestCase):
    """② 正常路径：真实临时 SQLite，insert/search/delete 行为与重构前一致。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-connsafety-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def test_normal_insert_search_delete_roundtrip_unaffected(self):
        rid = db.insert(_record("norm", "conn-safety-token"))
        self.assertGreater(rid, 0)
        rows = db.search("conn-safety-token")
        self.assertEqual([r["id"] for r in rows], [rid])
        self.assertEqual(db.delete_ids([rid]), 1)
        self.assertEqual(db.search("conn-safety-token"), [])

    def test_normal_insert_duplicate_path_ignored_returns_zero(self):
        rec = _record("dup", "dup-token")
        rid1 = db.insert(rec)
        rid2 = db.insert(rec)  # 同 path UNIQUE 冲突 -> rowcount 0 -> 按约定返回 0
        self.assertGreater(rid1, 0)
        self.assertEqual(rid2, 0)

    def test_normal_bulk_pin_and_restore_roundtrip(self):
        rid = db.insert(_record("bulk", "bulk-token", grade="trash"))
        self.assertEqual(db.pin_ids([rid]), 1)
        row = db.get(rid)
        self.assertEqual(row["pinned"], 1)
        self.assertEqual(row["value_grade"], "normal")


class TestDeleteRemovesOwnedOriginals(unittest.TestCase):
    """硬删除（彻底删 / 清空回收站 / 回收站过期 purge）连带删掉 Shotbox 自己存在 DATA 下的原图
    （shots/、clipboard/）；用户目录里的原图、经符号链接指出 DATA 的文件绝不碰（2026-10-04 复核 MEDIUM-2）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-delete-files-")
        t = Path(self.tmp.name)
        self.old = (config.DB_PATH, config.DATA)
        config.DB_PATH = t / "shotbox-test.db"
        config.DATA = t / "data"
        (config.DATA / "shots").mkdir(parents=True)
        self.user_dir = t / "Desktop"
        self.user_dir.mkdir()
        db.init()

    def tearDown(self):
        config.DB_PATH, config.DATA = self.old
        self.tmp.cleanup()

    def _add(self, path, name, state="saved", recycled_at=None):
        rec = _record(name, name)
        rec["path"] = str(path)
        rec["thumb_path"] = str(config.DATA / ("thumb-%s.jpg" % name))
        Path(rec["thumb_path"]).write_bytes(b"t")
        rid = db.insert(rec)
        if state == "recycled":
            with db._connect() as c:
                c.execute("UPDATE screenshots SET state='recycled', recycled_at=? WHERE id=?",
                          (recycled_at, rid))
                c.commit()
        return rid

    def test_purge_deletes_data_originals_only(self):
        own = config.DATA / "shots" / "shot_1.png"
        own.write_bytes(b"png")
        user = self.user_dir / "截屏 1.png"
        user.write_bytes(b"png")
        old = "2020-01-01T00:00:00+00:00"
        a = self._add(own, "own", "recycled", old)
        b = self._add(user, "user", "recycled", old)
        self.assertEqual(db.purge_recycled(10), 2)
        self.assertFalse(own.exists(), "DATA 下的快门原图应随记录删掉")
        self.assertTrue(user.exists(), "用户目录的原图绝不碰")
        self.assertIsNone(db.get(a))
        self.assertIsNone(db.get(b))

    def test_symlink_out_of_data_is_not_followed(self):
        target = self.user_dir / "real.png"
        target.write_bytes(b"png")
        link = config.DATA / "shots" / "link.png"
        os.symlink(target, link)
        rid = self._add(link, "link")
        db.delete_ids([rid])
        self.assertTrue(target.exists(), "符号链接指出 DATA 的文件绝不删")

    def test_file_still_referenced_by_another_row_is_kept(self):
        b_png = config.DATA / "shots" / "b.png"
        b_png.write_bytes(b"png")
        a_png = config.DATA / "shots" / "a.png"
        a_png.write_bytes(b"png")
        a = self._add(a_png, "a")
        b = self._add(b_png, "b")
        with db._connect() as c:            # 另一条在库记录把 b 的原图当缩略图引用着
            c.execute("UPDATE screenshots SET thumb_path=? WHERE id=?", (str(b_png), a))
            c.commit()
        db.delete_ids([b])
        self.assertTrue(b_png.exists(), "还被别的在库记录引用的文件不能删")
        db.delete_ids([a])
        self.assertFalse(a_png.exists())

    def test_data_root_itself_is_never_a_target(self):
        self.assertIsNone(db._owned_data_file(str(config.DATA)))
        self.assertIsNone(db._owned_data_file(str(config.DATA) + "/../Desktop/x.png"))
        self.assertIsNone(db._owned_data_file(""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
