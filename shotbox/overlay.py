"""截后浮层的稳定入口（全项目经这里调；实现在 quick_access.py 的缩略图卡片）。

- present_capture(path, origin_rect=None, screens=None)：截后立即弹卡片（不等入库 / OCR）。
  origin_rect=(x, y, w, h) 是这张图在屏幕上被截的位置（NS 全局 pt，左下原点）。
- capture_ingested(path, rec)：入库完成，按 path 找到卡片更新（rec=None 表示没入库）。
- present(rec)：被动 / 剪贴板路（一开始就有 id）。
- show(text)：纯文字提示，样式与卡片统一。
全部任意线程可调，内部派主线程。动作经 CALLBACKS（app.py 注入）回调，避免 import app 成环。
"""
from .quick_access import CALLBACKS, capture_ingested, present, present_capture, show  # noqa: F401

__all__ = ["CALLBACKS", "capture_ingested", "present", "present_capture", "show"]
