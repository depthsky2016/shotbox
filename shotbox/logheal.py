"""日志自愈（0.9.4）：LaunchAgent 把 stdout/stderr 重定向到 ~/Library/Logs/Shotbox.log，
本机清理类 App 会把这个文件删掉——进程继续往已删除的 inode 写，出事无从取证
（09-08 定位 OCR 全废靠的就是这份日志）。

启动时 + 热键看门狗每 30s 调一次 check()：
- fd 1 不是普通文件（终端 / 管道 / /dev/null / 开发运行）→ 什么都不做；
- fd 1 是普通文件但不是这份日志（开发时自己重定向到别处）→ 什么都不做；
- 日志路径已不存在或已换了 inode → 重新 open(O_APPEND|O_CREAT) 并 dup2 到 1、2，写一行说明；
- 日志超过 20 MB → 轮转为 .1（只留一份）再重开。
纯函数 heal() 接受 fd / 路径参数，单测用临时目录与临时 fd 模拟，不碰真实 1、2。
"""
import fcntl
import os
import stat
import sys

from . import service

MAX_BYTES = 20 * 1024 * 1024

_owned = None  # 缓存：fd 1 是否就是 LaunchAgent 的日志文件（首次判定后不变）


def _fd_path(fd):
    """macOS F_GETPATH：取 fd 当前指向的路径。文件被删后仍返回原路径（实测）。"""
    try:
        buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
        return os.fsdecode(buf.split(b"\0", 1)[0]) or None
    except Exception:
        return None


def targets_log(fd, log_path):
    """fd 是否指向这份日志文件（路径还在时比 inode；已被删时比 F_GETPATH 记下的原路径）。"""
    try:
        st = os.fstat(fd)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        pst = os.stat(log_path)
        if (pst.st_dev, pst.st_ino) == (st.st_dev, st.st_ino):
            return True
    except OSError:
        pass
    p = _fd_path(fd)
    return bool(p) and os.path.realpath(p) == os.path.realpath(log_path)


def _reopen(log_path, fds, note):
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except Exception:
            pass
    nfd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        for fd in fds:
            os.dup2(nfd, fd)
    finally:
        os.close(nfd)
    os.write(fds[0], ("[shotbox] %s\n" % note).encode("utf-8"))


def heal(log_path, fds=(1, 2), max_bytes=MAX_BYTES, owned=None):
    """检查并修复一次。返回动作：not_file / not_log / ok / recreated / rotated。
    owned：调用方已知 fds[0] 是否就是这份日志（None = 现场判定）。"""
    try:
        st = os.fstat(fds[0])
    except OSError:
        return "not_file"
    if not stat.S_ISREG(st.st_mode):
        return "not_file"
    if owned is None:
        owned = targets_log(fds[0], log_path)
    if not owned:
        return "not_log"
    try:
        pst = os.stat(log_path)
    except FileNotFoundError:
        pst = None
    if pst is None or (pst.st_dev, pst.st_ino) != (st.st_dev, st.st_ino):
        _reopen(log_path, fds, "日志文件被外部删除，已重建")
        return "recreated"
    if pst.st_size > max_bytes:
        os.replace(log_path, log_path + ".1")
        _reopen(log_path, fds, "日志超过 %d MB，已轮转为 .1" % (max_bytes // (1024 * 1024)))
        return "rotated"
    return "ok"


def check():
    """App 启动时与看门狗周期调用。自身绝不抛异常。"""
    global _owned
    try:
        if _owned is None:
            try:
                if not stat.S_ISREG(os.fstat(1).st_mode):
                    _owned = False
                    return "not_file"
            except OSError:
                _owned = False
                return "not_file"
            _owned = targets_log(1, service.LOG)
        if not _owned:
            return "not_log"
        return heal(service.LOG, (1, 2), MAX_BYTES, owned=True)
    except Exception:
        return "error"
