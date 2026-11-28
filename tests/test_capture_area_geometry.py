# -*- coding: utf-8 -*-
"""自研框选引擎纯几何（无需屏幕）：Shift / Option / Space、夹屏、单击判定、
NS↔CG 多屏换算、pt→px 裁剪取整、放大镜 / 尺寸标签 / 提示框摆位、取色与文案小工具。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import capture_area as ca  # noqa: E402

B = (0.0, 0.0, 1000.0, 800.0)      # 一块 1000×800 pt 的屏（view 坐标，左下原点）


def approx(a, b, eps=1e-6):
    return all(abs(x - y) < eps for x, y in zip(a, b))


class TestSelectionRect(unittest.TestCase):
    def test_plain_drag_any_direction(self):
        self.assertTrue(approx(ca.selection_rect((100, 100), (300, 250), B), (100, 100, 200, 150)))
        self.assertTrue(approx(ca.selection_rect((300, 250), (100, 100), B), (100, 100, 200, 150)))
        self.assertTrue(approx(ca.selection_rect((300, 100), (100, 250), B), (100, 100, 200, 150)))

    def test_drag_clamped_to_screen(self):
        r = ca.selection_rect((900, 100), (1300, -50), B)
        self.assertTrue(approx(r, (900, 0, 100, 100)))

    def test_shift_square_uses_larger_side(self):
        r = ca.selection_rect((100, 100), (300, 160), B, shift=True)
        self.assertTrue(approx(r, (100, 100, 200, 200)))
        # 向左下拖也保持正方形、锚点不动
        r = ca.selection_rect((500, 500), (450, 300), B, shift=True)
        self.assertTrue(approx(r, (300, 300, 200, 200)))

    def test_shift_square_clamped_stays_square(self):
        # 右边只剩 50 pt：边长被收到 50，仍是正方形
        r = ca.selection_rect((950, 100), (1200, 400), B, shift=True)
        self.assertAlmostEqual(r[2], r[3])
        self.assertAlmostEqual(r[2], 50)
        self.assertLessEqual(r[0] + r[2], 1000 + 1e-9)

    def test_option_from_center(self):
        r = ca.selection_rect((500, 400), (560, 430), B, option=True)
        self.assertTrue(approx(r, (440, 370, 120, 60)))

    def test_option_clamped_by_nearest_edge(self):
        # 中心离左边 30 pt：半宽最多 30
        r = ca.selection_rect((30, 400), (200, 450), B, option=True)
        self.assertTrue(approx(r, (0, 350, 60, 100)))

    def test_option_shift_centered_square(self):
        r = ca.selection_rect((500, 400), (560, 410), B, shift=True, option=True)
        self.assertTrue(approx(r, (440, 340, 120, 120)))
        r = ca.selection_rect((500, 20), (560, 410), B, shift=True, option=True)
        self.assertAlmostEqual(r[2], r[3])
        self.assertAlmostEqual(r[3], 40)        # 被底边夹到半边 20
        self.assertGreaterEqual(r[1], 0)

    def test_anchor_outside_bounds_is_clamped(self):
        r = ca.selection_rect((-50, 900), (100, 700), B)
        self.assertTrue(approx(r, (0, 700, 100, 100)))


class TestSpaceMove(unittest.TestCase):
    def test_translate_free(self):
        self.assertTrue(approx(ca.translate_clamped((100, 100, 200, 100), 50, -30, B),
                               (150, 70, 200, 100)))

    def test_translate_stops_at_edges_keeps_size(self):
        r = ca.translate_clamped((100, 100, 200, 100), 5000, 5000, B)
        self.assertTrue(approx(r, (800, 700, 200, 100)))
        r = ca.translate_clamped((100, 100, 200, 100), -5000, -5000, B)
        self.assertTrue(approx(r, (0, 0, 200, 100)))

    def test_anchor_after_move(self):
        r = (300, 200, 100, 50)
        self.assertEqual(ca.anchor_after_move(r, 1, 1), (300, 200))       # 向右上拖：锚在左下
        self.assertEqual(ca.anchor_after_move(r, -1, -1), (400, 250))     # 向左下拖：锚在右上
        self.assertEqual(ca.anchor_after_move(r, 1, -1), (300, 250))
        self.assertEqual(ca.anchor_after_move(r, 1, 1, option=True), (350, 225))
        # 松开 Space 后从新锚点继续拖，选区几何连续
        anchor = ca.anchor_after_move(r, 1, 1)
        self.assertTrue(approx(ca.selection_rect(anchor, (400, 250), B), r))


class TestClickAndSize(unittest.TestCase):
    def test_click_slop(self):
        self.assertTrue(ca.is_click((100, 100), (103.9, 96.1)))
        self.assertFalse(ca.is_click((100, 100), (104, 100)))

    def test_min_selection(self):
        self.assertTrue(ca.big_enough((0, 0, 4, 4)))
        self.assertFalse(ca.big_enough((0, 0, 30, 3.9)))


class TestCoordinates(unittest.TestCase):
    def test_ns_cg_roundtrip_main_screen(self):
        mh = 1125
        self.assertTrue(approx(ca.ns_to_cg((100, 200, 300, 400), mh), (100, 525, 300, 400)))
        for r in [(0, 0, 10, 10), (-1920, 300, 1920, 1080), (1800, -1080, 1920, 1080)]:
            self.assertTrue(approx(ca.cg_to_ns(ca.ns_to_cg(r, mh), mh), r))

    def test_secondary_screen_above_and_left(self):
        """副屏在主屏左上方：AppKit 原点 (-1920, 1125)，CG 原点 (-1920, -1080)。"""
        mh = 1125
        ns = (-1920, 1125, 1920, 1080)
        self.assertTrue(approx(ca.ns_to_cg(ns, mh), (-1920, -1080, 1920, 1080)))
        # 副屏上一个选区（view 坐标）→ 全局 NS → CG
        view_sel = (100, 80, 400, 300)
        g = (ns[0] + view_sel[0], ns[1] + view_sel[1], 400, 300)
        self.assertTrue(approx(ca.ns_to_cg(g, mh), (-1820, -1080 + (1080 - 80 - 300), 400, 300)))

    def test_secondary_screen_below(self):
        mh = 1125
        ns = (0, -1440, 2560, 1440)                 # 主屏正下方
        self.assertTrue(approx(ca.ns_to_cg(ns, mh), (0, 1125, 2560, 1440)))


class TestPixelCrop(unittest.TestCase):
    def test_retina_exact(self):
        # 屏 1800×1125 pt @2x；选区 (100, 100, 300, 200) pt（左下原点）→ 像素顶端 = (1125-300)*2
        px = ca.view_rect_to_px((100, 100, 300, 200), 1125, 2.0, 2.0, 3600, 2250)
        self.assertEqual(px, (200, 1650, 600, 400))

    def test_half_points_round_each_edge(self):
        px = ca.view_rect_to_px((10.25, 20.25, 100.5, 50.5), 800, 2.0, 2.0, 2000, 1600)
        # 四边各自 floor(v+0.5)：x0=round(20.5)=21, x1=round(221.5)=222
        self.assertEqual(px[0], 21)
        self.assertEqual(px[0] + px[2], 222)
        top = 800 - (20.25 + 50.5)
        self.assertEqual(px[1], int(top * 2 + 0.5))

    def test_adjacent_selections_share_edge(self):
        a = ca.view_rect_to_px((0, 0, 100.3, 50), 800, 2.0, 2.0, 2000, 1600)
        b = ca.view_rect_to_px((100.3, 0, 50, 50), 800, 2.0, 2.0, 2000, 1600)
        self.assertEqual(a[0] + a[2], b[0])

    def test_clamped_to_image(self):
        px = ca.view_rect_to_px((-10, -10, 2000, 2000), 800, 2.0, 2.0, 2000, 1600)
        self.assertEqual(px, (0, 0, 2000, 1600))

    def test_non_integer_scale(self):
        # 缩放分辨率：1512×982 pt 映射到 3024×1964 px —— 比例取图宽 / 屏宽
        px = ca.view_rect_to_px((0, 0, 1512, 982), 982, 2.0, 2.0, 3024, 1964)
        self.assertEqual(px, (0, 0, 3024, 1964))
        px = ca.view_rect_to_px((10, 10, 100, 100), 1000, 1.5, 1.5, 1500, 1500)
        self.assertEqual(px, (15, 1335, 150, 150))

    def test_point_to_px(self):
        self.assertEqual(ca.point_to_px((10.2, 799.9), 800, 2.0, 2.0, 2000, 1600), (20, 0))
        self.assertEqual(ca.point_to_px((5000, -5), 800, 2.0, 2.0, 2000, 1600), (1999, 1599))


class TestPlacement(unittest.TestCase):
    def test_loupe_default_bottom_right(self):
        x, y = ca.loupe_block_origin((300, 400), 120, 150, B, offset=20)
        self.assertEqual((x, y), (320, 230))

    def test_loupe_flips_near_right_and_bottom(self):
        x, y = ca.loupe_block_origin((990, 40), 120, 150, B, offset=20)
        self.assertEqual(x, 990 - 20 - 120)
        self.assertEqual(y, 60)

    def test_size_label_below_then_above_then_inside(self):
        lw, lh = 80, 22
        x, y = ca.size_label_origin((100, 300, 200, 100), lw, lh, B)
        self.assertEqual((x, y), (160, 300 - 6 - 22))
        x, y = ca.size_label_origin((100, 10, 200, 100), lw, lh, B)
        self.assertEqual(y, 10 + 100 + 6)
        x, y = ca.size_label_origin((0, 0, 1000, 800), lw, lh, B)
        self.assertEqual(y, 6)

    def test_toast_below_or_above(self):
        vis = (0, 0, 1000, 775)
        x, y = ca.toast_origin((100, 300, 200, 100), 160, 54, vis)
        self.assertEqual(y, 300 - 10 - 54)
        x, y = ca.toast_origin((100, 20, 200, 100), 160, 54, vis)
        self.assertEqual(y, 20 + 100 + 10)
        x, y = ca.toast_origin((900, 300, 200, 100), 160, 54, vis)
        self.assertLessEqual(x + 160, 1000 - 8)


class TestSmallHelpers(unittest.TestCase):
    def test_hex(self):
        self.assertEqual(ca.hex_color(10, 132, 255), "#0A84FF")
        self.assertEqual(ca.hex_color(0, 0, 0), "#000000")

    def test_text_counts(self):
        self.assertEqual(ca.text_char_count("截取 文字\nab c"), 7)
        self.assertEqual(ca.first_line_preview("\n  第一行内容  \n第二行"), "第一行内容")
        long = "一二三四五六七八九十" * 3
        self.assertEqual(ca.first_line_preview(long), long[:24] + "…")
        self.assertEqual(ca.first_line_preview(""), "")

    def test_normalize_mode(self):
        for m in ("region", "window", "fullscreen", "text", "previous"):
            self.assertEqual(ca.normalize_mode(m), m)
        self.assertEqual(ca.normalize_mode(" TEXT "), "text")
        for m in (None, "", "scroll", "evil", 3):
            self.assertEqual(ca.normalize_mode(m), "region")

    def test_window_hit_front_to_back(self):
        wins = [(1, (100, 100, 200, 200), 0), (2, (0, 0, 500, 500), 0)]
        self.assertEqual(ca.window_at(wins, (150, 150))[0], 1)
        self.assertEqual(ca.window_at(wins, (400, 400))[0], 2)
        self.assertIsNone(ca.window_at(wins, (900, 900)))


if __name__ == "__main__":
    unittest.main()
