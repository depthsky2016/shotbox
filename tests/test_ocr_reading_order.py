# -*- coding: utf-8 -*-
"""OCR 阅读顺序重建：验证按空间位置而非检测顺序拼文本。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox.ocr import _reading_order


def box(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


class TestReadingOrder(unittest.TestCase):
    def assert_lines(self, res, expected):
        lines, _scores = _reading_order(res)
        self.assertEqual(lines, expected)

    def test_label_and_value_on_same_line_when_ordered(self):
        self.assert_lines(
            [(box(126, 87, 304, 117), "＊主办单位性质：", 0.77),
             (box(357, 88, 413, 123), "个人", 0.67)],
            ["＊主办单位性质： 个人"],
        )

    def test_label_and_value_on_same_line_when_detection_order_is_reversed(self):
        self.assert_lines(
            [(box(357, 88, 413, 123), "个人", 0.67),
             (box(126, 87, 304, 117), "＊主办单位性质：", 0.77)],
            ["＊主办单位性质： 个人"],
        )

    def test_stray_page_number_returns_to_second_line_end(self):
        line_1 = box(80, 100, 900, 140)
        line_2 = box(80, 150, 900, 190)
        stray_28 = box(920, 155, 950, 185)
        self.assert_lines(
            [(line_1, "传统互联网更多通过技术埋点，", 0.9),
             (stray_28, "28", 0.5),
             (line_2, "看用户做了什么、在转化漏斗的哪一步流失", 0.9)],
            ["传统互联网更多通过技术埋点，", "看用户做了什么、在转化漏斗的哪一步流失 28"],
        )

    def test_multiline_paragraph_is_sorted_top_to_bottom(self):
        line_1 = box(80, 100, 500, 130)
        line_2 = box(80, 140, 500, 170)
        line_3 = box(80, 180, 500, 210)
        self.assert_lines(
            [(line_2, "第二行", 0.9), (line_3, "第三行", 0.9), (line_1, "第一行", 0.9)],
            ["第一行", "第二行", "第三行"],
        )

    def test_empty_text_is_ignored(self):
        line_1 = box(80, 100, 500, 130)
        line_2 = box(80, 140, 500, 170)
        line_3 = box(80, 180, 500, 210)
        self.assert_lines(
            [(line_1, "有效文本", 0.9), (line_2, "   ", 0.9), (line_3, "", 0.9)],
            ["有效文本"],
        )

    def test_empty_input_returns_empty_result(self):
        self.assert_lines([], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
