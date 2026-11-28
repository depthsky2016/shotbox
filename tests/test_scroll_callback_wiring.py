# -*- coding: utf-8 -*-
"""滚动长截图保存后不刷新「最近捕获」/不弹确认条的根因：唯一调用点没传 on_done，
capture_scroll._do_save 里 `if rec and self.on_done` 恒假。验证 app.py 的
do_scroll_capture 现在把 on_done 接到 self.on_ingest —— 和 watcher/clipboard/shutter
三条捕获路用同一个入库后回调保持一致。

用 Shotbox.__new__ 绕开 __init__（不启动 DB/watcher/web/热键等一整套重型副作用），
只验证 do_scroll_capture 这一个方法的行为。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox.app as app_mod


class TestScrollCaptureCallbackWiring(unittest.TestCase):
    def test_do_scroll_capture_passes_on_ingest_as_on_done(self):
        obj = app_mod.Shotbox.__new__(app_mod.Shotbox)
        with patch.object(app_mod.capture_scroll, "start") as mock_start:
            obj.do_scroll_capture(None)

        mock_start.assert_called_once()
        args, kwargs = mock_start.call_args
        self.assertIn("on_done", kwargs)
        self.assertIsNotNone(kwargs["on_done"])
        # 绑定方法比较相等即可（同一实例的同一函数），不要求是同一个 Python 对象。
        self.assertEqual(kwargs["on_done"], obj.on_ingest)

    def test_start_exception_is_swallowed(self):
        """capture_scroll.start 本身失败不能把 app 带崩（既有 try/except 契约不能被破坏）。"""
        obj = app_mod.Shotbox.__new__(app_mod.Shotbox)
        with patch.object(app_mod.capture_scroll, "start", side_effect=RuntimeError("boom")):
            try:
                obj.do_scroll_capture(None)
            except Exception as e:  # pragma: no cover - 失败即测试失败
                self.fail("do_scroll_capture leaked an exception: %r" % e)


if __name__ == "__main__":
    unittest.main(verbosity=2)
