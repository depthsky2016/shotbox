# -*- coding: utf-8 -*-
"""复制图片的剪贴板格式：必须与系统截图一致——public.png 在前、public.tiff 兼容在后。

回归背景（2026-09-25）：旧实现 `pb.writeObjects_([NSImage])` 只写 public.tiff，
访达粘贴落成「已粘贴 ….tiff」。测试用私有剪贴板，不碰用户的通用剪贴板。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from AppKit import NSPasteboard  # noqa: E402
from PIL import Image  # noqa: E402

from shotbox import actions  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class CopyImagePasteboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pb = NSPasteboard.pasteboardWithUniqueName()

    def tearDown(self):
        self.pb.releaseGlobally()
        self.tmp.cleanup()

    def _make(self, name, fmt):
        p = os.path.join(self.tmp.name, name)
        Image.new("RGB", (64, 32), (30, 120, 200)).save(p, fmt)
        return p

    def test_png_source_png_first_and_bytes_untouched(self):
        p = self._make("shot.png", "PNG")
        actions._do_copy_image(p, pb=self.pb)
        types = list(self.pb.types())
        self.assertEqual(types[0], "public.png")
        self.assertIn("public.tiff", types)
        self.assertLess(types.index("public.png"), types.index("public.tiff"))
        with open(p, "rb") as f:
            self.assertEqual(bytes(self.pb.dataForType_("public.png")), f.read())

    def test_jpeg_source_converted_to_png(self):
        p = self._make("shot.jpg", "JPEG")
        actions._do_copy_image(p, pb=self.pb)
        self.assertEqual(list(self.pb.types())[0], "public.png")
        self.assertTrue(bytes(self.pb.dataForType_("public.png")).startswith(PNG_MAGIC))

    def test_unreadable_file_leaves_pasteboard_untouched(self):
        self.pb.clearContents()
        self.pb.setString_forType_("keep", "public.utf8-plain-text")
        bad = os.path.join(self.tmp.name, "broken.png")
        with open(bad, "wb") as f:
            f.write(b"not an image")
        actions._do_copy_image(bad, pb=self.pb)
        self.assertEqual(self.pb.stringForType_("public.utf8-plain-text"), "keep")


if __name__ == "__main__":
    unittest.main()
