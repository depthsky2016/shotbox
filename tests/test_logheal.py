# -*- coding: utf-8 -*-
"""0.9.4 B3：日志自愈。LaunchAgent 的 stdout/stderr 指向 ~/Library/Logs/Shotbox.log，
被清理软件删掉后进程还在往已删除的 inode 写。heal() 纯函数化：这里用临时目录 + 临时 fd
模拟，绝不碰测试进程真实的 fd 1 / 2。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import logheal  # noqa: E402


class TestLogHeal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-logheal-")
        self.log = os.path.join(self.tmp.name, "Logs", "Shotbox.log")
        os.makedirs(os.path.dirname(self.log))
        fd = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self.fds = (fd, os.dup(fd))   # 模拟 stdout / stderr 都指向日志

    def tearDown(self):
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.tmp.cleanup()

    def read(self, p=None):
        with open(p or self.log, encoding="utf-8") as f:
            return f.read()

    def test_intact_log_is_left_alone(self):
        os.write(self.fds[0], b"hello\n")
        self.assertEqual(logheal.heal(self.log, self.fds), "ok")
        self.assertEqual(self.read(), "hello\n")

    def test_deleted_log_is_recreated_and_both_fds_follow(self):
        os.write(self.fds[0], b"before delete\n")
        os.unlink(self.log)                               # 清理软件删了日志
        self.assertTrue(logheal.targets_log(self.fds[0], self.log), "F_GETPATH 仍认得原路径")
        self.assertEqual(logheal.heal(self.log, self.fds), "recreated")
        self.assertTrue(os.path.exists(self.log))
        os.write(self.fds[0], b"stdout after\n")
        os.write(self.fds[1], b"stderr after\n")
        body = self.read()
        self.assertIn("日志文件被外部删除，已重建", body)
        self.assertIn("stdout after", body)
        self.assertIn("stderr after", body)
        self.assertNotIn("before delete", body)
        self.assertEqual(logheal.heal(self.log, self.fds), "ok", "重建后下一轮就是正常态")

    def test_replaced_inode_is_reopened(self):
        os.unlink(self.log)
        with open(self.log, "w") as f:                    # 同名新文件（别的进程建的）
            f.write("other\n")
        self.assertEqual(logheal.heal(self.log, self.fds, owned=True), "recreated")
        os.write(self.fds[0], b"mine\n")
        self.assertIn("mine", self.read())

    def test_oversize_log_rotates_to_dot_one_keeping_single_copy(self):
        with open(self.log + ".1", "w") as f:
            f.write("very old\n")
        os.write(self.fds[0], b"x" * 200)
        self.assertEqual(logheal.heal(self.log, self.fds, max_bytes=100), "rotated")
        self.assertEqual(self.read(self.log + ".1"), "x" * 200)
        self.assertFalse(os.path.exists(self.log + ".2"))
        os.write(self.fds[1], b"fresh\n")
        body = self.read()
        self.assertIn("已轮转为 .1", body)
        self.assertIn("fresh", body)
        self.assertLess(os.path.getsize(self.log), 100)

    def test_pipe_or_terminal_is_not_touched(self):
        r, w = os.pipe()
        try:
            self.assertEqual(logheal.heal(self.log, (w, w)), "not_file")
        finally:
            os.close(r)
            os.close(w)

    def test_other_regular_file_is_not_hijacked(self):
        """开发时自己把 stdout 重定向到别的文件：不认作日志，什么都不做。"""
        other = os.path.join(self.tmp.name, "dev.out")
        fd = os.open(other, os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            os.unlink(self.log)
            self.assertEqual(logheal.heal(self.log, (fd, fd)), "not_log")
            self.assertFalse(os.path.exists(self.log))
        finally:
            os.close(fd)

    def test_check_never_raises_and_ignores_non_log_stdout(self):
        # 测试进程的 fd 1 是终端 / 管道 / 某个文件，都不是 LaunchAgent 日志 → 不动
        saved = logheal._owned
        try:
            logheal._owned = None
            self.assertIn(logheal.check(), ("not_file", "not_log"))
        finally:
            logheal._owned = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
