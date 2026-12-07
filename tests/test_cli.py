"""CLI 审批入口的自检：交互环境问 y/N，非交互环境一律拒绝。

为什么要单独测这个：它决定「没人看着的时候 agent 能不能自己动手」，
而这个分支没法靠手动演示覆盖（管道跑进去必然是非交互）。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from argparse import Namespace

from guocoding.__main__ import (
    ask_user,
    confirm_dangling,
    confirm_plan,
    exit_code_for,
    main,
    resolve_policy,
)
from guocoding.loop import RunResult
from guocoding.policy import DEFAULT_MODE
from guocoding.providers import ToolCall
from guocoding.store import Session


class AskUserTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.call = ToolCall(id="c1", name="write_file", arguments={"path": "a.txt", "content": "x"})

    def test_yes_approves(self) -> None:
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
            patch("builtins.print"),
        ):
            # 返回的是"这一次"而不是 True：三态从这一层就开始了
            self.assertEqual(ask_user(self.call), "once")

    def test_empty_answer_is_no(self) -> None:
        """直接回车是默认拒绝：审批不能靠手滑通过。"""
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value=""),
            patch("builtins.print"),
        ):
            self.assertEqual(ask_user(self.call), "deny")

    def test_non_interactive_denies(self) -> None:
        """管道/CI 里没有人在场，默认拒绝，而不是卡住等输入。"""
        with patch("sys.stdin.isatty", return_value=False), patch("builtins.print"):
            self.assertEqual(ask_user(self.call), "deny")

    def test_a_grants_the_rest_of_the_session(self) -> None:
        """`a` 只对"可以记住"的操作生效，返回 session 而不是 once。"""
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="a"),
            patch("builtins.print"),
        ):
            self.assertEqual(ask_user(self.call), "session")

    def test_a_is_not_offered_for_dangerous_commands(self) -> None:
        """危险命令的提示里不能出现 `a`。

        给一个选项、再在背后把它降级成一次性，比不提供更糟：
        用户以为"以后不用管了"，下一条 `rm -rf` 还是照样弹出来，
        他会以为审批坏了，接着开始无脑按 y。
        """
        call = ToolCall(id="c2", name="run_shell", arguments={"command": "rm -rf build"})
        err = io.StringIO()
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
            patch("sys.stderr", err),
        ):
            self.assertEqual(ask_user(call), "once")
        self.assertNotIn("a=本会话", err.getvalue())


class ConfirmDanglingTestCase(unittest.TestCase):
    """恢复时那句「上次结果未知，还继续吗」的两个分支。"""

    def setUp(self) -> None:
        self.calls = [{"id": "c1", "name": "run_shell", "arguments": {"command": "rm a.txt"}}]

    def test_yes_continues(self) -> None:
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
            patch("builtins.print"),
        ):
            self.assertTrue(confirm_dangling(self.calls))

    def test_non_interactive_gives_up(self) -> None:
        """没人能确认「上次那个 rm 到底跑没跑」，就不能替人继续。"""
        with patch("sys.stdin.isatty", return_value=False), patch("builtins.print"):
            self.assertFalse(confirm_dangling(self.calls))


class ExitCodeTestCase(unittest.TestCase):
    """退出码是脚本调用方唯一可靠的信号，映射不能含糊。"""

    def test_completed_is_zero(self) -> None:
        self.assertEqual(exit_code_for(RunResult(final_text="ok")), 0)

    def test_denials_is_four(self) -> None:
        """做完了但有动作被拒：输出可能和成功一模一样，只能靠退出码区分。"""
        self.assertEqual(exit_code_for(RunResult(final_text="ok", denials=1)), 4)

    def test_resume_declined_is_four(self) -> None:
        """放弃恢复和「动作被拒」同类：任务都没往下做。"""
        self.assertEqual(exit_code_for(RunResult(final_text="", reason="resume_declined")), 4)

    def test_max_steps_is_five(self) -> None:
        self.assertEqual(exit_code_for(RunResult(final_text="", reason="max_steps")), 5)

    def test_max_steps_wins_over_denial(self) -> None:
        """两个都成立时报「没做完」：比「被拦了一下」更接近真相。"""
        self.assertEqual(exit_code_for(RunResult(final_text="", reason="max_steps", denials=2)), 5)

    def test_context_overflow_is_six(self) -> None:
        """上下文装满要单独一个码。

        它和 5（步数用尽）在输出上都是"没做完"，但处置方式完全相反：
        5 可以调大 --max-steps 重跑，6 必须拆任务或换读法——重跑一百次也一样。
        """
        self.assertEqual(exit_code_for(RunResult(final_text="", reason="context_overflow")), 6)
        # 它也比"有动作被拒"更根本：先解决装不下的问题，才谈得上做没做完
        self.assertEqual(
            exit_code_for(RunResult(final_text="", reason="context_overflow", denials=3)), 6
        )


class ConfirmPlanTestCase(unittest.TestCase):
    """计划模式的那句「批准吗」。它和审批门问的不是同一件事：
    审批问"这个动作能做吗"，这里问"这个方向对不对"。"""

    def test_yes_approves(self) -> None:
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
            patch("builtins.print"),
        ):
            self.assertTrue(confirm_plan("计划：新建 b.txt"))

    def test_empty_answer_is_no(self) -> None:
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value=""),
            patch("builtins.print"),
        ):
            self.assertFalse(confirm_plan("计划：新建 b.txt"))

    def test_non_interactive_does_not_auto_execute(self) -> None:
        """没人能读计划，就不能替人批准——这和"非交互一律拒绝写文件"是同一条原则。"""
        with patch("sys.stdin.isatty", return_value=False), patch("builtins.print"):
            self.assertFalse(confirm_plan("计划：新建 b.txt"))


class ResolvePolicyTestCase(unittest.TestCase):
    """模式从哪来：命令行 > 会话记录 > 默认。

    这三条优先级必须固定，否则"我明明写了 --mode"会被历史设置悄悄盖掉，
    或者"我上次设了只读"在恢复时消失。
    """

    def args(self, mode=None, plan=None) -> Namespace:
        return Namespace(mode=mode, plan=plan)

    def test_explicit_mode_wins_over_session(self) -> None:
        session = Session.memory()
        session.meta["mode"] = "read-only"
        self.assertEqual(resolve_policy(self.args(mode="auto-edit"), session), ("auto-edit", False))

    def test_session_mode_is_inherited(self) -> None:
        session = Session.memory()
        session.meta["mode"] = "read-only"
        self.assertEqual(resolve_policy(self.args(), session)[0], "read-only")

    def test_default_when_nothing_recorded(self) -> None:
        self.assertEqual(resolve_policy(self.args(), Session.memory())[0], DEFAULT_MODE)

    def test_plan_mode_inherited_and_overridable(self) -> None:
        session = Session.memory()
        session.meta["plan_mode"] = True
        self.assertTrue(resolve_policy(self.args(), session)[1])
        # --no-plan 是唯一的"明确关掉"的方式；不给就是沿用
        self.assertFalse(resolve_policy(self.args(plan=False), session)[1])

    def test_corrupt_recorded_mode_falls_back_loudly(self) -> None:
        """meta 被手改坏时要退回默认，但不能静默——静默等于骗人。"""
        session = Session.memory()
        session.meta["mode"] = "readonly"  # 少个连字符
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            mode, _ = resolve_policy(self.args(), session)
        self.assertEqual(mode, DEFAULT_MODE)
        self.assertIn("无法识别", stderr.getvalue())


class PlanModeCliTestCase(unittest.TestCase):
    """--plan 的完整一轮：只出计划 → 批准 → 在同一个会话里执行。

    用假模型脚本跑：这里要验证的是 CLI 的编排（批准后是不是真的又跑了一次、
    是不是在同一个会话里），而不是模型聪不聪明。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        Path("a.txt").write_text("hello\n", encoding="utf-8")

        # 两轮各两次回复：第一轮被计划模式拦住后给出计划，第二轮真的写
        script = [
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x\n"}}]},
            {"text": "计划：新建 b.txt，内容为 x。"},
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x\n"}}]},
            {"text": "写好了。"},
        ]
        Path("script.json").write_text(json.dumps(script), encoding="utf-8")

    def tearDown(self) -> None:
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def test_approved_plan_is_executed_in_same_session(self) -> None:
        with patch("builtins.print"), patch("guocoding.__main__.confirm_plan", return_value=True):
            code = main(["--fake", "script.json", "--mode", "auto-edit", "--plan", "写个 b.txt"])

        self.assertEqual(code, 0)
        self.assertEqual(Path("b.txt").read_text(encoding="utf-8"), "x\n")
        # 两轮必须落在同一个会话目录里，否则"计划批了"这件事对模型不可见
        sessions = list((Path.cwd() / ".agent" / "sessions").iterdir())
        self.assertEqual(len(sessions), 1)

    def test_declined_plan_writes_nothing(self) -> None:
        with patch("builtins.print"), patch("guocoding.__main__.confirm_plan", return_value=False):
            code = main(["--fake", "script.json", "--mode", "auto-edit", "--plan", "写个 b.txt"])

        # 用户没批，但任务本身（"给个计划"）是完成了的 → 0 而不是 4
        self.assertEqual(code, 0)
        self.assertFalse(Path("b.txt").exists())

    def test_unknown_mode_is_rejected_by_argparse(self) -> None:
        """拼错的模式名要在启动时就报错，不能悄悄退化成 ask。"""
        with (
            patch("builtins.print"),
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(SystemExit),
        ):
            main(["--fake", "script.json", "--mode", "readonly", "随便"])

    def test_resume_inherits_permission_mode(self) -> None:
        """第一次显式只读，第二次 --resume 不带 --mode：必须还是只读。

        这是"权限记忆"的端到端证据：光看 meta 里存了字段不算，得看第二次运行
        的审批事件里 mode 到底是什么。
        """
        with patch("builtins.print"), patch("guocoding.__main__.confirm_plan", return_value=False):
            first = main(["--fake", "script.json", "--mode", "read-only", "写个 b.txt"])
        self.assertEqual(first, 4)  # 被 read-only 拒了
        self.assertFalse(Path("b.txt").exists())

        session_dir = next((Path.cwd() / ".agent" / "sessions").iterdir())
        Path("again.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x\n"}}]},
                    {"text": "还是不行。"},
                ]
            ),
            encoding="utf-8",
        )

        printed: list[str] = []
        with patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            second = main(["--fake", "again.json", "--resume", session_dir.name, "再试一次"])

        self.assertEqual(second, 4)
        self.assertTrue(any("沿用会话" in line for line in printed))
        events = [
            json.loads(line)
            for line in (session_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        approvals = [event for event in events if event["type"] == "approval"]
        self.assertTrue(approvals)
        self.assertEqual(approvals[-1]["mode"], "read-only")


class PackagingTestCase(unittest.TestCase):
    """打包元信息与实际代码不能各说各话。

    为什么值得测：`pyproject.toml` 里的版本写法和 `__init__.py` 里的版本
    是唯一一对"必然会被改两次"的地方。漏改一处的后果是
    `pip show` 说 0.2.0、程序说 0.1.0——这种不一致查起来极浪费时间，
    因为两边看起来都对。
    """

    root = Path(__file__).resolve().parent.parent

    def test_version_is_defined_once(self) -> None:
        try:
            import tomllib
        except ModuleNotFoundError:  # 3.10 没有 tomllib
            self.skipTest("需要 Python 3.11+ 的 tomllib 才能读 pyproject")

        project = tomllib.loads((self.root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["dynamic"], ["version"], "版本应由 __init__.py 提供")
        # 静态写死一个 version 会盖掉 dynamic，而且没人会记得同步它
        self.assertNotIn("version", project)

        from guocoding import __version__

        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")

    def test_entry_point_is_importable(self) -> None:
        """`guocoding = guocoding.__main__:main` 必须真的能解析到。

        打错一个字母，`pip install` 什么都不报，直到用户敲下命令才看到
        ModuleNotFoundError——而那时他已经在另一个项目目录里了。
        """
        from guocoding.__main__ import main

        self.assertTrue(callable(main))

    def test_version_flag_does_not_need_config(self) -> None:
        """`--version` 必须在读 .env、建会话之前就返回。

        否则"我想看看装的哪个版本"会先收到一句"没有找到 DEEPSEEK_API_KEY"。
        """
        out = io.StringIO()
        with patch("sys.stdout", out), self.assertRaises(SystemExit) as caught:
            main(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("guocoding", out.getvalue())

    def test_no_third_party_dependencies(self) -> None:
        """零依赖是硬约束：`dependencies` 一旦多一行，安装门槛就变了。"""
        try:
            import tomllib
        except ModuleNotFoundError:
            self.skipTest("需要 Python 3.11+ 的 tomllib")

        project = tomllib.loads((self.root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["dependencies"], [])


if __name__ == "__main__":
    unittest.main()
