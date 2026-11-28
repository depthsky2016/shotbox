"""规则富化（保证档，零依赖、本地、可解释）：标题 / 标签 / 分类 / 垃圾分级。

端侧 LLM（Foundation Models）/ 向量语义是增强档，有就锦上添花、没有回落到这里，
所以这一层必须独立成立、覆盖 80% 体验。
"""
import re

OTP_KEYWORDS = [
    "验证码", "动态密码", "校验码", "安全码", "verification code",
    "one-time", "passcode", "otp", "code is", "your code",
]

APP_TAGS = {
    "com.tencent.xinWeChat": ("微信", "聊天"),
    "com.tencent.WeWorkMac": ("企业微信", "聊天"),
    "com.apple.MobileSMS": ("信息", "聊天"),
    "com.tinyspeck.slackmacgap": ("Slack", "聊天"),
    "ru.keepcoder.Telegram": ("Telegram", "聊天"),
    "com.apple.Safari": ("Safari", "网页"),
    "com.google.Chrome": ("Chrome", "网页"),
    "company.thebrowser.Browser": ("Arc", "网页"),
    "com.microsoft.edgemac": ("Edge", "网页"),
    "org.mozilla.firefox": ("Firefox", "网页"),
    "com.apple.dt.Xcode": ("Xcode", "技术"),
    "com.microsoft.VSCode": ("VS Code", "技术"),
    "com.apple.Terminal": ("终端", "技术"),
    "com.googlecode.iterm2": ("iTerm", "技术"),
    "com.apple.Preview": ("预览", "文档"),
    "com.apple.finder": ("访达", "文件"),
    "notion.id": ("Notion", "笔记"),
    "md.obsidian": ("Obsidian", "笔记"),
    "com.apple.iWork.Keynote": ("Keynote", "演示"),
}

CODE_HINTS = ["def ", "function ", "import ", "class ", "select ", "const ",
              "return ", "#include", "</", ")=>", "async ", "$ "]
MONEY_HINTS = ["¥", "$", "发票", "金额", "订单", "支付", "账单", "invoice", "total", "应付"]
# 过渡 UI：一闪而过的中间态（加载/空状态/骨架屏），留了也不会再看 → 降权
TRANSITION_HINTS = ["加载中", "正在加载", "请稍候", "请稍后", "正在", "暂无数据", "暂无内容",
                    "连接中", "加载失败", "loading", "please wait", "no data", "no results",
                    "no content", "empty", "connecting", "retrying"]


def _first_line(text: str) -> str:
    for ln in text.splitlines():
        s = ln.strip()
        if len(s) >= 2:
            return s
    return ""


def enrich(ocr_text, app_bundle, app_name, width, height) -> dict:
    text = ocr_text or ""
    low = text.lower()
    tags, signals = set(), []
    category = "其他"

    if app_bundle in APP_TAGS:
        _, cat = APP_TAGS[app_bundle]
        tags.add(cat)
        category = cat
    if any(h in low for h in CODE_HINTS):
        tags.add("技术")
        category = "技术"
    if any(m.lower() in low for m in MONEY_HINTS):
        tags.add("票据")
        category = "票据"
    if "http://" in low or "https://" in low:
        tags.add("链接")

    title = _first_line(text) or f"{app_name or '截图'} · 无文字图像"
    title = title[:42]

    # —— 垃圾分级（仅降权，绝不删）——
    # 只对「价值维度」（永久没内容/低信息）降权。验证码这类「时间维度」不在此降——
    # 它截的当下价值最高（用户正等着用），由 pipeline 的实体豁免保留为 normal，
    # 再由时间衰减作业到期降 trash。这修了原来「截完验证码立刻从默认搜索消失」的命门 bug，
    # 也救回价格/楼层/端口等短数字串被误判验证码的情况。
    score = 0
    body = text.strip()
    stripped = re.sub(r"\s+", "", body)
    # 内容稀疏：去空白后极短（加载/空状态/骨架屏）。实体豁免在 pipeline（这里无 ents），需叠加另一信号才降。
    if len(stripped) < 8:
        signals.append("内容稀疏")
        score += 35
    # 过渡 UI：短文本 + 命中过渡词（整屏是中间态，非内容里提到 loading）→ 可单独降权。
    if any(h in low for h in TRANSITION_HINTS) and len(stripped) < 40:
        signals.append("过渡UI")
        score += 55
    # 极小尺寸：只作信号之一，不单独定生死（避免误杀图标/favicon/竖屏局部截图）。
    if (width and width < 300) or (height and height < 300):
        signals.append("极小尺寸")
        score += 20

    value_grade = "low" if (score >= 50 or len(signals) >= 2) else "normal"

    return {
        "title": title,
        "tags": sorted(tags),
        "category": category,
        "value_grade": value_grade,
        "junk_signals": signals,
        "junk_score": score,
        "engine": "heuristic",
    }


# —— 聊天类来源 bundle（用于 'chat' 合集归属）——
CHAT_BUNDLES = {
    "com.tencent.xinWeChat", "com.tencent.WeWorkMac", "com.apple.MobileSMS",
    "com.tinyspeck.slackmacgap", "ru.keepcoder.Telegram", "com.hnc.Discord",
    "com.apple.iChat", "jp.naver.line.mac",
}
RECEIPT_HINTS = ["发票", "订单", "账单", "收据", "支付", "付款", "invoice", "receipt", "total", "应付", "实付"]


def classify_collections(text, category, ents, width, height, app_bundle, value_grade):
    """据实体（entities.extract 产物）+ 元信息派生智能合集 slug 列表（允许多归属）。

    不在此重抽实体 —— ents 一律来自 entities.extract。返回 sorted(list[slug])。
    """
    text = text or ""
    low = text.lower()
    types = {e.get("etype") for e in (ents or [])}
    coll = set()

    if "otp" in types:
        coll.add("otp")
    if "url" in types:
        coll.add("link")
    if "id_doc" in types:
        coll.add("id_doc")
    if "code" in types:
        coll.add("code")
    # 票据：票据关键词，或「金额 + 日期」同现
    if any(h in low for h in RECEIPT_HINTS) or ("money" in types and "datetime" in types):
        coll.add("receipt")
    # 聊天：聊天类 app 来源，或被富化判为聊天分类
    if app_bundle in CHAT_BUNDLES or category == "聊天":
        coll.add("chat")
    # 设计：明显的设计/演示分类，或竖屏/超宽等非常规宽高比
    if category in ("演示", "设计") or _design_aspect(width, height):
        coll.add("design")

    return sorted(coll)


def _design_aspect(width, height) -> bool:
    """宽高比启发：超宽（横幅/设计稿）或明显竖窄，视作设计候选。"""
    try:
        if not width or not height:
            return False
        r = width / height
        return r >= 2.4 or r <= 0.42
    except Exception:
        return False
