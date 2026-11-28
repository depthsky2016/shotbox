# -*- coding: utf-8 -*-
"""OCR 引擎模型回归防护（2026-09-06 P0 事故：v6 权重随 venv 重建静默消失，
0.9.2 装机版所有新截图 OCR 为空，113 个旧测试全绿也没测出来——因为没有一个
测试真正初始化过引擎）。本文件覆盖四层，任一层破了都该在这里先炸：

  ① MANIFEST.json 记录的每个模型文件在 assets/ocr-models/ 下真实存在且 sha256 一致；
  ② _resolve_v6_paths() 在「开发态」「打包态」两种目录布局下都能正确定位到 v6 权重；
  ③ ocr._get_engine() 真的能初始化出引擎（而不是被吞异常后返回 None）；
  ④ 端到端：真实跑一张合成图片的 OCR，识别文本里要能看到写进图片的字——这条才是
     「OCR 链真的活着」的证据，而不只是「初始化没抛异常」。

纪律：不写真实 Application Support 目录、不发真实遥测 —— 全程 patch
`shotbox.ocr.telemetry.track`（同 tests/test_funnel_tracking.py 的既有写法）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import ocr

MODELS_DIR = ROOT / "assets" / "ocr-models"
MANIFEST_PATH = MODELS_DIR / "MANIFEST.json"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class TestManifestIntegrity(unittest.TestCase):
    """MANIFEST.json 是 ocr.py 路径解析与 ensure_ocr_models.py 打包预检共同的唯一真源，
    它记录的文件必须真实存在于 assets/ocr-models/ 且内容(sha256)与清单一致。"""

    def test_manifest_exists(self):
        self.assertTrue(MANIFEST_PATH.is_file(), f"缺 MANIFEST.json: {MANIFEST_PATH}")

    def test_every_manifest_file_present_and_sha256_matches(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        files = manifest.get("files") or []
        self.assertTrue(files, "MANIFEST.json 里 files 列表不能为空")
        for entry in files:
            with self.subTest(name=entry["name"]):
                path = MODELS_DIR / entry["name"]
                self.assertTrue(path.is_file(), f"模型文件缺失: {path}")
                self.assertEqual(_sha256(path), entry["sha256"], f"{entry['name']} sha256 不符 MANIFEST 记录")


class TestV6PathResolution(unittest.TestCase):
    """_resolve_v6_paths() 必须在开发态、打包态两种真实目录布局下都能定位到权重，
    不依赖仓库当前是否真的放了模型文件——用临时目录 + 空占位文件模拟。"""

    def _touch_pair(self, models_dir):
        os.makedirs(models_dir, exist_ok=True)
        for name in (ocr._DET_NAME, ocr._REC_NAME):
            open(os.path.join(models_dir, name), "wb").close()

    def test_dev_layout_repo_root_assets(self):
        # 开发态：<repo>/shotbox/ocr.py 与 <repo>/assets/ocr-models/ 同级仓库根下。
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "Shotbox")
            fake_ocr_file = os.path.join(repo, "shotbox", "ocr.py")
            models_dir = os.path.join(repo, "assets", "ocr-models")
            os.makedirs(os.path.dirname(fake_ocr_file), exist_ok=True)
            self._touch_pair(models_dir)

            with patch.object(ocr, "__file__", fake_ocr_file):
                resolved = ocr._resolve_v6_paths()

            self.assertIsNotNone(resolved)
            det_path, rec_path, src_dir = resolved
            self.assertEqual(os.path.normpath(src_dir), os.path.normpath(models_dir))
            self.assertEqual(det_path, os.path.join(models_dir, ocr._DET_NAME))
            self.assertEqual(rec_path, os.path.join(models_dir, ocr._REC_NAME))

    def test_packaged_layout_contents_resources_assets(self):
        # 打包态：py2app 把 shotbox 包放进 Contents/Resources/lib/python3.14/shotbox/，
        # setup.py 的 resources 元组把 ocr-models 整目录放进 Contents/Resources/assets/ocr-models/。
        with tempfile.TemporaryDirectory() as tmp:
            resources = os.path.join(tmp, "Shotbox.app", "Contents", "Resources")
            fake_ocr_file = os.path.join(resources, "lib", "python3.14", "shotbox", "ocr.py")
            models_dir = os.path.join(resources, "assets", "ocr-models")
            os.makedirs(os.path.dirname(fake_ocr_file), exist_ok=True)
            self._touch_pair(models_dir)

            with patch.object(ocr, "__file__", fake_ocr_file):
                resolved = ocr._resolve_v6_paths()

            self.assertIsNotNone(resolved)
            det_path, rec_path, src_dir = resolved
            self.assertEqual(os.path.normpath(src_dir), os.path.normpath(models_dir))
            self.assertEqual(det_path, os.path.join(models_dir, ocr._DET_NAME))
            self.assertEqual(rec_path, os.path.join(models_dir, ocr._REC_NAME))


class TestEngineInitialization(unittest.TestCase):
    """真的跑一遍 _get_engine()：断言引擎非 None，且按当前仓库真实的 assets/ocr-models/
    加载出的是 PP-OCRv6 代际（通过 telemetry 打点 extra=engine_v6 侧面验证，
    该打点复用既有 ocr_latency 事件白名单，这里 patch 掉发送、只看调用参数）。

    2026-09-18 P7-SB：engine_init 新增 flow_result 打点（活性自检通过后一并发出），
    与旧的 ocr_latency 打点叠加而非替换，故这里改用 assert_any_call 分别断言两条。
    """

    def setUp(self):
        self._saved_engine = ocr._engine
        self._saved_failed = ocr._engine_failed
        ocr._engine = None
        ocr._engine_failed = False

    def tearDown(self):
        ocr._engine = self._saved_engine
        ocr._engine_failed = self._saved_failed

    def test_engine_initializes_from_real_assets(self):
        with patch("shotbox.ocr.telemetry.track") as mock_track:
            eng = ocr._get_engine()
        self.assertIsNotNone(eng, "引擎初始化失败——OCR 链已死，检查 assets/ocr-models/ 与日志")
        mock_track.assert_any_call("ocr_latency", extra="engine_v6")
        flow_calls = [c for c in mock_track.call_args_list if c.args[:1] == ("flow_result",)]
        self.assertEqual(len(flow_calls), 1, "engine_init 活性自检通过后应且只应发一条 flow_result")
        self.assertEqual(flow_calls[0].kwargs.get("extra"), "engine_init.ok")


class TestOCRImageEndToEnd(unittest.TestCase):
    """端到端证据：合成一张真实图片跑 ocr_image()，识别文本必须包含写进图片的英文词——
    这是唯一能证明「OCR 链真的活着」的测试，光是「初始化没报错」不够。"""

    def test_recognizes_text_from_synthesized_image(self):
        from PIL import Image, ImageDraw, ImageFont

        img = Image.new("RGB", (800, 260), "white")
        draw = ImageDraw.Draw(img)
        font_en = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 40)
        font_zh = ImageFont.truetype("/System/Library/Fonts/STHeiti Light.ttc", 40)
        draw.text((40, 30), "Shotbox 截图整理工具", fill="black", font=font_zh)
        draw.text((40, 100), "Local OCR Engine Test", fill="black", font=font_en)
        draw.text((40, 170), "本地识别验证 2026", fill="black", font=font_zh)

        with tempfile.TemporaryDirectory() as tmp:
            img_path = os.path.join(tmp, "ocr_probe.png")
            img.save(img_path)

            with patch("shotbox.ocr.telemetry.track"):
                text, conf = ocr.ocr_image(img_path)

        self.assertIn("Shotbox", text, f"OCR 识别文本未包含 'Shotbox'：{text!r}")
        self.assertGreater(conf, 0.5, f"OCR 平均置信度过低: {conf}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
