"""RR0.9：对自召回缺口记录检查检索路径，不输出用户内容或 token。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import db

FIELDS = ("title", "ocr_text", "tags", "app_name", "category")


def token_for(row):
    for source in FIELDS:
        value = (row[source] or "").strip()
        chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", value)
        if chunks:
            return source, max(chunks, key=len)[:12]
        compact = re.sub(r"\s+", "", value)
        if len(compact) >= 2:
            return source, compact[:12]
    return "", ""


def main():
    c = db.conn()
    rows = c.execute("SELECT * FROM screenshots WHERE state='saved' AND value_grade='normal' ORDER BY id").fetchall()
    c.close()
    details = []
    for row in rows:
        source, token = token_for(row)
        if not token:
            continue
        matches = db.search(token, include_low=False, limit=500)
        if any(item["id"] == row["id"] for item in matches):
            continue
        c = db.conn()
        direct_same_field = c.execute(
            f"SELECT COUNT(*) FROM screenshots WHERE id=? AND {source} LIKE ?",
            (row["id"], f"%{token}%"),
        ).fetchone()[0]
        direct_search_where = c.execute(
            "SELECT COUNT(*) FROM screenshots WHERE id=? AND state='saved' AND value_grade='normal' AND (title LIKE ? OR ocr_text LIKE ? OR tags LIKE ? OR app_name LIKE ? OR category LIKE ?)",
            (row["id"],) + (f"%{token}%",) * 5,
        ).fetchone()[0]
        c.close()
        details.append({
            "id": row["id"],
            "token_source": source,
            "token_length": len(token),
            "db_search_result_ids": [item["id"] for item in matches],
            "direct_same_field_like_count": direct_same_field,
            "direct_full_where_like_count": direct_search_where,
        })
    print(json.dumps({"content_exposure": "none", "miss_path_details": details}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
