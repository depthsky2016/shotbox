"""输出 RR0.9 召回缺口的结构信息，不输出截图内容或查询词。"""
from __future__ import annotations

import json
import os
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
    rows = c.execute("SELECT * FROM screenshots WHERE state='saved' ORDER BY id").fetchall()
    c.close()
    misses = []
    missing_originals = []
    missing_thumbnails = []
    for row in rows:
        if row["value_grade"] == "normal":
            source, token = token_for(row)
            if token:
                matches = db.search(token, include_low=False, limit=500)
                found = any(item["id"] == row["id"] for item in matches)
                if not found:
                    misses.append({
                        "id": row["id"],
                        "token_source": source,
                        "token_length": len(token),
                        "result_count": len(matches),
                        "has_ocr": bool((row["ocr_text"] or "").strip()),
                    })
        if not row["path"] or not os.path.exists(row["path"]):
            missing_originals.append(row["id"])
        if not row["thumb_path"] or not os.path.exists(row["thumb_path"]):
            missing_thumbnails.append(row["id"])
    report = {
        "content_exposure": "none",
        "normal_default_recall_misses": misses,
        "original_missing_ids": missing_originals,
        "thumbnail_missing_ids": missing_thumbnails,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
