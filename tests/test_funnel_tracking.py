# -*- coding: utf-8 -*-
"""找回漏斗打点（window_open / palette_open）：验证每个来源都会触发一次带正确
extra 枚举的 telemetry.track 调用，且不会误触发真实的 AppKit 窗口构建
（mainthread.on_main 被 mock 掉，_show_on_main / _open_on_main 不会真的跑）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shotbox.window as window
import shotbox.palette_window as palette_window


class TestWindowOpenFunnel(unittest.TestCase):
    def test_show_default_source_is_menu(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main") as mock_on_main:
            window.show()
        mock_track.assert_called_once_with("window_open", extra="menu")
        mock_on_main.assert_called_once()

    def test_show_source_menu_explicit(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show(source="menu")
        mock_track.assert_called_once_with("window_open", extra="menu")

    def test_show_source_dock(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show(source="dock")
        mock_track.assert_called_once_with("window_open", extra="dock")

    def test_show_source_overlay(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show(source="overlay")
        mock_track.assert_called_once_with("window_open", extra="overlay")

    def test_show_source_hotkey(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show(source="hotkey")
        mock_track.assert_called_once_with("window_open", extra="hotkey")

    def test_show_source_ai(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show(source="ai")
        mock_track.assert_called_once_with("window_open", extra="ai")

    def test_show_open_settings_still_dispatches_with_flag(self):
        with patch("shotbox.window.telemetry.track"), \
             patch("shotbox.window.mainthread.on_main") as mock_on_main:
            window.show(open_settings=True, source="menu")
        mock_on_main.assert_called_once()
        # on_main 收到的是个 0 参数 thunk；调用它应触发内部走 open_settings 分支而不抛错，
        # 这里只验证「确实传了一个可调用对象」，具体窗口构建由 _show_on_main 自己的
        # try/except 兜底（未 mock 到 AppKit 层，不在本测试职责范围内）。
        thunk = mock_on_main.call_args[0][0]
        self.assertTrue(callable(thunk))

    def test_show_clipboard_default_source_is_menu(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main") as mock_on_main:
            window.show_clipboard()
        mock_track.assert_called_once_with("window_open", extra="menu")
        mock_on_main.assert_called_once()

    def test_show_clipboard_source_menu_explicit(self):
        with patch("shotbox.window.telemetry.track") as mock_track, \
             patch("shotbox.window.mainthread.on_main"):
            window.show_clipboard(source="menu")
        mock_track.assert_called_once_with("window_open", extra="menu")


class TestPaletteOpenFunnel(unittest.TestCase):
    def test_open_palette_default_source_is_hotkey(self):
        """当前唯一真实调用路径是 quickpaste_palette 全局热键，默认值即验证这一点。"""
        with patch("shotbox.palette_window.telemetry.track") as mock_track, \
             patch("shotbox.palette_window.mainthread.on_main") as mock_on_main:
            palette_window.open_palette()
        mock_track.assert_called_once_with("palette_open", extra="hotkey")
        mock_on_main.assert_called_once()

    def test_open_palette_source_menu(self):
        with patch("shotbox.palette_window.telemetry.track") as mock_track, \
             patch("shotbox.palette_window.mainthread.on_main"):
            palette_window.open_palette(source="menu")
        mock_track.assert_called_once_with("palette_open", extra="menu")


if __name__ == "__main__":
    unittest.main(verbosity=2)
