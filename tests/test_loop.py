"""Turn loop 的自检。

用标准库 unittest，不引 pytest：这样 `python -m unittest` 直接可跑，
学习阶段少一个环境变量（PYTHONPATH、插件、ASAN 之类）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from guocoding.context import ContextBudget
from guocoding.loop import TurnLoop
from guocoding.providers import FakeProvider, Provider
from guocoding.store import Session
from guocoding.tools import READ_CAP_BYTES, read_file


class WorkspaceCase(unittest.TestCase):
    """所有用例都在临时目录里跑，避免误读误写真实文件。

    只放夹具，不放用例。子类继承它才不会被父类的用例重复跑一遍——
    继承一个"带用例的类"，测试总数会凭空翻倍，而且失败时会看到
    同一个用例名出现两次，很难判断到底哪里坏了。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        Path("a.txt").write_text("hello guocoding\n42\n", encoding="utf-8")

    def tearDown(self) -> None:
        # 一定要切回去：read_file 用相对路径，cwd 泄漏会让后续用例读到错误位置
        os.chdir(self._old_cwd)
        self._tmp.cleanup()


class LoopTestCase(WorkspaceCase):

    def test_closed_loop(self) -> None:
        """一次 读文件 → 回答 的完整闭环，事件顺序必须对得上。"""
        provider = FakeProvider(
            [
                {"text": "我先看看。", "tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "内容是 hello guocoding。"},
            ]
        )
        result = TurnLoop(provider).run("a.txt 里写了什么")

        self.assertEqual(
            [event["type"] for event in result.events],
            ["user_message", "model_reply", "tool_call", "tool_result", "model_reply", "done"],
        )
        self.assertEqual(result.final_text, "内容是 hello guocoding。")
        self.assertTrue(result.events[3]["ok"])
        # 回灌给模型的消息里，tool 消息必须带 tool_call_id，否则真模型会对不上号
        tool_messages = [m for m in result.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertTrue(tool_messages[0]["tool_call_id"])

    def test_final_answer_without_tool(self) -> None:
        """模型直接回答时，loop 不应该凭空多要一轮。"""
        result = TurnLoop(FakeProvider([{"text": "不用读文件，答案是 42。"}])).run("随便问问")
        self.assertEqual([e["type"] for e in result.events], ["user_message", "model_reply", "done"])
        self.assertEqual(result.final_text, "不用读文件，答案是 42。")

    def test_unknown_tool_becomes_error_result(self) -> None:
        """模型点了个不存在的工具：记失败结果，别抛异常把进程带崩。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "delete_repo", "arguments": {}}]},
                {"text": "这个工具不存在。"},
            ]
        )
        result = TurnLoop(provider).run("试着删个仓库")

        failed = [e for e in result.events if e["type"] == "tool_result"]
        self.assertEqual(len(failed), 1)
        self.assertFalse(failed[0]["ok"])
        self.assertIn("未知工具", failed[0]["error"])
        # 失败之后仍然继续下一轮，模型有机会自我纠正
        self.assertEqual(result.final_text, "这个工具不存在。")

    def test_max_steps_stops_the_loop(self) -> None:
        """模型一直要工具时，步数上限必须能终止，并把原因说清楚。"""
        script = [{"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]}] * 5
        result = TurnLoop(FakeProvider(script), max_steps=2).run("一直读")

        done = result.events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["reason"], "max_steps")
        # reason 同时要进 RunResult：CLI 靠它把 5 号退出码发出去
        self.assertEqual(result.reason, "max_steps")
        self.assertEqual(len([e for e in result.events if e["type"] == "tool_call"]), 2)

    def test_read_file_truncates_large_file(self) -> None:
        """超过上限的文件必须被截断，并留下可读的标记（FR-08 / FR-49）。"""
        Path("big.txt").write_bytes(b"x" * (READ_CAP_BYTES + 500))
        result = read_file("big.txt", root=Path.cwd())

        self.assertTrue(result.ok)
        self.assertTrue(result.truncated)
        # 这一行本身就超上限，标注必须说清"只给了同一行的前半段"——
        # 只说 truncated 的话，模型会以为读到了完整一行。
        self.assertIn("单行就超过", result.output)
        # 不能声称"整行多少字节"：readline 是限长读的，那个数字只是被截断后的长度，
        # 写上去就是撒谎。能说的只有"前半段给了、后半段读不到"。
        self.assertNotIn("整行", result.output)
        # 输出长度要被压在上限附近，不能把 16KB 变成 16KB+500
        self.assertLess(len(result.output), READ_CAP_BYTES + 300)

    def test_read_file_missing_path(self) -> None:
        """文件不存在要返回失败结果，而不是抛 FileNotFoundError。"""
        result = read_file("nope.txt", root=Path.cwd())
        self.assertFalse(result.ok)
        self.assertIn("不存在", result.error)

    def test_write_then_read_back(self) -> None:
        """写工具接上之后，写进去的内容必须能被读回来——这是写路径的最小证据。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "hello\n"}}]},
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "b.txt"}}]},
                {"text": "写好了。"},
            ]
        )
        result = TurnLoop(provider, approver=lambda call: True).run("建一个 b.txt")

        self.assertEqual(Path("b.txt").read_text(encoding="utf-8"), "hello\n")
        outputs = [json.loads(m["content"]) for m in result.messages if m["role"] == "tool"]
        self.assertTrue(all(item["ok"] for item in outputs))
        self.assertEqual(outputs[1]["output"], "hello\n")

    def test_read_edit_read_closes_the_loop(self) -> None:
        """读 → 改 → 读：第二次读到的必须是改之后的内容（AC-05 的核心场景）。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "arguments": {"path": "a.txt", "old_text": "42", "new_text": "43"},
                        }
                    ]
                },
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "42 已经改成 43。"},
            ]
        )
        result = TurnLoop(provider, approver=lambda call: True).run("把 42 改成 43")

        self.assertEqual(Path("a.txt").read_text(encoding="utf-8"), "hello guocoding\n43\n")
        outputs = [json.loads(m["content"])["output"] for m in result.messages if m["role"] == "tool"]
        self.assertIn("42", outputs[0])
        self.assertIn("43", outputs[2])

    def test_invalid_call_rejects_whole_batch(self) -> None:
        """一批里有一个非法调用：整批都不执行，避免模型以为计划已经成功。"""
        provider = FakeProvider(
            [
                {
                    "tool_calls": [
                        {"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}},
                        {"name": "drop_database", "arguments": {}},
                    ]
                },
                {"text": "这批没执行。"},
            ]
        )
        result = TurnLoop(provider).run("写文件并删库")

        results = [e for e in result.events if e["type"] == "tool_result"]
        self.assertEqual(len(results), 2)
        self.assertTrue(all(not item["ok"] for item in results))
        # 关键断言：同一个批次里那个合法的写入也不能落地
        self.assertFalse(Path("b.txt").exists())

    def test_batch_reads_keep_call_order(self) -> None:
        """只读工具并行执行，但回灌顺序必须和模型请求顺序一致，否则模型会配错对。"""
        Path("b.txt").write_text("bbb", encoding="utf-8")
        provider = FakeProvider(
            [
                {
                    "tool_calls": [
                        {"name": "read_file", "arguments": {"path": "a.txt"}},
                        {"name": "read_file", "arguments": {"path": "b.txt"}},
                    ]
                },
                {"text": "两个都读完了。"},
            ]
        )
        result = TurnLoop(provider).run("读两个文件")

        outputs = [json.loads(m["content"])["output"] for m in result.messages if m["role"] == "tool"]
        self.assertEqual(len(outputs), 2)
        self.assertIn("hello guocoding", outputs[0])
        self.assertEqual(outputs[1], "bbb")

    def test_write_is_denied_without_approver(self) -> None:
        """没有审批通道时默认拒绝：库调用方必须显式给出通道才写得动文件。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}}]},
                {"text": "没写。"},
            ]
        )
        result = TurnLoop(provider).run("写个文件")

        self.assertFalse(Path("b.txt").exists())
        approval = [e for e in result.events if e["type"] == "approval"]
        self.assertEqual(len(approval), 1)
        self.assertEqual(approval[0]["decision"], "deny")
        # 拒绝要作为失败结果回灌，模型才知道「不是文件写坏了，是人不让写」
        failed = [e for e in result.events if e["type"] == "tool_result" and not e["ok"]]
        self.assertEqual(len(failed), 1)
        self.assertIn("未获批准", failed[0]["error"])

    def test_deny_cancels_whole_batch(self) -> None:
        """同一批里写被拒，只读也不执行——问一个执行一个会让用户以为整体取消了。"""
        provider = FakeProvider(
            [
                {
                    "tool_calls": [
                        {"name": "read_file", "arguments": {"path": "a.txt"}},
                        {"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}},
                    ]
                },
                {"text": "都取消了。"},
            ]
        )
        result = TurnLoop(provider).run("读一下再写")

        results = [e for e in result.events if e["type"] == "tool_result"]
        self.assertEqual(len(results), 2)
        self.assertTrue(all(not item["ok"] for item in results))
        self.assertFalse(Path("b.txt").exists())

    def test_approved_write_records_allow_event(self) -> None:
        """批准过的写操作要有 allow 事件，这是审批可审计的最小证据。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}}]},
                {"text": "写好了。"},
            ]
        )
        decisions = []
        result = TurnLoop(provider, approver=lambda call: decisions.append(call.name) or True).run("写个文件")

        self.assertEqual(decisions, ["write_file"])
        self.assertTrue(Path("b.txt").exists())
        approval = [e for e in result.events if e["type"] == "approval"]
        self.assertEqual(approval[0]["decision"], "allow")

    def test_read_does_not_ask_for_approval(self) -> None:
        """只读不该产生审批噪音，否则用户很快就开始无脑按 y。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "读完了。"},
            ]
        )
        result = TurnLoop(provider).run("读一下 a.txt")

        self.assertEqual([e for e in result.events if e["type"] == "approval"], [])

    def test_shell_is_gated_and_counted(self) -> None:
        """run_shell 属于要审批的一类：没通道时不能执行，并计入 denials。"""
        command = f'"{sys.executable}" -c "open(\'shell_ran.txt\', \'w\').write(\'x\')"'
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]},
                {"text": "命令没跑。"},
            ]
        )
        result = TurnLoop(provider).run("跑个命令")

        self.assertFalse(Path("shell_ran.txt").exists())
        self.assertEqual(result.denials, 1)
        self.assertEqual(result.reason, "completed")

    def test_approved_shell_runs(self) -> None:
        command = f'"{sys.executable}" -c "open(\'shell_ran.txt\', \'w\').write(\'x\')"'
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]},
                {"text": "跑完了。"},
            ]
        )
        result = TurnLoop(provider, approver=lambda call: True).run("跑个命令")

        self.assertTrue(Path("shell_ran.txt").exists())
        self.assertEqual(result.denials, 0)


class ModeGateTestCase(WorkspaceCase):
    """策略接进循环之后：模式必须真的改变"能不能动手"，而不只是改一句提示词。

    这批用例的共同断言是「文件到底有没有出现在磁盘上」——事件流里写
    decision=deny 只证明"判了拒绝"，证明不了"拒绝被执行层尊重"。
    """

    def test_plan_mode_turns_write_into_denial(self) -> None:
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}}]},
                {"text": "计划：新建 b.txt 并写入 x。"},
            ]
        )
        asked: list[str] = []
        loop = TurnLoop(provider, approver=lambda call: asked.append(call.name) or True, plan_mode=True)
        result = loop.run("先给个计划")

        self.assertFalse(Path("b.txt").exists())
        # 硬拒绝不该去问人：问了之后用户按 y 也照样被拒，那是最差的一种交互
        self.assertEqual(asked, [])
        # 计划模式下的拒绝是"该有的样子"，不计入 denials：
        # 否则一次成功的"只出计划"会以退出码 4 结束，脚本分不清它在等批还是出错了
        self.assertEqual(result.denials, 0)
        self.assertTrue(result.plan_mode)
        denial = [e for e in result.events if e["type"] == "tool_result"][0]
        self.assertIn("计划模式", denial["error"])

    def test_plan_mode_still_allows_reading(self) -> None:
        """计划模式下必须能读：不给读，模型写出来的计划全是猜的。"""
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                {"text": "计划：内容保持不变。"},
            ]
        )
        result = TurnLoop(provider, plan_mode=True).run("看看 a.txt 再给计划")

        self.assertTrue([e for e in result.events if e["type"] == "tool_result"][0]["ok"])
        self.assertEqual(result.denials, 0)

    def test_approving_plan_unlocks_writes_in_same_session(self) -> None:
        """计划被批准 = 把 plan_mode 关掉继续跑，不是新开一个会话。

        为什么必须是同一个会话：模型要记得自己刚才被拦过、计划是什么。
        新会话里它只会收到一句"执行上面的计划"——上面的计划已经不在上下文里了。
        """
        session = Session.memory()
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}}]},
                {"text": "计划：新建 b.txt。"},
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x"}}]},
                {"text": "写好了。"},
            ]
        )
        loop = TurnLoop(provider, approver=lambda call: True, session=session, plan_mode=True)
        first = loop.run("先给个计划")
        self.assertFalse(Path("b.txt").exists())

        loop.set_plan_mode(False)
        second = loop.run("计划已批准，执行")

        self.assertTrue(Path("b.txt").exists())
        self.assertFalse(second.plan_mode)
        self.assertTrue(any(e["type"] == "plan_mode" and e["enabled"] is False for e in second.events))
        # 重放出来的上下文里必须还有那条"计划模式拒绝"，否则模型不知道自己刚被拦过
        self.assertTrue(any(m["role"] == "tool" and "计划模式" in m["content"] for m in second.messages))

    def test_read_only_mode_denies_shell_execution(self) -> None:
        command = f'"{sys.executable}" -c "open(\'ro.txt\', \'w\').write(\'x\')"'
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]},
                {"text": "只读模式下不跑命令。"},
            ]
        )
        asked: list[str] = []
        result = TurnLoop(
            provider, approver=lambda call: asked.append(call.name) or True, mode="read-only"
        ).run("跑个命令")

        self.assertFalse(Path("ro.txt").exists())
        self.assertEqual(asked, [])
        self.assertEqual(result.denials, 1)
        self.assertIn("read-only", [e for e in result.events if e["type"] == "tool_result"][0]["error"])

    def test_auto_edit_writes_without_asking(self) -> None:
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "c.txt", "content": "y"}}]},
                {"text": "写好了。"},
            ]
        )
        asked: list[str] = []
        result = TurnLoop(
            provider, approver=lambda call: asked.append(call.name) or False, mode="auto-edit"
        ).run("写个 c.txt")

        self.assertEqual(Path("c.txt").read_text(encoding="utf-8"), "y")
        self.assertEqual(asked, [])
        # 自动放行也要留痕：审计要能回答"这个文件是谁在没人同意的情况下改的"
        approval = [e for e in result.events if e["type"] == "approval"][0]
        self.assertEqual(approval["decision"], "allow")
        self.assertIn("auto-edit", approval["reason"])

    def test_full_auto_runs_whitelisted_shell_without_asking(self) -> None:
        command = f'"{sys.executable}" --version'
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]},
                {"text": "版本查到了。"},
            ]
        )
        asked: list[str] = []
        result = TurnLoop(
            provider, approver=lambda call: asked.append(call.name) or False, mode="full-auto"
        ).run("看看 python 版本")

        self.assertEqual(asked, [])
        self.assertTrue([e for e in result.events if e["type"] == "tool_result"][0]["ok"])

    def test_full_auto_still_asks_for_dangerous_shell(self) -> None:
        """最松的一档也不自动执行危险命令：内联代码能干的事没有上限。"""
        command = f'"{sys.executable}" -c "open(\'d.txt\', \'w\').write(\'x\')"'
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]},
                {"text": "没跑。"},
            ]
        )
        asked: list[str] = []
        result = TurnLoop(
            provider, approver=lambda call: asked.append(call.name) or False, mode="full-auto"
        ).run("跑个内联脚本")

        self.assertEqual(asked, ["run_shell"])
        self.assertFalse(Path("d.txt").exists())
        self.assertEqual(result.denials, 1)


    def test_run_records_policy_in_meta(self) -> None:
        """每轮开始时把生效的模式写进 meta：恢复时要能接上用户上次的选择。"""
        session = Session.memory()
        provider = FakeProvider([{"text": "好"}])
        TurnLoop(provider, session=session, mode="read-only", plan_mode=True).run("看看")

        self.assertEqual(session.meta["mode"], "read-only")
        self.assertTrue(session.meta["plan_mode"])
        self.assertEqual(session.meta["status"], "completed")

    def test_leaving_plan_mode_is_persisted(self) -> None:
        """批准计划之后 meta 必须跟着改，否则恢复出来又退回计划模式。"""
        session = Session.memory()
        loop = TurnLoop(FakeProvider([{"text": "计划好了"}]), session=session, plan_mode=True)
        loop.run("先给计划")
        self.assertTrue(session.meta["plan_mode"])

        loop.set_plan_mode(False)
        self.assertFalse(session.meta["plan_mode"])


class _CountingProvider(Provider):
    """包一层，只为了数"到底发出过几次请求"。

    用 FakeProvider 的内部下标做断言是拿实现细节当契约：它一改，
    测试就会因为无关的原因挂掉。这里只认公开的 complete。
    """

    def __init__(self, inner: Provider):
        self.inner = inner
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        return self.inner.complete(messages, tools)


class ContextBudgetLoopTestCase(WorkspaceCase):
    """循环和预算层的接缝：谁在什么时候调 fit、淘汰有没有伤到事件日志。"""

    def test_overflow_stops_before_any_request(self) -> None:
        """装不下就不要发。发出去只会拿到 400，而用户看到的是看不懂的网络错误。"""
        provider = _CountingProvider(FakeProvider([{"text": "不该走到这里"}]))
        loop = TurnLoop(
            provider,
            max_steps=3,
            budget=ContextBudget(window=400, output_reserve=0),
        )

        result = loop.run("系" * 2_000)

        self.assertEqual(result.reason, "context_overflow")
        self.assertEqual(provider.calls, 0)
        # 停下来还得说清怎么办，不能只留一个错误码
        self.assertIn("上下文", result.final_text)
        self.assertIn("offset/limit", result.final_text)

    def test_compaction_keeps_event_log_intact(self) -> None:
        """淘汰只改发给模型的 messages；事件里的原始输出一个字都不能少。

        这是 M2 定的底线：事件是恢复时的唯一事实来源。为了省 token 删掉它，
        等于拿可恢复性换一次请求的成功——那笔交易永远是亏的。
        """
        Path("big.txt").write_text("x" * 16_000, encoding="utf-8")
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt"}}]},
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt"}}]},
                {"text": "同一个文件看了两遍，没变化。"},
            ]
        )
        loop = TurnLoop(
            provider,
            max_steps=5,
            budget=ContextBudget(window=9_000, output_reserve=0),
        )

        result = loop.run("把 big.txt 读两遍")

        self.assertEqual(result.reason, "completed")
        # 确实淘汰过：否则这条用例什么都没证明
        compacted = [e for e in result.events if e["type"] == "context_compacted"]
        self.assertEqual(len(compacted), 1)
        self.assertEqual(compacted[0]["evicted"][0]["id"], "call_1_1")

        # 事件日志里的原文仍然完整（16000 字符，不是占位符）
        tool_events = [e for e in result.events if e["type"] == "tool_result"]
        self.assertGreater(len(tool_events), len(compacted[0]["evicted"]))
        self.assertGreater(max(len(e["content"]) for e in tool_events), 15_000)

        # 而发给模型的上下文里，最旧那条已经变成指针
        contents = [message.get("content") or "" for message in result.messages]
        self.assertTrue(any("预算淘汰" in text for text in contents))
        self.assertTrue(any("offset/limit" in text for text in contents))

    def test_model_reply_carries_context_reading(self) -> None:
        """每轮回复都要带上下文读数：这是唯一能让人"看见"烧了多少的地方。"""
        result = TurnLoop(
            FakeProvider([{"text": "好"}]),
            budget=ContextBudget(window=100_000),
        ).run("你好")

        reply = [e for e in result.events if e["type"] == "model_reply"][0]
        self.assertIn("context", reply)
        self.assertTrue(reply["context"]["estimated"])  # 假模型没有 usage
        self.assertGreater(reply["context"]["percent"], 0)
        # RunResult 里带的是同一份读数，CLI 打总账用它
        self.assertEqual(result.context["prompt_tokens"], reply["context"]["prompt_tokens"])


class ResumeBudgetTestCase(WorkspaceCase):
    """恢复会话时，预算的估算系数要从历史里重放出来。

    这条测的是"接线"而不是算法：warm_up() 本身在 test_context 里验过，
    但如果 run() 忘了在 resume 时调它，算法写得再对也没用——
    而漏调的后果不会报错，只会让"恢复前后淘汰结果不同"这种事悄悄发生。
    """

    def test_resume_replays_calibration_from_events(self) -> None:
        session = Session.create(Path.cwd())
        session.write("user_message", text="读 a.txt")
        session.write(
            "model_reply",
            step=1,
            text="a.txt 里是 hello。",
            tool_calls=[],
            usage={"prompt_tokens": 3_000},
            # 真实值是估算的 3 倍：这是刻意造出来的偏差
            context={"raw_tokens": 1_000},
        )
        session.write("done", reason="completed", steps=1)
        session_id = session.id
        session.close()

        budget = ContextBudget(window=100_000)
        resumed = Session.load(Path.cwd(), session_id)
        loop = TurnLoop(FakeProvider([{"text": "好的"}]), session=resumed, budget=budget)
        loop.run("继续")
        # 句柄要显式关：不关的话 Windows 上清理临时目录会失败（文件被占用），
        # 表现为一个和本用例无关的 PermissionError。
        resumed.close()

        # 系数必须被历史拉高（平滑系数 0.4 → 1.0 + 0.4*(3-1) = 1.8）
        self.assertGreater(budget.ratio, 1.5)
        self.assertEqual(budget.samples, 1)

    def test_fresh_session_does_not_fake_history(self) -> None:
        """全新会话没有历史可重放：系数必须停在 1.0，不能"借"到别的会话的。"""
        budget = ContextBudget(window=100_000)
        TurnLoop(FakeProvider([{"text": "好的"}]), budget=budget).run("你好")
        self.assertEqual(budget.ratio, 1.0)


class GrantTestCase(WorkspaceCase):
    """审批粒度：一次 / 本会话 / 拒绝。

    为什么这件事值得做：审批最怕的不是"问得太多"或"问得太少"，而是
    **问得没有信息量**。同一类写入连问五次之后，第六次（恰好是 `rm -rf`）
    也会被回车带走。"本会话同类不再问"是为了把注意力留给真正危险的那次。
    """

    def script(self, *commands: str) -> list[dict]:
        """一串"执行命令"的剧本，最后收尾。"""
        return [
            {"tool_calls": [{"name": "run_shell", "arguments": {"command": command}}]}
            for command in commands
        ] + [{"text": "都跑完了。"}]

    def test_session_grant_silences_the_same_kind(self) -> None:
        """第一次答 session，同类命令第二次不再问。"""
        asked: list[str] = []

        def approver(call):
            asked.append(str(call.arguments.get("command")))
            return "session"

        loop = TurnLoop(
            FakeProvider(self.script("python --version", "python --version")),
            mode="ask",
            approver=approver,
        )
        result = loop.run("看两次版本")

        self.assertEqual(len(asked), 1, f"第二次不该再问，实际问了 {asked}")
        second = [event for event in result.events if event["type"] == "approval"][-1]
        self.assertEqual(second["scope"], "session")
        self.assertIn("沿用本会话的授权", second["reason"])

    def test_once_keeps_asking(self) -> None:
        """答 y 就是 y：下一次同类操作照问，否则用户分不清两个选项的区别。"""
        asked: list[str] = []

        def approver(call):
            asked.append(str(call.arguments.get("command")))
            return "once"

        loop = TurnLoop(
            FakeProvider(self.script("python --version", "python --version")),
            mode="ask",
            approver=approver,
        )
        loop.run("看两次版本")
        self.assertEqual(len(asked), 2)

    def test_dangerous_command_is_never_remembered(self) -> None:
        """危险命令即使答了 session 也只算这一次。

        这不是"用户的选择被无视"，而是这类操作本来就不提供那个选项
        （CLI 的提示里也没有 `a`）。loop 这一层的降级是第二道保险：
        万一有别的审批通道说 session，也不会把 `rm -rf` 变成免检。
        """
        asked = 0

        def approver(call):
            nonlocal asked
            asked += 1
            return "session"

        loop = TurnLoop(
            FakeProvider(self.script("rm -rf build", "rm -rf build")),
            mode="ask",
            approver=approver,
        )
        result = loop.run("删两次 build")

        self.assertEqual(asked, 2, "危险命令的授权不该被记住")
        approvals = [event for event in result.events if event["type"] == "approval"]
        self.assertTrue(all(event["scope"] == "once" for event in approvals))
        self.assertIn("不接受会话级授权", approvals[-1]["reason"])

    def test_grant_does_not_survive_a_new_loop(self) -> None:
        """授权活在内存里，不写 meta：换个 TurnLoop（含 --resume）就没了。

        为什么不持久化：用户不在场时批过的范围，隔一次崩溃再默默生效，
        是最难解释的那种授权。会话可以恢复，注意力不能恢复。
        """
        session = Session.create(Path.cwd())
        provider = FakeProvider(self.script("python --version"))
        first = TurnLoop(
            provider, mode="ask", session=session, approver=lambda call: "session"
        )
        first.run("看版本")
        self.assertIn("shell:python", first.grants)
        session.close()

        reloaded = Session.load(Path.cwd(), session.id)
        asked: list[str] = []
        second = TurnLoop(
            FakeProvider(self.script("python --version")),
            mode="ask",
            session=reloaded,
            approver=lambda call: asked.append("x") or "deny",
        )
        result = second.run("再看一次版本")
        reloaded.close()

        self.assertEqual(asked, ["x"], "恢复之后必须重新问")
        self.assertEqual(result.denials, 1)

    def test_unknown_answer_is_denied(self) -> None:
        """拼错/意料之外的返回值一律拒绝：fail-closed 要一路贯彻到审批层。"""
        loop = TurnLoop(
            FakeProvider(self.script("python --version")),
            mode="ask",
            approver=lambda call: "yess",
        )
        result = loop.run("看版本")
        self.assertEqual(result.denials, 1)


if __name__ == "__main__":
    unittest.main()
