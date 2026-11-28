# -*- coding: utf-8 -*-
"""钉图（shotbox/pin.py）纯逻辑：以光标为锚的缩放、缩放 / 透明度夹取、滚轮换算、
数字键透明度、方向键微移、初始位置（原位原大小 / 居中）。不开窗。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import pin  # noqa: E402


def _rel(frame, pt):
    x, y, w, h = frame
    return ((pt[0] - x) / w, (pt[1] - y) / h)


class TestZoomMath(unittest.TestCase):
    def test_anchor_stays_under_cursor(self):
        frame, base = (100.0, 200.0, 400.0, 300.0), (400.0, 300.0)
        anchor = (180.0, 410.0)
        new = pin.zoom_frame(frame, base, 2.0, anchor)
        self.assertAlmostEqual(new[2], 800.0)
        self.assertAlmostEqual(new[3], 600.0)
        for a, b in zip(_rel(frame, anchor), _rel(new, anchor)):
            self.assertAlmostEqual(a, b)

    def test_zoom_in_then_out_round_trips(self):
        frame, base = (10.0, 20.0, 300.0, 200.0), (300.0, 200.0)
        anchor = (77.0, 150.0)
        bigger = pin.zoom_frame(frame, base, 1.7, anchor)
        back = pin.zoom_frame(bigger, base, 1.0, anchor)
        for a, b in zip(frame, back):
            self.assertAlmostEqual(a, b)

    def test_anchor_outside_is_clamped_to_edge(self):
        frame, base = (0.0, 0.0, 100.0, 100.0), (100.0, 100.0)
        new = pin.zoom_frame(frame, base, 2.0, (150.0, -20.0))   # 光标在窗外（右下）
        self.assertAlmostEqual(new[0] + new[2], 150.0)            # 右边贴着锚点
        self.assertAlmostEqual(new[1], -20.0)                     # 底边贴着锚点

    def test_scale_clamp(self):
        self.assertEqual(pin.clamp_scale(0.01), 0.10)
        self.assertEqual(pin.clamp_scale(9), 4.00)
        self.assertEqual(pin.clamp_scale(1.5), 1.5)

    def test_wheel_factor_direction_and_bounds(self):
        self.assertGreater(pin.wheel_factor(1, False), 1.0)       # 往上推 = 放大
        self.assertLess(pin.wheel_factor(-1, False), 1.0)
        self.assertAlmostEqual(pin.wheel_factor(1, False), 1.1)
        self.assertAlmostEqual(pin.wheel_factor(2, False) * pin.wheel_factor(-2, False), 1.0)
        self.assertGreater(pin.wheel_factor(8, True), 1.0)        # 触控板连续小增量
        self.assertLess(pin.wheel_factor(8, True), 1.1)
        self.assertLess(pin.wheel_factor(10 ** 6, True), 1.5)     # 极端增量也不跳飞
        s = 1.0
        for _ in range(200):
            s = pin.clamp_scale(s * pin.wheel_factor(3, False))
        self.assertEqual(s, 4.0)
        for _ in range(200):
            s = pin.clamp_scale(s * pin.wheel_factor(-3, False))
        self.assertEqual(s, 0.1)


class TestOpacity(unittest.TestCase):
    def test_clamp(self):
        self.assertEqual(pin.clamp_alpha(0.0), 0.10)
        self.assertEqual(pin.clamp_alpha(1.4), 1.00)
        self.assertEqual(pin.clamp_alpha(0.55), 0.55)

    def test_digits(self):
        self.assertEqual(pin.digit_alpha("1"), 0.1)
        self.assertEqual(pin.digit_alpha("5"), 0.5)
        self.assertEqual(pin.digit_alpha("9"), 0.9)
        self.assertEqual(pin.digit_alpha("0"), 1.0)
        for ch in ("a", "", None, "12", "+"):
            self.assertIsNone(pin.digit_alpha(ch))

    def test_option_wheel_steps(self):
        self.assertAlmostEqual(pin.wheel_alpha_delta(1, False), 0.05)
        self.assertAlmostEqual(pin.wheel_alpha_delta(-1, False), -0.05)
        self.assertLessEqual(abs(pin.wheel_alpha_delta(500, True)), 0.2)
        a = 1.0
        for _ in range(100):
            a = pin.clamp_alpha(a + pin.wheel_alpha_delta(-1, False))
        self.assertEqual(a, 0.1)


class TestNudgeAndPlacement(unittest.TestCase):
    def test_nudge(self):
        f = (100.0, 100.0, 50.0, 40.0)
        self.assertEqual(pin.nudge(f, 123), (99.0, 100.0, 50.0, 40.0))       # ←
        self.assertEqual(pin.nudge(f, 124, shift=True), (110.0, 100.0, 50.0, 40.0))
        self.assertEqual(pin.nudge(f, 126), (100.0, 101.0, 50.0, 40.0))      # ↑（NS 坐标 y 向上）
        self.assertEqual(pin.nudge(f, 125, shift=True), (100.0, 90.0, 50.0, 40.0))
        self.assertIsNone(pin.nudge(f, 0))

    def test_rect_means_in_place_at_100(self):
        frame, base, scale = pin.initial_frame(2400, 1600, 2.0, (0, 0, 1800, 1300),
                                               rect=(300, 400, 1200, 800))
        self.assertEqual(frame, (300.0, 400.0, 1200.0, 800.0))
        self.assertEqual(base, (1200.0, 800.0))
        self.assertEqual(scale, 1.0)

    def test_shadowed_window_centered_not_stretched(self):
        """窗口截图带阴影：图比窗口框大一圈阴影边距 → 按图片 pt 尺寸、以窗口框中心对齐，不拉伸。"""
        rect = (300.0, 400.0, 800.0, 500.0)                 # 窗口框（不含阴影）
        frame, base, scale = pin.initial_frame(1800, 1200, 2.0, (0, 0, 1800, 1300), rect=rect)
        self.assertEqual(base, (900.0, 600.0))                # 图片自身 pt 尺寸
        self.assertEqual(scale, 1.0)
        self.assertEqual((frame[2], frame[3]), (900.0, 600.0))
        self.assertAlmostEqual(frame[0] + frame[2] / 2, rect[0] + rect[2] / 2)
        self.assertAlmostEqual(frame[1] + frame[3] / 2, rect[1] + rect[3] / 2)

    def test_fullscreen_pin_back_clamped_into_visible_frame(self):
        """整屏截图钉回：比 visibleFrame（去掉菜单栏 / 程序坞）高 → 等比缩小并整个放进可见区，
        左上角关闭钮不会落在菜单栏下面。"""
        screen = (0.0, 0.0, 1440.0, 900.0)
        vf = (0.0, 70.0, 1440.0, 805.0)                       # 下有程序坞、上有 25 pt 菜单栏
        frame, base, scale = pin.initial_frame(2880, 1800, 2.0, vf, rect=screen)
        x, y, w, h = frame
        self.assertEqual(base, (1440.0, 900.0))
        self.assertAlmostEqual(w / h, 1440.0 / 900.0)         # 等比
        self.assertLessEqual(y + h, vf[1] + vf[3] + 1e-6)     # 顶边不进菜单栏
        self.assertGreaterEqual(y, vf[1] - 1e-6)
        self.assertGreaterEqual(x, vf[0] - 1e-6)
        self.assertLessEqual(x + w, vf[0] + vf[2] + 1e-6)
        self.assertAlmostEqual(scale, 805.0 / 900.0)

    def test_region_under_menu_bar_is_nudged_down(self):
        vf = (0.0, 0.0, 1440.0, 875.0)
        frame, _base, scale = pin.initial_frame(400, 200, 2.0, vf, rect=(100.0, 800.0, 200.0, 100.0))
        self.assertEqual(scale, 1.0)
        self.assertEqual((frame[2], frame[3]), (200.0, 100.0))
        self.assertAlmostEqual(frame[1] + frame[3], 875.0)    # 贴可见区顶边
        self.assertEqual(frame[0], 100.0)

    def test_centered_fit_half_screen(self):
        vf = (0.0, 0.0, 1800.0, 1095.0)
        frame, base, scale = pin.initial_frame(5000, 2000, 2.0, vf)
        self.assertEqual(base, (2500.0, 1000.0))                 # 原始 pt 尺寸 = 像素 / 2
        self.assertAlmostEqual(frame[2], 900.0)                  # 最长不超过屏幕一半
        self.assertAlmostEqual(scale, 0.36)
        self.assertAlmostEqual(frame[0] + frame[2] / 2, 900.0)   # 水平居中

    def test_small_image_not_upscaled(self):
        frame, base, scale = pin.initial_frame(200, 100, 2.0, (0, 0, 1800, 1095))
        self.assertEqual((frame[2], frame[3]), (100.0, 50.0))
        self.assertEqual(scale, 1.0)

    def test_percent_text(self):
        self.assertEqual(pin.percent_text(1.0), "100%")
        self.assertEqual(pin.percent_text(0.355), "36%")


if __name__ == "__main__":
    unittest.main()
