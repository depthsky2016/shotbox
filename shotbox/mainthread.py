"""主线程调度中枢。

铁律：任何 AppKit / rumps / WKWebView / NSPanel 操作都只能在主线程执行。
后台线程（捕获 / 扫描 / Flask / 剪贴板）要更新 UI，一律经 on_main() 派发到主线程，
否则会随机崩溃（这是 v0.2 闪退的根因）。
"""
from Foundation import NSObject, NSThread


def _log(e):
    print("[shotbox] main-thread task error:", e, flush=True)


class _Dispatcher(NSObject):
    def run_(self, fn):
        try:
            fn()
        except Exception as e:  # 单个任务出错绝不能把主线程/app 带崩
            _log(e)


_disp = _Dispatcher.alloc().init()


def on_main(fn):
    """把无参可调用 fn 安排到主线程执行。主线程内直接跑；后台线程经 performSelector 派发。"""
    try:
        if NSThread.isMainThread():
            try:
                fn()
            except Exception as e:
                _log(e)
        else:
            _disp.performSelectorOnMainThread_withObject_waitUntilDone_("run:", fn, False)
    except Exception as e:
        _log(e)
