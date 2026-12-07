"""常驻 REPL 的测试。

三条主线：**连续对话真的连续**（第二轮能看到第一轮的工具输出）、
**命令真的改了策略**（`/mode` 之后写文件被拒）、**失败不退出**（中断一轮还能接着说）。

为什么这里要自己造一个 Provider 包装而不是直接用 FakeProvider：
连续性只能从"第二轮收到的 messages"里看出来，而 FakeProvider 只管按脚本回放，
不看输入。包一层把每次收到的 messages 记下来，比事后从事件里反推更直接。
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
from guocoding.context import ContextBudget
from guocoding.loop import TurnLoop
from guocoding.output import Emitter
from guocoding.providers import FakeProvider, ModelReply, Provider
from guocoding.repl import Repl
from guocoding.store import Session


class Recording(Provider):
    """把每次收到的 messages 抄一份再转给内层 provider。

    必须深拷贝：messages 是同一个列表，loop 跑完会往里 append，
    不拷贝的话"第一轮收到的上下文"会随着第二轮长大，断言就永远成立。
    """

    def __init__(self, inner: Provider):
        self.inner = inner
        self.received: list[list[dict]] = []

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        self.received.append(copy.deepcopy(messages))
        return self.inner.complete(messages, tools)


class Flaky(Provider):
    """第一轮抛 KeyboardInterrupt，之后正常。用来验证"打断不退出 REPL"。"""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        self.calls += 1
        if self.calls == 1:
            raise KeyboardInterrupt
        return ModelReply(text="接着说完了。")


def feed(values: list[str]):
    """按顺序发答案，用完了就 EOF（等价于用户按了 Ctrl+D）。"""
    queue = list(values)

    def ask(_prompt: str) -> str:
        if not queue:
            raise EOFError
        return queue.pop(0)

    return ask


class ReplCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "a.txt").write_text("one\n", encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, script: list[dict] | Provider, answers: list[str], *, first: str | None = None, **kwargs):
        provider = Recording(FakeProvider(script)) if isinstance(script, list) else script
        session = Session.memory()
        loop = TurnLoop(
            provider=provider,
            workspace=self.ws,
            session=session,
            approver=lambda call: True,
            budget=ContextBudget(),
            **kwargs,
        )
        said: list[str] = []
        repl = Repl(loop, session, Emitter(), first=first, ask=feed(answers), say=said.append)
        return repl, loop, provider, said

    def run_repl(self, repl: Repl) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = repl.run()
        return code, buffer.getvalue()


class ConversationTestCase(ReplCase):
    def test_second_turn_sees_first_turn_output(self) -> None:
        """连续对话的判据是上下文，不是"没报错"。

        第二轮收到的 messages 里必须有第一轮那条 tool 消息——否则"连续对话"
        只是同一个进程里跑了两次独立的 agent，用户会看到模型反复读同一个文件。
        """
        repl, loop, provider, _ = self.build(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "a.txt 是一行 one。"},
                {"text": "刚才读到的是 one。"},
            ],
            ["读一下 a.txt", "它是什么？", "/exit"],
        )
        code, output = self.run_repl(repl)

        self.assertEqual(code, 0)
        self.assertEqual(len(provider.received), 3, "两轮应该有 3 次模型调用（1+2）")
        second_turn = provider.received[2]
        roles = [message["role"] for message in second_turn]
        self.assertIn("tool", roles, "第二轮看不到第一轮的工具输出，上下文断了")
        # 两条 user 消息：第一轮的问题和第二轮的追问
        users = [message for message in second_turn if message["role"] == "user"]
        self.assertEqual([message["content"] for message in users], ["读一下 a.txt", "它是什么？"])
        self.assertIn("a.txt 是一行 one。", output)

    def test_resume_is_announced_only_once(self) -> None:
        """恢复只在**接管的那一刻**发生一次。

        这个 bug 真的出现过：`run()` 原来用 `session.resumed`（事件非空）判断，
        于是 REPL 每轮都发一条 resume 事件、还把预算校准序列重放一遍。
        日志里看是"每句话都在恢复"，实际是同一份会话在反复自我校准。
        """
        session = Session.memory()
        session.events.append({"seq": 1, "type": "user_message", "ts": 1.0, "text": "早先的问题"})
        loop = TurnLoop(
            provider=FakeProvider([{"text": "第一轮"}, {"text": "第二轮"}]),
            workspace=self.ws,
            session=session,
            approver=lambda call: True,
        )
        repl = Repl(loop, session, Emitter(), ask=feed(["第一句", "第二句", "/exit"]), say=lambda text: None)
        self.run_repl(repl)

        resumes = [event for event in session.events if event["type"] == "resume"]
        self.assertEqual(len(resumes), 1, f"resume 事件出现了 {len(resumes)} 次，每轮都在重新接管")
        # 那一次必须发生在最前面（第一条新事件），否则读日志的人会先看到
        # 一条没头没尾的 user_message
        self.assertEqual(session.events[1]["type"], "resume")

    def test_first_message_from_cli_argument(self) -> None:
        """`--repl "第一句"` 不该浪费一次输入。"""
        repl, _, provider, _ = self.build([{"text": "好的"}], [], first="打个招呼")
        code, _ = self.run_repl(repl)
        self.assertEqual(code, 0)
        self.assertEqual(provider.received[0][-1], {"role": "user", "content": "打个招呼"})


class CommandTestCase(ReplCase):
    def test_mode_command_changes_policy(self) -> None:
        """/mode 之后的那一轮必须按新模式判定。

        这里断的不是 `loop.mode` 这个变量，而是**真实后果**：写文件被拒、
        文件没变、退出事件里带了 read-only 的理由。变量改了但不生效，
        是这类命令最典型的失效方式。
        """
        repl, loop, _, said = self.build(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "a.txt", "content": "changed\n"}}]},
                {"text": "只读模式下我没法改。"},
            ],
            ["/mode read-only", "把 a.txt 改掉", "/exit"],
        )
        code, _ = self.run_repl(repl)

        self.assertEqual(code, 0)
        self.assertEqual(loop.mode, "read-only")
        self.assertEqual((self.ws / "a.txt").read_text(encoding="utf-8", newline=""), "one\n")
        denials = [event for event in loop.session.events if event["type"] == "approval" and event["decision"] == "deny"]
        self.assertTrue(denials, "写文件居然没被拒")
        self.assertIn("read-only", denials[0]["reason"])
        self.assertTrue(any("权限模式已切到 read-only" in line for line in said))

    def test_unknown_mode_is_rejected_without_changing(self) -> None:
        repl, loop, _, said = self.build([{"text": "不该被调用"}], ["/mode readonly", "/exit"])
        self.run_repl(repl)
        self.assertEqual(loop.mode, "ask")
        self.assertTrue(any("未知模式" in line for line in said))

    def test_plan_command_toggles(self) -> None:
        repl, loop, _, _ = self.build([{"text": "不该被调用"}], ["/plan on", "/exit"])
        self.run_repl(repl)
        self.assertTrue(loop.plan_mode)
        self.assertTrue(loop.session.meta.get("plan_mode"))
        # 用户手动开关也要留痕：翻日志时要能看出从哪一条开始它不能写文件了
        self.assertTrue(any(event["type"] == "plan_mode" and event["enabled"] for event in loop.session.events))

    def test_plan_approval_continues_in_same_session(self) -> None:
        """批准计划后接着执行，且第二轮能看到计划本身。

        这是 REPL 相对一次性模式最实在的收益：批完之后不用重开进程、
        不用重新读一遍上下文。
        """
        repl, loop, provider, _ = self.build(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "计划：把 a.txt 改成 two。"},
                {"text": "改好了。"},
            ],
            ["给 a.txt 加个标题", "y", "/exit"],
            plan_mode=True,
        )
        code, output = self.run_repl(repl)

        self.assertEqual(code, 0)
        self.assertFalse(loop.plan_mode, "批准之后计划模式应该关掉")
        self.assertIn("计划：把 a.txt 改成 two。", output)
        # 第二次 run 的上下文里要能看到"计划已批准"这句，以及计划本身
        approved_turn = provider.received[2]
        self.assertEqual(approved_turn[-1]["role"], "user")
        self.assertIn("计划已批准", approved_turn[-1]["content"])
        self.assertTrue(
            any(message.get("content") == "计划：把 a.txt 改成 two。" for message in approved_turn),
            "批准后的执行轮次里看不到原计划",
        )

    def test_plan_declined_keeps_plan_mode(self) -> None:
        repl, loop, _, said = self.build(
            [{"text": "计划：先改 a.txt。"}],
            ["改 a.txt", "n", "/exit"],
            plan_mode=True,
        )
        self.run_repl(repl)
        self.assertTrue(loop.plan_mode, "没批准就不该关掉计划模式")
        self.assertTrue(any("未批准" in line for line in said))

    def test_unknown_command_does_not_exit(self) -> None:
        repl, _, provider, said = self.build([{"text": "在。"}], ["/nope", "你在吗", "/exit"])
        code, _ = self.run_repl(repl)
        self.assertEqual(code, 0)
        self.assertTrue(any("认不出 /nope" in line for line in said))
        # 打错一个命令之后仍然能正常对话
        self.assertEqual(len(provider.received), 1)

    def test_status_reports_current_state(self) -> None:
        repl, _, _, said = self.build([{"text": "不该被调用"}], ["/mode auto-edit", "/status", "/exit"])
        self.run_repl(repl)
        status = next(line for line in said if line.startswith("会话："))
        self.assertIn("auto-edit", status)
        self.assertIn("步数上限", status)

    def test_help_lists_every_command(self) -> None:
        repl, _, _, said = self.build([{"text": "不该被调用"}], ["/help", "/exit"])
        self.run_repl(repl)
        help_text = "\n".join(said)
        for command in ("/mode", "/plan", "/status", "/exit"):
            self.assertIn(command, help_text)


class SurvivalTestCase(ReplCase):
    def test_keyboard_interrupt_keeps_repl_alive(self) -> None:
        """Ctrl+C 只打断当前这一轮。

        这一条特别容易做错：让 KeyboardInterrupt 冒到 `main` 会被翻译成退出码 3，
        用户按一次 Ctrl+C 就丢掉整段对话和已经读进上下文的所有东西。
        """
        repl, loop, provider, said = self.build(Flaky(), ["随便说点什么"])
        code, _ = self.run_repl(repl)

        self.assertEqual(code, 0)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(loop.session.meta.get("status"), "interrupted")
        self.assertTrue(any("已中断这一轮" in line for line in said))

    def test_eof_exits_cleanly(self) -> None:
        # 剧本不会被用到（没有输入就没有一轮），但 FakeProvider 不接受空脚本
        repl, _, _, _ = self.build([{"text": "不该被调用"}], [])
        code, _ = self.run_repl(repl)
        self.assertEqual(code, 0)

    def test_blank_lines_are_ignored(self) -> None:
        repl, _, provider, _ = self.build([{"text": "在。"}], ["", "   ", "说话", "/exit"])
        self.assertEqual(self.run_repl(repl)[0], 0)
        self.assertEqual(len(provider.received), 1)


class CliWiringTestCase(unittest.TestCase):
    def test_repl_rejects_machine_mode(self) -> None:
        """`--repl --json` 必须当场报错，不能挂着等一个永远不来的结果。

        这里走真的 `main()`：这个检查就写在 CLI 层，绕过它就等于没测。
        """
        buffer = io.StringIO()
        # stderr 也要接住：`_fail` 会往那里打一句人话，让它漏到测试输出里
        # 会把"全绿"的测试结果弄得像有告警
        with redirect_stdout(buffer), redirect_stderr(io.StringIO()):
            code = main(["--repl", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(buffer.getvalue().strip())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "usage")
        self.assertIn("--repl", payload["error"])


if __name__ == "__main__":
    unittest.main()
