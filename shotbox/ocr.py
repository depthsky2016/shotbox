"""本地 OCR —— RapidOCR（PaddleOCR 的 ONNX 模型，纯本地推理）。

为什么不用 Apple Vision：Vision 的文字识别神经模型是系统「按需下发」的资源，
新系统/beta/全新机上可能缺失（macOS 27 实测模型目录为空 → Vision OCR 全废）。
OCR 是本产品地基，不能赌系统模型在不在。RapidOCR 自带 ONNX 模型、纯本地推理：
**离线、跨所有 macOS 一致、零系统依赖**，且本地推理不会像 Vision 那样在后台线程卡死，
所以也不再需要超时/自适应那套兜底。隐私不变：截图内容仍不出本机。

模型代际（2026-07-17 从 PP-OCRv3 升级到 PP-OCRv6 small det/rec）：det/rec 是准确度的
决定因素，官方基准 v3→v6 持续跃升；cls（图像方向 0°/180° 分类）刻意保留原 v2.0 mobile
不动——新版 rapidocr 官方默认配置本身也是这样搭配（v6 det/rec + v4 世代 cls），且实测
换新 cls 模型 input shape 与现有 cls_image_shape 不匹配，收益也有限，不值得引入风险。
真实截图新旧对拉验证见 docs/product-thinking.md 2026-07-17 节。

**2026-09-06 P0 回归事故（教训写在这里，别再犯）**：v6 权重当初是手工拷进彼时 venv 的
`site-packages/rapidocr_onnxruntime/models/` 目录，从未纳入打包/依赖流程；09-05 发版前
venv 按 lock 重建，两个 v6 权重随之消失，0.9.2 装机版启动即 `RapidOCR初始化失败:
...PP-OCRv6_det_small.onnx does not exists`，`_engine_failed=True` 后 `ocr_image` 恒
返回 `('', 0.0)`——所有新截图 OCR 静默为空，113 个测试全绿也没测出来（没有一个测试真正
初始化过引擎）。修复原则：**模型必须走 `assets/ocr-models/` + MANIFEST.json 校验 + 打包
预检（见 `ensure_ocr_models.py`），不许再手工拷进 venv**；即使权重再次缺失，也必须能
回退到 rapidocr_onnxruntime 包自带的 PP-OCRv3，绝不允许整条 OCR 链默默死掉。
"""
import os
import threading
import time
from contextlib import contextmanager

from . import telemetry

_engine = None
_engine_lock = threading.Lock()
_engine_failed = False
# 实际生效的识别代际（补识别据此判断「已尝试仍无字」的记录要不要再试）：
#   7 = PP-OCRv6 small + 细长条为空时走检测兜底（0.9.4）；6 = 0.9.3 的 PP-OCRv6 small
#   4 = 包自带 PP-OCRv3 + 细长条兜底；3 = 0.9.3 的 PP-OCRv3 回退
# 只用于本机补识别判定，不上报——遥测里的 engine_v6 / engine_fallback_v3 保持不变。
_engine_gen = None

# —— 推理闸（0.9.4）：进程内只有一个 RapidOCR 实例，所有调用方（入库管线 / 即时条按需
# OCR / 补识别 / 全量重识别）共用它。RapidOCR.__call__ 会改实例属性（text_score 等），
# 不是为并发设计的，所以推理一律串行。前台（入库、按需复制）优先：后台补识别只在
# 「没有前台在推理、也没有前台在排队」时才拿闸，最多让入库多等一张图的推理时间。——
_infer_cond = threading.Condition()
_infer_busy = False
_fg_waiting = 0


@contextmanager
def _infer_slot(background=False):
    global _infer_busy, _fg_waiting
    with _infer_cond:
        if background:
            while _infer_busy or _fg_waiting:
                _infer_cond.wait()
        else:
            _fg_waiting += 1
            try:
                while _infer_busy:
                    _infer_cond.wait()
            finally:
                _fg_waiting -= 1
        _infer_busy = True
    try:
        yield
    finally:
        with _infer_cond:
            _infer_busy = False
            _infer_cond.notify_all()

_DET_NAME = "PP-OCRv6_det_small.onnx"
_REC_NAME = "PP-OCRv6_rec_small.onnx"


def _candidate_v6_dirs():
    """按优先级列出可能存放 PP-OCRv6 权重的目录（第一个两个文件都存在的生效）。

    ① assets/ocr-models —— 唯一真源，MANIFEST.json 与打包预检都认它：
       开发态是仓库根 `Shotbox/assets/ocr-models`（本文件在 `shotbox/ocr.py`，
       上一级就是仓库根）；打包态是 py2app 布局下的
       `Contents/Resources/assets/ocr-models`（setup.py 把 assets/ocr-models
       整目录、连同 assets/ 前缀一起放进 Resources，shotbox 包本身则被放进更深的
       `Contents/Resources/lib/python3.14/shotbox/`，所以要从包目录逐级向上找到
       名为 Resources 的目录）。
    ② rapidocr_onnxruntime 包内 models/ 目录 —— 2026-07-17 遗留的手工替换位置，
       万一将来又被人手工放回去，仍然认。
    """
    pkg_dir = os.path.dirname(os.path.abspath(__file__))  # .../shotbox
    dirs = [os.path.join(os.path.dirname(pkg_dir), "assets", "ocr-models")]  # 开发态

    d = pkg_dir
    for _ in range(8):  # 打包态：逐级向上找 Contents/Resources
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
        if os.path.basename(d) == "Resources":
            dirs.append(os.path.join(d, "assets", "ocr-models"))
            break

    try:
        import rapidocr_onnxruntime as _pkg
        dirs.append(os.path.join(os.path.dirname(_pkg.__file__), "models"))  # 包内旧位置
    except Exception:
        pass

    return dirs


def _resolve_v6_paths():
    """找到 det+rec 权重都存在的第一个候选目录，返回 (det_path, rec_path, 目录)；
    都没有则返回 None（调用方据此回退 v3）。"""
    tried = []
    for d in _candidate_v6_dirs():
        tried.append(d)
        det = os.path.join(d, _DET_NAME)
        rec = os.path.join(d, _REC_NAME)
        if os.path.isfile(det) and os.path.isfile(rec):
            return det, rec, d
    print("[shotbox] 未找到 PP-OCRv6 权重，已尝试目录:", tried, flush=True)
    return None


def _track_engine_result(extra):
    """引擎初始化结果打点（复用既有 ocr_latency 事件白名单，不新增事件名）。"""
    try:
        telemetry.track("ocr_latency", extra=extra)
    except Exception:
        pass


def _activity_self_check(engine):
    """运行时活性自检：引擎构造成功不等于能推理——2026-09-06 P0 事故里 v6 权重
    缺失时旧代码从未验证过真实推理能力，直接判「就绪」。喂一张最小空白图跑一次
    完整推理（尺寸过 min_height=30 门槛，走真实检测+识别链路），跑不通就让调用方
    的 except 按加载失败统一处理（v6 自检失败会回退 v3，v3 也失败才是终态失败）。
    不落盘、不使用真实截图内容。"""
    import numpy as np
    blank = np.full((64, 256, 3), 255, dtype=np.uint8)
    engine(blank)


def _get_engine():
    """懒加载并复用 RapidOCR 引擎（首次加载 ONNX 模型 ~1-2s）。

    有序回退：① assets/ocr-models（或包内旧位置）的 PP-OCRv6 small
    ② rapidocr_onnxruntime 包自带的 PP-OCRv3（默认配置，一定存在）。
    只有两者都失败才置 _engine_failed，ocr_image 才会恒返回空——
    绝不允许「v6 权重缺失」直接判死刑，这正是 0.9.2 那次回归的根因。

    引擎初始化的成功/失败结果另发 flow_result(engine_init)（P7-SB 摩擦事件，
    与既有 _track_engine_result 的 ocr_latency 打点叠加而非替换）。
    """
    global _engine, _engine_failed, _engine_gen
    if _engine is not None or _engine_failed:
        return _engine
    with _engine_lock:
        if _engine is not None or _engine_failed:
            return _engine

        ft = telemetry.flow_timer("engine_init")

        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as e:
            print("[shotbox] rapidocr_onnxruntime 不可用:", e, flush=True)
            _engine_failed = True
            _track_engine_result("engine_failed")
            ft.finish(False, "unsupported")
            return _engine

        v6 = _resolve_v6_paths()
        if v6 is not None:
            det_path, rec_path, src_dir = v6
            try:
                candidate = RapidOCR(det_model_path=det_path, rec_model_path=rec_path)
                _activity_self_check(candidate)
                _engine = candidate
                _engine_gen = 7
                print(f"[shotbox] RapidOCR 引擎就绪 (PP-OCRv6 small, 来源: {src_dir})", flush=True)
                _track_engine_result("engine_v6")
                ft.finish(True)
                return _engine
            except Exception as e:
                print("[shotbox] PP-OCRv6 权重加载失败，回退 PP-OCRv3:", e, flush=True)

        try:
            candidate = RapidOCR()  # 包默认配置 = PP-OCRv3 det/rec + v2 cls，包内必然存在
            _activity_self_check(candidate)
            _engine = candidate
            _engine_gen = 4
            print("[shotbox] ⚠️ 回退 PP-OCRv3（v6 权重缺失或加载失败，准确度低于 v6，"
                  "请检查 assets/ocr-models/ 或跑 ensure_ocr_models.py --check）", flush=True)
            _track_engine_result("engine_fallback_v3")
            ft.finish(True)
        except Exception as e:
            print("[shotbox] RapidOCR 初始化失败(PP-OCRv3 兜底也失败):", e, flush=True)
            _engine_failed = True
            _track_engine_result("engine_failed")
            ft.finish(False, "internal")
    return _engine


def prewarm():
    """启动时后台预热引擎，让首张截图 OCR 不等模型加载。"""
    try:
        _get_engine()
    except Exception:
        pass


def _latency_bucket(sec: float) -> str:
    """OCR 耗时分桶（只发桶名，绝不发耗时原值/路径/文字）。"""
    if sec < 0.5:
        return "lt0.5s"
    if sec < 1:
        return "0.5-1s"
    if sec < 2:
        return "1-2s"
    if sec < 5:
        return "2-5s"
    return "5s_plus"


def _reading_order(res, row_overlap_frac=0.5):
    """把 RapidOCR 的检测框重排成阅读顺序：模型内部检测顺序≠阅读顺序，
    孤立元素（页码/角标/浮动标签）常插进段落中间导致文字错位、断词（用户实测反馈）。

    做法：按 y 聚类成「行」（与已有行的 y 范围重叠达该框自身高度的一半才算同行，
    取重叠占比最高的行而非首个满足阈值的，避免临界情况误分行）→ 行内按 x 从左到右
    排序 → 行间按 y 从上到下排序；同一行内多个框（label/value、正文+行内标注常见）
    用空格连接。返回 (lines, scores)：lines 已过滤空/纯空白文本；scores 与参与拼接
    的框一一对应，供调用方算平均置信度。"""
    items = []
    for r in res:
        box, text, score = r[0], r[1], r[2]
        if not text or not str(text).strip():
            continue
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        y0, y1 = min(ys), max(ys)
        items.append({"text": text, "score": score, "x0": min(xs), "y0": y0, "y1": y1,
                      "h": max(1.0, y1 - y0)})
    if not items:
        return [], []
    items.sort(key=lambda d: (d["y0"], d["x0"]))
    rows = []  # 每行: {"y0","y1","items":[...]}
    for it in items:
        best_row, best_overlap = None, 0.0
        for row in rows:
            overlap = min(it["y1"], row["y1"]) - max(it["y0"], row["y0"])
            if overlap > best_overlap:
                best_overlap, best_row = overlap, row
        row_h = (best_row["y1"] - best_row["y0"]) if best_row is not None else 0.0
        if best_row is not None and best_overlap >= row_overlap_frac * min(it["h"], max(1.0, row_h)):
            best_row["items"].append(it)
            best_row["y0"] = min(best_row["y0"], it["y0"])
            best_row["y1"] = max(best_row["y1"], it["y1"])
        else:
            rows.append({"y0": it["y0"], "y1": it["y1"], "items": [it]})
    rows.sort(key=lambda r: r["y0"])
    lines, scores = [], []
    for row in rows:
        row["items"].sort(key=lambda d: d["x0"])
        lines.append(" ".join(d["text"] for d in row["items"]))
        scores.extend(d["score"] for d in row["items"])
    return lines, scores


def _to_text(res):
    """RapidOCR 原始结果 → (阅读顺序文本, 平均置信度)；没字返回 ('', 0.0)。"""
    if not res:
        return "", 0.0
    lines, scores = _reading_order(res)
    if not lines:
        return "", 0.0
    text = "\n".join(lines)
    conf = round(sum(float(c) for c in scores) / len(scores), 3) if scores else 0.0
    return text, conf


def _recognize(eng, path):
    """跑一次推理。细长条（宽高比 > width_height_ratio，默认 8）RapidOCR 会跳过文字检测、
    整条当一行识别，常常什么都认不出；这种图若结果为空，临时关掉这条捷径走文字检测再跑一次。

    只在「现行方式为空」时兜底，不把细长条一律改走检测——09-24 真实库对照（25 张细长条）：
    一律走检测时，原本为空的 13 张里 12 张能认出字，但原本有字的 12 张里 5 张变差
    （1 张变空、4 张丢字或多错字）；兜底方案对已有结果零影响。
    调用方必须已持有推理闸：这里会临时改引擎实例属性。"""
    res, _elapse = eng(path)
    if _to_text(res)[0]:
        return res
    ratio = getattr(eng, "width_height_ratio", -1)
    if ratio == -1:
        return res
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
    except Exception:
        return res
    if h <= getattr(eng, "min_height", 30) or w / h <= ratio:
        return res  # 不是细长条（或矮到连检测也会跳过）：重跑结果只会一样
    eng.width_height_ratio = -1
    try:
        res, _elapse = eng(path)
    finally:
        eng.width_height_ratio = ratio
    return res


def ocr_image(path: str):
    """返回 (text, mean_confidence)。失败返回 ('', 0.0)。RapidOCR 本地推理，不会卡死。

    每次调用结束另发 flow_result(ocr)（P7-SB 摩擦事件）：成功识别到文字 = ok；
    引擎不可用/异常 = internal；成功跑完但零文字 = empty（单独区分，因为这不是
    异常，是「识别没接到内容」，与既有 ocr_latency 耗时分桶打点叠加而非替换）。
    前台调用方（入库管线、即时条按需复制）走推理闸的优先通道。
    """
    eng = _get_engine()
    if eng is None:
        telemetry.track_flow("ocr", False, "internal")
        return "", 0.0
    ft = None
    try:
        with _infer_slot():
            ft = telemetry.flow_timer("ocr")  # 拿到闸才起表：耗时口径不含排队
            t0 = time.perf_counter()
            res = _recognize(eng, path)
            dt = time.perf_counter() - t0
        try:
            telemetry.track("ocr_latency", extra=_latency_bucket(dt))
        except Exception:
            pass
        text, conf = _to_text(res)
        if not text:
            ft.finish(False, "empty")
            return "", 0.0
        ft.finish(True)
        return text, conf
    except Exception as e:
        print("[shotbox] OCR 失败:", e, flush=True)
        (ft or telemetry.flow_timer("ocr")).finish(False, "internal")
        return "", 0.0


def engine_generation():
    """当前可用引擎的识别代际（7 / 4，见 _engine_gen 注释）；引擎不可用返回 None。会触发懒加载。"""
    if _get_engine() is None:
        return None
    return _engine_gen


def ocr_image_background(path: str):
    """补识别 / 全量重识别专用（ocr_rebuild.py）：
    - 走推理闸的低优先级通道：前台在推理或排队时一直让路（入库永远优先）；
    - 失败直接抛异常（调用方据此记「失败」，而不是把异常误当成「图里没字」写库）；
    - 不发遥测：后台批量识别不是用户的一次 OCR 流程，混进 flow_result(ocr) /
      ocr_latency 会把线上 OCR 成功率与耗时分布搅乱。
    返回 (text, mean_confidence)，没字返回 ('', 0.0)。"""
    eng = _get_engine()
    if eng is None:
        raise RuntimeError("OCR 引擎不可用")
    with _infer_slot(background=True):
        res = _recognize(eng, path)
    return _to_text(res)
