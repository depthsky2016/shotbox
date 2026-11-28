"""Retrieval Reliability 0.9：全量、无内容输出的检索可发现性基线。"""
from __future__ import annotations

import json
import os
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import db

TEXT_FIELDS = ("title", "ocr_text", "tags", "app_name", "category")
TOKEN_FIELDS = ("title", "ocr_text", "tags", "app_name", "category")


def text(row, field: str) -> str:
    return (row[field] or "").strip()


def query_token(row) -> str:
    """生成 4–12 字符查询 token；绝不输出 token 或截图内容。"""
    for field in TOKEN_FIELDS:
        value = text(row, field)
        if not value:
            continue
        chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", value)
        if chunks:
            return max(chunks, key=len)[:12]
        compact = re.sub(r"\s+", "", value)
        if len(compact) >= 2:
            return compact[:12]
    return ""


def pct(numerator: int, denominator: int) -> float:
    return round(100 * numerator / denominator, 2) if denominator else 0.0


def percentile(values: list[int], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    lower, upper = int(index), min(int(index) + 1, len(ordered) - 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower), 2)


def recall(rows, include_low: bool) -> dict:
    eligible = recalled = zero_result = capped = errors = 0
    result_sizes: list[int] = []
    for row in rows:
        token = query_token(row)
        if not token:
            continue
        eligible += 1
        try:
            matches = db.search(token, include_low=include_low, limit=500)
        except Exception:
            errors += 1
            continue
        result_sizes.append(len(matches))
        if not matches:
            zero_result += 1
        if len(matches) >= 500:
            capped += 1
        if any(match["id"] == row["id"] for match in matches):
            recalled += 1
    return {
        "eligible_records": eligible,
        "top_500_recalled_records": recalled,
        "top_500_recall_pct": pct(recalled, eligible),
        "zero_result_queries": zero_result,
        "queries_capped_at_500": capped,
        "mean_result_count": round(statistics.mean(result_sizes), 2) if result_sizes else 0.0,
        "median_result_count": round(statistics.median(result_sizes), 2) if result_sizes else 0.0,
        "p95_result_count": percentile(result_sizes, 0.95), "query_errors": errors,
    }


def main() -> None:
    c = db.conn()
    rows = c.execute("SELECT * FROM screenshots ORDER BY id ASC").fetchall()
    entity_counts = dict(c.execute("SELECT shot_id, COUNT(*) FROM entities GROUP BY shot_id").fetchall())
    c.close()

    states = Counter((r["state"] or "<null>") for r in rows)
    saved = [r for r in rows if r["state"] == "saved"]
    normal = [r for r in saved if r["value_grade"] == "normal"]
    low = [r for r in saved if r["value_grade"] == "low"]
    other_grade = [r for r in saved if r["value_grade"] not in ("normal", "low")]
    total = len(saved)
    nonempty = {field: sum(bool(text(r, field)) for r in saved) for field in TEXT_FIELDS}
    all_text_empty = sum(not any(text(r, f) for f in TEXT_FIELDS) for r in saved)
    original_exists = sum(bool(text(r, "path")) and os.path.exists(text(r, "path")) for r in saved)
    thumb_exists = sum(bool(text(r, "thumb_path")) and os.path.exists(text(r, "thumb_path")) for r in saved)
    with_entities = sum(entity_counts.get(r["id"], 0) > 0 for r in saved)

    output = {
        "suite": "Retrieval Reliability 0.9 - discoverability baseline",
        "content_exposure": "none; only aggregate metrics emitted",
        "database": {
            "records_all_states": len(rows),
            "states": dict(sorted(states.items())),
            "records_saved": total,
            "normal_default_visible": len(normal),
            "low_hidden_by_default": len(low),
            "other_or_missing_value_grade": len(other_grade),
        },
        "index_completeness_pct": {field: pct(nonempty[field], total) for field in TEXT_FIELDS},
        "index_completeness_count": nonempty,
        "records_all_retrieval_text_empty": all_text_empty,
        "asset_availability_pct": {
            "original_path_exists": pct(original_exists, total),
            "thumbnail_exists": pct(thumb_exists, total),
        },
        "entity_coverage_pct": pct(with_entities, total),
        "default_search_self_recall_normal_only": recall(normal, include_low=False),
        "include_low_search_self_recall_all_saved": recall(saved, include_low=True),
        "method": "For every saved record, derive a 4-12 character token from indexed fields. Default metrics test normal-grade records with include_low=False; inclusive metrics test all saved records with include_low=True. A record passes only if it is present in db.search(..., limit=500). Tokens and screenshot content are never emitted.",
    }
    print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
