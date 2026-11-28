"""时间衰减作业：把「时间维度」垃圾（过期验证码等）降到 trash（可清理）。

纯本机时间运算、零权限、可逆（只降 grade 不删）。规则保守、对敏感/双态项显式豁免。
启动 + scan 收尾各跑一次。
"""
import json
import re
from datetime import datetime, timezone, timedelta

from . import db, config

# 同时含这些「事后仍有价值」的实体/合集 → 永不自动降 trash
_EXEMPT_ENTITY = {"id_doc", "card", "iban", "money", "url", "email"}
_EXEMPT_COLL = {"receipt", "id_doc", "code", "design", "chat"}
_CONTRACT_HINTS = ["合同", "协议", "条款", "甲方", "乙方", "签署", "盖章"]
_ORDER_RE = re.compile(r"\d{8,}")  # 8 位以上数字串=疑似订单号/单号，双态项，保守不自动清


def run(days: int = None) -> int:
    """把过期的 otp（未钉住、无其他价值实体、非豁免）降到 trash。返回降级数。绝不抛。"""
    try:
        if days is None:
            try:
                days = int(config.load_config().get("cleanup_days", 10))
            except Exception:
                days = 10
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
        c = db.conn()
        try:
            rows = c.execute(
                "SELECT id, ocr_text, collections, captured_at FROM screenshots "
                "WHERE state='saved' AND value_grade!='trash' AND COALESCE(pinned,0)=0 "
                "AND collections LIKE '%\"otp\"%'").fetchall()
            to_trash = []
            for r in rows:
                # 真实时刻过期判定：fromisoformat 解析带 offset 时间再比 aware datetime，
                # 不用 ISO 字符串字典序（offset 在串尾不参与大小、跨时区/夏令时会误判）。
                try:
                    cap = datetime.fromisoformat(r["captured_at"])
                    if cap.tzinfo is None:
                        cap = cap.replace(tzinfo=timezone.utc)
                except Exception:
                    continue  # 解析不了的不动它
                if cap >= cutoff_dt:
                    continue  # 未到期
                try:
                    colls = set(json.loads(r["collections"] or "[]"))
                except Exception:
                    colls = set()
                if colls & _EXEMPT_COLL:
                    continue  # 同属票据/证件/代码/设计/对话 → 不动
                text = r["ocr_text"] or ""
                if any(h in text for h in _CONTRACT_HINTS) or _ORDER_RE.search(text):
                    continue  # 合同 / 含长数字串(疑似订单号) → 保守不清
                ents = c.execute(
                    "SELECT etype, conf FROM entities WHERE shot_id=?", (r["id"],)).fetchall()
                if any(e["etype"] in _EXEMPT_ENTITY and (e["conf"] or 0) >= 0.8 for e in ents):
                    continue  # 有其他高 conf 价值实体 → 不动
                to_trash.append(r["id"])
        finally:
            c.close()
        if to_trash:
            db.set_grade_ids(to_trash, "trash")
            print(f"[shotbox] time-decay: {len(to_trash)} 过期项降 trash", flush=True)
        return len(to_trash)
    except Exception as e:
        print("[shotbox] time-decay failed:", e, flush=True)
        return 0
