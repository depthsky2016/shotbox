"""单张截图入库管线：去重 -> OCR -> 上下文 -> 富化 -> 缩略图 -> 入库。"""
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone

from . import db, ocr, enrich, entities, telemetry
from .phash import dhash, hamming, image_signals
from .imageio import open_image, make_thumb

NEAR_DUP_DIST = 8  # 海明距离 <=8 视为近重复

# —— 自家导出的副本（截后卡片拖出 / 存到桌面 / 存为…，钉图存到桌面，快门复制到剪贴板）——
# 桌面通常就是被动监听目录，副本落进去会被 watcher 再入库一次。dhash 去重只看最近 80 条，
# 且与快门路入库线程有竞态：截完立刻拖到桌面时原图还在 OCR、尚未落库，两边都查不到对方。
# 这里按**文件字节**精确识别：导出时登记 sha256，被动路 / 剪贴板路（route="file" / "clipboard"）入库前命中即跳过。
# 只比字节，不会误伤内容相近的新截图；登记 10 分钟后过期。
EXPORT_TTL = 600.0
_EXPORTS = {}            # sha256 -> 过期时刻（epoch）
_EXPORTS_LOCK = threading.Lock()


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def note_export(path, now=None):
    """登记一份自家导出的副本（按内容）。失败只打日志：最坏情况是多一条重复记录。"""
    try:
        digest = _sha256(path)
    except OSError as e:
        print("[shotbox] note_export failed:", e, flush=True)
        return None
    now = time.time() if now is None else now
    with _EXPORTS_LOCK:
        for k in [k for k, exp in _EXPORTS.items() if exp <= now]:
            _EXPORTS.pop(k, None)
        _EXPORTS[digest] = now + EXPORT_TTL
    return digest


def is_own_export(path, now=None):
    now = time.time() if now is None else now
    with _EXPORTS_LOCK:
        if not any(exp > now for exp in _EXPORTS.values()):
            return False   # 没有在效登记：不读文件，被动路零额外开销
    try:
        digest = _sha256(path)
    except OSError:
        return False
    with _EXPORTS_LOCK:
        exp = _EXPORTS.get(digest)
        return exp is not None and exp > now


# —— 首胜读数（2026-12-07）：新装设备的第一张截图入库发一次 first_capture ——
# 状态是库旁边的一个小文件 first_capture_state（pending / done），跟着库走（单测换了 DB_PATH 也就换了它）。
# 第一次走到这里时按「库里有没有图」定：升级上来的老设备库里早有图 → done，永远不发；
# 新装的第一张 → 发一次并置 done。全程持锁，并发入库也只发一条。
_FIRST_LOCK = threading.Lock()
_FIRST_DONE = {}         # 库路径 -> 已确认 done：之后每张图不再读文件
FIRST_SOURCES = ("file", "shutter", "clipboard", "scan")


def _first_state_path():
    from . import config
    return config.DB_PATH.parent / "first_capture_state"


def _read_first_state():
    try:
        return _first_state_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write_first_state(v):
    p = _first_state_path()
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(v, encoding="utf-8")
    os.replace(tmp, p)


def _library_rows():
    c = db.conn()
    try:
        return c.execute("SELECT COUNT(*) FROM screenshots").fetchone()[0]
    finally:
        c.close()


def prime_first_capture():
    """入库前调用：还没定过状态就按库里现有行数定一次（必须在插入第一张之前定，否则新装也会被判成老设备）。"""
    key = str(_first_state_path())
    if _FIRST_DONE.get(key):
        return
    with _FIRST_LOCK:
        cur = _read_first_state()
        if cur == "done":
            _FIRST_DONE[key] = True
            return
        if cur == "pending":
            return
        state = "pending" if _library_rows() == 0 else "done"
        _write_first_state(state)
        _FIRST_DONE[key] = state == "done"


def note_first_capture(source):
    """入库成功后调用：pending 才发 first_capture（extra=来源），发完置 done。返回是否发了。"""
    key = str(_first_state_path())
    if _FIRST_DONE.get(key):
        return False
    src = source if source in FIRST_SOURCES else "file"
    with _FIRST_LOCK:
        if _read_first_state() != "pending":
            return False
        _write_first_state("done")
        _FIRST_DONE[key] = True
    try:
        telemetry.track("first_capture", extra=src)
    except Exception:
        pass
    return True


def ingest(path: str, captured_epoch: float = None, tracker=None, route: str = "file",
           source_app=None, window_title=None, context_source="none", url_host=None,
           origin=None):
    """成功返回 record dict；重复 / 无法读取返回 None。

    source_app=(bundle, name) 时直接用它作来源（自有快门在 spawn screencapture 前已抓好，
    不能事后读前台——那时前台已变成 com.apple.screencaptureui）。

    window_title / context_source / url_host 为快门路可选透传：被动路一律 None / 'none'
    （守零权限红线，不取窗口标题/URL）。

    origin：只给首胜遥测用的来源（首启扫描旧图传 "scan"），不写进库。
    """
    path = os.path.abspath(path)
    try:
        prime_first_capture()
    except Exception as e:
        print("[shotbox] first_capture prime failed:", e, flush=True)

    # 被动目录路与剪贴板图片路都认自家导出：快门截完复制到剪贴板前已登记字节，
    # 开了「剪贴板图片收录」时剪贴板那条路拿到的就是同一份 PNG，不能再入库一条
    if route in ("file", "clipboard") and is_own_export(path):
        print("[shotbox] ingest skip: 自家导出的副本（已在库里）:", path, flush=True)
        return None

    c = db.conn()
    try:
        if db.exists_path(c, path):
            return None

        img = open_image(path)
        if img is None:
            print("[shotbox] ingest skip: 图片读不出（PIL+sips 都失败）:", path, flush=True)
            return None
        w, h = img.size
        fmt = (os.path.splitext(path)[1].lstrip(".") or "").lower()

        ph = dhash(img)
        near = False
        for row in db.recent_hashes(c):
            d = hamming(ph, row["content_hash"])
            if d == 0:
                return None  # 完全重复，跳过
            if d <= NEAR_DUP_DIST:
                near = True
    finally:
        c.close()  # 任何异常（PIL/dhash）都不泄漏连接，避免 database is locked

    text, conf = ocr.ocr_image(path)

    # —— Drop：只丢「高确定性空数据」（纯色/空白且零文字）。判据用「原图近均匀」而非仅下采样
    #    distinct，避免 16×16 下采样把深色/极简图里的细元素（细线/小 logo）糊进背景、灰阶塌缩被误丢。
    #    剪贴板路 ingest 返回 None 会真删临时文件 → 误 Drop = 永久丢失，故这里务必保守（绝不悄悄删）。——
    if not text.strip():
        try:
            _lo, _hi = img.convert("L").getextrema()  # 原图灰度极差：纯色≈0，有任何可见元素则明显>8
        except Exception:
            _lo, _hi = 0, 255
        if (_hi - _lo) <= 8 and image_signals(img)["distinct"] < 4:
            print("[shotbox] drop blank/pure-color frame:", path, flush=True)
            return None

    if captured_epoch is None:
        captured_epoch = os.path.getmtime(path)
    if source_app is not None:
        bundle, name = source_app
    elif tracker is not None:
        bundle, name = tracker.app_at(captured_epoch)
    else:
        from .context import frontmost
        bundle, name = frontmost()

    meta = enrich.enrich(text, bundle, name, w, h)
    if near:
        meta["junk_signals"].append("近重复")
        meta["junk_score"] += 25
        if meta["junk_score"] >= 60 or len(meta["junk_signals"]) >= 2:
            meta["value_grade"] = "low"

    # —— 实体抽取 + 智能合集（失败只 log、绝不阻断入库）——
    ents = []
    coll = []
    try:
        ents = entities.extract(text)
    except Exception as e:
        print("[shotbox] entity extract failed:", e, flush=True)
        ents = []
    # 实体豁免：含任一实体（验证码/价格/网址/卡号…）= 有可复用内容 → 不因稀疏/尺寸降权，保 normal。
    # 这让验证码截完保持可见（用户正等着用），由后续时间衰减作业到期再降 trash。
    if ents and meta.get("value_grade") == "low":
        meta["value_grade"] = "normal"
    try:
        coll = enrich.classify_collections(
            text, meta["category"], ents, w, h, bundle, meta["value_grade"])
    except Exception as e:
        print("[shotbox] classify_collections failed:", e, flush=True)
        coll = []

    thumb = make_thumb(img, ph)
    from .imageio import color_bucket
    dominant_color = color_bucket(img)
    captured_iso = (
        datetime.fromtimestamp(captured_epoch, timezone.utc).astimezone().isoformat(timespec="seconds")
    )

    rec = {
        "content_hash": ph,
        "captured_at": captured_iso,
        "ingested_at": db.now_iso(),
        "path": path,
        "thumb_path": thumb,
        "dominant_color": dominant_color,
        "fmt": fmt,
        "width": w,
        "height": h,
        "ocr_text": text,
        "ocr_conf": conf,
        "app_bundle": bundle,
        "app_name": name,
        "window_title": window_title,  # 仅快门路可能有；被动路 None（零权限）
        "url": None,                   # 本里程碑被动路不取 URL
        "title": meta["title"],
        "tags": json.dumps(meta["tags"], ensure_ascii=False),
        "category": meta["category"],
        "engine": meta["engine"],
        "value_grade": meta["value_grade"],
        "junk_signals": json.dumps(meta["junk_signals"], ensure_ascii=False),
        "junk_score": meta["junk_score"],
        "state": "saved",
        "capture_route": route,
        "collections": json.dumps(coll, ensure_ascii=False),
        "context_source": context_source,
        "url_host": url_host,
    }
    rid = db.insert(rec)
    if not rid:
        print("[shotbox] ingest skip: db.insert 被忽略（rowcount 0，约束冲突？）:", path, flush=True)
        return None
    rec["id"] = rid
    # Keep a content-free, append-only event for AI clients. Failure here must
    # never turn a successfully captured screenshot into an ingest failure.
    try:
        from . import ai_context
        ai_context.record_input(
            "screenshot", rid,
            occurred_at=rec.get("captured_at"),
            title=rec.get("title") or "",
            source=rec.get("app_name") or "",
            has_detail=bool(rec.get("ocr_text")),
        )
    except Exception as e:
        print("[shotbox] AI input journal failed:", e, flush=True)
    # —— 实体落库（失败只 log、绝不影响已成功入库的主行）——
    try:
        db.insert_entities(rid, ents)
    except Exception as e:
        print("[shotbox] insert_entities failed:", e, flush=True)
    # 遥测：只发捕获路由枚举（file/shutter/clipboard），无任何截图内容
    try:
        telemetry.track("capture", extra=route)
    except Exception:
        pass
    # 首胜读数：origin 只用于遥测（首启扫描旧图传 "scan"），不进库里的 capture_route
    try:
        note_first_capture(origin or route)
    except Exception as e:
        print("[shotbox] first_capture note failed:", e, flush=True)
    return rec
