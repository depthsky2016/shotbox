"""滚动长截图拼接引擎：把自上而下滚动捕获的多帧拼成一张长图。

原理：用户向下滚动时，后一帧 = 前一帧内容上移了 s 像素，后一帧底部 s 行是新内容。
检测 s：取后一帧顶部一条窄带，在前一帧里滑动找最佳匹配偏移（灰度 + 降采样加速）。
然后把后一帧底部 s 行追加到画布。匹配太差/没滚动则跳过该帧（防错拼）。

只依赖 numpy + PIL（已在 bundle 里，OCR 也用）。纯算法、可离线严格验证。
假设：向下滚动、各帧等宽、有重叠。向上滚动/无重叠的帧会被跳过。
"""
import numpy as np
from PIL import Image

_SEARCH_W = 480   # 匹配用的降采样宽度（够稳又快，与输入分辨率无关）
_STRIP = 70       # 顶部窄带行数（降采样空间）


def _to_rgb_array(im):
    return np.asarray(im.convert("RGB"))


def _gray_small(arr):
    """降采样灰度图 + 纵向缩放比例（full_h / small_h），用于把偏移换算回全分辨率。"""
    im = Image.fromarray(arr).convert("L")
    if im.width > _SEARCH_W:
        nh = max(1, round(im.height * _SEARCH_W / im.width))
        im = im.resize((_SEARCH_W, nh))
    g = np.asarray(im, dtype=np.float32)
    ratio = arr.shape[0] / g.shape[0] if g.shape[0] else 1.0
    return g, ratio


_NCC_OK = 0.80        # 归一化相关:业界(Deepin)标准可信阈值
_NCC_MARGIN = 0.04    # top1 与 top2 峰的最小差距(唯一性;重复内容会 <)
_BAND_MIN_E = 1.1     # 带纹理能量下限(每行平均梯度),低于视为纯色不可匹配


def _select_bands(small, strip, n=3, top_frac=0.40, max_ny=None):
    """选匹配窄带:**主带 = 最顶部的合格带**(带的可测滚动上限 = 帧高-带位置-带高,
    只有最顶的带能测大滚动——这是业界全用「顶部带」的根本原因),
    辅带 = 顶部 top_frac 内纹理最丰富的 1-2 条(小滚动时交叉验证)。
    返回 [(ny, 能量)],主带在前;纯色(能量<下限)不出。"""
    h = small.shape[0]
    if h <= strip + 2:
        return []
    min_e = _BAND_MIN_E if top_frac is not None else 0.0     # top_frac=None:精验模式,取最强带不设下限
    grad = np.abs(np.diff(small, axis=0)).mean(axis=1)
    csum = np.concatenate([[0.0], np.cumsum(grad)])
    max_start = h - strip - 1
    e = (csum[strip:max_start + strip + 1] - csum[:max_start + 1]) / strip   # 带均能量[0..max_start]
    if top_frac is None:
        # 精验模式:带位置须 ≤ max_ny(保证所有候选偏移都在 prev 可行域内),域内取最强
        lim = max_start if max_ny is None else max(0, min(max_start, int(max_ny)))
        i = int(np.argmax(e[:lim + 1]))
        return [(i, float(e[i]))]
    picked = []
    # 主带:从顶往下找第一条过线带(步进 strip//3 细扫,保住可测上限)
    for i in range(0, max_start + 1, max(1, strip // 3)):
        if e[i] >= min_e:
            picked.append((i, float(e[i])))
            break
    # 辅带:限 [0, top_frac*h] 内分段取纹理极大
    lim = min(max_start, int(h * top_frac))
    seg = max(1, lim // (2 * n) or 1)
    cands = []
    for s0 in range(0, lim + 1, seg):
        s1 = min(s0 + seg, lim + 1)
        i = s0 + int(np.argmax(e[s0:s1]))
        cands.append((float(e[i]), i))
    cands.sort(reverse=True)
    for en, i in cands:
        if en < min_e:
            continue
        if all(abs(i - j) >= strip for j, _ in picked):
            picked.append((i, en))
        if len(picked) >= n:
            break
    return picked


def _blank_seam_safe(next_small, s, delta):
    """滚动提示直推的安全判据:提示噪声 ±delta 内,真 s 未知——被多拼/少拼的
    整个不确定区间 next[h-s-delta : h-s+delta] 必须全空白,这样无论真 s 落在哪,
    误差只伸缩空白高度(视觉无损),绝不丢/重复内容。含内容 → 直推不安全。"""
    h = next_small.shape[0]
    lo = max(0, h - int(s) - delta)
    hi = min(h - 1, h - int(s) + delta)
    if hi <= lo:
        return False
    win = next_small[lo:hi + 1]
    return float(np.abs(np.diff(win, axis=0)).mean()) < _BAND_MIN_E * 0.4


def _verify_offset(prev, nxt, s, strip, allow_blank=False, min_checked=1):
    """解 s 的全局一致性终验:s 为真 ⇒ next[0:h-s] ≈ prev[s:h] 整体吻合。
    抽 3 条等距带单点 NCC(不滑动,O(3·strip·W) 便宜):真解全带过;
    伪解(无重叠伪相关/错位十几像素)在投票带之外必崩。纯色带无信息跳过。
    重叠区全纯色(checked==0):allow_blank=True(先验直推,拼空白视觉等价)放行;
    high/fine 路径 False——有内容票却无带可验 = 票带在重叠区外,结构可疑。"""
    h = min(prev.shape[0], nxt.shape[0])
    ov = h - int(s)
    if ov < strip:
        return False                              # 重叠不足以验证 → 不可信
    # 验证带选「重叠区内纹理最强处」(强阈值)——弱信息(几 px 微内容)的
    # 匹配与验证在数学上真伪纠缠,阈值切不开,整体按「不确定」弃权:
    # 重叠区无强带 → allow_blank 语义(直推放行/匹配路径拒绝),交互层反馈重滚。
    bands = _select_bands(nxt[:ov], strip, n=3, top_frac=1.0)
    if not bands:
        return allow_blank
    oks = checked = 0
    for ny, _en in bands:
        band = nxt[ny:ny + strip]
        seg = prev[int(s) + ny:int(s) + ny + strip]
        if seg.shape != band.shape:
            continue
        b = band - band.mean(); g = seg - seg.mean()
        d = float(np.sqrt((b * b).sum() * (g * g).sum()))
        if d <= 1e-6 * band.size:
            continue          # 任一边近纯色 = 无信息,不计入(绝不能当「通过」——退化 bug)
        checked += 1
        if float((b * g).sum()) / d >= 0.88:
            oks += 1
    if checked == 0:
        return allow_blank
    return oks == checked and checked >= min_checked


def _ncc_curve(prev, band, ny, lo, hi):
    """band(next[ny:ny+strip])在 prev 的 [lo,hi] 逐偏移归一化相关(越大越好)。
    返回 (offsets, nccs)。NCC 抗亮度/压缩噪声,是滚动拼接的业界标准度量。"""
    strip = band.shape[0]
    b = band - band.mean()
    bn = float(np.sqrt((b * b).sum()))
    offs = list(range(lo, hi + 1))
    out = np.zeros(len(offs), dtype=np.float64)
    if bn < 1e-6:
        return offs, out
    for k, o in enumerate(offs):
        seg = prev[o:o + strip]
        s = seg - seg.mean()
        d = float(np.sqrt((s * s).sum())) * bn
        out[k] = float((s * b).sum()) / d if d > 1e-9 else 0.0
    return offs, out


def _peaks(offs, nccs, strip, k=4):
    """NCC 曲线的 top-k 峰(相邻 strip//2 内视为同峰)。返回 [(ncc, offset)] 降序。"""
    idx = np.argsort(nccs)[::-1]
    out = []
    for i in idx:
        o = offs[i]
        if all(abs(o - oo) > strip // 2 for _, oo in out):
            out.append((float(nccs[i]), o))
        if len(out) >= k:
            break
    return out


def find_scroll_v2(prev_small, next_small, prior=None, hint=None, prev_full=None, next_full=None, strip=36):
    """滚动量检测 v2:顶部纹理带 NCC 匹配 + 唯一性校验 + 全分辨率精验 + 连续性先验。
    返回 (s, conf, s_full) —— s 为降采样空间滚动行数;s_full 为全分辨率行数
    (精验路径给出精确值,其余为 None,调用方按 ratio 换算);conf:
      'high'  可信(带一致且峰唯一)          'fine'  歧义但全分辨率精验解出
      'prior' 靠滚动连续性先验解出/纯色直推   'miss'  重叠不足或无法可信匹配
    prev_full/next_full:全分辨率灰度(float32),供重复内容(列表/表格)精验——
    行号级微弱差异在 480 宽降采样下被抹掉,数学上欠定,必须回原图分辨。"""
    h = min(prev_small.shape[0], next_small.shape[0])
    strip = int(min(strip, max(6, h // 6)))
    bands = _select_bands(next_small[:h], strip)
    if not bands:
        # 顶部全是纯色(大片留白):任何拼法视觉等价,有先验按先验直推(高度不失真)
        return (int(hint), "prior", None) if hint and hint > 0 else (0, "miss", None)
    cands = {}                       # 候选 s → 最高 NCC(供精验/先验;含低分近似解)
    votes = []                       # (s, margin) 可信票
    for ny, _en in bands:
        # 搜索正向化:只搜 o≥ny+2(向下滚,s>0);带真解可行域 s ≤ h-strip-ny
        lo = ny + 2
        if lo > h - strip:
            continue
        offs, nccs = _ncc_curve(prev_small[:h], next_small[ny:ny + strip], ny, lo, h - strip)
        pk = _peaks(offs, nccs, strip)
        if not pk:
            continue
        for nc, o in pk:             # 候选先收:重叠不足时 0.7 档近似解是仅有的线索
            if nc >= 0.70:
                key = o - ny
                cands[key] = max(cands.get(key, 0.0), nc)
        if pk[0][0] < _NCC_OK:
            continue                 # 该带无可信匹配(重叠不足/纹理弱),不投票
        margin = pk[0][0] - (pk[1][0] if len(pk) > 1 else -1.0)
        if margin >= _NCC_MARGIN:
            votes.append((pk[0][1] - ny, margin, ny, pk[0][0]))
    def _refine_full(s, radius=4):
        """全分辨率 ±radius px 细搜:消除降采样舍入错位;radius 放大后
        也用于修正带噪声的滚动提示直推(接缝穿过微内容时的错位)。"""
        if prev_full is None or next_full is None:
            return None
        ratio = prev_full.shape[0] / float(h)
        fs = max(24, int(strip * ratio))
        fh0 = min(prev_full.shape[0], next_full.shape[0])
        mny = fh0 - fs - int(s * ratio) - radius - 1
        fb = _select_bands(next_full, fs, top_frac=None, max_ny=mny) if mny >= 0 else []
        if not fb:
            return None
        fny = fb[0][0]
        band = next_full[fny:fny + fs]
        o0 = fny + int(round(s * ratio))
        mads = []
        for o in range(max(0, o0 - radius), min(fh0 - fs, o0 + radius) + 1):
            mads.append((float(np.abs(prev_full[o:o + fs] - band).mean()), o))
        if not mads:
            return None
        best = min(mads)
        med = float(np.median([m for m, _o in mads]))
        # 锁定有效性看谷深(med-best):弱纹理带曲线平坦(全≈0 也算),argmin 是噪声,弃用
        if best[1] > fny and med - best[0] >= 0.5:
            return best[1] - fny
        return None

    if votes:
        ss = sorted(s for s, _m, _ny, _nc in votes)
        med = ss[len(ss) // 2]
        agree = [s for s in ss if abs(s - med) <= 3]
        if len(agree) >= 2:
            s = int(round(sum(agree) / len(agree)))
            if _verify_offset(prev_small[:h], next_small[:h], s, strip):
                return s, "high", _refine_full(s)
        else:
            # 票不一致/单票:信可测上限最大的带(ny 最小)——伪解票通常来自
            # 「真解超出其可测上限(h-strip-ny)」的低位带;但主带须 NCC 很高才单独信
            # (0.93 高闸 + 一致性终验:无重叠帧间的文字伪相关也能到 0.93+,终验拦)。
            # 另一道闸:滚动事件是权威外部测量,单票与它矛盾 >40%(结构相似的
            # 跨段伪匹配特征)不采纳;推翻外部测量须多带一致(agree≥2)的强证据。
            top = min(votes, key=lambda v: v[2])
            hint_conflict = hint and hint > 0 and abs(top[0] - hint) > 0.40 * hint
            if top[3] >= 0.93 and not hint_conflict and \
               _verify_offset(prev_small[:h], next_small[:h], top[0], strip):
                return top[0], "high", _refine_full(top[0])
    # —— 反向匹配(对偶):内容在重叠区尾部(prev 底部)时,正向 next 顶带的
    #    可测域(s ≤ h-strip-ny)天然盖不住——取 prev 底部纹理带在 next 里定位,
    #    s = ny_p - o_n,可测域 s ≤ ny_p 与正向互补。冷启动稀疏页的关键补源。 ——
    rev_votes = []
    for nyr, _en in _select_bands(prev_small[:h][::-1], strip):   # prev 倒序的顶部 = 底部
        ny_p = h - strip - nyr
        if ny_p < 4:
            continue
        band_p = prev_small[ny_p:ny_p + strip]
        offs, nccs = _ncc_curve(next_small[:h], band_p, 0, 0, ny_p - 2)
        pk = _peaks(offs, nccs, strip)
        if not pk:
            continue
        for nc, o_n in pk:
            if nc >= 0.70 and ny_p - o_n >= 2:
                key = ny_p - o_n
                cands[key] = max(cands.get(key, 0.0), nc)
        if pk[0][0] >= _NCC_OK:
            margin = pk[0][0] - (pk[1][0] if len(pk) > 1 else -1.0)
            if margin >= _NCC_MARGIN:
                rev_votes.append((ny_p - pk[0][1], margin, pk[0][0]))
    if rev_votes:
        ss = sorted(s for s, _m, _nc in rev_votes)
        med = ss[len(ss) // 2]
        agree = [s for s in ss if abs(s - med) <= 3]
        s = None
        if len(agree) >= 2:
            s = int(round(sum(agree) / len(agree)))
        elif len(rev_votes) == 1 and rev_votes[0][1] >= _NCC_MARGIN * 2 and rev_votes[0][2] >= 0.93:
            s = rev_votes[0][0]
        if s and s >= 2 and _verify_offset(prev_small[:h], next_small[:h], s, strip):
            return s, "high", _refine_full(s)
    # —— 歧义/低分 → 全分辨率 MAD 精验 top 候选(候选邻域 ±8px 细搜,顺带修正近似解) ——
    #    降采样抹掉行号级微差 → 数学欠定;原分辨率 MAD 对稀疏差异敏感(正解≈0)。
    cand_s = sorted(cands, key=lambda s: -cands[s])[:5]
    if cand_s and prev_full is not None and next_full is not None:
        ratio = prev_full.shape[0] / float(h)
        fs = max(24, int(strip * ratio))
        fh0 = min(prev_full.shape[0], next_full.shape[0])
        max_ny = fh0 - fs - int(max(cand_s) * ratio) - 9         # 保证最大候选也在可行域内
        fb = _select_bands(next_full, fs, top_frac=None, max_ny=max_ny) if max_ny >= 0 else []
        if fb:
            fny = fb[0][0]
            fh = min(prev_full.shape[0], next_full.shape[0])
            band = next_full[fny:fny + fs]
            scored = []                              # (row-MAD p98, o_best) 越小越好
            for s in cand_s:
                o0 = fny + int(round(s * ratio))
                best = None
                for o in range(max(0, o0 - 12), min(fh - fs, o0 + 12) + 1):
                    # 度量用逐行 MAD 的 p98:重复内容的相位错解只差行号级稀疏像素,
                    # 全带均值会被摊薄到噪声级;行聚焦后正解≈0、错解=差异行的值,区分度高。
                    rm = np.abs(prev_full[o:o + fs] - band).mean(axis=1)
                    m = float(np.percentile(rm, 98))
                    if best is None or m < best[0]:
                        best = (m, o)
                if best is not None and best[1] > fny:
                    scored.append(best)
            scored.sort()
            if scored and scored[0][0] <= 6.0 and \
               (len(scored) == 1 or scored[1][0] - scored[0][0] >= max(0.25, scored[0][0] * 0.5)):
                sf = scored[0][1] - fny
                s = max(1, int(round(sf / ratio)))
                # fine 是单带结论:终验须 ≥2 条带确认(稀疏页单带会偏十几像素),
                # 且不得与外部滚动测量矛盾 >40%(重叠不足时的周期/结构伪解特征)
                fine_conflict = hint and hint > 0 and abs(s - hint) > 0.40 * hint
                if not fine_conflict and \
                   _verify_offset(prev_small[:h], next_small[:h], s, strip, min_checked=2):
                    return s, "fine", sf
    # —— 仍歧义 → 连续性先验(基准:外部测量 hint 优先,历史 prior 兜底) ——
    ref = hint if (hint and hint > 0) else prior
    if ref and ref > 0:
        if cand_s:
            near = [s for s in cand_s if ref * 0.45 <= s <= ref * 1.75]
            if near:
                s = min(near, key=lambda s: abs(s - ref))
                # 重复内容(F1)对任何周期倍数解「终验全过」,先验窗内也可能落伪解
                # → 有全分辨率时必须过单点 p98 确认(内容级一致才放行)
                p98_ok = True
                if prev_full is not None and next_full is not None:
                    ratio = prev_full.shape[0] / float(h)
                    fs = max(24, int(strip * ratio))
                    fh0 = min(prev_full.shape[0], next_full.shape[0])
                    mny = fh0 - fs - int(s * ratio) - 1
                    fb = _select_bands(next_full, fs, top_frac=None, max_ny=mny) if mny >= 0 else []
                    if fb:
                        fny = fb[0][0]
                        o = fny + int(round(s * ratio))
                        if 0 <= o <= fh0 - fs:
                            rm = np.abs(prev_full[o:o + fs] - next_full[fny:fny + fs]).mean(axis=1)
                            p98_ok = float(np.percentile(rm, 98)) <= 0.3
                if p98_ok and _verify_offset(prev_small[:h], next_small[:h], s, strip):
                    return s, "prior", _refine_full(s)
        # 候选全无(重叠区无像素锚)→ 直推,仅限 hint(权威外部测量;历史 prior
        # 无法保证速度未变)。唯一安全条件:噪声的整个不确定区间全空白。
        if hint and hint > 0:
            delta = max(4, int(hint * 0.12))
            if _blank_seam_safe(next_small[:h], int(hint), delta) and \
               _verify_offset(prev_small[:h], next_small[:h], int(hint), strip, allow_blank=True):
                return int(hint), "prior", None
    return 0, "miss", None


def find_scroll(prev_small, next_small, strip=_STRIP, strip_start_frac=0.0):
    """返回 (s, diff)：next 相对 prev 向下滚动了多少行（降采样空间）+ 最佳匹配差。
    取 next 在 strip_start_frac 高度处的窄带，在 prev 里滑动找最匹配偏移；s = 匹配偏移 - 带起点。
    strip_start_frac=0 取顶部（用于已裁掉 chrome 的帧）；>0 取中部，**避开顶部固定 chrome**
    （窗口标题栏/工具栏静态，顶部带会一直匹配到 o=0 误判没滚动）——实时检测整窗帧时必须用。"""
    h = min(prev_small.shape[0], next_small.shape[0])
    strip = int(min(strip, max(4, h // 4)))
    ny = max(0, min(int(strip_start_frac * h), h - strip))
    band = next_small[ny:ny + strip]              # next 在 ny 高度处的窄带
    best_o, best_diff = ny, 1e18
    for o in range(0, h - strip + 1):
        seg = prev_small[o:o + strip]
        d = float(np.abs(seg - band).mean())
        if d < best_diff:
            best_diff, best_o = d, o
    return (best_o - ny), best_diff


def estimate_scroll(prev_small, next_small, py_frac=0.5, strip=60):
    """估计向下滚动量（降采样行，best-effort）。**仅用于实时进度显示，不影响最终拼接精度。**
    反向匹配：取 prev 中部窄带，在 next 里找它出现的位置（向下滚→位置更靠上）。
    反向 + 中部带的好处：搜索范围天然受限（不会越界丢大滚动）、避开顶部固定 chrome（标题栏/工具栏）。
    没滚动时 best_o≈py → 返回 ~0；故可同时当"是否真滚动了"的判据。"""
    try:
        h = min(prev_small.shape[0], next_small.shape[0])
        strip = int(min(strip, max(4, h // 4)))
        py = min(int(py_frac * h), h - strip)
        band = prev_small[py:py + strip]
        best_o, best = 0, 1e18
        for o in range(0, py + 1):
            d = float(np.abs(next_small[o:o + strip] - band).mean())
            if d < best:
                best, best_o = d, o
        return max(0, py - best_o)
    except Exception:
        return 0


def detect_content_band(arrs, min_active=12):
    """各帧等高时，找"滚动内容带"：跨帧会变化的行=内容，几乎不变的行=固定 chrome
    （顶部标题栏/工具栏、底部状态栏/输入框）。返回 (top, bottom) 行区间。
    用于窗口截图：裁掉固定 chrome 再拼，避免把工具栏/输入框重复堆叠。"""
    try:
        if len(arrs) < 2 or any(a.shape != arrs[0].shape for a in arrs):
            return 0, arrs[0].shape[0]
        g = np.stack([a[:, :, :3].mean(axis=2) for a in arrs]).astype(np.float32)  # N×H×W
        rowvar = g.var(axis=0).mean(axis=1)        # 每行跨帧方差（按列平均）
        thr = max(3.0, float(rowvar.max()) * 0.06)
        active = np.where(rowvar > thr)[0]
        if len(active) < min_active:
            return 0, arrs[0].shape[0]             # 检测不到明显内容带 → 用整帧
        return int(active.min()), int(active.max()) + 1
    except Exception:
        return 0, arrs[0].shape[0]


def stitch(frames, min_scroll_frac=0.01, max_diff=16.0, crop_chrome=True, hints=None):
    """frames: PIL Image 列表（自上而下滚动捕获）。返回拼接长图 + 统计 dict。

    min_scroll_frac：滚动量小于帧高这个比例则视作没滚动、跳过（防重复堆叠）。
    max_diff：降采样灰度平均差超过这个阈值视作无重叠、跳过（防错拼）。
    crop_chrome：窗口截图时裁掉固定 chrome（标题栏/工具栏/底部栏）再拼。
    hints：可选，hints[i] = 帧 i-1→i 的外部滚动量提示（全分辨率 px）——
    自动滚步长已知/手动滚监听滚轮 delta 得来。冷启动、稀疏内容页(大片空白)
    没有像素锚，滚动事件就是唯一先验；这是滚动截图产品稳的关键输入。
    """
    if not frames:
        return None, {"used": 0, "skipped": 0}
    arrs = [_to_rgb_array(f) for f in frames]
    w = arrs[0].shape[1]
    # 统一宽度（不同帧理论上等宽，保险起见对齐到首帧宽）
    norm = []
    for a in arrs:
        if a.shape[1] != w:
            im = Image.fromarray(a).resize((w, round(a.shape[0] * w / a.shape[1])))
            a = np.asarray(im)
        norm.append(a)
    arrs = norm
    band = (0, arrs[0].shape[0])
    if crop_chrome:
        top, bot = detect_content_band(arrs)
        if bot - top >= arrs[0].shape[0] * 0.3:    # 内容带够大才裁（否则用整帧更安全）
            arrs = [a[top:bot] for a in arrs]
            band = (top, bot)
    smalls = [_gray_small(a) for a in arrs]

    fulls = [np.asarray(Image.fromarray(a).convert("L"), dtype=np.float32) for a in arrs]
    parts = [arrs[0]]                             # 收集分段，最后一次 vstack（避免逐帧复制的 O(n²)）
    prev_small, _ = smalls[0]
    prev_full = fulls[0]
    used, skipped = 1, 0
    prior = None                                  # 滚动连续性先验：上次成功的滚动量（降采样行）
    hint_acc = 0.0            # 参考帧→当前帧的外部滚动提示累计(参考帧推进时清零)
    for i in range(1, len(arrs)):
        nxt_small, ratio = smalls[i]
        if hints is not None and i < len(hints) and hints[i]:
            hint_acc += float(hints[i]) / ratio   # 换算到降采样空间
        eff_hint = int(round(hint_acc)) if hint_acc >= 2 else None
        o, conf, sf = find_scroll_v2(prev_small, nxt_small, prior=prior, hint=eff_hint,
                                     prev_full=prev_full, next_full=fulls[i])
        s_full = int(sf) if sf else int(round(o * ratio))       # 精验给全分辨率精确值
        min_scroll = max(2, int(arrs[i].shape[0] * min_scroll_frac))
        if conf == "miss" or s_full < min_scroll:
            skipped += 1
            continue                              # 没滚动 / 无重叠 → 跳过，画布与参考帧都不动
        s_full = min(s_full, arrs[i].shape[0])
        parts.append(arrs[i][-s_full:])
        prev_small = nxt_small
        prev_full = fulls[i]
        prior = o
        hint_acc = 0.0
        used += 1
    canvas = np.vstack(parts) if len(parts) > 1 else parts[0]
    return Image.fromarray(canvas), {"used": used, "skipped": skipped,
                                     "height": int(canvas.shape[0]), "band": band}


# ============ 画布定位（2026-10-14 第一性原理重做：双向 / 画布内重访）============
# find_scroll_v2 回答的是「下一帧相对上一帧向下滚了多少」——只认向下、只认相邻两帧。
# 用户真实的滚法（向上翻聊天记录、到底回弹、上滚再下滚、悬停高亮）在那个模型里全是「错误」。
# locate_in_canvas 回答的是另一个问题：**这一帧落在整张画布的哪个位置**（可为负 = 在画布顶之上，
# 可越过画布底 = 新内容）。判定思路完全沿用 v2：纹理带选择 → NCC 峰 + 唯一性 → 多带交叉
# 终验 → 全分辨率精验 / 重复内容 p98 分辨 → 外部测量（滚轮提示）兜底；只是搜索域换成
# 「画布窗口里的任意位置」。v2 本身一行未改。

_LOC_MIN_OV_FRAC = 0.06   # 帧与画布至少重叠这么多（占帧高，且 ≥ 带高+4）才可能被可信定位


def _ncc_scan(region, band):
    """band 在 region 每个纵向偏移上的 NCC（向量化，与 _ncc_curve 逐点结果等价）。

    Σ(seg·b̃)（b̃ 为去均值带）= 矩阵乘 region @ b̃ᵀ 的对角线和；seg 的方差用行和 / 行平方和
    的前缀和一次算完。比逐偏移 Python 循环快一个数量级，画布窗口比单帧大也付得起。"""
    strip, w = band.shape[0], band.shape[1]
    n = region.shape[0] - strip + 1
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    b = (band - band.mean()).astype(np.float32)
    bn = float(np.sqrt((b.astype(np.float64) ** 2).sum()))
    if bn < 1e-6:
        return np.zeros(n, dtype=np.float64)
    reg = np.ascontiguousarray(region[:, :w], dtype=np.float32)
    m = np.ascontiguousarray(reg @ b.T)                       # (N, strip)
    s0, s1 = m.strides
    diag = np.lib.stride_tricks.as_strided(m, shape=(n, strip), strides=(s0, s0 + s1))
    num = diag.sum(axis=1, dtype=np.float64)
    r64 = reg.astype(np.float64)
    cs = np.concatenate([[0.0], np.cumsum(r64.sum(axis=1))])
    cq = np.concatenate([[0.0], np.cumsum((r64 * r64).sum(axis=1))])
    ssum = cs[strip:strip + n] - cs[:n]
    ssq = cq[strip:strip + n] - cq[:n]
    var = np.maximum(ssq - ssum * ssum / float(strip * w), 0.0)
    den = np.sqrt(var) * bn
    out = np.zeros(n, dtype=np.float64)
    ok = den > 1e-9
    out[ok] = num[ok] / den[ok]
    return out


def _loc_bands(frame, strip, n_mid=3):
    """定位用带：最顶合格带（测大幅向下）+ 最底合格带（测大幅向上）+ 中段纹理最强 n_mid 条。

    v2 只取顶部带，因为它只测向下；双向定位时新内容可能在帧底（下滚）也可能在帧顶（上滚），
    重叠区随之在帧顶或帧底 —— 两端各留一条带，才保证任一方向的大幅滚动都有带落在重叠区里。"""
    h = frame.shape[0]
    if h <= strip + 2:
        return []
    grad = np.abs(np.diff(frame, axis=0)).mean(axis=1)
    csum = np.concatenate([[0.0], np.cumsum(grad)])
    max_start = h - strip - 1
    e = (csum[strip:max_start + strip + 1] - csum[:max_start + 1]) / strip
    picked = []

    def _add(i):
        if e[i] >= _BAND_MIN_E and all(abs(i - j) >= strip for j in picked):
            picked.append(int(i))

    step = max(1, strip // 3)
    for i in range(0, max_start + 1, step):
        if e[i] >= _BAND_MIN_E:
            _add(i)
            break
    for i in range(max_start, -1, -step):
        if e[i] >= _BAND_MIN_E:
            _add(i)
            break
    seg = max(1, (max_start + 1) // (n_mid + 1))
    cands = []
    for s0 in range(0, max_start + 1, seg):
        s1 = min(s0 + seg, max_start + 1)
        i = s0 + int(np.argmax(e[s0:s1]))
        cands.append((float(e[i]), i))
    cands.sort(reverse=True)
    for _en, i in cands:
        if len(picked) >= n_mid + 2:
            break
        _add(i)
    return picked


def _spread_bands(frame, strip, n):
    """把 frame 等分成 n 段，每段取纹理最强的合格带（验证用：分散取样，
    局部动效 / 高亮只会污染其中一段，不会让全部验证带都落在同一块变化区里）。"""
    h = frame.shape[0]
    if h <= strip + 2:
        return []
    grad = np.abs(np.diff(frame, axis=0)).mean(axis=1)
    csum = np.concatenate([[0.0], np.cumsum(grad)])
    max_start = h - strip - 1
    e = (csum[strip:max_start + strip + 1] - csum[:max_start + 1]) / strip
    seg = max(1, (max_start + 1 + n - 1) // n)
    out = []
    for s0 in range(0, max_start + 1, seg):
        s1 = min(s0 + seg, max_start + 1)
        i = s0 + int(np.argmax(e[s0:s1]))
        if e[i] >= _BAND_MIN_E and all(abs(i - j) >= strip // 2 for j in out):
            out.append(i)
    return out


def _verify_place(canvas, frame, p, strip, allow_blank=False, min_checked=1):
    """放置 p 的全局一致性终验：帧与画布的重叠区里抽最多 3 条强纹理带做单点 NCC。

    与 _verify_offset 同一思路，差别两处：① 重叠区可以在帧顶（下滚）也可以在帧底（上滚）；
    ② 容忍 3 带里 1 带不过 —— 画布里是**早先**的画面，悬停高亮 / 动图 / 未判定的固定表头
    会让个别带对不上，但错位解在多数带上必崩。"""
    h, hc = frame.shape[0], canvas.shape[0]
    a, b = max(0, -int(p)), min(h, hc - int(p))
    if b - a < strip:
        return False
    bands = _spread_bands(frame[a:b], strip, 3)
    if not bands:
        return allow_blank
    oks = checked = 0
    for ny in bands:
        ny += a
        band = frame[ny:ny + strip]
        seg = canvas[int(p) + ny:int(p) + ny + strip]
        if seg.shape != band.shape:
            continue
        bb = band - band.mean()
        gg = seg - seg.mean()
        d = float(np.sqrt((bb * bb).sum() * (gg * gg).sum()))
        if d <= 1e-6 * band.size:
            continue
        checked += 1
        if float((bb * gg).sum()) / d >= 0.88:
            oks += 1
    if checked == 0:
        return allow_blank
    if checked < min_checked:
        return False
    return oks == checked or (checked >= 3 and oks >= checked - 1)


def _full_band(canvas_full, frame_full, p_lo, p_hi, fs):
    """全分辨率比对带：在「对 [p_lo, p_hi] 内所有放置都落在画布里」的帧行范围内取最强纹理带。
    只在该范围中段 8 个带高内找，控制成本（全帧求梯度要 5 ms）。返回 fny 或 None。"""
    h, hc = frame_full.shape[0], canvas_full.shape[0]
    a, b = max(0, -int(p_lo)), min(h, hc - int(p_hi))
    if b - a < fs + 2:
        return None
    span = min(b - a, fs * 8)
    a0 = a + (b - a - span) // 2
    fb = _select_bands(frame_full[a0:a0 + span], fs, top_frac=None)
    if not fb:
        return None
    return a0 + fb[0][0]


def _refine_place(canvas_full, frame_full, p_full, radius, fs):
    """全分辨率 ±radius 细搜：消掉降采样的块量化误差。谷不够深（弱纹理）返回 None。"""
    fny = _full_band(canvas_full, frame_full, p_full - radius, p_full + radius, fs)
    if fny is None:
        return None
    band = frame_full[fny:fny + fs]
    mads = []
    for p in range(p_full - radius, p_full + radius + 1):
        seg = canvas_full[p + fny:p + fny + fs]
        if seg.shape != band.shape:
            continue
        mads.append((float(np.abs(seg - band).mean()), p))
    if not mads:
        return None
    best = min(mads)
    med = float(np.median([m for m, _p in mads]))
    # 谷要深且要「真像」：比对带落在动效 / 视频区时曲线是一片乱峰，argmin 是噪声，弃用
    if best[0] <= 0.05 or (med - best[0] >= 0.5 and best[0] <= 0.5 * med):
        return best[1]
    return None


def _p98_place(canvas_full, frame_full, p_full, radius, fs):
    """重复内容分辨：p_full ±radius 内逐行 MAD 的 p98 最小值（正解≈0，周期错位 = 行号差异行）。
    返回 (p98, 最佳 p) 或 None。"""
    fny = _full_band(canvas_full, frame_full, p_full - radius, p_full + radius, fs)
    if fny is None:
        return None
    band = frame_full[fny:fny + fs]
    best = None
    for p in range(p_full - radius, p_full + radius + 1):
        seg = canvas_full[p + fny:p + fny + fs]
        if seg.shape != band.shape:
            continue
        m = float(np.percentile(np.abs(seg - band).mean(axis=1), 98))
        if best is None or m < best[0]:
            best = (m, p)
    return best


def _blank_seam_place(canvas, frame, p, delta):
    """提示直推的安全判据（对偶版 _blank_seam_safe）：接缝两侧 ±delta 全空白才敢直推。"""
    h, hc = frame.shape[0], canvas.shape[0]
    seams = []
    if p < 0:
        seams.append(-int(p))                 # 画布顶在帧里的行
    if p + h > hc:
        seams.append(hc - int(p))             # 画布底在帧里的行
    for s in seams:
        lo, hi = max(0, s - delta), min(h - 1, s + delta)
        if hi <= lo:
            return False
        if float(np.abs(np.diff(frame[lo:hi + 1], axis=0)).mean()) >= _BAND_MIN_E * 0.4:
            return False
    return True


def _exact_ok(canvas_full, frame_full, p_full, fs, exact):
    """像素级一致闸：放置 p_full 的重叠区里等距取 3 条全分辨率带，有纹理的带里
    至少 2/3 的平均绝对差 ≤ exact 才算「同一块内容」。

    NCC 只看结构：同样版式的聊天气泡 / 列表行 / 周期排版在错位一个周期时 NCC 照样 0.98，
    但像素（文字、行号、头像）必不一致。多数票而不是全票：悬停高亮 / 动图只污染其中一条。
    重叠区全是纯色（无纹理可验）放行 —— 那种拼法视觉等价。"""
    h, hc = frame_full.shape[0], canvas_full.shape[0]
    a, b = max(0, -int(p_full)), min(h, hc - int(p_full))
    if b - a < fs:
        return False
    checked = oks = 0
    for k in (1, 3, 5):
        ny = a + int((b - a) * k / 6.0) - fs // 2
        ny = max(a, min(b - fs, ny))
        band = frame_full[ny:ny + fs]
        if float(band.std()) < 2.0:
            continue
        seg = canvas_full[int(p_full) + ny:int(p_full) + ny + fs]
        if seg.shape != band.shape:
            continue
        checked += 1
        if float(np.abs(seg - band).mean()) <= exact:
            oks += 1
    if checked == 0:
        return True
    return oks * 3 >= checked * 2


def locate_in_canvas(canvas_small, frame_small, pos_guess, radius, canvas_full=None,
                     frame_full=None, strip=36, measured=False, ratio=None, exact=None):
    """把一帧定位到画布上：返回 (pos, conf)。

    canvas_small / frame_small：同一降采样比例的灰度（canvas_small 可以只是画布的一个窗口）。
    pos_guess / radius：降采样行单位，帧顶在 canvas_small 坐标里的预测位置与搜索半径；
      允许为负（帧顶在窗口顶之上 = 向上滚出了新内容），也允许帧底越过窗口底（向下滚）。
    canvas_full / frame_full：对应的全分辨率灰度（可选）。给了就返回**全分辨率行**的 pos，
      并启用全分辨率精验与重复内容分辨；没给就返回降采样行。
    measured：pos_guess 来自外部测量（滚轮事件）—— 只有这时才允许「无像素锚的空白直推」。
    ratio：全分辨率 / 降采样的行比例（块均值降采样时传整数块边长，避免舍入累积）。
    exact：给了（且有全分辨率）就要求最终位置像素级一致（_exact_ok）才接受。周期错位解
      （同版式的聊天气泡 / 列表行）NCC 照样过 0.9，只有像素能分辨 —— 宁可判 miss
      （上层报 gap / 局部变化），绝不把错位内容拼进长图。

    conf：'high' 多带一致 / 'fine' 全分辨率分辨出的重复内容 / 'prior' 靠预测位置 / 'miss'。
    """
    hc, h = canvas_small.shape[0], frame_small.shape[0]
    w = min(canvas_small.shape[1], frame_small.shape[1])
    cs = canvas_small[:, :w]
    fr = frame_small[:, :w]
    strip = int(min(strip, max(6, h // 6)))
    if hc < strip + 2 or h < strip + 2:
        return None, "miss"
    min_ov = max(strip + 4, int(h * _LOC_MIN_OV_FRAC))
    p_lo = max(int(np.floor(pos_guess - radius)), -(h - min_ov))
    p_hi = min(int(np.ceil(pos_guess + radius)), hc - min_ov)
    if p_lo > p_hi:
        return None, "miss"
    has_full = canvas_full is not None and frame_full is not None
    if ratio is None:
        ratio = frame_full.shape[0] / float(h) if has_full else 1.0
    ratio = float(ratio)
    fs = max(24, int(strip * ratio))
    rr = int(np.ceil(ratio)) + 2

    def _ok(p_full):
        if exact is None or not has_full:
            return True
        return _exact_ok(canvas_full, frame_full, p_full, fs, exact)

    def _out(p_small, conf, refine=True):
        if not has_full:
            return int(p_small), conf
        p_full = int(round(p_small * ratio))
        if refine:
            rp = _refine_place(canvas_full, frame_full, p_full, rr, fs)
            if rp is not None:
                p_full = rp
        if not _ok(p_full):
            return None
        return p_full, conf

    mc = 1 if (exact is not None and has_full) else 2
    cands = {}
    votes = []                                 # (p, margin, ncc)
    for ny in _loc_bands(fr, strip):
        o_lo, o_hi = max(0, p_lo + ny), min(hc - strip, p_hi + ny)
        if o_hi < o_lo:
            continue
        nccs = _ncc_scan(cs[o_lo:o_hi + strip], fr[ny:ny + strip])
        offs = list(range(o_lo, o_lo + len(nccs)))
        pk = _peaks(offs, nccs, strip)
        if not pk:
            continue
        for nc, o in pk:
            if nc >= 0.70:
                key = o - ny
                cands[key] = max(cands.get(key, 0.0), nc)
        if pk[0][0] < _NCC_OK:
            continue
        margin = pk[0][0] - (pk[1][0] if len(pk) > 1 else -1.0)
        if margin >= _NCC_MARGIN:
            votes.append((pk[0][1] - ny, margin, pk[0][0]))

    # —— ① 多带一致：按 ±3 行聚类，票多者先验（错位簇过不了交叉终验）——
    if votes:
        clusters = []
        for p, _m, _nc in votes:
            mem = [v for v in votes if abs(v[0] - p) <= 3]
            clusters.append((len(mem), sum(v[2] for v in mem), mem))
        clusters.sort(key=lambda c: (-c[0], -c[1]))
        tried = set()
        for n, _sn, mem in clusters:
            p = int(round(sum(v[0] for v in mem) / float(n)))
            if p in tried:
                continue
            tried.add(p)
            if n >= 2 and _verify_place(cs, fr, p, strip):
                r = _out(p, "high")
                if r is not None:
                    return r
        # 单票：NCC 很高且交叉终验通过才信（有像素级一致闸时 1 带即可 —— 重叠很窄的
        # 大幅滚动只放得下一条带；没有像素闸时要 2 带）
        for p, m, nc in sorted(votes, key=lambda v: -v[2]):
            if nc >= 0.93 and _verify_place(cs, fr, p, strip, min_checked=mc):
                r = _out(p, "high")
                if r is not None:
                    return r
    cand_p = sorted(cands, key=lambda p: -cands[p])[:5]
    # —— ② 歧义（重复内容）→ 全分辨率逐行 MAD p98 分辨 ——
    if cand_p and has_full:
        scored = []
        for p in cand_p:
            r = _p98_place(canvas_full, frame_full, int(round(p * ratio)), rr + 6, fs)
            if r is not None:
                scored.append(r)
        scored.sort()
        if scored and scored[0][0] <= 6.0 and \
           (len(scored) == 1 or scored[1][0] - scored[0][0] >= max(0.25, scored[0][0] * 0.5)):
            pf = scored[0][1]
            ps = int(round(pf / ratio))
            if _verify_place(cs, fr, ps, strip, min_checked=mc) and _ok(pf):
                return pf, "fine"
    # —— ③ 仍歧义 → 预测位置最近的候选（内容级完全一致才放行）——
    if cand_p:
        near = [p for p in cand_p if abs(p - pos_guess) <= max(radius * 0.6, 4)]
        if near:
            p = min(near, key=lambda q: abs(q - pos_guess))
            ok = True
            if has_full:
                r = _p98_place(canvas_full, frame_full, int(round(p * ratio)), rr, fs)
                ok = r is not None and r[0] <= 0.3
                if ok:
                    pf = r[1]
            if ok and _verify_place(cs, fr, p, strip):
                return (pf, "prior") if has_full else (int(p), "prior")
    # —— ④ 无像素锚（大片留白）→ 外部测量直推，仅当接缝不确定区全空白 ——
    if measured and not cands:
        p = int(round(pos_guess))
        if p_lo <= p <= p_hi:
            delta = max(4, int(abs(radius) * 0.12))
            if _blank_seam_place(cs, fr, p, delta):
                if _verify_place(cs, fr, p, strip, allow_blank=True):
                    r = _out(p, "prior", refine=False)
                    if r is not None:
                        return r
    return None, "miss"
