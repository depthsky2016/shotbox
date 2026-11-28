"""被动捕获：watchdog 监听截图目录，新图落盘 -> 等写完 -> 入库。

不自造快门、不要屏幕录制权限：坐在所有截图工具下面。
"""
import os
import threading
import time

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from . import config, pipeline


def _is_image(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in config.IMAGE_EXTS


def _wait_stable(path: str, tries: int = 24, interval: float = 0.25) -> bool:
    """等文件写完（size 连续两次相同且 >0）。应对悬浮缩略图延迟落盘 + 临时文件 rename。"""
    last = -1
    for _ in range(tries):
        try:
            sz = os.path.getsize(path)
        except OSError:
            return False
        if sz == last and sz > 0:
            return True
        last = sz
        time.sleep(interval)
    return last > 0


class _Handler(FileSystemEventHandler):
    def __init__(self, on_ingest, tracker):
        self.on_ingest = on_ingest
        self.tracker = tracker
        self._seen = set()
        self._lock = threading.Lock()

    def _handle(self, path):
        if not _is_image(path):
            return
        if str(config.DATA) in os.path.abspath(path):
            return  # 忽略自身缩略图/数据
        with self._lock:
            if path in self._seen:
                return
            self._seen.add(path)
        threading.Thread(target=self._process, args=(path,), daemon=True).start()

    def _process(self, path):
        detected = time.time()
        if not _wait_stable(path):
            return
        try:
            rec = pipeline.ingest(path, captured_epoch=detected, tracker=self.tracker)
        except Exception:
            rec = None
        if rec and self.on_ingest:
            try:
                self.on_ingest(rec)
            except Exception:
                pass

    def on_created(self, event):
        if not event.is_directory:
            self._handle(event.src_path)

    def on_moved(self, event):
        if not event.is_directory:
            self._handle(event.dest_path)


class Watcher:
    def __init__(self, on_ingest, tracker):
        self.observer = Observer()
        self.handler = _Handler(on_ingest, tracker)
        self.dirs = []
        for d in config.load_config()["watch_dirs"]:
            if os.path.isdir(d):
                self.observer.schedule(self.handler, d, recursive=False)
                self.dirs.append(d)

    def start(self):
        self.observer.start()

    def stop(self):
        try:
            self.observer.stop()
            self.observer.join(timeout=3)
        except Exception:
            pass
