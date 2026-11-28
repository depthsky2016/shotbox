# -*- coding: utf-8 -*-
"""截后卡片 / 文字提示 / 钉图 / 框选会话关闭后真正释放（2026-10-04 复核 HIGH-1）。

PyObjC 回收不了「Python 属性挂在 ObjC 对象上」互相引用形成的环：卡片控制器 ↔ 根视图 / 缩略图 /
悬停层 / 状态行 / 按钮回调，钉图控制器 ↔ 视图 / 关闭钮回调，框选会话 ↔ on_end 闭包 ↔ 结果盒。
关闭时必须断环。这里真建面板（不需要用户交互），关闭后转几轮 runloop，用 objc.WeakRef
（ObjC 弱引用，对象 dealloc 后返回 None）和 __del__ 计数确认对象已释放。

动画：锁屏 / 显示器睡眠时 Core Animation 不出帧，animator() 动画永远走不完、会一直持有窗口——
这是运行环境的事，与断环无关。测试里把 _animate 换成「时长 0 的动画组」，仍走同一套 animator
代码路径，只是立即完成。"""
from __future__ import annotations

import gc
import os
import sys
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import objc  # noqa: E402
import Quartz  # noqa: E402
from AppKit import (NSAnimationContext, NSApplication, NSEvent, NSMakePoint,  # noqa: E402
                    NSResponder, NSScreen)
from Foundation import NSDate, NSRunLoop  # noqa: E402
from PIL import Image  # noqa: E402

NSApplication.sharedApplication()

from shotbox import capture_area as ca, config, pin, quick_access as qa  # noqa: E402

_DELS = []


class _ProbeCard(qa._Card):
    def __del__(self):
        _DELS.append("card")


class _ProbePin(pin._Pin):
    def __del__(self):
        _DELS.append("pin")


def _instant(duration, changes, done=None, curve="out"):
    NSAnimationContext.beginGrouping()
    NSAnimationContext.currentContext().setDuration_(0.0)
    try:
        changes()
    finally:
        NSAnimationContext.endGrouping()
    if done:
        done()


def _spin(t=0.3):
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(t))


def _settle():
    for _ in range(3):
        _spin(0.25)
        gc.collect()


@unittest.skipUnless(NSScreen.screens(), "需要窗口服务器（有屏幕的登录会话）")
class TestViewRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-release-")
        self.dir = Path(self.tmp.name)
        self.png = str(self.dir / "shot.png")
        Image.new("RGB", (400, 300), (20, 120, 220)).save(self.png)
        patches = [
            mock.patch.object(qa, "_animate", _instant),
            mock.patch.object(pin, "_animate", _instant),
            mock.patch.object(config, "DATA", self.dir / "data"),
            mock.patch.object(config, "CONFIG_PATH", self.dir / "data" / "config.json"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        _DELS.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def _card_cycle(self, animate):
        refs = {}
        with objc.autorelease_pool():
            model = qa.CardModel(self.png)
            prep = qa._decode(self.png)
            card = _ProbeCard.alloc().init()
            card.present(model, prep)
            for k in ("root", "thumb", "hover", "status"):
                refs[k] = objc.WeakRef(getattr(card, k))
            refs["btn"] = objc.WeakRef(card.hover._corners[0])
            refs["card"] = objc.WeakRef(card)
            _spin(0.45)             # 让「滑入兜底」定时器（T_IN + 0.12 s）先走完
            card.close(animate=animate)
            del card, model, prep
        _settle()
        return refs

    def test_card_released_after_close(self):
        for animate in (False, True):
            _DELS.clear()
            refs = self._card_cycle(animate)
            alive = [k for k, r in refs.items() if r() is not None]
            self.assertEqual(alive, [], "animate=%s 收起后仍活着：%s" % (animate, alive))
            self.assertEqual(_DELS, ["card"], "卡片控制器 __del__ 没被调用（animate=%s）" % animate)
        self.assertFalse([c for c in qa._LIVE if isinstance(c, _ProbeCard)])

    def test_card_preexport_unused_copy_removed_on_close(self):
        with objc.autorelease_pool():
            model = qa.CardModel(self.png)
            card = _ProbeCard.alloc().init()
            card.present(model, qa._decode(self.png))
            pre = card._pre
            for _ in range(40):                     # 后台预导出完成
                if pre.state != "running":
                    break
                _spin(0.05)
            self.assertEqual(pre.state, "ready")
            copy_path = pre.path
            self.assertTrue(os.path.isfile(copy_path))
            card.close(animate=False)
            del card, model
        _settle()
        self.assertFalse(os.path.exists(copy_path), "没被拖出去用过的预导出副本收起时要删掉")

    def test_toast_released_after_close(self):
        with objc.autorelease_pool():
            t = qa._Toast.alloc().init()
            t.present("已存到桌面")
            refs = [objc.WeakRef(t), objc.WeakRef(t.root)]
            _spin(0.45)
            t.close(animate=False)
            del t
        _settle()
        self.assertEqual([r() is not None for r in refs], [False, False])

    def test_pin_released_after_close(self):
        with objc.autorelease_pool():
            p = _ProbePin.alloc().init()
            p.present(self.png)
            refs = [objc.WeakRef(p), objc.WeakRef(p._view), objc.WeakRef(p._view._close)]
            p.on_hover(True)                         # 走一遍悬停：徽标定时器、关闭钮淡入
            p.close()
            del p
        _settle()
        self.assertEqual([r() is not None for r in refs], [False, False, False])
        self.assertEqual(_DELS, ["pin"])
        self.assertEqual(pin._PINS, [])


_KEYS = []


class _KeySink(NSResponder):
    """接在钉图视图后面的响应者：收到 = 钉图把没处理的键交给了 super（没吞）。"""

    def keyDown_(self, event):
        _KEYS.append(int(event.keyCode()))


class _KeyPin(pin._Pin):
    @objc.python_method
    def take_key(self):
        self.calls.append("take")

    @objc.python_method
    def release_key(self):
        self.calls.append("release")


@unittest.skipUnless(NSScreen.screens(), "需要窗口服务器（有屏幕的登录会话）")
class TestPinKeyboard(unittest.TestCase):
    """钉图只在「单击且没拖动」时拿键盘、移出就还、没处理的键不吞（2026-10-04 复核 MEDIUM-5）。
    这里只验证事件分派逻辑；键盘真正回到原前台 App 需解锁屏幕实测（见交付说明）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-pinkey-")
        self.png = str(Path(self.tmp.name) / "shot.png")
        Image.new("RGB", (200, 100), (20, 120, 220)).save(self.png)
        for p in (mock.patch.object(pin, "_animate", _instant),):
            p.start()
            self.addCleanup(p.stop)
        self.p = _KeyPin.alloc().init()
        self.p.calls = []
        self.p.present(self.png)
        self.view = self.p._view
        self.wn = self.p._panel.windowNumber()
        _KEYS.clear()

    def tearDown(self):
        self.p.close()
        self.tmp.cleanup()

    def _mouse(self, kind, clicks=1):
        return NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            kind, NSMakePoint(5, 5), 0, 0, self.wn, None, 0, clicks, 1.0)

    def _key(self, chars, code):
        return NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            10, NSMakePoint(0, 0), 0, 0, self.wn, None, chars, chars, False, code)

    def test_click_without_drag_takes_key(self):
        self.view.mouseDown_(self._mouse(1))
        self.view.mouseUp_(self._mouse(2))
        self.assertEqual(self.p.calls, ["take"])

    def test_drag_moves_window_without_taking_key(self):
        pts = iter([NSMakePoint(100, 100), NSMakePoint(130, 90), NSMakePoint(130, 90)])
        fake = mock.Mock()
        fake.mouseLocation.side_effect = lambda: next(pts)
        f0 = self.p._panel.frame().origin
        with mock.patch.object(pin, "NSEvent", fake):
            self.view.mouseDown_(self._mouse(1))
            self.view.mouseDragged_(self._mouse(6))
            self.view.mouseUp_(self._mouse(2))
        f1 = self.p._panel.frame().origin
        self.assertEqual((round(f1.x - f0.x), round(f1.y - f0.y)), (30, -10))
        self.assertEqual(self.p.calls, [], "拖动挪位置不该抢键盘")

    def test_mouse_exit_releases_key(self):
        self.p.on_hover(False)
        self.assertIn("release", self.p.calls)

    def test_unhandled_key_goes_to_super_and_releases(self):
        sink = _KeySink.alloc().init()
        self.view.setNextResponder_(sink)
        self.view.keyDown_(self._key("a", 0))
        self.assertEqual(_KEYS, [0], "没处理的键要交给 super，不能吞")
        self.assertEqual(self.p.calls, ["release"])

    def test_handled_keys_are_consumed(self):
        sink = _KeySink.alloc().init()
        self.view.setNextResponder_(sink)
        self.view.keyDown_(self._key("5", 23))                # 数字键调透明度
        self.assertAlmostEqual(self.p.alpha, 0.5)
        self.view.keyDown_(self._key("", 124))                # → 微移
        self.assertEqual(_KEYS, [])


class TestLongThumbSlice(unittest.TestCase):
    def test_top_slice_does_not_retain_parent(self):
        """长图缩略图只留顶部：结果是独立位图，不像 CGImageCreateWithImageInRect 那样保留父图。"""
        w, h = 440, 6000
        cs_ = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
        ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, 0, cs_, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 1, 1)                      # 底部蓝
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
        Quartz.CGContextSetRGBFillColor(ctx, 1, 0, 0, 1)                      # 顶部 100 行红
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, h - 100, w, 100))
        parent = Quartz.CGBitmapContextCreateImage(ctx)
        del ctx
        rc0 = Quartz.CFGetRetainCount(parent)
        top = qa._top_slice(Quartz, parent)
        gc.collect()
        expect_h = int(round(w * qa.THUMB_MAX_H / qa.THUMB_W))
        self.assertEqual((Quartz.CGImageGetWidth(top), Quartz.CGImageGetHeight(top)), (w, expect_h))
        self.assertEqual(Quartz.CFGetRetainCount(parent), rc0, "结果不该再引用父图")
        # 内容确实是顶部：第一行是红的
        buf = bytearray(4)
        c1 = Quartz.CGBitmapContextCreate(buf, 1, 1, 8, 4, cs_, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextDrawImage(c1, Quartz.CGRectMake(0, -(expect_h - 1), 1, expect_h), top)
        self.assertGreater(buf[0], 200)
        self.assertLess(buf[2], 50)

    def test_short_image_untouched(self):
        cs_ = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
        ctx = Quartz.CGBitmapContextCreate(None, 440, 100, 8, 0, cs_, Quartz.kCGImageAlphaPremultipliedLast)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        self.assertIs(qa._top_slice(Quartz, img), img)


class _Scr:
    """坏的冻结屏（frame 不是 4 元组）：让覆盖层在主线程建窗时抛异常。"""
    frame = (0.0, 0.0)
    image = None
    sx = sy = 1.0


class TestAreaSessionRelease(unittest.TestCase):
    def test_show_failure_releases_session_and_frozen_screens(self):
        scr = _Scr()
        wr = weakref.ref(scr)
        live_before = list(ca._LIVE)
        with mock.patch.object(ca, "freeze_screens", return_value=[scr]), \
                mock.patch.object(ca, "snapshot_windows", return_value=[]):
            del scr
            with self.assertRaises(ValueError):
                ca.capture_interactive("region", timeout=5)
        gc.collect()
        self.assertEqual(ca._LIVE, live_before, "建窗失败的会话不能留在 _LIVE")
        self.assertIsNone(wr(), "冻结图跟着失败的会话一直活着")
        self.assertTrue(ca._BUSY.acquire(blocking=False), "失败后要放开截图槽")
        ca._BUSY.release()

    @unittest.skipUnless(NSScreen.screens(), "需要窗口服务器（有屏幕的登录会话）")
    def test_cancelled_session_is_released(self):
        cs_ = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
        ctx = Quartz.CGBitmapContextCreate(None, 16, 16, 8, 0, cs_, Quartz.kCGImageAlphaPremultipliedLast)
        img = Quartz.CGBitmapContextCreateImage(ctx)
        got = []
        with objc.autorelease_pool():
            frozen = ca.FrozenScreen(0, (0.0, 0.0, 8.0, 8.0), img)
            s = ca.ShotboxAreaSession.alloc().init().setup(
                "region", [frozen], [], got.append, show=False)
            s.show()
            refs = [objc.WeakRef(s), objc.WeakRef(s.views[0]), objc.WeakRef(s.panels[0])]
            s.cancel()
            del s, frozen
        _settle()
        self.assertEqual(got, [None])
        self.assertEqual([r() is not None for r in refs], [False, False, False])


if __name__ == "__main__":
    unittest.main()
