"""本地实体抽取（保证档，零依赖、纯标准库正则 + 校验位）。

从 OCR 文本里抽出可直接复用的结构化片段：验证码 / 链接 / 邮箱 / 电话 /
金额 / 日期 / 银行卡 / IBAN / 身份证 / 代码。全本机、不出网、不引第三方。

设计要点：
- 优先级 email>url>card>iban>id_doc>money>datetime>phone>otp>code，用 occupied
  区间表跨类型去重 —— 高优先级已占用的字符区间，低优先级不再吃（防一段文本被多类
  重复抽取，例如卡号里的数字段不会再被 money/phone 重复命中）。
- 强格式（卡/IBAN/身份证）过校验位（Luhn / mod-97 / GB11643），过不了不收，避免误报。
- conf 分层：强格式高、裸 6 位 OTP 须附近有验证码关键词才给中等 conf。
- 敏感类型（card/iban/id_doc）在 meta 标 sensitive=True，复用层据此打码。

OTP / 代码关键词以 enrich 为单一真源（本文件直接 import，不维护第二份）。
"""
import re

from .enrich import OTP_KEYWORDS, CODE_HINTS

# 智能合集 slug（唯一真源，web/enrich 共用）
COLLECTION_SLUGS = ["otp", "receipt", "link", "chat", "code", "design", "id_doc"]

# —— 正则集（按需命名捕获，统一在 _scan 里跑）——
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_RE_URL = re.compile(r"https?://[^\s<>\"'，。；）)】」]+", re.I)
# 银行卡：13~19 位，允许空格/连字符分组（抽取后去分隔符再过 Luhn）
_RE_CARD = re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")
# IBAN：两位国家码 + 两位校验 + 11~30 位字母数字
_RE_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
# 中国身份证 18 位（末位可为 X）
_RE_IDCARD = re.compile(r"\b\d{17}[\dXx]\b")
# 金额：货币符号在前 或 数字后跟货币词
_RE_MONEY = re.compile(
    r"(?:[¥$€£]|￥)\s?\d[\d,]*(?:\.\d{1,2})?"
    r"|\b\d[\d,]*(?:\.\d{1,2})?\s?(?:元|块|RMB|CNY|USD|美元|人民币)\b",
    re.I,
)
# 日期时间：2024-01-02 / 2024/1/2 / 2024年1月2日，可带 时间
_RE_DATETIME = re.compile(
    r"\b\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?",
)
# 电话：中国手机号 1[3-9]xxxxxxxxx，或带分隔符的座机/国际号
_RE_PHONE = re.compile(
    r"\b(?:\+?86[ \-]?)?1[3-9]\d{9}\b"
    r"|\b(?:\+?\d{1,3}[ \-]?)?(?:\d{3,4}[ \-]\d{3,4}[ \-]?\d{3,4})\b",
)
# OTP：独立的 4~8 位数字串（附近有验证码关键词才收）
_RE_OTP = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
# 颜色 hex：#RRGGBB / #RGB（# 前缀唯一，零歧义，低误报）
_RE_COLOR = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")

_CARD_SCHEMES = (
    ("4", "visa"),
    ("5", "mastercard"),
    ("34", "amex"), ("37", "amex"),
    ("62", "unionpay"),
    ("35", "jcb"),
    ("6011", "discover"),
)
_ID_W = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
_ID_CHK = "10X98765432"


def _luhn_ok(num: str) -> bool:
    """银行卡 Luhn 校验。"""
    digits = [int(d) for d in num if d.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total, alt = 0, False
    for d in reversed(digits):
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _iban_ok(s: str) -> bool:
    """IBAN mod-97 校验。"""
    s = s.upper()
    rearr = s[4:] + s[:4]
    digits = "".join(str(int(c, 36)) if c.isalpha() else c for c in rearr)
    try:
        return int(digits) % 97 == 1
    except ValueError:
        return False


def _idcard_ok(s: str) -> bool:
    """GB11643 身份证 18 位校验位。"""
    body = s.upper()
    if len(body) != 18:
        return False
    try:
        total = sum(int(body[i]) * _ID_W[i] for i in range(17))
    except ValueError:
        return False
    return _ID_CHK[total % 11] == body[17]


def _card_scheme(num: str) -> str:
    for pre, name in _CARD_SCHEMES:
        if num.startswith(pre):
            return name
    return "unknown"


def _near_otp_keyword(text: str, start: int, end: int = None, window: int = 22) -> bool:
    # 前后都看：中文「验证码 123456」关键词在前，「123456 是你的验证码 / is your code」在后。
    e = end if end is not None else start
    before = text[max(0, start - window): start].lower()
    after = text[e: e + window].lower()
    return any((k in before) or (k in after) for k in OTP_KEYWORDS)


def extract(text: str):
    """从文本抽取实体，返回 list[dict]（etype/value/raw/conf/span_start/span_end/meta）。

    跨类型去重：按优先级顺序处理，命中区间标记 occupied，后续类型跳过重叠区间。
    """
    text = text or ""
    if not text.strip():
        return []
    occupied = []  # list[(start, end)]
    out = []

    def _free(a, b):
        return all(b <= s or a >= e for s, e in occupied)

    def _add(etype, value, raw, conf, a, b, meta=None):
        occupied.append((a, b))
        out.append({
            "etype": etype, "value": value, "raw": raw, "conf": conf,
            "span_start": a, "span_end": b, "meta": meta,
        })

    # 1) email
    for m in _RE_EMAIL.finditer(text):
        a, b = m.span()
        if _free(a, b):
            _add("email", m.group(0), m.group(0), 0.95, a, b)
    # 2) url
    for m in _RE_URL.finditer(text):
        a, b = m.span()
        if _free(a, b):
            v = m.group(0).rstrip(".,;)")
            host = None
            try:
                from urllib.parse import urlparse
                host = urlparse(v).hostname
            except Exception:
                host = None
            _add("url", v, m.group(0), 0.92, a, b, {"host": host} if host else None)
    # 2.5) color（颜色 hex，# 前缀唯一无歧义，优先于 card/数字类）
    for m in _RE_COLOR.finditer(text):
        a, b = m.span()
        if _free(a, b):
            _add("color", m.group(0), m.group(0), 0.97, a, b)
    # 3) card（过 Luhn）
    for m in _RE_CARD.finditer(text):
        a, b = m.span()
        if not _free(a, b):
            continue
        norm = re.sub(r"[ \-]", "", m.group(0))
        if _luhn_ok(norm):
            _add("card", norm, m.group(0), 0.9, a, b,
                 {"scheme": _card_scheme(norm), "sensitive": True})
    # 4) iban（过 mod-97）
    for m in _RE_IBAN.finditer(text):
        a, b = m.span()
        if _free(a, b) and _iban_ok(m.group(0)):
            _add("iban", m.group(0).upper(), m.group(0), 0.93, a, b, {"sensitive": True})
    # 5) id_doc（中国身份证，过校验位）
    for m in _RE_IDCARD.finditer(text):
        a, b = m.span()
        if _free(a, b) and _idcard_ok(m.group(0)):
            _add("id_doc", m.group(0).upper(), m.group(0), 0.9, a, b,
                 {"scheme": "cn_id", "sensitive": True})
    # 6) money
    for m in _RE_MONEY.finditer(text):
        a, b = m.span()
        if not _free(a, b):
            continue
        raw = m.group(0)
        cur = "CNY" if ("¥" in raw or "￥" in raw or "元" in raw or "块" in raw
                        or "RMB" in raw.upper() or "CNY" in raw.upper() or "人民币" in raw) else None
        if cur is None:
            up = raw.upper()
            if "$" in raw or "USD" in up or "美元" in raw:
                cur = "USD"
            elif "€" in raw:
                cur = "EUR"
            elif "£" in raw:
                cur = "GBP"
        _add("money", raw.strip(), raw, 0.8, a, b, {"currency": cur} if cur else None)
    # 7) datetime
    for m in _RE_DATETIME.finditer(text):
        a, b = m.span()
        if _free(a, b):
            _add("datetime", m.group(0), m.group(0), 0.75, a, b)
    # 8) phone
    for m in _RE_PHONE.finditer(text):
        a, b = m.span()
        if not _free(a, b):
            continue
        norm = re.sub(r"[ \-]", "", m.group(0))
        # 中国手机号高 conf，其余中等
        conf = 0.88 if re.fullmatch(r"(?:\+?86)?1[3-9]\d{9}", norm) else 0.6
        _add("phone", norm, m.group(0), conf, a, b)
    # 9) otp（裸数字串，须附近有验证码关键词）
    for m in _RE_OTP.finditer(text):
        a, b = m.span()
        if not _free(a, b):
            continue
        val = m.group(0)
        if 4 <= len(val) <= 8 and _near_otp_keyword(text, a, b):
            _add("otp", val, val, 0.7, a, b)
    # 9b) 裸数字验证码豁免：整屏 OCR 基本就是一个孤立 4-8 位数字（用户只框选了码、没「验证码」字样）。
    #     给中置信 otp 实体 → 触发 pipeline 实体豁免（截完保持默认可见，修命门②）+ 进 otp 合集
    #     （到期仍由 decay 正常降 trash；conf 0.5 不在 decay 的高 conf 豁免集，不会误保）。
    if not any(e["etype"] == "otp" for e in out):
        _stripped = re.sub(r"\s+", "", text)
        for m in _RE_OTP.finditer(text):
            a, b = m.span()
            val = m.group(0)
            if 4 <= len(val) <= 8 and _free(a, b) and len(_stripped) <= len(val) + 4:
                _add("otp", val, val, 0.5, a, b)
                break
    # 10) code（命中代码特征行才收一段，避免噪声；按行扫描）
    if any(h in text.lower() for h in CODE_HINTS):
        for m in re.finditer(r"[^\n]*\S[^\n]*", text):
            a, b = m.span()
            line = m.group(0)
            low = line.lower()
            if any(h in low for h in CODE_HINTS) and _free(a, b):
                _add("code", line.strip()[:200], line, 0.55, a, b)

    out.sort(key=lambda e: (e["span_start"] if e["span_start"] is not None else 1 << 30))
    return out
