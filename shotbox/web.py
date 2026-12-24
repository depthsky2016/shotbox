"""本地后端 + 单页管理界面。承载在原生窗口（window.py）里，不再开浏览器。"""
import json
import os
import re
import threading
import sys
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, request, send_file, abort, jsonify

from . import db, config, actions, service, telemetry, ai_context, permissions
from .entities import COLLECTION_SLUGS

app = Flask(__name__)

# app.py 注入的回调：show_window / rescan / set_paused / is_paused / restart_watcher
HOOKS = {}


# ============ 本机回环守卫（防 DNS rebinding：恶意网页把域名重绑到 127.0.0.1 后拿这台机当后端调）============
def _local_ports():
    """当前请求允许的端口集合：配置端口 + 服务器实际绑定端口（真实来自 WSGI environ，
    不取自客户端可伪造的 Host 头，用于兼容 run_web(port=...) 传入非默认端口的场景）。"""
    ports = {config.WEB_PORT}
    server_port = request.environ.get("SERVER_PORT")
    if server_port:
        try:
            ports.add(int(server_port))
        except (TypeError, ValueError):
            pass
    return ports


def _allowed_hosts():
    hosts = {"127.0.0.1", "localhost"}
    for p in _local_ports():
        hosts.add(f"127.0.0.1:{p}")
        hosts.add(f"localhost:{p}")
    return hosts


def _allowed_origins():
    origins = set()
    for p in _local_ports():
        origins.add(f"http://127.0.0.1:{p}")
        origins.add(f"http://localhost:{p}")
    return origins


def _referer_origin():
    """Referer → 「scheme://host[:port]」小写；无 Referer / 解析不出来返回 None。"""
    ref = (request.headers.get("Referer") or "").strip()
    if not ref:
        return None
    try:
        u = urlsplit(ref)
    except ValueError:
        return ""                      # 解析不了的 Referer 一律当外来源（宁可误拒）
    if not u.scheme or not u.netloc:
        return ""
    return ("%s://%s" % (u.scheme, u.netloc)).lower()


@app.before_request
def _guard_local_origin():
    """所有请求：Host 必须是本机回环地址（防 DNS rebinding）。

    **浏览器跨站闸（所有方法，含 GET）**：远程网页只要写一个
    `<img src="http://127.0.0.1:5176/api/shutter?...">` 就能让本机 App 干活 —— 这类
    请求不带 Origin（`<img>`/`<link>`/navigation 都不带），光查 Origin 拦不住。
    现代 Chrome / Safari / Firefox 对**所有**子资源与导航都带 `Sec-Fetch-Site`：
    同源是 `same-origin`，用户直接敲地址是 `none`，跨站是 `cross-site`/`same-site`。
    所以：`Sec-Fetch-Site` 在场且不是 none/same-origin → 一律 403。
    Referer 在场且不是本机回环源 → 同样 403（老浏览器不发 Sec-Fetch-Site 时的兜底）。
    本机 curl / Swift 热键助手 / Python urllib 都不带这两个头，照常放行。

    非 GET/HEAD/OPTIONS 请求另外保留：若带 Origin 头，必须也是本机回环源。"""
    host = (request.headers.get("Host") or "").strip().lower()
    if host not in _allowed_hosts():
        abort(403)
    sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in ("none", "same-origin"):
        abort(403)
    ref_origin = _referer_origin()
    if ref_origin is not None and ref_origin not in _allowed_origins():
        abort(403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = (request.headers.get("Origin") or "").strip().lower()
        if origin and origin not in _allowed_origins():
            abort(403)


# 「找同类」检索意图：set_pending_find 写入，前端 GET /api/pending-find 取走即焚。
_PENDING_FIND = None
_PENDING_LOCK = threading.Lock()


def set_pending_find(payload):
    """app.find_similar 调用：暂存一次检索意图（关键词 / app），供前端拉取。"""
    global _PENDING_FIND
    with _PENDING_LOCK:
        _PENDING_FIND = dict(payload or {})


def _take_pending_find():
    global _PENDING_FIND
    with _PENDING_LOCK:
        p = _PENDING_FIND
        _PENDING_FIND = None
    return p


# 敏感类型：详情/列表只回打码显示值，全量值留服务端（copy-entity 时才取）
_SENSITIVE_TYPES = {"card", "iban", "id_doc"}


def _mask_value(value):
    """打码：保留尾 4 位，其余以 ● 替换（非数字字符如空格直接丢）。"""
    digits = "".join(ch for ch in (value or "") if ch.isalnum())
    if len(digits) <= 4:
        return "●" * len(digits)
    return "●" * (len(digits) - 4) + digits[-4:]


def _entity_meta(row):
    try:
        return json.loads(row["meta"]) if row["meta"] else {}
    except Exception:
        return {}


def _entities(rid):
    out = []
    for r in db.entities_for(rid):
        meta = _entity_meta(r)
        sensitive = r["etype"] in _SENSITIVE_TYPES or bool(meta.get("sensitive"))
        out.append({
            "id": r["id"],
            "etype": r["etype"],
            "value": _mask_value(r["value"]) if sensitive else r["value"],
            "sensitive": sensitive,
            "conf": r["conf"],
            "meta": meta,
        })
    return out


def _mask_ocr(ocr_text, shot_id):
    """详情页 OCR 全文里把敏感实体（卡号/证件/IBAN）按 span 打码——全量值绝不出浏览器。
    span 是抽取时对同一 ocr_text 的字符偏移，倒序替换避免位移。"""
    if not ocr_text:
        return ocr_text or ""
    spans = []
    for e in db.entities_for(shot_id):
        meta = _entity_meta(e)
        if (e["etype"] in _SENSITIVE_TYPES or meta.get("sensitive")) \
                and e["span_start"] is not None and e["span_end"] is not None:
            spans.append((e["span_start"], e["span_end"], _mask_value(e["value"])))
    for s, end, masked in sorted(spans, key=lambda x: -x[0]):
        ocr_text = ocr_text[:s] + masked + ocr_text[end:]
    return ocr_text


def _collections(row):
    try:
        return json.loads(row["collections"] or "[]")
    except Exception:
        return []


def _tags(row):
    try:
        return json.loads(row["tags"] or "[]")
    except Exception:
        return []


def _signals(row):
    try:
        return json.loads(row["junk_signals"] or "[]")
    except Exception:
        return []


def _item(row, full=False):
    coll = _collections(row)
    d = {
        "id": row["id"],
        "title": row["title"],
        "app": row["app_name"] or "未知来源",
        "at": (row["captured_at"] or "")[:19].replace("T", " "),
        "category": row["category"],
        "tags": _tags(row),
        "grade": row["value_grade"],
        "w": row["width"], "h": row["height"],
        "fmt": (row["fmt"] or "").upper(),
    }
    if full:
        d.update({
            "ocr": _mask_ocr(row["ocr_text"] or "", row["id"]),
            "path": row["path"],
            "signals": _signals(row),
            "route": row["capture_route"],
            "entities": _entities(row["id"]),
            "collections": coll,
            "window_title": row["window_title"],
            "url_host": row["url_host"],
            "context_source": row["context_source"] or "none",
        })
    else:
        d["coll_main"] = coll[0] if coll else None
    return d


def _clamp_int(raw, default, lo, hi=None):
    """把请求参数夹到合法范围；非法/缺失值一律回退 default（绝不因坏参数 500）。"""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    if v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


def search_bucket(total):
    """搜索结果数 → 遥测桶名。"""
    n = int(total or 0)
    if n <= 0:
        return "r0"
    if n <= 5:
        return "r1_5"
    if n <= 20:
        return "r6_20"
    return "r21p"


@app.route("/api/items")
def api_items():
    etype = request.args.get("etype", "")
    coll = request.args.get("coll", "")
    q = request.args.get("q", "")
    offset = _clamp_int(request.args.get("offset"), default=0, lo=0)
    limit = _clamp_int(request.args.get("limit"), default=200, lo=1, hi=500)
    # 遥测：搜索/合集筛选，只发是否搜索 + 合集 slug 枚举，绝不发查询词内容——翻页（offset>0）不重复发
    if offset == 0:
        try:
            if coll in COLLECTION_SLUGS:  # 调用方白名单：即便 telemetry 内部正则被改也不漏用户输入
                telemetry.track("collection_filter", extra=coll)
        except Exception:
            pass
    # otp/id_doc 多被降权：选实体/合集时放宽到含 low，否则结果恒为空
    include_low = request.args.get("low") == "1"
    if etype in ("otp", "id_doc") or coll in ("otp", "id_doc"):
        include_low = True
    filters = dict(
        q=q,
        include_low=include_low,
        category=request.args.get("cat", ""),
        app=request.args.get("app", ""),
        color=request.args.get("color", ""),
        date_range=request.args.get("range", ""),
        etype=etype,
        collection=coll,
    )
    rows = db.search(sort=request.args.get("sort", "new"), limit=limit, offset=offset, **filters)
    total = db.search_count(**filters)
    if offset == 0 and q:
        # 找回漏斗：只发结果数的桶（r0 / r1_5 / r6_20 / r21p），绝不发查询词
        try:
            telemetry.track("search", extra=search_bucket(total))
        except Exception:
            pass
    if offset == 0 and total == 0:
        # P7-SB 摩擦事件：主窗口「没有截图」与搜索无结果是同一渲染分支，
        # 用是否带查询词区分 screen（同进程生命周期内每个 screen 只发一次）。只在第一页、真实总数为 0 时发。
        telemetry.track_empty_state("search" if q else "items")
    return jsonify({
        "items": [_item(r) for r in rows],
        "count": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(rows) < total,
    })


_color_backfill_started = False
_color_backfill_lock = threading.Lock()


def _ensure_color_backfill():
    """首次后台给存量截图补算主色（颜色筛选用）。只跑一次、分批、不阻塞请求。"""
    global _color_backfill_started
    if _color_backfill_started:
        return
    with _color_backfill_lock:
        if _color_backfill_started:
            return
        _color_backfill_started = True

    def _run():
        try:
            while db.backfill_colors(300) > 0:
                pass
        except Exception as e:
            print("[shotbox] color backfill failed:", e, flush=True)
    threading.Thread(target=_run, name="shotbox-color-backfill", daemon=True).start()


_thumb_regen_started = False
_thumb_regen_lock = threading.Lock()
_THUMB_ALGO = "v2-contentcrop"   # 缩略图取景算法版本；变了就触发一次性重生成


def _ensure_thumb_regen():
    """更新到带 content_crop 智能取景的版本后，后台一次性重生成存量缩略图（对老图也生效）。
    用 THUMBS/.thumb_algo 记版本，跑过且版本一致就不再跑。分批读原图重缩，失败跳过、不阻塞。"""
    global _thumb_regen_started
    if _thumb_regen_started:
        return
    marker = config.THUMBS / ".thumb_algo"
    with _thumb_regen_lock:
        if _thumb_regen_started:
            return
        try:
            if marker.exists() and marker.read_text().strip() == _THUMB_ALGO:
                _thumb_regen_started = True
                return
        except Exception:
            pass
        _thumb_regen_started = True

    def _run():
        import os
        from .imageio import open_image, make_thumb
        n = 0
        try:
            for r in db.search(limit=1000000):
                p = r["path"]
                tp = r["thumb_path"]
                if not p or not os.path.exists(p) or not tp:
                    continue
                key = os.path.splitext(os.path.basename(tp))[0]
                img = open_image(p)
                if img is None:
                    continue
                try:
                    make_thumb(img, key)
                    n += 1
                except Exception:
                    pass
            marker.write_text(_THUMB_ALGO)
            print(f"[shotbox] thumb regen done: {n}", flush=True)
        except Exception as e:
            print("[shotbox] thumb regen failed:", e, flush=True)
    threading.Thread(target=_run, name="shotbox-thumb-regen", daemon=True).start()


@app.route("/api/stats")
def api_stats():
    _ensure_color_backfill()
    _ensure_thumb_regen()
    st = db.stats()
    return jsonify({
        "total": st["total"], "low": st["low"], "latest_id": st["latest_id"],
        "categories": [{"name": c, "n": n} for c, n in st["categories"]],
        "apps": [{"name": a, "n": n} for a, n in db.app_list()],
        "colors": [{"name": cl, "n": n} for cl, n in db.color_list()],
        "entity_types": [{"name": t, "n": n} for t, n in db.entity_type_counts()],
        "collections": [{"name": s, "n": n} for s, n in db.collection_counts(COLLECTION_SLUGS)],
        "cleanup": db.cleanup_count(),
    })


# 找回漏斗打点：详情被打开的来源枚举（search=找回成功信号）；不在白名单一律记 browse，绝不发查询词
_ITEM_OPEN_SRC = {"search", "browse", "collection", "recent", "overlay"}


@app.route("/api/item/<int:rid>")
def api_item(rid):
    r = db.get(rid)
    if not r:
        abort(404)
    src = request.args.get("src", "")
    try:
        telemetry.track("item_open", extra=src if src in _ITEM_OPEN_SRC else "browse")
    except Exception:
        pass
    return jsonify(_item(r, full=True))


def _int_ids(raw):
    """把前端 ids 安全转 int，跳过非法值（避免非数字 id 触发 500）。"""
    out = []
    for i in (raw or []):
        try:
            out.append(int(i))
        except (ValueError, TypeError):
            pass
    return out


@app.route("/api/delete", methods=["POST"])
def api_delete():
    ids = (request.get_json(silent=True) or {}).get("ids", [])
    return jsonify({"deleted": db.delete_ids(_int_ids(ids))})


@app.route("/api/discard", methods=["POST"])
def api_discard():
    ids = (request.get_json(silent=True) or {}).get("ids", [])
    return jsonify({"discarded": db.set_state_ids(_int_ids(ids), "discarded")})


@app.route("/api/cleanup-candidates")
def api_cleanup_candidates():
    rows = db.cleanup_candidates()
    return jsonify({"items": [_item(r) for r in rows], "count": len(rows)})


@app.route("/api/recycle")
def api_recycle():
    rows = db.recycle_list()
    return jsonify({"items": [_item(r) for r in rows], "count": len(rows)})


@app.route("/api/trash-action", methods=["POST"])
def api_trash_action():
    b = request.get_json(silent=True) or {}
    ids = _int_ids(b.get("ids", []))
    act = b.get("action")
    if act == "clean":      # 清理 → 进回收站（10 天可撤销）
        return jsonify({"ok": True, "n": db.recycle_ids(ids)})
    if act == "pin":        # 钉住 → 保留 + 永不自动清
        return jsonify({"ok": True, "n": db.pin_ids(ids)})
    if act == "keep":       # 保留 = 钉住：提回 normal 且 pinned=1，否则下次启动 decay 会把它再降回 trash
        return jsonify({"ok": True, "n": db.pin_ids(ids)})
    return jsonify({"error": "bad action"}), 400


@app.route("/api/recycle-action", methods=["POST"])
def api_recycle_action():
    b = request.get_json(silent=True) or {}
    ids = _int_ids(b.get("ids", []))
    act = b.get("action")
    if act == "restore":
        return jsonify({"ok": True, "n": db.restore_ids(ids)})
    if act == "purge":      # 彻底删
        return jsonify({"ok": True, "n": db.delete_ids(ids)})
    return jsonify({"error": "bad action"}), 400


@app.route("/api/reveal", methods=["POST"])
def api_reveal():
    rid = (request.get_json(silent=True) or {}).get("id")
    r = db.get(int(rid)) if rid else None
    return jsonify({"ok": bool(r) and actions.reveal(r["path"])})


@app.route("/api/share", methods=["POST"])
def api_share():
    """一键分享：唤起 macOS 系统分享面板（AirDrop/信息/邮件/存储…）。"""
    rid = (request.get_json(silent=True) or {}).get("id")
    r = db.get(int(rid)) if rid else None
    if r and r["path"] and HOOKS.get("share"):
        HOOKS["share"](r["path"])
        return jsonify({"ok": True})
    return jsonify({"ok": False})


@app.route("/api/open", methods=["POST"])
def api_open():
    rid = (request.get_json(silent=True) or {}).get("id")
    r = db.get(int(rid)) if rid else None
    return jsonify({"ok": bool(r) and actions.open_file(r["path"])})


@app.route("/api/copy-text", methods=["POST"])
def api_copy_text():
    data = request.get_json(silent=True) or {}
    if data.get("ids"):   # 多选：按所选顺序把每张图里的文字合并（空行分隔），没有文字的跳过
        parts = []
        for rid in _int_ids(data.get("ids")):
            r = db.get(rid)
            t = ((r["ocr_text"] if r else "") or "").strip()
            if t:
                parts.append(t)
        return jsonify({"ok": bool(parts) and actions.copy_text("\n\n".join(parts)), "n": len(parts)})
    rid = data.get("id")
    r = db.get(int(rid)) if rid else None
    return jsonify({"ok": bool(r) and actions.copy_text(r["ocr_text"] or "")})


@app.route("/api/copy-image", methods=["POST"])
def api_copy_image():
    rid = (request.get_json(silent=True) or {}).get("id")
    r = db.get(int(rid)) if rid else None
    return jsonify({"ok": bool(r) and actions.copy_image(r["path"])})


@app.route("/api/copy-entity", methods=["POST"])
def api_copy_entity():
    """入参为实体 id（不是 value）：服务端读全量 value 再复制，敏感全量值不经浏览器。"""
    eid = (request.get_json(silent=True) or {}).get("id")
    e = db.entity(int(eid)) if eid else None
    # 遥测：只发实体类型枚举（email/card/otp/...），绝不发实体 value
    try:
        if e is not None:
            telemetry.track("entity_copy", extra=e["etype"])
    except Exception:
        pass
    return jsonify({"ok": bool(e) and actions.copy_text(e["value"])})


@app.route("/api/pending-find")
def api_pending_find():
    """『找同类』检索意图，取走即焚。无则返回 {}。"""
    return jsonify(_take_pending_find() or {})


# ============ AI Personal Input: in-app pairing and client control ============
_AI_SCOPE_META = {
    "context.inbox.read": {"label": "读取新增输入", "detail": "知道今天新截了什么、收藏了什么", "default": True},
    "context.search": {"label": "搜索历史资料", "detail": "按需检索已授权的截图与收藏", "default": True},
    "context.detail.read": {"label": "读取正文", "detail": "读取某一条已选 OCR 或剪贴板正文", "default": True},
    "context.manage.apply": {"label": "整理资料", "detail": "添加标签、分类、合集与归档状态", "default": True},
    "context.manage.auto": {"label": "自动整理", "detail": "对新输入自动执行可撤销的整理动作", "default": True},
    "context.sensitive.read": {"label": "敏感剪贴板", "detail": "读取被 Shotbox 标记为敏感的文本", "default": False},
    "context.image.read": {"label": "原图路径", "detail": "获得本机原图路径，供已授权客户端进一步读取", "default": False},
}


def _ai_mcp_config(token: str) -> dict:
    executable = Path(sys.executable).resolve()
    bundled_launcher = executable.parent.parent / "Resources" / "shotbox-mcp"
    if bundled_launcher.exists():
        return {"command": str(bundled_launcher), "args": [], "env": {"SHOTBOX_CONTEXT_TOKEN": token}}
    return {"command": sys.executable, "args": ["-m", "shotbox.ai_mcp"], "env": {"SHOTBOX_CONTEXT_TOKEN": token}}


@app.route("/api/ai/overview")
def api_ai_overview():
    ai_context.init()
    return jsonify({
        "ok": True,
        "clients": ai_context.list_clients(),
        "scopes": [{"key": key, **meta} for key, meta in _AI_SCOPE_META.items()],
        "default_scopes": [key for key, meta in _AI_SCOPE_META.items() if meta["default"]],
        "http_base_url": f"http://127.0.0.1:{config.WEB_PORT}/context/v1",
    })


@app.route("/api/ai/pair", methods=["POST"])
def api_ai_pair():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "AI assistant").strip()
    scopes = body.get("scopes") or []
    try:
        client = ai_context.create_client(name, scopes)
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    token = client.pop("token")
    return jsonify({
        "ok": True,
        "client": client,
        "token": token,
        "mcp": _ai_mcp_config(token),
        "http": {
            "base_url": f"http://127.0.0.1:{config.WEB_PORT}/context/v1",
            "authorization": "Bearer " + token,
        },
        "warning": "This token is shown once. Store it only in the selected AI client's local configuration.",
    })


@app.route("/api/ai/clients/<int:client_id>/revoke", methods=["POST"])
def api_ai_revoke(client_id):
    if not ai_context.revoke_client(client_id):
        return jsonify({"ok": False, "error": "Client not found or already revoked"}), 404
    return jsonify({"ok": True})


# ============ 设置中心（独立窗口 /settings；前后端接口契约：docs/research/2026-10-05-设置中心实现契约.md）============
# 通用失败格式：4xx / 5xx + {ok:false, field, error:机器可读码, message:中文一句话}，前端据此回滚控件并在该行下方显示 message。
def _fail(field, error, message, status=400, **extra):
    body = {"ok": False, "field": field, "error": error, "message": message}
    body.update(extra)
    return jsonify(body), status


_SETTINGS_UI_DIR = Path(__file__).resolve().parent / "ui" / "settings"
_SETTINGS_STATIC = {   # GET /settings/<name> 白名单：文件名 → Content-Type
    "tokens.css": "text/css; charset=utf-8",
    "settings.css": "text/css; charset=utf-8",
    "settings.js": "application/javascript; charset=utf-8",
    "app-icon.png": "image/png",
}
_SETTINGS_SECTIONS = ("general", "capture", "keys", "ai", "privacy", "about")


def _settings_file(name, content_type):
    """读设置前端静态文件；文件不存在 → 404（而不是 500）。no-store：App 升级后文件会变，别让 WKWebView 缓存旧的。"""
    try:
        data = (_SETTINGS_UI_DIR / name).read_bytes()
    except OSError:
        abort(404)
    return Response(data, content_type=content_type, headers={"Cache-Control": "no-store"})


@app.route("/settings")
def settings_page():
    return _settings_file("index.html", "text/html; charset=utf-8")


@app.route("/settings/<name>")
def settings_static(name):
    ctype = _SETTINGS_STATIC.get(name)
    if ctype is None:
        abort(404)
    return _settings_file(name, ctype)


_BOOL_SETTING_KEYS = ("clipboard_enabled", "clipboard_text_enabled", "telemetry_enabled", "email_optin_enabled",
                      "capture_magnifier", "after_capture_copy", "window_capture_shadow", "autostart", "paused")
_RUNTIME_SETTING_KEYS = ("autostart", "paused")   # 不落 config.json：autostart 看 LaunchAgent plist，paused 是运行时状态
_EXCLUSION_KEYS = ("password", "otp", "card")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_QA_AUTOCLOSE_CHOICES = (0, 5, 8, 15)


def _library_total():
    """资料库收录数：轻量 COUNT（不触发 /api/stats 里的颜色回填与缩略图重生成）。"""
    try:
        c = db.conn()
        try:
            return int(c.execute("SELECT COUNT(*) FROM screenshots WHERE state='saved'").fetchone()[0])
        finally:
            c.close()
    except Exception:
        return None   # 读不出来就不给数字（界面不显示「已收录 N 张」），别让 0 看起来像资料库被清空


def _snippets_with_hotkey():
    try:
        return _cs.snippets_with_hotkey()
    except Exception:
        return []


def _settings_payload():
    """GET /api/settings 的完整结构（POST、reset、resolve 成功后也回这份）。"""
    cur = config.load_config()
    cap = config.normalize_capture_settings(cur)
    snippets = _snippets_with_hotkey()
    return {
        "ok": True,
        "watch_dirs": cur["watch_dirs"],
        "clipboard_enabled": cur.get("clipboard_enabled", False),
        "clipboard_text_enabled": cur.get("clipboard_text_enabled", False),
        "clipboard_exclusions": cur.get("clipboard_exclusions", {"password": True, "otp": True, "card": True}),
        "telemetry_enabled": cur.get("telemetry_enabled", True),
        "email_optin_enabled": cur.get("email_optin_enabled", False),
        "optin_email": cur.get("optin_email", ""),
        "autostart": service.enabled(),
        "paused": bool(HOOKS["is_paused"]()) if HOOKS.get("is_paused") else False,
        "hotkeys": cur["hotkeys"],
        "capture_engine": cap["capture_engine"],
        "capture_magnifier": cap["capture_magnifier"],
        "after_capture_copy": cap["after_capture_copy"],
        "window_capture_shadow": cap["window_capture_shadow"],
        "qa_position": "left" if cur.get("qa_position") == "left" else "right",
        "qa_autoclose_sec": config.normalize_qa_autoclose(cur.get("qa_autoclose_sec", config.QA_AUTOCLOSE_DEFAULT)),
        "cleanup_days": cur["cleanup_days"],
        "system_screenshot_dir": config.default_screenshot_dir(),
        "data_dir": str(config.DATA),
        "library_total": _library_total(),
        "hotkey_actions": [{"action": a, "name": n} for a, n, _p in config.HOTKEY_ACTIONS],
        "snippet_hotkeys": [{"id": x["id"], "title": x["title"], "label": x["hk_label"]} for x in snippets],
        "defaults": {
            "capture": dict(config.CAPTURE_DEFAULTS),
            # 有效默认值：与片段快捷键撞键的默认动作按「已停用」算，恢复默认后这页不会还显示成有改动
            "hotkeys": {a: {k: hk[k] for k in ("keyCode", "mask", "label", "enabled")}
                        for a, hk in config.default_hotkeys_yielding_to_snippets(snippets)[0].items()},
        },
        "version": telemetry.APP_VERSION,
    }


def _plan_settings_update(body, cur, snippets):
    """校验 POST /api/settings 的 body（部分更新，只看出现的键）。整体校验：任何一项非法就整体拒绝，一个字也不写。
    返回 (config 变更, 运行态变更, 失败)；失败 = (field, error, message, status, extra) 或 None。"""
    changes, runtime = {}, {}

    def bad(field, error, message, status=400, **extra):
        return {}, {}, (field, error, message, status, extra)

    for k in _BOOL_SETTING_KEYS:
        if k in body:
            if not isinstance(body[k], bool):
                return bad(k, "invalid_type", "这一项只能是开或关")
            (runtime if k in _RUNTIME_SETTING_KEYS else changes)[k] = body[k]
    if "capture_engine" in body:
        if body["capture_engine"] not in ("shotbox", "system"):
            return bad("capture_engine", "invalid_value", "截图方式只能是 Shotbox 框选或系统截图")
        changes["capture_engine"] = body["capture_engine"]
    if "qa_position" in body:
        if body["qa_position"] not in ("left", "right"):
            return bad("qa_position", "invalid_value", "卡片位置只能是左下或右下")
        changes["qa_position"] = body["qa_position"]
    if "qa_autoclose_sec" in body:
        v = body["qa_autoclose_sec"]
        if type(v) is not int or v not in _QA_AUTOCLOSE_CHOICES:
            return bad("qa_autoclose_sec", "invalid_value", "卡片停留时间只能是 5 秒、8 秒、15 秒或一直显示")
        changes["qa_autoclose_sec"] = v
    if "cleanup_days" in body:
        v = body["cleanup_days"]
        if type(v) is not int or not (config.CLEANUP_DAYS_MIN <= v <= config.CLEANUP_DAYS_MAX):
            return bad("cleanup_days", "invalid_value", "保留天数需要在 7 到 90 之间")
        changes["cleanup_days"] = v
    if "optin_email" in body:
        v = body["optin_email"]
        if not isinstance(v, str):
            return bad("optin_email", "invalid_type", "邮箱格式不对")
        v = v.strip()
        if v and not _EMAIL_RE.match(v):
            return bad("optin_email", "invalid_email", "邮箱格式不对")
        changes["optin_email"] = v
    if "clipboard_exclusions" in body:
        ex = body["clipboard_exclusions"]
        if not isinstance(ex, dict):
            return bad("clipboard_exclusions", "invalid_type", "敏感内容设置的格式不对")
        for k, v in ex.items():
            if k not in _EXCLUSION_KEYS:
                return bad("clipboard_exclusions.%s" % k, "unknown_key", "未知的敏感内容类型")
            if not isinstance(v, bool):
                return bad("clipboard_exclusions.%s" % k, "invalid_type", "这一项只能是勾选或不勾选")
        merged = {k: True for k in _EXCLUSION_KEYS}
        merged.update(cur.get("clipboard_exclusions") or {})
        merged.update(ex)
        changes["clipboard_exclusions"] = merged
    if "watch_dirs" in body:
        wd = body["watch_dirs"]
        if not isinstance(wd, list) or any(not isinstance(x, str) for x in wd):
            return bad("watch_dirs", "invalid_type", "文件夹列表的格式不对")
        sysdir = config.default_screenshot_dir()
        sys_real = os.path.realpath(sysdir)
        existing = set(cur["watch_dirs"])   # 已在配置里的条目不再查是否存在（外接盘拔了也能移除别的文件夹）
        dirs, seen, has_sys = [], set(), False
        for raw in wd:
            raw = raw.strip()
            if not raw:
                continue
            pth = str(Path(os.path.expanduser(raw)))
            if pth not in existing:   # 新增项必须是完整路径（相对路径会按 App 进程的工作目录解析）；已在配置里的老条目不动
                if not os.path.isabs(pth):
                    return bad("watch_dirs", "invalid_dir", "「%s」不是完整的文件夹路径" % raw)
                pth = os.path.normpath(pth)
            is_sys = os.path.realpath(pth) == sys_real
            if is_sys:
                pth, has_sys = sysdir, True
            if pth in seen:
                continue
            if not is_sys and pth not in existing and not os.path.isdir(pth):
                return bad("watch_dirs", "invalid_dir", "「%s」不是存在的文件夹" % raw)
            seen.add(pth)
            dirs.append(pth)
        if not has_sys:
            return bad("watch_dirs", "system_dir_required", "系统截图位置不能移除")
        changes["watch_dirs"] = dirs
    if "hotkeys" in body:
        patch = body["hotkeys"]
        err = config.validate_hotkeys_patch(patch)
        if err:
            return bad(*err)
        clash = config.hotkey_enable_conflict(cur["hotkeys"], patch, snippets)
        if clash:
            action, conflict = clash
            who = ("片段「%s」" if conflict["kind"] == "snippet" else "「%s」") % conflict["name"]
            return bad("hotkeys.%s" % action, "conflict", "这个快捷键已被%s使用，没法同时启用" % who,
                       status=409, conflict=conflict)
        merged = config.merge_hotkey_enabled(cur["hotkeys"], patch)
        if merged != cur["hotkeys"]:
            changes["hotkeys"] = merged
    return changes, runtime, None


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        body = request.get_json(force=True, silent=True)
        if body is None:
            if request.get_data():
                return _fail("body", "invalid_body", "请求内容不是有效的 JSON")
            body = {}
        if not isinstance(body, dict):
            return _fail("body", "invalid_body", "请求内容的格式不对")
        snippets = _snippets_with_hotkey() if "hotkeys" in body else []
        with config.LOCK:   # 读 → 校验 → 写 整段持配置锁，别的写者插不进来
            cur = config.load_config()
            changes, runtime, err = _plan_settings_update(body, cur, snippets)
            if err:
                field, error, message, status, extra = err
                return _fail(field, error, message, status, **extra)
            if "autostart" not in runtime and changes:
                config.update_config(lambda c: c.update(changes))
        if "autostart" in runtime:
            # LaunchAgent 要等 launchctl（外部进程），不能占着配置锁：锁外先做，先于落盘，
            # 写不进去就整体失败、不留半截配置；做完再进锁重新校验并写入（锁外这段时间别的写者可能改过配置）。
            was_on = service.enabled()
            try:
                service.enable() if runtime["autostart"] else service.disable()
            except Exception as e:
                print("[shotbox] autostart apply failed:", e, flush=True)
                return _fail("autostart", "apply_failed", "没能更改开机自动启动", 500)
            with config.LOCK:
                cur = config.load_config()
                changes, runtime, err = _plan_settings_update(body, cur, snippets)
                if err:   # 极少见：锁外期间配置被别处改成了让本次请求不合法的样子，开机启动退回去再失败
                    try:
                        service.enable() if was_on else service.disable()
                    except Exception as e:
                        print("[shotbox] autostart rollback failed:", e, flush=True)
                    field, error, message, status, extra = err
                    return _fail(field, error, message, status, **extra)
                if changes:
                    config.update_config(lambda c: c.update(changes))
        _apply_settings_side_effects(cur, changes, runtime)
    return jsonify(_settings_payload())


def _apply_settings_side_effects(cur, changes, runtime):
    """配置落盘后的副作用：邮箱 opt-in 提交、暂停 / 恢复收录、重启热键助手与监听。"""
    if "email_optin_enabled" in changes or "optin_email" in changes:
        enabled = changes.get("email_optin_enabled", cur.get("email_optin_enabled", False))
        email = changes.get("optin_email", cur.get("optin_email", ""))
        newly = enabled and (not cur.get("email_optin_enabled", False) or email != cur.get("optin_email", ""))
        if newly and email:
            try:
                telemetry.submit_optin(email)
            except Exception as e:
                print("[shotbox] submit optin failed:", e, flush=True)
    if "paused" in runtime and HOOKS.get("set_paused"):
        HOOKS["set_paused"](runtime["paused"])
    if "hotkeys" in changes and HOOKS.get("restart_hotkey"):
        HOOKS["restart_hotkey"]()
    if (HOOKS.get("restart_watcher")
            and any(k in changes and changes[k] != cur.get(k)
                    for k in ("watch_dirs", "clipboard_enabled", "clipboard_text_enabled"))):
        HOOKS["restart_watcher"]()


@app.route("/api/settings/reset", methods=["POST"])
def api_settings_reset():
    """恢复默认：capture（截图 6 键）/ hotkeys（8 个动作的默认组合与默认启用）/ all。
    不动：统计与邮箱、收录文件夹、剪贴板、保留天数、开机启动、暂停、片段快捷键、已连接的 AI。"""
    body = request.get_json(force=True, silent=True)
    scope = body.get("scope") if isinstance(body, dict) else None
    if scope not in ("capture", "hotkeys", "all"):
        return _fail("scope", "invalid_scope", "未知的恢复范围")
    changes, yielded = {}, []
    if scope in ("capture", "all"):
        changes.update(config.CAPTURE_DEFAULTS)
    if scope in ("hotkeys", "all"):
        # 默认组合与片段快捷键撞键时，默认动作先停用（片段的键不动）：两条同组合注册，其中一条会静默失效
        changes["hotkeys"], yielded = config.default_hotkeys_yielding_to_snippets(_snippets_with_hotkey())
    config.update_config(lambda c: c.update(changes))
    if "hotkeys" in changes and HOOKS.get("restart_hotkey"):
        HOOKS["restart_hotkey"]()
    return jsonify({"ok": True, "settings": _settings_payload(), "hotkeys_disabled": yielded})


@app.route("/api/watch-dirs/pick", methods=["POST"])
def api_watch_dirs_pick():
    """弹原生文件夹选择面板（主线程 runModal，这里最多等 120 秒）；选中的目录加进 watch_dirs 并重启监听。"""
    hook = HOOKS.get("pick_folder")
    if hook is None:
        return _fail("watch_dirs", "unavailable", "文件夹选择暂时不可用", 503)
    try:
        picked = hook()
    except TimeoutError:
        return _fail("watch_dirs", "timeout", "等了太久没有选择文件夹", 504)
    except RuntimeError as e:
        if "busy" in str(e):
            return _fail("watch_dirs", "busy", "已经有一个选择窗口开着", 409)
        return _fail("watch_dirs", "pick_failed", "没能打开文件夹选择窗口", 500)
    if not picked:
        return jsonify({"ok": False, "cancelled": True})
    pth = str(Path(os.path.expanduser(str(picked))))
    if not os.path.isdir(pth):
        return _fail("watch_dirs", "invalid_dir", "「%s」不是存在的文件夹" % pth)
    added = False
    with config.LOCK:
        cur = config.load_config()
        real = {os.path.realpath(d) for d in cur["watch_dirs"]}
        if os.path.realpath(pth) not in real:
            config.update_config(lambda c: c.__setitem__("watch_dirs", list(c["watch_dirs"]) + [pth]))
            added = True
    if added and HOOKS.get("restart_watcher"):
        HOOKS["restart_watcher"]()
    return jsonify({"ok": True, "path": pth, "settings": _settings_payload()})


@app.route("/api/permissions")
def api_permissions():
    """权限状态：只在请求时探测一次，不缓存不轮询（桌面可读性探测会读一次桌面文件）。
    屏幕录制 / 辅助功能走活探针（子进程查，撤销后能看到 False；探针不可用回退进程内值）。"""
    return jsonify({"ok": True,
                    "screen_recording": bool(permissions.screen_recording_ok(live=True)),
                    "desktop_files": bool(permissions.desktop_readable()),
                    # 滚动长截图自动滚的门槛（CGPreflightPostEventAccess，只查询不弹框）
                    "accessibility": bool(permissions.accessibility_ok(live=True))})


@app.route("/api/permissions/open", methods=["POST"])
def api_permissions_open():
    body = request.get_json(force=True, silent=True)
    pane = body.get("pane") if isinstance(body, dict) else None
    if pane not in ("screen", "files"):
        return _fail("pane", "invalid_pane", "未知的权限面板")
    hook = HOOKS.get("permissions_open")
    if hook is None:
        return _fail("pane", "unavailable", "暂时没法打开系统设置", 503)
    if hook(pane) is False:
        return _fail("pane", "open_failed", "没能打开系统设置", 500)
    return jsonify({"ok": True})


@app.route("/api/reveal-data", methods=["POST"])
def api_reveal_data():
    hook = HOOKS.get("reveal_data")
    if hook is None:
        return _fail("data_dir", "unavailable", "暂时没法打开资料库位置", 503)
    hook()
    return jsonify({"ok": True})


@app.route("/api/settings-window/open", methods=["POST"])
def api_settings_window_open():
    body = request.get_json(force=True, silent=True)
    section = body.get("section") if isinstance(body, dict) else None
    hook = HOOKS.get("open_settings_window")
    if hook is None:
        return _fail("section", "unavailable", "暂时没法打开设置窗口", 503)
    hook(section if section in _SETTINGS_SECTIONS else None)   # 未知分组名不拦，照常打开窗口
    return jsonify({"ok": True})


@app.route("/api/clipboard-window/open", methods=["POST"])
def api_clipboard_window_open():
    """设置 · 快捷键 ·「打开剪贴板 · 片段」：拉起主窗口并进入剪贴板 / 片段页。"""
    hook = HOOKS.get("show_clipboard")
    if hook is None:
        return _fail("window", "unavailable", "暂时没法打开剪贴板 · 片段", 503)
    hook()
    return jsonify({"ok": True})


@app.route("/api/settings-window/close", methods=["POST"])
def api_settings_window_close():
    hook = HOOKS.get("close_settings_window")
    if hook is None:
        return _fail("window", "unavailable", "暂时没法关闭设置窗口", 503)
    hook()
    return jsonify({"ok": True})


# 快捷键录制（原生按键监听，状态机在 app.py 的 HotkeyRecordSession）：
# record 开始 → 前端每 250ms 轮询 record/status → 冲突时 record/resolve 选「替换 / 取消」。
@app.route("/api/hotkey/record", methods=["POST"])
def api_hotkey_record():
    body = request.get_json(force=True, silent=True)
    action = body.get("action") if isinstance(body, dict) else None
    if not isinstance(action, str) or action not in {a for a, _n, _p in config.HOTKEY_ACTIONS}:
        return _fail("action", "invalid_action", "未知的快捷键动作")
    hook = HOOKS.get("record_hotkey")
    if hook is None:
        return _fail("action", "unavailable", "暂时没法录制快捷键", 503)
    if not hook(action):
        return _fail("action", "busy", "已经有一个快捷键在录制", 409)
    return jsonify({"ok": True})


@app.route("/api/hotkey/record/status")
def api_hotkey_record_status():
    hook = HOOKS.get("record_status")
    st = dict(hook()) if hook else {"state": "idle", "action": None, "combo": None, "conflict": None}
    st["ok"] = True
    return jsonify(st)


@app.route("/api/hotkey/record/resolve", methods=["POST"])
def api_hotkey_record_resolve():
    body = request.get_json(force=True, silent=True)
    decision = body.get("decision") if isinstance(body, dict) else None
    if decision not in ("replace", "cancel"):
        return _fail("decision", "invalid_decision", "决定只能是替换或取消")
    hook = HOOKS.get("record_resolve")
    if hook is None:
        return _fail("decision", "unavailable", "暂时没法处理这次录制", 503)
    res = hook(decision)
    if not res.get("ok"):
        err = res.get("error") or "failed"
        if err == "not_conflict":
            return _fail("decision", err, "现在没有等待决定的冲突", 409)
        return _fail("decision", err, "没能保存快捷键", 500)
    return jsonify({"ok": True, "settings": _settings_payload()})


@app.route("/api/rescan", methods=["POST"])
def api_rescan():
    if HOOKS.get("rescan"):
        HOOKS["rescan"]()
        return jsonify({"ok": True})
    return jsonify({"ok": False})


@app.route("/api/show-window", methods=["POST", "GET"])
def api_show_window():
    if HOOKS.get("show_window"):
        HOOKS["show_window"]()
    return jsonify({"ok": True})


@app.route("/api/quit", methods=["POST"])
def api_quit():
    if HOOKS.get("quit"):
        HOOKS["quit"]()
    return jsonify({"ok": True})


# ============ OCR 全量重识别（0.9.4，设置页「通用」手动入口）============
# 写端点只收 POST，与其它写端点一样受文件顶部 _guard_local_origin 的
# Host / Origin / Sec-Fetch-Site / Referer 跨站闸保护（before_request 对所有路由生效）。
from . import ocr_rebuild as _ocr_rebuild  # noqa: E402


@app.route("/api/ocr-rebuild/status")
def api_ocr_rebuild_status():
    return jsonify(_ocr_rebuild.status())


@app.route("/api/ocr-rebuild/<action>", methods=["POST"])
def api_ocr_rebuild_action(action):
    fn = {"start": _ocr_rebuild.start, "pause": _ocr_rebuild.pause,
          "resume": _ocr_rebuild.resume, "cancel": _ocr_rebuild.cancel}.get(action)
    if fn is None:
        abort(404)
    res = fn()
    if res.get("ok"):
        return jsonify(res)
    return jsonify(res), (500 if res.get("backup_failed") else 409)


# ============ Quick-Paste 子系统：剪贴板历史 + 片段 ============
from . import clipboard_store as _cs  # noqa: E402


def _clip_dto(c):
    d = dict(c)
    if d.get("sensitive"):
        d["preview"] = "••••••（敏感，已遮罩）"
        d["content"] = ""
    return d


@app.route("/api/qp/data")
def api_qp_data():
    """面板/管理页一把取：clips + snippets + folders + 快速槽。含实体智能动作。"""
    from . import entity_actions
    q = request.args.get("q", "")
    clips = []
    for c in _cs.list_clips(q, limit=200):
        d = _clip_dto(c)
        if not d.get("sensitive"):
            d["ent_actions"] = entity_actions.detect_actions(c.get("content") or "")
        clips.append(d)
    snips = []
    for s in _cs.list_snippets(q):
        s = dict(s)
        s["ent_actions"] = entity_actions.detect_actions(s.get("body") or "")
        snips.append(s)
    return jsonify({
        "clips": clips,
        "snippets": snips,
        "folders": _cs.folders(),
    })


@app.route("/api/qp/action", methods=["POST"])
def api_qp_action():
    """执行实体动作：open_url（http/https/tel/mailto）走系统打开；copy 设剪贴板。"""
    b = request.get_json(silent=True) or {}
    kind, val = b.get("kind"), b.get("value") or ""
    if kind == "copy":
        if HOOKS.get("qp_copy"):
            HOOKS["qp_copy"](val)
        return jsonify({"ok": True})
    if kind == "open_url":
        low = val.lower()
        if low.startswith(("http://", "https://", "tel:", "mailto:", "facetime:")):
            if HOOKS.get("entity_open"):
                HOOKS["entity_open"](val)
            return jsonify({"ok": True})
    return jsonify({"ok": False})


def _restart_hotkeys():
    """片段热键增删改后，让 app 重启 helper 重新注册（含新的片段热键）。"""
    try:
        if HOOKS.get("restart_hotkey"):
            HOOKS["restart_hotkey"]()
    except Exception:
        pass


@app.route("/api/snippet", methods=["POST"])
def api_snippet_create():
    b = request.get_json(silent=True) or {}
    sid = _cs.add_snippet(title=b.get("title", ""), body=b.get("body", ""),
                          folder=b.get("folder", ""), keyword=b.get("keyword", ""))
    if "hk_keycode" in b or "hk_mask" in b:
        _cs.set_snippet_hotkey(sid, b.get("hk_keycode", 0), b.get("hk_mask", 0), b.get("hk_label", ""))
        _restart_hotkeys()
    elif b.get("pinned"):
        _cs.update_snippet(sid, pinned=True)
    return jsonify({"ok": True, "id": sid})


@app.route("/api/snippet/<int:sid>", methods=["POST"])
def api_snippet_update(sid):
    b = request.get_json(silent=True) or {}
    hk_changed = ("hk_keycode" in b or "hk_mask" in b)
    if hk_changed:
        _cs.set_snippet_hotkey(sid, b.get("hk_keycode", 0), b.get("hk_mask", 0), b.get("hk_label", ""))
    fields = {k: b[k] for k in ("title", "body", "folder", "keyword", "pinned") if k in b}
    if fields:
        _cs.update_snippet(sid, **fields)
    if hk_changed:
        _restart_hotkeys()
    return jsonify({"ok": True})


@app.route("/api/snippet/<int:sid>/delete", methods=["POST"])
def api_snippet_delete(sid):
    _cs.delete_snippet(sid)
    _restart_hotkeys()   # 删的片段若绑了热键，重启 helper 注销它
    return jsonify({"ok": True})


@app.route("/api/clip/<int:cid>/promote", methods=["POST"])
def api_clip_promote(cid):
    b = request.get_json(silent=True) or {}
    sid = _cs.promote_clip_to_snippet(cid, title=b.get("title", ""), folder=b.get("folder", ""))
    return jsonify({"ok": bool(sid), "id": sid})


@app.route("/api/clip/<int:cid>/pin", methods=["POST"])
def api_clip_pin(cid):
    b = request.get_json(silent=True) or {}
    _cs.pin_clip(cid, bool(b.get("on", True)))
    return jsonify({"ok": True})


@app.route("/api/clip/<int:cid>/delete", methods=["POST"])
def api_clip_delete(cid):
    _cs.delete_clip(cid)
    return jsonify({"ok": True})


@app.route("/api/clips/clear", methods=["POST"])
def api_clips_clear():
    _cs.clear_clips(include_pinned=False)
    return jsonify({"ok": True})


def _resolve_text(kind, rid):
    """取要粘贴的文本：snippet 展开占位符（{clipboard} 用当前系统剪贴板），clip 直接取正文。"""
    if kind == "snippet":
        s = _cs.get_snippet(rid)
        if not s:
            return None, None
        cur_clip = ""
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString
            cur_clip = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or ""
        except Exception:
            pass
        _cs.touch_snippet(rid)
        return _cs.expand_placeholders(s["body"], str(cur_clip)), s
    c = _cs.get_clip(rid)
    if not c or c.get("sensitive"):
        return None, None
    return c.get("content") or "", c


@app.route("/api/qp/copy", methods=["POST"])
def api_qp_copy():
    b = request.get_json(silent=True) or {}
    text, _ = _resolve_text(b.get("kind"), int(b.get("id", 0)))
    if text is None:
        return jsonify({"ok": False})
    if HOOKS.get("qp_copy"):
        HOOKS["qp_copy"](text)
    return jsonify({"ok": True})


@app.route("/api/qp/paste", methods=["POST"])
def api_qp_paste():
    b = request.get_json(silent=True) or {}
    text, _ = _resolve_text(b.get("kind"), int(b.get("id", 0)))
    if text is None:
        return jsonify({"ok": False})
    if HOOKS.get("qp_paste"):
        HOOKS["qp_paste"](text)
    return jsonify({"ok": True})


@app.route("/api/qp/close", methods=["POST"])
def api_qp_close():
    if HOOKS.get("qp_close"):
        HOOKS["qp_close"]()
    return jsonify({"ok": True})


@app.route("/api/item/<int:rid>/to-snippet", methods=["POST"])
def api_item_to_snippet(rid):
    """C-lite：把截图的 OCR 文本存成片段（截图→Quick-Paste 的桥）。"""
    r = db.get(rid)
    if not r:
        return jsonify({"ok": False})
    text = (r["ocr_text"] or "").strip()
    if not text:
        return jsonify({"ok": False, "reason": "no_text"})
    b = request.get_json(silent=True) or {}
    title = b.get("title") or (r["title"] or text[:40])
    sid = _cs.add_snippet(title=title, body=text, folder=b.get("folder", "截图"))
    return jsonify({"ok": True, "id": sid})


@app.route("/api/qp/palette", methods=["POST"])
def api_qp_palette():
    """全局热键 Cmd+; 打开快速粘贴面板（热键二进制 POST 到这里）。"""
    if HOOKS.get("qp_palette"):
        HOOKS["qp_palette"]()
    return jsonify({"ok": True})


@app.route("/api/qp/snippet-paste/<int:sid>", methods=["POST"])
def api_qp_snippet_paste(sid):
    """片段独立全局快捷键触发：把该片段（展开占位符后）直接粘到前台。"""
    s = _cs.get_snippet(sid)
    if not s:
        return jsonify({"ok": False}), 404
    cur_clip = ""
    try:
        from AppKit import NSPasteboard, NSPasteboardTypeString
        cur_clip = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or ""
    except Exception:
        pass
    _cs.touch_snippet(sid)
    text = _cs.expand_placeholders(s["body"], str(cur_clip))
    if HOOKS.get("qp_paste_direct"):
        HOOKS["qp_paste_direct"](text)
    return jsonify({"ok": True})


# 仅放行自家产品域名的 https 链接，杜绝沦为「打开任意 URL」入口；另精确放行「联系开发者」这一个 mailto
_ALLOWED_LINK_HOSTS = ("gatheon.com", "daylumen.com", "voiceinput.app")
_ALLOWED_MAILTO = "mailto:shotbox@gatheon.com"


@app.route("/api/open-url", methods=["POST"])
def api_open_url():
    """在系统默认浏览器打开外链（设置页的官网/帮助/隐私/兄弟产品导流）。
    只允许 https + 自家域名白名单，外加联系开发者的 mailto:shotbox@gatheon.com；其余一律拒绝（防注入/防滥用）。"""
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or "").strip()
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        host = (u.hostname or "").lower()
        ok = url == _ALLOWED_MAILTO or (
            u.scheme == "https" and any(host == d or host.endswith("." + d) for d in _ALLOWED_LINK_HOSTS))
    except Exception:
        ok = False
    if not ok:
        return jsonify({"ok": False, "error": "url not allowed"}), 400
    if HOOKS.get("open_url"):
        HOOKS["open_url"](url)
    return jsonify({"ok": True})


# —— 家族导流标准卡（设置 → 通用 顶部；逻辑在 family.py，规则与设计见该文件头） ——
_FAMILY = None
_FAMILY_LOCK = threading.Lock()


def _family():
    """惰性建服务：缓存 DATA/family，兜底表随包；公开副本不联网取表，只读随包登记表。"""
    global _FAMILY
    with _FAMILY_LOCK:
        if _FAMILY is None:
            from . import family as _fam, telemetry as _tel
            _FAMILY = _fam.make_service(
                config.DATA / "family", track=_tel.track_family,
                open_url=lambda u: HOOKS["open_url"](u) if HOOKS.get("open_url") else None,
                remote_enabled=False,
                preview_ignore=lambda: bool(config.load_config().get("family_preview_ignore_installed")))
        return _FAMILY


@app.route("/api/family")
def api_family():
    """当前该显示哪一款（没有可显示的就 pick=null，整块不出现）。顺带在后台尝试取表（每天至多一次）。"""
    svc = _family()
    svc.refresh_async()
    p = svc.current_pick()
    from . import family as _fam
    # refreshing：后台还在取表 / 下图标。取完不会自己刷新界面，所以没挑出来时前端凭它再读几次（冷启动首开就能看到卡）
    return jsonify({"ok": True, "pick": p, "lang": _fam.language_class(_fam.ui_language()), "refreshing": svc.refreshing})


@app.route("/api/family/icon/<key>")
def api_family_icon(key):
    f = _family().icon_path(key)
    if f is None or not f.exists():
        abort(404)
    return Response(f.read_bytes(), content_type="image/png", headers={"Cache-Control": "no-store"})


@app.route("/api/family/event", methods=["POST"])
def api_family_event():
    """设置页上报：appeared（出现一次）/ expanded（展开全部作品）/ click（点了某款，由服务端按自己挑的链接打开）/ dismiss。"""
    body = request.get_json(silent=True) or {}
    ev, key = body.get("event"), str(body.get("key") or "")
    svc = _family()
    ok = {"appeared": lambda: svc.note_appeared(), "expanded": lambda: svc.note_expanded(),
          "click": lambda: svc.click(key, body.get("primary") if isinstance(body.get("primary"), bool) else None), "dismiss": lambda: svc.dismiss(key)}.get(ev, lambda: False)()
    return jsonify({"ok": bool(ok)})


@app.route("/api/check-update", methods=["POST"])
def api_check_update():
    """手动触发 Sparkle 检查更新（设置页「检查更新」按钮）。"""
    if HOOKS.get("check_update"):
        HOOKS["check_update"]()
    return jsonify({"ok": True})


def _bool_arg(body, name, default):
    v = request.args.get(name)
    if v is None:
        v = body.get(name)
    if v is None:
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off", "")


def _rect_arg(body, min_w=40, min_h=60):
    """rect=x,y,w,h（屏幕 point、左上原点，与 screencapture -R 同一套）→ 四元组。
    非法一律当没给（退回交互框选），绝不把脏值往截图 API 里灌。
    最小尺寸：滚动长截图 40×60（默认）；区域 / 截文字 4×4。"""
    v = request.args.get("rect") or body.get("rect")
    if not v:
        return None
    try:
        parts = [float(x) for x in str(v).split(",")]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4 or any(p != p or p in (float("inf"), float("-inf")) for p in parts):
        return None
    x, y, w, h = parts
    if w < min_w or h < min_h or w > 20000 or h > 20000:
        return None
    return (x, y, w, h)


def _unattended_allowed():
    """无人值守长截图（给定 rect / 跳过确认窗）是否放行：只认进程环境变量。

    这两个参数合起来 = 「零交互截取任意屏幕区域并直接入库」，是本机 HTTP 面上
    权限最高的动作。正式实例（LaunchAgent / .app）不设这个变量，因此哪怕闸门被绕过
    也拿不到无人值守能力；端到端脚本起隔离实例时显式带上 SHOTBOX_UNATTENDED_SCROLL=1。"""
    return (os.environ.get("SHOTBOX_UNATTENDED_SCROLL") or "").strip() == "1"


def _unattended_capture_allowed():
    """区域 / 截文字的 rect= 直截（零交互截取任意屏幕区域）：只认进程环境变量
    SHOTBOX_UNATTENDED_CAPTURE=1。正式包永不设，端到端脚本起隔离实例时显式带上。"""
    return (os.environ.get("SHOTBOX_UNATTENDED_CAPTURE") or "").strip() == "1"


# 白名单：未知 mode 一律按 region（老 Swift 助手无参 / 脏值都零回归）
_SHUTTER_MODES = ("region", "window", "fullscreen", "scroll", "text", "previous")


@app.route("/api/shutter", methods=["POST"])
def api_shutter():
    """自有快门入口：被全局热键助手 / 菜单 / 窗口触发，立即返回，截图在后台进行。
    mode: region(默认) / window / fullscreen / scroll / text（截取文字）/ previous（截上次区域）。
    未知值退回 region。老 Swift 助手无参 → 默认 region，零回归。

    **POST only**：热键助手（hotkey/main.swift `req.httpMethod = "POST"`）与本仓库所有
    调用方都用 POST；开放 GET 只会让远程网页一个 `<img src=…>` 就触发截图，没有任何收益。

    mode=scroll 额外接受（**均属无人值守参数，需 SHOTBOX_UNATTENDED_SCROLL=1**）：
      rect=x,y,w,h  给定区域时跳过框选直接开截（端到端自动化 + AI 插件「截这个区域的长图」）
      auto=0|1      是否自动滚（缺省取 config.scroll_autoscroll）
      confirm=0|1   兼容旧调用方：确认窗已删（2026-10-14），完成即进截后卡片，参数接受但忽略
    mode=region / text 额外接受（**无人值守参数，需 SHOTBOX_UNATTENDED_CAPTURE=1**）：
      rect=x,y,w,h  跳过覆盖层直接截该区域（CG 全局 pt，左上原点；最小 4×4）
    仅 127.0.0.1，沿用本文件顶部的 Host/Origin/Sec-Fetch-Site 回环闸。"""
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    mode = str(request.args.get("mode") or body.get("mode") or "region").strip().lower()
    if mode not in _SHUTTER_MODES:
        mode = "region"
    rect = None
    if mode == "scroll":
        rect = _rect_arg(body)
        confirm = _bool_arg(body, "confirm", True)
        if (rect or not confirm) and not _unattended_allowed():
            return jsonify({
                "ok": False,
                "error": "unattended scroll capture is disabled",
                "detail": "rect / confirm=0 需要进程环境变量 SHOTBOX_UNATTENDED_SCROLL=1",
            }), 403
    elif mode in ("region", "text") and (request.args.get("rect") or body.get("rect")):
        if not _unattended_capture_allowed():
            return jsonify({
                "ok": False,
                "error": "unattended capture is disabled",
                "detail": "rect 需要进程环境变量 SHOTBOX_UNATTENDED_CAPTURE=1",
            }), 403
        rect = _rect_arg(body, min_w=4, min_h=4)
        if rect is None:
            return jsonify({"ok": False, "error": "invalid rect"}), 400
    if not HOOKS.get("shutter"):
        return jsonify({"ok": True})
    if mode == "scroll":
        auto = request.args.get("auto")
        if auto is None:
            auto = body.get("auto")
        HOOKS["shutter"]("scroll", rect=rect,
                         auto=None if auto is None else _bool_arg(body, "auto", True),
                         confirm=confirm)
    elif rect is not None:
        HOOKS["shutter"](mode, rect=rect)
    else:
        HOOKS["shutter"](mode)
    return jsonify({"ok": True})


@app.route("/api/scroll/finish", methods=["POST"])
def api_scroll_finish():
    """结束当前滚动截图会话（等价于点工具条「完成 ⏎」）。"""
    ok = bool(HOOKS.get("scroll_finish") and HOOKS["scroll_finish"]())
    return jsonify({"ok": ok})


@app.route("/api/scroll/cancel", methods=["POST"])
def api_scroll_cancel():
    """取消当前滚动截图会话（等价于点「✕」/ Esc）。"""
    ok = bool(HOOKS.get("scroll_cancel") and HOOKS["scroll_cancel"]())
    return jsonify({"ok": ok})


@app.route("/api/scroll/status", methods=["GET"])
def api_scroll_status():
    """当前滚动截图会话快照（状态 / 已接屏数 / miss / 采样 fps / 结果路径）。"""
    st = HOOKS["scroll_status"]() if HOOKS.get("scroll_status") else {"state": "idle"}
    return jsonify({"ok": True, "scroll": st})


def _thumb_file(row):
    """解析缩略图路径，兼容项目被移动后旧的绝对路径（按文件名回退到当前 thumbs 目录）。"""
    tp = row["thumb_path"]
    if tp and os.path.exists(tp):
        return tp
    if tp:
        cand = os.path.join(str(config.THUMBS), os.path.basename(tp))
        if os.path.exists(cand):
            return cand
    return None


@app.route("/thumb/<int:rid>")
def thumb(rid):
    r = db.get(rid)
    if not r:
        abort(404)
    f = _thumb_file(r)
    if not f:
        abort(404)
    return send_file(f)


@app.route("/image/<int:rid>")
def image(rid):
    r = db.get(rid)
    if not r:
        abort(404)
    p = r["path"]
    heicish = (r["fmt"] or "").lower() in ("heic", "heif", "tiff", "tif")
    if os.path.exists(p) and not heicish:
        return send_file(p)
    # 原图不在/不可浏览 -> 回退缩略图
    f = _thumb_file(r)
    if f:
        return send_file(f)
    if os.path.exists(p):
        return send_file(p)
    abort(404)


# ———————————— 标注编辑器（页面在 annotate_page.py，窗口在 editor.py）————————————
_ANNOTATE_ACTIONS = ("copy", "save", "pin", "saveas", "done")
_ANNOTATE_TMP_KEEP_S = 7 * 24 * 3600   # 复制 / 钉图 / 存为文件的中间图留 7 天（钉着的图还要用它）


def _path_is_authorized(path: str) -> bool:
    """/annotate?path= 归属校验：只放行「本机应用自身能合法读到」的图，防越权读任意本机文件。
    合法来源二选一：① 在 config.DATA 下（快门/剪贴板刚落盘、可能还没来得及入库）；
    ② 库中已入库记录的原图/缩略图路径（与 pipeline.ingest 落库时的 os.path.abspath 形式对齐）。"""
    try:
        data_root = Path(config.DATA).resolve()
        resolved = Path(path).resolve()
        resolved.relative_to(data_root)
        return True
    except Exception:
        pass
    try:
        return db.path_is_known(os.path.abspath(path))
    except Exception:
        return False


def _annotate_path_arg():
    """取 ?path= 并做归属校验。先判授权再判存在：未授权一律 403，不泄露任意本机路径是否存在（code-review 09-03）。"""
    path = request.args.get("path", "")
    if not path or not _path_is_authorized(path):
        abort(403)
    if not os.path.isfile(path):
        abort(404)
    return path


@app.route("/annotate")
def annotate():
    """标注编辑器页。图片不再 base64 内嵌（长图会让页面几十 MB），由 /annotate/image 单独取。"""
    from flask import Response
    from urllib.parse import urlencode
    from . import annotate_page
    path = _annotate_path_arg()
    info = annotate_page.image_info(path)
    try:
        ver = int(os.path.getmtime(path))
    except OSError:
        ver = 0
    boot = {
        "path": path,
        "name": os.path.basename(path),
        "img": "/annotate/image?" + urlencode({"path": path, "v": ver}),
        "w": info["w"], "h": info["h"], "dpi": info["dpi"], "scale": info["scale"],
        "eid": request.args.get("eid", ""),
    }
    resp = Response(annotate_page.render(boot), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


_ANNOTATE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".heic", ".heif", ".gif", ".webp",
                        ".tif", ".tiff", ".bmp"}
_ANNOTATE_MAX_BYTES = 200 * 1024 * 1024   # 标注导出 PNG 上限（长图实测远低于此）


@app.route("/annotate/image")
def annotate_image():
    """标注页取原图：与 /annotate 同一授权校验。HEIC / HEIF 先转 PNG（WebKit 解码不稳）。
    只放行图片扩展名：DATA 下还有库文件 / 配置，授权校验按目录放行，不能借这里读走。"""
    from . import annotate_page
    if os.path.splitext(request.args.get("path", ""))[1].lower() not in _ANNOTATE_IMAGE_EXTS:
        abort(403)
    path = _annotate_path_arg()
    ext = os.path.splitext(path)[1].lower()
    if ext in (".heic", ".heif"):
        import io
        from .imageio import open_image
        img = open_image(path)
        if img is None:
            abort(415)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        buf.seek(0)
        return send_file(buf, mimetype="image/png", max_age=0)
    return send_file(path, mimetype=annotate_page.mime_for(path), max_age=0, conditional=True)


def _annotate_out_path(keep: bool) -> str:
    """存入图库（save / done）落 shots/；复制 / 钉图 / 存为文件只是中间产物，落 annotate-tmp/ 并顺手清掉旧的。"""
    import time as _time
    name = "annotated_%d.png" % int(_time.time() * 1000)
    if keep:
        d = os.path.join(str(config.DATA), "shots")
    else:
        d = os.path.join(str(config.DATA), "annotate-tmp")
        try:
            now = _time.time()
            for fn in os.listdir(d):
                fp = os.path.join(d, fn)
                if fn.startswith("annotated_") and now - os.path.getmtime(fp) > _ANNOTATE_TMP_KEEP_S:
                    os.remove(fp)
        except OSError:
            pass
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, name)


def _saveas_name(src_name: str) -> str:
    stem = os.path.splitext(os.path.basename(src_name or ""))[0].strip() or "截图"
    stem = stem.replace("/", "-").replace(":", "-")[:80]
    return stem + " 标注.png"


@app.route("/api/annotate-save", methods=["POST"])
def api_annotate_save():
    """收标注页导出的 PNG → 落盘 → 按 action 分发：
    copy 复制 / save 存入图库 / pin 钉到屏幕 / saveas 存为文件（原生保存面板）/ done 复制 + 存入图库 + 关窗。
    请求体：image/png 原始字节（参数走 query：action / eid / scale / name）；兼容旧版 JSON {action, data: dataURL}。"""
    import base64
    from werkzeug.exceptions import RequestEntityTooLarge
    from . import annotate_page
    too_large = (jsonify({"ok": False, "err": "too large"}), 413)
    if request.content_length is not None and request.content_length > _ANNOTATE_MAX_BYTES:
        return too_large
    # 分块上传（无 Content-Length）：最多读上限 + 1 字节，读满就是超了（不会无界读进内存）
    try:
        request.max_content_length = _ANNOTATE_MAX_BYTES + 1
    except Exception:
        pass
    if request.mimetype == "image/png":
        args = request.args
        try:
            raw = request.get_data(cache=False)
        except RequestEntityTooLarge:
            return too_large
        if len(raw) > _ANNOTATE_MAX_BYTES:
            return too_large
    else:
        try:
            body = request.get_data()                      # 先按上限读进缓存，再解析 JSON
        except RequestEntityTooLarge:
            return too_large
        if len(body) > _ANNOTATE_MAX_BYTES:
            return too_large
        args = request.get_json(silent=True) or {}
        if not isinstance(args, dict):
            args = {}
        data = str(args.get("data") or "")
        if "," in data:
            data = data.split(",", 1)[1]
        try:
            raw = base64.b64decode(data)
        except Exception:
            return jsonify({"ok": False, "err": "bad data"}), 400
    action = str(args.get("action") or "copy")
    eid = str(args.get("eid") or "")
    if action not in _ANNOTATE_ACTIONS:
        return jsonify({"ok": False, "err": "bad action"}), 400
    if not raw or not raw.startswith(annotate_page.PNG_SIG):
        return jsonify({"ok": False, "err": "bad data"}), 400
    raw = annotate_page.png_with_dpi(raw, args.get("scale"))
    out = _annotate_out_path(keep=action in ("save", "done"))
    try:
        with open(out, "wb") as f:
            f.write(raw)
    except Exception as e:
        return jsonify({"ok": False, "err": str(e)}), 500
    try:
        if action in ("copy", "done"):
            actions.copy_image(out)
        if action in ("save", "done") and HOOKS.get("ingest_file"):
            HOOKS["ingest_file"](out)
        if action == "pin":
            from . import pin
            pin.show(out)
        elif action == "saveas":
            if not HOOKS.get("annotate_saveas"):
                return jsonify({"ok": False, "err": "save panel unavailable"}), 501
            HOOKS["annotate_saveas"](out, eid or None, _saveas_name(str(args.get("name") or "")))
        elif action == "done":
            try:
                from . import overlay
                overlay.show("已复制 · 已存入图库")
            except Exception:
                pass
            if HOOKS.get("close_editor"):
                HOOKS["close_editor"](eid or None)
    except Exception as e:
        print("[shotbox] annotate-save action failed:", e, flush=True)
        return jsonify({"ok": False, "err": str(e)}), 500
    return jsonify({"ok": True, "action": action})


@app.route("/api/editor-close", methods=["POST"])
def api_editor_close():
    b = request.get_json(silent=True) or {}
    eid = b.get("eid") if isinstance(b, dict) else None
    if HOOKS.get("close_editor"):
        HOOKS["close_editor"](eid or None)
    return jsonify({"ok": True})


# ============ AI Personal Input Layer (loopback, bearer-scoped) ============
def _context_error(status, code, message):
    return jsonify({"ok": False, "error": {"code": code, "message": message}}), status


def _context_client(required_scope=None):
    # A browser-originated request is never a valid generic AI-plugin call. The
    # built-in Shotbox UI keeps using its existing private /api routes.
    origin = request.headers.get("Origin")
    if origin:
        allowed = {
            f"http://{config.WEB_HOST}:{config.WEB_PORT}",
            f"http://127.0.0.1:{config.WEB_PORT}",
            f"http://localhost:{config.WEB_PORT}",
        }
        if origin not in allowed:
            raise PermissionError("Untrusted request origin")
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    client = ai_context.authenticate(token.strip()) if scheme.lower() == "bearer" else None
    if not client:
        raise PermissionError("A valid bearer token is required")
    if required_scope:
        ai_context.require_scope(client, required_scope)
    return client


def _context_call(fn):
    try:
        return jsonify({"ok": True, **fn()})
    except PermissionError as exc:
        return _context_error(403, "forbidden", str(exc))
    except LookupError as exc:
        return _context_error(404, "not_found", str(exc))
    except (TypeError, ValueError) as exc:
        return _context_error(400, "invalid_request", str(exc))
    except RuntimeError as exc:
        return _context_error(409, "conflict", str(exc))


@app.route("/context/v1/manifest")
def context_manifest():
    return _context_call(lambda: ai_context.manifest(_context_client()))


@app.route("/context/v1/inbox")
def context_inbox():
    def operation():
        client = _context_client("context.inbox.read")
        return ai_context.inbox(
            client,
            cursor=request.args.get("cursor", 0, type=int) or 0,
            limit=request.args.get("limit", 50, type=int) or 50,
        )
    return _context_call(operation)


@app.route("/context/v1/search", methods=["POST"])
def context_search():
    def operation():
        client = _context_client("context.search")
        body = request.get_json(silent=True) or {}
        return ai_context.search(client, body.get("query", ""), body.get("limit", 25))
    return _context_call(operation)


@app.route("/context/v1/items/<item_type>/<int:item_id>")
def context_item(item_type, item_id):
    return _context_call(
        lambda: ai_context.get_item(_context_client("context.detail.read"), item_type, item_id)
    )


@app.route("/context/v1/operations", methods=["POST"])
def context_operation():
    def operation():
        client = _context_client("context.manage.apply")
        body = request.get_json(silent=True) or {}
        return ai_context.apply_management(
            client,
            target_type=body.get("target_type", ""),
            target_id=body.get("target_id", 0),
            action=body.get("action", ""),
            values=body.get("values") or {},
            event_cursor=body.get("event_cursor"),
            reason=body.get("reason", ""),
            automatic=bool(body.get("automatic")),
        )
    return _context_call(operation)


@app.route("/context/v1/operations/<int:operation_id>/undo", methods=["POST"])
def context_undo(operation_id):
    return _context_call(
        lambda: ai_context.undo_management(_context_client("context.manage.apply"), operation_id)
    )


@app.route("/health")
def health():
    from flask import Response
    return Response("ok", mimetype="text/plain")


@app.route("/")
def index():
    from flask import Response
    return Response(SPA_HTML, mimetype="text/html")


@app.route("/clipboard")
def clipboard_page():
    from flask import Response
    return Response(CLIPBOARD_HTML, mimetype="text/html")


@app.route("/palette")
def palette_page():
    from flask import Response
    return Response(PALETTE_HTML, mimetype="text/html")


def run_web(host=None, port=None):
    db.init()
    _cs.init()
    # 不用 app.run()：其内部 run_simple() 会无条件 srv.socket.set_inheritable(True)
    # （为支持 reloader，与 use_reloader 无关），导致监听 socket 被后续 os.posix_spawn
    # 出的热键助手继承。主进程一旦非正常退出（崩溃/强杀，未走 quit_app 的清理路径），
    # 助手会变孤儿并继续占着端口，新实例永久 bind 失败——退出后再也打不开。
    # make_server() 是 run_simple() 内部用的同一工厂函数，但不会碰 inheritable 标记，
    # socket 保持 Python 默认的 close-on-exec，助手进程不会继承它。
    from werkzeug.serving import make_server
    srv = make_server(host or config.WEB_HOST, port or config.WEB_PORT, app, threaded=True)
    srv.serve_forever()


_QP_THEME = """/* 令牌来自 /settings/tokens.css（页面头部的样式表链接引入）；下面只留旧变量名的别名和组件样式 */
:root{--bg:var(--content);--panel:var(--card);--line:var(--card-line);--mut:var(--tx2);--ac:var(--acc);--acl:var(--acc-ink);--acd:var(--acc-soft);--hover:var(--nav-hover)}
*{box-sizing:border-box;margin:0;padding:0}body{font:var(--fs-body)/1.45 var(--font);background:var(--bg);color:var(--tx);-webkit-font-smoothing:antialiased;cursor:default}
button{font:inherit;font-size:var(--fs-ctl);font-weight:500;cursor:default;border:0;background:var(--ctl);box-shadow:var(--ctl-shadow), inset 0 0 0 .5px var(--ctl-line);border-radius:var(--r-ctl);height:26px;padding:0 var(--s3);color:var(--tx)}
button:hover{filter:brightness(.98)}button.pri{background:var(--acc);color:var(--on-acc);box-shadow:var(--ctl-shadow)}button.pri:hover{background:var(--acc-hi);filter:none}
button.mini{height:22px;padding:0 var(--s2);font-size:var(--fs-sub)}input,textarea{font:inherit;border:0;border-radius:var(--r-ctl);padding:0 10px;height:28px;color:var(--tx);background:var(--ctl);box-shadow:var(--ctl-shadow), inset 0 0 0 .5px var(--ctl-line);width:100%}
textarea{height:auto;padding:var(--s2) 10px}input:focus,textarea:focus{outline:none;box-shadow:var(--focus), inset 0 0 0 .5px var(--acc)}::-webkit-scrollbar{width:9px}::-webkit-scrollbar-thumb{background:var(--sw-off);border-radius:6px}"""


CLIPBOARD_HTML = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>剪贴板 · 片段</title>
<meta name="color-scheme" content="light dark"><link rel="stylesheet" href="/settings/tokens.css"><style>""" + _QP_THEME + r"""
body{padding-top:28px}   /* 主窗口是透明标题栏：红绿灯压在页面顶部，留出一条 */
.wrap{max-width:1080px;margin:0 auto;padding:18px 22px}
.top{display:flex;align-items:center;gap:12px;margin-bottom:14px}.top h1{font-size:var(--fs-hero);font-weight:650}
.top .sp{flex:1}.top input{max-width:280px}
.hint{background:var(--acd);color:var(--acl);border-radius:10px;padding:9px 14px;margin-bottom:14px;font-size:12.5px;display:none}
.setbar{display:flex;align-items:center;gap:16px;flex-wrap:wrap;background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:10px 14px;margin-bottom:12px;font-size:13px}
.setbar .sp{flex:1}.setbar label{display:inline-flex;align-items:center;gap:5px;cursor:pointer}
.setbar .sw{font-weight:600}.setbar .exwrap{color:var(--mut);display:inline-flex;gap:12px;align-items:center;flex-wrap:wrap}
.setbar .exwrap label{color:var(--tx)}.setbar input[type=checkbox]{width:auto;accent-color:var(--ac)}
.pill{background:var(--acd);color:var(--acl);border-radius:7px;padding:3px 9px;font-size:12px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}
.col h2{font-size:13px;color:var(--mut);font-weight:600;margin-bottom:9px;display:flex;align-items:center;gap:8px}
.col h2 .sp{flex:1}
.list{display:flex;flex-direction:column;gap:8px}
.it{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:11px 13px;box-shadow:0 0 0 .5px var(--card-line), var(--card-shadow)}
.it .txt{font-size:var(--fs-body);white-space:pre-wrap;word-break:break-word;max-height:66px;overflow:hidden}
.it .ttl{font-weight:600;font-size:13px;margin-bottom:2px}
.it .sub{color:var(--mut);font-size:11px;margin-top:5px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.it .acts{display:none;gap:6px;margin-top:9px;flex-wrap:wrap}.it:hover .acts{display:flex}
.tag{background:var(--acd);color:var(--acl);border-radius:5px;padding:1px 6px;font-size:11px}
.acts2{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.achip{display:inline-flex;align-items:center;gap:5px;background:var(--acd);color:var(--acl);border:none;border-radius:7px;padding:3px 9px;font-size:12px;cursor:pointer}
.achip:hover{background:var(--ac);color:var(--on-acc)}
.swatch{width:13px;height:13px;border-radius:3px;border:1px solid var(--card-line);display:inline-block}
.empty{color:var(--mut);font-size:13px;padding:20px;text-align:center}
.mask{position:fixed;inset:0;background:var(--scrim);display:none;align-items:center;justify-content:center;z-index:9}
.dlg{background:var(--sheet-bg);border-radius:var(--s3);padding:var(--s5);width:min(520px,92vw);box-shadow:0 20px 60px var(--scrim), 0 0 0 .5px var(--card-line)}
.dlg h3{font-size:15px;margin-bottom:12px}.dlg .row{margin-bottom:10px}.dlg label{font-size:12px;color:var(--mut);display:block;margin-bottom:4px}
.dlg textarea{min-height:120px;resize:vertical;font-family:ui-monospace,Menlo,monospace}
.dlg .btns{display:flex;gap:8px;justify-content:flex-end;margin-top:6px}.dlg .btns .sp{flex:1}
.ph{font-size:11px;color:var(--mut);margin-top:4px}
</style></head><body>
<div class="wrap">
  <div class="top"><h1>剪贴板 · 片段</h1><div class="sp"></div>
    <input id="q" placeholder="搜索历史和片段…"><button class="pri" onclick="newSnip()">+ 新建片段</button></div>
  <div class="setbar">
    <label class="sw"><input type="checkbox" id="en" onchange="saveEn()"> 捕获复制的文本</label>
    <span class="exwrap">排除敏感：
      <label><input type="checkbox" data-ex="password" onchange="saveEx()"> 密码/密钥</label>
      <label><input type="checkbox" data-ex="otp" onchange="saveEx()"> 验证码</label>
      <label><input type="checkbox" data-ex="card" onchange="saveEx()"> 银行卡</label></span>
    <span class="sp"></span><span class="pill">⌃⌘; 唤起快速粘贴面板</span></div>
  <div class="hint" id="hint">开启后你复制的文本会自动进历史（敏感内容默认排除、不入库）。片段库现在就能用。</div>
  <div class="cols">
    <div class="col"><h2>剪贴板历史 <span class="sp"></span><button class="mini" onclick="clearClips()">清空</button></h2><div class="list" id="clips"></div></div>
    <div class="col"><h2>我的片段 <span id="snn" style="color:var(--ac)"></span></h2><div class="list" id="snips"></div></div>
  </div>
</div>
<div class="mask" id="mask"><div class="dlg">
  <h3 id="dtitle">编辑片段</h3>
  <div class="row"><label>标题</label><input id="f_title" placeholder="给片段起个名"></div>
  <div class="row"><label>正文</label><textarea id="f_body" placeholder="片段内容…支持占位符"></textarea>
    <div class="ph">占位符：<b>{date}</b> 今天 · <b>{time}</b> 现在 · <b>{datetime}</b> · <b>{clipboard}</b> 当前剪贴板</div></div>
  <div class="row" style="display:flex;gap:10px"><div style="flex:1"><label>分组</label><input id="f_folder" placeholder="如：邮件"></div>
    <div style="flex:1"><label>关键词（搜索用）</label><input id="f_keyword"></div></div>
  <div class="row"><label>独立快捷键（绑定后，任何地方按下直接粘这个片段）</label>
    <style>#mask .hkmod{min-width:30px;height:28px;padding:0 9px;font-size:14px;line-height:1;color:var(--tx);cursor:default}#mask .hkmod.on{background:var(--acd);color:var(--acl)}</style>
    <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap">
      <button type="button" class="hkmod" data-m="4096">⌃</button>
      <button type="button" class="hkmod" data-m="2048">⌥</button>
      <button type="button" class="hkmod" data-m="512">⇧</button>
      <button type="button" class="hkmod" data-m="256">⌘</button>
      <select id="f_hkkey" style="background:var(--ctl);border:0;color:var(--tx);border-radius:var(--r-ctl);padding:0 8px;height:28px;font-size:var(--fs-body)"></select>
      <button type="button" onclick="clearHk()" style="font-size:12px">清除</button>
      <span style="font-size:11px;color:var(--mut)">勾修饰键 + 选主键</span>
    </div></div>
  <div class="btns"><button onclick="delSnip()" style="color:var(--danger)" id="delbtn">删除</button><div class="sp"></div>
    <button onclick="closeDlg()">取消</button><button class="pri" onclick="saveSnip()">保存</button></div>
</div></div>
<div class="mask" id="cmask"><div class="dlg" style="width:min(360px,90vw)">
  <div id="cmsg" style="font-size:14px;line-height:1.6;margin-bottom:16px"></div>
  <div class="btns"><div class="sp"></div><button onclick="_creply(false)">取消</button><button class="pri" id="cok" onclick="_creply(true)">确定</button></div>
</div></div>
<script>
var api=(u,m,b)=>fetch(u,{method:m||'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined}).then(r=>r.json());
var esc=s=>(s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
var _cres=null;  // WKWebView 不弹原生 confirm()，自建覆盖层替代（同源坑见 mac-app-pitfalls）
function confirmDlg(msg,danger){document.getElementById('cmsg').textContent=msg;document.getElementById('cok').style.color=danger?'var(--danger)':'';document.getElementById('cmask').style.display='flex';return new Promise(r=>{_cres=r;});}
function _creply(v){document.getElementById('cmask').style.display='none';if(_cres){_cres(v);_cres=null;}}
function actChips(it){
  var es=(it.ent_actions||[]);if(!es.length)return '';
  var h=es.map(e=>e.actions.map(a=>`<button class="achip" onclick='doAct(${JSON.stringify(a.kind)},${JSON.stringify(a.value)})'>${e.swatch?('<span class=\"swatch\" style=\"background:'+esc(e.swatch)+'\"></span>'):''}${esc(a.label)}</button>`).join('')).join('');
  return '<div class="acts2">'+h+'</div>';
}
async function doAct(kind,value){await api('/api/qp/action','POST',{kind:kind,value:value});}
var editing=null;
function toast(t){}
async function load(){
  var q=document.getElementById('q').value.trim();
  var d=await api('/api/qp/data?q='+encodeURIComponent(q));
  var s=await api('/api/settings');
  document.getElementById('en').checked=!!s.clipboard_text_enabled;
  document.getElementById('hint').style.display=s.clipboard_text_enabled?'none':'block';
  var ex=s.clipboard_exclusions||{};
  document.querySelectorAll('[data-ex]').forEach(el=>{el.checked=ex[el.dataset.ex]!==false;});
  document.getElementById('snn').textContent=d.snippets.length?('· '+d.snippets.length):'';
  // clips
  var ch=d.clips.map(c=>`<div class="it"><div class="txt">${esc(c.preview||c.content)}</div>
    <div class="sub">${c.pinned?'<span class="tag">置顶</span>':''}${c.app_name?esc(c.app_name):''}<span>${(c.created_at||'').slice(5,16).replace('T',' ')}</span></div>
    ${actChips(c)}
    <div class="acts"><button class="mini pri" onclick="copyClip(${c.id})">复制</button>
      <button class="mini" onclick="promote(${c.id},this)">★ 存为片段</button>
      <button class="mini" onclick="pinClip(${c.id},${c.pinned?0:1})">${c.pinned?'取消置顶':'置顶'}</button>
      <button class="mini" onclick="delClip(${c.id})" style="color:var(--danger)">删除</button></div></div>`).join('');
  document.getElementById('clips').innerHTML=ch||'<div class="empty">还没有剪贴板历史。开启文本捕获后，复制的文本会出现在这里。</div>';
  // snippets
  var sh=d.snippets.map(s=>`<div class="it"><div class="ttl">${s.hk_label?'<span style="display:inline-block;background:var(--ac);color:var(--on-acc);font-size:var(--fs-foot);font-weight:600;padding:1px 6px;border-radius:5px;margin-right:6px;vertical-align:1px">'+esc(s.hk_label)+'</span>':''}${esc(s.title)}</div><div class="txt">${esc(s.body)}</div>
    <div class="sub">${s.hk_label?'':(s.pinned?'<span class="tag">置顶</span>':'')}${s.folder?'<span class="tag">'+esc(s.folder)+'</span>':''}${s.used_count?('用过 '+s.used_count+' 次'):''}</div>
    ${actChips(s)}
    <div class="acts"><button class="mini pri" onclick="copySnip(${s.id})">复制</button>
      <button class="mini" onclick='editSnip(${JSON.stringify(s)})'>编辑</button>
      <button class="mini" onclick="pinSnip(${s.id},${s.pinned?0:1})">${s.pinned?'取消置顶':'置顶'}</button></div></div>`).join('');
  document.getElementById('snips').innerHTML=sh||'<div class="empty">还没有片段。点右上「新建片段」，或把左边历史项「存为片段」。</div>';
}
async function saveEn(){await api('/api/settings','POST',{clipboard_text_enabled:document.getElementById('en').checked});load();}
async function saveEx(){var ex={};document.querySelectorAll('[data-ex]').forEach(el=>ex[el.dataset.ex]=el.checked);await api('/api/settings','POST',{clipboard_exclusions:ex});}
async function copyClip(id){await api('/api/qp/copy','POST',{kind:'clip',id});}
async function copySnip(id){await api('/api/qp/copy','POST',{kind:'snippet',id});}
async function promote(id){await api('/api/clip/'+id+'/promote','POST',{});load();}
async function pinClip(id,on){await api('/api/clip/'+id+'/pin','POST',{on:!!on});load();}
async function delClip(id){await api('/api/clip/'+id+'/delete','POST',{});load();}
async function clearClips(){if(await confirmDlg('清空未置顶的剪贴板历史？')){await api('/api/clips/clear','POST',{});load();}}
async function pinSnip(id,on){await api('/api/snippet/'+id,'POST',{pinned:on});load();}
function newSnip(){editing=null;document.getElementById('dtitle').textContent='新建片段';document.getElementById('delbtn').style.display='none';['title','body','folder','keyword'].forEach(k=>document.getElementById('f_'+k).value='');clearHk();document.getElementById('mask').style.display='flex';document.getElementById('f_title').focus();}
function editSnip(s){editing=s.id;document.getElementById('dtitle').textContent='编辑片段';document.getElementById('delbtn').style.display='';document.getElementById('f_title').value=s.title||'';document.getElementById('f_body').value=s.body||'';document.getElementById('f_folder').value=s.folder||'';document.getElementById('f_keyword').value=s.keyword||'';setHk(s.hk_keycode||0,s.hk_mask||0);document.getElementById('mask').style.display='flex';}
function closeDlg(){document.getElementById('mask').style.display='none';}
async function saveSnip(){var b={title:document.getElementById('f_title').value,body:document.getElementById('f_body').value,folder:document.getElementById('f_folder').value,keyword:document.getElementById('f_keyword').value};var hk=readHk();if(hk.mask>0||editing){b.hk_keycode=hk.keyCode;b.hk_mask=hk.mask;b.hk_label=hk.label;}if(!b.body.trim()){document.getElementById('f_body').focus();return;}if(editing){await api('/api/snippet/'+editing,'POST',b);}else{await api('/api/snippet','POST',b);}closeDlg();load();}
async function delSnip(){if(editing&&await confirmDlg('删除这个片段？',true)){await api('/api/snippet/'+editing+'/delete','POST',{});closeDlg();load();}}
var CBHKKEYS=[{kc:18,l:'1'},{kc:19,l:'2'},{kc:20,l:'3'},{kc:21,l:'4'},{kc:23,l:'5'},{kc:22,l:'6'},{kc:26,l:'7'},{kc:28,l:'8'},{kc:25,l:'9'},{kc:29,l:'0'},{kc:0,l:'A'},{kc:11,l:'B'},{kc:8,l:'C'},{kc:2,l:'D'},{kc:14,l:'E'},{kc:3,l:'F'},{kc:5,l:'G'},{kc:4,l:'H'},{kc:34,l:'I'},{kc:38,l:'J'},{kc:40,l:'K'},{kc:37,l:'L'},{kc:46,l:'M'},{kc:45,l:'N'},{kc:31,l:'O'},{kc:35,l:'P'},{kc:12,l:'Q'},{kc:15,l:'R'},{kc:1,l:'S'},{kc:17,l:'T'},{kc:32,l:'U'},{kc:9,l:'V'},{kc:13,l:'W'},{kc:7,l:'X'},{kc:16,l:'Y'},{kc:6,l:'Z'},{kc:41,l:';'},{kc:39,l:"'"},{kc:43,l:','},{kc:47,l:'.'},{kc:44,l:'/'},{kc:50,l:'`'},{kc:27,l:'-'},{kc:24,l:'='},{kc:33,l:'['},{kc:30,l:']'},{kc:42,l:'\\'},{kc:49,l:'Space'},{kc:122,l:'F1'},{kc:120,l:'F2'},{kc:99,l:'F3'},{kc:118,l:'F4'},{kc:96,l:'F5'},{kc:97,l:'F6'},{kc:98,l:'F7'},{kc:100,l:'F8'},{kc:101,l:'F9'},{kc:109,l:'F10'},{kc:103,l:'F11'},{kc:111,l:'F12'}];
function initHk(){var sel=document.getElementById('f_hkkey');if(!sel||sel.options.length)return;sel.innerHTML=CBHKKEYS.map(k=>'<option value="'+k.kc+'">'+k.l+'</option>').join('');sel.value='14';document.querySelectorAll('#mask .hkmod').forEach(b=>b.onclick=()=>b.classList.toggle('on'));}
function clearHk(){document.querySelectorAll('#mask .hkmod').forEach(b=>b.classList.remove('on'));var sel=document.getElementById('f_hkkey');if(sel)sel.value='14';}
function setHk(keycode,mask){document.querySelectorAll('#mask .hkmod').forEach(b=>b.classList.toggle('on',(mask&+b.dataset.m)!==0));var sel=document.getElementById('f_hkkey');if(sel&&keycode)sel.value=keycode;}
function readHk(){var mask=0,mods='';document.querySelectorAll('#mask .hkmod.on').forEach(b=>mask+=+b.dataset.m);if(mask&4096)mods+='⌃';if(mask&2048)mods+='⌥';if(mask&512)mods+='⇧';if(mask&256)mods+='⌘';var sel=document.getElementById('f_hkkey');var kc=sel?+sel.value:0;var kl=(CBHKKEYS.find(k=>k.kc===kc)||{l:''}).l;if(mask===0)return{keyCode:0,mask:0,label:''};return{keyCode:kc,mask:mask,label:mods+kl};}
document.getElementById('q').addEventListener('input',()=>{clearTimeout(window._t);window._t=setTimeout(load,180);});
document.getElementById('mask').addEventListener('click',e=>{if(e.target.id==='mask')closeDlg();});
document.getElementById('cmask').addEventListener('click',e=>{if(e.target.id==='cmask')_creply(false);});
initHk();load();setInterval(()=>{if(document.getElementById('mask').style.display!=='flex')load();},2500);
</script></body></html>"""


PALETTE_HTML = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><title>快速粘贴</title>
<meta name="color-scheme" content="light dark"><link rel="stylesheet" href="/settings/tokens.css"><style>""" + _QP_THEME + r"""
html,body{background:transparent}body{padding:0}
/* 底部卡片墙：贴屏幕底、横向卡片、向上滑入 */
.pal{width:100%;height:100vh;display:flex;flex-direction:column;justify-content:flex-end;animation:palin .18s cubic-bezier(.2,.8,.2,1)}
@keyframes palin{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:0 24px 70px var(--scrim), 0 8px 24px var(--scrim), 0 0 0 .5px var(--card-line);overflow:hidden}
.search{padding:10px 14px;border-bottom:1px solid var(--line)}
.search input{width:100%;border:none;background:transparent;color:var(--tx);font-size:15px;padding:3px 2px;outline:none}
.cards{display:flex;gap:10px;overflow-x:auto;overflow-y:hidden;padding:12px 13px}
.card{flex:0 0 188px;height:112px;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:9px 11px;cursor:pointer;position:relative;display:flex;flex-direction:column}
.card.sel{border-color:var(--ac);box-shadow:0 0 0 2px var(--ac) inset}
.card .num{position:absolute;top:7px;right:8px;width:17px;height:17px;border-radius:4px;background:var(--hover);color:var(--mut);font-size:10px;display:flex;align-items:center;justify-content:center}
.card.sel .num{background:var(--ac);color:var(--on-acc)}
.card .t{font-weight:600;font-size:12.5px;margin:0 22px 4px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .p{color:var(--mut);font-size:11px;line-height:1.42;flex:1;overflow:hidden;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical}
.card .b{margin-top:5px;font-size:10px;color:var(--mut);display:flex;gap:6px;align-items:center}
.card .hk{background:var(--ac);color:var(--on-acc);font-size:9px;font-weight:600;padding:0 4px;border-radius:3px}
.foot{padding:6px 14px;border-top:1px solid var(--line);color:var(--mut);font-size:10.5px;display:flex;gap:13px}
.empty{padding:26px;text-align:center;color:var(--mut);font-size:13px}
</style></head><body>
<div class="pal"><div class="panel">
<div class="search"><input id="q" placeholder="搜片段 / 剪贴板历史… ← → 选，回车 / 1-9 粘贴，Esc 关" autocomplete="off"></div>
<div class="cards" id="list"></div>
<div class="foot"><span>← → 选择</span><span>⏎ 粘贴</span><span>1-9 直贴</span><span>Esc 关闭</span></div>
</div></div>
<script>
var api=(u,m,b)=>fetch(u,{method:m||'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined}).then(r=>r.json());
var esc=s=>(s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
var rows=[],sel=0;
async function load(){
  var q=document.getElementById('q').value.trim();
  var d=await api('/api/qp/data?q='+encodeURIComponent(q));
  rows=d.snippets.map(s=>({kind:'snippet',id:s.id,t:s.title,p:s.body,tag:'片段',hk:s.hk_label}))
    .concat(d.clips.map(c=>({kind:'clip',id:c.id,t:(c.preview||c.content||'').slice(0,60),p:c.app_name||'',tag:'历史'})));
  sel=0;render();
}
function render(){
  var h=document.getElementById('list');
  if(!rows.length){h.innerHTML='<div class="empty">没有匹配。开启剪贴板捕获、或先建几个片段。</div>';return;}
  h.innerHTML=rows.map((r,i)=>`<div class="card ${i===sel?'sel':''}" onclick="pick(${i})" onmouseenter="sel=${i};hl()">
    <div class="num">${i<9?(i+1):'·'}</div>
    <div class="t">${esc(r.t)}</div><div class="p">${esc(r.p)}</div>
    <div class="b"><span>${r.tag}</span>${r.hk?'<span class="hk">'+esc(r.hk)+'</span>':''}</div></div>`).join('');
  var s=h.querySelector('.card.sel');if(s)s.scrollIntoView({inline:'nearest',block:'nearest'});
}
function hl(){document.querySelectorAll('.card').forEach((e,i)=>e.classList.toggle('sel',i===sel));var s=document.querySelector('.card.sel');if(s)s.scrollIntoView({inline:'nearest',block:'nearest'});}
async function paste(i){var r=rows[i];if(!r)return;await api('/api/qp/paste','POST',{kind:r.kind,id:r.id});}
function pick(i){paste(i);}
document.getElementById('q').addEventListener('input',()=>{clearTimeout(window._t);window._t=setTimeout(load,120);});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){api('/api/qp/close','POST',{});return;}
  if(e.key==='ArrowRight'||e.key==='ArrowDown'){e.preventDefault();sel=Math.min(sel+1,rows.length-1);hl();return;}
  if(e.key==='ArrowLeft'||e.key==='ArrowUp'){e.preventDefault();sel=Math.max(sel-1,0);hl();return;}
  if(e.key==='Enter'){e.preventDefault();paste(sel);return;}
  if(e.key>='1'&&e.key<='9'){var n=+e.key-1;if(n<rows.length){e.preventDefault();paste(n);}return;}
});
window.addEventListener('focus',()=>document.getElementById('q').focus());
document.getElementById('q').focus();load();
</script></body></html>"""


SPA_HTML = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Shotbox</title>
<link rel="stylesheet" href="/settings/tokens.css">
<style>
*{box-sizing:border-box;-webkit-user-select:none;user-select:none}
html,body{margin:0;height:100%;background:var(--content);color:var(--tx);font:var(--fs-body)/1.45 var(--font);overflow:hidden;-webkit-font-smoothing:antialiased;cursor:default}
#app{display:grid;grid-template-columns:var(--side-w) 1fr;height:100vh}
.side{background:var(--side);border-right:.5px solid var(--side-line);display:flex;flex-direction:column;overflow:hidden;padding-top:46px}
.navs{flex:1;overflow:auto;padding:0 var(--s2) var(--s2)}
.sec{color:var(--tx3);font-size:var(--fs-foot);font-weight:600;padding:var(--s3) var(--s2) var(--s1)}
.nav{display:flex;justify-content:space-between;align-items:center;height:28px;padding:0 var(--s2);border-radius:var(--r-ctl);color:var(--tx);font-size:var(--fs-body)}
.nav:hover{background:var(--nav-hover)}
.nav.on{background:var(--nav-on);color:var(--nav-on-tx);font-weight:600}
.nav .n{color:var(--tx3);font-size:var(--fs-foot);font-feature-settings:"tnum"}
.nav.on .n{color:var(--nav-on-tx)}
.sidebtns{padding:var(--s3);border-top:.5px solid var(--side-line);display:flex;gap:var(--s2)}
.sidebtns button{flex:1}
button{height:26px;padding:0 var(--s3);border-radius:var(--r-ctl);border:0;background:var(--ctl);box-shadow:var(--ctl-shadow), inset 0 0 0 .5px var(--ctl-line);font-size:var(--fs-ctl);font-weight:500;white-space:nowrap;color:var(--tx);font-family:inherit}
button:hover{filter:brightness(.98)}
button:focus-visible{outline:none;box-shadow:var(--focus), inset 0 0 0 .5px var(--ctl-line)}
button.pri{background:var(--acc);color:var(--on-acc);box-shadow:var(--ctl-shadow)}
button.pri:hover{background:var(--acc-hi);filter:none}
button.danger{color:var(--danger);background:transparent;box-shadow:inset 0 0 0 .5px var(--danger-line)}
button.danger:hover{background:var(--danger-soft);filter:none}
button.icon{width:26px;padding:0;font-size:16px;line-height:1}
.main{display:flex;flex-direction:column;overflow:hidden}
.top{display:flex;gap:var(--s3);align-items:center;padding:var(--s3) var(--s5);padding-top:var(--s3)}
.search{flex:1;position:relative}
.search input{width:100%;height:32px;background:var(--ctl);border:0;color:var(--tx);box-shadow:var(--ctl-shadow), inset 0 0 0 .5px var(--ctl-line);border-radius:var(--r-ctl);padding:0 var(--s3) 0 32px;font:inherit;font-size:var(--fs-body);outline:none;-webkit-user-select:text;user-select:text}
.search input::placeholder{color:var(--tx3)}
.search input:focus{box-shadow:var(--focus), inset 0 0 0 .5px var(--acc)}
.search svg{position:absolute;left:var(--s3);top:9px;color:var(--tx3)}
.seg{display:inline-flex;background:var(--seg-bg);border-radius:var(--r-ctl);padding:2px;gap:2px}
.seg button{height:22px;padding:0 var(--s3);border-radius:5px;background:transparent;box-shadow:none;font-weight:400}
.seg button.on{background:var(--seg-on);box-shadow:var(--ctl-shadow);font-weight:550}
.count{color:var(--tx2);font-size:var(--fs-sub);padding:0 var(--s5) var(--s1)}
.grid{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;padding:var(--s2) var(--s5) var(--s6)}
.gridcols{column-width:232px;column-gap:var(--s4)}
.card{background:var(--card);border-radius:var(--r-card);overflow:hidden;cursor:default;position:relative;box-shadow:0 0 0 .5px var(--card-line), var(--card-shadow);break-inside:avoid;display:inline-block;width:100%;margin:0 0 var(--s4);vertical-align:top;transition:box-shadow .14s}
.card:hover{box-shadow:0 0 0 1px var(--acc), var(--card-shadow)}
.card.sel{box-shadow:0 0 0 2px var(--acc)}
.card.kf{box-shadow:var(--focus), 0 0 0 1.5px var(--acc)}
.card .cdel{position:absolute;top:var(--s2);right:var(--s2);width:28px;height:28px;border-radius:var(--r-ctl);border:none;padding:0;background:var(--overlay);color:var(--on-overlay);box-shadow:none;display:flex;align-items:center;justify-content:center;opacity:0;transition:opacity .12s;z-index:2}
.card:hover .cdel{opacity:1}
.card .cdel:hover{background:var(--danger-fill)}
.selmode .card .cdel{display:none}
.cmenu{position:fixed;z-index:60;min-width:180px;background:var(--sheet-bg);border-radius:var(--s3);padding:var(--s1);box-shadow:0 10px 30px var(--scrim), 0 0 0 .5px var(--card-line);display:none}
.cmenu.show{display:block}
.cmenu button{display:flex;justify-content:space-between;gap:var(--s5);width:100%;height:28px;text-align:left;background:transparent;box-shadow:none;border-radius:6px;padding:0 var(--s2);font-size:var(--fs-body);font-weight:400;color:var(--tx)}
.cmenu button:hover{background:var(--nav-hover);filter:none}
.cmenu button.danger{color:var(--danger)}
.cmenu button kbd{font:inherit;color:var(--tx3);font-size:var(--fs-ctl)}
.cmenu hr{border:none;border-top:.5px solid var(--sep);margin:var(--s1) 2px}
.sheet .hd .hdacts{display:flex;gap:var(--s2);align-items:center}
.toast .tundo{margin-left:var(--s3);background:transparent;box-shadow:none;border:none;color:var(--acc-ink);font-weight:600;padding:0;font-size:inherit;height:auto}
.card .thumb{position:relative;width:100%;background:var(--thumb-bg);overflow:hidden;display:block}
.card .th{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:center top;display:block}
.grid .daysep{column-span:all;font-size:var(--fs-title);font-weight:650;color:var(--tx);padding:var(--s4) 2px var(--s2)}
.grid .daysep .n{color:var(--tx2);font-weight:400;font-size:var(--fs-sub);margin-left:var(--s2)}
.grid .daysep:first-child{padding-top:2px}
#gridSentinel{column-span:all;height:1px}
.card .meta{padding:var(--s2) var(--s3) var(--s3)}
.card .t{font-weight:600;font-size:var(--fs-body);margin:0 0 var(--s1);line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.card .sub{color:var(--tx2);font-size:var(--fs-foot);display:flex;gap:var(--s2);white-space:nowrap;overflow:hidden}
.badge{position:absolute;top:var(--s2);left:var(--s2);background:var(--overlay);color:var(--on-overlay);font-size:var(--fs-foot);line-height:18px;padding:0 var(--s2);border-radius:var(--r-key)}
.chk{position:absolute;top:var(--s2);right:var(--s2);width:20px;height:20px;border-radius:50%;border:2px solid var(--on-overlay);background:var(--overlay);display:none;align-items:center;justify-content:center;font-size:12px;color:var(--on-overlay)}
.selmode .chk{display:flex}
.card.sel .chk{background:var(--acc);border-color:var(--on-overlay)}
.empty{grid-column:1/-1;text-align:center;color:var(--tx2);padding:96px var(--s5) var(--s5)}
.empty svg{width:32px;height:32px;stroke:var(--tx3);fill:none;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}
.empty .lbl{margin-top:var(--s3);font-size:var(--fs-title);font-weight:650;color:var(--tx)}
.empty .sub{max-width:340px;margin:var(--s1) auto 0;font-size:var(--fs-body);line-height:1.6;text-wrap:pretty}
.empty .eact{margin-top:var(--s4);display:flex;gap:var(--s2);justify-content:center}
.empty .foot{margin-top:var(--s3);font-size:var(--fs-sub);color:var(--tx3)}
.keys{display:inline-flex;gap:3px;vertical-align:-6px;margin:0 2px}
.key{min-width:22px;height:22px;padding:0 5px;border-radius:var(--r-key);display:inline-flex;align-items:center;justify-content:center;font-size:var(--fs-ctl);font-weight:500;color:var(--tx);background:linear-gradient(var(--key-top),var(--key-bot));box-shadow:inset 0 0 0 .5px var(--key-line), 0 1px 0 var(--key-drop);font-feature-settings:"tnum"}
.selbar{position:fixed;left:calc(50% + var(--side-w) / 2);bottom:var(--s5);transform:translateX(-50%);background:var(--sheet-bg);border-radius:var(--s3);padding:var(--s2) var(--s3);display:none;gap:var(--s2);align-items:center;box-shadow:0 8px 28px var(--scrim), 0 0 0 .5px var(--card-line);z-index:40}
.selbar.show{display:flex}
.modal{position:fixed;inset:0;background:var(--scrim);display:none;align-items:center;justify-content:center;z-index:50;padding:var(--s8)}
.modal.show{display:flex}
.sheet{background:var(--sheet-bg);border-radius:var(--s3);box-shadow:0 18px 50px var(--scrim), 0 0 0 .5px var(--card-line);max-width:1040px;width:100%;max-height:90vh;overflow:hidden;display:flex;flex-direction:column}
.sheet .hd{display:flex;align-items:center;gap:var(--s3);padding:var(--s3) var(--s4);border-bottom:.5px solid var(--sep)}
.sheet .hd b{font-size:var(--fs-title);font-weight:650;flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hdnav{display:flex;gap:var(--s1)}
.dpos{color:var(--tx3);font-size:var(--fs-sub);font-feature-settings:"tnum"}
.dbody{display:grid;grid-template-columns:1.5fr 1fr;gap:0;overflow:hidden;flex:1}
.dimg{padding:var(--s5);overflow:auto;background:var(--code-bg);display:flex;align-items:flex-start;justify-content:center}
.dimg img{max-width:100%;border-radius:var(--r-card);box-shadow:0 0 0 .5px var(--card-line)}
.dside{padding:var(--s5);overflow:auto}
.kv{margin:0 0 var(--s2);font-size:var(--fs-body)}.kv b{color:var(--tx2);font-weight:400;display:inline-block;min-width:64px}
.tag{background:var(--acc-soft);color:var(--acc-ink);font-size:var(--fs-foot);line-height:18px;padding:0 7px;border-radius:9px;margin-right:var(--s1);display:inline-block}
.ocr{white-space:pre-wrap;background:var(--code-bg);color:var(--code-tx);border-radius:var(--r-ctl);padding:var(--s3);max-height:38vh;overflow:auto;font:var(--fs-ctl)/1.6 var(--mono);-webkit-user-select:text;user-select:text;margin-top:6px}
.acts{display:flex;flex-direction:column;gap:1px;margin:var(--s4) 0;background:var(--card);border-radius:var(--r-card);padding:var(--s1);box-shadow:0 0 0 .5px var(--card-line), var(--card-shadow)}
.acts button{display:flex;align-items:center;width:100%;height:30px;text-align:left;background:transparent;box-shadow:none;border-radius:6px;padding:0 var(--s2);font-size:var(--fs-body);font-weight:400}
.acts button:hover{background:var(--nav-hover);filter:none}
.acts button.pri{color:var(--acc-ink);font-weight:600}.acts button.pri:hover{background:var(--acc-soft)}
.acts .sep{height:.5px;background:var(--sep);margin:var(--s1) var(--s2)}
.entrow{display:flex;align-items:center;gap:var(--s2);padding:5px 0;border-bottom:.5px solid var(--sep)}
.entrow .ev{flex:1;font:var(--fs-ctl)/1.5 var(--mono);color:var(--tx);-webkit-user-select:text;user-select:text;word-break:break-all}
.entrow button{height:22px;padding:0 var(--s2);font-size:var(--fs-foot)}
.chips{display:inline-flex;flex-wrap:wrap;gap:6px;margin:2px 0 4px;vertical-align:middle}
.kv small{color:var(--tx3);font-size:var(--fs-foot);margin-left:var(--s2)}
.ctx small{color:var(--tx3);font-size:var(--fs-foot);margin-left:6px}
.x{color:var(--tx2);font-size:var(--fs-ctl);-webkit-user-select:text;user-select:text;word-break:break-all}
.toast{position:fixed;bottom:var(--s5);left:calc(50% + var(--side-w) / 2);transform:translateX(-50%);background:var(--toast-bg);color:var(--toast-tx);padding:var(--s2) var(--s4);border-radius:var(--s2);font-size:var(--fs-body);opacity:0;transition:opacity .2s;z-index:80}
.toast.show{opacity:1}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:var(--sw-off);border-radius:6px}button:disabled{opacity:.4;pointer-events:none}
.viewbar{display:none;gap:var(--s2);align-items:center;margin:0 var(--s5) var(--s3);padding:var(--s3) var(--s4);background:var(--card);border-radius:var(--r-card);box-shadow:0 0 0 .5px var(--card-line), var(--card-shadow);font-size:var(--fs-body);line-height:1.5;flex-wrap:wrap}
.viewbar .vtx{flex:1;min-width:220px;color:var(--tx2)}
.selbar .selcount{color:var(--tx2);font-size:var(--fs-ctl)}
.cdlg{max-width:360px;padding:var(--s5) 22px}
.cmsg{font-size:var(--fs-title);line-height:1.6;margin-bottom:var(--s4)}
.cbtns{display:flex;justify-content:flex-end;gap:var(--s2)}
.entlbl{color:var(--tx2);font-size:var(--fs-ctl);margin:var(--s3) 0 var(--s1)}
.ocrhd{display:flex;align-items:center;justify-content:space-between;margin:var(--s3) 0 var(--s1)}
.ocrhd span{color:var(--tx2);font-size:var(--fs-ctl)}
.swatch{display:inline-block;width:11px;height:11px;border-radius:3px;border:.5px solid var(--card-line);vertical-align:-1px;margin-right:var(--s2)}
</style></head><body>
<div id="app">
  <div class="side">
    <div class="navs" id="navs"></div>
    <div class="sidebtns">
      <button id="btnAI" title="连接 AI，让它自动整理今天的截图与收藏">连接 AI</button>
      <button id="btnSet">设置</button>
    </div>
  </div>
  <div class="main">
    <div class="top">
      <div class="search">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4-4"/></svg>
        <input id="q" placeholder="搜标题、图里的文字、来源 App">
      </div>
      <div class="seg" id="sortSeg">
        <button data-sort="new" class="on">最新</button>
        <button data-sort="old">最早</button>
      </div>
      <button id="btnSelect">选择</button>
    </div>
    <div class="count" id="count"></div>
    <div class="grid" id="grid"></div>
  </div>
</div>
<div class="selbar" id="selbar">
  <span id="selcount" class="selcount"></span>
  <button id="selCopy">复制文字</button>
  <button class="danger" id="selDiscard">丢弃</button>
  <button class="danger" id="selDelete">删除</button>
  <button id="selCancel">取消</button>
</div>
<div class="modal" id="detail"><div class="sheet">
  <div class="hd"><div class="hdnav"><button class="icon" id="dprev" title="上一张（←）" aria-label="上一张">‹</button><button class="icon" id="dnext" title="下一张（→）" aria-label="下一张">›</button></div><b id="dtitle"></b><span class="dpos" id="dpos"></span><div class="hdacts"><button class="danger" id="ddel" onclick="delOne()" title="移到回收站（⌫）">删除</button><button id="dclose">关闭</button></div></div>
  <div class="dbody">
    <div class="dimg"><img id="dimg" decoding="async"></div>
    <div class="dside" id="dside"></div>
  </div>
</div></div>
<div class="modal" id="cmodal"><div class="sheet cdlg">
  <div id="cmsg" class="cmsg"></div>
  <div class="cbtns"><button onclick="_creply(false)">取消</button><button class="pri" id="cok" onclick="_creply(true)">确定</button></div>
</div></div>
<div class="toast" id="toast"></div>
<div class="cmenu" id="cmenu"></div>
<script>
const $=s=>document.querySelector(s), api=(u,m,b)=>fetch(u,{method:m||'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined}).then(r=>r.json());
let S={q:'',filter:{type:'all'},sort:'new',low:false,selmode:false,sel:new Set(),items:[],detailId:null,
  offset:0,hasMore:false,loadingMore:false,reqSeq:0,total:-1,stLow:0,kfId:null,_dseq:0};
let _cres=null;  // WKWebView 不弹原生 confirm()，自建覆盖层替代（同源坑见 mac-app-pitfalls）
function confirmDlg(msg,danger){$('#cmsg').textContent=msg;$('#cok').style.color=danger?'var(--danger)':'';$('#cmodal').classList.add('show');return new Promise(r=>{_cres=r;});}
function _creply(v){$('#cmodal').classList.remove('show');if(_cres){_cres(v);_cres=null;}}
// 智能合集 slug -> 中文 + emoji
const COLL_META={otp:'🔑 验证码',receipt:'🧾 票据',link:'🔗 链接',chat:'💬 聊天',code:'💻 代码',design:'🎨 设计',id_doc:'🪪 证件'};
// 实体类型 -> 中文短名
const ETYPE_META={otp:'验证码',url:'链接',email:'邮箱',phone:'电话',money:'金额',datetime:'日期',card:'银行卡',iban:'IBAN',code:'代码',id_doc:'证件'};
const COLOR_HEX={red:'#ff3b30',orange:'#ff9500',yellow:'#ffcc00',green:'#34c759',cyan:'#32ade6',blue:'#5a52d9',purple:'#af52de',white:'#f4f5f7',gray:'#a7a095',black:'#1f1a13'};
const COLOR_NAME={red:'红',orange:'橙',yellow:'黄',green:'绿',cyan:'青',blue:'蓝',purple:'紫',white:'白',gray:'灰',black:'黑'};
// 上下文可信度小标注
const CTX_META={cgwindow:'窗口标题',ax:'辅助功能',apple_events:'自动化',none:''};
function toast(t,undo){const e=$('#toast');e.textContent=t;e.style.pointerEvents='';
  if(undo){const b=document.createElement('button');b.className='tundo';b.textContent='撤销';e.style.pointerEvents='auto';
    b.onclick=()=>{e.classList.remove('show');undo()};e.appendChild(b)}
  e.classList.add('show');clearTimeout(e._t);e._t=setTimeout(()=>e.classList.remove('show'),undo?6000:1600)}
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}

async function loadStats(){
  const st=await api('/api/stats');
  S.statsSig=[st.total,st.low,st.cleanup||0,st.latest_id||0].join(':');   // 资料库有没有变化的轻量指标（总数、不常用数、待清理数、最新一条 id）
  const prevTotal=S.total;S.total=st.total;S.stLow=st.low||0;
  if(prevTotal!==S.total&&!S.items.length&&S.reqSeq>0)renderGrid();   // 统计比列表晚到：空态文案要按真实总数重画
  let h=`<div class="sec">智能</div>`;
  const sm=[['all','全部',st.total],['today','今天',''],['week','本周',''],['low','不常用',st.low]];
  for(const[t,l,n] of sm) h+=navItem(t,'',l,n);
  const auto=[],have=new Set((st.collections||[]).map(c=>c.name)),E2C={otp:'otp',url:'link',code:'code',id_doc:'id_doc'};
  for(const c of (st.collections||[]))auto.push(['coll',c.name,COLL_META[c.name]||c.name,c.n]);
  for(const e of (st.entity_types||[]))if(!have.has(E2C[e.name]||e.name))auto.push(['etype',e.name,ETYPE_META[e.name]||e.name,e.n]);
  if(auto.length){h+=`<div class="sec">自动归类</div>`;for(const a of auto)h+=navItem(a[0],a[1],a[2],a[3])}
  if(st.categories.length){h+=`<div class="sec">分类</div>`;for(const c of st.categories)h+=navItem('cat',c.name,c.name,c.n)}
  if(st.apps.length){h+=`<div class="sec">来源</div>`;for(const a of st.apps)h+=navItem('app',a.name,a.name,a.n)}
  if((st.colors||[]).length){h+=`<div class="sec">颜色</div>`;
    for(const c of st.colors){const hex=COLOR_HEX[c.name]||'var(--tx3)',nm=COLOR_NAME[c.name]||c.name;
      const on=(S.filter.type==='color'&&S.filter.value===c.name)?'on':'';
      h+=`<div class="nav ${on}" data-t="color" data-v="${esc(c.name)}"><span><span class="swatch" style="background:${hex}"></span>${nm}</span><span class="n">${c.n}</span></div>`}}
  h+=`<div class="sec">整理</div>`;
  h+=navItem('cleanup','','待清理',st.cleanup||0);
  h+=navItem('recycle','','回收站','');
  $('#navs').innerHTML=h;
  document.querySelectorAll('.nav').forEach(el=>el.onclick=()=>{
    S.filter={type:el.dataset.t,value:el.dataset.v};S.low=(el.dataset.t==='low');syncNav();loadItems();
  });
  syncNav();
  return S.statsSig;
}
function navItem(t,v,label,n){const on=(S.filter.type===t&&(S.filter.value||'')===(v||''))?'on':'';
  return `<div class="nav ${on}" data-t="${t}" data-v="${esc(v)}"><span>${esc(label)}</span><span class="n">${n}</span></div>`}
function syncNav(){document.querySelectorAll('.nav').forEach(el=>{
  const on=(S.filter.type===el.dataset.t&&(S.filter.value||'')===(el.dataset.v||''));el.classList.toggle('on',on)})}

function _itemsParams(offset){
  const p=new URLSearchParams();if(S.q)p.set('q',S.q);p.set('sort',S.sort);
  if(S.low)p.set('low','1');
  if(S.filter.type==='today')p.set('range','today');
  if(S.filter.type==='week')p.set('range','week');
  if(S.filter.type==='cat')p.set('cat',S.filter.value);
  if(S.filter.type==='app')p.set('app',S.filter.value);
  if(S.filter.type==='color')p.set('color',S.filter.value);
  if(S.filter.type==='etype')p.set('etype',S.filter.value);
  if(S.filter.type==='coll')p.set('coll',S.filter.value);
  p.set('offset',offset);
  return p;
}
async function loadItems(){
  // 查询/筛选/排序/low 开关变化都经这里重置：自增请求序号，晚到的旧请求在回来时会被丢弃
  const myReq=++S.reqSeq;
  if(S.filter.type==='cleanup'){const r=await api('/api/cleanup-candidates');if(myReq!==S.reqSeq)return;
    S.items=r.items;S.offset=r.items.length;S.hasMore=false;
    $('#count').textContent=r.count+' 张待清理';renderViewbar('cleanup');renderGrid();return}
  if(S.filter.type==='recycle'){const r=await api('/api/recycle');if(myReq!==S.reqSeq)return;
    S.items=r.items;S.offset=r.items.length;S.hasMore=false;
    $('#count').textContent=r.count+' 张在回收站';renderViewbar('recycle');renderGrid();return}
  renderViewbar('');
  const r=await api('/api/items?'+_itemsParams(0).toString());
  if(myReq!==S.reqSeq)return;  // 期间查询条件已变，丢弃这份晚到的结果
  S.items=r.items;S.offset=r.items.length;S.hasMore=r.has_more;
  $('#count').textContent=r.count+' 张';
  renderGrid();
}
// 窗口重新获得焦点、资料库确实变了：按已加载的条数一次（分块）取回，换内容不换位置（调用方恢复 scrollTop）
async function reloadLoaded(){
  const myReq=++S.reqSeq,want=Math.max(S.offset,1);
  let items=[],has=true,count=0;
  while(items.length<want&&has){
    const p=_itemsParams(items.length);p.set('limit',Math.min(500,want-items.length));
    const r=await api('/api/items?'+p.toString());
    if(myReq!==S.reqSeq)return false;  // 期间查询条件已变，丢弃
    if(!r.items.length)break;
    items=items.concat(r.items);has=r.has_more;count=r.count;
  }
  S.items=items;S.offset=items.length;S.hasMore=has;
  $('#count').textContent=count+' 张';
  renderGrid();
  return true;
}
async function loadMoreItems(){
  if(S.loadingMore||!S.hasMore)return;
  if(S.filter.type==='cleanup'||S.filter.type==='recycle')return;  // 这两个视图一次性取全量，不分页
  S.loadingMore=true;
  const myReq=S.reqSeq;
  try{
    const r=await api('/api/items?'+_itemsParams(S.offset).toString());
    if(myReq!==S.reqSeq)return;  // 加载期间查询条件已变，丢弃
    S.items=S.items.concat(r.items);S.offset+=r.items.length;S.hasMore=r.has_more;
    renderGrid();
  }finally{
    S.loadingMore=false;
  }
}
function renderViewbar(mode){
  if((mode==='recycle'||mode==='cleanup')&&!S.items.length)mode='';
  let b=document.getElementById('viewbar');
  if(!b){b=document.createElement('div');b.id='viewbar';
    b.className='viewbar';
    const g=$('#grid');g.parentNode.insertBefore(b,g);}

  if(mode==='cleanup'){b.style.display='flex';
    b.innerHTML=`<span class="vtx">过期验证码、连拍重复这类「用完即弃」的留在这。清理后进回收站，10 天内可撤销。</span>
      <button onclick="bulkTrash('keep')">全部保留</button>
      <button class="danger" onclick="bulkTrash('clean')">全部清理</button>`;
  }else if(mode==='recycle'){b.style.display='flex';
    b.innerHTML=`<span class="vtx">回收站里的项 10 天后自动彻底删除。</span>
      <button onclick="bulkRecycle('restore')">全部恢复</button>
      <button class="danger" onclick="bulkRecycle('purge')">清空回收站</button>`;
  }else{b.style.display='none';}
}
async function bulkTrash(act){const ids=S.items.map(i=>i.id);if(!ids.length)return;
  if(act==='clean'&&!await confirmDlg('把这 '+ids.length+' 张移入回收站？10 天内可恢复。'))return;
  await api('/api/trash-action','POST',{ids,action:act});toast(act==='clean'?'已移入回收站':'已保留');refresh();}
async function bulkRecycle(act){const ids=S.items.map(i=>i.id);if(!ids.length)return;
  if(act==='purge'&&!await confirmDlg('彻底删除回收站这 '+ids.length+' 张？此操作不可撤销。',true))return;
  await api('/api/recycle-action','POST',{ids,action:act});toast(act==='purge'?'已彻底删除':'已恢复');refresh();}
// —— 时间线分组：给网格加「信息点」（今天/昨天/本周/X年X月 分节标题）——
function _ymd(dt){return dt.getFullYear()+'-'+String(dt.getMonth()+1).padStart(2,'0')+'-'+String(dt.getDate()).padStart(2,'0')}
function dateBucket(at){
  if(!at)return '更早';const day=(at||'').slice(0,10);const now=new Date();
  const today=_ymd(now);const yd=new Date(now);yd.setDate(now.getDate()-1);const wk=new Date(now);wk.setDate(now.getDate()-7);
  if(day===today)return '今天';if(day===_ymd(yd))return '昨天';if(day>=_ymd(wk))return '本周';
  const p=day.split('-');return p.length>=2?(p[0]+'年'+(+p[1])+'月'):'更早';
}
var _THCAP=2;  // 缩略图最高 2× 宽；更长的截图只封顶、统一露顶部（有信息量、不随机裁）
function fitThumb(img){  // 加载后按缩略图真实比例定框：正常图完整显示（cover 恰好贴合=不裁），超长图封顶露顶部
  const w=img.naturalWidth||4,h=img.naturalHeight||3;
  img.parentNode.style.aspectRatio=(h/w<=_THCAP)?(w+'/'+h):('1/'+_THCAP);
}
function fmtAt(at){at=at||'';return at.slice(0,4)===String(new Date().getFullYear())?at.slice(5,16):at.slice(0,16)}   // 到分钟，今年省年份
function cardHTML(it){
  const badge=it.grade==='low'?'<span class="badge">不常用</span>':'';
  const selc=(S.sel.has(it.id)?'sel':'')+(S.kfId===it.id?' kf':'');
  const cw=it.w||4,ch=it.h||3,dh=Math.min(ch,cw*_THCAP);  // 占位比例先按原图预留高度，加载后 fitThumb 校正到缩略图真实比例
  return `<div class="card ${selc}" data-id="${it.id}"><div class="thumb" style="aspect-ratio:${cw}/${dh}"><img class="th" loading="lazy" src="/thumb/${it.id}" onload="fitThumb(this)"></div>${badge}
    <div class="chk">✓</div><button class="cdel" data-del="${it.id}" title="${S.filter.type==='recycle'?'彻底删除':'删除（移到回收站）'}" aria-label="删除"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 7h15M9.8 4.5h4.4M6.8 7l.8 11.6a1.6 1.6 0 0 0 1.6 1.4h5.6a1.6 1.6 0 0 0 1.6-1.4L17.2 7"/></svg></button><div class="meta"><div class="t">${esc(it.title)}</div>
    <div class="sub"><span>${esc(it.app)}</span><span>${fmtAt(it.at)}</span></div></div></div>`;
}
function emptyHTML(){
  const ic=p=>`<svg viewBox="0 0 24 24">${p}</svg>`;
  const IC={pic:ic('<rect x="3.5" y="5" width="17" height="14" rx="3"/><circle cx="9" cy="10.5" r="1.6"/><path d="M4 17l5-4.5 4 3.5 3-2.5 4 3.5"/>'),
    search:ic('<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>'),
    trash:ic('<path d="M4.5 7h15M9.8 4.5h4.4M6.8 7l.8 11.6a1.6 1.6 0 0 0 1.6 1.4h5.6a1.6 1.6 0 0 0 1.6-1.4L17.2 7"/>'),
    clean:ic('<path d="M5 12.5l4.5 4.5L19 7.5"/>')};
  const keys='<span class="keys"><span class="key">⇧</span><span class="key">⌘</span><span class="key">2</span></span>';
  if(S.filter.type==='recycle')return `<div class="empty">${IC.trash}<div class="lbl">回收站是空的</div><div class="sub">删掉的截图会在这里留 10 天，期间随时可以恢复。</div></div>`;
  if(S.filter.type==='cleanup')return `<div class="empty">${IC.clean}<div class="lbl">没有待清理的截图</div><div class="sub">过期验证码、连拍重复这类用完即弃的图，会自动出现在这里，由你决定留不留。</div></div>`;
  if(S.q)return `<div class="empty">${IC.search}<div class="lbl">没有找到「${esc(S.q)}」</div><div class="sub">换个词试试，或到「不常用」里找，验证码、重复图这类默认收在那里。</div><div class="eact"><button id="eClear" onclick="clearSearch()">清除搜索</button><button id="eLow" onclick="gotoLow()">去「不常用」找</button></div></div>`;
  if(S.filter.type!=='all'&&S.filter.type!=='low')return `<div class="empty">${IC.pic}<div class="lbl">这里还没有截图</div><div class="sub">换个分类看看，或回到「全部」。</div></div>`;
  if(S.total===0&&!S.stLow)return `<div class="empty">${IC.pic}<div class="lbl">还没有截图</div><div class="sub">按 ${keys} 框选区域，截下的图会自动存好、读懂，之后一句话找回。</div><div class="eact"><button class="pri" id="eRescan" onclick="rescanDesktop()">收进桌面旧截图</button></div><div class="foot">桌面上已有的旧截图，也可以一次收进来。</div></div>`;
  return `<div class="empty">${IC.search}<div class="lbl">这里没有截图</div></div>`;
}
function clearSearch(){$('#q').value='';S.q='';loadItems()}
function gotoLow(){S.filter={type:'low'};S.low=true;S.q='';$('#q').value='';syncNav();loadItems()}
async function rescanDesktop(){const r=await api('/api/rescan','POST',{});toast(r.ok?'开始收录桌面上的旧截图':'没能开始收录，稍后再试')}
var _gridObs=null;
function renderGrid(){
  const g=$('#grid');
  if(_gridObs)_gridObs.disconnect();
  if(!S.items.length){g.innerHTML=emptyHTML();S._shown=0;return}
  // 事件委托只绑一次（分块 append 不重绑）
  if(!S._gridBound){S._gridBound=true;g.addEventListener('click',e=>{const d=e.target.closest('.cdel');if(d){e.stopPropagation();delIds([+d.dataset.del]);return}
    const c=e.target.closest('.card');if(!c)return;const id=+c.dataset.id;if(S.selmode){toggleSel(id)}else{setKf(null);openDetail(id)}});
    g.addEventListener('contextmenu',e=>{const c=e.target.closest('.card');if(!c)return;e.preventDefault();openCmenu(+c.dataset.id,e.clientX,e.clientY)});
    g.addEventListener('scroll',closeCmenu,{passive:true});}
  // 瀑布流每次渲染全部已加载项（CSS 多列下分块 append 会触发整列重排跳动，故一次性铺好；
  // 图片 lazy + aspect-ratio 预留高度，几百张流畅。上千张再考虑虚拟化。）
  let counts={};if(S.sort!=='keyword'){for(const it of S.items){const b=dateBucket(it.at);counts[b]=(counts[b]||0)+1;}}
  let h='',lastB=null;
  for(const it of S.items){
    if(S.sort!=='keyword'){const b=dateBucket(it.at);if(b!==lastB){h+=`<div class="daysep">${b}<span class="n">${counts[b]||''} 张</span></div>`;lastB=b;}}
    h+=cardHTML(it);
  }
  g.innerHTML='<div class="gridcols">'+h+'<div id="gridSentinel"></div></div>';S._shown=S.items.length;
  $('#app').classList.toggle('selmode',S.selmode);
  // 滚动到底自动加载下一页：哨兵元素进入可视区（含预取余量）即触发，加载中/无更多不重复请求
  if(S.hasMore){
    if(!_gridObs)_gridObs=new IntersectionObserver(es=>{if(es[0].isIntersecting)loadMoreItems();},{root:g,rootMargin:'600px'});
    const s=document.getElementById('gridSentinel');if(s)_gridObs.observe(s);
  }
}
function toggleSel(id){S.sel.has(id)?S.sel.delete(id):S.sel.add(id);const c=$('#grid').querySelector('.card[data-id="'+id+'"]');if(c)c.classList.toggle('sel');updateSelbar()}
function updateSelbar(){const b=$('#selbar');b.classList.toggle('show',S.selmode&&S.sel.size>0);$('#selcount').textContent='已选 '+S.sel.size+' 张'}

function entityRows(ents){
  if(!ents||!ents.length) return '';
  const rows=ents.map(e=>`<div class="entrow">
    <span class="tag">${esc(ETYPE_META[e.etype]||e.etype)}</span>
    <span class="ev">${esc(e.value)}</span>
    <button onclick="copyEntity(${e.id})">复制</button></div>`).join('');
  return `<div class="entlbl">实体</div>${rows}`;
}
function collRow(coll){
  if(!coll||!coll.length) return '';
  const chips=coll.map(s=>`<span class="tag">${esc(COLL_META[s]||s)}</span>`).join('');
  return `<p class="kv"><b>合集</b><span class="chips">${chips}</span></p>`;
}
function ctxRows(d){
  let h='';
  const note=src=>{const l=CTX_META[src||'none'];return l?`<small>来自${esc(l)}</small>`:''};
  if(d.window_title) h+=`<p class="kv"><b>窗口</b>${esc(d.window_title)}${note(d.context_source)}</p>`;
  if(d.url_host) h+=`<p class="kv"><b>网址</b>${esc(d.url_host)}${note(d.context_source)}</p>`;
  return h;
}
async function openDetail(id,from){
  const src=from||(S.q?'search':(S.filter.type==='coll'?'collection':'browse'));
  const my=++S._dseq;   // 连按 ← → 时丢弃晚到的旧响应
  const d=await api('/api/item/'+id+'?src='+src);
  if(my!==S._dseq)return;
  S.detailId=id;if(S.kfId!=null)setKf(id,false);
  $('#dtitle').textContent=d.title;$('#dimg').src='/image/'+id;
  {const ix=S.items.findIndex(i=>i.id===id);
   $('#dpos').textContent=ix>=0?(ix+1)+' / '+S.items.length+(S.hasMore?'+':''):'';
   $('#dprev').disabled=ix<=0;$('#dnext').disabled=ix<0||(ix>=S.items.length-1&&!S.hasMore)}
  const tags=d.tags.map(t=>`<span class="tag">${esc(t)}</span>`).join('')||'—';
  $('#dside').innerHTML=`
    <p class="kv"><b>来源</b>${esc(d.app)}</p>
    <p class="kv"><b>时间</b>${esc(fmtAt(d.at))}</p>
    <p class="kv"><b>分类</b>${esc(d.category)}</p>
    <p class="kv"><b>标签</b>${tags}</p>
    ${collRow(d.collections)}
    ${ctxRows(d)}
    <p class="kv"><b>尺寸</b>${d.w}×${d.h} · ${esc(d.fmt)}</p>
    ${d.grade==='low'?'<p class="kv"><b>状态</b><span class="tag">不常用</span><span class="x">'+esc((d.signals||[]).join('、'))+'</span></p>':''}
    <p class="kv"><b>路径</b><span class="x">${esc(d.path)}</span></p>
    <div class="acts">
      <button class="pri" onclick="act('share')">分享…</button>
      <button onclick="act('copy-image')">复制图片</button>
      <button onclick="act('open')">打开原图</button>
      <button onclick="act('reveal')">在访达显示</button>
      <div class="sep"></div>
      <button onclick="act('copy-text')">复制文字</button>
      <button onclick="toSnippet()">存为片段</button>
    </div>
    ${entityRows(d.entities)}
    <div class="ocrhd">
      <span>图里的文字（可选中复制）</span>
      <button class="mini" onclick="act('copy-text')">复制</button>
    </div>
    <div class="ocr">${esc(d.ocr)||'（无文字）'}</div>`;
  $('#detail').classList.add('show');
}
async function copyEntity(eid){const r=await api('/api/copy-entity','POST',{id:eid});toast(r.ok?'已复制':'失败')}
const ACT_OK={share:'已打开分享','copy-image':'已复制图片',open:'已用默认 App 打开原图',reveal:'已在访达中显示','copy-text':'已复制图里的文字'},
  ACT_NG={share:'分享','copy-image':'复制图片',open:'打开原图',reveal:'在访达中显示','copy-text':'复制文字'};
async function act(a){const r=await api('/api/'+a,'POST',{id:S.detailId});toast(r.ok?(ACT_OK[a]||'已完成'):('没能'+(ACT_NG[a]||'完成')+'，稍后再试'))}
async function toSnippet(){const r=await api('/api/item/'+S.detailId+'/to-snippet','POST',{});toast(r.ok?'已存为片段，去「剪贴板·片段」看':(r.reason==='no_text'?'这张图没有可提取的文字':'没能存为片段，稍后再试'))}
async function delOne(){const id=S.detailId;if(!id)return;closeDetail(false);await delIds([id])}
// 删除：平时移到回收站（可撤销）；在回收站里删 = 彻底删除（先确认）。purge=true 直接彻底删除（敏感截图用）。
async function delIds(ids,purge){
  ids=ids.filter(Boolean);if(!ids.length)return;
  if(purge||S.filter.type==='recycle'){
    if(!await confirmDlg((ids.length>1?'彻底删除这 '+ids.length+' 张截图？':'彻底删除这张截图？')+'删除后无法恢复，Shotbox 里也不会再出现。',true))return;
    await api('/api/recycle-action','POST',{ids,action:'purge'});
    dropLocal(ids);toast(ids.length>1?'已彻底删除 '+ids.length+' 张':'已彻底删除');return;
  }
  await api('/api/trash-action','POST',{ids,action:'clean'});
  dropLocal(ids);
  toast(ids.length>1?'已移到回收站 '+ids.length+' 张':'已移到回收站',async()=>{
    await api('/api/recycle-action','POST',{ids,action:'restore'});toast('已恢复');refresh();});
}
function dropLocal(ids){  // 就地拿掉卡片，不整页重载、不丢滚动位置
  const set=new Set(ids),g=$('#grid'),top=g?g.scrollTop:0;
  S.items=S.items.filter(i=>!set.has(i.id));for(const id of ids)S.sel.delete(id);if(set.has(S.kfId))S.kfId=null;
  renderGrid();if(g)g.scrollTop=top;updateSelbar();loadStats();
  if(S.filter.type==='recycle')$('#count').textContent=S.items.length+' 张在回收站';
}
function closeCmenu(){$('#cmenu').classList.remove('show')}
function openCmenu(id,x,y){
  const m=$('#cmenu'),rec=S.filter.type==='recycle';
  const ids=(S.selmode&&S.sel.has(id)&&S.sel.size>1)?[...S.sel]:[id],many=ids.length>1;
  const it=(l,f,k,cls)=>`<button class="${cls||''}" data-f="${f}"><span>${l}</span>${k?'<kbd>'+k+'</kbd>':''}</button>`;
  let h='';
  if(!many)h+=it('查看详情','open','')+it('复制图片','copy','')+it('在访达中显示','reveal','')+'<hr>';
  if(rec)h+=it(many?'恢复 '+ids.length+' 张':'恢复','restore','')+it(many?'彻底删除 '+ids.length+' 张':'彻底删除','purge','⌫','danger');
  else h+=it(many?'删除 '+ids.length+' 张':'删除','del','⌫','danger')+it('立即彻底删除…','purge','⌥⌘⌫','danger');
  m.innerHTML=h;m.classList.add('show');
  const r=m.getBoundingClientRect();m.style.left=Math.max(8,Math.min(x,innerWidth-r.width-8))+'px';m.style.top=Math.max(8,Math.min(y,innerHeight-r.height-8))+'px';
  m.onclick=async e=>{const b=e.target.closest('button');if(!b)return;closeCmenu();const f=b.dataset.f;
    if(f==='open'){setKf(null);openDetail(id)}
    else if(f==='copy'){const r=await api('/api/copy-image','POST',{id});toast(r.ok?'已复制图片':'没能复制图片，稍后再试')}
    else if(f==='reveal')api('/api/reveal','POST',{id});
    else if(f==='del')delIds(ids);
    else if(f==='purge')delIds(ids,true);
    else if(f==='restore'){await api('/api/recycle-action','POST',{ids,action:'restore'});dropLocal(ids);toast('已恢复')}};
}
document.addEventListener('click',e=>{if(!e.target.closest('#cmenu'))closeCmenu()});
window.addEventListener('blur',closeCmenu);

$('#q').addEventListener('input',e=>{S.q=e.target.value;clearTimeout(window._qd);window._qd=setTimeout(loadItems,180)});
$('#sortSeg').querySelectorAll('button').forEach(b=>b.onclick=()=>{S.sort=b.dataset.sort;
  $('#sortSeg').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));loadItems()});
$('#btnSelect').onclick=()=>{S.selmode=!S.selmode;if(!S.selmode)S.sel.clear();$('#btnSelect').textContent=S.selmode?'完成':'选择';renderGrid();updateSelbar()};
$('#selCancel').onclick=()=>{S.selmode=false;S.sel.clear();$('#btnSelect').textContent='选择';renderGrid();updateSelbar()};
$('#selDelete').onclick=()=>delIds([...S.sel]);
$('#selDiscard').onclick=async()=>{await api('/api/discard','POST',{ids:[...S.sel]});toast('已丢弃');S.sel.clear();refresh()};
$('#selCopy').onclick=async()=>{const ids=[...S.sel];if(ids.length){const r=await api('/api/copy-text','POST',{ids});toast(r.ok?'已复制 '+(r.n||ids.length)+' 张图里的文字':'没能复制，所选的图里没有文字')}};
$('#dclose').onclick=()=>closeDetail();
$('#detail').onclick=e=>{if(e.target.id==='detail')closeDetail()};
$('#dprev').onclick=()=>stepDetail(-1);
$('#dnext').onclick=()=>stepDetail(1);

// 设置在独立窗口里（/settings），主窗口只负责把它打开（section：general/capture/keys/ai/privacy/about）
function showSettingsWin(section){
  fetch('/api/settings-window/open',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(section?{section:section}:{})}).catch(function(){});
}
$('#btnAI').onclick=()=>showSettingsWin('ai');
$('#btnSet').onclick=()=>showSettingsWin();
$('#cmodal').onclick=e=>{if(e.target.id==='cmodal')_creply(false)};

// —— 键盘找图：搜索框 ↓ 进网格、方向键按列移动、回车看详情、空格预览、⌘C 复制、Esc 逐层退 ——
function inField(){const a=document.activeElement;return !!a&&(/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)||a.isContentEditable)}
function detailOpen(){return $('#detail').classList.contains('show')}
function focusSearch(){closeCmenu();if(detailOpen())closeDetail(false);const q=$('#q');q.focus();q.select()}   // ⌘F 与 / 键
window.focusSearch=focusSearch;
function closeDetail(restore){$('#detail').classList.remove('show');if(restore!==false&&S.kfId!=null)setKf(S.detailId)}
function setKf(id,scroll){
  S.kfId=id==null?null:id;
  document.querySelectorAll('.card.kf').forEach(c=>c.classList.remove('kf'));
  if(S.kfId==null)return;
  const c=$('#grid').querySelector('.card[data-id="'+S.kfId+'"]');
  if(c){c.classList.add('kf');if(scroll!==false)c.scrollIntoView({block:'nearest'})}
}
function kfMove(dir){   // 瀑布流：同列按上下顺序，换列取相邻列里纵向最近的一张
  const cs=[...$('#grid').querySelectorAll('.card')];if(!cs.length)return;
  const cur=S.kfId==null?null:cs.find(c=>+c.dataset.id===S.kfId);
  if(!cur){setKf(+cs[0].dataset.id);return}
  const r=cur.getBoundingClientRect(),cy=r.top+r.height/2;let best=null,bd=1e12;
  for(const c of cs){if(c===cur)continue;const b=c.getBoundingClientRect(),col=Math.abs(b.left-r.left)<8;let ok=false,d=0;
    if(dir==='down'){ok=col&&b.top>r.top+1;d=b.top-r.top}
    else if(dir==='up'){ok=col&&b.top<r.top-1;d=r.top-b.top}
    else if(dir==='right'){ok=b.left>r.left+8;d=(b.left-r.left)*10000+Math.abs(b.top+b.height/2-cy)}
    else{ok=b.left<r.left-8;d=(r.left-b.left)*10000+Math.abs(b.top+b.height/2-cy)}
    if(ok&&d<bd){bd=d;best=c}}
  if(best)setKf(+best.dataset.id);
  else if(dir==='up'){setKf(null);$('#q').focus()}   // 已在最上一行，再按 ↑ 回搜索框
}
async function stepDetail(d){
  const ix=S.items.findIndex(i=>i.id===S.detailId);if(ix<0)return;
  if(!S.items[ix+d]&&d>0&&S.hasMore)await loadMoreItems();
  const nx=S.items[ix+d];if(nx)await openDetail(nx.id);
}
function copyTarget(){   // ⌘C 要复制的那张图：详情里的，或网格里键盘选中的；输入框里 / 选中了文字时让给系统复制
  if(inField()||String(window.getSelection()||'').trim())return null;
  if(detailOpen())return S.detailId;
  return S.kfId;
}
var _cpAt=0;
async function copyPicked(){
  const id=copyTarget();if(id==null)return false;
  const n=Date.now();if(n-_cpAt<400)return true;_cpAt=n;   // keydown 与 copy 事件可能各来一次，只发一个请求
  const r=await api('/api/copy-image','POST',{id});toast(r.ok?'已复制图片':'没能复制图片，稍后再试');return true;
}
document.addEventListener('copy',e=>{if(copyTarget()!=null){e.preventDefault();copyPicked()}});
function clearPick(){   // Esc 的「选中」一层：多选勾选、键盘选中环；都没有了再退出多选模式
  if(S.sel.size||S.kfId!=null){S.sel.clear();document.querySelectorAll('.card.sel').forEach(c=>c.classList.remove('sel'));setKf(null);updateSelbar()}
  else if(S.selmode){S.selmode=false;$('#btnSelect').textContent='选择';renderGrid();updateSelbar()}
}
function escLayer(){   // 逐层退：确认框 → 右键菜单 → 详情 → 选中 → 搜索词
  if($('#cmodal').classList.contains('show')){_creply(false);return}
  if($('#cmenu').classList.contains('show')){closeCmenu();return}
  if(detailOpen()){closeDetail();return}
  if(S.sel.size||S.kfId!=null||S.selmode){clearPick();return}
  if(S.q||$('#q').value){clearSearch();return}
  if(document.activeElement===$('#q'))$('#q').blur();
}
$('#q').addEventListener('focus',()=>setKf(null));
document.addEventListener('keydown',e=>{
  const mod=e.metaKey||e.ctrlKey,dlg=$('#cmodal').classList.contains('show'),det=detailOpen();
  if(e.key==='Escape'){escLayer();return}
  if((e.key==='f'||e.key==='F')&&e.metaKey&&!e.shiftKey&&!e.altKey){e.preventDefault();focusSearch();return}   // ⌘F
  if(e.key==='/'&&!inField()&&!mod&&!dlg){e.preventDefault();focusSearch();return}
  if(dlg)return;
  if((e.key==='c'||e.key==='C')&&mod&&!e.shiftKey&&!e.altKey){if(copyTarget()!=null){e.preventDefault();copyPicked()}return}
  // ⌫ 删除（移到回收站），⌥⌘⌫ 立即彻底删除；正在输入时不拦
  if((e.key==='Backspace'||e.key==='Delete')&&!inField()){
    const purge=e.altKey&&e.metaKey;
    if(det&&S.detailId){e.preventDefault();const id=S.detailId;closeDetail(false);delIds([id],purge)}
    else if(S.selmode&&S.sel.size){e.preventDefault();delIds([...S.sel],purge)}
    return;
  }
  if(mod||e.altKey)return;
  if(inField()){   // 搜索框里 ↓ 进网格；其余键都留给输入框
    if(e.key==='ArrowDown'&&e.target.id==='q'&&!det&&S.items.length){e.preventDefault();$('#q').blur();setKf(S.items[0].id)}
    return;
  }
  if(det){   // 详情里 ← → 翻页，空格再按一次收起
    if(e.key==='ArrowLeft'){e.preventDefault();stepDetail(-1)}
    else if(e.key==='ArrowRight'){e.preventDefault();stepDetail(1)}
    else if(e.key===' '){e.preventDefault();closeDetail()}
    return;
  }
  if($('#cmenu').classList.contains('show'))return;
  const DIR={ArrowDown:'down',ArrowUp:'up',ArrowLeft:'left',ArrowRight:'right'};
  if(DIR[e.key]){e.preventDefault();kfMove(DIR[e.key]);return}
  if((e.key==='Enter'||e.key===' ')&&S.kfId!=null&&document.activeElement.tagName!=='BUTTON'){
    e.preventDefault();if(S.selmode)toggleSel(S.kfId);else openDetail(S.kfId);
  }
});async function checkPendingFind(){
  // 「找同类」：app 把检索意图写到服务端，前端取走即焚 -> 填搜索框 + 设过滤 + 刷新
  try{
    const p=await api('/api/pending-find');
    if(p&&p.id){openDetail(+p.id,'overlay');return true}  // 截后卡片「在 Shotbox 中查看」
    if(p&&(p.q||p.app)){
      S.q=p.q||'';$('#q').value=S.q;
      if(p.app){S.filter={type:'app',value:p.app}}else{S.filter={type:'all'}}
      S.low=false;syncNav();loadItems();
      if(p.hint){toast(p.hint);const e=$('#toast');clearTimeout(e._t);e._t=setTimeout(()=>e.classList.remove('show'),8000)}  // 首启搜索示范：说清这个词是从哪来的
      return true;
    }
  }catch(e){}
  return false;
}
function refresh(){loadStats();loadItems();updateSelbar()}
refresh();
$('#q').focus();   // 开窗光标就在搜索框里
// 窗口已开时菜单再点「打开」：原生侧不重载页面，只调这个——有「找同类」等待处理就跳过去，否则把光标放回搜索框（搜索词、筛选、滚动位置都保留）
window.__sbOpen=async function(){const f=await checkPendingFind();if(!f&&!detailOpen())$('#q').focus()};// 旧深链 ?settings=<分组>：改为打开独立设置窗口（旧分组名映射到新分组），并把地址栏里的参数去掉，免得刷新再弹一次
if(location.search.indexOf('settings=')>=0){
  try{
    const m=location.search.match(/settings=([a-z]+|1)/);
    const SEC_MAP={ai:'ai',about:'about',capture:'capture',hotkeys:'keys',keys:'keys',general:'general',dirs:'general',products:'about',privacy:'privacy'};
    showSettingsWin(m&&SEC_MAP[m[1]]);
    history.replaceState(null,'',location.pathname);
  }catch(e){}
}
// 主窗口重新获得焦点时刷新侧栏统计和列表（设置里扫描、重新识别、暂停收录等都可能改了数据）：节流，至少隔 2 秒；保留滚动位置
var _focusAt=Date.now(),_focusBusy=false;
async function focusRefresh(){
  const now=Date.now();if(now-_focusAt<2000||_focusBusy)return;_focusAt=now;_focusBusy=true;
  try{
    const g=$('#grid'),top=g?g.scrollTop:0;
    const sig=await loadStats();   // 侧栏统计照常刷新；同时拿到资料库的变化指标
    const paged=S.filter.type!=='cleanup'&&S.filter.type!=='recycle';
    if(paged){
      if(sig===S.listSig)return;   // 资料库没变：列表原样不动，不重绘、不闪、不丢滚动位置
      S.listSig=sig;
      if(await reloadLoaded()&&g)g.scrollTop=top;
    }else{
      await loadItems();if(g)g.scrollTop=top;   // 待清理 / 回收站一次取全量，没有分页
    }
  }catch(e){}finally{_focusBusy=false}
}
window.addEventListener('focus',focusRefresh);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)focusRefresh()});
checkPendingFind();
setInterval(()=>{if(document.hidden)return;loadStats()},8000);
setInterval(()=>{if(document.hidden)return;checkPendingFind()},4000);
</script></body></html>"""
