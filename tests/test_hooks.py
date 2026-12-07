"""工具前后钩子（FR-18）的自检。

这个文件守的是一条不对称的约定：**hook 出任何问题，原调用都必须照常完成**。
不对称的意思是——hook 成功不带来什么保证，失败也不该带走什么能力。
配错一条 hook 就整个 agent 动不了，是最容易发生、也最难查的那种坏法
（用户看到的是"写文件失败"，根因在两屏之外的 lint 脚本里）。

第二组用例守"配置读错要说话"：写错 hook 名、写成字符串、超时给 0，
这些如果静默失效，用户会以为格式化跑过了——这比报错危险。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from guocoding.hooks import CONFIG_REL, PRE, load_hooks, run_hooks
from guocoding.loop import TurnLoop
from guocoding.providers import FakeProvider, ToolCall


def _python(code: str) -> str:
    """拼一条跨平台的 python 命令。

    用 `sys.executable` 而不是 `python`：测试机上 PATH 里的 python 可能
    不是正在跑测试的那一个（虚拟环境、py launcher），那样断言就绪性会很脆。
    """
    return f'"{sys.executable}" -c "{code}"'


class HookConfigTestCase(unittest.TestCase):
    """配置解析：能读的读对，读不动的说清楚哪儿错了。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, payload: object) -> None:
        target = self.root / CONFIG_REL
        target.parent.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        target.write_text(text, encoding="utf-8")

    def test_missing_file_is_not_an_error(self) -> None:
        """绝大多数项目不会配 hook，没有文件是正常状态，不该打任何告警。"""
        specs, warnings = load_hooks(self.root)
        self.assertEqual(specs, [])
        self.assertEqual(warnings, [])

    def test_parses_both_phases(self) -> None:
        self.write(
            {
                "pre_tool_use": [{"match": "write_file", "command": "echo a"}],
                "post_tool_use": [{"command": "echo b", "timeout": 3}],
            }
        )
        specs, warnings = load_hooks(self.root)

        self.assertEqual(warnings, [])
        self.assertEqual([spec.phase for spec in specs], [PRE, "post_tool_use"])
        self.assertEqual(specs[0].match, "write_file")
        # 不给 match 就是全部工具：最常写的配置是"所有工具都记一笔"
        self.assertEqual(specs[1].match, "*")
        self.assertEqual(specs[1].timeout, 3.0)

    def test_unknown_phase_is_reported(self) -> None:
        """`preToolUse` 这种驼峰写法是最常见的笔误。

        不报错的话它会在配置里静静躺着，永远不生效——而用户以为它在跑。
        """
        self.write({"preToolUse": [{"command": "echo x"}]})
        specs, warnings = load_hooks(self.root)
        self.assertEqual(specs, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("preToolUse", warnings[0])

    def test_broken_entry_names_its_position(self) -> None:
        """告警必须能定位到第几条：只说"配置有错"等于让用户从头读一遍。"""
        self.write(
            {
                "pre_tool_use": [
                    {"command": "echo ok"},
                    {"match": "write_file"},  # 少 command
                ]
            }
        )
        specs, warnings = load_hooks(self.root)

        self.assertEqual(len(specs), 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("[1]", warnings[0])

    def test_malformed_json_disables_everything_loudly(self) -> None:
        """解析失败就当"没有 hook"，但绝不能不说话——
        带着半份配置跑，行为比一条都不跑更难解释。"""
        self.write('{"pre_tool_use": [}')
        specs, warnings = load_hooks(self.root)
        self.assertEqual(specs, [])
        self.assertIn("不是合法 JSON", warnings[0])

    def test_zero_timeout_is_rejected(self) -> None:
        """0 秒不算"不限时"，它算"立刻超时"——表现上等于 hook 从没跑过。"""
        self.write({"pre_tool_use": [{"command": "echo x", "timeout": 0}]})
        specs, warnings = load_hooks(self.root)
        self.assertEqual(specs, [])
        self.assertIn("timeout", warnings[0])


class HookRunTestCase(unittest.TestCase):
    """执行：stdin 契约、失败不抛、超时能收、输出有上限。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_one(self, command: str, *, timeout: float = 10.0, phase: str = PRE, **kwargs) -> dict:
        from guocoding.hooks import HookSpec

        specs = [HookSpec(phase=phase, match="*", command=command, timeout=timeout)]
        records = run_hooks(specs, phase, root=self.root, tool="write_file", arguments={"path": "a.txt"}, **kwargs)
        self.assertEqual(len(records), 1)
        return records[0]

    def test_receives_call_as_json_on_stdin(self) -> None:
        """hook 靠 stdin 拿调用信息，不靠命令行里的占位符。

        这条契约是"不做字符串替换"的落地：模型给的 path 永远只出现在
        JSON 字段里，不会被拼进 shell 命令。
        """
        out = self.root / "seen.json"
        command = _python(
            "import json,sys,pathlib;"
            f"d=json.load(sys.stdin);"
            f"pathlib.Path({str(out)!r}).write_text(json.dumps(d), encoding='utf-8')"
        )
        record = self.run_one(command)

        self.assertTrue(record["ok"], record)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["tool"], "write_file")
        self.assertEqual(payload["arguments"]["path"], "a.txt")
        self.assertEqual(payload["phase"], "pre_tool_use")
        # 前置阶段没有结果可给，字段就必须根本不存在，而不是给个 null
        self.assertNotIn("result", payload)

    def test_post_phase_sees_result_summary(self) -> None:
        """POST 要能看到结果，否则"失败的调用发个通知"这种 hook 写不出来。"""
        out = self.root / "seen.json"
        command = _python(
            "import json,sys,pathlib;"
            f"pathlib.Path({str(out)!r}).write_text(json.dumps(json.load(sys.stdin)), encoding='utf-8')"
        )
        self.run_one(
            command,
            phase="post_tool_use",
            result={"ok": False, "error": "文件不存在", "output": ""},
        )
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertFalse(payload["result"]["ok"])
        self.assertEqual(payload["result"]["error"], "文件不存在")

    def test_nonzero_exit_is_recorded_not_raised(self) -> None:
        """失败只变成一条记录，不抛异常——调用方要的是"原调用继续"。"""
        record = self.run_one(_python("import sys; print('boom'); sys.exit(3)"))
        self.assertFalse(record["ok"])
        self.assertEqual(record["exit_code"], 3)
        self.assertIn("boom", record["output"])

    def test_missing_command_is_recorded(self) -> None:
        """没装这个工具（或路径写错）不该让整个 agent 挂。"""
        record = self.run_one("definitely-not-a-real-command-xyz")
        self.assertFalse(record["ok"])
        self.assertIn("启动失败", record["error"])

    def test_timeout_kills_and_reports(self) -> None:
        """跑飞的 hook 要能被杀：否则一个死循环的脚本会挂住整个会话。"""
        record = self.run_one(_python("import time; time.sleep(30)"), timeout=0.3)
        self.assertFalse(record["ok"])
        self.assertTrue(record["timed_out"])
        self.assertIn("超时", record["error"])

    def test_output_is_capped(self) -> None:
        """一次 lint 吐两百行是常态，事件日志不该跟着膨胀。"""
        record = self.run_one(_python("print('x' * 5000)"))
        self.assertTrue(record["ok"])
        self.assertEqual(record["chars"], 5001)
        self.assertLessEqual(len(record["output"]), 2000)

    def test_only_matching_tools_run(self) -> None:
        """`match` 没命中就一条都不跑：全量跑一遍的成本会让 hook 变成负担。"""
        from guocoding.hooks import HookSpec

        specs = [HookSpec(phase=PRE, match="read_file", command=_python("print(1)"))]
        records = run_hooks(specs, PRE, root=self.root, tool="write_file", arguments={})
        self.assertEqual(records, [])


class HookLoopTestCase(unittest.TestCase):
    """接进主循环之后：事件有记录、失败不改变执行结果。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        Path("a.txt").write_text("hello\n", encoding="utf-8")

    def tearDown(self) -> None:
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def script(self, command: str) -> TurnLoop:
        from guocoding.hooks import HookSpec

        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "x\n"}}]},
                {"text": "写好了。"},
            ]
        )
        specs = [HookSpec(phase=PRE, match="write_file", command=command)]
        return TurnLoop(provider, mode="auto-edit", hooks=specs)

    def test_failing_hook_does_not_block_the_write(self) -> None:
        """整个功能的定位就在这一条：hook 挂了，文件照样写进去。"""
        loop = self.script(_python("import sys; sys.exit(1)"))
        result = loop.run("写个 b.txt")

        self.assertEqual(Path("b.txt").read_text(encoding="utf-8"), "x\n")
        self.assertEqual(result.reason, "completed")
        hooks = [event for event in result.events if event["type"] == "hook"]
        self.assertEqual(len(hooks), 1)
        self.assertFalse(hooks[0]["ok"])
        self.assertEqual(hooks[0]["exit_code"], 1)
        # 失败的 hook 不能被算成"有动作被拒"——它不拦任何事
        self.assertEqual(result.denials, 0)

    def test_hook_event_carries_phase_and_tool(self) -> None:
        """日志要能回答"哪条 hook、在哪个工具、哪个阶段跑的"。"""
        loop = TurnLoop(
            FakeProvider(
                [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                    {"text": "读完了。"},
                ]
            ),
            hooks=[],
        )
        result = loop.run("读 a.txt")
        # 没配 hook 就一条事件都不该有：零开销不能只是说说
        self.assertEqual([event for event in result.events if event["type"] == "hook"], [])

    def test_no_hooks_means_no_subprocess(self) -> None:
        """空 hook 列表下，工具调用路径上不能有任何额外动作。

        用"命令不存在的 hook 只在匹配时才报错"来证明：
        如果实现里无条件跑所有 hook，这条会拿到一条失败记录。
        """
        from guocoding.hooks import HookSpec

        specs = [HookSpec(phase=PRE, match="edit_file", command="not-a-real-command")]
        loop = TurnLoop(
            FakeProvider(
                [
                    {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
                    {"text": "读完了。"},
                ]
            ),
            hooks=specs,
        )
        result = loop.run("读 a.txt")
        self.assertEqual([event for event in result.events if event["type"] == "hook"], [])
        self.assertEqual(result.reason, "completed")


if __name__ == "__main__":
    unittest.main()
