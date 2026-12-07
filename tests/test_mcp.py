"""MCP client 的测试（M4）。

用一个真的 Python 子进程当 MCP 服务器（`FAKE_SERVER` 那段脚本），不走 mock：
这一层的价值全在"协议真的交换了"，mock 掉 stdin/stdout 就等于什么都没测。

假服务器故意实现得**慢一点、规矩一点**：它等 stdin 一行、回一行，
所以任何"我们发错了格式"的问题都会表现为超时或协议错误，而不是假通过。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from guocoding.loop import TurnLoop, _has_side_effect, _is_serial
from guocoding.mcp import (
    MCP_PREFIX,
    McpClient,
    McpError,
    McpRegistry,
    ServerConfig,
    load_config,
    load_mcp,
)
from guocoding.policy import ASK, DENY, decide
from guocoding.providers import FakeProvider, ToolCall
from guocoding.store import Session

# 一个最小但完整的 MCP 服务器：initialize / tools/list / tools/call，
# 外加一个会返回 isError 的工具和一个"永不回复"的模式（用来测超时）。
FAKE_SERVER = r'''
import json, sys, time

TOOLS = [
    {"name": "echo", "description": "原样返回文本",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "fail", "description": "总是失败",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "touch", "description": "写一个文件（测策略用）",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
]

def reply(ident, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}) + "\n")
    sys.stdout.flush()

def error(ident, message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": message}}) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    ident = message.get("id")
    if method == "silent":
        continue
    if ident is None:
        # notification（notifications/initialized），不回复
        continue
    if method == "initialize":
        reply(ident, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "0"}})
    elif method == "tools/list":
        reply(ident, {"tools": TOOLS})
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "echo":
            reply(ident, {"content": [{"type": "text", "text": "echo: " + str(arguments.get("text", ""))}]})
        elif name == "fail":
            reply(ident, {"content": [{"type": "text", "text": "boom"}], "isError": True})
        elif name == "touch":
            path = arguments.get("path", "touched.txt")
            open(path, "w", encoding="utf-8").write("touched")
            reply(ident, {"content": [{"type": "text", "text": "wrote " + path}]})
        else:
            error(ident, "unknown tool: " + str(name))
    else:
        error(ident, "unknown method: " + str(method))
'''


class McpCase(unittest.TestCase):
    """每个用例一份临时目录 + 一份假服务器脚本。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.script = self.root / "fake_server.py"
        self.script.write_text(FAKE_SERVER, encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def config(self, name: str = "fake", timeout: float = 10.0) -> ServerConfig:
        # 直接用 list 形式的 command：路径里有空格也不会被切坏
        return ServerConfig(name=name, argv=[sys.executable, str(self.script)], timeout=timeout)

    def connected(self) -> McpRegistry:
        registry = McpRegistry()
        registry.connect([self.config()])
        self.addCleanup(registry.close)
        return registry


class ProtocolTestCase(McpCase):
    def test_handshake_and_list(self) -> None:
        client = McpClient(self.config())
        self.addCleanup(client.close)
        client.start()
        tools = client.list_tools()

        self.assertTrue(client.alive)
        names = {tool["name"] for tool in tools}
        self.assertEqual(names, {"echo", "fail", "touch"})
        # inputSchema 要原样带出来，否则模型不知道参数怎么给
        echo = next(tool for tool in tools if tool["name"] == "echo")
        self.assertEqual(echo["inputSchema"]["required"], ["text"])

    def test_call_returns_text(self) -> None:
        registry = self.connected()
        tool = next(tool for tool in registry.tools if tool.name == "echo")
        result = tool(root=self.root, text="hi")

        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.output, "echo: hi")

    def test_is_error_becomes_failed_result(self) -> None:
        """MCP 的 isError 是"工具执行失败"，不是协议错误。

        它必须变成 `ok=False` 让模型看到并改道，而不是抛异常把整轮打断——
        文件不存在、查询没结果都属于这一类。
        """
        registry = self.connected()
        tool = next(tool for tool in registry.tools if tool.name == "fail")
        result = tool(root=self.root)

        self.assertFalse(result.ok)
        self.assertIn("boom", result.error)

    def test_unknown_tool_is_an_error_not_a_crash(self) -> None:
        registry = self.connected()
        tool = registry.tools[0]
        result = tool.client.call_tool("no_such_tool", {})
        self.assertFalse(result.ok)
        self.assertIn("unknown tool", result.error)

    def test_timeout_does_not_hang(self) -> None:
        """服务器不回复时必须在超时后返回，而不是永久卡住。

        这是这一层最要紧的一条：`readline()` 没有超时，卡住的表现是
        "agent 没反应"，而那种问题从终端上完全看不出是 MCP 的锅。
        """
        client = McpClient(self.config(timeout=0.4))
        self.addCleanup(client.close)
        client.start()
        with self.assertRaises(McpError) as caught:
            client._request("silent", {}, timeout=0.4)
        self.assertIn("没有响应", str(caught.exception))


class ConfigTestCase(unittest.TestCase):
    def _write(self, payload: object) -> tuple[Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / ".agent").mkdir()
        path = root / ".agent" / "mcp.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
        return root, path

    def test_missing_file_is_normal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            configs, warnings = load_config(Path(tmp))
        self.assertEqual(configs, [])
        self.assertEqual(warnings, [])

    def test_string_command_is_split_like_run_shell(self) -> None:
        """字符串命令用 split_command 切，而不是 shlex：Windows 路径的反斜杠
        不能被当成转义符（决策 8 的同一条理由）。"""
        root, _ = self._write({"servers": {"fs": {"command": 'python "C:\\Program Files\\x.py"'}}})
        configs, warnings = load_config(root)
        self.assertEqual(warnings, [])
        self.assertEqual(configs[0].argv, ["python", "C:\\Program Files\\x.py"])

    def test_array_command_is_kept_verbatim(self) -> None:
        root, _ = self._write({"servers": {"fs": {"command": ["node", "server.js", "--root", "a b"]}}})
        configs, _ = load_config(root)
        self.assertEqual(configs[0].argv, ["node", "server.js", "--root", "a b"])

    def test_env_and_timeout(self) -> None:
        root, _ = self._write({"servers": {"fs": {"command": "x", "env": {"TOKEN": "t"}, "timeout": 5}}})
        configs, _ = load_config(root)
        self.assertEqual(configs[0].env, {"TOKEN": "t"})
        self.assertEqual(configs[0].timeout, 5.0)

    def test_broken_entries_warn_instead_of_crashing(self) -> None:
        root, _ = self._write(
            {
                "servers": {
                    "no-command": {"env": {}},
                    "bad-timeout": {"command": "x", "timeout": -1},
                    "ok": {"command": "x"},
                    "not-an-object": "x",
                }
            }
        )
        configs, warnings = load_config(root)
        # 坏条目跳过，好条目照常保留：一个写错的服务器不该废掉整份配置。
        # bad-timeout 只告警、不丢弃（退回默认超时），所以它仍在列表里、也仍有告警。
        self.assertEqual([config.name for config in configs], ["bad-timeout", "ok"])
        self.assertEqual(len(warnings), 3)

    def test_invalid_json_warns(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / ".agent").mkdir()
        (root / ".agent" / "mcp.json").write_text("{not json", encoding="utf-8")
        configs, warnings = load_config(root)
        self.assertEqual(configs, [])
        self.assertTrue(any("不是合法 JSON" in warning for warning in warnings))


class FailureIsolationTestCase(McpCase):
    def test_dead_server_is_a_warning_not_an_exception(self) -> None:
        """服务器起不来：告警 + 跳过，本地工具照常可用（fail-open）。"""
        registry = McpRegistry()
        self.addCleanup(registry.close)
        # 用不存在的二进制（Popen 自己就会抛），而不是"解释器打不开脚本"：
        # 后者会在父进程的 stderr 上留一行 Python 的报错，把测试输出弄脏
        tools = registry.connect([ServerConfig(name="ghost", argv=["no-such-mcp-binary-xyz"])])

        self.assertEqual(tools, [])
        self.assertEqual(registry.tools, [])
        self.assertTrue(any("ghost" in warning for warning in registry.warnings))

    def test_one_bad_server_does_not_block_the_others(self) -> None:
        registry = McpRegistry()
        self.addCleanup(registry.close)
        registry.connect(
            [
                ServerConfig(name="ghost", argv=["no-such-mcp-binary-xyz"]),
                self.config(name="good"),
            ]
        )
        self.assertEqual(len(registry.clients), 1)
        self.assertTrue(all(tool.server == "good" for tool in registry.tools))

    def test_server_that_exits_immediately(self) -> None:
        """服务器起来了又立刻退出：要报"关闭了连接"，而不是卡住或抛奇怪的错。

        这是配置写错的常见表现（`python -c "pass"`、脚本第一行就崩），
        而它比"起不来"更隐蔽——进程明明启动成功了。
        """
        registry = McpRegistry()
        self.addCleanup(registry.close)
        registry.connect([ServerConfig(name="gone", argv=[sys.executable, "-c", "pass"])])

        self.assertEqual(registry.tools, [])
        self.assertTrue(
            any("关闭了连接" in warning for warning in registry.warnings), registry.warnings
        )

    def test_load_mcp_on_empty_workspace(self) -> None:
        registry = load_mcp(self.root)
        self.addCleanup(registry.close)
        self.assertEqual(registry.tools, [])
        self.assertEqual(registry.warnings, [])


class ToolShapeTestCase(McpCase):
    def test_name_is_prefixed(self) -> None:
        """前缀是必须的：外部工具完全可能叫 read_file。

        撞名的后果是"模型以为在读本地文件，实际调了远程服务"——这种错
        从日志上几乎看不出来，所以要在命名上就不可能发生。
        """
        registry = self.connected()
        tool = registry.tools[0]
        self.assertTrue(tool.full_name.startswith(MCP_PREFIX))
        self.assertEqual(tool.full_name, f"mcp__fake__{tool.name}")

    def test_spec_is_openai_function_shape(self) -> None:
        registry = self.connected()
        tool = next(item for item in registry.tools if item.name == "echo")
        spec = tool.spec
        self.assertEqual(spec["type"], "function")
        self.assertEqual(spec["function"]["name"], "mcp__fake__echo")
        self.assertIn("[mcp:fake]", spec["function"]["description"])
        self.assertEqual(spec["function"]["parameters"]["required"], ["text"])

    def test_tools_run_serially_and_count_as_side_effects(self) -> None:
        """外部工具串行、且按"可能有副作用"处理。

        两个判断都基于同一件事：我们不知道它会不会写磁盘。
        "看不出"在这种地方只能按最坏情况算。
        """
        self.assertTrue(_is_serial("mcp__fake__echo"))
        self.assertTrue(_is_serial("mcp__fake__touch"))
        self.assertFalse(_is_serial("read_file"))
        self.assertTrue(_has_side_effect({"name": "mcp__fake__echo", "arguments": {}}))
        self.assertFalse(_has_side_effect({"name": "read_file", "arguments": {"path": "a.txt"}}))


class PolicyTestCase(McpCase):
    def test_external_tool_asks_by_default(self) -> None:
        call = ToolCall(id="c1", name="mcp__fake__touch", arguments={"path": "x"})
        self.assertEqual(decide(call, root=self.root, mode="ask").action, ASK)

    def test_external_tool_is_denied_in_read_only(self) -> None:
        """read-only 下外部工具直接拒：它不在只读白名单里，而我们不知道它会干什么。"""
        call = ToolCall(id="c1", name="mcp__fake__echo", arguments={"text": "x"})
        self.assertEqual(decide(call, root=self.root, mode="read-only").action, DENY)
        self.assertEqual(decide(call, root=self.root, mode="ask", plan_mode=True).action, DENY)


class EndToEndTestCase(McpCase):
    def test_loop_can_call_a_remote_tool(self) -> None:
        """真的走一遍主循环：模型要工具 → 派发 → 结果回灌。

        这一条能抓住"工具注册了但 `_dispatch` 调用签名对不上"这类问题——
        外部工具不需要 root，但必须**能接受** root（否则每次调用都是 TypeError）。
        """
        registry = self.connected()
        tools = {tool.full_name: tool for tool in registry.tools}
        specs = [tool.spec for tool in registry.tools]

        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "mcp__fake__echo", "arguments": {"text": "第一句"}}]},
                {"text": "远程工具说的是：echo: 第一句"},
            ]
        )
        loop = TurnLoop(
            provider=provider,
            tools=tools,
            tool_specs=specs,
            workspace=self.root,
            session=Session.memory(),
            approver=lambda call: True,
        )
        result = loop.run("让远程工具复述第一句")

        self.assertEqual(result.reason, "completed")
        tool_events = [event for event in result.events if event["type"] == "tool_result"]
        self.assertEqual(len(tool_events), 1)
        self.assertTrue(tool_events[0]["ok"])
        self.assertIn("echo: 第一句", tool_events[0]["content"])

    def test_remote_write_is_blocked_without_approval(self) -> None:
        """没有审批通道时，外部工具一律拒绝——它可能真的写文件。"""
        registry = self.connected()
        tools = {tool.full_name: tool for tool in registry.tools}
        provider = FakeProvider(
            [
                {"tool_calls": [{"name": "mcp__fake__touch", "arguments": {"path": str(self.root / "made.txt")}}]},
                {"text": "没写成。"},
            ]
        )
        loop = TurnLoop(
            provider=provider,
            tools=tools,
            tool_specs=[tool.spec for tool in registry.tools],
            workspace=self.root,
            session=Session.memory(),
            # 不传 approver：默认一律拒绝
        )
        result = loop.run("写一个文件")

        self.assertFalse((self.root / "made.txt").exists())
        self.assertEqual(result.denials, 1)


class CliWiringTestCase(unittest.TestCase):
    def test_no_mcp_skips_config(self) -> None:
        """`--no-mcp` 时不该去读配置，也不该起任何子进程。

        用一份会当场写标记文件的"服务器"来验证：如果它真被启动了，
        标记文件就会出现。
        """
        from guocoding.__main__ import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "started.txt"
            server = root / "server.py"
            server.write_text(
                f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n",
                encoding="utf-8",
            )
            (root / ".agent").mkdir()
            (root / ".agent" / "mcp.json").write_text(
                json.dumps({"servers": {"x": {"command": [sys.executable, str(server)]}}}),
                encoding="utf-8",
            )
            script = root / "s.json"
            script.write_text(json.dumps([{"text": "ok"}]), encoding="utf-8")

            import os

            previous = os.getcwd()
            os.chdir(root)
            try:
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--no-mcp", "--fake", str(script), "随便"])
            finally:
                os.chdir(previous)

            self.assertEqual(code, 0)
            self.assertFalse(marker.exists(), "给了 --no-mcp 还是启动了服务器")


if __name__ == "__main__":
    unittest.main()
