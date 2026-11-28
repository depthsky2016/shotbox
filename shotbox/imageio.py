"""图像稳健读取 + 缩略图。HEIC 走 Pillow，失败回退 macOS `sips`。

Tahoe HDR 屏截图默认存 HEIC，必须支持。
"""
import os
import subprocess
import tempfile
from PIL import Image

from . import config


def open_image(path: str):
    try:
        img = Image.open(path)
        img.load()
        return img.convert("RGB")
    except Exception:
        # HEIC / 不支持格式 -> sips 转 png 再读
        try:
            tmp = tempfile.mktemp(suffix=".png")
            r = subprocess.run(
                ["sips", "-s", "format", "png", path, "--out", tmp],
                capture_output=True, timeout=20,
            )
            if r.returncode != 0 or not os.path.exists(tmp):
                return None
            img = Image.open(tmp)
            img.load()
            img = img.convert("RGB")
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return img
        except Exception:
            return None


def content_crop(img: Image.Image):
    """智能取景：裁掉四周的纯色留白 / 窗口 chrome 纯色块，让缩略图对准「有内容的区域」。
    很多截图顶部/四周是大片底色或留白，死板取左上角会框到空白。做法：下采样算内容外接框
    （与四角中位背景色差异 > 阈值的像素的外接矩形），裁到它 + 一点 padding。
    保守：内容外接框太细（疑噪点）或几乎满图（无白边可裁）则不裁，返回原图。失败也返回原图。"""
    try:
        from PIL import ImageChops
        import statistics
        rgb = img.convert("RGB")
        W, H = rgb.size
        if W < 40 or H < 40:
            return img
        scale = min(1.0, 400.0 / max(W, H))           # 下采样算 bbox：快 + 抗噪
        sw, sh = max(1, int(W * scale)), max(1, int(H * scale))
        small = rgb.resize((sw, sh))
        s = max(2, sw // 40)
        corners = [small.crop((x, y, x + s, y + s)).resize((1, 1)).getpixel((0, 0))
                   for (x, y) in [(0, 0), (sw - s, 0), (0, sh - s), (sw - s, sh - s)]]
        bg = tuple(int(statistics.median(c[i] for c in corners)) for i in range(3))
        diff = ImageChops.difference(small, Image.new("RGB", (sw, sh), bg)).convert("L")
        mask = diff.point(lambda p: 255 if p > 22 else 0)
        bb = mask.getbbox()
        if not bb:
            return img
        l, t, r, b = bb
        cw, ch = r - l, b - t
        if cw < sw * 0.08 or ch < sh * 0.08:           # 太细 → 疑似一条线/噪点，不裁
            return img
        if cw > sw * 0.93 and ch > sh * 0.93:          # 几乎满图 → 没白边可裁
            return img
        pad = 0.012
        L = max(0, int((l / sw - pad) * W)); T = max(0, int((t / sh - pad) * H))
        R = min(W, int((r / sw + pad) * W)); B = min(H, int((b / sh + pad) * H))
        if R - L < 10 or B - T < 10:
            return img
        return rgb.crop((L, T, R, B))
    except Exception:
        return img


def make_thumb(img: Image.Image, key: str, maxdim: int = 520) -> str:
    t = content_crop(img).copy()                       # 先智能取景对准内容，再缩
    t.thumbnail((maxdim, maxdim))
    out = str(config.THUMBS / f"{key}.jpg")
    try:
        t.save(out, "JPEG", quality=82)
    except Exception:
        out = str(config.THUMBS / f"{key}.png")
        t.save(out)
    return out


def color_bucket(img):
    """主色桶：把图片缩小、按 HSV 统计像素落到哪个色桶，返回出现最多的"有色"桶
    （有色占比够才算，否则按灰阶明度返回 white/gray/black）。用于"按颜色"筛选。
    桶：red/orange/yellow/green/cyan/blue/purple/white/gray/black。失败返回 None。"""
    try:
        import colorsys
        from collections import Counter
        im = img.convert("RGB").resize((40, 40))
        cnt = Counter()
        for r, g, b in im.getdata():
            h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            if s < 0.18:
                bucket = "white" if v > 0.78 else ("black" if v < 0.22 else "gray")
            else:
                deg = h * 360.0
                if deg < 20 or deg >= 330:
                    bucket = "red"
                elif deg < 45:
                    bucket = "orange"
                elif deg < 70:
                    bucket = "yellow"
                elif deg < 165:
                    bucket = "green"
                elif deg < 200:
                    bucket = "cyan"
                elif deg < 255:
                    bucket = "blue"
                else:
                    bucket = "purple"
            cnt[bucket] += 1
        colored = {k: v for k, v in cnt.items() if k not in ("white", "gray", "black")}
        if colored and max(colored.values()) >= 40 * 40 * 0.12:   # 有色占比 ≥12%
            return max(colored, key=colored.get)
        return cnt.most_common(1)[0][0] if cnt else None
    except Exception:
        return None
