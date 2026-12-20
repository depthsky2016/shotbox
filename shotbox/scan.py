"""冷启动杀手锏：扫描监听目录里积压的存量截图，全部入库变可搜索。

首次激活当天就让用户体会到「原来截图能被找回」。
"""
import glob
import os
import re
from collections import Counter

from . import config, pipeline, db


def collect_files():
    files = []
    for d in config.load_config()["watch_dirs"]:
        if not os.path.isdir(d):
            continue
        for ext in config.IMAGE_EXTS:
            files += glob.glob(os.path.join(d, f"*{ext}"))
            files += glob.glob(os.path.join(d, f"*{ext.upper()}"))
    # 仅保留存在文件，按时间正序
    files = [f for f in set(files) if os.path.isfile(f)]
    files.sort(key=lambda p: os.path.getmtime(p))
    return files


def scan(progress=None, tracker=None, newest_first=False, origin=None, on_added=None) -> dict:
    """扫监听目录里的存量截图入库。

    newest_first：首启示范用，先收最近的（用户最可能想起的那几张先能搜到）；菜单扫描保持旧序。
    origin：只给首胜遥测（first_capture）用的来源，首启扫描传 "scan"。
    on_added(rec)：每入库一张回调一次（首启示范从这里攒 OCR 文字挑词），回调出错不影响扫描。
    """
    db.init()
    files = collect_files()
    if newest_first:
        files.reverse()
    n = len(files)
    done = added = 0
    for p in files:
        try:
            rec = pipeline.ingest(p, captured_epoch=os.path.getmtime(p), tracker=tracker, origin=origin)
            if rec:
                added += 1
                if on_added:
                    try:
                        on_added(rec)
                    except Exception:
                        pass
        except Exception:
            pass
        done += 1
        if progress:
            try:
                progress(done, n, added)
            except Exception:
                pass
    try:
        from . import decay
        decay.run()
    except Exception:
        pass
    return {"scanned": n, "added": added}


# —— 首启搜索示范：从刚扫进来的旧截图里挑一个真实出现过的词 ——
# 只挑「像一个能搜的词」的：英文 4～16 个字母、中文 2～4 个字；不挑数字（验证码、金额、卡号一律不碰）。
# 出现在越多张图里越好（一搜出好几张最有说服力），同分取更长的。界面通用词放进黑名单，免得示范搜「文件」「Desktop」。
_EN_RE = re.compile(r"\b[A-Za-z][a-z]{3,15}\b")
_ZH_RE = re.compile(r"(?<![\u4e00-\u9fff])[\u4e00-\u9fff]{2,4}(?![\u4e00-\u9fff])")
_STOP = {
    "this", "that", "with", "from", "have", "your", "will", "what", "when", "were", "they", "them", "then",
    "there", "here", "into", "about", "more", "some", "only", "also", "just", "been", "than", "like",
    "file", "edit", "view", "help", "window", "desktop", "screenshot", "screen", "shot", "image", "untitled",
    "search", "home", "settings", "share", "close", "open", "done", "cancel", "back", "next", "today",
    "文件", "编辑", "显示", "窗口", "帮助", "桌面", "截图", "截屏", "设置", "搜索", "取消", "确定", "打开",
    "关闭", "返回", "完成", "今天", "昨天", "我们", "你们", "他们", "这个", "那个", "一个", "没有", "可以",
}


def pick_demo_word(texts, max_docs=400):
    """texts：若干张图的 OCR 文字。返回 (词, 命中张数)；挑不出返回 ("", 0)。"""
    df = Counter()
    for t in list(texts)[:max_docs]:
        if not t:
            continue
        seen = set()
        for m in _EN_RE.findall(t):
            w = m.lower()
            if w not in _STOP:
                seen.add(m if m[0].isupper() and m[1:].islower() else w)
        for m in _ZH_RE.findall(t):
            if m not in _STOP:
                seen.add(m)
        df.update(seen)
    if not df:
        return "", 0
    word, n = max(df.items(), key=lambda kv: (min(kv[1], 6), len(kv[0]), kv[0]))
    return word, n
