#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合成桌面图：框选引擎出界面图 / 端到端验收时替代真实冻结画面（绝不含 作者 的真实屏幕）。

    make_fixture(out_png, pt_w, pt_h, scale) -> {"windows": {...}, "qr_text": ...}

画面：渐变壁纸 + 菜单栏 + 两个假窗口（周报文档 / 色板与二维码）+ Dock。
返回各假窗口的 CG 全局矩形（pt，左上原点；假定这张图铺在主屏 (0,0)），
供悬停高亮的合成窗口列表和截文字验收用。
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFilter, ImageFont

_CJK = "/System/Library/Fonts/Hiragino Sans GB.ttc"
_LAT = "/System/Library/Fonts/HelveticaNeue.ttc"

REPORT_LINES = [
    ("产品周报 · 第 40 周", "h1"),
    ("本周完成", "h2"),
    ("· 框选引擎重写，热键到出现覆盖层压到 0.1 秒以内。", "p"),
    ("· 放大镜支持取色，按 C 复制十六进制颜色值。", "p"),
    ("· 截取文字：框选后本地识别，直接复制到剪贴板。", "p"),
    ("下周计划", "h2"),
    ("· 截后缩略图卡片支持拖进任何 App。", "p"),
    ("· 标注编辑器所有对象可选中、缩放、改色。", "p"),
]
QR_TEXT = "https://shotbox.example/beta"
PALETTE = ["#0A84FF", "#30D158", "#FF9F0A", "#FF375F", "#BF5AF2", "#64D2FF",
           "#1E6FD9", "#2E7D5B", "#E8B04A", "#C2453D", "#6A4FB3", "#3BA9C8"]


def _font(path, px, index=0):
    try:
        return ImageFont.truetype(path, int(px), index=index)
    except Exception:
        return ImageFont.load_default()


def _qr_image(text, px):
    """CoreImage 生成二维码（不引新依赖）→ PIL 图。"""
    import Quartz
    from Foundation import NSData
    from AppKit import NSBitmapImageRep, NSBitmapImageFileTypePNG
    import io
    f = Quartz.CIFilter.filterWithName_("CIQRCodeGenerator")
    f.setValue_forKey_(NSData.dataWithBytes_length_(text.encode(), len(text.encode())),
                       "inputMessage")
    f.setValue_forKey_("M", "inputCorrectionLevel")
    ci = f.outputImage()
    ext = ci.extent()
    n = int(ext.size.width)
    rep = NSBitmapImageRep.alloc().initWithCIImage_(ci)
    data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
    im = Image.open(io.BytesIO(bytes(data))).convert("RGB")
    k = max(1, px // n)
    return im.resize((n * k, n * k), Image.NEAREST)


def _rounded(draw, box, r, fill, outline=None, width=1):
    draw.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def _window(canvas, x, y, w, h, s, title, dark=False):
    """macOS 风格窗口：圆角 + 阴影 + 标题栏 + 红黄绿。坐标为 pt，内部按 scale 换算像素。"""
    X, Y, W, H, R = int(x * s), int(y * s), int(w * s), int(h * s), int(14 * s)
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((X, Y + int(10 * s), X + W, Y + H + int(10 * s)), radius=R,
                         fill=(0, 0, 0, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(int(22 * s)))
    canvas.alpha_composite(shadow)
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    body = (30, 31, 34, 255) if dark else (252, 252, 253, 255)
    _rounded(d, (X, Y, X + W, Y + H), R, body, outline=(0, 0, 0, 40), width=max(1, int(s)))
    bar = (44, 45, 49, 255) if dark else (240, 240, 243, 255)
    d.rounded_rectangle((X, Y, X + W, Y + int(38 * s)), radius=R, fill=bar)
    d.rectangle((X, Y + int(20 * s), X + W, Y + int(38 * s)), fill=bar)
    d.line((X, Y + int(38 * s), X + W, Y + int(38 * s)),
           fill=(0, 0, 0, 30) if not dark else (255, 255, 255, 18), width=max(1, int(s)))
    for i, c in enumerate([(255, 95, 87), (254, 188, 46), (40, 200, 64)]):
        cx, cy, rr = X + int((20 + i * 20) * s), Y + int(19 * s), int(6 * s)
        d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=c + (255,))
    f = _font(_CJK, 13 * s)
    tw = d.textlength(title, font=f)
    d.text((X + (W - tw) / 2, Y + int(11 * s)), title, font=f,
           fill=(235, 235, 240, 255) if dark else (60, 60, 67, 255))
    canvas.alpha_composite(layer)
    return (X, Y + int(38 * s), W, H - int(38 * s))


def make_fixture(out_png, pt_w=1800, pt_h=1125, scale=2.0):
    s = float(scale)
    W, H = int(pt_w * s), int(pt_h * s)
    # 壁纸：深靛 → 青 → 暖橙 对角渐变 + 柔光斑
    import numpy as np
    yy, xx = np.mgrid[0:H, 0:W].astype("float32")
    t = (xx / W * 0.65 + yy / H * 0.35)
    c0 = np.array([28, 32, 78], "float32")
    c1 = np.array([24, 116, 140], "float32")
    c2 = np.array([238, 150, 92], "float32")
    t3 = t[..., None]
    rgb = np.where(t3 < 0.55, c0 + (c1 - c0) * (t3 / 0.55), c1 + (c2 - c1) * ((t3 - 0.55) / 0.45))
    img = Image.fromarray(np.clip(rgb, 0, 255).astype("uint8"), "RGB").convert("RGBA")
    blobs = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(blobs)
    for (bx, by, br, col) in [(0.18, 0.78, 0.22, (120, 90, 255, 120)),
                              (0.82, 0.25, 0.20, (255, 190, 120, 110)),
                              (0.55, 0.60, 0.16, (80, 220, 210, 90))]:
        cx, cy, r = bx * W, by * H, br * W
        bd.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)
    img.alpha_composite(blobs.filter(ImageFilter.GaussianBlur(int(120 * s))))

    d = ImageDraw.Draw(img)
    # 菜单栏
    mb = int(28 * s)
    bar = Image.new("RGBA", (W, mb), (255, 255, 255, 60))
    img.alpha_composite(bar, (0, 0))
    fm = _font(_CJK, 13 * s)
    fmb = _font(_CJK, 13.5 * s)
    x = int(18 * s)
    d.text((x, int(6 * s)), "●", font=fm, fill=(255, 255, 255, 235))
    x += int(30 * s)
    for i, item in enumerate(["备忘录", "文件", "编辑", "格式", "显示", "窗口", "帮助"]):
        d.text((x, int(6 * s)), item, font=fmb if i == 0 else fm, fill=(255, 255, 255, 240))
        x += int(d.textlength(item, font=fm) + 22 * s)
    clock = "10月4日 周日 20:30"
    d.text((W - int(d.textlength(clock, font=fm) + 18 * s), int(6 * s)), clock, font=fm,
           fill=(255, 255, 255, 240))

    windows = {}
    # 窗口 1：周报文档（截文字演示）
    wx, wy, ww, wh = 150, 110, 820, 560
    cx, cy, cw, ch = _window(img, wx, wy, ww, wh, s, "周报.md")
    windows["doc"] = (wx, wy, ww, wh)
    d = ImageDraw.Draw(img)
    ty = cy + int(30 * s)
    for text, kind in REPORT_LINES:
        if kind == "h1":
            f = _font(_CJK, 28 * s, index=1)
            col = (28, 28, 30, 255)
            gap = 22
        elif kind == "h2":
            f = _font(_CJK, 19 * s, index=1)
            col = (40, 40, 45, 255)
            ty += int(10 * s)
            gap = 12
        else:
            f = _font(_CJK, 16.5 * s)
            col = (72, 72, 78, 255)
            gap = 10
        d.text((cx + int(44 * s), ty), text, font=f, fill=col)
        ty += int(f.size * 1.25) + int(gap * s)
    windows["doc_text"] = (wx + 30, wy + 38 + 20, ww - 60, (ty - cy) / s + 10)

    # 窗口 2：色板 + 二维码（放大镜取色 / 截文字二维码演示），深色
    px_, py_, pw_, ph_ = 1030, 250, 600, 400
    cx, cy, cw, ch = _window(img, px_, py_, pw_, ph_, s, "调色板", dark=True)
    windows["palette"] = (px_, py_, pw_, ph_)
    d = ImageDraw.Draw(img)
    sw, gap = 64 * s, 14 * s
    for i, hx in enumerate(PALETTE):
        r, c = divmod(i, 4)
        X0 = cx + int(32 * s + c * (sw + gap))
        Y0 = cy + int(30 * s + r * (sw + gap))
        rgb_ = tuple(int(hx[k:k + 2], 16) for k in (1, 3, 5))
        d.rounded_rectangle((X0, Y0, X0 + sw, Y0 + sw), radius=int(12 * s), fill=rgb_ + (255,))
    fq = _font(_CJK, 14 * s)
    qr = _qr_image(QR_TEXT, int(150 * s))
    qx = cx + int(32 * s + 4 * (sw + gap) + 6 * s)
    qy = cy + int(30 * s)
    card = (qx - int(12 * s), qy - int(12 * s), qx + qr.width + int(12 * s),
            qy + qr.height + int(44 * s))
    d.rounded_rectangle(card, radius=int(14 * s), fill=(255, 255, 255, 255))
    img.paste(qr, (qx, qy))
    cap = "扫码加入内测"
    d.text((qx + (qr.width - d.textlength(cap, font=fq)) / 2, qy + qr.height + int(10 * s)),
           cap, font=fq, fill=(60, 60, 67, 255))
    qr_pt = ((card[0] / s), (card[1] / s), (card[2] - card[0]) / s, (card[3] - card[1]) / s)
    windows["qr_card"] = qr_pt
    f2 = _font(_CJK, 13 * s)
    d.text((cx + int(32 * s), cy + int(30 * s + 3 * (sw + gap) + 6 * s)),
           "品牌色 · 12 色", font=f2, fill=(200, 200, 210, 255))

    # Dock
    n = 9
    icon, pad = 52 * s, 10 * s
    dw = n * icon + (n + 1) * pad
    dh = icon + 2 * pad
    dx, dy = (W - dw) / 2, H - dh - 8 * s
    dock = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dock)
    dd.rounded_rectangle((dx, dy, dx + dw, dy + dh), radius=int(22 * s), fill=(255, 255, 255, 70),
                         outline=(255, 255, 255, 110), width=max(1, int(s)))
    img.alpha_composite(dock)
    d = ImageDraw.Draw(img)
    cols = ["#0A84FF", "#30D158", "#FF9F0A", "#FF375F", "#BF5AF2", "#64D2FF", "#FFD60A",
            "#8E8E93", "#5E5CE6"]
    for i in range(n):
        X0 = dx + pad + i * (icon + pad)
        Y0 = dy + pad
        rgb_ = tuple(int(cols[i][k:k + 2], 16) for k in (1, 3, 5))
        d.rounded_rectangle((X0, Y0, X0 + icon, Y0 + icon), radius=int(13 * s), fill=rgb_ + (255,))
        d.rounded_rectangle((X0 + icon * 0.28, Y0 + icon * 0.28, X0 + icon * 0.72, Y0 + icon * 0.72),
                            radius=int(6 * s), fill=(255, 255, 255, 200))
    img.convert("RGB").save(out_png, dpi=(72 * s, 72 * s))
    return {"windows": windows, "qr_text": QR_TEXT, "size_pt": (pt_w, pt_h), "scale": s}


if __name__ == "__main__":
    import sys
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/shotbox-area-fixture.png"
    info = make_fixture(out)
    print(out, info)
