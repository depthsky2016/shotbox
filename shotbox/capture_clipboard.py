"""剪贴板捕获路（opt-in，两条独立子路，各自 gate、默认关）：
  1. 图片路（clipboard_enabled）：抓微信 Ctrl+Cmd+A / 纯剪贴板截图 → 进 screenshots 库。
  2. 文本路（clipboard_text_enabled）：抓复制的文本 → 进 clips 历史（Quick-Paste 子系统）。

隐私敏感：文本路会读你复制的文本。默认关，且入库前过 clip_privacy 检测，
密码/验证码/卡号/密钥 + 系统 ConcealedType 标记默认排除、不入库。
轮询 changeCount，仅在变化时读。自身复制/粘回产生的变化靠内容哈希去重挡掉。
"""
import os
import threading
import time

from AppKit import NSPasteboard, NSPasteboardTypePNG, NSPasteboardTypeString

from . import config, pipeline

_MAX_TEXT = 20000   # 超长文本忽略（大段正文/整文件内容，不是「片段」）


class ClipboardWatcher(threading.Thread):
    def __init__(self, on_ingest, tracker, interval=0.6):
        super().__init__(daemon=True)
        self.on_ingest = on_ingest
        self.tracker = tracker
        self.interval = interval
        self._stop = threading.Event()
        self.pb = NSPasteboard.generalPasteboard()
        self._last = self.pb.changeCount()
        self.dir = os.path.join(str(config.DATA), "clipboard")
        os.makedirs(self.dir, exist_ok=True)

    def run(self):
        while not self._stop.is_set():
            try:
                cc = self.pb.changeCount()
                if cc != self._last:
                    self._last = cc
                    self._handle()
            except Exception:
                pass
            self._stop.wait(self.interval)

    def _handle(self):
        items = self.pb.pasteboardItems()
        if not items:
            return
        it = items[0]
        types = [str(t) for t in it.types()]
        low = [t.lower() for t in types]
        has_png = any("png" in t for t in low)
        has_file = any("file-url" in t or "fileurl" in t for t in low)
        has_str = any("plain-text" in t or "utf8" in t or t == "public.text" for t in low)
        cfg = config.load_config()
        # 图片截图路（原逻辑不变：单 item + 含 PNG + 无 fileURL → 进 screenshots）
        if cfg.get("clipboard_enabled") and len(items) == 1 and has_png and not has_file:
            self._handle_image(it)
            return
        # 文本片段路：有文本、非图片 → 进 clips
        if cfg.get("clipboard_text_enabled") and has_str and not has_png:
            self._handle_text(it, types, cfg)

    def _handle_image(self, it):
        data = it.dataForType_(NSPasteboardTypePNG)
        if data is None:
            return
        path = os.path.join(self.dir, f"clip_{int(time.time() * 1000)}.png")
        try:
            data.writeToFile_atomically_(path, True)
        except Exception:
            return
        rec = pipeline.ingest(path, captured_epoch=time.time(),
                              tracker=self.tracker, route="clipboard")
        if rec is None:
            try:
                os.remove(path)
            except OSError:
                pass
            return
        if self.on_ingest:
            try:
                self.on_ingest(rec)
            except Exception:
                pass

    def _handle_text(self, it, types, cfg):
        from . import clip_privacy, clipboard_store
        text = it.stringForType_(NSPasteboardTypeString)
        if not text:
            return
        text = str(text)
        if not text.strip() or len(text) > _MAX_TEXT:
            return
        skip, reason = clip_privacy.should_skip(text, types, cfg.get("clipboard_exclusions"))
        if skip:
            print(f"[shotbox] clip skipped ({reason})", flush=True)
            return
        # 自身粘回/复制：内容已在 store 里，add_clip 会按哈希去重顶到最新，不产生回环噪音
        app = None
        try:
            from AppKit import NSWorkspace
            fa = NSWorkspace.sharedWorkspace().frontmostApplication()
            app = str(fa.localizedName()) if fa else None
        except Exception:
            pass
        try:
            clip_id = clipboard_store.add_clip(kind="text", content=text, app_name=app)
            clipboard_store.prune_clips(500)
            # Journal keeps only a bounded title/source summary, never the clip body.
            from . import ai_context
            ai_context.record_input(
                "clip", clip_id,
                title=text[:140], source=app or "", has_detail=True,
            )
        except Exception as e:
            print("[shotbox] clip store failed:", e, flush=True)

    def stop(self):
        self._stop.set()
