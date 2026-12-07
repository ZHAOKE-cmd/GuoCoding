"""JSON 输出（headless）的自检。

为什么这个文件值得存在：JSON 模式的价值全在"调用方能不能 `json.load` 成功"。
而破坏它的方式很隐蔽——不是字段写错（那会立刻报错），而是**某个分支上多打了
一行人话**。多一行，脚本就收到 `Expecting value: line 1 column 1`，
而这行话只在"恢复会话被拒""审批弹出"之类的少见路径上才出现。

所以这里断言的核心是两条：
1. stdout 上**恰好**一个 JSON 对象，能解析；
2. 提示、告警、事件流全部在 stderr，一个字都不许漏进 stdout。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from guocoding.__main__ import main
from guocoding.loop import RunResult
from guocoding.output import Emitter, result_payload


class EmitterTestCase(unittest.TestCase):
    """输出层的三档行为：人类可见 / JSON 静默 / 警示走 stderr。"""

    def test_json_mode_silences_human_output(self) -> None:
        """过程叙述在 JSON 模式下必须完全不出现。

        这是整个设计的核心假设。如果 info/events/answer 里任何一个漏了判断，
        stdout 就会混进中文，调用方的 json.load 当场失败。
        """
        out = io.StringIO()
        with patch("sys.stdout", out):
            emitter = Emitter(json_mode=True)
            emitter.info("权限模式：ask")
            emitter.events([{"seq": 1, "type": "done", "reason": "completed", "steps": 1}])
            emitter.answer("最终回答")

        self.assertEqual(out.getvalue(), "")

    def test_human_mode_prints_them(self) -> None:
        """非 JSON 模式一个都不能少：这些正是用户看的东西。"""
        out = io.StringIO()
        with patch("sys.stdout", out):
            emitter = Emitter(json_mode=False)
            emitter.info("权限模式：ask")
            emitter.answer("最终回答")

        text = out.getvalue()
        self.assertIn("权限模式", text)
        self.assertIn("最终回答", text)

    def test_warn_goes_to_stderr_in_both_modes(self) -> None:
        """警示不该被 JSON 模式吞掉，但也不能进 stdout。

        典型例子是"会话里记录的模式无法识别"——调用方应该知道自己在跑什么模式，
        这属于诊断信息，stderr 是它的位置。
        """
        for json_mode in (False, True):
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                Emitter(json_mode=json_mode).warn("注意：窗口配置非法")
            self.assertEqual(out.getvalue(), "", f"json_mode={json_mode} 时 stdout 被污染")
            self.assertIn("窗口配置非法", err.getvalue())

    def test_finish_outputs_exactly_once(self) -> None:
        """多输出一次是噪音，少一次脚本拿到空 stdin。

        "恰好一次"靠 `_finished` 守：计划模式下会有两次 run，很容易在两条
        返回路径上各写一次 finish。
        """
        out = io.StringIO()
        with patch("sys.stdout", out):
            emitter = Emitter(json_mode=True)
            emitter.finish({"ok": True})
            emitter.finish({"ok": False})

        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        # type 字段是有意加上的：让 --json 的那一行和 --jsonl 的最后一行结构完全一致，
        # 调用方写一个解析器就能同时吃两种输出。
        self.assertEqual(json.loads(lines[0]), {"type": "result", "ok": True})

    def test_finish_is_silent_in_human_mode(self) -> None:
        """人类模式已经在 answer() 里打过结果了，finish 不该再吐一份 JSON。"""
        out = io.StringIO()
        with patch("sys.stdout", out):
            Emitter(json_mode=False).finish({"ok": True})
        self.assertEqual(out.getvalue(), "")


class ResultPayloadTestCase(unittest.TestCase):
    """字段语义：每个键都要能被脚本直接用，不能靠猜。"""

    def test_ok_tracks_exit_code_not_reason(self) -> None:
        """任务跑完了但有动作被拒（exit 4），对脚本来说仍然是"没成"。

        reason 保留原始语义（completed），ok 回答"这次成没成"。两个字段各管一件事：
        合成一个，脚本要么分不清"被拒"和"失败"，要么得自己维护一张码表。
        """
        result = RunResult(final_text="做了一半", reason="completed", denials=2)
        payload = result_payload(
            result, session_id="s1", mode="ask", provider="fake", exit_code=4
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "completed")
        self.assertEqual(payload["exit_code"], 4)

    def test_tool_and_model_calls_are_counted_separately(self) -> None:
        """一次 run 里工具调用数 ≠ 模型轮次。混成一个数，成本估算就会错。"""
        events = [
            {"type": "user_message", "seq": 1},
            {"type": "model_reply", "seq": 2},
            {"type": "tool_call", "seq": 3},
            {"type": "tool_result", "seq": 4},
            {"type": "model_reply", "seq": 5},
            {"type": "tool_call", "seq": 6},
            {"type": "tool_call", "seq": 7},
            {"type": "tool_result", "seq": 8},
            {"type": "tool_result", "seq": 9},
            {"type": "model_reply", "seq": 10},
        ]
        payload = result_payload(
            RunResult(final_text="好", events=events),
            session_id="s1",
            mode="ask",
            provider="fake",
            exit_code=0,
        )
        self.assertEqual(payload["model_calls"], 3)
        self.assertEqual(payload["tool_calls"], 3)

    def test_payload_never_carries_events(self) -> None:
        """事件不进 JSON：一条 tool_result 可能是 16KB，几十条就是几十 MB。

        要细节的调用方按 session_id 去读事件日志——那是唯一事实来源（M2）。
        把原文塞进 stdout 会让 json.load 吃掉整个内存，也让流式处理不可能。
        """
        payload = result_payload(
            RunResult(final_text="好", events=[{"type": "tool_result", "seq": 1, "content": "x" * 100}]),
            session_id="s1",
            mode="ask",
            provider="fake",
            exit_code=0,
        )
        self.assertNotIn("events", payload)
        self.assertEqual(payload["session_id"], "s1")

    def test_estimated_flag_is_not_hidden(self) -> None:
        """假模型的用量是估的，必须标出来——否则有人拿它去对账，然后发现对不上。

        这里用的是 `spent_estimated` 而不是 `estimated`：后者描述最后一轮，
        而 prompt_tokens / completion_tokens 是两个累计数。混用一个标记的话，
        "前两轮估、第三轮真实"的会话会被标成完全真实。
        """
        estimated = result_payload(
            RunResult(final_text="好", context={"spent_prompt": 100, "spent_estimated": True}),
            session_id="s1",
            mode="ask",
            provider="fake",
            exit_code=0,
        )
        self.assertTrue(estimated["usage"]["estimated"])
        self.assertEqual(estimated["usage"]["prompt_tokens"], 100)

        real = result_payload(
            RunResult(final_text="好", context={"spent_prompt": 100, "spent_estimated": False}),
            session_id="s1",
            mode="ask",
            provider="deepseek-flash",
            exit_code=0,
        )
        self.assertFalse(real["usage"]["estimated"])

    def test_missing_context_is_reported_as_estimated(self) -> None:
        """没有读数（比如恢复被拒、一次请求都没发）时，宁可标"估"也不冒充账单。"""
        payload = result_payload(
            RunResult(final_text="", reason="resume_declined"),
            session_id="s1",
            mode="ask",
            provider="fake",
            exit_code=4,
        )
        self.assertTrue(payload["usage"]["estimated"])
        self.assertEqual(payload["usage"]["prompt_tokens"], 0)


class JsonLinesTestCase(unittest.TestCase):
    """`--jsonl`：每行一个事件，最后一行是结论。

    它和 `--json` 的区别只有一个——**时序**。为什么值得单独测：
    "边跑边吐"意味着输出发生在循环内部，而循环里还有审批提示、告警、
    上下文淘汰这些会往 stderr 写东西的地方；只要有一处走了 print，
    stdout 就会混进人话，逐行 json.loads 当场失败。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        Path("a.txt").write_text("hello\n", encoding="utf-8")
        Path("script.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                    {"text": "读到了 hello。"},
                ]
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def run_jsonl(self, argv: list[str]) -> tuple[list[dict], int, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            patch("sys.stdin.isatty", return_value=False),
        ):
            code = main(argv)

        raw = out.getvalue()
        lines = [line for line in raw.splitlines() if line.strip()]
        # 每一行都必须是独立可解析的 JSON 对象——这是 --jsonl 的全部契约。
        # 有一行不是，说明有人往 stdout 写了人话（错误信息、提示、print 调试）。
        for index, line in enumerate(lines):
            try:
                json.loads(line)
            except json.JSONDecodeError as exc:
                self.fail(f"stdout 第 {index + 1} 行不是 JSON：{line!r}（{exc}）")
        return [json.loads(line) for line in lines], code, err.getvalue()

    def test_streams_events_and_ends_with_result(self) -> None:
        """事件先来、结论最后，且顺序和真实发生的顺序一致。"""
        events, code, _ = self.run_jsonl(["--fake", "script.json", "--jsonl", "读 a.txt"])

        self.assertEqual(code, 0)
        kinds = [event["type"] for event in events]
        # 尾部必须是 result，且只有它一个
        self.assertEqual(kinds[-1], "result")
        self.assertEqual(kinds.count("result"), 1)
        # 中间的事件按真实时序出现：用户 → 模型 → 调用 → 结果 → 模型 → 结束
        self.assertLess(kinds.index("user_message"), kinds.index("tool_call"))
        self.assertLess(kinds.index("tool_call"), kinds.index("tool_result"))
        # 关键：结论行带着完整摘要，和 --json 那一份同构
        self.assertTrue(events[-1]["ok"])
        self.assertEqual(events[-1]["final_text"], "读到了 hello。")
        self.assertGreaterEqual(events[-1]["tool_calls"], 1)

    def test_events_are_emitted_before_the_run_finishes(self) -> None:
        """事件必须在运行过程中就吐出来，而不是跑完补一份。

        这条断言的写法：把 stdout 换成"记下写入时刻"的对象，检查第一条事件
        出现时 result 还没出现过。否则 --jsonl 就只是"多行的 --json"，
        长任务在 CI 里照样黑屏。
        """
        seen: list[str] = []

        class Recorder(io.StringIO):
            def write(self, text: str) -> int:
                if text.strip():
                    seen.append(text.strip())
                return super().write(text)

        out = Recorder()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", io.StringIO()),
            patch("sys.stdin.isatty", return_value=False),
        ):
            main(["--fake", "script.json", "--jsonl", "读 a.txt"])

        self.assertGreater(len(seen), 2)
        self.assertNotEqual(json.loads(seen[0])["type"], "result")

    def test_human_narration_goes_to_stderr(self) -> None:
        """流式模式下"权限模式：…"这类人话挪到 stderr，stdout 保持纯 JSON。"""
        _, _, err = self.run_jsonl(["--fake", "script.json", "--jsonl", "读 a.txt"])
        self.assertIn("权限模式", err)
        self.assertIn("会话：", err)

    def test_failure_path_still_ends_with_result(self) -> None:
        """失败也要有结论行：调用方读最后一行就能判断成败，不用数退出码。"""
        with patch("guocoding.__main__.env.get", return_value=None):
            events, code, _ = self.run_jsonl(["--jsonl", "读 a.txt"])

        self.assertEqual(code, 2)
        self.assertEqual(events[-1]["type"], "result")
        self.assertFalse(events[-1]["ok"])
        self.assertEqual(events[-1]["reason"], "config")

    def test_json_and_jsonl_are_mutually_exclusive(self) -> None:
        """同时给两个开关会让 stdout 语义变得二义：既是行流又是单对象。"""
        with (
            patch("builtins.print"),
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(SystemExit),
        ):
            main(["--fake", "script.json", "--json", "--jsonl", "读 a.txt"])

    def test_emitter_does_not_repeat_streamed_events(self) -> None:
        """实时吐过之后再整批打一遍，就是每行重复两次。

        CLI 在收尾时会调 `emitter.events(新事件)`；流式模式下这一步必须自己
        认出"已经吐过了"，否则调用方还得去重——而去重的代码一定有人忘。
        """
        out = io.StringIO()
        with patch("sys.stdout", out):
            emitter = Emitter(jsonl=True)
            emitter.event({"seq": 1, "type": "user_message", "text": "hi"})
            emitter.events([{"seq": 1, "type": "user_message", "text": "hi"}])

        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)


class JsonCliTestCase(unittest.TestCase):
    """端到端：真跑 main()，检查 stdout 上是不是"恰好一个能解析的 JSON"。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        Path("a.txt").write_text("hello\n", encoding="utf-8")
        Path("write.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x\n"}}]},
                    {"text": "读到了 hello，也写好了 b.txt。"},
                ]
            ),
            encoding="utf-8",
        )
        Path("shell.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "run_shell", "arguments": {"command": "python -c \"print(1)\""}}]},
                    {"text": "没批准，不跑了。"},
                ]
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def run_json(self, argv: list[str]) -> tuple[dict, int, str]:
        """跑一次 main，返回 (解析出的 JSON, 退出码, stderr)。

        断言写在 helper 里而不是每个用例里：只要有一条路径漏打了人话，
        `json.loads` 就会在这里失败，而不是等调用方在生产里发现。
        """
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            # 测试环境下 stdin 未必是管道；不钉死的话 ask_user 可能真去读终端，
            # 用例会挂在这里等输入。
            patch("sys.stdin.isatty", return_value=False),
        ):
            code = main(argv)

        raw = out.getvalue()
        lines = [line for line in raw.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"stdout 必须只有一行 JSON，实际：{raw!r}")
        return json.loads(lines[0]), code, err.getvalue()

    def test_success_payload(self) -> None:
        payload, code, _ = self.run_json(
            ["--fake", "write.json", "--mode", "auto-edit", "--json", "读 a.txt 并写个 b.txt"]
        )

        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["reason"], "completed")
        self.assertEqual(payload["exit_code"], 0)
        self.assertIn("b.txt", payload["final_text"])
        self.assertEqual(payload["provider"], "fake")
        self.assertEqual(payload["mode"], "auto-edit")
        self.assertEqual(payload["tool_calls"], 2)
        # 会话 id 必须在结果里：那是调用方去读事件日志的唯一入口
        self.assertTrue(payload["session_id"])
        self.assertTrue((Path.cwd() / ".agent" / "sessions" / payload["session_id"] / "events.jsonl").exists())

    def test_approval_prompt_does_not_touch_stdout(self) -> None:
        """最容易被污染的路径：审批要问人，而 `input(prompt)` 默认写 stdout。

        这条用例是 `_ask()` 存在的原因。如果哪天有人改回 `input("允许执行吗？")`，
        stdout 就会多一行中文，脚本当场解析失败。
        """
        payload, code, err = self.run_json(
            ["--fake", "shell.json", "--mode", "full-auto", "--json", "跑个内联脚本"]
        )

        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["denials"], 1)
        # 提示确实存在，只是在 stderr
        self.assertIn("需要批准", err)
        self.assertIn("非交互环境", err)

    def test_policy_denial_reports_exit_four(self) -> None:
        """策略硬拒（read-only）不问人，但结果同样要如实写进 JSON。"""
        payload, code, _ = self.run_json(
            ["--fake", "write.json", "--mode", "read-only", "--json", "写个 b.txt"]
        )

        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        self.assertGreaterEqual(payload["denials"], 1)
        self.assertFalse(Path("b.txt").exists())

    def test_missing_key_is_config_error(self) -> None:
        """缺配置和运行失败要给不同的 reason：一个去填 .env，一个去看日志。"""
        with patch("guocoding.__main__.env.get", return_value=None):
            payload, code, err = self.run_json(["--json", "读 a.txt"])

        self.assertEqual(code, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "config")
        self.assertIn("DEEPSEEK_API_KEY", payload["error"])
        self.assertIn("DEEPSEEK_API_KEY", err)

    def test_usage_error_returns_json_not_argparse_usage(self) -> None:
        """`--json` 下不给指令：要的是"为什么"，不是一屏 argparse 用法。"""
        payload, code, _ = self.run_json(["--json"])

        self.assertEqual(code, 2)
        self.assertEqual(payload["reason"], "usage")

    def test_sessions_list_in_json(self) -> None:
        """列会话也要能给脚本用——它是最常被调的那个查询。"""
        with (
            patch("sys.stdout", io.StringIO()) as out,
            patch("sys.stderr", io.StringIO()),
            patch("sys.stdin.isatty", return_value=False),
        ):
            main(["--fake", "write.json", "--mode", "auto-edit", "先跑一次"])
            main(["--sessions", "--json"])

        # 第一次是人类模式（输出多行），第二次才取 JSON：所以只看最后一行
        last = [line for line in out.getvalue().splitlines() if line.strip().startswith("{")][-1]
        payload = json.loads(last)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["sessions"]), 1)
        self.assertEqual(
            set(payload["sessions"][0]), {"id", "status", "created_at", "prompt"}
        )

    def test_plan_is_reported_without_being_approved(self) -> None:
        """计划模式的 JSON 要能表达"这是待批的计划，不是执行结果"。

        非 TTY 下没人能批，所以 approved=false、文件没动、退出码 0——
        和"任务没做完"（5/6）是两回事。
        """
        Path("plan.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "c.txt", "content": "y\n"}}]},
                    {"text": "计划：新建 c.txt 写入 y。"},
                ]
            ),
            encoding="utf-8",
        )
        payload, code, _ = self.run_json(
            ["--fake", "plan.json", "--mode", "auto-edit", "--plan", "--json", "加个 c.txt"]
        )

        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["plan_mode"])
        self.assertEqual(payload["plan"]["text"], "计划：新建 c.txt 写入 y。")
        self.assertFalse(payload["plan"]["approved"])
        self.assertFalse(Path("c.txt").exists())

    def test_approved_plan_still_prints_only_one_json(self) -> None:
        """批准计划会在同一会话里再跑一次——那是"两次 run、一次输出"。

        这条路径最容易出两种错：第二次 run 后又 finish 一遍（stdout 两行，
        脚本读第一行，拿到"待批的计划"而不是"已经干完了"），或者干脆忘了
        把第二次的结果并进去（final_text 还是计划文本）。
        """
        Path("script.json").write_text(
            json.dumps(
                [
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "c.txt", "content": "y\n"}}]},
                    {"text": "计划：新建 c.txt 写入 y。"},
                    {"tool_calls": [{"name": "write_file", "arguments": {"path": "c.txt", "content": "y\n"}}]},
                    {"text": "按计划写好了 c.txt。"},
                ]
            ),
            encoding="utf-8",
        )

        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", err),
            patch("sys.stdin.isatty", return_value=False),
            patch("guocoding.__main__.confirm_plan", return_value=True),
        ):
            code = main(["--fake", "script.json", "--mode", "auto-edit", "--plan", "--json", "加个 c.txt"])

        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"两次 run 只能出一份 JSON，实际：{out.getvalue()!r}")
        payload = json.loads(lines[0])

        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        # final_text 是执行结果，不是计划文本
        self.assertEqual(payload["final_text"], "按计划写好了 c.txt。")
        # 计划的原文保留着，并且标了批准/执行
        self.assertEqual(payload["plan"]["text"], "计划：新建 c.txt 写入 y。")
        self.assertTrue(payload["plan"]["approved"])
        self.assertTrue(payload["plan"]["executed"])
        # 批准后计划模式已关闭，最终状态要说实话
        self.assertFalse(payload["plan_mode"])
        self.assertEqual(Path("c.txt").read_text(encoding="utf-8"), "y\n")


if __name__ == "__main__":
    unittest.main()
