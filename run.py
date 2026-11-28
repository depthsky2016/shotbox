#!/usr/bin/env python3
"""启动菜单栏 app。   source .venv/bin/activate && python run.py"""
# py2app 把模块压进 zip；多线程里再 lazy import 会在 import 锁上死锁
# （werkzeug 启动时 import importlib.metadata，watchdog fsevents 线程也在 import，互锁）。
# 解法：把线程里会用到的模块，全部在主线程、起线程之前先单线程导入好。
import importlib.metadata
try:
    importlib.metadata.version("werkzeug")  # 触发 importlib.metadata._adapters 等 lazy import
except Exception:
    pass
import werkzeug.serving  # noqa: E402,F401
import flask  # noqa: E402,F401
import watchdog.observers  # noqa: E402,F401
import watchdog.observers.fsevents  # noqa: E402,F401

from shotbox.app import main  # noqa: E402

if __name__ == "__main__":
    main()
