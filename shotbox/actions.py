"""对单张截图的原生操作：在访达显示 / 打开原图 / 复制文字 / 复制图片。

这些由 Flask 请求线程（后台）触发，但都触碰 NSWorkspace / NSPasteboard，
统一经 mainthread.on_main 派发到主线程执行，避免后台碰 AppKit 崩溃。
返回值基于线程内可做的前置检查（文件是否存在），实际 UI 动作异步在主线程跑。
"""
import os

from AppKit import (NSWorkspace, NSPasteboard, NSPasteboardItem, NSImage, NSBitmapImageRep,
                    NSBitmapImageFileTypePNG, NSPasteboardTypePNG, NSPasteboardTypeTIFF,
                    NSPasteboardTypeString)
from Foundation import NSURL, NSData

from . import mainthread


def reveal(path: str) -> bool:
    if not (path and os.path.exists(path)):
        return False
    mainthread.on_main(lambda: NSWorkspace.sharedWorkspace()
                       .activateFileViewerSelectingURLs_([NSURL.fileURLWithPath_(path)]))
    return True


def open_file(path: str) -> bool:
    if not (path and os.path.exists(path)):
        return False
    mainthread.on_main(lambda: NSWorkspace.sharedWorkspace()
                       .openURL_(NSURL.fileURLWithPath_(path)))
    return True


def _do_copy_text(text):
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.setString_forType_(text or "", NSPasteboardTypeString)


def copy_text(text: str) -> bool:
    mainthread.on_main(lambda: _do_copy_text(text))
    return True


def _do_copy_image(path, pb=None):
    # 对齐系统截图的剪贴板：PNG 在前、TIFF 兼容在后。只写 NSImage 时剪贴板只有 TIFF，
    # 访达粘贴会落成「已粘贴 ….tiff」，飞书/微信等也按 TIFF 发出去。
    img = NSImage.alloc().initWithContentsOfFile_(path)
    if img is None:
        return
    tiff = img.TIFFRepresentation()
    with open(path, "rb") as f:
        is_png = f.read(8) == b"\x89PNG\r\n\x1a\n"
    if is_png:  # 原文件字节直接用，不重编码
        png = NSData.dataWithContentsOfFile_(path)
    else:       # 导入的 JPG / HEIC / TIFF 等统一转 PNG
        png = NSBitmapImageRep.imageRepWithData_(tiff).representationUsingType_properties_(
            NSBitmapImageFileTypePNG, {})
    item = NSPasteboardItem.alloc().init()
    if png is not None:
        item.setData_forType_(png, NSPasteboardTypePNG)
    item.setData_forType_(tiff, NSPasteboardTypeTIFF)
    pb = pb or NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.writeObjects_([item])


def copy_image(path: str) -> bool:
    if not (path and os.path.exists(path)):
        return False
    mainthread.on_main(lambda: _do_copy_image(path))
    return True
