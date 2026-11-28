# -*- coding: utf-8 -*-
"""诊断 find_scroll_v2 决策过程:对已知真值的帧对打印内部状态。"""
import os
import sys
import numpy as np
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from shotbox import stitch  # noqa: E402
from test_stitch_failure_modes import truth_repeating, truth_blank, truth_article, frames_from, VIEW_H  # noqa: E402


def diag(name, gen, step, pairs=3):
    truth = gen()
    frames = frames_from(truth, step)
    arrs = [np.asarray(f.convert("RGB")) for f in frames]
    smalls = [stitch._gray_small(a) for a in arrs]
    fulls = [np.asarray(Image.fromarray(a).convert("L"), dtype=np.float32) for a in arrs]
    ratio = smalls[0][1]
    true_s = step / ratio
    print(f"\n== {name} step={step} 真值 s≈{true_s:.1f}(降采样) ratio={ratio:.3f} ==")
    prior = None
    for i in range(1, min(pairs + 1, len(arrs))):
        ps, _ = smalls[i - 1]
        ns, _ = smalls[i]
        h = min(ps.shape[0], ns.shape[0])
        strip = int(min(36, max(6, h // 6)))
        bands = stitch._select_bands(ns[:h], strip)
        print(f" 帧{i-1}->{i}: strip={strip} bands={[(ny, round(e,2)) for ny, e in bands]}")
        for ny, _e in bands:
            lo = ny + 2
            if lo > h - strip:
                print(f"   带@{ny}: (可行域空)")
                continue
            offs, nccs = stitch._ncc_curve(ps[:h], ns[ny:ny + strip], ny, lo, h - strip)
            pk = stitch._peaks(offs, nccs, strip)
            print(f"   带@{ny}: 可测上限 s≤{h-strip-ny} 峰={[(round(nc,3), o - ny) for nc, o in pk]}")
        s, conf, sf = stitch.find_scroll_v2(ps, ns, prior=prior, prev_full=fulls[i - 1], next_full=fulls[i])
        print(f"   → 判定 s={s} conf={conf} sf={sf}(真值 {true_s:.1f} · prior={prior})")
        if conf != "miss":
            prior = s


if __name__ == "__main__":
    diag("对照 普通文章", truth_article, 350)
    diag("F1 重复列表", truth_repeating, 350)
    diag("F2 大片留白", truth_blank, 350, pairs=4)
