"""感知哈希（dHash），纯 Pillow 实现，用于跨路去重 / 近重复检测。

不能用文件字节 hash——同一张图 PNG/HEIC/剪贴板 TIFF 重编码后字节不同，
必须对解码后像素算感知哈希。
"""
from PIL import Image

_SIZE = 16  # -> 16*16 = 256 bit


def dhash(img: Image.Image, size: int = _SIZE) -> str:
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = g.load()
    bits = 0
    n = 0
    for y in range(size):
        for x in range(size):
            bits = (bits << 1) | (1 if px[x, y] < px[x + 1, y] else 0)
            n += 1
    return f"{bits:0{n // 4}x}"


def hamming(a: str, b: str) -> int:
    if not a or not b or len(a) != len(b):
        return 9999
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def image_signals(img: Image.Image, size: int = _SIZE) -> dict:
    """纯色/空白判别信号（复用同款灰度下采样，零额外开销）。
    返回 {distinct: 不同灰阶数, mono_ratio: 最高频灰阶占比, entropy: 香农熵}。
    出错时按「有内容」回退（distinct 大），绝不因判别失败误丢图。"""
    import math
    from collections import Counter
    try:
        g = img.convert("L").resize((size, size), Image.LANCZOS)
        px = list(g.getdata())
        n = len(px) or 1
        c = Counter(px)
        entropy = -sum((v / n) * math.log2(v / n) for v in c.values())
        return {
            "distinct": len(c),
            "mono_ratio": round(max(c.values()) / n, 3),
            "entropy": round(entropy, 3),
        }
    except Exception:
        return {"distinct": 999, "mono_ratio": 0.0, "entropy": 8.0}
