# -*- coding: utf-8 -*-
"""P1 修复 D5：敏感实体打码——entities.extract() 抽取的 card/iban/id_doc 在
GET /api/item/<id> 返回体的「实体列表」与「OCR 全文」两处都必须只留末 4 位可见，
全量值绝不出浏览器（web.py 的 _mask_value / _entities / _mask_ocr）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config, db, entities
from shotbox.web import app, _mask_value

# 三个样例均经真实校验算法验证通过（Luhn / mod-97 / GB11643），不是随手编的数字：
VALID_CARD = "4111111111111111"       # Luhn 校验通过（业界通用 Visa 测试号）
VALID_IBAN = "GB82WEST12345698765432"  # mod-97 通过（ISO 7064 常见示例 IBAN）
VALID_ID = "110105199003070017"        # 用 entities._ID_W / _ID_CHK 现算出的合法校验位


def _base_record(path_name, title, ocr_text):
    ts = datetime.now(timezone.utc).isoformat()
    return {
        "content_hash": f"hash-{path_name}", "captured_at": ts, "ingested_at": ts,
        "path": f"/tmp/{path_name}.png", "thumb_path": f"/tmp/{path_name}.jpg",
        "fmt": "png", "width": 100, "height": 100,
        "ocr_text": ocr_text, "ocr_conf": 0.9,
        "app_bundle": "com.example.Test", "app_name": "Test App",
        "window_title": "", "url": "", "title": title, "tags": "",
        "category": "", "engine": "test", "value_grade": "normal",
        "junk_signals": "[]", "junk_score": 0, "state": "saved",
        "capture_route": "file", "collections": "[]",
        "context_source": "test", "url_host": "", "dominant_color": "gray",
    }


class TestEntityMasking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-entmask-")
        self.old_db_path = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / "shotbox-test.db"
        db.init()
        self.client = app.test_client()

        self.text = f"卡号 {VALID_CARD} 身份证 {VALID_ID} IBAN {VALID_IBAN}"
        self.ents = entities.extract(self.text)
        # 前置条件：确保样例文本真的抽出了 card/iban/id_doc 三种敏感实体，否则后面断言没有意义
        etypes = {e["etype"] for e in self.ents}
        assert {"card", "iban", "id_doc"} <= etypes, f"样例文本未能抽出预期实体：{etypes}"

        self.rid = db.insert(_base_record("mask", "entity masking", self.text))
        self.assertGreater(self.rid, 0)
        db.insert_entities(self.rid, self.ents)

    def tearDown(self):
        config.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    def _get_detail(self, rid=None):
        resp = self.client.get(f"/api/item/{rid or self.rid}")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def test_sensitive_entities_are_masked_in_entity_list(self):
        d = self._get_detail()
        by_type = {e["etype"]: e for e in d["entities"]}
        for etype, raw in (("card", VALID_CARD), ("iban", VALID_IBAN), ("id_doc", VALID_ID)):
            with self.subTest(etype=etype):
                entry = by_type[etype]
                self.assertTrue(entry["sensitive"])
                expected = _mask_value(raw)
                self.assertEqual(entry["value"], expected)
                self.assertNotEqual(entry["value"], raw)
                self.assertTrue(entry["value"].endswith(raw[-4:]))
                self.assertNotIn(raw, entry["value"])

    def test_non_sensitive_entity_is_not_masked(self):
        # 混入一个非敏感实体：验证「只有敏感类型才打码」，不是所有实体都被打码。
        text = self.text + " 联系邮箱 test@example.com"
        ents = entities.extract(text)
        self.assertTrue(any(e["etype"] == "email" for e in ents))
        rid = db.insert(_base_record("mask2", "entity masking 2", text))
        db.insert_entities(rid, ents)

        d = self._get_detail(rid)
        by_type = {e["etype"]: e for e in d["entities"]}
        self.assertIn("email", by_type)
        self.assertFalse(by_type["email"]["sensitive"])
        self.assertEqual(by_type["email"]["value"], "test@example.com")

    def test_sensitive_values_are_masked_in_ocr_full_text_too(self):
        d = self._get_detail()
        ocr = d["ocr"]
        for raw in (VALID_CARD, VALID_IBAN, VALID_ID):
            with self.subTest(raw=raw):
                self.assertNotIn(raw, ocr)
        for masked in (_mask_value(VALID_CARD), _mask_value(VALID_IBAN), _mask_value(VALID_ID)):
            with self.subTest(masked=masked):
                self.assertIn(masked, ocr)
        # 非敏感的标签文字（"卡号"/"身份证"/"IBAN"）只是 span 之外的普通文本，应原样保留
        self.assertIn("卡号", ocr)
        self.assertIn("身份证", ocr)
        self.assertIn("IBAN", ocr)

    def test_mask_value_keeps_only_last_four_alnum_chars(self):
        self.assertEqual(_mask_value(VALID_CARD), "●" * 12 + "1111")
        # <=4 位时整体没有「隐藏一部分」的空间，函数选择全打码而非原样暴露（原函数既有约定）
        self.assertEqual(_mask_value("1234"), "●" * 4)
        self.assertEqual(_mask_value(""), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
