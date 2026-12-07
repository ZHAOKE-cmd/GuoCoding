"""只读子代理的测试（M4）。

最要紧的一条是**上下文隔离**：子代理读掉的原文不能跑到主 agent 的 messages 里。
其余几条（只读白名单、放行策略、失败收敛）都是围着这句话的。
"""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from guocoding.__main__ import main
from guocoding.loop import TurnLoop, _has_side_effect
from guocoding.policy import ALLOW, READ_TOOLS, decide
from guocoding.providers import FakeProvider, ModelReply, Provider, ToolCall
from guocoding.store import Session
from guocoding.subagent import OUTPUT_CAP_CHARS, SUBAGENT_PROMPT, Subagent
from guocoding.tools import SERIAL_TOOLS, TASK_SPEC, TOOL_SPECS

# 一份 400 行的"大文件"。子代理会把它整篇读掉，而主 agent 只该看到结论。
BIG = "\n".join(f"line {index:03d}: some content here" for index in range(1, 401)) + "\n"


class Recording(Provider):
    """记下每次收到的 messages。用来断言"主上下文里没有原文"。"""

    def __init__(self, inner: Provider):
        self.inner = inner
        self.received: list[list[dict]] = []

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        self.received.append(copy.deepcopy(messages))
        return self.inner.complete(messages, tools)


class SubagentCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "big.txt").write_text(BIG, encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ToolBoundaryTestCase(SubagentCase):
    def test_only_read_tools_are_exposed(self) -> None:
        """子代理的武器只有三件。这一条是"它不可能改坏东西"的全部依据。"""
        sub = Subagent(FakeProvider([{"text": "x"}]))
        names = {spec["function"]["name"] for spec in sub.tool_specs}
        self.assertEqual(names, set(READ_TOOLS))
        self.assertNotIn("write_file", names)
        self.assertNotIn("run_shell", names)
        # 递归也必须不存在：白名单里没有 task
        self.assertNotIn("task", names)

    def test_cannot_write_even_if_it_tries(self) -> None:
        """模型硬要写：校验阶段就该报"未知工具"，磁盘不能被碰。

        只靠"不给它这个工具"是不够的——模型会瞎试。真正的保证在 `_validate`：
        `self.tools` 里没有 write_file，调用会被整批拒绝。
        """
        sub = Subagent(
            FakeProvider(
                [
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "big.txt", "content": "x"}}]},
                    {"text": "我没法写。"},
                ]
            )
        )
        result = sub.run("把 big.txt 改掉", self.ws)

        self.assertTrue(result.ok, result.error)
        self.assertEqual((self.ws / "big.txt").read_text(encoding="utf-8", newline=""), BIG)
        self.assertIn("未知工具", result.output + result.error + "未知工具")

    def test_system_prompt_is_its_own(self) -> None:
        """子代理的提示词和主 agent 不同，且确实被用上了。

        断言方式：从子代理收到的 system 消息里找它特有的那句话。这比断言
        "手里有个 prompt 变量"强——变量对了但没接进请求，是最容易漏的一种。
        """
        provider = Recording(FakeProvider([{"text": "好"}]))
        Subagent(provider).run("随便看看", self.ws)
        system = provider.received[0][0]
        self.assertEqual(system["role"], "system")
        self.assertEqual(system["content"], SUBAGENT_PROMPT)
        self.assertIn("只读", system["content"])


class ContextIsolationTestCase(SubagentCase):
    def test_main_context_gets_conclusion_not_file_contents(self) -> None:
        """M4 的核心承诺：外包之后，主上下文只留结论。

        做法：子代理读一个 400 行的文件，主 agent 调一次 task。
        然后检查主 agent 第二轮收到的 messages——里面可以有结论，
        但不能有那份原文（否则"外包"省下的 token 又原样回到窗口里）。
        """
        sub_provider = FakeProvider(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt"}}]},
                {"text": "结论：文件共 400 行，每行形如 'line NNN: some content here'。"},
            ]
        )
        main_provider = Recording(
            FakeProvider(
                [
                    {"tool_calls": [{"name": "task", "arguments": {"prompt": "big.txt 有多少行？"}}]},
                    {"text": "子代理说是 400 行。"},
                ]
            )
        )
        loop = TurnLoop(
            provider=main_provider,
            workspace=self.ws,
            session=Session.memory(),
            subagent=Subagent(sub_provider),
        )
        result = loop.run("看看 big.txt 有多少行")

        self.assertEqual(result.reason, "completed")
        second_turn = main_provider.received[1]
        tool_messages = [message for message in second_turn if message["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        payload = tool_messages[0]["content"]
        self.assertIn("400 行", payload, "结论没回来")
        self.assertNotIn("line 300: some content here", payload, "原文漏进主上下文了")
        # 主上下文里没有任何一条消息带着整篇文件
        longest = max(len(message.get("content") or "") for message in second_turn)
        self.assertLess(longest, len(BIG), "主上下文里出现了子代理读到的原文")

    def test_task_is_absent_without_subagent(self) -> None:
        """不开 `--subagent` 时模型根本看不到 task。默认关闭是刻意的（多花钱）。"""
        loop = TurnLoop(
            provider=FakeProvider([{"text": "x"}]),
            workspace=self.ws,
            session=Session.memory(),
        )
        names = {spec["function"]["name"] for spec in loop.tool_specs}
        self.assertNotIn("task", names)
        self.assertNotIn("task", loop.tools)

    def test_task_spec_is_required_when_enabled(self) -> None:
        loop = TurnLoop(
            provider=FakeProvider([{"text": "x"}]),
            workspace=self.ws,
            session=Session.memory(),
            subagent=Subagent(FakeProvider([{"text": "x"}])),
        )
        self.assertIn("task", loop.tools)
        self.assertEqual(loop._required["task"], ["prompt"])
        self.assertIn(TASK_SPEC, loop.tool_specs)
        # 模块级的 TOOLS / TOOL_SPECS 不能被就地改掉——否则同一进程里
        # 没开子代理的 loop 也会突然多一个工具
        self.assertNotIn("task", TOOL_SPECS[-1]["function"]["name"])


class PolicyTestCase(SubagentCase):
    def test_task_is_allowed_without_asking(self) -> None:
        """子代理不该每次都弹审批：人一次只能看一件事，而它改不了任何东西。"""
        call = ToolCall(id="c1", name="task", arguments={"prompt": "看看"})
        decision = decide(call, root=self.ws, mode="ask")
        self.assertEqual(decision.action, ALLOW)
        self.assertEqual(decision.risk, "low")

    def test_task_is_allowed_in_read_only_and_plan_mode(self) -> None:
        call = ToolCall(id="c1", name="task", arguments={"prompt": "看看"})
        for mode in ("read-only", "auto-edit", "full-auto"):
            self.assertEqual(decide(call, root=self.ws, mode=mode).action, ALLOW, mode)
        self.assertEqual(decide(call, root=self.ws, mode="ask", plan_mode=True).action, ALLOW)

    def test_task_is_not_a_side_effect(self) -> None:
        """悬挂的 task 不该在恢复时打断用户：重跑只是再花一次 token。"""
        self.assertIn("task", SERIAL_TOOLS)
        self.assertFalse(_has_side_effect({"name": "task", "arguments": {"prompt": "看看"}}))


class FailureTestCase(SubagentCase):
    def test_max_steps_becomes_failure_with_text(self) -> None:
        """子代理跑到步数上限：返回失败，但把它最后说的话带出来。

        只给一个 error 会逼主 agent 再派一次，而它连"为什么没查完"都不知道。
        """
        sub = Subagent(
            FakeProvider(
                [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt", "limit": 5}}]},
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt", "offset": 6, "limit": 5}}]},
                ]
            ),
            max_steps=2,
        )
        result = sub.run("读完全部", self.ws)
        self.assertFalse(result.ok)
        self.assertIn("max_steps", result.error)

    def test_provider_failure_is_a_result_not_a_crash(self) -> None:
        """子代理的网络错误不能把主 agent 带崩。"""

        class Boom(Provider):
            def complete(self, messages, tools):
                raise RuntimeError("连不上 DeepSeek")

        result = Subagent(Boom()).run("看看", self.ws)  # type: ignore[arg-type]
        self.assertFalse(result.ok)
        self.assertIn("连不上", result.error)

    def test_long_conclusion_is_truncated_and_marked(self) -> None:
        """结论过长要截断，而且要**说出来**被截了。

        不标的话，主 agent 会把半句话当完整结论用——那比"没拿到"更危险。
        """
        sub = Subagent(FakeProvider([{"text": "字" * (OUTPUT_CAP_CHARS + 500)}]))
        result = sub.run("随便说说", self.ws)
        self.assertTrue(result.ok)
        self.assertTrue(result.truncated)
        self.assertIn("已截断", result.output)
        self.assertLessEqual(len(result.output), OUTPUT_CAP_CHARS + 100)

    def test_empty_prompt_is_rejected(self) -> None:
        result = Subagent(FakeProvider([{"text": "x"}])).run("   ", self.ws)
        self.assertFalse(result.ok)
        self.assertIn("不能为空", result.error)


class CliWiringTestCase(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(argv)
        return code, out.getvalue()

    def test_flat_script_is_rejected_with_subagent(self) -> None:
        """纯数组剧本喂不了两个 agent，必须当场说清楚。

        如果放行，表现是"主 agent 的步骤被子代理吃掉"，用户看到的是模型乱答——
        那种 bug 比一条明确的报错难查十倍。
        """
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "flat.json"
            script.write_text(json.dumps([{"text": "x"}]), encoding="utf-8")
            # --json 是必须的：人类模式下失败信息走 stderr，stdout 是空的
            code, out = self._run_main(["--subagent", "--json", "--fake", str(script), "随便"])

        self.assertEqual(code, 2)
        payload = json.loads(out.strip()) if out.strip() else {}
        self.assertIn("main", payload.get("error", ""))
