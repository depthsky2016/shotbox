"""把文本粘回前台 app：设剪贴板 → 模拟 Cmd-V。

CGEvent 注入需要「辅助功能」权限，且在部分 Apple Silicon 上有已知不稳。
所以：注入失败/无权限时优雅退回——只设剪贴板，由调用方提示用户手动按 Cmd-V。
"""
from AppKit import NSPasteboard, NSPasteboardTypeString

_VK_V = 9  # kVK_ANSI_V


def set_clipboard(text: str):
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.setString_forType_(text or "", NSPasteboardTypeString)


def inject_paste() -> bool:
    """只发 ⌘V（不动剪贴板）。需辅助功能权限；失败返回 False。"""
    try:
        from Quartz import (
            CGEventCreateKeyboardEvent, CGEventPost, CGEventSetFlags,
            kCGHIDEventTap, kCGEventFlagMaskCommand,
        )
        down = CGEventCreateKeyboardEvent(None, _VK_V, True)
        CGEventSetFlags(down, kCGEventFlagMaskCommand)
        up = CGEventCreateKeyboardEvent(None, _VK_V, False)
        CGEventSetFlags(up, kCGEventFlagMaskCommand)
        CGEventPost(kCGHIDEventTap, down)
        CGEventPost(kCGHIDEventTap, up)
        return True
    except Exception as e:
        print("[shotbox] paste inject failed:", e, flush=True)
        return False


def paste_to_frontmost(text: str) -> bool:
    """设剪贴板并尝试发 ⌘V。返回 True=已注入，False=只设了剪贴板（需手动粘）。
    注意：调用前应确保面板已关闭、目标 app 已拿回焦点（否则粘到面板自己）。"""
    set_clipboard(text)
    return inject_paste()
