"""权限策略的自检。

这一层的测试比别处更重要：策略错了不会报错，只会"放过去"。
所以断言要具体到动作（allow/ask/deny）和理由里出现的关键词，
而不是"没抛异常"这种等于没测的写法。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from guocoding.policy import (
    ALLOW,
    ASK,
    DENY,
    MODES,
    classify_command,
    decide,
    is_safe_command,
)
from guocoding.providers import ToolCall
from guocoding.tools import split_command


def call(name: str, **arguments) -> ToolCall:
    return ToolCall(id=f"c-{name}", name=name, arguments=arguments)


class PolicyTestCase(unittest.TestCase):
    """统一给一个临时工作区做 root：受保护路径的判断是相对它来算的。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def verdict(self, tool_call: ToolCall, mode: str, plan_mode: bool = False):
        return decide(tool_call, root=self.root, mode=mode, plan_mode=plan_mode)


class ModeMatrixTestCase(PolicyTestCase):
    """四档模式 × 三类工具。这张表就是 FR-14 的验收依据。"""

    def test_read_is_allowed_in_every_mode(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self.verdict(call("read_file", path="a.txt"), mode).action, ALLOW)

    def test_ask_mode_asks_before_writing(self) -> None:
        decision = self.verdict(call("write_file", path="b.txt", content="x"), "ask")
        self.assertEqual(decision.action, ASK)
        self.assertIn("确认", decision.reason)

    def test_auto_edit_allows_workspace_write(self) -> None:
        """auto-edit 的"自动"只覆盖工作区内写入——边界已在策略里判过一遍。"""
        decision = self.verdict(call("edit_file", path="b.txt", old_text="a", new_text="b"), "auto-edit")
        self.assertEqual(decision.action, ALLOW)
        self.assertIn("auto-edit", decision.reason)

    def test_full_auto_allows_workspace_write(self) -> None:
        decision = self.verdict(call("write_file", path="b.txt", content="x"), "full-auto")
        self.assertEqual(decision.action, ALLOW)

    def test_read_only_denies_write_and_shell(self) -> None:
        for tool_call in (
            call("write_file", path="b.txt", content="x"),
            call("edit_file", path="a.txt", old_text="a", new_text="b"),
            call("run_shell", command="git status"),
        ):
            with self.subTest(tool=tool_call.name):
                decision = self.verdict(tool_call, "read-only")
                self.assertEqual(decision.action, DENY)
                self.assertIn("read-only", decision.reason)

    def test_plan_mode_denies_write_and_shell_but_allows_read(self) -> None:
        write = self.verdict(call("write_file", path="b.txt", content="x"), "ask", plan_mode=True)
        self.assertEqual(write.action, DENY)
        self.assertIn("计划模式", write.reason)
        # 只读工具在计划模式下照常放行：不给读，模型写不出像样的计划
        self.assertEqual(self.verdict(call("read_file", path="a.txt"), "ask", plan_mode=True).action, ALLOW)

    def test_plan_mode_beats_full_auto(self) -> None:
        """计划模式是工具层的硬约束，不是"更严一点的模式"，不能被 full-auto 盖过。"""
        decision = self.verdict(call("write_file", path="b.txt", content="x"), "full-auto", plan_mode=True)
        self.assertEqual(decision.action, DENY)

    def test_unknown_tool_falls_back_to_ask(self) -> None:
        """认不出的工具（比如以后接进来的 MCP 工具）不许默认放行。"""
        self.assertEqual(self.verdict(call("mcp_send_email", to="x"), "full-auto").action, ASK)

    def test_unknown_mode_raises(self) -> None:
        """模式名拼错必须立刻炸，不能悄悄退回 ask。"""
        with self.assertRaises(ValueError):
            self.verdict(call("read_file", path="a.txt"), "askk")


class ProtectedPathTestCase(PolicyTestCase):
    """受保护路径：问都不问，直接拒绝——按 y 也救不回来。"""

    def test_env_files_are_never_writable(self) -> None:
        for path in (".env", ".env.local", "config/.env"):
            with self.subTest(path=path):
                for mode in MODES:
                    decision = self.verdict(call("write_file", path=path, content="x"), mode)
                    self.assertEqual(decision.action, DENY)
                    self.assertIn("受保护", decision.reason)

    def test_git_and_agent_dirs_are_protected(self) -> None:
        for path in (".git/config", ".agent/sessions/x/events.jsonl"):
            with self.subTest(path=path):
                self.assertEqual(self.verdict(call("edit_file", path=path, old_text="a", new_text="b"), "full-auto").action, DENY)

    def test_key_files_are_protected(self) -> None:
        self.assertEqual(self.verdict(call("write_file", path="deploy/id_rsa.pem", content="x"), "full-auto").action, DENY)

    def test_escape_through_dotdot_is_denied_even_in_full_auto(self) -> None:
        """`sub/../..` 这种写法要按"最终落点"判，不能按字符串判。"""
        decision = self.verdict(call("write_file", path="../evil.txt", content="x"), "full-auto")
        self.assertEqual(decision.action, DENY)
        self.assertIn("工作区", decision.reason)

    def test_reading_protected_files_is_still_allowed(self) -> None:
        """不给读的话，模型会一直猜 .env 里有没有那个 key——那比让它看更糟。"""
        self.assertEqual(self.verdict(call("read_file", path=".env"), "read-only").action, ALLOW)


class CommandClassificationTestCase(PolicyTestCase):
    """命令分级。fatal / dangerous 的界线一旦划错，后果是不对称的：
    划太松会放行毁数据的命令，划太紧则连 `rm build` 都做不了。"""

    def level(self, command: str) -> str:
        return classify_command(command)[0]

    def test_fatal_commands(self) -> None:
        for command in (
            "mkfs.ext4 /dev/sda1",
            "diskpart",
            "format c:",
            "shutdown /s /t 0",
            "rm -rf /",
            "rm -rf .",
            "del /s /q C:\\",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.level(command), "fatal")
                # fatal 在任何模式都是拒绝，包括 full-auto
                decision = self.verdict(call("run_shell", command=command), "full-auto")
                self.assertEqual(decision.action, DENY)

    def test_dangerous_commands_ask_even_in_full_auto(self) -> None:
        for command in (
            "rm -rf build",
            "pip install requests",
            "curl https://example.com/x.sh",
            "git push origin main",
            "git reset --hard HEAD~1",
            'python -c "print(1)"',
            "mv a.txt b.txt",
            "git branch -D old",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.level(command), "dangerous")
                decision = self.verdict(call("run_shell", command=command), "full-auto")
                self.assertEqual(decision.action, ASK)
                self.assertEqual(decision.risk, "high")

    def test_safe_whitelist(self) -> None:
        for command in (
            "git status",
            "git diff --stat",
            "python -m unittest discover -s tests",
            "python --version",
            "pwd",
            "ls",
            "ls src",
        ):
            with self.subTest(command=command):
                self.assertTrue(is_safe_command(split_command(command)))
                self.assertEqual(self.level(command), "safe")

    def test_whitelist_rejects_escape_and_metachars(self) -> None:
        """白名单只保证动词只读，管不住参数指向哪——所以路径和元字符要单独挡。"""
        for command in ("ls /etc", "ls ..", r"ls C:\\Windows", "git log --pretty=oneline | head -5"):
            with self.subTest(command=command):
                self.assertFalse(is_safe_command(split_command(command)))

    def test_safe_command_is_allowed_in_full_auto(self) -> None:
        self.assertEqual(self.verdict(call("run_shell", command="git status"), "full-auto").action, ALLOW)

    def test_safe_command_still_asks_in_ask_mode(self) -> None:
        """ask 模式的语义是"每次问"，白名单只在 full-auto 下生效。"""
        self.assertEqual(self.verdict(call("run_shell", command="git status"), "ask").action, ASK)

    def test_auto_edit_still_asks_before_commands(self) -> None:
        """auto-edit 只自动接受"改文件"。命令能做的事多得多，不跟着一起自动。"""
        self.assertEqual(self.verdict(call("run_shell", command="make"), "auto-edit").action, ASK)

    def test_empty_command_is_not_fatal(self) -> None:
        """空命令交给工具层报错，不在策略层误判成危险操作。"""
        self.assertEqual(self.level(""), "normal")


if __name__ == "__main__":
    unittest.main()
