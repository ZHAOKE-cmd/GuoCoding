"""评测集自身的测试（M5）。

为什么评测集也需要测试：它是"防回归"的工具，本身坏掉时的表现是**永远绿**——
最危险的那种失效。所以这里不只跑一遍用例，还故意把期望写错，验证断言引擎
真的会说"不"。

跑全部用例要起 15 个子进程（约 7 秒），比别的测试慢得多。这是刻意的：
评测集的价值来自"经常跑"，挪到 CI 之外它就会变成一份过期文档。
"""

from __future__ import annotations

import unittest
from pathlib import Path

from evals.cases import CASES, Case, Expect
from evals.run import run_case


class CasesPassTestCase(unittest.TestCase):
    def test_every_case_passes(self) -> None:
        """全部用例必须通过。

        失败时把每个用例的问题攒成一份清单一起报，而不是让第一条断言把
        后面 14 个用例的结论都挡住——修一个跑一次，那个循环没人受得了。
        """
        failures: list[str] = []
        for case in CASES:
            result = run_case(case)
            if result.ok:
                continue
            failures.append(f"{case.name}:\n  " + "\n  ".join(result.problems))
        self.assertEqual(failures, [], "\n\n" + "\n\n".join(failures))

    def test_case_names_are_unique(self) -> None:
        # 名字重复时报告里两个用例长得一模一样，红了也不知道是哪一个
        names = [case.name for case in CASES]
        self.assertEqual(len(names), len(set(names)), "用例名重复了")


class CheckerCatchesFailureTestCase(unittest.TestCase):
    """断言引擎自检：期望写错时必须报红，且报的是"哪一条"错了。"""

    def _run(self, expect: Expect) -> list[str]:
        case = Case(
            name="self_check",
            why="评测器自检，不在 CASES 里",
            files={"a.txt": "one\n"},
            prompt="读 a.txt",
            script=[
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "done"},
            ],
            expect=expect,
        )
        result = run_case(case)
        self.assertFalse(result.ok, "期望写错了，评测器却说通过——断言引擎失效")
        return result.problems

    def test_wrong_exit_code_is_reported(self) -> None:
        problems = self._run(Expect(exit_code=99))
        self.assertTrue(any("退出码" in problem for problem in problems), problems)

    def test_wrong_file_content_is_reported(self) -> None:
        problems = self._run(Expect(files={"a.txt": "something else\n"}))
        self.assertTrue(any("文件 a.txt" in problem for problem in problems), problems)

    def test_unexpected_file_is_reported(self) -> None:
        # 只断言"不该存在"不够——要确认"它真的存在时"也能被抓到
        problems = self._run(Expect(files={"a.txt": None}))
        self.assertTrue(any("不应存在" in problem for problem in problems), problems)

    def test_missing_event_is_reported(self) -> None:
        from evals.cases import EventCheck

        problems = self._run(Expect(events=[EventCheck("no_such_event")]))
        self.assertTrue(any("no_such_event" in problem for problem in problems), problems)


class WorkspaceIsolationTestCase(unittest.TestCase):
    def test_each_run_gets_a_fresh_directory(self) -> None:
        """两次运行的工作区不能是同一个。

        共用目录时，第一次跑出来的 .agent/ 会让第二次"看起来像恢复"，
        于是同一份剧本在第二次跑出完全不同的结果——那种偶发红最耗时间。
        """
        case = Case(
            name="isolation",
            why="评测器自检",
            files={"a.txt": "one\n"},
            prompt="读 a.txt",
            script=[{"text": "done"}],
            expect=Expect(exit_code=0, files={"a.txt": "one\n"}),
        )
        first = run_case(case, keep=True)
        second = run_case(case, keep=True)
        try:
            self.assertTrue(first.ok, first.problems)
            self.assertTrue(second.ok, second.problems)
            self.assertNotEqual(first.workspace, second.workspace)
            self.assertTrue(Path(first.workspace).is_dir())
        finally:
            # 这个用例自己开了 --keep，得自己收尾；否则每跑一次测试就往 temp 里
            # 留一个目录，久了以后没人知道那些 gceval-* 是什么
            import shutil

            for result in (first, second):
                if result.workspace is not None:
                    shutil.rmtree(result.workspace, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
