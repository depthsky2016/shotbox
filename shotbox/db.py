"""SQLite 存储 + 检索。

v0.1 用 LIKE 子串检索（对中文正确、零分词坑、原型规模足够快）；
FTS5 / NLEmbedding 向量语义是后续增强档。
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS screenshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  content_hash TEXT,
  captured_at TEXT,
  ingested_at TEXT,
  path TEXT UNIQUE,
  thumb_path TEXT,
  fmt TEXT,
  width INTEGER,
  height INTEGER,
  ocr_text TEXT,
  ocr_conf REAL,
  app_bundle TEXT,
  app_name TEXT,
  window_title TEXT,
  url TEXT,
  title TEXT,
  tags TEXT,
  category TEXT,
  engine TEXT,
  value_grade TEXT,
  junk_signals TEXT,
  junk_score INTEGER,
  state TEXT DEFAULT 'saved',
  capture_route TEXT DEFAULT 'file',
  collections TEXT DEFAULT '[]',
  context_source TEXT,
  url_host TEXT
);
CREATE INDEX IF NOT EXISTS idx_state ON screenshots(state);
CREATE INDEX IF NOT EXISTS idx_grade ON screenshots(value_grade);
CREATE INDEX IF NOT EXISTS idx_state_captured ON screenshots(state, captured_at DESC);

CREATE TABLE IF NOT EXISTS entities(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shot_id INTEGER NOT NULL,
  etype TEXT NOT NULL,
  value TEXT NOT NULL,
  raw  TEXT,
  conf REAL DEFAULT 0.6,
  span_start INTEGER, span_end INTEGER,
  meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_ent_shot ON entities(shot_id);
CREATE INDEX IF NOT EXISTS idx_ent_type ON entities(etype);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ent_dedup ON entities(shot_id, etype, value);

CREATE TABLE IF NOT EXISTS embeddings(
  screenshot_id INTEGER PRIMARY KEY,
  model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL, norm REAL NOT NULL, embedded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS embedding_meta(k TEXT PRIMARY KEY, v BLOB);
-- 用户彻底删除过的「用户目录原图」：只删库内记录、不动原文件，所以要记下来，免得扫描时又收录回来。
-- mtime 一起记：同一路径后来出现了新文件（mtime 不同）照常收录。
CREATE TABLE IF NOT EXISTS deleted_paths(path TEXT PRIMARY KEY, mtime REAL, deleted_at TEXT);
"""

# 存量库幂等迁移：CREATE IF NOT EXISTS 不会给老表补列，必须 PRAGMA 检测后 ALTER。
_MIGRATE_COLS = {
    "window_title": "TEXT",
    "url": "TEXT",
    "collections": "TEXT DEFAULT '[]'",
    "context_source": "TEXT",
    "url_host": "TEXT",
    "pinned": "INTEGER DEFAULT 0",   # 钉住=保留，永不进 trash/自动清
    "recycled_at": "TEXT",            # 进回收站时间，purge 用
    "dominant_color": "TEXT",         # 主色桶（red/orange/.../blue/purple/white/gray/black），颜色筛选用
}


def conn():
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


@contextmanager
def _connect():
    """模块内部统一连接管理：无论正常返回还是异常，连接必被关闭。

    与公开的 conn() 同一套建连逻辑，但外部调用方（pipeline.py 等）仍需自行
    try/finally 管理 conn() 返回值——这里只收敛 db.py 自身的 ~20 处裸
    `c = conn(); ...; c.close()` 写法，异常路径不再泄漏连接 / WAL 锁。
    写路径的 commit 仍需显式调用；未提交就抛异常时，连接照常被关闭，
    未提交事务由 sqlite3 在关闭时隐式回滚，行为与原来一致。
    """
    c = conn()
    try:
        yield c
    finally:
        c.close()


def init():
    with _connect() as c:
        c.executescript(SCHEMA)
        # —— 存量库幂等迁移：缺列则补（老表不会被 CREATE IF NOT EXISTS 补列）——
        have = {r["name"] for r in c.execute("PRAGMA table_info(screenshots)").fetchall()}
        for col, decl in _MIGRATE_COLS.items():
            if col not in have:
                c.execute(f"ALTER TABLE screenshots ADD COLUMN {col} {decl}")
        c.execute("PRAGMA user_version = 2")
        c.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def exists_path(c, path) -> bool:
    """已在库，或用户彻底删除过的同一份文件（路径 + mtime 都对得上）→ 不再收录。"""
    if c.execute("SELECT 1 FROM screenshots WHERE path=?", (path,)).fetchone() is not None:
        return True
    r = c.execute("SELECT mtime FROM deleted_paths WHERE path=?", (path,)).fetchone()
    if r is None:
        return False
    try:
        import os
        return r[0] is None or abs(os.path.getmtime(path) - r[0]) < 1e-3
    except OSError:
        return True


def recent_hashes(c, limit: int = 80):
    return c.execute(
        "SELECT id, content_hash FROM screenshots ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def insert(rec: dict) -> int:
    with _connect() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO screenshots
            (content_hash,captured_at,ingested_at,path,thumb_path,fmt,width,height,ocr_text,ocr_conf,
             app_bundle,app_name,window_title,url,title,tags,category,engine,value_grade,junk_signals,
             junk_score,state,capture_route,collections,context_source,url_host,dominant_color)
            VALUES
            (:content_hash,:captured_at,:ingested_at,:path,:thumb_path,:fmt,:width,:height,:ocr_text,:ocr_conf,
             :app_bundle,:app_name,:window_title,:url,:title,:tags,:category,:engine,:value_grade,:junk_signals,
             :junk_score,:state,:capture_route,:collections,:context_source,:url_host,:dominant_color)""",
            rec,
        )
        c.commit()
        # INSERT OR IGNORE 被忽略（path UNIQUE 冲突）时 lastrowid 仍是上次的旧值，
        # 必须靠 rowcount 判断；返回 0 让 pipeline 跳过 insert_entities，避免实体挂错截图。
        rid = cur.lastrowid if cur.rowcount else 0
        return rid


def insert_entities(shot_id: int, ents) -> int:
    """批量写实体。配 idx_ent_dedup 唯一索引做 INSERT OR IGNORE 去重。"""
    if not ents:
        return 0
    import json as _json
    rows = []
    for e in ents:
        meta = e.get("meta")
        rows.append((
            shot_id, e["etype"], e["value"], e.get("raw"),
            e.get("conf", 0.6), e.get("span_start"), e.get("span_end"),
            _json.dumps(meta, ensure_ascii=False) if meta is not None else None,
        ))
    with _connect() as c:
        c.executemany(
            "INSERT OR IGNORE INTO entities"
            "(shot_id,etype,value,raw,conf,span_start,span_end,meta) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        c.commit()
        return len(rows)


def entities_for(shot_id: int):
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM entities WHERE shot_id=? ORDER BY span_start IS NULL, span_start, id",
            (shot_id,),
        ).fetchall()
        return rows


def entity_type_counts():
    """各实体类型计数（仅 state='saved' 的截图）。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT e.etype, COUNT(DISTINCT e.shot_id) n FROM entities e "
            "JOIN screenshots s ON s.id=e.shot_id WHERE s.state='saved' "
            "GROUP BY e.etype ORDER BY n DESC"
        ).fetchall()
        return [(r["etype"], r["n"]) for r in rows]


def entity(eid: int):
    """按主键取单条实体（copy-entity 用：服务端读全量 value，不经浏览器）。"""
    with _connect() as c:
        r = c.execute("SELECT * FROM entities WHERE id=?", (eid,)).fetchone()
        return r


def collection_counts(slugs):
    """各合集 slug 命中数。otp/id_doc 放宽到含 low（验证码/证件多被降权，否则恒为 0）；
    其余仅计 normal。返回 [(slug, n)]，n>0 才列入。"""
    relaxed = {"otp", "id_doc"}
    with _connect() as c:
        out = []
        for slug in slugs:
            # 放宽档含 low（与 include_low 列表口径一致），但都排除 trash —— 否则徽标数 > 点进去能看到的数。
            grade = " AND value_grade IN ('normal','low')" if slug in relaxed else " AND value_grade='normal'"
            n = c.execute(
                f"SELECT COUNT(*) FROM screenshots WHERE state='saved'{grade} "
                "AND collections LIKE ?",
                (f'%"{slug}"%',),
            ).fetchone()[0]
            if n:
                out.append((slug, n))
        return out


def _search_where(q="", include_low=False, category="", app="", date_range="",
                   etype="", collection="", color=""):
    """search() / search_count() 共用的 WHERE 构造，两处口径必须一致（否则计数和实际列表对不上）。"""
    where = ["state='saved'"]
    params = []
    if not include_low:
        where.append("value_grade='normal'")
    else:
        where.append("value_grade IN ('normal','low')")  # 放宽含 low；trash 只在「待清理」视图
    if category:
        where.append("category=?")
        params.append(category)
    if app:
        where.append("app_name=?")
        params.append(app)
    if color:
        where.append("dominant_color=?")
        params.append(color)
    if etype:
        where.append("id IN (SELECT shot_id FROM entities WHERE etype=?)")
        params.append(etype)
    if collection:
        where.append("collections LIKE ?")
        params.append(f'%"{collection}"%')
    if date_range == "today":
        where.append("date(captured_at) = date('now','localtime')")
    elif date_range == "week":
        where.append("date(captured_at) >= date('now','localtime','-7 days')")
    if q.strip():
        like = f"%{q.strip()}%"
        where.append(
            "(title LIKE ? OR ocr_text LIKE ? OR tags LIKE ? OR app_name LIKE ? OR category LIKE ?)"
        )
        params += [like, like, like, like, like]
    return where, params


def search(q="", include_low=False, category="", app="", date_range="", sort="new", limit=500,
           etype="", collection="", color="", q_vec=None, offset=0):
    # q_vec 为里程碑二语义检索预留参数位，本里程碑恒为 None、走现状不接。
    with _connect() as c:
        where, params = _search_where(q, include_low, category, app, date_range, etype, collection, color)
        order = "id ASC" if sort == "old" else "id DESC"
        sql = f"SELECT * FROM screenshots WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?"
        params = params + [limit, offset]
        rows = c.execute(sql, params).fetchall()
        return rows


def search_count(q="", include_low=False, category="", app="", date_range="",
                  etype="", collection="", color=""):
    """与 search() 同 WHERE 条件的真实总数（不受 limit/offset 影响），供分页算 has_more 用。"""
    with _connect() as c:
        where, params = _search_where(q, include_low, category, app, date_range, etype, collection, color)
        sql = f"SELECT COUNT(*) FROM screenshots WHERE {' AND '.join(where)}"
        return c.execute(sql, params).fetchone()[0]


def get(rid: int):
    with _connect() as c:
        r = c.execute("SELECT * FROM screenshots WHERE id=?", (rid,)).fetchone()
        return r


def path_is_known(path: str) -> bool:
    """path 是否为库中某条记录的原图或缩略图路径（/annotate?path= 归属校验用）。"""
    with _connect() as c:
        row = c.execute(
            "SELECT 1 FROM screenshots WHERE path=? OR thumb_path=? LIMIT 1",
            (path, path),
        ).fetchone()
        return row is not None


def recent(limit: int = 6):
    """菜单栏「最近捕获」用：最近 N 张（不分降权，要反映真实刚截的）。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT id, title, app_name, captured_at, path, thumb_path, ocr_text "
            "FROM screenshots WHERE state='saved' ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return rows


def set_state(rid: int, state: str):
    with _connect() as c:
        c.execute("UPDATE screenshots SET state=? WHERE id=?", (state, rid))
        c.commit()


def _owned_data_file(path):
    """path 是 Shotbox 自己落在 config.DATA 下的文件（快门 shots/、剪贴板 clipboard/、标注…）→
    返回解析后的真实路径；否则 None。按 realpath 判：符号链接指出 DATA 的、DATA 外的用户文件一律 None。"""
    import os
    if not path:
        return None
    try:
        data = os.path.realpath(str(config.DATA))
        real = os.path.realpath(path)
        if real == data or os.path.commonpath([real, data]) != data:
            return None
        return real if os.path.isfile(real) else None
    except (OSError, ValueError):
        return None


def delete_ids(ids):
    """硬删除：移除库内记录 + 缩略图 + Shotbox 自己存在 DATA 下的原图（快门 / 剪贴板截图）。
    用户目录里的原图（被动监听收录的）绝不碰。"""
    import os
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with _connect() as c:
        rows = c.execute(f"SELECT path, thumb_path FROM screenshots WHERE id IN ({ph})",
                         ids).fetchall()
        # 用户目录里的原图不删，但记一笔，扫描时跳过（否则敏感截图删了又被收录回来）
        stamp = now_iso()
        for r in rows:
            p = r["path"]
            if p and not _owned_data_file(p):
                try:
                    mt = os.path.getmtime(p)
                except OSError:
                    mt = None
                c.execute("INSERT OR REPLACE INTO deleted_paths(path, mtime, deleted_at) VALUES (?,?,?)",
                          (p, mt, stamp))
        # 同事务先删子行（entities/embeddings），再删主行，避免悬挂引用
        c.execute(f"DELETE FROM entities WHERE shot_id IN ({ph})", ids)
        c.execute(f"DELETE FROM embeddings WHERE screenshot_id IN ({ph})", ids)
        c.execute(f"DELETE FROM screenshots WHERE id IN ({ph})", ids)
        c.commit()
        originals = []
        for r in rows:
            real = _owned_data_file(r["path"])
            # 别的在库记录还引用着同一个文件（原图 / 缩略图路径）就留着
            if real and not c.execute(
                    "SELECT 1 FROM screenshots WHERE path IN (?, ?) OR thumb_path IN (?, ?) LIMIT 1",
                    (r["path"], real, r["path"], real)).fetchone():
                originals.append(real)
    for r in rows:
        tp = r["thumb_path"]
        if tp and os.path.exists(tp):
            try:
                os.remove(tp)
            except OSError:
                pass
    for p in originals:
        try:
            os.remove(p)
        except OSError:
            pass
    return len(ids)


def set_state_ids(ids, state):
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with _connect() as c:
        c.execute(f"UPDATE screenshots SET state=? WHERE id IN ({ph})", [state] + list(ids))
        c.commit()
        return len(ids)


# ———————————— Trash 档 / 回收站 / 钉住（保存价值模型下半场）————————————
def _bulk(ids, sql_tail, extra=()):
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with _connect() as c:
        c.execute(f"UPDATE screenshots SET {sql_tail} WHERE id IN ({ph})", list(extra) + list(ids))
        c.commit()
        return len(ids)


def set_grade_ids(ids, grade):
    """批量设 value_grade（时间衰减作业用：过期项→'trash'）。"""
    return _bulk(ids, "value_grade=?", (grade,))


def pin_ids(ids):
    """钉住=保留：pinned=1 并从 trash/low 提回 normal（用户明确要留、永不自动清）。"""
    return _bulk(ids, "pinned=1, value_grade='normal'")


def unpin_ids(ids):
    return _bulk(ids, "pinned=0")


def recycle_ids(ids):
    """清理=进回收站：state='recycled' + recycled_at（N 天内可恢复）。"""
    return _bulk(ids, "state='recycled', recycled_at=?", (now_iso(),))


def restore_ids(ids):
    """从待清理/回收站恢复：state='saved' + value_grade='normal' + 清 recycled_at。"""
    return _bulk(ids, "state='saved', value_grade='normal', recycled_at=NULL")


def cleanup_candidates(limit: int = 500):
    """「待清理」：已降为 trash、仍在库（未回收）的项，按拍摄时间正序（最老在前）。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM screenshots WHERE state='saved' AND value_grade='trash' "
            "ORDER BY captured_at ASC LIMIT ?", (limit,)).fetchall()
        return rows


def recycle_list(limit: int = 500):
    """回收站：state='recycled' 的项，按回收时间倒序。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM screenshots WHERE state='recycled' ORDER BY recycled_at DESC LIMIT ?",
            (limit,)).fetchall()
        return rows


def cleanup_count():
    """侧栏「待清理」徽标计数。"""
    with _connect() as c:
        n = c.execute(
            "SELECT COUNT(*) FROM screenshots WHERE state='saved' AND value_grade='trash'").fetchone()[0]
        return n


def purge_recycled(days: int = 10):
    """硬删回收站里超过 N 天的项（启动时跑）。复用 delete_ids（连 entities+缩略图）。
    用 fromisoformat 解析真实时刻比较，不用 ISO 字符串字典序（跨时区/夏令时会提前误删）。"""
    from datetime import timedelta
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
    with _connect() as c:
        rows = c.execute(
            "SELECT id, recycled_at FROM screenshots WHERE state='recycled' AND recycled_at IS NOT NULL"
        ).fetchall()
    old = []
    for r in rows:
        try:
            t = datetime.fromisoformat(r["recycled_at"])
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
        except Exception:
            continue  # 解析不了的绝不删（宁可留着）
        if t < cutoff_dt:
            old.append(r["id"])
    return delete_ids(old)


def app_list():
    with _connect() as c:
        rows = c.execute(
            "SELECT app_name, COUNT(*) n FROM screenshots WHERE state='saved' AND value_grade='normal' "
            "AND app_name IS NOT NULL AND app_name!='' GROUP BY app_name ORDER BY n DESC LIMIT 12"
        ).fetchall()
        return [(r["app_name"], r["n"]) for r in rows]


def color_list():
    with _connect() as c:
        rows = c.execute(
            "SELECT dominant_color, COUNT(*) n FROM screenshots WHERE state='saved' AND value_grade='normal' "
            "AND dominant_color IS NOT NULL AND dominant_color!='' GROUP BY dominant_color ORDER BY n DESC"
        ).fetchall()
        return [(r["dominant_color"], r["n"]) for r in rows]


def backfill_colors(limit=500):
    """给还没主色的行补算（一次最多 limit 张）。返回补了几张。后台调用。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT id, thumb_path, path FROM screenshots WHERE dominant_color IS NULL AND state='saved' LIMIT ?",
            (limit,),
        ).fetchall()
        if not rows:
            return 0
        from .imageio import open_image, color_bucket
        n = 0
        for r in rows:
            col = "gray"
            try:
                im = open_image(r["thumb_path"] or r["path"])
                if im is not None:
                    col = color_bucket(im) or "gray"
            except Exception:
                pass
            c.execute("UPDATE screenshots SET dominant_color=? WHERE id=?", (col, r["id"]))
            n += 1
        c.commit()
        return n


def stats() -> dict:
    with _connect() as c:
        total = c.execute("SELECT COUNT(*) FROM screenshots WHERE state='saved'").fetchone()[0]
        low = c.execute(
            "SELECT COUNT(*) FROM screenshots WHERE state='saved' AND value_grade='low'"
        ).fetchone()[0]
        cats = c.execute(
            "SELECT category, COUNT(*) n FROM screenshots WHERE state='saved' AND value_grade='normal' "
            "GROUP BY category ORDER BY n DESC"
        ).fetchall()
        latest = c.execute("SELECT COALESCE(MAX(id), 0) FROM screenshots WHERE state='saved'").fetchone()[0]
        return {"total": total, "low": low, "latest_id": latest,
                "categories": [(r["category"], r["n"]) for r in cats]}
