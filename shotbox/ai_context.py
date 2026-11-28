"""Transport-independent local personal-input gateway for AI clients.

HTTP and MCP adapters authenticate a client and use the same scoped read,
Input Journal, automatic-management, audit, and undo primitives defined here.
The journal and audit log never persist OCR or clipboard bodies.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from typing import Any

from . import clipboard_store, db

SCOPES = frozenset(
    {
        "context.inbox.read",
        "context.search",
        "context.detail.read",
        "context.sensitive.read",
        "context.image.read",
        "context.manage.propose",
        "context.manage.apply",
        "context.manage.auto",
    }
)
MAX_INBOX_PAGE = 200
MAX_SEARCH_RESULTS = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_clients(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  scopes_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS input_journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_type TEXT NOT NULL,
  item_id INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'input.created',
  occurred_at TEXT NOT NULL,
  summary_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_input_journal_item ON input_journal(item_type, item_id);
CREATE TABLE IF NOT EXISTS ai_operations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id INTEGER NOT NULL,
  event_id INTEGER,
  target_type TEXT NOT NULL,
  target_id INTEGER NOT NULL,
  action TEXT NOT NULL,
  reason TEXT,
  before_json TEXT NOT NULL,
  after_json TEXT NOT NULL,
  automatic INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  undone_at TEXT,
  status TEXT NOT NULL DEFAULT 'applied'
);
CREATE INDEX IF NOT EXISTS idx_ai_operations_target ON ai_operations(target_type, target_id);
CREATE TABLE IF NOT EXISTS ai_access_audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id INTEGER,
  action TEXT NOT NULL,
  target_type TEXT,
  target_id INTEGER,
  outcome TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


def init() -> None:
    """Create the base Shotbox schema, gateway tables, and additive migration."""
    # The MCP/CLI adapter can be the first Shotbox entry point on a new machine.
    # Ensure screenshots exists before inspecting or migrating its columns.
    db.init()
    c = db.conn()
    c.executescript(SCHEMA)
    columns = {row["name"] for row in c.execute("PRAGMA table_info(screenshots)").fetchall()}
    if "ai_archived" not in columns:
        c.execute("ALTER TABLE screenshots ADD COLUMN ai_archived INTEGER DEFAULT 0")
    c.commit()
    c.close()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load_json(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return default


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _scope_list(scopes: Iterable[str]) -> list[str]:
    out = sorted({str(scope).strip() for scope in scopes if str(scope).strip()})
    unknown = set(out) - SCOPES
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(sorted(unknown))}")
    return out


def _string_list(value: Any, limit: int = 80) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        item = str(raw or "").strip()[:limit]
        key = item.casefold()
        if item and key not in seen:
            out.append(item)
            seen.add(key)
    return out


def _merge_unique(current: list[str], additions: list[str]) -> list[str]:
    return _string_list(list(current) + list(additions))


def create_client(name: str, scopes: Iterable[str]) -> dict[str, Any]:
    """Pair a client and return its plaintext bearer token exactly once."""
    init()
    client_name = (name or "AI client").strip()[:120]
    if not client_name:
        raise ValueError("Client name is required")
    normalized = _scope_list(scopes)
    if not normalized:
        raise ValueError("At least one scope is required")
    token = secrets.token_urlsafe(32)
    now = db.now_iso()
    c = db.conn()
    cur = c.execute(
        "INSERT INTO ai_clients(name,token_hash,scopes_json,created_at) VALUES(?,?,?,?)",
        (client_name, _token_hash(token), _json(normalized), now),
    )
    c.commit()
    client_id = cur.lastrowid
    c.close()
    return {
        "id": client_id,
        "name": client_name,
        "scopes": normalized,
        "token": token,
        "created_at": now,
    }


def list_clients() -> list[dict[str, Any]]:
    init()
    c = db.conn()
    rows = c.execute(
        "SELECT id,name,scopes_json,created_at,revoked_at,last_used_at "
        "FROM ai_clients ORDER BY id DESC"
    ).fetchall()
    c.close()
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "scopes": _load_json(row["scopes_json"], []),
            "created_at": row["created_at"],
            "revoked_at": row["revoked_at"],
            "last_used_at": row["last_used_at"],
        }
        for row in rows
    ]


def revoke_client(client_id: int) -> bool:
    init()
    c = db.conn()
    cur = c.execute(
        "UPDATE ai_clients SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
        (db.now_iso(), int(client_id)),
    )
    c.commit()
    changed = bool(cur.rowcount)
    c.close()
    return changed


def authenticate(token: str | None) -> dict[str, Any] | None:
    """Resolve a bearer token without returning or logging it."""
    init()
    if not token:
        return None
    c = db.conn()
    row = c.execute(
        "SELECT id,name,scopes_json,created_at FROM ai_clients "
        "WHERE token_hash=? AND revoked_at IS NULL",
        (_token_hash(token),),
    ).fetchone()
    if row:
        c.execute("UPDATE ai_clients SET last_used_at=? WHERE id=?", (db.now_iso(), row["id"]))
        c.commit()
    c.close()
    if not row:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "scopes": frozenset(_load_json(row["scopes_json"], [])),
        "created_at": row["created_at"],
    }


def has_scope(client: dict[str, Any], scope: str) -> bool:
    return scope in client.get("scopes", frozenset())


def audit(
    client: dict[str, Any] | None,
    action: str,
    target_type: str | None = None,
    target_id: int | None = None,
    outcome: str = "ok",
) -> None:
    init()
    c = db.conn()
    c.execute(
        "INSERT INTO ai_access_audit(client_id,action,target_type,target_id,outcome,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (client.get("id") if client else None, action, target_type, target_id, outcome, db.now_iso()),
    )
    c.commit()
    c.close()


def require_scope(client: dict[str, Any], scope: str) -> None:
    if not has_scope(client, scope):
        audit(client, "scope.denied", outcome="denied")
        raise PermissionError(f"Missing scope: {scope}")


def record_input(
    item_type: str,
    item_id: int,
    *,
    occurred_at: str | None = None,
    title: str = "",
    source: str = "",
    has_detail: bool = True,
) -> int:
    """Append an input event without persisting a user-content body in the journal."""
    if item_type not in {"screenshot", "clip"}:
        raise ValueError("Unsupported input type")
    init()
    # Sensitive clipboard items may exist from user-imported data or later
    # integrations. Their journal summary must never repeat a body excerpt.
    if item_type == "clip":
        clip = clipboard_store.get_clip(int(item_id))
        if clip and clip.get("sensitive"):
            title = "Sensitive clipboard item"
    summary = {
        "title": (title or "").strip()[:180],
        "source": (source or "").strip()[:120],
        "has_detail": bool(has_detail),
    }
    c = db.conn()
    cur = c.execute(
        "INSERT INTO input_journal(item_type,item_id,kind,occurred_at,summary_json) "
        "VALUES(?,?,?,?,?)",
        (item_type, int(item_id), "input.created", occurred_at or db.now_iso(), _json(summary)),
    )
    c.commit()
    event_id = cur.lastrowid
    c.close()
    return event_id


def inbox(client: dict[str, Any], cursor: int = 0, limit: int = 50) -> dict[str, Any]:
    require_scope(client, "context.inbox.read")
    init()
    after = max(0, int(cursor or 0))
    size = max(1, min(int(limit), MAX_INBOX_PAGE))
    c = db.conn()
    rows = c.execute(
        "SELECT * FROM input_journal WHERE id>? ORDER BY id ASC LIMIT ?",
        (after, size),
    ).fetchall()
    # 用户删掉（进回收站 / 彻底删除）的截图：事件照常给（游标连续），但标题来源一律抹掉
    shot_ids = sorted({row["item_id"] for row in rows if row["item_type"] == "screenshot"})
    live: set[int] = set()
    if shot_ids:
        ph = ",".join("?" * len(shot_ids))
        live = {r[0] for r in c.execute(
            f"SELECT id FROM screenshots WHERE state='saved' AND id IN ({ph})", shot_ids).fetchall()}
    c.close()

    def _summary(row: Any) -> dict[str, Any]:
        if row["item_type"] == "screenshot" and row["item_id"] not in live:
            return {"title": "", "source": "", "has_detail": False, "deleted": True}
        return _load_json(row["summary_json"], {})

    events = [
        {
            "cursor": row["id"],
            "kind": row["kind"],
            "item": {"type": row["item_type"], "id": row["item_id"]},
            "occurred_at": row["occurred_at"],
            "summary": _summary(row),
        }
        for row in rows
    ]
    audit(client, "context.inbox.read")
    return {"events": events, "next_cursor": events[-1]["cursor"] if events else after}


def _screenshot_summary(row: Any) -> dict[str, Any]:
    raw_tags = _load_json(row["tags"], None)
    tags = _string_list(raw_tags) if isinstance(raw_tags, list) else _string_list((row["tags"] or "").split(","))
    return {
        "type": "screenshot",
        "id": row["id"],
        "title": row["title"] or "",
        "source": row["app_name"] or "",
        "captured_at": row["captured_at"],
        "category": row["category"] or "",
        "tags": tags,
        "ai_archived": bool(row["ai_archived"]),
    }


def _clip_summary(row: dict[str, Any]) -> dict[str, Any]:
    sensitive = bool(row.get("sensitive"))
    return {
        "type": "clip",
        "id": row["id"],
        "title": "Sensitive clipboard item" if sensitive else "Clipboard text",
        "source": row.get("app_name") or "",
        "created_at": row.get("created_at"),
        "char_len": int(row.get("char_len") or 0),
        "sensitive": sensitive,
    }


def search(client: dict[str, Any], query: str, limit: int = 25) -> dict[str, Any]:
    require_scope(client, "context.search")
    needle = (query or "").strip()
    if not needle:
        raise ValueError("Search query is required")
    size = max(1, min(int(limit), MAX_SEARCH_RESULTS))
    screenshots = [_screenshot_summary(row) for row in db.search(needle, limit=size)]
    clips: list[dict[str, Any]] = []
    for row in clipboard_store.list_clips(needle, limit=size):
        if row.get("sensitive") and not has_scope(client, "context.sensitive.read"):
            continue
        clips.append(_clip_summary(row))
    audit(client, "context.search")
    return {"query": needle, "items": (screenshots + clips)[:size]}


def get_item(client: dict[str, Any], item_type: str, item_id: int) -> dict[str, Any]:
    require_scope(client, "context.detail.read")
    target_id = int(item_id)
    if item_type == "screenshot":
        row = db.get(target_id)
        if not row or row["state"] != "saved":  # 用户删掉的（回收站里的）对 AI 不可见
            raise LookupError("Screenshot not found")
        result = _screenshot_summary(row)
        result.update(
            {
                "ocr_text": row["ocr_text"] or "",
                "collections": _string_list(_load_json(row["collections"], [])),
                "state": row["state"],
            }
        )
        if has_scope(client, "context.image.read"):
            result["image_path"] = row["path"] or ""
        audit(client, "context.detail.read", item_type, target_id)
        return result
    if item_type == "clip":
        row = clipboard_store.get_clip(target_id)
        if not row:
            raise LookupError("Clipboard item not found")
        if row.get("sensitive"):
            require_scope(client, "context.sensitive.read")
        result = _clip_summary(row)
        result["content"] = row.get("content") or ""
        audit(client, "context.detail.read", item_type, target_id)
        return result
    raise ValueError("Unsupported item type")


def _screenshot_state(row: Any) -> dict[str, Any]:
    return {
        "tags": _screenshot_summary(row)["tags"],
        "category": row["category"] or "",
        "collections": _string_list(_load_json(row["collections"], [])),
        "ai_archived": bool(row["ai_archived"]),
    }


def _validate_automatic_event(event_cursor: int | None, target_type: str, target_id: int) -> None:
    if not event_cursor:
        raise ValueError("Automatic management requires an input event cursor")
    c = db.conn()
    event = c.execute(
        "SELECT item_type,item_id FROM input_journal WHERE id=?", (int(event_cursor),)
    ).fetchone()
    c.close()
    if not event or event["item_type"] != target_type or event["item_id"] != target_id:
        raise ValueError("Event cursor does not match the target")


def apply_management(
    client: dict[str, Any],
    *,
    target_type: str,
    target_id: int,
    action: str,
    values: dict[str, Any] | None = None,
    event_cursor: int | None = None,
    reason: str = "",
    automatic: bool = False,
) -> dict[str, Any]:
    require_scope(client, "context.manage.apply")
    if automatic:
        require_scope(client, "context.manage.auto")
    if target_type != "screenshot":
        raise ValueError("V1 management supports screenshots only")
    if action not in {"add_tags", "set_category", "add_collection", "set_archive_state"}:
        raise ValueError("Action is not allowlisted")
    target_id = int(target_id)
    if automatic:
        _validate_automatic_event(event_cursor, target_type, target_id)
    row = db.get(target_id)
    if not row:
        raise LookupError("Screenshot not found")
    before = _screenshot_state(row)
    after = dict(before)
    data = values or {}
    if action == "add_tags":
        after["tags"] = _merge_unique(before["tags"], _string_list(data.get("tags")))
    elif action == "set_category":
        category = str(data.get("category") or "").strip()[:80]
        if not category:
            raise ValueError("Category is required")
        after["category"] = category
    elif action == "add_collection":
        after["collections"] = _merge_unique(before["collections"], _string_list(data.get("collections")))
    else:
        after["ai_archived"] = bool(data.get("archived"))
    if after == before:
        raise ValueError("Management operation would make no change")
    now = db.now_iso()
    c = db.conn()
    c.execute(
        "UPDATE screenshots SET tags=?,category=?,collections=?,ai_archived=? WHERE id=?",
        (
            _json(after["tags"]),
            after["category"],
            _json(after["collections"]),
            int(after["ai_archived"]),
            target_id,
        ),
    )
    cur = c.execute(
        "INSERT INTO ai_operations(client_id,event_id,target_type,target_id,action,reason,"
        "before_json,after_json,automatic,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            client["id"],
            event_cursor,
            target_type,
            target_id,
            action,
            (reason or "")[:500],
            _json(before),
            _json(after),
            int(automatic),
            now,
        ),
    )
    c.commit()
    operation_id = cur.lastrowid
    c.close()
    audit(client, "context.manage.apply", target_type, target_id)
    return {
        "operation_id": operation_id,
        "target": {"type": target_type, "id": target_id},
        "action": action,
        "before": before,
        "after": after,
        "automatic": bool(automatic),
        "created_at": now,
    }


def undo_management(client: dict[str, Any], operation_id: int) -> dict[str, Any]:
    require_scope(client, "context.manage.apply")
    init()
    c = db.conn()
    op = c.execute("SELECT * FROM ai_operations WHERE id=?", (int(operation_id),)).fetchone()
    if not op:
        c.close()
        raise LookupError("Operation not found")
    if op["client_id"] != client["id"]:
        c.close()
        raise PermissionError("Only the originating client can undo this operation")
    if op["status"] != "applied":
        c.close()
        raise ValueError("Operation is no longer undoable")
    if op["target_type"] != "screenshot":
        c.close()
        raise ValueError("Unsupported operation target")
    row = c.execute(
        "SELECT tags,category,collections,ai_archived FROM screenshots WHERE id=?",
        (op["target_id"],),
    ).fetchone()
    if not row:
        c.close()
        raise LookupError("Screenshot not found")
    before = _load_json(op["before_json"], {})
    after = _load_json(op["after_json"], {})
    current = {
        "tags": _string_list(_load_json(row["tags"], [])),
        "category": row["category"] or "",
        "collections": _string_list(_load_json(row["collections"], [])),
        "ai_archived": bool(row["ai_archived"]),
    }
    if current != after:
        c.close()
        raise RuntimeError("Undo conflict: target changed after this operation")
    c.execute(
        "UPDATE screenshots SET tags=?,category=?,collections=?,ai_archived=? WHERE id=?",
        (
            _json(_string_list(before.get("tags", []))),
            str(before.get("category", "")),
            _json(_string_list(before.get("collections", []))),
            int(bool(before.get("ai_archived"))),
            op["target_id"],
        ),
    )
    c.execute("UPDATE ai_operations SET status='undone',undone_at=? WHERE id=?", (db.now_iso(), op["id"]))
    c.commit()
    c.close()
    audit(client, "context.manage.undo", op["target_type"], op["target_id"])
    return {"operation_id": op["id"], "undone": True, "restored": before}


def manifest(client: dict[str, Any]) -> dict[str, Any]:
    audit(client, "context.manifest")
    return {
        "api_version": "v1",
        "client": {"id": client["id"], "name": client["name"]},
        "scopes": sorted(client["scopes"]),
        "limits": {"inbox_page": MAX_INBOX_PAGE, "search_results": MAX_SEARCH_RESULTS},
        "tools": [
            "shotbox_today_inbox",
            "shotbox_changes_since",
            "shotbox_search",
            "shotbox_get_item",
            "shotbox_apply_management",
            "shotbox_undo_management",
        ],
    }
