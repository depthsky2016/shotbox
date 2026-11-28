"""RR0.9：检查缺口记录的文本完整性，只输出长度、布尔值和哈希。"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import db


def token_from_title(value):
    chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", value)
    if chunks:
        return max(chunks, key=len)[:12]
    compact = re.sub(r"\s+", "", value)
    return compact[:12]


def digest(value):
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def main():
    ids = (19, 444)
    c = db.conn()
    out = []
    for rid in ids:
        row = c.execute("SELECT id, title FROM screenshots WHERE id=?", (rid,)).fetchone()
        title = row["title"] or ""
        token = token_from_title(title)
        sqlite_length = c.execute("SELECT length(title) FROM screenshots WHERE id=?", (rid,)).fetchone()[0]
        sqlite_instr = c.execute("SELECT instr(title, ?) FROM screenshots WHERE id=?", (token, rid)).fetchone()[0]
        out.append({
            "id": rid,
            "python_title_length": len(title),
            "sqlite_title_length": sqlite_length,
            "title_has_nul": "\x00" in title,
            "token_length": len(token),
            "token_has_nul": "\x00" in token,
            "sqlite_instr_position": sqlite_instr,
            "title_sha256_prefix": digest(title),
            "token_sha256_prefix": digest(token),
        })
    c.close()
    print(json.dumps({"content_exposure": "none", "integrity": out}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
