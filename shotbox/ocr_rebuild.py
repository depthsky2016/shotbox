"""OCR 补识别（启动后自动）+ 全量重识别（设置页手动）—— 0.9.4。

背景：0.9.2 OCR 模型缺失致 09-06～09-08 截图 OCR 全空；存量库里还有更早就没识别出字的图。
08-14 定的「存量 OCR 重建」护栏，这里逐条落地：
  ① 先备份：全量重识别开始前用 sqlite backup API 备份整库到 DATA/backups/，保留最近 3 份，
     备份失败不开始。（自动补识别只处理 OCR 为空的记录、只填空，不备份。）
  ② 断点续跑：逐条提交 + ocr_rebuild_items 进度表，重启后从断点继续；自动补识别对识别后
     仍无字的图记 ocr_attempts（引擎代际），以后启动不再重跑，引擎升代后可再试。
  ③ 暂停 / 继续 / 取消，设置页显示进度（完成 / 总数 / 失败 / 原图缺失跳过）。
  ④ 只处理原图仍在的记录（只读原图，绝不写 / 移动 / 删除原图）。
  ⑤ 写入白名单（两种模式共用，唯一落库点 _apply_result）：
       ocr_text / ocr_conf —— 新结果为空而旧结果非空时保留旧结果（不降级）；
       entities —— 完全由 OCR 派生，按入库同一套 entities.extract 重建该截图的实体；
       title —— 仅在为空、或仍是入库时的机器占位「<来源> · 无文字图像」时补；
       collections —— 只增不减：按入库同一套 classify_collections，只并入「因这次文字变化
         才新出现」的合集（新文字判出、旧文字判不出），追加在原有顺序之后；排除 otp（decay
         会把过期验证码移出合集，重识别不得加回）；与文字无关的信号（聊天来源 / 设计宽高比）
         不会被重新加回——用户或 AI 移除过的合集保持移除；
     分类 / 标签 / 价值分级 / junk_* / 置顶 / state / 回收相关 / AI 归档一律不动。
推理与入库管线串行：只走 ocr.ocr_image_background（同一把推理闸，入库优先），每条之间让出 CPU。
不发遥测（新 flow 值要改服务端契约，本版不做），只写日志。

重启语义：全量重识别在「进行中」时进程退出 → 下次启动约 60s 后自动继续；「已暂停」保持暂停。
崩溃防护：每条识别前先落「处理中」标记，同一条在处理中被打断两次即记失败跳过，
不会因为某张图让 App 每次启动都崩在同一处。
"""
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime

from . import config, db, entities, enrich, ocr

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ocr_attempts(
  shot_id INTEGER PRIMARY KEY,
  engine_gen INTEGER NOT NULL,
  result TEXT NOT NULL,
  tries INTEGER NOT NULL DEFAULT 1,
  attempted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ocr_rebuild_run(
  id INTEGER PRIMARY KEY CHECK (id = 1),
  status TEXT NOT NULL,
  total INTEGER NOT NULL DEFAULT 0,
  started_at TEXT,
  finished_at TEXT,
  backup_path TEXT
);
CREATE TABLE IF NOT EXISTS ocr_rebuild_items(
  shot_id INTEGER PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT
);
"""

STARTUP_DELAY = 60   # 启动后多久开始补识别（让启动、预热、首批入库先走完）
YIELD_SEC = 0.2      # 每条之间让出 CPU
LOG_EVERY = 50
KEEP_BACKUPS = 3
MAX_ATTEMPTS = 2     # 单条最多尝试次数（含「末尾对失败项重试一次」与崩溃中断）
BACKUP_PREFIX = "shotbox-pre-ocr-rebuild-"

_BLANK_SQL = "(s.ocr_text IS NULL OR trim(s.ocr_text, ' ' || char(9) || char(10) || char(13)) = '')"

_schema_ready = set()
_state_lock = threading.Lock()    # start / pause / resume / cancel 状态机
_runner_lock = threading.Lock()   # 同一时刻只跑一个后台识别循环（自动补识别 / 全量重识别）
# 全量重识别循环的「名额」（受 _state_lock 保护）：非 None = 已有一个循环在跑或在排队拿
# _runner_lock。循环决定退出与交还名额在同一把锁里原子完成——否则「循环刚读到已暂停、
# 还没退出」的瞬间用户点继续，会因为看到线程还活着而不再起新循环，进度永远卡在进行中。
_worker_token = None


def _log(msg):
    print("[shotbox] ocr-rebuild: " + msg, flush=True)


def _conn():
    c = db.conn()
    key = str(config.DB_PATH)
    if key not in _schema_ready:
        c.executescript(_SCHEMA)
        _schema_ready.add(key)
    return c


# ———————————— 唯一落库点：写入白名单 ————————————
def _apply_result(c, shot_id, text, conf):
    """按写入白名单落一条识别结果（单事务）。
    返回 updated（写了新文字）/ unchanged（与旧文字一致）/ kept（新结果为空，保留旧文字）/
    empty（新旧都没字）/ skipped（记录已不在或不再是 saved）。"""
    text = text or ""
    ents = None  # None = 不动实体
    if text.strip():
        try:
            ents = entities.extract(text)
        except Exception as e:  # 与入库同口径：抽取失败只记日志；这里更保守——不删旧实体
            _log("#%s 实体抽取失败，保留旧实体：%s" % (shot_id, e))
            ents = None
    c.execute("BEGIN IMMEDIATE")
    try:
        row = c.execute(
            "SELECT ocr_text, app_name, state, category, value_grade, collections, width, height, "
            "app_bundle FROM screenshots WHERE id=?", (shot_id,)
        ).fetchone()
        if row is None or row["state"] != "saved":
            c.rollback()
            return "skipped"
        old = row["ocr_text"] or ""
        if not text.strip():
            c.rollback()
            return "kept" if old.strip() else "empty"   # 不降级：空结果绝不覆盖已有文字
        if text == old:
            c.rollback()
            return "unchanged"
        c.execute("UPDATE screenshots SET ocr_text=?, ocr_conf=? WHERE id=?", (text, conf, shot_id))
        new_title = enrich._first_line(text)[:42]
        if new_title:
            # 占位标题与入库时 enrich 生成的完全同源（同一函数算出来），只认这一个值 + 空标题。
            placeholder = enrich.enrich("", None, row["app_name"], 0, 0)["title"]
            c.execute(
                "UPDATE screenshots SET title=? WHERE id=? "
                "AND (title IS NULL OR trim(title)='' OR title=?)",
                (new_title, shot_id, placeholder),
            )
        if ents is not None:
            c.execute("DELETE FROM entities WHERE shot_id=?", (shot_id,))
            c.executemany(
                "INSERT OR IGNORE INTO entities"
                "(shot_id,etype,value,raw,conf,span_start,span_end,meta) VALUES (?,?,?,?,?,?,?,?)",
                [(shot_id, e["etype"], e["value"], e.get("raw"), e.get("conf", 0.6),
                  e.get("span_start"), e.get("span_end"),
                  json.dumps(e["meta"], ensure_ascii=False) if e.get("meta") is not None else None)
                 for e in ents],
            )
        added = _new_collections(shot_id, row, old, text, ents)
        if added is not None:
            c.execute("UPDATE screenshots SET collections=? WHERE id=?",
                      (json.dumps(added, ensure_ascii=False), shot_id))
        c.commit()
        return "updated"
    except Exception:
        c.rollback()
        raise


def _new_collections(shot_id, row, old_text, new_text, new_ents):
    """合集只增不减：返回并入后的完整列表；没有要新增的（或原值解析不了）返回 None = 不写。

    只加「新文字判得出、旧文字判不出」的 slug：与文字无关的信号（聊天来源、设计宽高比）
    新旧两次都判得出，天然被排除——用户或 AI 移除过的合集不会被重识别悄悄加回。
    otp 永不由重识别加入（decay 会把过期验证码移出合集）。"""
    try:
        cur = json.loads(row["collections"] or "[]")
        if not isinstance(cur, list):
            raise ValueError("collections 不是列表")
    except Exception as e:
        _log("#%s 现有合集解析不了，不动合集：%s" % (shot_id, e))
        return None
    try:
        common = (row["category"], row["width"], row["height"], row["app_bundle"], row["value_grade"])

        def classify(text, ents):
            cat, w, h, bundle, grade = common
            return enrich.classify_collections(text, cat, ents or [], w, h, bundle, grade)
        before = set(classify(old_text, entities.extract(old_text) if (old_text or "").strip() else []))
        after = classify(new_text, new_ents)
    except Exception as e:
        _log("#%s 合集重算失败，不动合集：%s" % (shot_id, e))
        return None
    added = [s for s in after if s != "otp" and s not in before and s not in cur]
    return cur + added if added else None


def _mark_attempt(c, shot_id, gen, result):
    """记一次尝试（result: inflight / text / empty / error）。tries = 当前代际下已开始的次数。"""
    c.execute(
        "INSERT INTO ocr_attempts(shot_id, engine_gen, result, tries, attempted_at) "
        "VALUES (?,?,?,1,?) ON CONFLICT(shot_id) DO UPDATE SET "
        "tries = CASE WHEN ocr_attempts.engine_gen < excluded.engine_gen THEN 1 "
        "             WHEN excluded.result = 'inflight' THEN ocr_attempts.tries + 1 "
        "             ELSE ocr_attempts.tries END, "
        "engine_gen = excluded.engine_gen, result = excluded.result, "
        "attempted_at = excluded.attempted_at",
        (shot_id, gen, result, db.now_iso()),
    )
    c.commit()


# ———————————— 自动补识别 ————————————
def autofill_candidates(c, gen):
    """state='saved' + OCR 为空 + （没试过 / 引擎升代 / 上次被打断或出错且未满次数）。按新到旧。"""
    return c.execute(
        "SELECT s.id, s.path FROM screenshots s LEFT JOIN ocr_attempts a ON a.shot_id = s.id "
        "WHERE s.state='saved' AND " + _BLANK_SQL + " AND (a.shot_id IS NULL OR a.engine_gen < ? "
        "OR (a.result IN ('inflight','error') AND a.tries < ?)) ORDER BY s.id DESC",
        (gen, MAX_ATTEMPTS),
    ).fetchall()


def run_autofill():
    """补识别「OCR 为空且原图还在」的记录，只填空。返回汇总 dict。"""
    with _runner_lock:
        gen = ocr.engine_generation()
        if gen is None:
            _log("补识别跳过：OCR 引擎不可用")
            return {"skipped": "engine_unavailable"}
        with closing(_conn()) as c:
            rows = autofill_candidates(c, gen)
            todo = [r for r in rows if r["path"] and os.path.isfile(r["path"])]
            summary = {"candidates": len(rows), "missing": len(rows) - len(todo),
                       "filled": 0, "still_empty": 0, "failed": 0, "skipped": 0}
            if not rows:
                return summary
            _log("补识别开始：OCR 为空 %d 张（原图缺失跳过 %d，引擎 v%d）"
                 % (len(rows), summary["missing"], gen))
            t0 = time.monotonic()
            for i, r in enumerate(todo, 1):
                sid = r["id"]
                _mark_attempt(c, sid, gen, "inflight")
                try:
                    text, conf = ocr.ocr_image_background(r["path"])
                    outcome = _apply_result(c, sid, text, conf)
                except Exception as e:
                    summary["failed"] += 1
                    _mark_attempt(c, sid, gen, "error")
                    _log("补识别 #%d 失败：%s" % (sid, e))
                else:
                    _mark_attempt(c, sid, gen, "text" if outcome == "updated" else "empty")
                    if outcome == "updated":
                        summary["filled"] += 1
                    elif outcome == "skipped":
                        summary["skipped"] += 1
                    else:
                        summary["still_empty"] += 1
                if i % LOG_EVERY == 0:
                    _log("补识别进度 %d/%d" % (i, len(todo)))
                if YIELD_SEC:
                    time.sleep(YIELD_SEC)
            _log("补识别结束：补上 %(filled)d 张，仍无字 %(still_empty)d 张，失败 %(failed)d 张，"
                 "原图缺失 %(missing)d 张" % summary + "，耗时 %.1fs" % (time.monotonic() - t0))
            return summary


# ———————————— 全量重识别：备份 ————————————
def _backup_dir():
    return config.DATA / "backups"


def backup_db():
    """sqlite backup API 备份整库 → DATA/backups/shotbox-pre-ocr-rebuild-<时间戳>.db，
    校验通过后才落正式文件名，保留最近 KEEP_BACKUPS 份。失败抛异常。"""
    bdir = _backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    final = bdir / (BACKUP_PREFIX + stamp + ".db")
    n = 1
    while final.exists():
        final = bdir / ("%s%s-%d.db" % (BACKUP_PREFIX, stamp, n))
        n += 1
    tmp = final.with_name(final.name + ".partial")
    try:
        with closing(sqlite3.connect(config.DB_PATH, timeout=10)) as src, \
                closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")  # 备份自成一个文件，不带 -wal/-shm
        with closing(sqlite3.connect(tmp)) as chk:
            res = chk.execute("PRAGMA quick_check").fetchone()[0]
        if res != "ok":
            raise RuntimeError("备份校验失败：%s" % res)
        os.replace(tmp, final)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    olds = sorted(bdir.glob(BACKUP_PREFIX + "*.db"), key=lambda p: (p.stat().st_mtime_ns, p.name))
    for p in olds[:-KEEP_BACKUPS]:
        try:
            p.unlink()
        except OSError:
            pass
    return str(final)


# ———————————— 全量重识别：状态机 ————————————
def _run_row(c):
    return c.execute("SELECT * FROM ocr_rebuild_run WHERE id=1").fetchone()


def _set_run_status(c, status, finished=False):
    if finished:
        c.execute("UPDATE ocr_rebuild_run SET status=?, finished_at=? WHERE id=1", (status, db.now_iso()))
    else:
        c.execute("UPDATE ocr_rebuild_run SET status=? WHERE id=1", (status,))
    c.commit()


def status():
    """设置页进度：status ∈ idle / running / paused / done / cancelled。"""
    with closing(_conn()) as c:
        run = _run_row(c)
        if run is None:
            return {"status": "idle"}
        counts = {r[0]: r[1] for r in c.execute(
            "SELECT status, COUNT(*) FROM ocr_rebuild_items GROUP BY status").fetchall()}
    total = run["total"] or 0
    pending = counts.get("pending", 0) + counts.get("inflight", 0)
    return {
        "status": run["status"],
        "total": total,
        "processed": max(0, total - pending),
        "updated": counts.get("updated", 0),
        "unchanged": counts.get("unchanged", 0),
        "empty": counts.get("empty", 0),
        "kept": counts.get("kept", 0),
        "failed": counts.get("failed", 0),
        "missing": counts.get("missing", 0),
        "skipped": counts.get("skipped", 0),
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "backup": os.path.basename(run["backup_path"] or ""),
    }


def _spawn_worker():
    """调用方必须持有 _state_lock。"""
    global _worker_token
    if _worker_token is not None:
        return
    tok = object()
    _worker_token = tok
    threading.Thread(target=_rebuild_loop, args=(tok,), name="shotbox-ocr-rebuild",
                     daemon=True).start()


def _release_worker(tok):
    """调用方必须持有 _state_lock。只交还自己的名额（旧循环收尾时不会误伤新循环）。"""
    global _worker_token
    if _worker_token is tok:
        _worker_token = None


def start():
    with _state_lock:
        cur = status()
        if cur["status"] in ("running", "paused"):
            return dict(cur, ok=False, error="已有一次重识别在进行中")
        try:
            bpath = backup_db()
        except Exception as e:
            _log("备份失败，未开始：%s" % e)
            return {"ok": False, "error": "备份失败，未开始：%s" % e, "backup_failed": True}
        with closing(_conn()) as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM ocr_rebuild_items")
            c.execute("INSERT INTO ocr_rebuild_items(shot_id, status, attempts) "
                      "SELECT id, 'pending', 0 FROM screenshots WHERE state='saved'")
            total = c.execute("SELECT COUNT(*) FROM ocr_rebuild_items").fetchone()[0]
            c.execute("INSERT OR REPLACE INTO ocr_rebuild_run(id, status, total, started_at, "
                      "finished_at, backup_path) VALUES (1, 'running', ?, ?, NULL, ?)",
                      (total, db.now_iso(), bpath))
            c.commit()
        _log("全量重识别开始：共 %d 张，已备份到 %s" % (total, bpath))
        _spawn_worker()
    return dict(status(), ok=True)


def pause():
    with _state_lock:
        with closing(_conn()) as c:
            run = _run_row(c)
            if run is None or run["status"] != "running":
                return dict(status(), ok=False, error="当前没有进行中的重识别")
            _set_run_status(c, "paused")
    _log("全量重识别已暂停")
    return dict(status(), ok=True)


def resume():
    with _state_lock:
        with closing(_conn()) as c:
            run = _run_row(c)
            if run is None or run["status"] != "paused":
                return dict(status(), ok=False, error="当前没有已暂停的重识别")
            _set_run_status(c, "running")
        _log("全量重识别继续")
        _spawn_worker()
    return dict(status(), ok=True)


def cancel():
    with _state_lock:
        with closing(_conn()) as c:
            run = _run_row(c)
            if run is None or run["status"] not in ("running", "paused"):
                return dict(status(), ok=False, error="当前没有可取消的重识别")
            _set_run_status(c, "cancelled", finished=True)
    _log("全量重识别已取消（已处理的保留新结果，其余保持原样）")
    return dict(status(), ok=True)


def resume_interrupted():
    """启动时调用：上次「进行中」被进程退出打断 → 自动继续；「已暂停」保持暂停。"""
    with _state_lock:
        with closing(_conn()) as c:
            run = _run_row(c)
        if run is not None and run["status"] == "running":
            _log("上次全量重识别未完成，自动继续")
            _spawn_worker()
            return True
    return False


def _recover_inflight(c):
    """上个进程在某条识别中途退出：满次数的记失败（崩溃防护），其余放回待处理。"""
    c.execute("UPDATE ocr_rebuild_items SET status='failed', error='处理中被中断' "
              "WHERE status='inflight' AND attempts >= ?", (MAX_ATTEMPTS,))
    c.execute("UPDATE ocr_rebuild_items SET status='pending' WHERE status='inflight'")
    c.commit()


def _process_item(c, sid, gen):
    row = c.execute("SELECT path, state FROM screenshots WHERE id=?", (sid,)).fetchone()
    if row is None or row["state"] != "saved":
        outcome = "skipped"
    elif not row["path"] or not os.path.isfile(row["path"]):
        outcome = "missing"
    else:
        c.execute("UPDATE ocr_rebuild_items SET status='inflight', attempts=attempts+1, error=NULL "
                  "WHERE shot_id=?", (sid,))
        c.commit()
        _mark_attempt(c, sid, gen, "inflight")
        try:
            text, conf = ocr.ocr_image_background(row["path"])
            outcome = _apply_result(c, sid, text, conf)
        except Exception as e:
            c.execute("UPDATE ocr_rebuild_items SET status='failed', error=? WHERE shot_id=?",
                      (str(e)[:200], sid))
            c.commit()
            _mark_attempt(c, sid, gen, "error")
            _log("重识别 #%d 失败：%s" % (sid, e))
            return "failed"
        _mark_attempt(c, sid, gen, "text" if (text or "").strip() else "empty")
    c.execute("UPDATE ocr_rebuild_items SET status=? WHERE shot_id=?", (outcome, sid))
    c.commit()
    return outcome


def _rebuild_loop(tok):
    try:
        with _runner_lock:
            _rebuild_loop_locked(tok)
    except Exception as e:  # 循环自身出错：落暂停态，用户可在设置页继续
        _log("全量重识别循环异常，已暂停：%s" % e)
        try:
            with _state_lock, closing(_conn()) as c:
                run = _run_row(c)
                if run is not None and run["status"] == "running":
                    _set_run_status(c, "paused")
        except Exception:
            pass
    finally:
        with _state_lock:
            _release_worker(tok)


def _continue_or_release(c, tok, final_status=None):
    """在 _state_lock 下判断还要不要继续（status 仍是 running）；不继续就原子地交还名额。
    final_status 给定时（done / 引擎不可用转 paused）：仍在 running 才落这个终态。"""
    with _state_lock:
        run = _run_row(c)
        running = run is not None and run["status"] == "running"
        if running and final_status is None:
            return True
        if running:
            _set_run_status(c, final_status, finished=(final_status == "done"))
        _release_worker(tok)
        return False


def _rebuild_loop_locked(tok):
    with closing(_conn()) as c:
        if not _continue_or_release(c, tok):
            return
        gen = ocr.engine_generation()
        if gen is None:
            _log("OCR 引擎不可用，全量重识别已暂停")
            _continue_or_release(c, tok, final_status="paused")
            return
        _recover_inflight(c)
        t0 = time.monotonic()
        n = 0
        while True:
            if not _continue_or_release(c, tok):
                _log("全量重识别停下（本轮处理 %d 张）：%s" % (n, status()["status"]))
                return
            nxt = c.execute("SELECT shot_id FROM ocr_rebuild_items WHERE status='pending' "
                            "ORDER BY shot_id DESC LIMIT 1").fetchone()
            if nxt is None:
                retry = c.execute("UPDATE ocr_rebuild_items SET status='pending' "
                                  "WHERE status='failed' AND attempts < ?", (MAX_ATTEMPTS,)).rowcount
                c.commit()
                if retry:
                    _log("对 %d 条失败项重试一次" % retry)
                    continue
                _continue_or_release(c, tok, final_status="done")
                st = status()
                _log("全量重识别结束（%s）：共 %d 张，更新 %d，未变 %d，仍无字 %d，"
                     "新结果为空保留旧文字 %d，失败 %d，原图缺失跳过 %d，已不在库跳过 %d，本轮耗时 %.1fs"
                     % (st["status"], st["total"], st["updated"], st["unchanged"], st["empty"],
                        st["kept"], st["failed"], st["missing"], st["skipped"], time.monotonic() - t0))
                return
            _process_item(c, nxt[0], gen)
            n += 1
            if n % LOG_EVERY == 0:
                st = status()
                _log("全量重识别进度 %d/%d（更新 %d，失败 %d）"
                     % (st["processed"], st["total"], st["updated"], st["failed"]))
            if YIELD_SEC:
                time.sleep(YIELD_SEC)


def start_after_launch(delay=None):
    """App 启动时调用：延迟约 60s 后，先补识别 OCR 为空的记录，再续跑被打断的全量重识别。"""
    def _go():
        time.sleep(STARTUP_DELAY if delay is None else delay)
        try:
            run_autofill()
        except Exception as e:
            _log("补识别异常：%s" % e)
        try:
            resume_interrupted()
        except Exception as e:
            _log("续跑全量重识别异常：%s" % e)
    t = threading.Thread(target=_go, name="shotbox-ocr-backfill", daemon=True)
    t.start()
    return t
