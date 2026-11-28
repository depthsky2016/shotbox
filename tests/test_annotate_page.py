# -*- coding: utf-8 -*-
"""标注页模板 + PNG 小工具 + 编辑器窗口尺寸（纯函数）。"""
from __future__ import annotations

import io
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import annotate_page as ap  # noqa: E402
from shotbox import editor  # noqa: E402


def _png(w=20, h=10, dpi=None):
    from PIL import Image
    buf = io.BytesIO()
    kw = {"dpi": (dpi, dpi)} if dpi else {}
    Image.new("RGB", (w, h), "#FF3B30").save(buf, "PNG", **kw)
    return buf.getvalue()


def _chunk_types(raw):
    out, pos = [], 8
    while pos + 8 <= len(raw):
        length, ctype = struct.unpack(">I4s", raw[pos:pos + 8])
        out.append(ctype.decode())
        pos += 12 + length
    return out


BOOT = {"path": "/x/a</script><b>.png", "name": "a.png", "img": "/annotate/image?path=x", "w": 100, "h": 80,
        "dpi": 144, "scale": 2, "eid": "e1"}


class TestTemplate(unittest.TestCase):
    def test_no_leftover_placeholders(self):
        html = ap.render(BOOT)
        self.assertEqual(re.findall(r"__[A-Z]+__", html), [])

    def test_boot_json_cannot_break_out_of_script(self):
        html = ap.render(BOOT)
        script = html.split("<script>", 1)[1]
        self.assertEqual(script.count("</script>"), 1)   # 只剩模板自己的结束标签
        self.assertIn("<\\/script>", script)

    def test_every_tool_has_a_single_key_shortcut(self):
        for tool, key in [("select", "V"), ("arrow", "A"), ("line", "L"), ("rect", "R"), ("ellipse", "O"),
                          ("text", "T"), ("num", "N"), ("pen", "P"), ("marker", "H"), ("blur", "B"),
                          ("pixel", "X"), ("spot", "S"), ("crop", "C")]:
            self.assertIn("['%s','%s'," % (tool, key), ap.PAGE)

    def test_script_parses_with_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不在 PATH")
        html = ap.render(BOOT)
        script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(script)
        try:
            p = subprocess.run([node, "--check", f.name], capture_output=True, text=True, timeout=60)
        finally:
            Path(f.name).unlink(missing_ok=True)
        self.assertEqual(p.returncode, 0, p.stderr)


class TestPngHelpers(unittest.TestCase):
    def _write(self, raw):
        f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        f.write(raw)
        f.close()
        self.addCleanup(lambda: Path(f.name).unlink(missing_ok=True))
        return f.name

    def test_image_info_reads_size_and_dpi(self):
        self.assertEqual(ap.image_info(self._write(_png(30, 12, dpi=144))), {"w": 30, "h": 12, "dpi": 144, "scale": 2})
        self.assertEqual(ap.image_info(self._write(_png(30, 12, dpi=72)))["scale"], 1)
        self.assertEqual(ap.image_info(self._write(_png(30, 12)))["scale"], 1)       # 无 pHYs → 1x

    def test_image_info_never_raises(self):
        self.assertEqual(ap.image_info(self._write(b"\x89PNG\r\n\x1a\nbroken")), {"w": 0, "h": 0, "dpi": 0, "scale": 1})
        self.assertEqual(ap.image_info("/nonexistent/zzz.png")["scale"], 1)

    def test_png_with_dpi_inserts_once_after_ihdr(self):
        out = ap.png_with_dpi(_png(), 2)
        types = _chunk_types(out)
        self.assertEqual(types[:2], ["IHDR", "pHYs"])
        self.assertEqual(types.count("pHYs"), 1)
        self.assertEqual(ap.image_info(self._write(out))["dpi"], 144)
        from PIL import Image
        Image.open(io.BytesIO(out)).load()          # 仍是合法 PNG（CRC 正确）

    def test_png_with_dpi_replaces_existing(self):
        out = ap.png_with_dpi(_png(dpi=72), "2")
        self.assertEqual(_chunk_types(out).count("pHYs"), 1)
        self.assertEqual(ap.image_info(self._write(out))["dpi"], 144)

    def test_png_with_dpi_leaves_1x_and_junk_alone(self):
        raw = _png()
        self.assertIs(ap.png_with_dpi(raw, 1), raw)
        self.assertEqual(ap.png_with_dpi(b"nope", 2), b"nope")


class TestEditorWindowSize(unittest.TestCase):
    VIS = (1512, 944)   # 14 寸 MacBook 可见区域（pt）

    def test_retina_fullscreen_shot_is_capped_at_85_percent(self):
        w, h = editor.window_size(3024, 1964, 2, *self.VIS)
        self.assertEqual((w, h), (round(1512 * 0.85), round(944 * 0.85)))

    def test_2x_image_opens_at_half_the_pixel_size(self):
        w2, h2 = editor.window_size(1600, 1000, 2, *self.VIS)
        self.assertEqual((w2, h2), (800 + 2 * editor.STAGE_PAD, 500 + editor.CHROME_H + 2 * editor.STAGE_PAD))
        w1, _ = editor.window_size(1600, 1000, 1, *self.VIS)
        self.assertGreater(w1, w2)

    def test_small_image_gets_minimum_window(self):
        self.assertEqual(editor.window_size(400, 300, 1, *self.VIS), (640, 460))

    def test_very_long_image_keeps_width_and_caps_height(self):
        w, h = editor.window_size(1960, 30000, 2, *self.VIS)
        self.assertEqual(w, 980 + 2 * editor.STAGE_PAD)
        self.assertEqual(h, round(944 * 0.85))

    def test_unknown_size_falls_back_to_default(self):
        self.assertEqual(editor.window_size(0, 0, 1, 3000, 2000), (editor.DEFAULT_W, editor.DEFAULT_H))
        self.assertEqual(editor.window_size(None, None, None, *self.VIS), (1100, 740))
        self.assertEqual(editor.window_size(0, 0, 1, 1200, 700), (round(1200 * 0.85), round(700 * 0.85)))

    def test_tiny_screen_never_exceeds_visible_area(self):
        w, h = editor.window_size(400, 300, 1, 600, 400)
        self.assertLessEqual(w, 600)
        self.assertLessEqual(h, 400)

    def test_frame_is_centered_and_cascade_stays_on_screen(self):
        vis = (100, 50, 1512, 944)
        x, y, w, h = editor.window_frame(1600, 1000, 2, vis)
        self.assertAlmostEqual(x + w / 2, 100 + 1512 / 2, delta=1)
        self.assertAlmostEqual(y + h / 2, 50 + 944 / 2, delta=1)
        x2, y2, w2, h2 = editor.window_frame(3024, 1964, 2, vis, offset=500)
        self.assertGreaterEqual(x2, 100)
        self.assertLessEqual(x2 + w2, 100 + 1512)
        self.assertGreaterEqual(y2, 50)


if __name__ == "__main__":
    unittest.main(verbosity=2)
