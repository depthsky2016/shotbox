"""上下文重建：前台 app（零权限）+ 前台追踪环形缓冲。

文件落盘检测晚于按下快捷键，那时前台可能已切走 —— 所以常驻一个轻量
追踪器把 (时间, app) 快照进环形缓冲，截图入库时按时刻回取那一帧。
窗口标题 / 浏览器 URL 属增强档（需 Accessibility / Automation），v0.1 不做。
"""
import threading
import time
from collections import deque

try:
    from AppKit import NSWorkspace
except Exception:  # pragma: no cover
    NSWorkspace = None

try:
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGWindowListOptionOnScreenOnly,
        kCGNullWindowID,
    )
except Exception:  # pragma: no cover
    CGWindowListCopyWindowInfo = None

from . import config


def frontmost():
    """返回 (bundle_id, localized_name)，零权限。"""
    if NSWorkspace is None:
        return (None, None)
    try:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return (None, None)
        return (app.bundleIdentifier(), app.localizedName())
    except Exception:
        return (None, None)


def window_title_for_pid(pid):
    """取指定进程当前置顶普通窗口（layer==0）的标题，零屏幕录制权限。

    CGWindowListCopyWindowInfo 只读窗口元信息（不读像素），不需要屏幕录制权限；
    kCGWindowName 在未授权时可能为空，那时返回 None。全程 try/except 兜底。
    """
    if CGWindowListCopyWindowInfo is None or not pid:
        return None
    try:
        infos = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
        if not infos:
            return None
        for w in infos:
            try:
                if int(w.get("kCGWindowOwnerPID", -1)) != int(pid):
                    continue
                if int(w.get("kCGWindowLayer", -1)) != 0:
                    continue
                name = w.get("kCGWindowName")
                if name and str(name).strip():
                    return str(name)
            except Exception:
                continue
        return None
    except Exception:
        return None


class ForegroundTracker(threading.Thread):
    def __init__(self, interval: float = 1.0, maxlen: int = 240):
        super().__init__(daemon=True)
        self.interval = interval
        self.buf = deque(maxlen=maxlen)  # (epoch, bundle, name)
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            b, n = frontmost()
            if b and b not in config.IGNORE_SOURCE_BUNDLES:
                if not self.buf or self.buf[-1][1] != b:
                    self.buf.append((time.time(), b, n))
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()

    def app_at(self, epoch: float):
        """截图时刻（之前）最近一次的真实前台 app。"""
        best = None
        for ts, b, n in self.buf:
            if ts <= epoch + 0.3:
                best = (b, n)
            else:
                break
        if best:
            return best
        if self.buf:
            _, b, n = self.buf[-1]
            return (b, n)
        return frontmost()
