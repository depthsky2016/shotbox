"""RR0.9：保证查询片段来自字段原文，检测 SQLite 索引路径完整性。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import db

FIELDS = ("title", "ocr_text", "tags", "app_name", "category")


def fragment_for(row):
    for source in FIELDS:
        value = (row[source] or "").strip()
        if value:
            return source, value[:6]
    return "", ""


def main():
    c = db.conn()
    rows = c.execute("SELECT * FROM screenshots WHERE state='saved' AND value_grade='normal' ORDER BY id").fetchall()
    c.close()
    eligible = 0
    recalled = 0
    misses = []
    for row in rows:
        source, fragment = fragment_for(row)
        if not fragment:
            continue
        eligible += 1
        matches = db.search(fragment, include_low=False, limit=500)
        if any(item["id"] == row["id"] for item in matches):
            recalled += 1
        else:
            misses.append({
                "id": row["id"],
                "source": source,
                "fragment_length": len(fragment),
                "result_count": len(matches),
                "fragment_is_substring_of_source": fragment in (row[source] or ""),
            })
    report = {
        "content_exposure": "none",
        "method": "Use the first six characters of a non-empty indexed field; the fragment is guaranteed to be a substring of that field and is never emitted.",
        "eligible_records": eligible,
        "recalled_records": recalled,
        "self_recall_pct": round(100 * recalled / eligible, 2) if eligible else 0.0,
        "misses": misses,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
