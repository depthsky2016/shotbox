# -*- coding: utf-8 -*-
"""主窗口 / 剪贴板窗口 / 快速粘贴面板的颜色全部走令牌（0.11.0）。

四个常量 SPA_HTML、CLIPBOARD_HTML、PALETTE_HTML、_QP_THEME：
- 剔除 `--name:` 令牌定义行与含 COLOR_HEX 的色名映射行后，`#hex` 与 `rgba(` 命中数必须为 0；
- 四处都引用 /settings/tokens.css（深色令牌只在那一份文件里）；
- 引用的 var(--x) 都能在 tokens.css 或该页自己的别名行里找到定义，不会悄悄落到浏览器默认色。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import web

TOKENS_CSS = (ROOT / "shotbox" / "ui" / "settings" / "tokens.css").read_text(encoding="utf-8")
NAMES = {"SPA_HTML": web.SPA_HTML, "CLIPBOARD_HTML": web.CLIPBOARD_HTML,
         "PALETTE_HTML": web.PALETTE_HTML, "_QP_THEME": web._QP_THEME}
COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\(")
DEF_RE = re.compile(r"^\s*(?::root\{)?--[\w-]+\s*:")


def _defined(css):
    return set(re.findall(r"(--[\w-]+)\s*:", css))


class TestMainUiTokens(unittest.TestCase):
    def test_no_hardcoded_colors(self):
        for name, text in NAMES.items():
            hits = []
            for line in text.split("\n"):
                if DEF_RE.match(line) or "COLOR_HEX" in line:
                    continue
                if COLOR_RE.search(line):
                    hits.append(line.strip()[:90])
            self.assertEqual(hits, [], "%s 里有写死的颜色：\n%s" % (name, "\n".join(hits)))

    def test_all_reference_tokens_css(self):
        for name, text in NAMES.items():
            self.assertIn("/settings/tokens.css", text, name)

    def test_tokens_css_is_served(self):
        client = web.app.test_client()
        r = client.get("/settings/tokens.css")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/css", r.content_type)
        self.assertIn("--thumb-bg", r.get_data(as_text=True))

    def test_every_var_has_a_definition(self):
        base = _defined(TOKENS_CSS)
        for name in ("SPA_HTML", "CLIPBOARD_HTML", "PALETTE_HTML"):
            text = NAMES[name]
            known = base | _defined(text) | _defined(web._QP_THEME)
            # 只看 var(--x) 的名字；带兜底值 var(--x, ...) 的不要求定义
            used = set(re.findall(r"var\((--[\w-]+)\)", text))
            missing = sorted(used - known)
            self.assertEqual(missing, [], "%s 引用了没定义的令牌：%s" % (name, missing))

    def test_dark_tokens_in_two_places_stay_in_sync(self):
        # 媒体查询块与 data-theme="dark" 块里的深色令牌必须一致（逐个 --name: value 比较）
        m1 = re.search(r"@media \(prefers-color-scheme: dark\)\{(.*?)\n\}\n", TOKENS_CSS, re.S)
        m2 = re.search(r':root\[data-theme="dark"\]\{(.*?)\n\}', TOKENS_CSS, re.S)
        self.assertTrue(m1 and m2)

        def kv(block):
            return {k: v.strip() for k, v in re.findall(r"(--[\w-]+):\s*([^;]+);", block)}
        self.assertEqual(kv(m1.group(1)), kv(m2.group(1)))


if __name__ == "__main__":
    unittest.main()
