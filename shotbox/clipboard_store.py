"""剪贴板历史 + 片段库（Quick-Paste 子系统）的存储层。

设计（见 docs/research/clipboard-management.md）：
- clips  = 转瞬即逝的剪贴板历史（漏斗）。按最近度排、内容哈希去重、可 prune。
- snippets = 永久精选片段（产品）。命名、分组、可置顶、可占位符、可绑 1..9 快速粘贴槽。
两张表和截图库同库（config.DB_PATH），但与 screenshots 表完全分离——原始洪流永不进截图库。
"""
import hashlib
import re
from datetime import datetime

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT DEFAULT 'text',        -- text | rtf | image | file
  content TEXT,                    -- 文本正文（image/file 为 NULL，用 path）
  preview TEXT,                    -- 展示用短预览
  path TEXT,                       -- image/file 类型的文件路径
  content_hash TEXT,               -- 去重
  char_len INTEGER DEFAULT 0,
  app_name TEXT,
  created_at TEXT,
  pinned INTEGER DEFAULT 0,
  sensitive INTEGER DEFAULT 0      -- 命中敏感检测但用户选择仍存时=1（UI 遮罩）
);
CREATE INDEX IF NOT EXISTS idx_clips_created ON clips(created_at);
CREATE INDEX IF NOT EXISTS idx_clips_hash ON clips(content_hash);

CREATE TABLE IF NOT EXISTS snippets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT,
  body TEXT,
  folder TEXT DEFAULT '',
  keyword TEXT DEFAULT '',
  pinned INTEGER DEFAULT 0,
  slot INTEGER DEFAULT 0,          -- 弃用（旧编号槽，保留列兼容旧库）
  hk_keycode INTEGER DEFAULT 0,    -- 片段独立全局快捷键：macOS 虚拟键码（0=无）
  hk_mask INTEGER DEFAULT 0,       -- Carbon 修饰键掩码（cmd=256 shift=512 opt=2048 ctrl=4096）
  hk_label TEXT DEFAULT '',        -- 展示用 label 如 ⌥⌘E
  created_at TEXT,
  updated_at TEXT,
  used_count INTEGER DEFAULT 0,
  last_used TEXT
);
CREATE INDEX IF NOT EXISTS idx_snip_pin ON snippets(pinned);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    # 迁移：旧库 snippets 补片段独立快捷键列（每片段绑一个全局组合键）
    for col, decl in (("hk_keycode", "INTEGER DEFAULT 0"),
                      ("hk_mask", "INTEGER DEFAULT 0"),
                      ("hk_label", "TEXT DEFAULT ''")):
        try:
            c.execute(f"ALTER TABLE snippets ADD COLUMN {col} {decl}")
        except Exception:
            pass
    c.commit()
    c.close()


def _hash(s: str) -> str:
    return hashlib.sha1((s or "").encode("utf-8", "ignore")).hexdigest()


def _preview(s: str, n: int = 140) -> str:
    s = (s or "").strip().replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s)
    return s[:n]


# ---------- clips（历史）----------

def add_clip(kind="text", content="", path=None, app_name=None, sensitive=False):
    """加一条剪贴板历史。文本按 content_hash 去重：已存在则把它顶到最新（更新 created_at）。"""
    content = content or ""
    h = _hash(content) if kind in ("text", "rtf") else _hash(path or "")
    c = db.conn()
    row = c.execute("SELECT id FROM clips WHERE content_hash=? LIMIT 1", (h,)).fetchone()
    now = db.now_iso()
    if row:
        c.execute("UPDATE clips SET created_at=? WHERE id=?", (now, row["id"]))
        c.commit(); c.close()
        return row["id"]
    cur = c.execute(
        """INSERT INTO clips(kind,content,preview,path,content_hash,char_len,app_name,created_at,pinned,sensitive)
           VALUES(?,?,?,?,?,?,?,?,0,?)""",
        (kind, content, _preview(content) if content else (path or ""), path, h,
         len(content), app_name, now, 1 if sensitive else 0),
    )
    c.commit()
    rid = cur.lastrowid
    c.close()
    return rid


def list_clips(q="", limit=200, pinned_only=False):
    c = db.conn()
    where, params = ["1=1"], []
    if q:
        where.append("(content LIKE ? OR preview LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if pinned_only:
        where.append("pinned=1")
    rows = c.execute(
        f"SELECT * FROM clips WHERE {' AND '.join(where)} ORDER BY pinned DESC, created_at DESC LIMIT ?",
        params + [limit],
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]


def get_clip(cid):
    c = db.conn()
    r = c.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone()
    c.close()
    return dict(r) if r else None


def delete_clip(cid):
    c = db.conn(); c.execute("DELETE FROM clips WHERE id=?", (cid,)); c.commit(); c.close()


def pin_clip(cid, on=True):
    c = db.conn(); c.execute("UPDATE clips SET pinned=? WHERE id=?", (1 if on else 0, cid)); c.commit(); c.close()


def prune_clips(keep=500):
    """只保留最近 keep 条未置顶的历史，其余删掉（漏斗不该无限膨胀）。"""
    c = db.conn()
    c.execute(
        """DELETE FROM clips WHERE pinned=0 AND id NOT IN
           (SELECT id FROM clips WHERE pinned=0 ORDER BY created_at DESC LIMIT ?)""",
        (keep,),
    )
    c.commit(); c.close()


def clear_clips(include_pinned=False):
    c = db.conn()
    c.execute("DELETE FROM clips" + ("" if include_pinned else " WHERE pinned=0"))
    c.commit(); c.close()


# ---------- snippets（片段）----------

def add_snippet(title="", body="", folder="", keyword=""):
    now = db.now_iso()
    c = db.conn()
    cur = c.execute(
        """INSERT INTO snippets(title,body,folder,keyword,pinned,slot,created_at,updated_at,used_count)
           VALUES(?,?,?,?,0,0,?,?,0)""",
        (title or _preview(body, 40), body, folder, keyword, now, now),
    )
    c.commit(); rid = cur.lastrowid; c.close()
    return rid


def list_snippets(q="", folder=""):
    c = db.conn()
    where, params = ["1=1"], []
    if q:
        where.append("(title LIKE ? OR body LIKE ? OR keyword LIKE ?)")
        params += [f"%{q}%", f"%{q}%", f"%{q}%"]
    if folder:
        where.append("folder=?"); params.append(folder)
    rows = c.execute(
        f"SELECT * FROM snippets WHERE {' AND '.join(where)} "
        f"ORDER BY pinned DESC, used_count DESC, updated_at DESC",
        params,
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]


def get_snippet(sid):
    c = db.conn()
    r = c.execute("SELECT * FROM snippets WHERE id=?", (sid,)).fetchone()
    c.close()
    return dict(r) if r else None


def update_snippet(sid, **fields):
    allowed = {"title", "body", "folder", "keyword", "pinned", "slot"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    sets["updated_at"] = db.now_iso()
    cols = ", ".join(f"{k}=?" for k in sets)
    c = db.conn()
    c.execute(f"UPDATE snippets SET {cols} WHERE id=?", list(sets.values()) + [sid])
    c.commit(); c.close()


def delete_snippet(sid):
    c = db.conn(); c.execute("DELETE FROM snippets WHERE id=?", (sid,)); c.commit(); c.close()


def touch_snippet(sid):
    c = db.conn()
    c.execute("UPDATE snippets SET used_count=used_count+1, last_used=? WHERE id=?", (db.now_iso(), sid))
    c.commit(); c.close()


def folders():
    c = db.conn()
    rows = c.execute("SELECT folder, COUNT(*) n FROM snippets WHERE folder!='' GROUP BY folder ORDER BY folder").fetchall()
    c.close()
    return [{"name": r["folder"], "n": r["n"]} for r in rows]


def promote_clip_to_snippet(cid, title="", folder=""):
    """把一条剪贴板历史晋升为永久片段（漏斗→产品的桥）。"""
    clip = get_clip(cid)
    if not clip or clip["kind"] not in ("text", "rtf"):
        return None
    body = clip.get("content") or ""
    return add_snippet(title=title or _preview(body, 40), body=body, folder=folder)


# ---------- 片段独立全局快捷键 + 占位符 ----------

def set_snippet_hotkey(sid, keycode, mask, label):
    """给片段绑一个独立全局快捷键并保证唯一：同组合键的其他片段先清空（一个键只绑一个片段）。
    绑了键即置顶（pinned=1，常用）；keycode/mask 任一为 0 表示清除该片段的快捷键。"""
    kc = int(keycode or 0); mk = int(mask or 0)
    now = db.now_iso()
    c = db.conn()
    if kc > 0 and mk > 0:
        c.execute("UPDATE snippets SET hk_keycode=0,hk_mask=0,hk_label='' WHERE hk_keycode=? AND hk_mask=? AND id!=?", (kc, mk, sid))
        c.execute("UPDATE snippets SET hk_keycode=?,hk_mask=?,hk_label=?,pinned=1,updated_at=? WHERE id=?", (kc, mk, label or "", now, sid))
    else:
        c.execute("UPDATE snippets SET hk_keycode=0,hk_mask=0,hk_label='',updated_at=? WHERE id=?", (now, sid))
    c.commit(); c.close()


def snippets_with_hotkey():
    """所有绑了独立快捷键的片段（供 app 组装 helper 注册表用）。"""
    c = db.conn()
    rows = c.execute("SELECT id,title,body,hk_keycode,hk_mask,hk_label FROM snippets WHERE hk_keycode>0 AND hk_mask>0").fetchall()
    c.close()
    return [dict(r) for r in rows]


def expand_placeholders(body: str, clipboard_text: str = "") -> str:
    """展开片段里的占位符。{cursor} 保留原样（由粘贴层决定光标落点，MVP 先不移动光标）。"""
    if not body or "{" not in body:
        return body
    now = datetime.now()
    reps = {
        "{date}": now.strftime("%Y-%m-%d"),
        "{time}": now.strftime("%H:%M"),
        "{datetime}": now.strftime("%Y-%m-%d %H:%M"),
        "{clipboard}": clipboard_text or "",
    }
    out = body
    for k, v in reps.items():
        out = out.replace(k, v)
    return out
