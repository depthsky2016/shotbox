# -*- coding: utf-8 -*-
"""截后缩略图卡片（shotbox/quick_access.py）纯逻辑：配置归一化、缩略图等比与长图判定、
堆叠布局（左右 / 多屏 visibleFrame / 上限 4）、导出文件名、待丢弃状态机，以及 app 侧的
接线（on_ingest 分流、丢弃进回收站且只删自家数据目录）。不开窗、不碰真实库。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import config  # noqa: E402
from shotbox import quick_access as qa  # noqa: E402


class TestSettings(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(qa.normalize_settings({}), {"qa_position": "right", "qa_autoclose_sec": 8.0})
        self.assertEqual(qa.normalize_settings(None)["qa_position"], "right")

    def test_left_and_zero(self):
        st = qa.normalize_settings({"qa_position": "LEFT", "qa_autoclose_sec": 0})
        self.assertEqual(st, {"qa_position": "left", "qa_autoclose_sec": 0.0})

    def test_bad_values_fall_back(self):
        for bad in ("abc", -3, float("nan"), None, True, [1]):
            self.assertEqual(qa.normalize_settings({"qa_autoclose_sec": bad})["qa_autoclose_sec"], 8.0,
                             bad)
        self.assertEqual(qa.normalize_settings({"qa_position": "top"})["qa_position"], "right")
        self.assertEqual(qa.normalize_settings({"qa_autoclose_sec": "12"})["qa_autoclose_sec"], 12.0)

    def test_load_config_has_defaults(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(config, "CONFIG_PATH", Path(d) / "config.json"), \
                patch.object(config, "default_screenshot_dir", return_value=d):
            cfg = config.load_config()
        self.assertEqual(cfg["qa_position"], "right")
        self.assertEqual(cfg["qa_autoclose_sec"], 8)


class TestThumbLayout(unittest.TestCase):
    def test_wide_image_fills_width(self):
        lay = qa.thumb_layout(2880, 1800, backing=2)
        x, y, w, h = lay["draw"]
        self.assertFalse(lay["long"])
        self.assertAlmostEqual(w, qa.THUMB_W)
        self.assertAlmostEqual(w / h, 2880 / 1800, places=3)       # 等比
        self.assertAlmostEqual(lay["area_h"], h)                     # 区高随图
        self.assertAlmostEqual(qa.card_height(lay["area_h"]), qa.PAD + h + qa.STATUS_H)

    def test_tall_image_capped_and_centered(self):
        lay = qa.thumb_layout(1000, 1600, backing=2)
        x, y, w, h = lay["draw"]
        self.assertFalse(lay["long"])
        self.assertAlmostEqual(h, qa.THUMB_MAX_H)
        self.assertAlmostEqual(w / h, 1000 / 1600, places=3)
        self.assertAlmostEqual(x, (qa.THUMB_W - w) / 2)              # 左右居中

    def test_small_image_not_upscaled(self):
        lay = qa.thumb_layout(120, 60, backing=2)                    # 60 × 30 pt
        x, y, w, h = lay["draw"]
        self.assertAlmostEqual((w, h), (60.0, 30.0))
        self.assertEqual(lay["area_h"], qa.THUMB_MIN_H)              # 区不低于最小高度
        self.assertAlmostEqual(y, (qa.THUMB_MIN_H - 30) / 2)

    def test_thin_strip_keeps_min_area(self):
        lay = qa.thumb_layout(4000, 100, backing=2)
        self.assertEqual(lay["area_h"], qa.THUMB_MIN_H)
        self.assertAlmostEqual(lay["draw"][2], qa.THUMB_W)

    def test_long_by_aspect(self):
        lay = qa.thumb_layout(1200, 6000, backing=2)
        self.assertTrue(lay["long"])
        self.assertEqual(lay["area_h"], qa.THUMB_MAX_H)
        self.assertEqual(lay["draw"], (0.0, 0.0, qa.THUMB_W, qa.THUMB_MAX_H))
        self.assertGreaterEqual(lay["fit_px"], 2 * qa.THUMB_W * 5)    # 解码宽度够 2 倍密度

    def test_long_by_scroll_screens(self):
        # 高宽比不到 2.5，但滚动截图告诉我们有 1.8 屏 → 当长图
        self.assertTrue(qa.thumb_layout(1600, 3000, screens=1.8)["long"])
        self.assertFalse(qa.thumb_layout(1600, 3000, screens=1.2)["long"])
        self.assertFalse(qa.thumb_layout(1600, 3000)["long"])

    def test_degenerate_sizes_do_not_crash(self):
        for w, h in ((0, 0), (1, 1), (None, 5)):
            lay = qa.thumb_layout(w, h)
            self.assertGreater(lay["area_h"], 0)

    def test_long_label(self):
        self.assertEqual(qa.long_label(None), "长图")
        self.assertEqual(qa.long_label(1.0), "长图")
        self.assertEqual(qa.long_label(3.02), "长图 · 3 屏")
        self.assertEqual(qa.long_label(2.44), "长图 · 2.4 屏")
        self.assertAlmostEqual(qa.estimate_screens(4500, 2, 1125), 2.0)
        self.assertIsNone(qa.estimate_screens(4500, 2, 0))


class TestStackLayout(unittest.TestCase):
    VF = (0.0, 0.0, 1800.0, 1095.0)       # 主屏可见区（去掉菜单栏）

    def test_right_bottom_newest_at_corner(self):
        hs = [186.0, 100.0, 150.0]
        o = qa.stack_origins(self.VF, hs, "right")
        x = 1800 - qa.MARGIN - qa.CARD_W
        self.assertEqual(o[0], (x, qa.MARGIN))                         # 最新贴角落
        self.assertEqual(o[1], (x, qa.MARGIN + 186 + qa.GAP))           # 往上堆
        self.assertEqual(o[2], (x, qa.MARGIN + 186 + qa.GAP + 100 + qa.GAP))

    def test_left(self):
        o = qa.stack_origins(self.VF, [100.0], "left")
        self.assertEqual(o[0], (qa.MARGIN, qa.MARGIN))

    def test_secondary_screen_visible_frame(self):
        # 左侧副屏：x 为负、Dock 在底部抬高 visibleFrame.y
        vf = (-1920.0, 70.0, 1920.0, 1010.0)
        o = qa.stack_origins(vf, [100.0, 100.0], "right")
        self.assertEqual(o[0], (-qa.MARGIN - qa.CARD_W, 70 + qa.MARGIN))
        o = qa.stack_origins(vf, [100.0], "left")
        self.assertEqual(o[0], (-1920 + qa.MARGIN, 70 + qa.MARGIN))

    def test_at_most_four_visible(self):
        self.assertEqual(qa.visible_count(1095, [100.0] * 7), qa.MAX_VISIBLE)
        self.assertEqual(qa.visible_count(1095, [100.0] * 2), 2)
        self.assertEqual(qa.visible_count(1095, []), 0)

    def test_small_screen_fits_fewer(self):
        h = qa.card_height(qa.THUMB_MAX_H)              # 186
        n = qa.visible_count(500, [h] * 4)
        self.assertEqual(n, 2)                           # 16+186+10+186 = 398 ≤ 484；第三张放不下
        self.assertEqual(qa.visible_count(100, [h]), 1)  # 最新一张永远显示


class TestExportNames(unittest.TestCase):
    def test_basename(self):
        t = time.mktime((2026, 10, 4, 20, 15, 32, 0, 0, -1))
        self.assertEqual(qa.export_basename(t), "Shotbox 2026-10-04 20.15.32")

    def test_unique_path(self):
        taken = {"/d/Shotbox x.png", "/d/Shotbox x 2.png"}
        self.assertEqual(qa.unique_path("/d", "Shotbox x", ".png", exists=taken.__contains__),
                         "/d/Shotbox x 3.png")
        self.assertEqual(qa.unique_path("/d", "Shotbox y", ".png", exists=taken.__contains__),
                         "/d/Shotbox y.png")

    def test_epoch_of(self):
        self.assertAlmostEqual(qa.epoch_of({"captured_at": "2026-10-04T20:15:32+08:00"}),
                               1791116132.0)
        with tempfile.NamedTemporaryFile() as f:
            os.utime(f.name, (1700000000, 1700000000))
            self.assertEqual(qa.epoch_of({}, f.name), 1700000000)


class TestCardModel(unittest.TestCase):
    def test_discard_before_ingest_is_deferred(self):
        m = qa.CardModel("/tmp/a.png")
        self.assertEqual(m.request_discard(), "deferred")
        self.assertEqual(m.request_discard(), "noop")             # 连点不重复
        self.assertEqual(m.apply_ingest({"id": 7, "ocr_text": "hi"}), "discard")
        self.assertEqual(m.rid, 7)
        self.assertEqual(m.as_rec()["id"], 7)                      # 此时按 id 丢弃
        self.assertIsNone(m.apply_ingest({"id": 7}))               # 只丢一次

    def test_discard_after_ingest_is_immediate(self):
        m = qa.CardModel("/tmp/a.png", rec={"id": 3, "ocr_text": ""})
        self.assertEqual(m.request_discard(), "now")
        self.assertEqual(m.request_discard(), "noop")

    def test_ingest_none_then_discard_now(self):
        m = qa.CardModel("/tmp/a.png")
        self.assertEqual(m.request_discard(), "deferred")
        self.assertEqual(m.apply_ingest(None), "discard")          # 没入库：带着 path、无 id
        self.assertIsNone(m.as_rec()["id"])

    def test_text_state(self):
        m = qa.CardModel("/tmp/a.png")
        self.assertEqual(m.text_state(), ("pending", 0))
        m.apply_ingest({"id": 1, "ocr_text": "你好 world\n 1"})
        self.assertEqual(m.text_state(), ("ready", 8))
        m2 = qa.CardModel("/tmp/b.png", rec={"id": 2, "ocr_text": "  \n"})
        self.assertEqual(m2.text_state(), ("empty", 0))
        m3 = qa.CardModel("/tmp/c.png")
        m3.apply_ingest(None)
        self.assertEqual(m3.text_state(), ("ondemand", 0))

    def test_origin_rect_travels_with_rec(self):
        m = qa.CardModel("/tmp/a.png", origin_rect=(10, 20, 300, 200))
        self.assertEqual(m.as_rec()["origin_rect"], (10, 20, 300, 200))


class TestIngestRouting(unittest.TestCase):
    """capture_ingested / present 的主线程处理：按 path 更新、待丢弃按 id 执行、不双弹。"""

    def setUp(self):
        qa._MODELS.clear()
        self.calls = []
        self.old_cb = dict(qa.CALLBACKS)
        qa.CALLBACKS.clear()
        qa.CALLBACKS["discard"] = lambda rec: self.calls.append(("discard", rec["id"], rec["path"]))

    def tearDown(self):
        qa._MODELS.clear()
        qa.CALLBACKS.clear()
        qa.CALLBACKS.update(self.old_cb)

    def test_deferred_discard_runs_on_ingest(self):
        m = qa.CardModel("/tmp/shot.png")
        qa._register(m)
        with patch.object(qa, "show"):
            qa._discard(m)
        self.assertEqual(self.calls, [])                       # 入库前：不删、不抢
        qa._ingested_main("/tmp/shot.png", {"id": 42, "ocr_text": ""})
        self.assertEqual(self.calls, [("discard", 42, "/tmp/shot.png")])
        self.assertIsNone(qa._lookup("/tmp/shot.png"))          # 收尾后从登记表移除

    def test_present_with_existing_card_only_updates(self):
        m = qa.CardModel("/tmp/shot2.png")
        m.card = MagicMock()
        qa._register(m)
        with patch.object(qa.mainthread, "on_main", side_effect=lambda fn: fn()), \
                patch.object(qa, "_spawn_present") as spawn:
            qa.present({"path": "/tmp/shot2.png", "id": 5, "ocr_text": "abc"})
        spawn.assert_not_called()                               # 不另弹
        self.assertEqual(m.rid, 5)
        m.card.refresh.assert_called_once()

    def test_present_new_passive_card(self):
        with patch.object(qa, "_spawn_present") as spawn:
            qa.present({"path": "/tmp/passive.png", "id": 9, "ocr_text": "x",
                        "captured_at": "2026-10-04T20:15:32+08:00"})
        spawn.assert_called_once()
        model = spawn.call_args.args[0]
        self.assertEqual((model.ingest, model.rid), ("done", 9))
        self.assertAlmostEqual(model.epoch, 1791116132.0)

    def test_unknown_path_ingest_is_noop(self):
        qa._ingested_main("/tmp/never-seen.png", {"id": 1})
        self.assertEqual(self.calls, [])


class TestAppWiring(unittest.TestCase):
    """app.py：on_ingest 分流（自有截图只更新卡片、被动路照旧规则），丢弃进回收站且只删自家文件。"""

    @classmethod
    def setUpClass(cls):
        from shotbox import app
        cls.app = app

    def _fake(self):
        f = MagicMock()
        return f

    def test_on_ingest_routes(self):
        a = self.app
        with patch.object(a.overlay, "present") as present, \
                patch.object(a.overlay, "capture_ingested") as ingested:
            a.Shotbox.on_ingest(self._fake(), {"path": "/p1", "capture_route": "shutter"})
            a.Shotbox.on_ingest(self._fake(), {"path": "/p2", "capture_route": "scroll"})
            a.Shotbox.on_ingest(self._fake(), {"path": "/p3", "capture_route": "file",
                                                "value_grade": "low"})
            a.Shotbox.on_ingest(self._fake(), {"path": "/p4", "capture_route": "clipboard",
                                                "value_grade": "normal"})
        self.assertEqual([c.args[0] for c in ingested.call_args_list], ["/p1", "/p2", "/p3"])
        self.assertEqual([c.args[0]["path"] for c in present.call_args_list], ["/p4"])

    def test_discard_with_id_goes_to_recycle_bin(self):
        a = self.app
        with patch.object(a.db, "recycle_ids") as rec_ids, \
                patch.object(a.db, "set_state_ids") as set_state:
            a.Shotbox._cb_discard(self._fake(), {"id": 11, "path": "/x.png"})
        rec_ids.assert_called_once_with([11])
        set_state.assert_not_called()

    def test_discard_without_id_only_deletes_inside_data_dir(self):
        a = self.app
        with tempfile.TemporaryDirectory() as data, tempfile.TemporaryDirectory() as user:
            inside = os.path.join(data, "shots", "s.png")
            os.makedirs(os.path.dirname(inside))
            outside = os.path.join(user, "mine.png")
            for p in (inside, outside):
                Path(p).write_bytes(b"x")
            with patch.object(a.config, "DATA", Path(data)):
                a.Shotbox._cb_discard(self._fake(), {"id": None, "path": inside})
                a.Shotbox._cb_discard(self._fake(), {"id": None, "path": outside})
            self.assertFalse(os.path.exists(inside))
            self.assertTrue(os.path.exists(outside))           # 用户目录的文件绝不删

    def test_view_in_app_sets_pending_find(self):
        a = self.app
        with patch.object(a.web, "set_pending_find") as spf, \
                patch.object(a.window, "show") as show:
            a.Shotbox._cb_view_in_app(self._fake(), {"id": 23})
        spf.assert_called_once_with({"id": 23})
        show.assert_called_once_with(source="overlay")


if __name__ == "__main__":
    unittest.main()
