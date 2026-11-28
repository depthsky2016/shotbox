"""实体智能动作层（A 方向，见 docs/product-thinking.md）。

给一个实体（etype + value）返回可执行的一键动作。**截图 OCR 实体 + 剪贴板文本实体共用这一套** ——
A 做对了就是 C（双向打通）的底座：一套动作系统，两个子系统消费。

准入纪律（防膨胀）：只做类型低误报 + 动作真·一键有用 + 高频的类型。
第一刀 = url / phone / email / color。快递号（误报高）不做。
动作 kind：open_url（走 NSWorkspace 开 http/https/tel/mailto）/ copy（设剪贴板）。
"""


def _hex_to_rgb(h: str):
    h = (h or "").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return None
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:
        return None


def actions_for(etype: str, value: str, meta=None):
    """返回该实体的动作列表 [{label, kind, value}]。value 是动作载荷。无动作返回 []。"""
    v = value or ""
    if etype == "url":
        return [{"label": "打开", "kind": "open_url", "value": v},
                {"label": "复制", "kind": "copy", "value": v}]
    if etype == "phone":
        num = "".join(c for c in v if c.isdigit() or c == "+")
        return [{"label": "打电话", "kind": "open_url", "value": "tel:" + num},
                {"label": "复制", "kind": "copy", "value": v}]
    if etype == "email":
        return [{"label": "发邮件", "kind": "open_url", "value": "mailto:" + v},
                {"label": "复制", "kind": "copy", "value": v}]
    if etype == "color":
        out = []
        rgb = _hex_to_rgb(v)
        if rgb:
            out.append({"label": "复制 RGB", "kind": "copy", "value": f"rgb({rgb[0]}, {rgb[1]}, {rgb[2]})"})
        out.append({"label": "复制 HEX", "kind": "copy", "value": v})
        return out
    return []


# UI 能展示动作的实体类型（其余实体不加动作按钮，保持极简）
ACTIONABLE = {"url", "phone", "email", "color"}


def swatch_hex(value: str):
    """颜色实体的展示色块 hex（#RRGGBB）；非合法颜色返回 None。"""
    rgb = _hex_to_rgb(value)
    if rgb is None:
        return None
    return "#%02x%02x%02x" % rgb


def detect_actions(text: str, limit: int = 6):
    """对一段文本抽实体 → 汇总所有可执行动作项，供剪贴板/片段行内展示。
    返回 [{etype, value, swatch, actions:[...]}]，只含 ACTIONABLE 类型、去重、限量。"""
    from . import entities
    try:
        ents = entities.extract(text or "")
    except Exception:
        return []
    seen = set()
    out = []
    for e in ents:
        et, val = e.get("etype"), e.get("value")
        if et not in ACTIONABLE or not val:
            continue
        key = (et, val)
        if key in seen:
            continue
        seen.add(key)
        acts = actions_for(et, val, e.get("meta"))
        if acts:
            out.append({"etype": et, "value": val, "swatch": swatch_hex(val) if et == "color" else None, "actions": acts})
        if len(out) >= limit:
            break
    return out
