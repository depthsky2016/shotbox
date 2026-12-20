"""滚动长截图引擎：帧源 + 会话状态机（**无 AppKit 依赖，可无头测试**）。

为什么单独一层：0.9.2 之前每帧靠 `screencapture -R` 子进程截到磁盘再读回来，
实测不到 1 fps。本模块把截帧搬进进程内（CoreGraphics），并把「稳定等待 / 到边判定 /
方向自探 / 静态带（固定表头底栏）」这套判断从 UI 里剥出来，UI 只负责画窗口和转发按钮。

2026-10-14 第一性原理重做（docs/research/2026-10-14-滚动截图第一性原理重做方案.md）：
旧模型「每帧只和上一张接上的帧比、只搜向下偏移」把用户一切正常的滚法（向上翻聊天记录、
到底回弹、上滚再下滚、悬停高亮）都当成错误报给用户——今晚 5 次会话 miss 最高 74%。
新模型是**画布定位**：画布 = 已知内容，`pos` = 最近一帧顶边在画布坐标里的位置；
每帧在画布上找自己的位置——
  帧底越过画布底 → appended（往下接）；帧顶越过画布顶 → prepended（往上接）；
  完全落在画布内 → covered（静默，只更新 pos）；找不到 → 局部变化（悬停 / 动效）静默，
  否则才是 gap（真跳过了一段），且连续 2 帧才上报，一接上立刻回 capturing。

四块内容：
① 帧源 FrameSource：CGFrameSource（真机，排除自家进程的窗口）/ 合成帧源（测试）。
② 静态带 StaticBandTracker：滚了但没变的顶部/底部连续行 = 固定表头/底栏，
   判定后从保留的原始帧一次性重建画布，表头只留画布最顶那一帧的一份、底栏留最底那一帧的一份。
③ 采样管线：截帧线程（≤ 30 fps）写单格邮箱，匹配线程取最新帧；合成帧源同步直取。
④ ScrollCaptureSession：手动 / 自动两种模式的采样循环、方向自探与终止判定。
⑤ 视口内悬浮元素 FloatingMaskTracker（2026-10-15 卡 F）：「正文动了它没动」的像素块累计成掩码并冻结，
   落在掩码下的画布区域改从「该区域露在掩码外」的另一帧补像素；定位整帧失败时去掉掩码列
   （冻结前去掉 4 等分竖条之一）再定位，高对比悬浮按钮不再把整帧拖成 gap。

匹配判定交给 stitch.locate_in_canvas（与 find_scroll_v2 同一套带选择 / NCC / 精验思路，
允许负向与画布内任意位置）。
"""
import os
import threading
import time

import numpy as np

from . import stitch

# —— 判定常量（改这里等于改体验，全部有实测依据，见 docs/research/2026-09-07 与 2026-10-14 方案）——
SEARCH_W = 480          # 匹配用降采样宽度（与 stitch._gray_small 对齐）
IDLE_MAD = 0.30         # 两帧降采样灰度平均绝对差 < 此值 = 画面没变（抗鼠标/光标闪烁）
MIN_SCROLL_PX = 3       # 小于这个伸出量视作没长画布（防亚像素误差原地堆叠）
MAX_CANVAS_PX = 30000   # 画布高上限：到顶自动完成（防跑飞吃光内存）
STATIC_ROW_TOL = 0.6    # 静态行判据：该行跨帧平均绝对差 ≤ 此值即「没动」
STATIC_MIN_PX = 8       # 顶/底连续静态带至少这么高才算固定 chrome
STATIC_CONFIRM = 2      # 连续两次观测一致才判定（一次可能是巧合的纯色带）
STATIC_MAX_FRAC = 0.45  # 单侧静态带超过帧高这个比例 → 判定不可信（多半是整页没动）
CONTENT_MIN_FRAC = 0.30 # 裁掉 chrome 后内容带至少占帧高这么多，否则放弃裁剪（更安全）
GRAB_FAIL_MAX = 30      # 连续取帧失败上限（约 1～1.5 s）→ 判 error 收摊，不无限重试
STALL_SECONDS = 4.0     # 自动模式下画布连续这么久零净增长 → 「像是到边了」（墙钟兜底）
SEARCH_R_FRAC = 0.35    # 预测位置附近的搜索半径（占帧高）
FALLBACK_R_FRAC = 1.5   # 预测窗内找不到时的兜底搜索半径（占帧高；覆盖最近 3 屏的位置）
GAP_REPORT_STREAK = 2   # 连续这么多帧接不上才上报 gap（单帧多半是滚动动画中途帧）
REANCHOR_GAPS = 3       # 画布只有首帧、却连续这么多帧都接不上 → 首帧作废，从接不上的帧重建画布
LOCAL_ROW_TOL = 1.0     # 局部变化判定：逐行平均绝对差 > 此值 = 该行变了
LOCAL_MAX_FRAC = 0.25   # 变化行占比 < 此值
LOCAL_MAX_RUN = 0.40    # 且最长连续变化段 ≤ 帧高这个比例 → 局部变化（悬停 / 动效），静默
EXACT_MAD = 2.5         # 定位的像素级一致闸：重叠区等距 3 带多数的全分辨率平均差 ≤ 此值（同内容 = 0）
FEATURELESS_STD = 1.0   # 伸出画布的那几行灰度标准差 < 此值 = 纯色（回弹露出的底色），先不接
GRAB_FPS = 30.0         # 截帧线程上限帧率
# —— 自动滚闭环节奏（2026-10-15 卡 E：作者 真机「自动截图的速度太快了，根本截不全」）——
# 根因：旧版每步只等 30 ms 就开始判「停稳」，平滑滚动动画还没开始就连判两次 idle 当到底；
# 且每步固定 55% 不看上一步实际接了多少。新节奏是闭环的：完整优先于快（十屏目标 ≤ 7 s）。
SETTLE_MIN_S = 0.12         # 每步投完滚轮后至少等这么久才开始判「停稳」（邮箱里可能还是滚动前的帧，
SETTLE_MIN_MOVING_S = 0.12  # 应用也要一两帧才开始动画）。两个名字保留兼容，值统一
SETTLE_POLL_S = 0.05        # 判稳采样间隔：连续 2 次采样帧相同 = 停稳
SETTLE_STABLE_N = 2
SETTLE_MAX_S = 0.70         # 判稳上限（一直在变就拿最后一帧）
IDLE_WAIT_S = 0.60          # 滚了一步没有新内容 → 从投滚轮起累计等这么久仍没新内容才算一次「到边候选」
EDGE_STREAK = 2             # 连续这么多次候选
EDGE_HOLD_S = 1.20          # 且从第一次候选那一步起累计 ≥ 这么久 → edge
OVERLAP_MIN_FRAC = 0.35     # 步长自适应：按上一步实际位移换算，目标重叠 ≥ 内容高的 35%
STEP_MAX_FRAC = 0.55        # 步长上限（占内容高）
STEP_MIN_FRAC = 0.25        # 步长下限
GAP_RETRIES = 2             # gap → 反向滚半步、步长减半重试；这么多次仍 gap → 切手动 + auto_failed
VIRTUAL_TICK_S = 0.05       # 合成帧源（同步模式）没注入时钟时，虚拟时钟每次采样的推进量
# —— 视口内悬浮元素（2026-10-15 卡 F：Claude 桌面版「↓ 回到底部」按钮被截进 7 段并压在正文上）——
# 判据：同一视口位置两帧没变（静止），而另一帧在**同一画布位置**看到的是别的东西（与正文不一致）
# = 正文动了它没动。逐像素累计，够次数的连成块、过面积闸、连续两次评估一致即冻结。
FLOAT_MIN_SHIFT = 8         # 取证的两帧至少相对滚了这么多 px（小位移分不清边缘与内部）
FLOAT_STATIC_TOL = 4.0      # 同视口位置两帧灰度差 ≤ 此值 = 静止
FLOAT_INCON_TOL = 24.0      # 与另一帧所见同一画布位置灰度差 > 此值 = 与正文不一致（证据）
FLOAT_CONS_TOL = 4.0        # ≤ 此值且本身在动 = 跟着正文走（反证：防内容区噪声成块）
FLOAT_MIN_HITS = 3          # 证据次数 ≥ 此值（且 ≥ 2 × 反证）的像素进候选
FLOAT_MIN_PX = 24           # 候选块外接框宽、高都 ≥ 此值（全分辨率 px）
FLOAT_BLOCK_MAX = 0.15      # 单块外接框占帧 < 此比例
FLOAT_TOTAL_MAX = 0.25      # 全部块合计占帧 < 此比例，否则整体不认（多半是整页没真滚）
FLOAT_STABLE = 2            # 连续这么多次评估块一致才冻结
FLOAT_MARGIN_PX = 8         # 冻结时外扩（抗锯齿边 / 阴影：e2e 圆钮 box-shadow 外扩 4 px 时残 1～2 行灰度差 3）
FLOAT_KEEP = 8              # 保留最近这么多帧（带画布位置）做补像素的来源


# ============ 位图与灰度（全部纯 numpy，可离线验证）============
def bgra_to_rgb(buf, width, height, bytes_per_row=None):
    """CoreGraphics 位图缓冲 → 连续 RGB uint8 (h, w, 3)。

    CGImage 返回 32 bpp、kCGImageAlphaPremultipliedFirst + kCGBitmapByteOrder32Little，
    **内存序是 BGRA**；且 bytesPerRow 常大于 width*4（行对齐 padding），必须按行裁掉尾巴，
    否则整张图会逐行斜切。
    """
    bpr = int(bytes_per_row or width * 4)
    need = height * bpr
    a = np.frombuffer(buf, dtype=np.uint8, count=need)
    a = a.reshape(height, bpr)[:, : width * 4].reshape(height, width, 4)
    # 逐通道拷进预分配数组：比 a[:, :, [2,1,0]] 快 4 倍（18.9 ms → 4.6 ms，2800×1800
    # 实测），且结果保证 C 连续 —— 带行 padding 时高级索引产出的是 F 序，PIL/vstack 会再拷一次。
    out = np.empty((height, width, 3), dtype=np.uint8)
    out[:, :, 0] = a[:, :, 2]      # R
    out[:, :, 1] = a[:, :, 1]      # G
    out[:, :, 2] = a[:, :, 0]      # B
    return out


def gray_full(arr):
    """RGB uint8 → 全分辨率灰度 float32（权重同 PIL 的 "L"）。"""
    if arr.ndim == 2:
        return arr.astype(np.float32, copy=False)
    a = arr[:, :, :3]
    return (a[:, :, 0] * 0.299 + a[:, :, 1] * 0.587 + a[:, :, 2] * 0.114).astype(np.float32)


def gray_small_fast(arr, target_w=SEARCH_W):
    """降采样灰度 + 纵向缩放比例 —— stitch._gray_small 的等价快速路径。

    与 stitch._gray_small 的差别只在实现（PIL convert+resize → numpy 块均值），
    输出仍是「宽约 target_w 的灰度 float32 + full_h/small_h 比例」，
    find_scroll_v2 的判定语义完全不受影响。块均值 = 面积平均，与 PIL 的
    box/bicubic 缩小在低频上等价，但没有 PIL 的对象构造与格式转换开销。
    """
    g = arr if arr.ndim == 2 else gray_full(arr)
    h, w = g.shape[0], g.shape[1]
    f = max(1, int(round(w / float(target_w))))
    small = None
    if f > 1:
        hh, ww = (h // f) * f, (w // f) * f
        if hh >= f and ww >= f:
            small = g[:hh, :ww].reshape(hh // f, f, ww // f, f).mean(axis=(1, 3))
    elif w > target_w:
        # 宽度在 (target_w, 1.5*target_w) 之间时整数块均值降不下来（f 会算成 1），
        # 而不降采样会让 NCC 逐偏移搜索慢十倍 —— 这一档退回 PIL 的任意比例缩放。
        return stitch._gray_small(arr if arr.ndim == 3 else g)
    if small is None:
        small = g
    small = small.astype(np.float32, copy=False)
    ratio = h / float(small.shape[0]) if small.shape[0] else 1.0
    return small, ratio


BLANK_STD = 2.0         # 首帧降采样灰度标准差低于此 = 整帧几乎无纹理（卡 G：疑似无屏幕录制权限）


def frame_is_blank(arr, thresh=BLANK_STD, step=8):
    """整帧几乎无纹理：隔 step 取样的灰度标准差 < thresh。纯色页面也会命中，
    所以只作「再查一次屏幕录制活探针」的触发条件，不单独下结论。"""
    try:
        g = gray_full(arr[::step, ::step])
        return bool(g.size) and float(np.std(g)) < float(thresh)
    except Exception:
        return False


def frame_mad(a_small, b_small):
    """两帧降采样灰度的平均绝对差（判「画面变没变」的统一度量）。"""
    h = min(a_small.shape[0], b_small.shape[0])
    w = min(a_small.shape[1], b_small.shape[1])
    if h <= 0 or w <= 0:
        return 1e9
    return float(np.abs(a_small[:h, :w] - b_small[:h, :w]).mean())


# ============ 固定表头 / 底栏（静态带）============
def static_rows(prev_small, next_small, tol=STATIC_ROW_TOL):
    """页面滚动了，但顶部/底部这些行没变 → 固定 chrome。返回 (顶部行数, 底部行数)。

    逐行 `abs(prev-next).mean(axis=1)`：内容行会被滚动整体位移、差值必大；
    固定表头/底栏是绝对静止的，差值 ≈ 0。只取**从边缘起的连续段**，
    中间偶然雷同的行不算（那是内容的重复，不是 chrome）。
    """
    h = min(prev_small.shape[0], next_small.shape[0])
    if h <= 0:
        return 0, 0
    d = np.abs(prev_small[:h] - next_small[:h]).mean(axis=1)
    still = d <= tol
    top = 0
    while top < h and still[top]:
        top += 1
    if top >= h:                       # 整帧都没动 = 根本没滚，本次观测无效
        return 0, 0
    bot = 0
    while bot < h - top and still[h - 1 - bot]:
        bot += 1
    return top, bot


class StaticBandTracker:
    """静态带判定：连续 confirm 次观测都指向同一侧静态带才认（取两次的较小值，保守）。"""

    def __init__(self, confirm=STATIC_CONFIRM, min_px=STATIC_MIN_PX,
                 max_frac=STATIC_MAX_FRAC, tol=STATIC_ROW_TOL):
        self.confirm = int(confirm)
        self.min_px = int(min_px)
        self.max_frac = float(max_frac)
        self.tol = float(tol)
        self._hits = 0
        self._top = None
        self._bot = None
        self.decided = False

    def observe(self, prev_small, next_small, ratio):
        """喂一对「确实滚动了」的相邻帧。判定成立时返回 (top_px, bot_px)，否则 None。"""
        if self.decided:
            return None
        h = min(prev_small.shape[0], next_small.shape[0])
        top, bot = static_rows(prev_small, next_small, self.tol)
        lim = h * self.max_frac
        if top > lim:
            top = 0
        if bot > lim:
            bot = 0
        if self._top is None:
            self._top, self._bot = top, bot
        else:
            self._top = min(self._top, top)
            self._bot = min(self._bot, bot)
        self._hits += 1
        if self._hits < self.confirm:
            return None
        self.decided = True
        top_px = int(round(self._top * ratio))
        bot_px = int(round(self._bot * ratio))
        if top_px < self.min_px:
            top_px = 0
        if bot_px < self.min_px:
            bot_px = 0
        if top_px == 0 and bot_px == 0:
            return None
        return top_px, bot_px


# ============ 帧源 ============
class FrameSource:
    """帧源协议：grab() 返回一帧 RGB uint8 ndarray（失败返回 None）。

    realtime=True 的帧源（真屏）由会话起一个截帧线程持续写邮箱；合成帧源默认同步直取，
    单测因此不依赖任何线程时序。"""

    realtime = False

    def grab(self):
        raise NotImplementedError

    def close(self):
        pass


class ArrayFrameSource(FrameSource):
    """合成帧源：按序吐给定帧（用完停在最后一帧）。无头测试与回放用。"""

    def __init__(self, frames):
        self._frames = list(frames)
        self.i = 0
        self.grabs = 0

    def grab(self):
        self.grabs += 1
        if not self._frames:
            return None
        f = self._frames[min(self.i, len(self._frames) - 1)]
        self.i += 1
        return f


def onscreen_ids_excluding(infos, exclude_pid, rect=None):
    """在屏窗口描述列表 → 去掉 exclude_pid 进程的窗口后的 windowNumber 列表（保持前后序）。

    rect=(x, y, w, h)（CG 全局坐标）给了就只留与之相交的窗口——少合成几个窗口就少花时间；
    没有 bounds 字段的窗口保守保留。键名用字符串字面量（PyObjC 里 kCGWindowNumber 等常量
    就等于这些字符串），这样本函数不依赖 Quartz、可以直接拿假列表测。"""
    ids = []
    for info in infos or ():
        try:
            if int(info.get("kCGWindowOwnerPID", -1)) == int(exclude_pid):
                continue
            num = int(info["kCGWindowNumber"])
        except Exception:
            continue
        if rect is not None:
            b = info.get("kCGWindowBounds")
            if b:
                try:
                    bx, by = float(b["X"]), float(b["Y"])
                    bw, bh = float(b["Width"]), float(b["Height"])
                    x, y, w, h = rect
                    if bx >= x + w or by >= y + h or bx + bw <= x or by + bh <= y:
                        continue
                except Exception:
                    pass
        ids.append(num)
    return ids


class CGFrameSource(FrameSource):
    """进程内 CoreGraphics 截帧（零子进程、零磁盘 I/O）。

    rect：CG 全局坐标（主屏左上原点、point），与 screencapture -R 同一套。

    **排除自家窗口**（2026-10-14）：旧实现靠 `BelowWindow(边框窗)` 的层级假设——只要有任何
    自家窗口不在边框窗之上（框选覆盖层 orderOut 还没被合成器撤掉、说明板、预览条），它就会
    被截进长图（id 841 首帧带着选区手柄与蓝边）。现在每帧取在屏窗口列表、去掉自家 PID 的
    全部窗口，用 CGWindowListCreateImageFromArray 只合成别人的窗口——与层级无关。
    窗口列表查询 ~0.15 ms，仍缓存 500 ms（窗口增删远慢于帧率）。
    失败回退：原 BelowWindow 路径 → 整屏在屏合成 → CGDisplayCreateImageForRect。
    window_list_fn：可注入（测试用假列表断言过滤），默认 CGWindowListCopyWindowInfo。
    """

    realtime = True
    LIST_TTL = 0.5

    def __init__(self, rect, below_window=None, exclude_pid=None, window_list_fn=None,
                 clock=None):
        import Quartz
        self._q = Quartz
        x, y, w, h = [float(v) for v in rect]
        self._rect_t = (x, y, w, h)
        self._rect = Quartz.CGRectMake(x, y, w, h)
        self._below = int(below_window) if below_window else None
        self._pid = os.getpid() if exclude_pid is None else int(exclude_pid)
        self._list_fn = window_list_fn or self._onscreen_infos
        self._clock = clock or time.monotonic
        self._ids = None
        self._ids_at = None
        # 显示器 id 只有最后一级回退才用：惰性查（构造时不碰 WindowServer 连接，
        # 无头单测里没有 CGS 初始化，提前调 CGGetDisplaysWithRect 会直接断言崩掉）。
        self._display = None
        self._display_ready = False

    def _display_id(self):
        if not self._display_ready:
            self._display_ready = True
            try:
                err, ids, cnt = self._q.CGGetDisplaysWithRect(self._rect, 1, None, None)
                if not err and cnt:
                    self._display = ids[0]
            except Exception:
                self._display = None
        return self._display

    def _onscreen_infos(self):
        q = self._q
        return q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID)

    def window_ids(self):
        """去掉自家进程后的在屏窗口 id（500 ms 缓存）。取不到返回 None（走回退路径）。"""
        now = self._clock()
        if self._ids is not None and self._ids_at is not None and now - self._ids_at < self.LIST_TTL:
            return self._ids
        try:
            infos = self._list_fn()
        except Exception:
            infos = None
        if infos is None:
            self._ids, self._ids_at = None, None
            return None
        self._ids = onscreen_ids_excluding(infos, self._pid, self._rect_t)
        self._ids_at = now
        return self._ids

    def _cgimage(self):
        q = self._q
        img = None
        ids = self.window_ids()
        if ids:
            try:
                # PyObjC 对这个函数有手写包装：Python int 列表会被正确打包成 CGWindowID 的
                # CFArray（2026-10-14 用 CGWindowListCreateDescriptionFromArray 回读核对过）。
                img = q.CGWindowListCreateImageFromArray(self._rect, ids, q.kCGWindowImageDefault)
            except Exception:
                img = None
        if img is None and self._below:
            try:
                img = q.CGWindowListCreateImage(
                    self._rect, q.kCGWindowListOptionOnScreenBelowWindow,
                    self._below, q.kCGWindowImageDefault)
            except Exception:
                img = None
        if img is None and not self._below:
            try:
                img = q.CGWindowListCreateImage(
                    self._rect, q.kCGWindowListOptionOnScreenOnly,
                    q.kCGNullWindowID, q.kCGWindowImageDefault)
            except Exception:
                img = None
        if img is None and self._display_id() is not None:
            try:
                img = q.CGDisplayCreateImageForRect(self._display, self._rect)
            except Exception:
                img = None
        return img

    def grab(self):
        q = self._q
        img = self._cgimage()
        if img is None:
            return None
        try:
            w = int(q.CGImageGetWidth(img))
            h = int(q.CGImageGetHeight(img))
            if w <= 0 or h <= 0:
                return None
            bpr = int(q.CGImageGetBytesPerRow(img))
            data = q.CGDataProviderCopyData(q.CGImageGetDataProvider(img))
            return bgra_to_rgb(data, w, h, bpr)
        except Exception as e:
            print("[shotbox] cg grab failed:", e, flush=True)
            return None


class FrameMailbox:
    """单格邮箱：截帧线程只管写最新帧，匹配线程只管取最新帧（旧帧直接被覆盖丢弃）。

    这样匹配慢的那一瞬不会让截帧排队变成「越积越旧」；截帧也不会被匹配拖慢。"""

    def __init__(self):
        self._cv = threading.Condition()
        self._frame = None
        self._seq = 0
        self.closed = False

    def put(self, frame):
        with self._cv:
            self._frame = frame
            self._seq += 1
            self._cv.notify_all()

    def close(self):
        with self._cv:
            self.closed = True
            self._cv.notify_all()

    def take(self, last_seq, timeout):
        """等一帧比 last_seq 新的帧。返回 (seq, frame)；超时或已关闭且无新帧返回 (last_seq, None)。"""
        with self._cv:
            self._cv.wait_for(lambda: self._seq != last_seq or self.closed, timeout)
            if self._seq == last_seq:
                return last_seq, None
            return self._seq, self._frame


# ============ 滚轮提示（权威外部测量）============
class HintCounter:
    """滚轮 delta 累计（**带符号**：向下浏览为正、向上为负）。

    空白页 / 冷启动没有像素锚，滚动事件是引擎唯一的先验；画布定位模型里它决定
    「去画布哪儿找这一帧」。旧版把净回滚归零（只认向下），向上翻聊天记录时提示永远是 0。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._px = 0.0
        self._auto = 0.0
        self.alive = False

    def add(self, dy_px):
        """向下浏览记正数（NSEvent 的 scrollingDeltaY 向下为负，调用方取反后传进来）。"""
        with self._lock:
            self.alive = True
            self._px += float(dy_px)

    def set_auto_step(self, px):
        """自动滚时引擎自己知道投了多少（带符号累计），用户没在滚时以它为提示。"""
        with self._lock:
            self._auto = float(px)

    def take(self, use_auto=False):
        with self._lock:
            if use_auto and not self.alive:
                return self._auto
            return self._px

    def consume(self, px=None):
        """帧已定位：扣掉这次取走的量（取走之后新到的滚轮量保留给下一帧）。"""
        with self._lock:
            if px is None or not self.alive:
                self._px = 0.0
            else:
                self._px -= float(px)


# ============ 自动滚 ============
class CallbackScroller:
    """把「滚一步」抽象成一个回调，测试里可注入合成页面的位移（px 带符号，负 = 向上）。"""

    def __init__(self, fn, available=True):
        self._fn = fn
        self._available = bool(available)
        self.steps = []
        self.prepared = 0

    def available(self):
        return self._available

    def request_access(self):
        return self._available

    def prepare(self):
        self.prepared += 1

    def scroll(self, px):
        self.steps.append(int(px))
        self._fn(int(px))

    def restore(self):
        pass


class CGScroller:
    """合成滚轮事件（像素单位）。

    0.9.2 之前的硬伤：事件投到 HID tap 时按**鼠标当前位置**路由，用户刚点完屏幕底部的
    「自动滚动」按钮，鼠标就停在面板上，滚轮事件根本进不了选区 → 「自动滚不动了」。
    修法：开始前把鼠标 warp 进选区中心（结束还原），同时对事件显式 CGEventSetLocation。

    **单位换算**（Retina 上不换算就必崩）：引擎整套都在**画布像素**里算（Retina 帧
    2 px = 1 pt），而滚轮事件的像素单位是 **point**。不除以缩放系数，0.55 帧高的步长
    会变成 1.1 帧高的实际位移 —— 每一步都没有重叠。
    方向：px > 0 向下浏览，px < 0 向上浏览（方向自探用）。
    """

    def __init__(self, rect, scale=None):
        import Quartz
        self._q = Quartz
        x, y, w, h = [float(v) for v in rect]
        self._rect = (x, y, w, h)
        self._center = Quartz.CGPointMake(x + w / 2.0, y + h / 2.0)
        self._origin = None
        # prepare() 把鼠标 warp 进选区就置位，restore() 归位后清位 —— 还原与否只看
        # 「warp 过没有」，不看会话结束时是不是还在 auto 模式。
        self._prepared = False
        self.scale = float(scale) if scale else self._display_scale()

    def _display_scale(self):
        """选区所在显示器的「每 point 多少像素」（Retina = 2.0）。"""
        q = self._q
        try:
            err, ids, cnt = q.CGGetDisplaysWithRect(
                q.CGRectMake(*self._rect), 1, None, None)
            if not err and cnt:
                did = ids[0]
                wide = float(q.CGDisplayPixelsWide(did))
                bounds_w = float(q.CGDisplayBounds(did).size.width)
                if bounds_w > 0 and wide > 0:
                    return wide / bounds_w
        except Exception:
            pass
        return 1.0

    # 本进程确认过一次「辅助功能已授权」就不再同步查：系统权限服务过载时这一查会卡几秒，
    # 而且 begin_capture 在主线程调。撤销由活探针发现并清掉（live_available）。
    granted = False

    def available(self):
        if CGScroller.granted:
            return True
        try:
            CGScroller.granted = bool(self._q.CGPreflightPostEventAccess())
            return CGScroller.granted
        except Exception:
            return False

    def live_available(self):
        """辅助功能活探针（子进程查，无进程内 TCC 缓存）：True / False / None（探针不可用）。"""
        try:
            from . import permissions
            r = permissions.live_check("accessibility")
        except Exception:
            return None
        if r is not None:
            CGScroller.granted = r
        return r

    def request_access(self):
        try:
            return bool(self._q.CGRequestPostEventAccess())
        except Exception:
            return False

    def prepare(self):
        q = self._q
        x, y, w, h = self._rect
        try:
            ev = q.CGEventCreate(None)
            p = q.CGEventGetLocation(ev)
            self._origin = (float(p.x), float(p.y))
            inside = (x <= p.x <= x + w) and (y <= p.y <= y + h)
        except Exception:
            self._origin, inside = None, False
        if not inside:
            try:
                q.CGWarpMouseCursorPosition(self._center)
                q.CGAssociateMouseAndMouseCursorPosition(True)
                self._prepared = True
            except Exception:
                pass

    def scroll(self, px):
        q = self._q
        pts = int(round(float(px) / (self.scale or 1.0)))          # 画布像素 → point
        if pts == 0:
            pts = 1 if px >= 0 else -1
        try:
            ev = q.CGEventCreateScrollWheelEvent(None, q.kCGScrollEventUnitPixel, 1, -pts)
            if ev is None:
                return
            q.CGEventSetLocation(ev, self._center)
            try:
                # 连续（惯性）标记：不带这个标记的像素滚轮事件在部分浏览器里
                # 会被当成一次「轮格跳跃」而放大成过冲；带上后是逐像素平滑滚动。
                q.CGEventSetIntegerValueField(ev, q.kCGScrollWheelEventIsContinuous, 1)
            except Exception:
                pass
            q.CGEventPost(q.kCGHIDEventTap, ev)
        except Exception as e:
            print("[shotbox] autoscroll post failed:", e, flush=True)

    def restore(self):
        if not self._prepared or not self._origin:
            return
        self._prepared = False
        try:
            self._q.CGWarpMouseCursorPosition(
                self._q.CGPointMake(self._origin[0], self._origin[1]))
        except Exception:
            pass


# ============ 画布灰度（定位用）============
class _GrayCanvas:
    """画布的全分辨率灰度（uint8）：两端都能长、按行随机取窗口。

    RGB 分段（parts）给 UI 预览与出图；定位要的是「画布任意一段的灰度」，从分段现拼太贵，
    所以并行维护一份灰度。uint8 存储（30000×1600 约 48 MB），帧侧灰度同样四舍五入，
    完全相同的内容比出来正好是 0。"""

    def __init__(self, rows):
        h, w = rows.shape
        self.w = w
        pad = max(h, 2048)
        self._buf = np.zeros((h + 2 * pad, w), dtype=np.uint8)
        self._top = pad
        self.h = h
        self._buf[pad:pad + h] = rows

    def _ensure(self, above, below):
        free_above = self._top
        free_below = self._buf.shape[0] - self._top - self.h
        if free_above >= above and free_below >= below:
            return
        pad = max(self.h // 2, 2048)
        new_above = max(free_above, above + pad) if free_above < above else free_above
        new_below = max(free_below, below + pad) if free_below < below else free_below
        buf = np.zeros((new_above + self.h + new_below, self.w), dtype=np.uint8)
        buf[new_above:new_above + self.h] = self._buf[self._top:self._top + self.h]
        self._buf, self._top = buf, new_above

    def append(self, rows):
        n = rows.shape[0]
        self._ensure(0, n)
        self._buf[self._top + self.h:self._top + self.h + n] = rows[:, :self.w]
        self.h += n

    def prepend(self, rows):
        n = rows.shape[0]
        self._ensure(n, 0)
        self._top -= n
        self._buf[self._top:self._top + n] = rows[:, :self.w]
        self.h += n

    def window(self, r0, r1):
        r0, r1 = max(0, int(r0)), min(self.h, int(r1))
        return self._buf[self._top + r0:self._top + r1]

    def put(self, rows, x0, x1, vals):
        """按画布行号（整数数组）改写 [x0, x1) 列（补悬浮元素遮住的正文用）。"""
        self._buf[self._top + rows, x0:x1] = vals


def _block_small(g, f):
    """f×f 块均值降采样（与 gray_small_fast 的整数块路径逐像素一致）。"""
    if f <= 1:
        return g.astype(np.float32, copy=False)
    h, w = g.shape
    hh, ww = (h // f) * f, (w // f) * f
    return g[:hh, :ww].reshape(hh // f, f, ww // f, f).mean(axis=(1, 3), dtype=np.float32)


def _longest_run(mask):
    best = cur = 0
    for v in mask:
        cur = cur + 1 if v else 0
        if cur > best:
            best = cur
    return best


def is_local_change(prev_small, next_small, row_tol=LOCAL_ROW_TOL,
                    max_frac=LOCAL_MAX_FRAC, max_run=LOCAL_MAX_RUN):
    """同一位置两帧逐行比：变化行少且集中成块 = 悬停高亮 / 动效 / 光标，不是滚动。

    滚动会让几乎每一行都变（内容整体位移）；局部变化只动一小块。"""
    h = min(prev_small.shape[0], next_small.shape[0])
    w = min(prev_small.shape[1], next_small.shape[1])
    if h <= 0 or w <= 0:
        return False
    d = np.abs(prev_small[:h, :w] - next_small[:h, :w]).mean(axis=1)
    changed = d > row_tol
    if not changed.any():
        return True
    return float(changed.mean()) < max_frac and _longest_run(changed) <= max_run * h


# ============ 视口内悬浮元素（卡 F）============
def static_salient_cols(prev_small, small, full_w, still_tol=2.0, salient_tol=24.0,
                        min_side=6, min_fill=0.5, max_frac=0.35):
    """两帧（同视口位置，降采样灰度）里「没变、又不像背景」的**成块**像素所在列段 → 全分辨率 [(c0, c1)]。

    帧已经动了（过了 idle 闸）还纹丝不动、且和背景（帧中位数）明显不同的实心块，就是悬浮元素。
    只认连通块（外接框两边 ≥ min_side 格、填充率 ≥ min_fill）：滚动后正文像素偶然撞值
    是零散的点，成不了块。找不到块、或列段合计超过帧宽 max_frac 返回 None。"""
    if prev_small is None:
        return None
    h = min(prev_small.shape[0], small.shape[0])
    w = min(prev_small.shape[1], small.shape[1])
    if h <= 0 or w <= 0:
        return None
    a, b = prev_small[:h, :w], small[:h, :w]
    bg = float(np.median(b[::4, ::4]))
    m = (np.abs(a - b) <= still_tol) & (np.abs(b - bg) > salient_tol)
    if int(m.sum()) < min_side * min_side:
        return None
    hit = np.zeros(w, dtype=bool)
    for r0, r1, c0, c1, npx in mask_boxes(m):
        if r1 - r0 >= min_side and c1 - c0 >= min_side and npx >= min_fill * (r1 - r0) * (c1 - c0):
            hit[max(0, c0 - 2):c1 + 2] = True       # 外扩 2 列（阴影 / 抗锯齿边）
    if not hit.any() or hit.mean() > max_frac:
        return None
    sx = full_w / float(small.shape[1])
    return [(int(c0 * sx), int(np.ceil(c1 * sx))) for c0, c1 in _row_runs(hit)]


def _row_runs(row):
    """一行布尔 → [(c0, c1), ...] 连续 True 段（c1 不含）。"""
    d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1)
    return list(zip(starts.tolist(), ends.tolist()))


def mask_boxes(cand):
    """候选布尔网格 → 8 连通块外接框 [(r0, r1, c0, c1, 像素数), ...]（行程并查集，纯 numpy + 少量 Python）。"""
    rows = np.flatnonzero(cand.any(axis=1))
    parent = []
    runs = []                           # (r, c0, c1, label)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    prev, prev_r = [], None
    for r in rows.tolist():
        cur = []
        for c0, c1 in _row_runs(cand[r]):
            lab = len(parent)
            parent.append(lab)
            if prev_r == r - 1:
                for pc0, pc1, plab in prev:
                    if pc0 <= c1 and c0 <= pc1:      # 8 连通：端点相邻也算
                        ra, rb = find(lab), find(plab)
                        if ra != rb:
                            parent[ra] = rb
            cur.append((c0, c1, lab))
            runs.append((r, c0, c1, lab))
        prev, prev_r = cur, r
    boxes = {}
    for r, c0, c1, lab in runs:
        k = find(lab)
        b = boxes.get(k)
        if b is None:
            boxes[k] = [r, r + 1, c0, c1, c1 - c0]
        else:
            b[0] = min(b[0], r)
            b[1] = max(b[1], r + 1)
            b[2] = min(b[2], c0)
            b[3] = max(b[3], c1)
            b[4] += c1 - c0
    return [tuple(b) for b in boxes.values()]


def _iou(a, b):
    y0, y1 = max(a[0], b[0]), min(a[1], b[1])
    x0, x1 = max(a[2], b[2]), min(a[3], b[3])
    inter = max(0, y1 - y0) * max(0, x1 - x0)
    ua = (a[1] - a[0]) * (a[3] - a[2]) + (b[1] - b[0]) * (b[3] - b[2]) - inter
    return inter / float(ua) if ua > 0 else 0.0


class FloatingMaskTracker:
    """视口内悬浮元素掩码：在降采样网格上逐像素累计「静止且与正文不一致」的证据。

    一对已定位的帧 A（画布位置 qa）、B（qb），d = qb - qa：B 视口 y 行看到的画布行 = A 视口 y+d 行。
    像素 (y, x) 的证据 = |A[y]-B[y]| 小（视口里没动） 且 |B[y]-A[y+d]| 或 |A[y]-B[y-d]| 大
    （同一画布位置另一帧看到的不是它 = 它不是正文）。正文像素在整数位移下与另一帧逐像素相等，
    动画块每帧在变（不静止），都不会累计证据。采样网格直接取全分辨率灰度的 [::f, ::f]
    （f 同 SEARCH_W 的降采样系数），行位移 d 在全分辨率上切片，没有亚块错位噪声。

    评估：证据 ≥ FLOAT_MIN_HITS 且 ≥ 2×反证 的像素 → 外扩 1 格连块 → 外接框过面积闸 →
    连续 FLOAT_STABLE 次评估一致（块数相同、逐块 IoU ≥ 0.5）即冻结，之后不再变。
    boxes：冻结后的块（全分辨率、裁剪后视口坐标，(y0, y1, x0, x1)，已外扩 FLOAT_MARGIN_PX）。"""

    def __init__(self, h, w):
        self.h, self.w = int(h), int(w)
        self.f = f = max(1, int(round(self.w / float(SEARCH_W))))
        self.hs, self.ws = -(-self.h // f), -(-self.w // f)
        self.ev = np.zeros((self.hs, self.ws), dtype=np.int16)
        self.neg = np.zeros((self.hs, self.ws), dtype=np.int16)
        # 近期静止度（指数滑动，每对帧折半）：候选还要求最近两三对都静止 ——
        # 动画块偶尔撞色「静止」一次攒下的证据，因此成不了块
        self.recent = np.zeros((self.hs, self.ws), dtype=np.float32)
        self.pairs = 0
        self._prev = None
        self._stable = 0
        self.boxes = None

    @property
    def frozen(self):
        return self.boxes is not None

    def _shifted(self, g, off):
        """g 的采样网格整体按全分辨率行偏移 off 取值（采样行 k 取 g[k*f + off]），越界处为 NaN。"""
        f, h = self.f, self.h
        out = np.full((self.hs, self.ws), np.nan, dtype=np.float32)
        k_lo = max(0, -(off // f))
        k_hi = min(self.hs, (h - 1 - off) // f + 1) if h - 1 - off >= 0 else 0
        if k_hi > k_lo:
            out[k_lo:k_hi] = g[k_lo * f + off:(k_hi - 1) * f + off + 1:f, ::f]
        return out

    def observe(self, ga, gb, d):
        """喂一对已定位帧的全分辨率灰度（裁剪后，同尺寸）与位移 d（全分辨率 px）。冻结时返回 True。

        mine = 本帧该像素；other = 另一帧在**同一画布位置**看到的；mine 静止且与 other 不一致时，
        还要确认 other 才是正文（否则 mine 可能只是「别处悬浮块」在这对帧里的影子）：
        ① other 所在视口位置满足正文的平移一致性（它在本帧的值 = 第三个视口位置在另一帧的值）；
        ② 或 mine 比 other 更不像背景（帧中位数）—— 等步长下 ① 验不了时的先验：悬浮元素是看得见的。
        动画块每帧在变：自身不静止不取证，它的影子过不了 ①、②。"""
        if self.frozen or ga.shape != (self.h, self.w) or gb.shape != (self.h, self.w):
            return self.frozen
        f, d = self.f, int(d)
        a, b = ga[::f, ::f], gb[::f, ::f]
        static = np.abs(a - b) <= FLOAT_STATIC_TOL
        bg = float(np.median(b[::4, ::4]))
        ev = np.zeros(a.shape, dtype=bool)
        cons = np.zeros(a.shape, dtype=bool)
        with np.errstate(invalid="ignore"):
            for mine, g_other, g_mine, sgn in ((b, ga, gb, 1), (a, gb, ga, -1)):
                other = self._shifted(g_other, sgn * d)          # 同一画布行，另一帧
                df = np.abs(mine - other)                        # NaN（越界）比较全为 False
                inc = df > FLOAT_INCON_TOL
                cons |= df <= FLOAT_CONS_TOL
                # other 的视口位置在本帧的值 vs 再平移一次在另一帧的值（同一画布行）
                content = np.abs(self._shifted(g_mine, sgn * d) -
                                 self._shifted(g_other, sgn * 2 * d)) <= FLOAT_CONS_TOL
                salient = np.abs(mine - bg) > np.abs(other - bg) + 2.0
                ev |= inc & (content | salient)
        self.ev += ev & static
        self.recent *= 0.5
        self.recent += 0.5 * static
        self.neg += cons & ~static
        self.pairs += 1
        boxes = self.evaluate()
        if boxes and self._prev is not None and len(boxes) == len(self._prev) and \
           all(max(_iou(b, p) for p in self._prev) >= 0.5 for b in boxes):
            self._stable += 1
        else:
            self._stable = 1 if boxes else 0
        self._prev = boxes
        if boxes and self._stable >= FLOAT_STABLE:
            m = max(FLOAT_MARGIN_PX, f)
            self.boxes = [(max(0, y0 - m), min(self.h, y1 + m), max(0, x0 - m), min(self.w, x1 + m))
                          for y0, y1, x0, x1 in boxes]
        return self.frozen

    def evaluate(self):
        """当前证据 → 通过面积闸的块 [(y0, y1, x0, x1)]（全分辨率，未外扩）；不成立返回 []。"""
        if self.pairs < FLOAT_MIN_HITS:
            return []
        cand = (self.ev >= FLOAT_MIN_HITS) & (self.ev >= 2 * self.neg) & (self.recent >= 0.7)
        n = int(cand.sum())
        if n == 0 or n > FLOAT_TOTAL_MAX * cand.size:
            return []
        grow = cand.copy()                           # 外扩 1 格：均匀色块只有边缘有证据，靠它连成一块
        grow[1:] |= cand[:-1]
        grow[:-1] |= cand[1:]
        g2 = grow.copy()
        g2[:, 1:] |= grow[:, :-1]
        g2[:, :-1] |= grow[:, 1:]
        f, area = self.f, float(self.h * self.w)
        out, total = [], 0.0
        for r0, r1, c0, c1, _npx in mask_boxes(g2):
            y0, y1 = r0 * f, min(self.h, r1 * f)
            x0, x1 = c0 * f, min(self.w, c1 * f)
            if y1 - y0 < FLOAT_MIN_PX or x1 - x0 < FLOAT_MIN_PX:
                continue
            a = (y1 - y0) * (x1 - x0) / area
            if a >= FLOAT_BLOCK_MAX:
                continue
            out.append((y0, y1, x0, x1))
            total += a
        if total >= FLOAT_TOTAL_MAX:
            return []
        out.sort()
        return out


# ============ 会话状态机 ============
class ScrollCaptureSession:
    """一次滚动截图会话：吃帧 → 定位到画布 → 双向生长（单一事实源，预览 = 结果）。

    参数全部可注入（时钟 / sleep / 帧源 / 滚动器），整台状态机能在没有屏幕、
    没有 AppKit 的环境里跑完整流程。

    状态（on_status 回调，UI 按名字映射文案，名字是契约不能改）：
      capturing / gap / edge / full / not_scrollable / auto_failed / need_access /
      need_screen / bottom_uncertain / done / error
    feed() 结果：first / appended / prepended / covered / idle / local_change / gap / full
    """

    def __init__(self, source, *, view_h_px=0, auto=True, scroller=None, hints=None,
                 stop=None, clock=None, sleep_fn=None,
                 max_frames=600, max_canvas_px=MAX_CANVAS_PX,
                 max_grab_fail=GRAB_FAIL_MAX, stall_seconds=STALL_SECONDS,
                 settle_ms=SETTLE_MAX_S * 1000, poll_ms=SETTLE_POLL_S * 1000, manual_fps=20.0,
                 step_frac=STEP_MAX_FRAC, min_step_frac=STEP_MIN_FRAC,
                 settle_min_ms=SETTLE_MIN_S * 1000, stable_n=SETTLE_STABLE_N,
                 idle_wait_ms=IDLE_WAIT_S * 1000, edge_hold_ms=EDGE_HOLD_S * 1000,
                 edge_streak=EDGE_STREAK, overlap_frac=OVERLAP_MIN_FRAC, gap_retries=GAP_RETRIES,
                 on_progress=None, on_status=None, sync=None, grab_fps=GRAB_FPS,
                 access_probe=None, screen_probe=None):
        self.source = source
        self.auto = bool(auto)
        self.mode = "auto" if auto else "manual"
        self.scroller = scroller
        # 权限活探针（卡 G：进程内 preflight 撤销后仍是 True）。返回 True / False / None，
        # 只有明确 False 才算没权限。access_probe 默认取 scroller.live_available（真滚动器
        # 才有；合成滚动器没有 = 不探）；screen_probe 默认不探（UI 注入）。
        self.access_probe = access_probe if access_probe is not None \
            else getattr(scroller, "live_available", None)
        self.screen_probe = screen_probe
        self.hints = hints if hints is not None else HintCounter()
        self.stop = stop if stop is not None else threading.Event()
        # 真屏帧源走截帧线程 + 邮箱；合成帧源同步直取（单测确定性）
        self.sync = (not getattr(source, "realtime", False)) if sync is None else bool(sync)
        # 合成帧源没注入时钟 → 虚拟时钟（每次等待按时长推进），闭环节奏的毫秒级判据
        # 在无头测试里也确定可复现，且不真睡。
        self._vt = 0.0 if (self.sync and clock is None) else None
        self.clock = clock or (self._vclock if self._vt is not None else time.monotonic)
        self._sleep_fn = sleep_fn
        self.max_frames = int(max_frames)
        self.max_canvas_px = int(max_canvas_px)
        self.max_grab_fail = int(max_grab_fail)
        self.stall_seconds = float(stall_seconds)
        self.settle_ms = float(settle_ms)
        self.poll_ms = float(poll_ms)
        self.poll_s = max(0.0, self.poll_ms / 1000.0)
        self._tick_s = self.poll_s or VIRTUAL_TICK_S
        self.settle_min_s = max(0.0, float(settle_min_ms) / 1000.0)
        self.stable_n = max(2, int(stable_n))
        self.idle_wait_s = max(0.0, float(idle_wait_ms) / 1000.0)
        self.edge_hold_s = max(0.0, float(edge_hold_ms) / 1000.0)
        self.edge_n = max(1, int(edge_streak))
        self.overlap_frac = float(overlap_frac)
        self.step_frac = float(step_frac)
        self.min_step_frac = float(min_step_frac)
        self.gap_retries = max(0, int(gap_retries))
        self.manual_interval = 1.0 / float(manual_fps or 20.0)
        self.on_progress = on_progress
        self.on_status = on_status
        self.grab_fps = float(grab_fps or GRAB_FPS)
        self._mailbox = None
        self._grab_thread = None
        self._grab_stop = threading.Event()
        self._mail_seq = 0
        self._grabbed_bg = 0

        self.view_h_px = int(view_h_px or 0)
        self._set_step_bounds(self.view_h_px or 600)
        self._downstepped = False

        # —— 画布（单一事实源）——
        self.parts = []            # 已接内容分段（裁掉 chrome 之后的 RGB），自上而下
        self.header = None         # 固定表头（只出现一次，来自画布最顶那一帧）
        self.crop = None           # (top_px, bot_px)；None = 还没判定
        self.canvas_h = 0
        self.pos = 0               # 最近一次定位成功的帧顶在画布坐标里的位置
        self._gc = None            # _GrayCanvas
        self._top_raw = None       # 定义画布顶的那一帧（未裁剪原始帧，出表头用）
        self._bot_raw = None       # 定义画布底的那一帧（出底栏用）
        self._last_raw = None      # 兼容旧字段：= _bot_raw
        self._raw_hist = []        # 判定前保留的原始帧（判定成立时用来重建画布）
        self._band = StaticBandTracker()
        self._last_shift = 0       # 最近一次定位相对上次位置移了多少（自动模式判「动没动」）

        self.prev_small = None     # 最近一帧非 idle 帧的降采样灰度（idle 闸 / 局部变化基准）
        self.base_shape = None

        # —— 统计 ——
        self.n_used = 0            # 让画布长了的帧数（含首帧）
        self.gap_streak = 0
        self.gaps = 0
        self.covered = 0
        self.local_changes = 0
        self._grew_down = False
        self._grew_up = False
        self.frames_grabbed = 0
        self.frames_processed = 0
        self.grab_fail_streak = 0  # 连续取帧失败次数（权限被收回 / 显示器拔掉）
        self._stall_since = None   # 画布上次增长的时刻（墙钟停滞判定基准）
        self._stall_h = 0
        self.started_at = None
        self.ended_at = None
        self.status = "idle"
        self.edge_streak = 0
        self.access = "granted" if auto else "n/a"
        self._last_hint = 0.0
        # —— 自动滚方向 ——
        self._auto_dir = 1
        self._auto_moved = False
        self._auto_probed = False
        self._auto_acc = 0.0
        self._gap_tries = 0        # 自动模式连续 gap 重试次数（接上即清零）
        self._pending_back = None  # gap 后下一步要反向滚的量（px，带符号）
        self._edge_since = None    # 第一次「到边候选」那一步投滚轮的时刻
        # —— 视口内悬浮元素（卡 F）——
        self._float_reset()
        self._robust_ok = True     # 去列重定位闸（见 feed）
        self._orphans = []         # 画布只有首帧时接不上的帧 (raw, hint)，见 REANCHOR_GAPS
        self.reanchors = 0
        self._dump_dir = os.environ.get("SHOTBOX_SCROLL_DUMP") or None   # 调试帧转储，正式包不设
        self._dump_log = []
        self.float_ms = 0.0        # 悬浮元素逻辑累计耗时（性能用例读）
        self.float_calls = 0

    # —— 兼容旧字段名（UI / e2e / 旧测试在读）——
    @property
    def miss_total(self):
        return self.gaps

    @property
    def miss_streak(self):
        return self.gap_streak

    @property
    def bottom_streak(self):
        return self.edge_streak

    @bottom_streak.setter
    def bottom_streak(self, v):
        # UI 的 toggle_auto 点 ▶ 时清零（没有 setter 时那一行会抛 AttributeError）
        self.edge_streak = int(v)
        self._edge_since = None

    # ---------- 基础设施 ----------
    def _vclock(self):
        return self._vt

    def _sleep(self, sec):
        if sec <= 0:
            return
        if self._vt is not None:
            self._vt += sec                 # 虚拟时钟：合成帧源不真睡
            if self._sleep_fn is not None:
                self._sleep_fn(sec)
            return
        if self._sleep_fn is not None:
            self._sleep_fn(sec)
        else:
            self.stop.wait(sec)

    def _poll_sleep(self, t_last):
        """两次采样之间补足到 poll 间隔（真屏：邮箱取帧本身会等下一帧，这里只补差额）。"""
        if self._vt is not None:
            self._sleep(self._tick_s)
            return
        if self.sync:
            self._sleep(self.poll_s)
            return
        self._sleep(max(0.0, self.poll_s - (self.clock() - t_last)))

    def _set_step_bounds(self, content_h):
        content_h = max(1, int(content_h))
        self.max_step_px = max(40, int(content_h * self.step_frac))
        self.min_step_px = max(24, int(content_h * self.min_step_frac))
        self.step_px = self.max_step_px

    def _content_h(self):
        h = self.base_shape[0] if self.base_shape else (self.view_h_px or 600)
        if self.crop:
            h = h - int(self.crop[0]) - int(self.crop[1])
        return max(1, int(h))

    def _stopped(self):
        try:
            return self.stop.is_set()
        except Exception:
            return False

    def _set_status(self, s):
        if s == self.status:
            return
        self.status = s
        if self.on_status:
            try:
                self.on_status(s)
            except Exception:
                pass

    def _notify(self):
        """只通知「画布变了」——缩放 / 编码预览是 UI 线程的活，绝不在匹配线程做。"""
        if self.on_progress:
            try:
                self.on_progress(self)
            except Exception:
                pass

    def _grab_dead(self):
        """连续取帧失败到阈值 = 画面这条路断了（屏幕录制权限被收回、外接屏被拔）。"""
        return self.grab_fail_streak >= self.max_grab_fail

    # ---------- 采样管线 ----------
    def _grab_loop(self):
        mb = self._mailbox
        interval = 1.0 / self.grab_fps
        try:
            while not self._grab_stop.is_set() and not self._stopped():
                t0 = time.monotonic()
                try:
                    f = self.source.grab()
                except Exception as e:
                    print("[shotbox] grab thread error:", e, flush=True)
                    f = None
                if f is not None:
                    self._grabbed_bg += 1
                mb.put(f)
                self._grab_stop.wait(max(0.0, interval - (time.monotonic() - t0)))
        finally:
            mb.close()

    def _start_grabber(self):
        if self.sync or self._grab_thread is not None:
            return
        self._mailbox = FrameMailbox()
        self._grab_stop.clear()
        self._grab_thread = threading.Thread(target=self._grab_loop, name="shotbox-grab",
                                             daemon=True)
        self._grab_thread.start()

    def _stop_grabber(self):
        self._grab_stop.set()
        t = self._grab_thread
        if t is not None:
            t.join(timeout=1.0)
        self._grab_thread = None

    def _next_frame(self):
        if self.sync:
            return self.source.grab()
        seq, f = self._mailbox.take(self._mail_seq, timeout=0.5)
        self._mail_seq = seq
        return f

    def _grab(self):
        f = self._next_frame()
        if f is None:
            self.grab_fail_streak += 1
            if self._grab_dead():
                self._set_status("error")
            return None
        self.grab_fail_streak = 0
        # 处理帧数 = 匹配线程真正取到并看过的帧（手动：每帧都进 feed；自动：稳定等待里
        # 逐帧比对的也算 —— 它们同样是采样，决定了「滚完多久能判停稳」）
        self.frames_processed += 1
        if self.sync:
            self.frames_grabbed += 1
        if self.base_shape is None:
            self.base_shape = (f.shape[0], f.shape[1])
            return f
        bh, bw = self.base_shape
        if f.shape[0] != bh or f.shape[1] != bw:
            # 分辨率抖动（切屏 / 缩放变化）：裁到共同尺寸，绝不让 vstack 炸掉整次会话
            h = min(bh, f.shape[0])
            w = min(bw, f.shape[1])
            f = f[:h, :w]
            self.base_shape = (h, w)
        return f

    # ---------- 画布 ----------
    @property
    def screens(self):
        """已接了几屏（给 UI 显示，比像素数直观）。"""
        if not self.view_h_px:
            return 0.0
        return round(self.canvas_h / float(self.view_h_px), 1)

    def _crop_frame(self, rgb):
        if not self.crop:
            return rgb
        top, bot = self.crop
        h = rgb.shape[0]
        return rgb[top:h - bot] if bot else rgb[top:]

    @staticmethod
    def _gray(cropped):
        """全分辨率灰度，四舍五入到整数（与 uint8 画布灰度同一量化，相同内容差值恰为 0）。"""
        g = gray_full(cropped)
        np.rint(g, out=g)
        return g

    def _set_header(self):
        if self.crop and self.crop[0] and self._top_raw is not None:
            self.header = self._top_raw[:self.crop[0]].copy()
        else:
            self.header = None

    # ---------- 视口内悬浮元素（卡 F）----------
    # 画布绝对坐标 abs = 画布行号 - _up（_up = 累计往上接的行数），往上接不会让旧记录失效。
    def _float_reset(self):
        self._fm = None            # FloatingMaskTracker（crop 判定后按内容带尺寸建）
        self._fm_anchor = None     # (abs_pos, gf)：最近一次取证的帧
        self._up = 0
        self._keep = []            # 最近 FLOAT_KEEP 帧 (abs_pos, 裁剪后 RGB)
        self._prov = []            # 画布分段来源 (abs_a0, abs_a1, 来源帧 abs_pos)
        self._holes = []           # 待补区域 [abs_a0, x0, x1, need(bool), forb(bool, 按视口行)]
        self._owned = []           # 已拷贝成独立数组的分段（补像素写它们，不写回原始帧）
        self._forb = None          # 每个掩码块：视口里哪些行在同列范围内被掩码占着
        self.float_cap = None      # 冻结后自动滚步长上限（保证每段被遮处都有另一帧露出）

    @property
    def floating_boxes(self):
        return self._fm.boxes if self._fm is not None and self._fm.frozen else None

    def _float_after_place(self, q, cropped, gf, strip):
        """一帧定位成功（q = 帧顶 abs 位置；strip = 本帧新并入的 abs 行段或 None）之后：
        记来源 → 取证 / 冻结 → 给新段开洞 → 用本帧补所有能补的洞。"""
        t0 = time.perf_counter()
        if strip is not None:
            self._prov.append((strip[0], strip[1], q))
        # 保留帧按位置去重：自动滚重试 / 手动微调会在同一位置附近连出很多帧，
        # 全留就把真正有用的「别的位置」挤出去了（同一位置附近只留最新一帧）
        near = max(FLOAT_MIN_SHIFT, cropped.shape[0] // 8)
        self._keep = [k for k in self._keep if abs(k[0] - q) >= near]
        self._keep.append((q, cropped))
        if len(self._keep) > FLOAT_KEEP:
            self._keep.pop(0)
        fm = self._fm
        if fm is not None and fm.frozen:
            if strip is not None:
                self._open_holes(strip[0], strip[1], q, fill_from_keep=True)
            self._fill_from(q, cropped)
        elif self.crop is not None:
            # 取证只在静态带判定之后（坐标是裁剪后的内容带，固定表头 / 底栏天然不在里面），
            # 且滚动已确认（画布至少接过 1 段）
            a = self._fm_anchor
            if a is None or a[1].shape != gf.shape:
                self._fm_anchor = (q, gf)
            elif abs(q - a[0]) >= FLOAT_MIN_SHIFT:
                if self.n_used >= 2:
                    if fm is None:
                        fm = self._fm = FloatingMaskTracker(gf.shape[0], gf.shape[1])
                    if fm.observe(a[1], gf, q - a[0]):
                        self._float_freeze()
                        self._fill_from(q, cropped)
                        self._fm_anchor = None
                if self._fm_anchor is not None:
                    self._fm_anchor = (q, gf)
        self.float_ms += (time.perf_counter() - t0) * 1000.0
        self.float_calls += 1

    def _float_freeze(self):
        """掩码刚冻结：算每块的禁用行、自动滚步长上限，并回填冻结前已经并进画布的段。"""
        boxes = self._fm.boxes
        h = self._fm.h
        self._forb = []
        for y0, y1, x0, x1 in boxes:
            forb = np.zeros(h, dtype=bool)
            for b in boxes:
                if b[2] < x1 and x0 < b[3]:
                    forb[b[0]:b[1]] = True
            self._forb.append(forb)
        # 步长 ≤ max(块顶, 帧高 - 块底)：被遮的那几行在下一帧一定露在块外（往下 / 往上滚都成立）
        cap = min(max(y0, h - y1) for y0, y1, _x0, _x1 in boxes)
        tallest = max(y1 - y0 for y0, y1, _x0, _x1 in boxes)
        self.float_cap = int(cap) if cap > tallest else None
        self._fm_anchor = None
        for a0, a1, src in self._prov:
            self._open_holes(a0, a1, src, fill_from_keep=True)

    def _open_holes(self, a0, a1, src, fill_from_keep):
        """来源帧 src 并入的 abs 行段 [a0, a1) 里落在掩码块下的部分 → 新洞（再用保留帧补）。"""
        new = []
        for i, (y0, y1, x0, x1) in enumerate(self._fm.boxes):
            r0, r1 = max(a0, src + y0), min(a1, src + y1)
            if r1 > r0:
                new.append([r0, x0, x1, np.ones(r1 - r0, dtype=bool), self._forb[i]])
        if not new:
            return
        self._holes.extend(new)
        if fill_from_keep:
            for q, rgb in reversed(self._keep):
                self._fill_from(q, rgb, holes=new)

    def _fill_from(self, q, rgb, holes=None):
        """用帧 (q, rgb) 补洞：洞里每一行在这帧的视口行若不在同列掩码内，就取这帧的像素。"""
        h = rgb.shape[0]
        for hole in (self._holes if holes is None else holes):
            a0, x0, x1, need, forb = hole
            if not need.any():
                continue
            v = np.arange(a0, a0 + need.shape[0]) - q
            ok = need & (v >= 0) & (v < h)
            if not ok.any():
                continue
            idx = np.flatnonzero(ok)
            idx = idx[~forb[np.minimum(v[idx], forb.shape[0] - 1)]]
            if idx.size == 0 or x1 > rgb.shape[1]:
                continue
            self._write_canvas(a0 + idx, x0, x1, rgb[v[idx], x0:x1])
            need[idx] = False
        self._holes = [hh for hh in self._holes if hh[3].any()]

    def _write_canvas(self, abs_rows, x0, x1, pix):
        """把 pix（n 行 × [x0, x1) 列）写进画布 abs 行（RGB 分段 + 灰度画布同步改）。"""
        crow = abs_rows + self._up
        start = 0
        for i, part in enumerate(self.parts):
            end = start + part.shape[0]
            sel = (crow >= start) & (crow < end)
            if sel.any():
                if not any(part is o for o in self._owned):
                    part = part.copy()          # 分段多是原始帧的视图：写副本，不改保留帧
                    self.parts[i] = part
                    self._owned.append(part)
                part[crow[sel] - start, x0:x1] = pix[sel]
            start = end
        g = gray_full(pix)
        np.rint(g, out=g)
        self._gc.put(crow, x0, x1, g.astype(np.uint8))

    def _accept_first(self, rgb, gf, small, raw):
        self.parts = [rgb]
        self._gc = _GrayCanvas(gf.astype(np.uint8))
        self.prev_small = small
        self.canvas_h = rgb.shape[0]
        self.pos = 0
        self.n_used = 1
        self._top_raw = self._bot_raw = self._last_raw = raw
        self._last_shift = 0
        self._set_header()
        self._float_after_place(-self._up, rgb, gf, (-self._up, -self._up + rgb.shape[0]))

    def _locate(self, gf, small, guess, radius, measured, exact=None, drop=None):
        """在画布 [guess-radius, guess+radius] 的位置范围里找这一帧。返回 (pos, conf)。

        drop：定位时不看的全分辨率列段 [(c0, c1), ...]（悬浮元素所在列：它在帧里、
        也可能以早先的副本留在画布里，两处都会把像素级一致闸的带拉过阈值）。"""
        h, w = gf.shape
        f = max(1, int(round(w / float(SEARCH_W))))
        if f > 1 and small.shape[0] == h // f:
            frs = small
        else:
            f, frs = 1, gf                      # PIL 任意比例路径：直接在全分辨率上找
        r0 = max(0, int(np.floor(guess - radius)))
        r1 = min(self.canvas_h, int(np.ceil(guess + radius)) + h)
        if r1 - r0 < max(16, h // 8):
            return None, "miss"
        win = self._gc.window(r0, r1)
        if drop:
            keep = np.ones(frs.shape[1], dtype=bool)
            for c0, c1 in drop:
                keep[max(0, int(c0) // f):max(0, -(-int(c1) // f))] = False
            cols = np.flatnonzero(keep)
            if cols.size < max(8, frs.shape[1] // 3):
                return None, "miss"
            # 去掉的列不能带走帧里大部分纹理：剩下的全是底色时像素级一致闸会「无纹理放行」，
            # 零重叠的帧也能被放上去（10-15 单测实测）。悬浮元素面积小，纹理主要在正文里。
            e = np.abs(np.diff(frs, axis=0)).sum(axis=0)
            tot = float(e.sum())
            if tot <= 0 or float(e[cols].sum()) < 0.6 * tot:
                return None, "miss"
            full = (cols[:, None] * f + np.arange(f)[None, :]).ravel()
            frs = frs[:, cols]
            gf = gf[:, full]
            winf = win[:, full].astype(np.float32)
        else:
            winf = win.astype(np.float32)
        wins = _block_small(winf, f)
        p, conf = stitch.locate_in_canvas(
            wins, frs, (guess - r0) / float(f), radius / float(f),
            canvas_full=winf, frame_full=gf, measured=measured, ratio=f, exact=exact)
        if p is None:
            return None, conf
        return r0 + int(p), conf

    def _place(self, cropped, gf, small, raw, hint_px, drop=None, wide=True):
        """定位 + 并入画布。返回 feed 结果；定位失败返回 None。"""
        h = cropped.shape[0]
        hint = float(hint_px or 0.0)
        guess = self.pos + hint
        radius = max(SEARCH_R_FRAC * h, abs(hint) * 0.5 + 60.0)
        # 先窄窗（预测位置附近），找不到 → 宽窗（最近 3 屏）；两次都要求像素级一致。
        pos, _conf = self._locate(gf, small, guess, radius, measured=abs(hint) >= 2,
                                  exact=EXACT_MAD, drop=drop)
        if pos is None and wide:
            pos, _conf = self._locate(gf, small, float(self.pos), FALLBACK_R_FRAC * h,
                                      measured=False, exact=EXACT_MAD, drop=drop)
        if pos is None:
            return None
        self.gap_streak = 0
        self._last_shift = pos - self.pos
        ext_up = -pos
        ext_dn = pos + h - self.canvas_h
        if ext_up >= MIN_SCROLL_PX and float(gf[:ext_up].std()) >= FEATURELESS_STD:
            # 帧顶越过画布顶：往上接（回弹露出的纯色底不接——真内容下一帧会带着它一起进来）
            self.parts.insert(0, cropped[:ext_up])
            self._gc.prepend(gf[:ext_up].astype(np.uint8))
            self.canvas_h += ext_up
            self.pos = 0
            self._up += ext_up
            strip = (-self._up, -self._up + ext_up)
            self._top_raw = raw
            self._set_header()
            self._grew_up = True
            self.n_used += 1
            res = "prepended"
        elif ext_dn >= MIN_SCROLL_PX and float(gf[h - ext_dn:].std()) >= FEATURELESS_STD:
            self.parts.append(cropped[h - ext_dn:])
            self._gc.append(gf[h - ext_dn:].astype(np.uint8))
            strip = (self.canvas_h - self._up, self.canvas_h + ext_dn - self._up)
            self.canvas_h += ext_dn
            self.pos = pos
            self._bot_raw = self._last_raw = raw
            self._grew_down = True
            self.n_used += 1
            res = "appended"
        else:
            self.pos = pos
            self.covered += 1
            self._float_after_place(pos - self._up, cropped, gf, None)
            return "covered"
        self._float_after_place(self.pos - self._up, cropped, gf, strip)
        if self.canvas_h >= self.max_canvas_px:
            return "full"
        return res

    def feed(self, rgb, hint_px=0.0):
        """喂一帧。返回 first / appended / prepended / covered / idle / local_change / gap / full。

        hint_px：上一次定位成功以来累计的滚轮量（全分辨率 px，带符号，向下为正）。"""
        res = self._feed(rgb, hint_px)
        if self._dump_dir:
            self._dump_frame(rgb, hint_px, res)
        return res

    # ---------- 调试转储（只在环境变量 SHOTBOX_SCROLL_DUMP=<目录> 下生效，正式包永不设）----------
    def _dump_frame(self, rgb, hint_px, res):
        try:
            os.makedirs(self._dump_dir, exist_ok=True)
            n = len(self._dump_log)
            np.savez(os.path.join(self._dump_dir, "%04d.npz" % n), rgb=np.asarray(rgb, dtype=np.uint8))
            self._dump_log.append({"i": n, "hint": float(hint_px or 0.0), "res": res,
                                   "pos": int(self.pos), "canvas_h": int(self.canvas_h),
                                   "mode": self.mode, "t": round(float(self.clock()), 4)})
        except Exception as e:
            print("[shotbox] scroll dump failed:", e, flush=True)

    def _dump_meta(self):
        if not self._dump_dir:
            return
        try:
            import json
            os.makedirs(self._dump_dir, exist_ok=True)
            meta = {"view_h_px": self.view_h_px, "auto": self.auto,
                    "crop": list(self.crop) if self.crop else None,
                    "frames": self._dump_log, "stats": self.stats()}
            with open(os.path.join(self._dump_dir, "meta.json"), "w") as fh:
                json.dump(meta, fh, ensure_ascii=False, indent=1)
        except Exception as e:
            print("[shotbox] scroll dump meta failed:", e, flush=True)

    def _feed(self, rgb, hint_px=0.0):
        raw = rgb
        cropped = self._crop_frame(rgb)
        gf = self._gray(cropped)
        small, _ratio = gray_small_fast(gf)
        if self.prev_small is None:
            self._accept_first(cropped, gf, small, raw)
            if self.crop is None:
                self._raw_hist = [(raw, 0.0)]
            return "first"
        if frame_mad(small, self.prev_small) < IDLE_MAD:
            return "idle"
        # —— 静态带判定必须在匹配之前、且不依赖匹配成功 ——
        # 固定表头正是「纹理最强」的那条带，未判定前会把定位往「没动」拽；
        # 而判定本身只需要「页面动过了」（mad 已经过闸），不需要知道动了多少。
        if self.crop is None:
            # 连同当时的滚动提示一起留着：判定成立后重放这几帧重建画布时，
            # 提示是空白页/弱纹理页唯一的先验，丢了重放就可能解错位置。
            self._raw_hist.append((raw, float(hint_px or 0.0)))
            if len(self._raw_hist) > 6:
                self._raw_hist.pop(0)
            band = self._band.observe(self.prev_small, small, _ratio)
            if band is not None:
                res = self._apply_crop(band[0], band[1])
                if res is not None:
                    return res
            elif self._band.decided:
                self.crop = (0, 0)          # 判过了没有 chrome：不再保留原始帧
                self._raw_hist = []
        prev_small = self.prev_small
        self.prev_small = small
        res = self._place(cropped, gf, small, raw, hint_px)
        if res is not None:
            self._robust_ok = True
            self._orphans = []
            return res
        if is_local_change(prev_small, small):
            self.local_changes += 1
            return "local_change"
        if self._robust_ok:
            # 去列重定位每试一次 ~15～60 ms（Retina 帧）：一段连续 gap 里只试第一帧，试不中就等
            # 下一次正常接上再开 —— 手动快滚时多卡一两百毫秒，下一帧就和画布没有重叠了
            res = self._place_robust(cropped, gf, small, raw, hint_px, prev_small)
            if res is not None:
                self._orphans = []
                return res
            self._robust_ok = False
        self.gap_streak += 1
        self.gaps += 1
        if self.n_used == 1:
            self._orphans.append((raw, float(hint_px or 0.0)))
            if len(self._orphans) >= REANCHOR_GAPS:
                return self._reanchor()
        return "gap"

    def _reanchor(self):
        """画布只有首帧、之后连续 REANCHOR_GAPS 帧都接不上：首帧多半不属于这次滚动
        （截在页面换位 / 重绘中途），或者第一步就丢了。与其整次会话以「没接到内容」收场，
        不如从第一张接不上的帧重建画布，再把旧首帧和其余接不上的帧重放一遍（能接上的照样接上）。"""
        frames = self._orphans
        self._orphans = []
        old_first = self._top_raw
        snap = {k: getattr(self, k) for k in self._CANVAS_STATE}
        self._float_reset()
        raw0 = frames[0][0]
        c = self._crop_frame(raw0)
        gf = self._gray(c)
        small, _ = gray_small_fast(gf)
        self._accept_first(c, gf, small, raw0)
        self._grew_up = self._grew_down = False
        if self.crop is None:
            self._raw_hist = [(raw0, 0.0)]
        last = None
        replay = [f for f, _h in frames[1:]]
        if old_first is not None:
            replay.insert(0, old_first)
        for f in replay:
            c = self._crop_frame(f)
            if c.shape[1] != self.parts[0].shape[1]:
                continue
            gf = self._gray(c)
            small, _ = gray_small_fast(gf)
            if frame_mad(small, self.prev_small) < IDLE_MAD:
                continue
            self.prev_small = small
            r = self._place(c, gf, small, f, 0.0)
            if r is not None:
                last = r
        if last is None:
            # 接不上的帧彼此也接不上（整块动画 / 视频）：重建没有意义，原样退回、照常记 gap
            for k, v in snap.items():
                setattr(self, k, v)
            return "gap"
        self.reanchors += 1
        self.gap_streak = 0
        return last if last in ("appended", "prepended", "full") else "covered"

    # 重建画布时要整体快照 / 退回的字段
    _CANVAS_STATE = ("parts", "header", "canvas_h", "pos", "_gc", "_top_raw", "_bot_raw", "_last_raw",
                     "_raw_hist", "_last_shift", "prev_small", "n_used", "_grew_up", "_grew_down",
                     "covered", "_fm", "_fm_anchor", "_up", "_keep", "_prov", "_holes", "_owned",
                     "_forb", "float_cap")

    def _place_robust(self, cropped, gf, small, raw, hint_px, prev_small):
        """整帧定位失败、又不是局部变化时：去掉悬浮元素所在的列再定位（卡 F）。

        视口里的悬浮元素（高对比的悬浮按钮）在帧里一份、画布里早先的副本又一份，
        像素级一致闸的三条带被它污染两条就整帧判 gap。掩码冻结后去掉掩码列（窄窗 + 宽窗）；
        冻结前用「与上一帧同位置不变、又不像背景」的像素块定列（只试窄窗）。
        找不到这样的块就不试 —— 真 gap 不该多花定位时间。剩下的列仍要求像素级一致，判定标准没有放松。"""
        tries = []
        boxes = self.floating_boxes
        if boxes:
            tries.append(([(b[2], b[3]) for b in boxes], True))
        sc = static_salient_cols(prev_small, small, gf.shape[1])
        if sc:
            tries.append((sc, False))
        for drop, wide in tries:
            res = self._place(cropped, gf, small, raw, hint_px, drop=drop, wide=wide)
            if res is not None:
                return res
        return None

    def _apply_crop(self, top_px, bot_px):
        """静态带判定成立 → 从保留的原始帧一次性重建画布。返回本帧的 feed 结果；
        不可裁（内容带太小 / 没有保留帧）返回 None，本帧按未裁剪继续走正常定位。

        重建后：表头 = 画布最顶那一帧顶部那一份，底栏 = 画布最底那一帧底部那一份（各一次），
        中间内容全部按裁剪后的帧重新定位 —— 上滚、下滚的帧都按各自位置并入。"""
        frames = list(self._raw_hist)
        self._raw_hist = []
        if not frames:
            self.crop = (0, 0)
            return None
        h = frames[0][0].shape[0]
        if h - top_px - bot_px < h * CONTENT_MIN_FRAC:
            self.crop = (0, 0)              # 内容带太小 → 宁可不裁（整帧更安全）
            return None
        self.crop = (int(top_px), int(bot_px))
        # 自动滚步长本来按整帧高算，裁掉 chrome 之后要改按**内容带**高算，
        # 否则表头越高、实际重叠越少，越滚越容易跟丢。
        self._set_step_bounds(h - top_px - bot_px)
        self._downstepped = False
        # 重置画布，用裁剪后的帧重放一遍
        self.parts = []
        self._gc = None
        self.prev_small = None
        self.canvas_h = 0
        self.pos = 0
        self.n_used = 0
        self._grew_up = self._grew_down = False
        self._float_reset()
        last = None
        for f, hint in frames:
            c = self._crop_frame(f)
            gf = self._gray(c)
            small, _ = gray_small_fast(gf)
            if self.prev_small is None:
                self._accept_first(c, gf, small, f)
                last = "covered"
                continue
            if frame_mad(small, self.prev_small) < IDLE_MAD:
                last = "idle"
                continue
            self.prev_small = small
            last = self._place(c, gf, small, f, hint) or "gap"
        if last == "gap":
            self.gap_streak += 1
            self.gaps += 1
        return last

    def result(self):
        """最终长图（RGB ndarray）：表头 + 内容 + 底栏，各一份。"""
        parts = []
        if self.header is not None and self.header.shape[0]:
            parts.append(self.header)
        parts.extend(self.parts)
        if self.crop and self.crop[1] and self._bot_raw is not None:
            bot = self.crop[1]
            parts.append(self._bot_raw[self._bot_raw.shape[0] - bot:])
        if not parts:
            return None
        return np.vstack(parts) if len(parts) > 1 else parts[0]

    # ---------- 权限 ----------
    @staticmethod
    def _probe(fn):
        """调一次活探针：True / False / None（没有探针或探针出错）。"""
        if fn is None:
            return None
        try:
            r = fn()
        except Exception as e:
            print("[shotbox] permission probe failed:", e, flush=True)
            return None
        return None if r is None else bool(r)

    def access_granted(self):
        """UI 轮询到辅助功能权限给了 → 当场切自动（不让用户重来）。返回是否切成功。"""
        if self.scroller is None:
            return False
        try:
            self.scroller.prepare()
        except Exception:
            pass
        if self.access != "granted":
            self.access = "granted_midway"
        self._auto_dir, self._auto_moved, self._auto_probed = 1, False, False
        self._auto_acc = 0.0
        self.edge_streak = 0
        self._edge_since = None
        self._gap_tries = 0
        self._pending_back = None
        self._stall_since = self.clock()
        self._stall_h = self.canvas_h
        self.mode = "auto"
        if self.status == "need_access":
            self._set_status("capturing")
        return True

    # ---------- 采样循环 ----------
    def run(self):
        self.started_at = self.clock()
        self._set_status("capturing")
        self._start_grabber()
        try:
            self._run_inner()
        finally:
            self._stop_grabber()
            # 还原鼠标与模式无关：warp 过就必须还原（scroller.restore 自己按 _prepared 判断）。
            if self.scroller is not None:
                try:
                    self.scroller.restore()
                except Exception:
                    pass
            self.ended_at = self.clock()
            self._dump_meta()
            if self.status in ("capturing", "gap", "need_access"):
                self._set_status("done")

    def _run_inner(self):
        first = self._grab()
        if first is None and not self.sync:
            for _ in range(3):                  # 截帧线程冷启动给一点时间
                if self._stopped():
                    break
                first = self._grab()
                if first is not None:
                    break
        if first is None:
            self._set_status("error")
            return
        if self.screen_probe is not None and frame_is_blank(first) \
                and self._probe(self.screen_probe) is False:
            # 首帧整帧无纹理且活探针说没有屏幕录制：不是纯色页面，是权限被撤了 → 走引导
            print("[shotbox] scroll first frame blank and screen recording revoked", flush=True)
            self._set_status("need_screen")
            return
        if self.view_h_px <= 0:
            self.view_h_px = int(first.shape[0])
            self._set_step_bounds(self.view_h_px)
        self.feed(first)
        self._notify()
        if self.mode == "auto":
            ok = self.scroller is not None and self.scroller.available()
            if ok and self._probe(self.access_probe) is False:
                ok = False              # 进程内说有、活探针说没有：撤销过，事件会被静默丢弃
            if not ok:
                self.mode = "manual"
                self.access = "denied"
                self._set_status("need_access")
            else:
                self.access = "granted"
                try:
                    self.scroller.prepare()
                except Exception:
                    pass
        self._stall_since = self.clock()
        self._stall_h = self.canvas_h
        while not self._stopped() and self.n_used < self.max_frames:
            step_ok = self._auto_step() if self.mode == "auto" else self._manual_step()
            if not step_ok:
                break

    def _take_hint(self):
        if self.mode == "auto":
            self.hints.set_auto_step(self._auto_acc)
            h = self.hints.take(use_auto=True)
        else:
            h = self.hints.take()
        self._last_hint = h
        return h

    def _handle(self, res):
        """统一处理 feed 结果。返回 False = 循环该结束。"""
        if res in ("appended", "prepended"):
            self.hints.consume(self._last_hint)
            self._auto_acc = 0.0
            self.edge_streak = 0
            self._set_status("capturing")
            self._notify()
            return True
        if res == "covered":
            self.hints.consume(self._last_hint)
            self._auto_acc = 0.0
            if self.status == "gap":
                self._set_status("capturing")
            return True
        if res == "full":
            self.hints.consume(self._last_hint)
            self._notify()
            self._set_status("full")
            return False
        if res == "gap":
            if self.gap_streak >= GAP_REPORT_STREAK:
                self._set_status("gap")
            return True
        return True

    def _settle(self):
        """滚一步后等渲染稳定（上限 settle_ms）。

        先至少等 settle_min（平滑滚动动画要一两帧才开始，太早采样拿到的还是滚动前的画面，
        会被误判「没动」）；之后每 poll 采一帧，连续 stable_n 次相同 = 停稳。没有这步就会
        截到动画中途帧 —— 那种帧和前后都对不上。返回停稳帧；一直在变就返回最后一帧。
        """
        t0 = self.clock()
        deadline = t0 + max(self.settle_ms / 1000.0, self.settle_min_s)
        self._sleep(self.settle_min_s)
        prev_small, same, last, n = None, 1, None, 0
        # 采样次数硬上限：注入的时钟不前进（poll=0 的测试）也一定收得住
        n_max = int(np.ceil(max(0.0, deadline - self.clock()) / self._tick_s)) + self.stable_n + 1
        while True:
            t_last = self.clock()
            f = self._grab()
            n += 1
            if f is not None:
                last = f
                s, _ = gray_small_fast(self._crop_frame(f))
                if prev_small is not None and frame_mad(s, prev_small) < IDLE_MAD:
                    same += 1
                    if same >= self.stable_n:
                        return f
                else:
                    same = 1
                prev_small = s
            if self._stopped() or self._grab_dead():
                return last
            if n >= n_max or (self.clock() >= deadline and n >= self.stable_n):
                return last
            self._poll_sleep(t_last)

    def _wait_new_content(self, until):
        """滚了一步没见新内容：继续采样到 until，只把停稳的帧喂进去。

        返回第一个「有进展」的 feed 结果（appended / prepended / full / gap / 有位移的 covered），
        到点仍没有返回 None。慢渲染页（滚动后 150 ms 以上才画出来）靠这段等出来。"""
        n_max = int(np.ceil(max(0.0, until - self.clock()) / self._tick_s)) + 1
        prev_small, n = None, 0
        while n < n_max and not self._stopped() and self.clock() < until:
            n += 1
            t_last = self.clock()
            self._poll_sleep(t_last)
            f = self._grab()
            if f is None:
                if self._grab_dead():
                    return None
                continue
            s, _ = gray_small_fast(self._crop_frame(f))
            stable = prev_small is not None and frame_mad(s, prev_small) < IDLE_MAD
            prev_small = s
            if not stable:
                continue                      # 还在动画 / 重绘中：等它停稳再喂
            res = self.feed(f, hint_px=self._take_hint())
            if self._progressed(res):
                return res
            if res == "covered":
                self.hints.consume(self._last_hint)
        return None

    def _progressed(self, res):
        return res in ("appended", "prepended", "full", "gap") or \
            (res == "covered" and abs(self._last_shift) >= MIN_SCROLL_PX)

    def _stalled(self):
        """自动模式墙钟兜底：画布连续 stall_seconds 秒零净增长 = 「可能已到边」。

        画面一直在变却始终接不上（大块动效 / 视频）时，no-move 计数不增，自动滚会空转；
        判定成立后只停自动滚、不结束会话：到边与否最终由用户点「完成」拍板。"""
        if self.stall_seconds <= 0:
            return False
        if self.canvas_h > self._stall_h:
            self._stall_h = self.canvas_h
            self._stall_since = self.clock()
            return False
        if self._stall_since is None:
            self._stall_since = self.clock()
            return False
        return (self.clock() - self._stall_since) >= self.stall_seconds

    def _auto_scroll(self, px):
        try:
            self.scroller.scroll(px)
        except Exception as e:
            print("[shotbox] autoscroll step failed:", e, flush=True)
            self.mode = "manual"
            self._set_status("auto_failed")
            return False
        self._auto_acc += px
        return True

    def _auto_step(self):
        """闭环一步：投滚轮 → 等停稳 → 喂帧 → 只有接到新内容才进下一步。"""
        if self._stalled():
            self._set_status("bottom_uncertain")
            self.mode = "manual"          # 停止自动滚，但会话继续（用户可手动再滚）
            self._stall_since = self.clock()
            return True
        retry = self._pending_back is not None
        if retry:
            step, self._pending_back = self._pending_back, None
        else:
            step = int(self.step_px)
            if self.float_cap:
                # 悬浮块冻结后：步长不超过「块外露出」上限，否则块下那几行只在一帧里出现、补不回来
                step = max(self.min_step_px, min(step, self.float_cap))
            step *= self._auto_dir
        t_step = self.clock()
        if not self._auto_scroll(step):
            return True
        frame = self._settle()
        if frame is None:
            return not self._stopped() and not self._grab_dead()
        res = self.feed(frame, hint_px=self._take_hint())
        return self._after_auto_feed(res, t_step, step, retry=retry)

    def _after_auto_feed(self, res, t_step, requested, retry=False):
        if res == "full":
            return self._handle(res)
        if res in ("appended", "prepended") or (res == "covered" and self._progressed(res)):
            self._auto_moved = True
            self._gap_tries = 0
            self.edge_streak = 0
            self._edge_since = None
            if res != "covered" and not retry:
                self._adapt_step(requested)
            return self._handle(res)
        if res == "gap" or (retry and res != "covered"):
            # gap = 画面动了只是没接上（滚过头 / 动画中途帧）；重试步落空同样按 gap 处理
            self._auto_moved = True
            if res == "gap":
                self._handle(res)
            return self._gap_retry()
        if retry:                             # 回退步落回画布内：接上了，继续往前
            self._gap_tries = 0
            return self._handle(res)
        # —— 没有新内容（idle / local_change / 原地 covered）：再等，等到累计 idle_wait ——
        later = self._wait_new_content(t_step + self.idle_wait_s)
        if self._grab_dead():
            return False
        if later is not None:
            return self._after_auto_feed(later, t_step, requested)
        self._auto_acc = 0.0                  # 这一步没滚动：滚轮提示作废
        self.hints.consume(self._last_hint)
        if not self._auto_moved:
            if not self._auto_probed:
                # 方向自探：聊天窗的起点常在最底 —— 向下不动就改试向上
                self._auto_probed = True
                self._auto_dir = -self._auto_dir
                return True
            # 两个方向都不动：先再查一次辅助功能活探针 —— 权限被撤销时合成滚轮被系统静默丢弃，
            # 表现与「不滚动的区域」一模一样（卡 G）。没权限 → need_access 走引导；有才判不滚动。
            self.mode = "manual"
            if self._probe(self.access_probe) is False:
                self.access = "denied"
                self._set_status("need_access")
                return True
            self._set_status("not_scrollable")
            return True
        self.edge_streak += 1
        if self._edge_since is None:
            self._edge_since = t_step
        if self.edge_streak < self.edge_n:
            return True
        hold_until = self._edge_since + self.edge_hold_s
        if self.clock() < hold_until:
            later = self._wait_new_content(hold_until)
            if later is not None:
                return self._after_auto_feed(later, t_step, requested)
            if self._stopped():
                return False
        self._set_status("edge")
        return False

    def _adapt_step(self, requested):
        """按上一步实际接到的位移调下一步：目标重叠 ≥ overlap_frac，步长夹在 [下限, 上限]。

        应用把滚轮放大（实际位移 > 请求）→ 缩步；缩小 → 放步（最多回到上限）。"""
        moved = abs(int(self._last_shift))
        req = abs(int(requested))
        if moved < MIN_SCROLL_PX or req <= 0:
            return
        h = self._content_h()
        target = min(self.step_frac, 1.0 - self.overlap_frac) * h
        nxt = int(round(req * target / float(moved)))
        self.step_px = max(self.min_step_px, min(self.max_step_px, nxt))

    def _gap_retry(self):
        """跟丢自愈：反向滚半步、步长减半，再接；连续 gap_retries 次仍接不上 → 切手动 + auto_failed。"""
        self._gap_tries += 1
        if self._gap_tries > self.gap_retries:
            self.mode = "manual"
            self._set_status("auto_failed")
            return True
        # 下一步（_auto_step 开头仍先过墙钟兜底）反向滚半步，之后步长减半往前
        self._pending_back = -max(1, int(self.step_px * 0.5)) * self._auto_dir
        self.step_px = max(self.min_step_px, int(self.step_px * 0.5))
        self._downstepped = True
        return True

    def _manual_step(self):
        t0 = self.clock()
        f = self._grab()
        if f is None:
            if self._grab_dead():
                return False
            if self.sync:
                self._sleep(self.manual_interval)
            return not self._stopped()
        res = self.feed(f, hint_px=self._take_hint())
        cont = self._handle(res)
        if self.sync:
            spent = self.clock() - t0
            self._sleep(max(0.0, self.manual_interval - spent))
        return cont and not self._stopped()

    # ---------- 统计 ----------
    def stats(self):
        el = (self.ended_at or self.clock()) - (self.started_at or self.clock())
        grabbed = self.frames_grabbed if self.sync else self._grabbed_bg
        if self._grew_up and self._grew_down:
            direction = "both"
        elif self._grew_up:
            direction = "up"
        elif self._grew_down:
            direction = "down"
        else:
            direction = "none"
        return {
            "screens": self.screens,
            "segments": len(self.parts),
            "frames_used": self.n_used,
            "frames_grabbed": grabbed,
            "miss": self.gaps,
            "canvas_h": int(self.canvas_h),
            "elapsed": round(float(el), 3),
            "fps": round(grabbed / el, 1) if el > 0 else 0.0,
            "status": self.status,
            "mode": self.mode,
            "crop": list(self.crop) if self.crop else None,
            "direction": direction,
            "gaps": self.gaps,
            "covered": self.covered,
            "local_changes": self.local_changes,
            "fps_processed": round(self.frames_processed / el, 1) if el > 0 else 0.0,
            "access": self.access,
            "floating_mask": self._floating_stat(),
        }

    def _floating_stat(self):
        boxes = self.floating_boxes
        if not boxes:
            return None
        h, w = self._fm.h, self._fm.w
        frac = sum((y1 - y0) * (x1 - x0) for y0, y1, x0, x1 in boxes) / float(h * w)
        return [len(boxes), round(frac, 4)]
