"""无界面 CLI（用于验证 / 调试 / 无头运行）。

  python -m shotbox.cli scan          扫描存量截图并入库
  python -m shotbox.cli serve         只启动搜索界面
  python -m shotbox.cli ingest <p>    入库单张图（调试）
  python -m shotbox.cli stats         打印统计
  python -m shotbox.cli watch         无菜单栏地跑捕获 + Web
"""
import sys
import time

from . import db, scan as scanmod, pipeline, config
from .web import run_web


def main(argv=None):
    argv = argv or sys.argv[1:]
    cmd = argv[0] if argv else "stats"
    db.init()

    if cmd == "scan":
        def prog(done, total, added):
            if total and (done == total or done % 20 == 0):
                print(f"  {done}/{total} · 新增 {added}", flush=True)
        res = scanmod.scan(progress=prog)
        print(f"扫描完成：共 {res['scanned']} 张，新增收录 {res['added']} 张")

    elif cmd == "ingest":
        rec = pipeline.ingest(argv[1])
        print("入库:", rec["id"], "|", rec["title"], "|", rec["value_grade"] if rec else None) if rec else print("跳过（重复/无法读取）")

    elif cmd == "serve":
        print(f"搜索界面: http://{config.WEB_HOST}:{config.WEB_PORT}/")
        run_web()

    elif cmd == "watch":
        from .context import ForegroundTracker
        from .capture import Watcher
        import threading
        tr = ForegroundTracker(); tr.start()
        w = Watcher(lambda rec: print("已存:", rec["title"]), tr); w.start()
        threading.Thread(target=run_web, daemon=True).start()
        print(f"捕获中… 搜索界面 http://{config.WEB_HOST}:{config.WEB_PORT}/  (Ctrl-C 退出)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            w.stop(); tr.stop()

    elif cmd == "stats":
        st = db.stats()
        print(f"共 {st['total']} 张（{st['low']} 张不常用）")
        for c, n in st["categories"]:
            print(f"  {c}: {n}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
