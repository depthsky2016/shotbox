# -*- coding: utf-8 -*-
"""界面文案禁用词（0.11.0）：用户看得到的字符串里不许出现内部黑话、露出的 Markdown 星号、不统一的引号。

扫的是 Python 源码里的字符串常量（含 f-string 的文字部分，以及内嵌的 HTML / JS / CSS 大字符串），
不扫文档字符串和注释——那是写给开发者的。
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FILES = ["onboarding.py", "onboarding_window.py", "app.py", "capture_shutter.py", "quick_access.py", "web.py"]
BANNED = ["降权", "来源路", "评级", "OCR 全文", "**", "『", "框选即复制快门"]


def _docstring_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def _hits(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip = _docstring_ids(tree)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            for line_no, line in enumerate(node.value.split("\n")):
                for w in BANNED:
                    if w in line:
                        out.append("%s:%d 含「%s」：%s" % (path.name, node.lineno + line_no, w, line.strip()[:70]))
    return out


class TestCopyTerms(unittest.TestCase):
    def test_no_banned_terms_in_user_visible_strings(self):
        hits = []
        for name in FILES:
            hits += _hits(ROOT / "shotbox" / name)
        self.assertEqual(hits, [], "界面文案里有禁用词：\n" + "\n".join(hits))

    def test_scanner_catches_banned_terms(self):
        # 自检：扫描器本身要抓得到（防止 AST 遍历写偏了永远绿）
        tree = ast.parse('x = "已收录 3 张（1 降权）"\ndef f():\n    """文档里的降权不算"""\n')
        skip = _docstring_ids(tree)
        found = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                 and id(n) not in skip and any(w in n.value for w in BANNED)]
        self.assertEqual(found, ["已收录 3 张（1 降权）"])


if __name__ == "__main__":
    unittest.main()
