# -*- coding: utf-8 -*-
"""0.9.4 WS-A：主列表分页固化测试。

覆盖：真实总数（count）与静默截断（旧行为，已修）区分；offset/limit 分页翻完整个库
无重复无遗漏；sort=new/old 排序；带 q 过滤时分页仍然覆盖全部匹配项；offset 越界返回
空且 has_more=false；limit/offset 非法或越界值被夹到合法范围。

用临时 SQLite（>=700 条记录，含 normal/low 两档）+ Flask test_client 直接打
/api/items，不碰真实库。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db
from shotbox.web import app

TOTAL_NORMAL = 650
TOTAL_LOW = 60
MARKER = "PAGINATION-Q-MARKER"
MARKER_EVERY = 15  # 每隔 15 条给一条打上 q 过滤用的标记（650/15 ≈ 43 条，够覆盖多页）


def _record(path_name, **overrides):
    ts = datetime.now(timezone.utc).isoformat()
    rec = {
        "content_hash": f"hash-{path_name}", "captured_at": ts, "ingested_at": ts,
        "path": f"/tmp/{path_name}.png", "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png", "width": 100, "height": 100,
        "ocr_text": "generic ocr text", "ocr_conf": 0.9,
        "app_bundle": "com.example.Paging", "app_name": "Paging App",
        "window_title": "", "url": "", "title": f"item {path_name}", "tags": "[]",
        "category": "generic-category", "engine": "test", "value_grade": "normal",
        "junk_signals": "[]", "junk_score": 0, "state": "saved",
        "capture_route": "file", "collections": "[]",
        "context_source": "test", "url_host": "", "dominant_color": "gray",
    }
    rec.update(overrides)
    return rec


class TestItemsPagination(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-items-paging-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.client = app.test_client()

        self.normal_ids = []
        self.marked_ids = []
        for i in range(TOTAL_NORMAL):
            overrides = {}
            if i % MARKER_EVERY == 0:
                overrides["ocr_text"] = f"{MARKER} body text {i}"
            rid = db.insert(_record(f"normal-{i}", **overrides))
            self.assertGreater(rid, 0)
            self.normal_ids.append(rid)
            if i % MARKER_EVERY == 0:
                self.marked_ids.append(rid)

        self.low_ids = []
        for i in range(TOTAL_LOW):
            rid = db.insert(_record(f"low-{i}", value_grade="low"))
            self.assertGreater(rid, 0)
            self.low_ids.append(rid)

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def _get(self, **params):
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        resp = self.client.get("/api/items" + (f"?{qs}" if qs else ""))
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def _paginate_all(self, **params):
        """走完整个分页，返回拼接后的全部 item id 列表（按请求顺序，不去重，供调用方自行断言）。"""
        offset = 0
        collected = []
        total = None
        guard = 0
        while True:
            guard += 1
            self.assertLess(guard, 200, "分页循环次数异常，has_more 大概率没有正确归零")
            payload = self._get(offset=offset, **params)
            if total is None:
                total = payload["count"]
            else:
                self.assertEqual(payload["count"], total, "翻页途中总数不应变化")
            collected.extend(it["id"] for it in payload["items"])
            if not payload["has_more"]:
                self.assertEqual(payload["offset"] + len(payload["items"]), offset + len(payload["items"]))
                break
            offset += len(payload["items"])
        return collected, total

    # —— 真实总数 vs 旧的静默截断 ——
    def test_count_is_real_total_not_page_size(self):
        payload = self._get()
        self.assertEqual(payload["count"], TOTAL_NORMAL)  # 默认不含 low
        self.assertEqual(payload["offset"], 0)
        self.assertEqual(payload["limit"], 200)  # 前端默认页大小
        self.assertEqual(len(payload["items"]), 200)
        self.assertTrue(payload["has_more"])

    def test_low_flag_includes_low_grade_in_count(self):
        payload = self._get(low=1)
        self.assertEqual(payload["count"], TOTAL_NORMAL + TOTAL_LOW)

    # —— 分页拼接：无重复无遗漏 ——
    def test_pages_cover_all_ids_without_duplicates_or_gaps(self):
        collected, total = self._paginate_all(limit=137)  # 刻意用一个跟 200/500 都不对齐的页大小
        self.assertEqual(total, TOTAL_NORMAL)
        self.assertEqual(len(collected), TOTAL_NORMAL)
        self.assertEqual(len(set(collected)), TOTAL_NORMAL, "分页途中出现了重复 id")
        self.assertEqual(set(collected), set(self.normal_ids), "分页拼接后的 id 集合与真实全量不一致")

    # —— 排序 ——
    def test_sort_new_returns_descending_ids(self):
        payload = self._get(sort="new", limit=500)
        ids = [it["id"] for it in payload["items"]]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(ids[0], max(self.normal_ids))

    def test_sort_old_returns_ascending_ids(self):
        payload = self._get(sort="old", limit=500)
        ids = [it["id"] for it in payload["items"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(ids[0], min(self.normal_ids))

    # —— 带查询词的分页仍然覆盖全部匹配项 ——
    def test_query_filter_paginates_correctly(self):
        collected, total = self._paginate_all(q=MARKER, limit=7)
        self.assertEqual(total, len(self.marked_ids))
        self.assertEqual(len(collected), len(self.marked_ids))
        self.assertEqual(set(collected), set(self.marked_ids))

    # —— offset 越界 ——
    def test_offset_beyond_total_returns_empty_and_no_more(self):
        payload = self._get(offset=TOTAL_NORMAL + 500)
        self.assertEqual(payload["items"], [])
        self.assertFalse(payload["has_more"])
        self.assertEqual(payload["count"], TOTAL_NORMAL)

    # —— limit / offset 夹取 ——
    def test_limit_over_max_is_clamped_to_500(self):
        payload = self._get(limit=99999)
        self.assertEqual(payload["limit"], 500)
        self.assertLessEqual(len(payload["items"]), 500)

    def test_limit_non_numeric_falls_back_to_default(self):
        payload = self._get(limit="not-a-number")
        self.assertEqual(payload["limit"], 200)

    def test_limit_zero_or_negative_is_clamped_to_one(self):
        payload = self._get(limit=0)
        self.assertEqual(payload["limit"], 1)
        self.assertEqual(len(payload["items"]), 1)
        payload2 = self._get(limit=-5)
        self.assertEqual(payload2["limit"], 1)

    def test_offset_negative_is_clamped_to_zero(self):
        payload = self._get(offset=-10)
        self.assertEqual(payload["offset"], 0)

    def test_offset_non_numeric_falls_back_to_zero(self):
        payload = self._get(offset="nope")
        self.assertEqual(payload["offset"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
