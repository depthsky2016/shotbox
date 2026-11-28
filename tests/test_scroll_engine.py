# -*- coding: utf-8 -*-
"""滚动截图引擎（shotbox/scroll_engine.py）无头验收。

覆盖 0.9.3 重做方案 §四 验收标准第 1 条要求的四类：
① BGRA→RGB 位图转换（含 bytesPerRow 行对齐 padding）；
② 静态带（固定表头 + 固定底栏）检测与画布重建后表头恰好一次；
③ 自动滚状态机：稳定等待 / 到边判定 / 跟丢降步 / 跟丢不再切手动 / 画布上限；
④ 灰度降采样性能（1400×900 pt Retina 帧 ≤ 25 ms）；
⑤ 09-08 复核补：会话结束必还原鼠标（不论结束时是不是 auto）、持续动画的墙钟兜底、
   中途连续取帧失败的硬底。
⑥ 2026-10-14 画布定位重做：上滚接顶 / 上下来回零重复 / 回弹静默 / 局部变化静默 /
   gap 两帧后上报且接上即恢复 / 自动模式方向自探 / 中途授权切自动 / 上滚时固定表头只一份 /
   帧源排除自家 PID（注入假窗口列表）。

这一层正是 0.8.4 那轮缺的：当时 stitch 引擎 18/18 全绿，但测的全是
「帧给对了能不能拼对」，从没测过「帧给不给得上」。本文件全部用合成帧源，
不碰屏幕、不碰 AppKit，可在任何环境重复执行。
"""
from __future__ import annotations

import os
import sys
import time
import threading
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import scroll_engine as se  # noqa: E402
from shotbox import stitch  # noqa: E402


# ============ 合成素材 ============
def make_page(height, width=480, seed=7):
    """合成一张「有行号纹理」的长页：每 24 px 一条长度唯一的横杠，可逐像素校验拼接。"""
    rng = np.random.default_rng(seed)
    page = np.full((height, width, 3), 250, dtype=np.uint8)
    for i in range(0, height, 24):
        n = (i // 24) % 29 + 3
        # 每条「行」填独立随机噪声而不是纯色：纯色 + 固定行距会让页面严格周期化，
        # 任何整周期的错位都能拿到同样高的 NCC —— 那是合成素材的退化，不是引擎的问题。
        page[i:i + 10, 20:20 + n * 14] = rng.integers(0, 120, size=(10, n * 14, 3))
    noise = rng.integers(0, 6, size=page.shape)
    return np.clip(page.astype(np.int16) + noise, 0, 255).astype(np.uint8)


class FakePage:
    """可注入的合成帧源 + 滚动器：滚动只改偏移量，grab 切一屏出来。

    settle_blanks：模拟浏览器平滑滚动时的「重绘中途帧」——滚完立刻截会拿到一张
    与前后都对不上的帧。稳定等待做对了就应该把它跳过去。
    overshoot：每步实际位移 = 请求步长 × 该倍数，用来制造「无重叠 → miss」。
    """

    def __init__(self, page, view_h, settle_blanks=0, overshoot=1.0, start_off=0):
        self.page = page
        self.view_h = int(view_h)
        self.max_off = max(0, page.shape[0] - self.view_h)
        self.off = min(self.max_off, int(start_off))
        self.settle_blanks = int(settle_blanks)
        self.overshoot = float(overshoot)
        self._pending_blank = 0
        self.steps = []

    # —— FrameSource ——
    def grab(self):
        if self._pending_blank > 0:
            self._pending_blank -= 1
            return np.full((self.view_h, self.page.shape[1], 3), 255, dtype=np.uint8)
        return self.view()

    def view(self):
        return self.page[self.off:self.off + self.view_h].copy()

    def close(self):
        pass

    # —— Scroller ——
    def available(self):
        return True

    def request_access(self):
        return True

    def prepare(self):
        pass

    def restore(self):
        pass

    def scroll(self, px):
        self.steps.append(int(px))
        self.off = max(0, min(self.max_off, self.off + int(px * self.overshoot)))
        self._pending_blank = self.settle_blanks


class RestoreCountingPage(FakePage):
    """记录 prepare/restore 调用次数的合成页（鼠标还原契约的探针）。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.prepared = 0
        self.restores = 0

    def prepare(self):
        self.prepared += 1

    def restore(self):
        self.restores += 1


class AnimatedStuckPage:
    """已经到底、滚不动，但区域里有动效（闪烁光标 / 进度条）的页面。

    每帧都变 → `frame_mad` 恒大于 IDLE_MAD，`idle` 永不成立、bottom_streak 不增；
    内容又没位移 → 每帧都判 miss。这正是「自动滚无限自旋」的现场。
    """

    def __init__(self, view_h=300, width=480):
        self.base = make_page(view_h, width=width, seed=31)
        self.view_h = int(view_h)
        self.tick = 0
        self.steps = []

    def grab(self):
        self.tick += 1
        f = self.base.copy()
        rng = np.random.default_rng(self.tick)
        f[20:90] = rng.integers(0, 255, size=(70, f.shape[1], 3), dtype=np.uint8)
        return f

    def close(self):
        pass

    def available(self):
        return True

    def request_access(self):
        return True

    def prepare(self):
        pass

    def restore(self):
        pass

    def scroll(self, px):
        self.steps.append(int(px))      # 事件投出去了，页面就是不动


class FullyAnimatedPage(AnimatedStuckPage):
    """整块区域都在变（视频 / 大面积动效）、滚轮又不起作用：每帧都接不上（gap），
    「画面没动」的计数永远不增 —— 只有墙钟兜底能让自动滚停下来。"""

    def grab(self):
        self.tick += 1
        rng = np.random.default_rng(1000 + self.tick)
        return rng.integers(0, 255, size=self.base.shape, dtype=np.uint8)


class DyingSource:
    """前 alive 帧正常，之后永远返回 None（权限被收回 / 显示器被拔掉）。"""

    def __init__(self, frame, alive=3):
        self.frame = frame
        self.alive = int(alive)
        self.grabs = 0

    def grab(self):
        self.grabs += 1
        return self.frame.copy() if self.grabs <= self.alive else None

    def close(self):
        pass


class FlakySource(FakePage):
    """每 drop_every 次丢一帧的合成源：偶发失败不该被当成「画面这条路断了」。"""

    def __init__(self, page, view_h, drop_every=3, **kw):
        super().__init__(page, view_h, **kw)
        self.drop_every = int(drop_every)
        self.grabs = 0

    def grab(self):
        self.grabs += 1
        if self.drop_every and self.grabs % self.drop_every == 0:
            return None
        return super().grab()


def run_session(source, scroller=None, guard=4000, **kw):
    """跑完一次会话。guard：手动模式没有自然终点（真机靠用户点「完成」），
    测试里用 sleep 计数兜底，防止断言失败时整个测试挂死。"""
    stop = kw.pop("stop", None) or threading.Event()
    n = {"i": 0}

    def _sleep(_s):
        n["i"] += 1
        if n["i"] > guard:
            stop.set()
    kw.setdefault("sleep_fn", _sleep)
    kw.setdefault("settle_ms", 50)
    kw.setdefault("poll_ms", 0)
    sess = se.ScrollCaptureSession(source, scroller=scroller, stop=stop, **kw)
    sess.run()
    return sess


# ============ ① 位图转换 ============
class TestBGRA(unittest.TestCase):
    def test_channel_order_and_row_padding(self):
        h, w = 5, 3
        bpr = w * 4 + 8                      # 每行 8 字节 padding（CG 常见行对齐）
        buf = bytearray(h * bpr)
        for y in range(h):
            for x in range(w):
                o = y * bpr + x * 4
                buf[o + 0] = 10 + x          # B
                buf[o + 1] = 50 + y          # G
                buf[o + 2] = 90 + x + y      # R
                buf[o + 3] = 255             # A
            for k in range(w * 4, bpr):
                buf[y * bpr + k] = 0xEE      # padding：必须被裁掉
        rgb = se.bgra_to_rgb(bytes(buf), w, h, bpr)
        self.assertEqual(rgb.shape, (h, w, 3))
        for y in range(h):
            for x in range(w):
                self.assertEqual(tuple(rgb[y, x]), (90 + x + y, 50 + y, 10 + x))
        self.assertTrue(rgb.flags["C_CONTIGUOUS"])

    def test_default_bytes_per_row(self):
        h, w = 4, 6
        arr = np.zeros((h, w, 4), dtype=np.uint8)
        arr[..., 0] = 1; arr[..., 1] = 2; arr[..., 2] = 3; arr[..., 3] = 255
        rgb = se.bgra_to_rgb(arr.tobytes(), w, h)
        self.assertTrue((rgb[..., 0] == 3).all())   # R
        self.assertTrue((rgb[..., 1] == 2).all())   # G
        self.assertTrue((rgb[..., 2] == 1).all())   # B


# ============ ④ 灰度降采样：等价性 + 性能 ============
class TestGraySmall(unittest.TestCase):
    def test_shape_and_ratio_self_consistent(self):
        arr = make_page(900, width=1400)
        fast, r_fast = se.gray_small_fast(arr)
        self.assertEqual(fast.dtype, np.float32)
        self.assertLess(abs(fast.shape[1] - 480), 130)     # 与 stitch 的 480 同量级
        self.assertAlmostEqual(r_fast, arr.shape[0] / fast.shape[0], places=6)

    def test_same_scroll_verdict_as_stitch_gray_small(self):
        """等价性看的是**判定结果**，不是像素：同一对帧，两种降采样解出的滚动量必须一致。

        这才是「不改引擎判定语义」的真判据 —— 块均值和双三次的高频差异随便有多大，
        只要 find_scroll_v2 解出同一个 s，快速路径就是安全替换。
        """
        page = make_page(2400, width=1400, seed=31)
        for shift in (120, 260, 480):
            a, b = page[0:900], page[shift:shift + 900]
            sa, ra = se.gray_small_fast(a)
            sb, _ = se.gray_small_fast(b)
            fa, fb = se.gray_full(a), se.gray_full(b)
            s_fast, conf_fast, sf_fast = stitch.find_scroll_v2(sa, sb, prev_full=fa, next_full=fb)
            ga, rg = stitch._gray_small(a)
            gb, _ = stitch._gray_small(b)
            s_ref, conf_ref, sf_ref = stitch.find_scroll_v2(ga, gb, prev_full=fa, next_full=fb)
            px_fast = sf_fast if sf_fast else s_fast * ra
            px_ref = sf_ref if sf_ref else s_ref * rg
            self.assertNotEqual(conf_fast, "miss", "快速路径在 shift=%d 上判了 miss" % shift)
            self.assertNotEqual(conf_ref, "miss")
            self.assertLess(abs(px_fast - shift), 4, "快速路径解出 %.1f，真值 %d" % (px_fast, shift))
            self.assertLess(abs(px_fast - px_ref), 4,
                            "快慢两条路径结论不一致：%.1f vs %.1f" % (px_fast, px_ref))

    def test_perf_under_25ms_on_retina_frame(self):
        """1400×900 pt 的 Retina 帧 = 2800×1800 px：单帧降采样必须 ≤ 25 ms。

        采样线程要跑到 20 fps，单帧总预算 60 ms（截帧 ~25 ms + 转换），
        降采样超过 25 ms 就再也回不到「用户怎么滚都跟得上」。
        """
        arr = make_page(1800, width=2800)
        se.gray_small_fast(arr)              # 预热（首次会带 numpy 内部分配）
        ts = []
        for _ in range(7):
            t0 = time.perf_counter()
            se.gray_small_fast(arr)
            ts.append((time.perf_counter() - t0) * 1000)
        median = sorted(ts)[len(ts) // 2]
        self.assertLess(median, 25.0, "gray_small_fast 中位耗时 %.1f ms > 25 ms" % median)


# ============ ② 静态带（固定表头 / 底栏）============
HEADER_RGB = (200, 30, 30)
FOOTER_RGB = (30, 80, 200)


def _chrome_band(h, w, base, seed):
    """造一条「每行都独一无二」的 chrome 带：这样数它在结果里出现几次是逐像素精确的，
    不靠颜色近似阈值（近似阈值会被正文里的深色横杠误命中）。"""
    band = np.zeros((h, w, 3), dtype=np.uint8)
    for i in range(h):
        band[i] = (base[0] - i, base[1] + i, (base[2] + i * 3) % 256)
    band[:, ::5] = (255, 255, 255)
    return band


class ChromePage(FakePage):
    """带固定表头 + 固定底栏的页面：滚动只动中间内容带。"""

    def __init__(self, page, view_h, header_h=40, footer_h=30, **kw):
        self.header = _chrome_band(header_h, page.shape[1], HEADER_RGB, 1)
        self.footer = _chrome_band(footer_h, page.shape[1], FOOTER_RGB, 2)
        super().__init__(page, view_h, **kw)
        self.max_off = max(0, page.shape[0] - self.view_h)

    def view(self):
        content = self.page[self.off:self.off + self.view_h]
        return np.vstack([self.header, content, self.footer])


def count_exact_rows(img, row):
    """整幅图里与给定行**逐像素完全相同**的行数。"""
    return int((img == row[None, :, :]).all(axis=(1, 2)).sum())


class TestStaticBand(unittest.TestCase):
    def test_static_rows_reports_top_and_bottom(self):
        a = np.zeros((100, 40), dtype=np.float32)
        b = np.zeros((100, 40), dtype=np.float32)
        rng = np.random.default_rng(3)
        mid = rng.random((100, 40)).astype(np.float32) * 100
        a[10:90] = mid[10:90]
        b[10:90] = mid[10:90][::-1]              # 中间「滚动了」
        top, bot = se.static_rows(a, b)
        self.assertEqual(top, 10)
        self.assertEqual(bot, 10)

    def test_static_rows_ignores_frame_that_did_not_move(self):
        a = np.zeros((50, 10), dtype=np.float32)
        self.assertEqual(se.static_rows(a, a.copy()), (0, 0))

    def test_chrome_cropped_and_header_appears_exactly_once(self):
        page = make_page(1600, width=480, seed=11)
        src = ChromePage(page, view_h=240, header_h=40, footer_h=30)
        sess = run_session(src, scroller=src, view_h_px=240 + 70, auto=True)
        self.assertEqual(sess.crop, (40, 30), "固定表头/底栏没有被识别出来")
        out = sess.result()
        self.assertIsNotNone(out)
        # 表头在最上、底栏在最下，**各只出现一次**（不裁的话会每帧堆一遍）
        self.assertTrue(np.array_equal(out[:40], src.header), "结果顶部不是那一份固定表头")
        self.assertTrue(np.array_equal(out[-30:], src.footer), "结果底部不是那一份固定底栏")
        self.assertEqual(count_exact_rows(out, src.header[3]), 1, "固定表头出现了不止一次")
        self.assertEqual(count_exact_rows(out, src.footer[3]), 1, "固定底栏出现了不止一次")
        # 内容带完整还原：表头之后、底栏之前的部分应与原页逐像素一致
        body = out[40:out.shape[0] - 30]
        self.assertEqual(body.shape[0], page.shape[0])
        self.assertTrue(np.array_equal(body, page), "裁掉 chrome 后的内容带没有逐像素还原")

    def test_no_chrome_page_is_not_cropped(self):
        page = make_page(1200, width=480, seed=5)
        src = FakePage(page, view_h=300)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertEqual(sess.crop, (0, 0))
        self.assertTrue(np.array_equal(sess.result(), page))


# ============ ③ 自动滚状态机 ============
class TestAutoScrollStateMachine(unittest.TestCase):
    def test_bottom_detected_and_page_reconstructed(self):
        page = make_page(2400, width=480, seed=7)
        src = FakePage(page, view_h=300)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertEqual(sess.status, "edge")
        self.assertEqual(sess.miss_total, 0)
        out = sess.result()
        self.assertEqual(out.shape, page.shape)
        self.assertTrue(np.array_equal(out, page), "自动滚到底后长图与原页不一致")

    def test_settle_skips_mid_repaint_frames(self):
        """滚一步后立刻截会拿到重绘中途帧；稳定等待必须把它跳过去，且不产生 miss。"""
        page = make_page(1800, width=480, seed=9)
        src = FakePage(page, view_h=300, settle_blanks=1)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True, settle_ms=200)
        self.assertEqual(sess.miss_total, 0, "稳定等待没生效：重绘中途帧被当成有效帧喂进引擎")
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_settle_returns_the_stable_frame_not_the_first_grab(self):
        """稳定等待单测：帧序列「重绘中途帧 → 稳定帧 → 稳定帧」必须返回稳定帧。"""
        page = make_page(900, width=480, seed=9)
        stable = page[100:400]
        mid = np.full_like(stable, 255)
        src = se.ArrayFrameSource([mid, stable, stable, stable])
        sess = se.ScrollCaptureSession(src, view_h_px=300, auto=False,
                                       sleep_fn=lambda s: None, settle_ms=500, poll_ms=0)
        got = sess._settle()
        self.assertTrue(np.array_equal(got, stable), "稳定等待返回了重绘中途帧")
        self.assertGreaterEqual(src.grabs, 3)

    def test_miss_halves_step_once(self):
        page = make_page(3000, width=480, seed=13)
        src = FakePage(page, view_h=300, overshoot=6.0)   # 每步冲出 6 倍 → 无重叠
        stop = threading.Event()
        calls = {"n": 0}

        def fake_sleep(_s):
            calls["n"] += 1
            if calls["n"] > 300:
                stop.set()
        sess = se.ScrollCaptureSession(src, scroller=src, view_h_px=300, auto=True,
                                       stop=stop, sleep_fn=fake_sleep, settle_ms=50, poll_ms=0)
        step0 = sess.step_px
        sess.run()
        self.assertGreater(sess.miss_total, 0)
        self.assertLessEqual(sess.step_px, step0 * 0.55, "miss 之后步长没有减半")
        self.assertGreaterEqual(sess.step_px, sess.min_step_px)

    def test_overshoot_gaps_reported_without_switching_to_manual(self):
        """10-14 改语义：跟丢（gap）不再「3 次切手动」—— 画面在动只是没接上，
        自动滚继续（步长减半一次），由 gap 状态告诉用户；auto_failed 只留给「事件投不出去」。"""
        page = make_page(3000, width=480, seed=13)
        src = FakePage(page, view_h=300, overshoot=6.0)
        stop = threading.Event()
        calls = {"n": 0}
        seen = []

        def fake_sleep(_s):
            calls["n"] += 1
            if calls["n"] > 300:
                stop.set()
        sess = se.ScrollCaptureSession(src, scroller=src, view_h_px=300, auto=True,
                                       stop=stop, sleep_fn=fake_sleep, settle_ms=50, poll_ms=0,
                                       on_status=seen.append)
        sess.run()
        self.assertIn("gap", seen, "连续接不上没有上报 gap")
        self.assertNotIn("auto_failed", seen, "跟丢不该被说成「自动滚不动」")
        self.assertEqual(sess.mode, "auto")
        self.assertEqual(sess.status, "edge", "滚到页底后应按到边收尾")
        self.assertGreater(len(src.steps), 0)

    def test_no_post_event_access_falls_back_to_manual(self):
        page = make_page(900, width=480, seed=3)
        src = FakePage(page, view_h=300)
        blocked = se.CallbackScroller(lambda px: None, available=False)
        stop = threading.Event()
        calls = {"n": 0}

        def fake_sleep(_s):
            calls["n"] += 1
            if calls["n"] > 20:
                stop.set()
        sess = se.ScrollCaptureSession(src, scroller=blocked, view_h_px=300, auto=True,
                                       stop=stop, sleep_fn=fake_sleep, settle_ms=10, poll_ms=0)
        sess.run()
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(blocked.steps, [], "没有辅助功能权限时不该真的去投事件")

    def test_canvas_height_cap(self):
        page = make_page(4000, width=480, seed=17)
        src = FakePage(page, view_h=300)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True, max_canvas_px=1200)
        self.assertEqual(sess.status, "full")
        self.assertLess(sess.canvas_h, 1200 + 300)

    def test_manual_mode_follows_user_scrolling(self):
        """手动模式：用户自己滚（这里由 fake sleep 驱动），20 fps 采样应逐帧接上。"""
        page = make_page(1800, width=480, seed=21)
        src = FakePage(page, view_h=300)
        stop = threading.Event()
        state = {"n": 0}

        def fake_sleep(_s):
            state["n"] += 1
            if src.off >= src.max_off:
                stop.set()
                return
            src.off = min(src.max_off, src.off + 120)     # 模拟人手匀速滚
        sess = se.ScrollCaptureSession(src, scroller=None, view_h_px=300, auto=False,
                                       stop=stop, sleep_fn=fake_sleep)
        sess.run()
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(sess.miss_total, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    # ———— 09-08 代码复核修复 ————
    def test_scroller_restored_even_when_session_ends_in_manual(self):
        """MEDIUM①：连续 miss 自动降级手动后结束会话，鼠标同样必须还原。

        旧实现 `if self.mode == "auto" and ...: restore()` —— 只要中途切过手动
        （自动降级，或用户点 ■），鼠标就永远停在选区中心。
        10-14：降级路径改为「两个方向都滚不动 → not_scrollable 切手动」。
        """
        page = make_page(300, width=480, seed=13)
        src = RestoreCountingPage(page, view_h=300)     # 页高 = 视口：上下都滚不动
        stop = threading.Event()
        n = {"i": 0}

        def fake_sleep(_s):
            n["i"] += 1
            if n["i"] > 300:
                stop.set()
        sess = se.ScrollCaptureSession(src, scroller=src, view_h_px=300, auto=True,
                                       stop=stop, sleep_fn=fake_sleep, settle_ms=50, poll_ms=0)
        sess.run()
        self.assertEqual(sess.mode, "manual", "前提没成立：会话没有降级到手动")
        self.assertEqual(sess.status, "not_scrollable")
        self.assertEqual(src.prepared, 1)
        self.assertEqual(src.restores, 1, "以手动模式收场的会话没有还原鼠标位置")

    def _fully_animated_run(self, **kw):
        src = FullyAnimatedPage(view_h=300)
        stop = threading.Event()
        t = {"v": 0.0}
        n = {"i": 0}

        def fake_sleep(_s):
            t["v"] += 2.5                      # 每次 sleep 推进 2.5 s（墙钟阈值 4 s）
            n["i"] += 1
            if n["i"] > 40:
                stop.set()
        seen, marks = [], {}

        def on_status(st):
            seen.append(st)
            if st in ("bottom_uncertain", "auto_failed"):
                marks.setdefault("steps", len(src.steps))
        # poll_ms>0：稳定等待每轮都会 sleep 一次 —— 假时钟就是靠它推进的
        sess = se.ScrollCaptureSession(src, scroller=src, view_h_px=300, auto=True,
                                       stop=stop, clock=lambda: t["v"], sleep_fn=fake_sleep,
                                       settle_ms=50, poll_ms=10,
                                       on_status=on_status, **kw)
        sess.run()
        return sess, src, seen, marks

    def test_fully_animated_region_gives_up_after_gap_retries(self):
        """10-15 闭环节奏：整块都在变（视频 / 大面积动效）= 每帧都接不上 → 反向半步重试
        GAP_RETRIES 次仍 gap → 切手动 + auto_failed，之后不再投滚轮事件。"""
        sess, src, seen, marks = self._fully_animated_run(stall_seconds=0)   # 只看 gap 重试
        self.assertIn("auto_failed", seen)
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(marks["steps"], len(src.steps), "判定之后仍在继续投滚轮事件")
        self.assertEqual(len(src.steps), 1 + se.GAP_RETRIES, "前进一步 + 每次重试一步：%r" % src.steps)
        self.assertTrue(all(x < 0 for x in src.steps[1:]), "重试应当反向滚：%r" % src.steps)

    def test_wallclock_stall_marks_bottom_uncertain_and_stops_autoscroll(self):
        """MEDIUM③：画面一直在变却始终接不上时，画布连续 4 s 零净增长 = 墙钟兜底。
        10-15 起 gap 重试 2 次就切手动；这里把重试放到很大，单独验证墙钟兜底本身仍在、
        且在每一步（含重试步）开头都会被检查。"""
        sess, src, seen, marks = self._fully_animated_run(gap_retries=1000, stall_seconds=4.0)
        self.assertIn("bottom_uncertain", seen, "画布 4 s 零增长没有判「可能已到底」")
        self.assertNotIn("auto_failed", seen)
        self.assertEqual(sess.mode, "manual", "判定后没有停止自动滚")
        self.assertEqual(marks["steps"], len(src.steps),
                         "判定之后仍在继续投滚轮事件（自动滚没停）")
        self.assertGreater(len(src.steps), 0, "前提没成立：一步都没自动滚过")

    def test_animated_stuck_page_is_not_scrollable_and_stops_autoscroll(self):
        """局部动效 + 滚不动（原墙钟兜底的现场）：10-14 起帧能定位到原位 = 「没动」，
        方向自探两步就判 not_scrollable 切手动，不再空转 4 s。"""
        src = AnimatedStuckPage(view_h=300)
        seen, marks = [], {}

        def on_status(st):
            seen.append(st)
            if st == "not_scrollable":
                marks["steps"] = len(src.steps)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True, guard=60,
                           on_status=on_status)
        self.assertIn("not_scrollable", seen)
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(marks.get("steps"), len(src.steps), "判定之后仍在继续投滚轮事件")
        self.assertEqual(len(src.steps), 2, "方向自探应只各试一步：%r" % src.steps)
        self.assertEqual(sess.gaps, 0, "局部动效被当成了跳段")

    def test_stall_guard_does_not_fire_during_normal_capture(self):
        """墙钟兜底不能误伤正常自动滚：每步都在长画布，计时器要被不断重置。"""
        page = make_page(2400, width=480, seed=7)
        src = FakePage(page, view_h=300, settle_blanks=1)   # 每步都要等一次重绘 → 时钟推进
        t = {"v": 0.0}
        seen = []
        sess = run_session(src, scroller=src, view_h_px=300, auto=True,
                           clock=lambda: t["v"], poll_ms=10,
                           # 10-15 闭环节奏：每步至少「最短等待 + 一次采样」两次 sleep，
                           # 每次推进 1.5 s → 每步 3 s，仍小于 4 s 阈值、全程远超阈值
                           sleep_fn=lambda _s: t.__setitem__("v", t["v"] + 1.5),
                           stall_seconds=4.0, on_status=seen.append)
        self.assertGreater(t["v"], 4.0, "前提没成立：假时钟没走过阈值")
        self.assertNotIn("bottom_uncertain", seen)
        self.assertEqual(sess.status, "edge")
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_persistent_grab_failure_ends_sampling_with_error(self):
        """MEDIUM④：中途权限被收回 / 外接屏被拔 → grab 一直返回 None。
        旧实现只有首帧失败才判 error，中途失败在原地无限重试假死。"""
        page = make_page(900, width=480, seed=4)
        src = DyingSource(page[:300], alive=3)
        stop = threading.Event()
        n = {"i": 0}

        def fake_sleep(_s):
            n["i"] += 1
            if n["i"] > 500:
                stop.set()
        seen = []
        sess = se.ScrollCaptureSession(src, scroller=None, view_h_px=300, auto=False,
                                       stop=stop, sleep_fn=fake_sleep, on_status=seen.append)
        sess.run()
        self.assertEqual(sess.status, "error", "连续取帧失败没有判 error")
        self.assertIn("error", seen)
        self.assertGreaterEqual(sess.grab_fail_streak, se.GRAB_FAIL_MAX)
        self.assertFalse(stop.is_set(), "是被 sleep 兜底停掉的，不是引擎自己收的摊")
        # 硬底生效：失败后最多再取 max_grab_fail 次就收摊，不是无限重试
        self.assertLessEqual(src.grabs, 3 + se.GRAB_FAIL_MAX + 2)

    def test_transient_grab_failure_does_not_kill_the_session(self):
        """偶发丢帧（窗口切换的一瞬）不能被当成权限没了：streak 要被成功的一帧清零。"""
        page = make_page(1200, width=480, seed=8)
        src = FlakySource(page, view_h=300, drop_every=3)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertNotEqual(sess.status, "error")
        self.assertEqual(sess.grab_fail_streak, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_stats_shape(self):
        page = make_page(900, width=480, seed=2)
        src = FakePage(page, view_h=300)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        st = sess.stats()
        for k in ("screens", "segments", "frames_used", "frames_grabbed",
                  "miss", "canvas_h", "elapsed", "fps", "status", "mode", "crop",
                  "direction", "gaps", "covered", "local_changes", "fps_processed", "access"):
            self.assertIn(k, st)
        self.assertEqual(st["miss"], st["gaps"])
        self.assertEqual(st["direction"], "down")
        self.assertEqual(st["access"], "granted")




# ============ ⑦ 10-15 自动滚闭环节奏（卡 E：「自动截图的速度太快了，根本截不全」）============
class SlowRenderPage(FakePage):
    """慢渲染页：投滚轮后 delay_s 内画面一点不变（平滑滚动还没开始 / 应用还没重绘），
    之后用 anim_s 平滑滚到目标位置（中途帧是真实的中间位置）。时钟与会话共用同一个假时钟。

    gain：应用把滚轮放大 / 缩小的倍数（实际位移 = 请求 × gain），测步长自适应。"""

    def __init__(self, page, view_h, clock, delay_s=0.15, anim_s=0.10, gain=1.0, **kw):
        super().__init__(page, view_h, **kw)
        self.clock = clock
        self.delay_s = float(delay_s)
        self.anim_s = float(anim_s)
        self.gain = float(gain)
        self.from_off = self.off
        self.to_off = self.off
        self.t_scroll = -1e9
        self.moves = []

    def _settle_now(self):
        now = self.clock()
        dt = now - self.t_scroll - self.delay_s
        if dt <= 0:
            self.off = self.from_off
        elif dt >= self.anim_s:
            self.off = self.to_off
        else:
            self.off = int(round(self.from_off + (self.to_off - self.from_off) * dt / self.anim_s))

    def grab(self):
        self._settle_now()
        return self.view()

    def scroll(self, px):
        self._settle_now()
        self.steps.append(int(px))
        self.from_off = self.off
        self.to_off = max(0, min(self.max_off, self.off + int(round(px * self.gain))))
        self.moves.append(self.to_off - self.from_off)
        self.t_scroll = self.clock()


def run_clocked(src_factory, **kw):
    """共用假时钟跑一次自动会话：sleep 推进时钟（poll 50 ms 即真实节奏的虚拟版）。"""
    t = {"v": 0.0}
    clock = lambda: t["v"]          # noqa: E731
    src = src_factory(clock)
    stop = kw.pop("stop", None) or threading.Event()
    n = {"i": 0}

    def fake_sleep(sec):
        t["v"] += sec
        n["i"] += 1
        if n["i"] > 20000:
            stop.set()
    seen = []
    kw.setdefault("on_status", seen.append)
    sess = se.ScrollCaptureSession(src, scroller=src, auto=True, stop=stop, clock=clock,
                                   sleep_fn=fake_sleep, **kw)
    sess.run()
    return sess, src, seen, t["v"]


class TestClosedLoopPacing(unittest.TestCase):
    def test_slow_render_page_is_captured_completely(self):
        """滚轮后 150 ms 才开始画、再 100 ms 平滑滚完：旧节奏（30 ms 就判稳）在这里第一步就
        连判两次「没动」当到底；新节奏不早停、不 gap、长图逐像素等于原页（200 行齐全）。"""
        page = make_page(200 * 24, width=480, seed=71)       # 200 「行」，每行 24 px
        sess, src, seen, el = run_clocked(
            lambda c: SlowRenderPage(page, 300, c, delay_s=0.15, anim_s=0.10), view_h_px=300)
        self.assertEqual(sess.status, "edge")
        self.assertEqual(sess.gaps, 0, "慢渲染页出现了 gap")
        self.assertNotIn("gap", seen)
        self.assertEqual(src.off, src.max_off, "没滚到页底就收尾了（提前 edge）")
        self.assertTrue(np.array_equal(sess.result(), page), "长图与原页不一致（缺行 / 重复）")

    def test_render_slower_than_settle_waits_for_new_content(self):
        """滚轮后 400 ms 才画（判稳先看到两帧旧画面 = 「没动」）：不能当成到边，
        要继续等到累计 600 ms 内新内容出现再接着滚。"""
        page = make_page(2400, width=480, seed=73)
        sess, src, seen, el = run_clocked(
            lambda c: SlowRenderPage(page, 300, c, delay_s=0.40, anim_s=0.05), view_h_px=300)
        self.assertEqual(sess.status, "edge")
        self.assertEqual(src.off, src.max_off)
        self.assertEqual(sess.gaps, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_edge_needs_two_candidates_and_hold_time(self):
        """到边判定：连续 2 次「没有新内容」候选、且从第一次候选那步起 ≥ 1.2 s 才 edge。"""
        page = make_page(900, width=480, seed=75)
        marks = {}

        def on_status(st):
            if st == "edge":
                marks["t"] = holder["clock"]()
        holder = {}

        def factory(c):
            holder["clock"] = c
            return SlowRenderPage(page, 300, c, delay_s=0.0, anim_s=0.0)
        sess, src, seen, el = run_clocked(factory, view_h_px=300, on_status=on_status)
        self.assertEqual(sess.status, "edge")
        # 到底之后多投的步数 = 2 次候选
        n_after = len([m for m in src.moves if m == 0])
        self.assertEqual(n_after, 2, "到边候选次数不对：moves=%r" % src.moves)
        self.assertGreaterEqual(sess.edge_streak, 2)

    def test_ten_screens_within_7s_virtual(self):
        """十屏（3000 px / 300 px）即时渲染页：闭环节奏的虚拟耗时 ≤ 7 s（完整优先于快）。"""
        page = make_page(3000, width=480, seed=77)
        sess, src, seen, el = run_clocked(
            lambda c: SlowRenderPage(page, 300, c, delay_s=0.0, anim_s=0.0), view_h_px=300)
        self.assertEqual(sess.status, "edge")
        self.assertTrue(np.array_equal(sess.result(), page))
        self.assertLessEqual(el, 7.0, "十屏虚拟耗时 %.2f s 超过 7 s" % el)

    def test_step_adapts_to_actual_scroll_gain(self):
        """应用把滚轮放大 1.6 倍（请求 55% 实际 88%，重叠只剩 12%）：下一步按实际位移缩步，
        之后每步实际位移 ≤ 内容高的 65%（重叠 ≥ 35%）；缩小 0.5 倍时步长不超上限 55%。"""
        page = make_page(4800, width=480, seed=79)
        sess, src, seen, el = run_clocked(
            lambda c: SlowRenderPage(page, 300, c, delay_s=0.0, anim_s=0.0, gain=1.6),
            view_h_px=300)
        self.assertEqual(sess.status, "edge")
        self.assertTrue(np.array_equal(sess.result(), page))
        fwd = [m for m in src.moves if m > 0]
        self.assertGreater(fwd[0], 0.65 * 300, "前提没成立：第一步重叠本来就够")
        self.assertTrue(all(m <= 0.65 * 300 + 2 for m in fwd[1:-1]),
                        "自适应后实际位移仍超过 65%%：%r" % fwd)
        sess2, src2, _, _ = run_clocked(
            lambda c: SlowRenderPage(page[:1500], 300, c, delay_s=0.0, anim_s=0.0, gain=0.5),
            view_h_px=300)
        self.assertTrue(all(abs(x) <= sess2.max_step_px for x in src2.steps))
        self.assertEqual(sess2.max_step_px, int(300 * se.STEP_MAX_FRAC))
        self.assertTrue(np.array_equal(sess2.result(), page[:1500]))

    def test_gap_backs_off_half_step_and_recovers(self):
        """某一步应用甩过头（一次 ×1.9，几乎零重叠 → gap）：反向滚半步、步长减半重试，
        接上后继续滚到底；长图完整、没有切手动。"""
        page = make_page(3000, width=480, seed=81)

        class OvershootOnce(SlowRenderPage):
            def scroll(self, px):
                self.gain = 1.9 if len(self.steps) == 2 else 1.0
                super().scroll(px)
        sess, src, seen, el = run_clocked(
            lambda c: OvershootOnce(page, 300, c, delay_s=0.0, anim_s=0.0), view_h_px=300)
        self.assertGreater(sess.gaps, 0, "前提没成立：甩过头那一步没有接不上")
        self.assertLess(src.steps[3], 0, "gap 之后第一步应当反向：%r" % src.steps)
        self.assertEqual(abs(src.steps[3]), src.steps[2] // 2, "反向应是半步：%r" % src.steps)
        self.assertNotIn("auto_failed", seen)
        self.assertEqual(sess.mode, "auto")
        self.assertEqual(sess.status, "edge")
        self.assertTrue(np.array_equal(sess.result(), page))


# ============ ⑥ 10-14 画布定位模型 ============
def manual_script(page, view_h, offsets, use_hints=True, src=None, **kw):
    """手动模式脚本：用户依次停在 offsets 的每个位置（每停一次取一帧）。

    use_hints：同时把滚轮量（带符号）喂进 HintCounter —— 真机上手动滚有滚轮事件，
    False 模拟「没收到滚轮事件」（触控板惯性被系统吞掉等），只靠像素定位。
    src：自带的合成页（如 FloatingPage），默认 FakePage。"""
    if src is None:
        src = FakePage(page, view_h=view_h, start_off=offsets[0])
    else:
        src.off = offsets[0]
    hints = se.HintCounter()
    stop = threading.Event()
    seq = list(offsets[1:])

    def fake_sleep(_s):
        if not seq:
            stop.set()
            return
        nxt = seq.pop(0)
        if use_hints:
            hints.add(nxt - src.off)
        src.off = nxt
    seen = []
    kw.setdefault("on_status", seen.append)
    sess = se.ScrollCaptureSession(src, scroller=None, view_h_px=view_h, auto=False,
                                   hints=hints, stop=stop, sleep_fn=fake_sleep, **kw)
    sess.run()
    return sess, seen


def walk(a, b, step):
    """从 a 走到 b（含 b），每步 step（自动取符号）。"""
    out = []
    s = step if b >= a else -step
    x = a
    while (x < b) if s > 0 else (x > b):
        x = min(b, x + s) if s > 0 else max(b, x + s)
        out.append(x)
    return out


class TestCanvasLocate(unittest.TestCase):
    def test_prepend_when_scrolling_up(self):
        """向上翻（聊天记录）：每一帧都往画布顶上接，结果与原页逐像素一致，零 gap。"""
        page = make_page(1800, width=480, seed=41)
        offs = [1500] + walk(1500, 0, 120)
        sess, seen = manual_script(page, 300, offs)
        self.assertEqual(sess.gaps, 0)
        self.assertNotIn("gap", seen)
        self.assertEqual(sess.stats()["direction"], "up")
        self.assertTrue(np.array_equal(sess.result(), page), "上滚拼出的长图与原页不一致")

    def test_prepend_without_wheel_hints(self):
        """没有滚轮提示时（只靠像素）上滚照样接顶：窄窗找不到就宽窗兜底。"""
        page = make_page(1800, width=480, seed=43)
        offs = [1500] + walk(1500, 0, 130)
        sess, _ = manual_script(page, 300, offs, use_hints=False)
        self.assertEqual(sess.gaps, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_locate_in_canvas_negative_and_inside(self):
        """stitch.locate_in_canvas 直测：帧在画布顶之上（负位置）与画布内部都能定位。"""
        page = make_page(2016, width=480, seed=47)
        canvas = se.gray_full(page[600:1500])
        np.rint(canvas, out=canvas)
        for true_pos, guess in ((-200, 0), (300, 0), (450, 520)):
            fr = se.gray_full(page[600 + true_pos:600 + true_pos + 300])
            np.rint(fr, out=fr)
            p, conf = stitch.locate_in_canvas(canvas, fr, guess, 300, canvas_full=canvas,
                                              frame_full=fr, ratio=1)
            self.assertEqual(p, true_pos, "真位置 %d 解成 %r（%s）" % (true_pos, p, conf))

    def test_up_then_down_no_duplicates(self):
        """下滚 → 上滚越过起点 → 再下滚到底：长图恰好是原页，一行不重复、一行不缺。"""
        page = make_page(2400, width=480, seed=51)
        offs = [900] + walk(900, 1500, 110) + walk(1500, 0, 140) + walk(0, 2100, 150)
        sess, seen = manual_script(page, 300, offs)
        self.assertEqual(sess.gaps, 0, "来回滚出现了 gap")
        self.assertEqual(sess.stats()["direction"], "both")
        out = sess.result()
        self.assertEqual(out.shape, page.shape, "来回滚之后画布高度不对（有重复或缺段）")
        self.assertTrue(np.array_equal(out, page))
        self.assertGreater(sess.covered, 0, "回到已截过的区域应判 covered（静默）")

    def test_rubber_band_at_edges_is_silent(self):
        """到底 / 到顶回弹：露出的纯色底不进画布，回弹帧静默（covered / idle），零 gap。"""
        page = make_page(1500, width=480, seed=53)
        bottom = page[1200:1500]
        bg = np.full_like(bottom, 236)
        rb_bottom = np.vstack([bottom[40:], bg[:40]])       # 内容上移 40，底部露出底色
        top = page[0:300]
        rb_top = np.vstack([bg[:40], top[:-40]])            # 内容下移 40，顶部露出底色
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), view_h_px=300, auto=False)
        res = [sess.feed(page[600:900])]
        for off in walk(600, 1200, 150):
            res.append(sess.feed(page[off:off + 300], hint_px=150))
        h_before = sess.canvas_h
        res_rb = [sess.feed(rb_bottom), sess.feed(bottom)]
        self.assertEqual(sess.canvas_h, h_before, "到底回弹把底色接进了画布：%r" % res_rb)
        for off in walk(1200, 0, 150):
            res.append(sess.feed(page[off:off + 300], hint_px=-150))
        h_before = sess.canvas_h
        res_rt = [sess.feed(rb_top), sess.feed(top)]
        self.assertEqual(sess.canvas_h, h_before, "到顶回弹把底色接进了画布：%r" % res_rt)
        for r in res_rb + res_rt:
            self.assertIn(r, ("covered", "idle", "local_change"))
        self.assertEqual(sess.gaps, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_local_change_is_silent(self):
        """悬停高亮 / 局部动效：没滚动、只有一块变了 → 静默（local_change / covered），
        不报 gap、画布不动。"""
        # ① 纹理丰富的页：大块高亮多半仍能定位到原位（covered）——同样静默
        page = make_page(1500, width=480, seed=57)
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), view_h_px=300, auto=False)
        sess.feed(page[300:600])
        hover = page[300:600].copy()
        hover[120:170, 10:470] = (hover[120:170, 10:470] * 0.6 + 90).astype(np.uint8)
        r = sess.feed(hover)
        self.assertIn(r, ("local_change", "covered", "idle"))
        self.assertEqual(sess.canvas_h, 300)
        self.assertEqual(sess.gaps, 0)
        # ② 几乎没有纹理锚的页 + 一块动效：定位不了，但变化集中 → local_change
        flat = np.full((300, 480, 3), 245, dtype=np.uint8)
        flat[200:210, 30:400] = 40
        anim = flat.copy()
        anim[50:90, 40:440] = np.random.default_rng(5).integers(0, 255, size=(40, 400, 3))
        sess2 = se.ScrollCaptureSession(se.ArrayFrameSource([]), view_h_px=300, auto=False)
        sess2.feed(flat)
        self.assertEqual(sess2.feed(anim), "local_change")
        self.assertEqual(sess2.gaps, 0)
        self.assertEqual(sess2.canvas_h, 300)
        # ③ 判据本身：整帧位移不是局部变化
        a = se.gray_full(page[0:300])
        b = se.gray_full(page[37:337])
        self.assertFalse(se.is_local_change(a, b))

    def test_gap_reports_after_two_and_recovers(self):
        """真跳过了一段：第 1 帧接不上不吭声，连续第 2 帧才上报 gap；
        往回滚到能接上的位置，立刻回 capturing。"""
        page = make_page(4000, width=480, seed=59)
        seen = []
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), view_h_px=300, auto=False,
                                       on_status=seen.append)
        sess._set_status("capturing")

        def step(off):
            r = sess.feed(page[off:off + 300])
            sess._handle(r)
            return r
        self.assertEqual(sess.feed(page[0:300]), "first")
        self.assertEqual(step(110), "appended")
        self.assertEqual(step(1913), "gap")
        self.assertNotIn("gap", seen, "单帧接不上就上报了")
        self.assertEqual(step(2077), "gap")
        self.assertEqual(seen[-1], "gap", "连续两帧接不上没有上报")
        self.assertEqual(step(350), "appended", "往回滚到画布附近应当立刻接上")
        self.assertEqual(seen[-1], "capturing", "接上之后没有回 capturing")
        self.assertEqual(sess.gaps, 2)
        self.assertTrue(np.array_equal(sess.result(), page[0:650]))

    def test_auto_direction_probe_scrolls_up_from_bottom(self):
        """自动模式：起点在最底（聊天窗）→ 向下一步不动 → 改向上 → 一路接到顶 → edge。"""
        page = make_page(2400, width=480, seed=61)
        src = FakePage(page, view_h=300, start_off=2100)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertEqual(sess.status, "edge")
        self.assertGreater(src.steps[0], 0, "第一步应先试向下")
        self.assertTrue(all(s < 0 for s in src.steps[1:]), "自探后应一直向上：%r" % src.steps)
        self.assertEqual(sess.stats()["direction"], "up")
        self.assertEqual(sess.gaps, 0)
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_auto_direction_probe_not_scrollable(self):
        """两个方向都不动 → not_scrollable，切手动、会话保留，不再投事件。"""
        page = make_page(300, width=480, seed=63)
        src = FakePage(page, view_h=300)
        seen = []
        sess = run_session(src, scroller=src, view_h_px=300, auto=True, guard=50,
                           on_status=seen.append)
        self.assertIn("not_scrollable", seen)
        self.assertEqual(sess.mode, "manual")
        self.assertEqual(len(src.steps), 2)
        self.assertEqual(src.steps[0], -src.steps[1])
        self.assertNotIn("auto_failed", seen)

    def test_access_granted_midway_switches_to_auto(self):
        """开始时没权限 → need_access + 手动；UI 轮询到授权后调 access_granted() → 当场自动滚。"""
        page = make_page(1800, width=480, seed=65)
        src = FakePage(page, view_h=300)

        class GatedScroller(se.CallbackScroller):
            def __init__(self):
                super().__init__(src.scroll, available=False)

        sc = GatedScroller()
        stop = threading.Event()
        holder, seen = {}, []
        n = {"i": 0}

        def fake_sleep(_s):
            n["i"] += 1
            if n["i"] == 5:
                self.assertEqual(holder["s"].mode, "manual")
                self.assertTrue(holder["s"].access_granted())
            if n["i"] > 2000:
                stop.set()
        sess = se.ScrollCaptureSession(src, scroller=sc, view_h_px=300, auto=True, stop=stop,
                                       sleep_fn=fake_sleep, settle_ms=50, poll_ms=0,
                                       on_status=seen.append)
        holder["s"] = sess
        sess.run()
        self.assertEqual(seen[:2], ["capturing", "need_access"])
        self.assertEqual(sc.prepared, 1, "授权后没有 prepare（鼠标没 warp 进选区）")
        self.assertGreater(len(sc.steps), 0, "授权后没有开始自动滚")
        self.assertEqual(sess.mode, "auto")
        self.assertEqual(sess.status, "edge")
        self.assertEqual(sess.stats()["access"], "granted_midway")
        self.assertTrue(np.array_equal(sess.result(), page))

    def test_access_denied_reported(self):
        page = make_page(900, width=480, seed=3)
        src = FakePage(page, view_h=300)
        blocked = se.CallbackScroller(lambda px: None, available=False)
        sess = run_session(src, scroller=blocked, view_h_px=300, auto=True, guard=20)
        self.assertEqual(sess.stats()["access"], "denied")
        manual = run_session(FakePage(page, view_h=300), scroller=None, view_h_px=300,
                             auto=False, guard=5)
        self.assertEqual(manual.stats()["access"], "n/a")

    def test_header_once_when_scrolling_up(self):
        """固定表头 + 底栏的页面从最底向上自动滚：表头只在最终画布顶出现一次，底栏只在底一次。"""
        page = make_page(1600, width=480, seed=67)
        src = ChromePage(page, view_h=240, header_h=40, footer_h=30)
        src.off = src.max_off
        sess = run_session(src, scroller=src, view_h_px=240 + 70, auto=True)
        self.assertEqual(sess.crop, (40, 30), "固定表头/底栏没有被识别出来")
        self.assertEqual(sess.stats()["direction"], "up")
        out = sess.result()
        self.assertTrue(np.array_equal(out[:40], src.header), "结果顶部不是那一份固定表头")
        self.assertTrue(np.array_equal(out[-30:], src.footer), "结果底部不是那一份固定底栏")
        self.assertEqual(count_exact_rows(out, src.header[3]), 1, "固定表头出现了不止一次")
        self.assertEqual(count_exact_rows(out, src.footer[3]), 1, "固定底栏出现了不止一次")
        body = out[40:out.shape[0] - 30]
        self.assertEqual(body.shape[0], page.shape[0])
        self.assertTrue(np.array_equal(body, page))


class _FakeQuartz:
    """记录调用的假 Quartz：只实现 CGFrameSource._cgimage 用到的几个符号。"""
    kCGWindowImageDefault = 0
    kCGWindowListOptionOnScreenOnly = 1
    kCGWindowListOptionOnScreenBelowWindow = 4
    kCGNullWindowID = 0

    def __init__(self, from_array_ok=True):
        self.calls = []
        self.from_array_ok = from_array_ok

    def CGWindowListCreateImageFromArray(self, rect, ids, opt):
        self.calls.append(("from_array", list(ids)))
        return "IMG_FROM_ARRAY" if self.from_array_ok else None

    def CGWindowListCreateImage(self, rect, opt, wid, img_opt):
        self.calls.append(("list", opt, wid))
        return "IMG_LIST"

    def CGDisplayCreateImageForRect(self, did, rect):
        self.calls.append(("display",))
        return "IMG_DISPLAY"


class TestFrameSourceExclusion(unittest.TestCase):
    INFOS = [
        {"kCGWindowNumber": 501, "kCGWindowOwnerPID": 4242,                # 自家工具条
         "kCGWindowBounds": {"X": 100, "Y": 80, "Width": 396, "Height": 40}},
        {"kCGWindowNumber": 502, "kCGWindowOwnerPID": 4242,                # 自家覆盖层
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1440, "Height": 900}},
        {"kCGWindowNumber": 310, "kCGWindowOwnerPID": 77,                  # 目标窗口
         "kCGWindowBounds": {"X": 50, "Y": 50, "Width": 800, "Height": 700}},
        {"kCGWindowNumber": 311, "kCGWindowOwnerPID": 78,                  # 选区外的别人窗口
         "kCGWindowBounds": {"X": 2000, "Y": 0, "Width": 300, "Height": 300}},
        {"kCGWindowNumber": 9, "kCGWindowOwnerPID": 1,                     # 桌面（无 bounds 也保留）
         },
    ]

    def test_frame_source_excludes_own_pid(self):
        calls = {"n": 0}

        def fake_list():
            calls["n"] += 1
            return self.INFOS
        t = {"v": 0.0}
        src = se.CGFrameSource((60, 60, 400, 300), exclude_pid=4242, window_list_fn=fake_list,
                               clock=lambda: t["v"])
        fq = _FakeQuartz()
        src._q = fq
        src._display, src._display_ready = None, True
        self.assertEqual(src.window_ids(), [310, 9], "自家窗口没排除干净或顺序被打乱")
        self.assertEqual(src._cgimage(), "IMG_FROM_ARRAY")
        self.assertEqual(fq.calls[-1], ("from_array", [310, 9]))
        # 500 ms 缓存：同一时刻再取不重复查窗口列表；过期后重查
        src._cgimage()
        self.assertEqual(calls["n"], 1)
        t["v"] = 0.6
        src._cgimage()
        self.assertEqual(calls["n"], 2)

    def test_frame_source_default_pid_is_self(self):
        src = se.CGFrameSource((0, 0, 10, 10), window_list_fn=lambda: [])
        self.assertEqual(src._pid, os.getpid())

    def test_frame_source_falls_back_when_list_unavailable(self):
        def broken():
            raise RuntimeError("no window server")
        src = se.CGFrameSource((60, 60, 400, 300), below_window=1234, exclude_pid=4242,
                               window_list_fn=broken)
        fq = _FakeQuartz()
        src._q = fq
        src._display, src._display_ready = None, True
        self.assertEqual(src._cgimage(), "IMG_LIST")
        self.assertEqual(fq.calls, [("list", fq.kCGWindowListOptionOnScreenBelowWindow, 1234)])
        # FromArray 返回空 → 同样回退
        src2 = se.CGFrameSource((60, 60, 400, 300), below_window=1234, exclude_pid=4242,
                                window_list_fn=lambda: self.INFOS)
        fq2 = _FakeQuartz(from_array_ok=False)
        src2._q = fq2
        src2._display, src2._display_ready = 7, True
        self.assertEqual(src2._cgimage(), "IMG_LIST")
        self.assertEqual(fq2.calls[0][0], "from_array")


class TestSamplingPipeline(unittest.TestCase):
    def test_mailbox_keeps_only_latest_frame(self):
        mb = se.FrameMailbox()
        mb.put("a")
        mb.put("b")
        seq, f = mb.take(0, timeout=0.01)
        self.assertEqual(f, "b", "邮箱应只留最新帧")
        seq2, f2 = mb.take(seq, timeout=0.01)
        self.assertIsNone(f2, "没有新帧时应超时返回 None")
        self.assertEqual(seq2, seq)
        mb.close()
        self.assertIsNone(mb.take(seq, timeout=5.0)[1])

    def test_synthetic_sources_stay_synchronous(self):
        page = make_page(900, width=480, seed=2)
        sess = se.ScrollCaptureSession(FakePage(page, view_h=300), auto=False)
        self.assertTrue(sess.sync)

    def test_hint_counter_is_signed(self):
        h = se.HintCounter()
        h.add(-120)
        h.add(-30)
        self.assertEqual(h.take(), -150.0, "向上滚的滚轮量被吞掉了（旧版归零）")
        h.consume(-100)
        self.assertEqual(h.take(), -50.0, "consume 应只扣掉取走的量")


# ============ ⑧ 10-15 视口内悬浮元素去重（卡 F：Claude 桌面版「↓ 回到底部」按钮重复 7 次）============
BLOCK_RGB = (255, 0, 200)        # 合成页里不存在的颜色（make_page 的横杠 R ≤ 125）


class FloatingPage(FakePage):
    """视口固定位置叠一个 40×40 色块（position: fixed 的悬浮按钮）：滚动只动底下的正文。

    color_fn(tick)：给了就每帧换色（动画类悬浮），默认恒为 BLOCK_RGB。"""

    def __init__(self, page, view_h, box, color_fn=None, **kw):
        super().__init__(page, view_h, **kw)
        self.box = box                      # (y0, y1, x0, x1) 视口坐标
        self.color_fn = color_fn
        self.tick = 0

    def view(self):
        f = super().view()
        y0, y1, x0, x1 = self.box
        self.tick += 1
        f[y0:y1, x0:x1] = self.color_fn(self.tick) if self.color_fn else BLOCK_RGB
        return f


class FloatingChromePage(ChromePage):
    """固定表头里叠着色块：色块属于表头（静态带），不该再被当成视口内悬浮元素。"""

    def __init__(self, page, view_h, box, **kw):
        super().__init__(page, view_h, **kw)
        y0, y1, x0, x1 = box
        self.header[y0:y1, x0:x1] = BLOCK_RGB


def block_occurrences(img, rgb=BLOCK_RGB, min_px=20):
    """长图里色块出现几次：含 ≥ min_px 个该色像素的行，按连续行成组计数（残缺的一截也算一次）。"""
    rows = (img == np.array(rgb, dtype=np.uint8)).all(axis=2).sum(axis=1) >= min_px
    d = np.diff(np.concatenate(([0], rows.astype(np.int8), [0])))
    return int((d == 1).sum())


def diff_bbox(out, page):
    """结果与原页不一致像素的外接框 (h, w)；完全一致返回 (0, 0)。"""
    if out.shape != page.shape:
        return None
    bad = (out != page).any(axis=2)
    if not bad.any():
        return (0, 0)
    ys, xs = np.flatnonzero(bad.any(axis=1)), np.flatnonzero(bad.any(axis=0))
    return (int(ys[-1] - ys[0] + 1), int(xs[-1] - xs[0] + 1))


class TestFloatingElements(unittest.TestCase):
    def _assert_dedup(self, sess, page):
        out = sess.result()
        self.assertEqual(out.shape, page.shape, "画布高度不对（缺段 / 重复）")
        n = block_occurrences(out)
        self.assertLessEqual(n, 1, "悬浮色块在长图里出现了 %d 次" % n)
        bb = diff_bbox(out, page)
        # 被遮正文逐像素还原：与原页不一致的像素最多就是残留的那一份色块（≤ 40×40）
        self.assertLessEqual(bb[0], 40, "被遮正文没还原（不一致区高 %d）" % bb[0])
        self.assertLessEqual(bb[1], 40, "被遮正文没还原（不一致区宽 %d）" % bb[1])
        fm = sess.stats()["floating_mask"]
        self.assertIsNotNone(fm, "悬浮色块没有被判成掩码")
        self.assertEqual(fm[0], 1)
        self.assertLess(fm[1], 0.15)

    def test_floating_block_dedup_auto(self):
        """自动滚：视口中部偏右（下半）的 40×40 固定色块，结果里 ≤ 1 次、被遮正文逐像素还原。"""
        page = make_page(200 * 24, width=480, seed=81)
        src = FloatingPage(page, 300, (180, 220, 360, 400))
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertEqual(sess.status, "edge")
        self.assertEqual(sess.gaps, 0)
        self._assert_dedup(sess, page)

    def test_floating_block_dedup_manual(self):
        """手动滚（视口正中偏右的色块，上下来回）：同样 ≤ 1 次、正文还原。"""
        page = make_page(3000, width=480, seed=83)
        src = FloatingPage(page, 300, (130, 170, 360, 400))
        offs = [0] + walk(0, 1800, 110) + walk(1800, 1200, 130) + walk(1200, 2700, 120)
        sess, seen = manual_script(page, 300, offs, src=src)
        self.assertEqual(sess.gaps, 0)
        self.assertNotIn("gap", seen)
        self._assert_dedup(sess, page)

    def test_floating_block_in_header_left_to_static_band(self):
        """色块在顶部固定带里：由 StaticBandTracker 当表头处理（只一份），不进悬浮掩码。"""
        page = make_page(1600, width=480, seed=85)
        src = FloatingChromePage(page, 240, (5, 45, 360, 400), header_h=50, footer_h=30)
        sess = run_session(src, scroller=src, view_h_px=240 + 80, auto=True)
        self.assertEqual(sess.crop, (50, 30))
        self.assertIsNone(sess.stats()["floating_mask"])
        out = sess.result()
        self.assertEqual(block_occurrences(out), 1, "表头里的色块应恰好一份")
        self.assertTrue(np.array_equal(out[:50], src.header))
        self.assertTrue(np.array_equal(out[50:out.shape[0] - 30], page))

    def test_animated_floating_block_not_masked(self):
        """每帧变色的悬浮块（跳动的客服按钮）：不静止 → 不进掩码，正文不被误补。"""
        page = make_page(200 * 24, width=480, seed=87)
        rng = np.random.default_rng(5)
        color = lambda t: tuple(int(v) for v in rng.integers(0, 256, size=3))   # noqa: E731
        src = FloatingPage(page, 300, (180, 220, 360, 400), color_fn=color)
        sess = run_session(src, scroller=src, view_h_px=300, auto=True)
        self.assertEqual(sess.status, "edge")
        self.assertIsNone(sess.stats()["floating_mask"])
        out = sess.result()
        self.assertEqual(out.shape, page.shape)
        bad = (out != page).any(axis=2)
        cols = np.flatnonzero(bad.any(axis=0))
        # 唯一与原页不同的只能是动画块自己的那几列（没被补、也没误补别处）
        self.assertTrue(cols.size == 0 or (cols[0] >= 360 and cols[-1] < 400),
                        "动画块之外的正文被改了")

    def test_static_salient_cols_targets_only_the_floating_block(self):
        """去列重定位的列从「没变又不像背景」的块定：普通滚动页给 None（真 gap 不多花时间），
        悬浮色块页恰好给出色块那几列。"""
        page = make_page(1200, width=480, seed=91)
        a, b = page[0:300], page[110:410]
        sa, _ = se.gray_small_fast(se.gray_full(a))
        sb, _ = se.gray_small_fast(se.gray_full(b))
        self.assertIsNone(se.static_salient_cols(sa, sb, 480))
        a, b = a.copy(), b.copy()
        a[130:170, 360:400] = BLOCK_RGB
        b[130:170, 360:400] = BLOCK_RGB
        sa, _ = se.gray_small_fast(se.gray_full(a))
        sb, _ = se.gray_small_fast(se.gray_full(b))
        cols = se.static_salient_cols(sa, sb, 480)
        self.assertEqual(len(cols), 1)
        self.assertLessEqual(cols[0][0], 360)
        self.assertGreaterEqual(cols[0][1], 400)
        self.assertLess(cols[0][1] - cols[0][0], 60)

    def test_robust_relocate_tried_once_per_gap_episode(self):
        """真 gap（帧和画布零重叠）连着来：去列重定位只在这段的第一帧试一次，接上后才重新开闸。"""
        page = make_page(3000, width=480, seed=93)
        box = (130, 170, 360, 400)

        def frame(off):
            f = page[off:off + 300].copy()
            f[box[0]:box[1], box[2]:box[3]] = BLOCK_RGB
            return f
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), auto=False)
        calls = []
        orig = sess._place_robust
        sess._place_robust = lambda *a: calls.append(1) or orig(*a)
        self.assertEqual(sess.feed(frame(0)), "first")
        # 第二帧：色块在帧里、也在画布（首帧）里，整帧定位被拖垮 → 去列重定位接上
        self.assertEqual(sess.feed(frame(100), hint_px=100), "appended")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sess.pos, 100)
        del calls[:]
        for off in (1500, 1600, 1700):          # 甩出去 4 屏多：零重叠
            self.assertEqual(sess.feed(frame(off), hint_px=0), "gap")
        self.assertEqual(len(calls), 1, "一段 gap 里去列重定位试了 %d 次" % len(calls))
        self.assertFalse(sess._robust_ok)
        self.assertEqual(sess.feed(frame(200), hint_px=0), "appended")   # 回来接上
        self.assertTrue(sess._robust_ok)

    def test_floating_mask_cost_per_frame_on_retina(self):
        """性能：1600×1400 帧（Retina 800×700 pt 区域），悬浮元素逻辑每帧额外 ≤ 8 ms。"""
        page = make_page(24 * 234, width=1600, seed=89)
        pers = []
        for _ in range(3):                  # 取 3 次里最好的一次：日用机负载尖峰不算引擎的账
            src = FloatingPage(page, 1400, (900, 1012, 1200, 1312))
            offs = [0] + walk(0, 4200, 420)
            sess, _ = manual_script(page, 1400, offs, src=src)
            self.assertEqual(sess.gaps, 0)
            self.assertIsNotNone(sess.stats()["floating_mask"])
            self.assertLessEqual(block_occurrences(sess.result()), 1)
            pers.append(sess.float_ms / max(1, sess.float_calls))
        self.assertLessEqual(min(pers), 8.0, "悬浮元素逻辑每帧 %s ms" % ["%.2f" % v for v in pers])



# ============ ⑨ 10-15 回归闸：chat-up 真机帧重放（e2e 第 3 次 frames_used 1 / gaps 19 / empty）============
CHAT_UP_FIXTURE = ROOT / "tests" / "fixtures" / "scroll_frames" / "chat_up_20261015.npz"


class TestReplayRegression(unittest.TestCase):
    """真 WKWebView 宿主窗里「先到底、再每步 60% 视口向上翻」的 21 帧（进 feed 的非 idle 帧，
    1960×1472 全分辨率灰度，SHOTBOX_SCROLL_DUMP 转储，e2e 第 4 次），按原 hint 重放。"""

    def _replay(self, mutate=None):
        d = np.load(CHAT_UP_FIXTURE)
        frames, hints = list(d["frames"]), [float(h) for h in d["hints"]]
        if mutate:
            mutate(frames, hints)
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), auto=False,
                                       view_h_px=int(d["view_h"]))
        res = [sess.feed(f, hint_px=h) for f, h in zip(frames, hints)]
        return sess, res, int(d["canvas_h"])

    def test_replay_chat_up_regression(self):
        sess, res, full_h = self._replay()
        self.assertEqual(sess.gaps, 0, "重放出现 gap：%s" % res)
        self.assertEqual(sess.canvas_h, full_h, "画布高度不是整页（200 行 × 92 px）")
        self.assertEqual(res.count("prepended"), len(res) - 1)
        self.assertEqual(sess.stats()["direction"], "up")

    def test_replay_chat_up_bogus_first_frame_reanchors(self):
        """首帧不属于这次滚动（e2e 第 3 次的形态：只用了 1 帧、其余全 gap、会话以「没接到内容」收场）：
        连续 3 帧接不上就从第一张接不上的帧重建画布，整页仍然完整。"""
        def bogus(frames, hints):            # 真首帧（页底）之前多截到一张不相干的画面
            frames.insert(0, np.ascontiguousarray(frames[0][::-1]))
            hints.insert(0, 0.0)
        sess, res, full_h = self._replay(bogus)
        self.assertEqual(sess.reanchors, 1)
        self.assertEqual(sess.canvas_h, full_h)
        self.assertGreaterEqual(sess.n_used, len(res) - 2)

    def test_reanchor_rolls_back_when_orphans_do_not_connect(self):
        """接不上的帧彼此也接不上（整块动画）：不重建，原画布原样保留、照常记 gap。"""
        page = make_page(1200, width=480, seed=95)
        sess = se.ScrollCaptureSession(se.ArrayFrameSource([]), auto=False)
        sess.feed(page[0:300].copy())
        rng = np.random.default_rng(3)
        for _ in range(4):
            self.assertEqual(sess.feed(rng.integers(0, 255, size=(300, 480, 3), dtype=np.uint8)), "gap")
        self.assertEqual(sess.reanchors, 0)
        self.assertEqual(sess.n_used, 1)
        self.assertTrue(np.array_equal(sess.result(), page[0:300]))

if __name__ == "__main__":
    unittest.main(verbosity=2)
