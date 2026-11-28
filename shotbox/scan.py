"""冷启动杀手锏：扫描监听目录里积压的存量截图，全部入库变可搜索。

首次激活当天就让用户体会到「原来截图能被找回」。
"""
import glob
import os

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


def scan(progress=None, tracker=None) -> dict:
    db.init()
    files = collect_files()
    n = len(files)
    done = added = 0
    for p in files:
        try:
            rec = pipeline.ingest(p, captured_epoch=os.path.getmtime(p), tracker=tracker)
            if rec:
                added += 1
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
