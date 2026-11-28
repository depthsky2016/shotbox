# -*- coding: utf-8 -*-
"""只读：在一张长图里数某个悬浮元素模板出现了几次（卡 F 的 before / after 基线）。

用法：python tests/floating_template_count.py <长图.png> <x0,y0,x1,y1 模板框> [--thr 0.92] [--dx 8]
模板从同一张图里裁（悬浮元素横向位置固定，只在模板 x 附近 ±dx 列内逐行搜），
NCC ≥ thr 的峰按「相距 < 模板高」合并成一次出现。只读图，不写任何文件。
"""
import argparse
import sys

import numpy as np
from PIL import Image


def count(path, box, thr=0.92, dx=8):
    g = np.asarray(Image.open(path).convert("L"), dtype=np.float32)
    x0, y0, x1, y1 = box
    t = g[y0:y1, x0:x1]
    th, tw = t.shape
    tz = (t - t.mean()) / (t.std() + 1e-6)
    best = np.full(g.shape[0] - th + 1, -1.0, dtype=np.float32)
    for x in range(max(0, x0 - dx), min(g.shape[1] - tw, x0 + dx) + 1):
        col = g[:, x:x + tw]
        win = np.lib.stride_tricks.sliding_window_view(col, (th, tw))[:, 0]
        m = win.mean(axis=(1, 2))
        s = win.std(axis=(1, 2)) + 1e-6
        ncc = ((win * tz).sum(axis=(1, 2)) - m * tz.sum()) / (s * th * tw)
        best = np.maximum(best, ncc.astype(np.float32))
    hits = np.flatnonzero(best >= thr)
    ys = []
    for y in hits:
        if ys and y - ys[-1][-1] < th:
            ys[-1].append(int(y))
        else:
            ys.append([int(y)])
    return [(grp[int(np.argmax(best[grp]))], float(best[grp].max())) for grp in ys]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("box")
    ap.add_argument("--thr", type=float, default=0.92)
    ap.add_argument("--dx", type=int, default=8)
    a = ap.parse_args()
    box = tuple(int(v) for v in a.box.split(","))
    occ = count(a.image, box, a.thr, a.dx)
    for y, s in occ:
        print("y=%d ncc=%.3f" % (y, s))
    print("COUNT", len(occ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
