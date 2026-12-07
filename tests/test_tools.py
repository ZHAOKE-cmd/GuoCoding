"""工具层的自检：路径边界、写、编辑的唯一命中纪律。

这些用例直接调工具函数，不经过 loop——把「工具本身对不对」和「循环调度
对不对」分开测，出问题时能立刻判断该看哪一层。
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from guocoding.tools import (
    EDIT_CAP_BYTES,
    LIST_MAX_RESULTS,
    OUTPUT_CAP_BYTES,
    edit_file,
    list_files,
    read_file,
    run_shell,
    search_text,
    write_file,
)


class ToolTestCase(unittest.TestCase):
    """每个用例一个独立临时目录，root 就是这个目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "a.txt").write_text("hello\n42\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class BoundaryTestCase(ToolTestCase):
    """路径边界：写工具存在的前提。"""

    def test_rejects_parent_escape(self) -> None:
        """../ 逃逸必须被拒，而且真的不能在外部落下文件。"""
        result = write_file("../gc_escape_probe.txt", "x", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("超出工作区", result.error)
        self.assertFalse((self.root.parent / "gc_escape_probe.txt").exists())

    def test_rejects_absolute_path_outside(self) -> None:
        """绝对路径同样不能绕过边界。"""
        outside = Path(tempfile.gettempdir()).resolve() / "gc_outside_probe.txt"
        result = read_file(str(outside), root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("超出工作区", result.error)

    def test_rejects_symlink_escape(self) -> None:
        """符号链接指向外部时，resolve 之后要能识破。"""
        outside = self.root.parent / "gc_symlink_target.txt"
        outside.write_text("secret", encoding="utf-8")
        link = self.root / "link.txt"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            # Windows 非管理员默认不能建符号链接，跳过而不是让测试红
            self.skipTest("当前平台不允许创建符号链接")

        result = read_file("link.txt", root=self.root)
        self.assertFalse(result.ok)
        self.assertIn("超出工作区", result.error)

    def test_allows_nested_path_inside(self) -> None:
        """内部路径不能被拦得太死：建个子目录后应当正常读写。"""
        (self.root / "sub").mkdir()
        write = write_file("sub/b.txt", "inner", root=self.root)
        read = read_file("sub/b.txt", root=self.root)

        self.assertTrue(write.ok)
        self.assertEqual(read.output, "inner")


class ReadFilePagingTestCase(ToolTestCase):
    """read_file 的 offset/limit。

    这一组测试守的是一句承诺：上下文淘汰时说"用 offset/limit 分段重读"。
    如果分页会丢行、会重复、会读不到末尾，那句话就是假的，淘汰也就变成了
    体面地丢内容。
    """

    def setUp(self) -> None:
        super().setUp()
        self.lines = [f"line {number}" for number in range(1, 101)]
        # 带末尾换行：这样每一页都是完整的行，拼接不会在边界上产生歧义。
        # newline="\n" 必须显式给：文件里混进 CRLF 的话，比较时会被换行符差异
        # 当成"分页丢了内容"，而 read_file 有意保留原始换行（newline=""）。
        (self.root / "many.txt").write_text(
            "\n".join(self.lines) + "\n", encoding="utf-8", newline="\n"
        )

    @staticmethod
    def _body(output: str) -> str:
        """去掉尾注，只留这一页的正文。"""
        return output.split("\n[第 ")[0]

    def test_offset_skips_leading_lines(self) -> None:
        result = read_file("many.txt", root=self.root, offset=50, limit=3)

        self.assertTrue(result.ok)
        self.assertEqual(self._body(result.output), "line 50\nline 51\nline 52\n")

    def test_limit_tells_where_to_continue(self) -> None:
        """截断的标注必须直接给出下一个 offset：让模型自己算行号是浪费一轮。"""
        result = read_file("many.txt", root=self.root, offset=1, limit=10)

        self.assertTrue(result.truncated)
        self.assertIn("offset=11", result.output)
        self.assertEqual(len(self._body(result.output).splitlines()), 10)

    def test_last_page_is_not_marked_truncated(self) -> None:
        """读到末尾就该说读完了。永远报 truncated 会让模型无休止地往下翻。"""
        result = read_file("many.txt", root=self.root, offset=95, limit=10)

        self.assertFalse(result.truncated)
        self.assertIn("已读到文件末尾", result.output)
        self.assertEqual(len(self._body(result.output).splitlines()), 6)

    def test_pages_concatenate_to_the_whole_file(self) -> None:
        """一段段读回来的正文拼起来，必须逐字等于原文。"""
        collected = []
        offset = 1
        for _ in range(100):  # 上限只是防止实现出错时死循环
            result = read_file("many.txt", root=self.root, offset=offset, limit=7)
            self.assertTrue(result.ok)
            body = self._body(result.output)
            collected.append(body)
            if not result.truncated:
                break
            offset += len(body.splitlines())

        joined = "".join(collected)
        expected = "\n".join(self.lines) + "\n"
        self.assertEqual(joined, expected)

    def test_offset_past_end_is_an_error(self) -> None:
        result = read_file("many.txt", root=self.root, offset=500)

        self.assertFalse(result.ok)
        self.assertIn("超出文件末尾", result.error)

    def test_offset_zero_is_treated_as_first_line(self) -> None:
        """模型偶尔给 0：它为这个错误失败一轮毫无价值，按第 1 行处理。"""
        result = read_file("many.txt", root=self.root, offset=0, limit=2)

        self.assertTrue(result.ok)
        self.assertTrue(result.output.startswith("line 1\n"))


class WriteTestCase(ToolTestCase):
    def test_creates_new_file(self) -> None:
        result = write_file("new.txt", "内容\n", root=self.root)

        self.assertTrue(result.ok)
        self.assertIn("已新建", result.output)
        self.assertEqual((self.root / "new.txt").read_text(encoding="utf-8"), "内容\n")

    def test_overwrites_existing_file(self) -> None:
        """覆盖要报告原文件大小，方便模型判断自己是不是误删了东西。"""
        result = write_file("a.txt", "new\n", root=self.root)

        self.assertTrue(result.ok)
        self.assertIn("已覆盖", result.output)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "new\n")

    def test_refuses_missing_parent(self) -> None:
        """不自动建目录：静默建出一层目录比报错更难发现。"""
        result = write_file("missing/b.txt", "x", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("父目录不存在", result.error)
        self.assertFalse((self.root / "missing").exists())

    def test_refuses_directory_target(self) -> None:
        (self.root / "somedir").mkdir()
        result = write_file("somedir", "x", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("目录", result.error)


class EditTestCase(ToolTestCase):
    def test_replaces_unique_match(self) -> None:
        result = edit_file("a.txt", "42", "43", root=self.root)

        self.assertTrue(result.ok)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "hello\n43\n")

    def test_refuses_when_not_found(self) -> None:
        """0 命中不能猜：模型给错原文时最容易「悄悄改到别的地方」。"""
        result = edit_file("a.txt", "不存在的文本", "x", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("没找到", result.error)

    def test_refuses_ambiguous_match(self) -> None:
        """多次命中必须要求补充上下文，而不是改第一处。"""
        (self.root / "dup.txt").write_text("same\nsame\n", encoding="utf-8")
        result = edit_file("dup.txt", "same", "diff", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("出现 2 次", result.error)
        self.assertEqual((self.root / "dup.txt").read_text(encoding="utf-8"), "same\nsame\n")

    def test_refuses_empty_old_text(self) -> None:
        result = edit_file("a.txt", "", "x", root=self.root)
        self.assertFalse(result.ok)
        self.assertIn("不能为空", result.error)

    def test_refuses_non_utf8_file(self) -> None:
        """非 UTF-8 文件读进来再写回去会静默损坏，所以拒绝而不是尽力而为。"""
        (self.root / "bin.dat").write_bytes(b"\xff\xfe\x00a")
        result = edit_file("bin.dat", "a", "b", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("UTF-8", result.error)

    def test_refuses_oversized_file(self) -> None:
        (self.root / "big.log").write_bytes(b"x" * (EDIT_CAP_BYTES + 1))
        result = edit_file("big.log", "x", "y", root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("过大", result.error)

    def test_preserves_crlf(self) -> None:
        """CRLF 文件编辑后必须还是 CRLF：整份文件换行被改写是隐性数据损坏。"""
        (self.root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        result = edit_file("crlf.txt", "two", "three", root=self.root)

        self.assertTrue(result.ok)
        self.assertEqual((self.root / "crlf.txt").read_bytes(), b"one\r\nthree\r\n")


class ListFilesTestCase(ToolTestCase):
    def setUp(self) -> None:
        super().setUp()
        (self.root / "sub").mkdir()
        (self.root / "sub" / "deep.txt").write_text("deep", encoding="utf-8")
        (self.root / "notes.md").write_text("# notes", encoding="utf-8")

    def test_top_level_pattern(self) -> None:
        result = list_files("*.txt", root=self.root)
        self.assertTrue(result.ok)
        self.assertIn("a.txt", result.output)
        self.assertNotIn("deep.txt", result.output)

    def test_recursive_pattern(self) -> None:
        result = list_files("**/*.txt", root=self.root)
        self.assertIn("a.txt", result.output)
        self.assertIn("sub/deep.txt", result.output)

    def test_skips_ignored_directories(self) -> None:
        """不跳过 .git / .venv，`**/*` 的结果里全是垃圾，模型没法用。"""
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("x", encoding="utf-8")
        result = list_files("**/*", root=self.root)
        self.assertNotIn(".git", result.output)

    def test_pattern_cannot_escape_workspace(self) -> None:
        """glob 自身不做边界检查，越界的匹配必须被过滤掉。"""
        outside = self.root.parent / "gc_outside_file.txt"
        outside.write_text("x", encoding="utf-8")
        result = list_files("../*", root=self.root)
        self.assertNotIn("gc_outside_file", result.output)

    def test_truncates_long_list(self) -> None:
        for index in range(LIST_MAX_RESULTS + 5):
            (self.root / f"bulk_{index:03d}.dat").write_text("", encoding="utf-8")
        result = list_files("bulk_*.dat", root=self.root)

        self.assertTrue(result.truncated)
        self.assertIn("[truncated 5 个", result.output)
        self.assertEqual(len(result.output.strip().splitlines()), LIST_MAX_RESULTS + 1)


class SearchTextTestCase(ToolTestCase):
    def test_finds_line_with_number(self) -> None:
        result = search_text("42", root=self.root)
        self.assertTrue(result.ok)
        self.assertIn("a.txt:2: 42", result.output)

    def test_case_insensitive_option(self) -> None:
        (self.root / "upper.txt").write_text("Hello World", encoding="utf-8")
        strict = search_text("world", root=self.root)
        loose = search_text("world", root=self.root, case_sensitive=False)

        self.assertIn("没有匹配", strict.output)
        self.assertIn("upper.txt:1:", loose.output)

    def test_pattern_filters_files(self) -> None:
        (self.root / "code.py").write_text("target = 1", encoding="utf-8")
        result = search_text("target", root=self.root, pattern="*.py")
        self.assertIn("code.py:1:", result.output)
        self.assertNotIn("a.txt", result.output)

    def test_skips_binary_files(self) -> None:
        (self.root / "blob.bin").write_bytes(b"\x00target\x00")
        result = search_text("target", root=self.root)
        self.assertNotIn("blob.bin", result.output)

    def test_no_hits_is_success(self) -> None:
        """没搜到不是失败：模型需要区分「工具没跑成」和「确实没有」。"""
        result = search_text("绝对不存在的字符串", root=self.root)
        self.assertTrue(result.ok)
        self.assertIn("没有匹配", result.output)


class RunShellTestCase(ToolTestCase):
    def _py(self, code: str) -> str:
        """构造一条跨平台命令；解释器路径可能带空格，所以包上引号。"""
        return f'"{sys.executable}" -c "{code}"'

    def test_runs_and_captures_output(self) -> None:
        result = run_shell(self._py("print('hello from shell')"), root=self.root)
        self.assertTrue(result.ok)
        self.assertIn("hello from shell", result.output)

    def test_cwd_is_workspace(self) -> None:
        """命令的当前目录必须在工作区，不能让模型用 cd 绕出去。"""
        result = run_shell(self._py("import os; print(os.getcwd())"), root=self.root)
        self.assertTrue(result.ok)
        self.assertEqual(Path(result.output.strip()).resolve(), self.root)

    def test_nonzero_exit_is_failure_with_output(self) -> None:
        result = run_shell(self._py("import sys; print('before'); sys.exit(3)"), root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("退出码 3", result.error)
        # 失败时的输出照样要回传：报错信息通常就在里面
        self.assertIn("before", result.output)

    def test_timeout_kills_the_process(self) -> None:
        started = time.monotonic()
        # flush=True 是必须的：输出走管道时 Python 默认块缓冲，
        # 不刷新的话进程被杀时缓冲区里的东西就丢了
        result = run_shell(self._py("import time; print('start', flush=True); time.sleep(30)"), root=self.root, timeout=0.5)
        elapsed = time.monotonic() - started

        self.assertFalse(result.ok)
        self.assertIn("超时", result.error)
        self.assertIn("start", result.output)
        # 关键：真的被杀掉了，而不是等到 30 秒自然结束
        self.assertLess(elapsed, 10)

    def test_missing_executable(self) -> None:
        result = run_shell("definitely-not-a-real-command-xyz", root=self.root)
        self.assertFalse(result.ok)
        self.assertIn("命令不存在", result.error)

    def test_truncates_large_output(self) -> None:
        result = run_shell(self._py("print('x' * 40000)"), root=self.root)
        self.assertTrue(result.ok)
        self.assertTrue(result.truncated)
        self.assertLess(len(result.output), OUTPUT_CAP_BYTES + 200)


if __name__ == "__main__":
    unittest.main()
