"""MCP client（M4）：把外部工具接进来。

MCP（Model Context Protocol）的 stdio 传输很简单：**一行一个 JSON-RPC 2.0 消息**，
走子进程的 stdin/stdout。没有 Content-Length 头（那是 LSP 的规矩），
也没有握手之外的会话状态。所以这一层用标准库能写完，不需要 SDK。

只实现 tools（`tools/list` + `tools/call`）。resources / prompts / sampling 都没做：
它们要么需要主循环配合（sampling 是服务器反过来请求模型），要么和本项目"工具即函数"
的形状对不上。做了不用，比不做更容易误导人。

## 三条设计约束

1. **服务器挂了不能拖垮 agent**（fail-open，和 hooks 一致）。起不来就告警并跳过，
   本地六个工具照常可用。MCP 是扩展，不是地基。
2. **外部工具默认要审批**。我们不知道 `mcp__fs__write` 会写什么、`mcp__net__fetch`
   会连哪。policy 里它落到"未知工具 → ask"那条兜底，这是有意的，不是漏了。
3. **默认串行**。同一个服务器上并发两个调用会让请求/响应交错（协议本身用 id 配对，
   但服务器实现不一定都稳），而且我们看不出哪个工具会碰磁盘。

## 配置

放在工作区的 `.agent/mcp.json`（受保护路径，agent 写不了）：

    {
      "servers": {
        "fs": {"command": "npx -y @modelcontextprotocol/server-filesystem ."},
        "git": {"command": "uvx mcp-server-git --repository .", "timeout": 20}
      }
    }

`command` 会被 `split_command` 切开（尊重引号，不吃 Windows 反斜杠）。
写错的地方不静默丢掉：`load_mcp()` 带着一句人话回来，由 CLI 打到 stderr。
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .tools import ToolResult, kill_tree, split_command

CONFIG_REL = Path(".agent") / "mcp.json"

# 工具名的前缀。为什么一定要加前缀：
# 外部工具叫 `read_file` 是完全可能的，直接并进工具表会和本地工具撞名——
# 而撞名的后果是"模型以为在读本地文件，实际调了远程服务"，这种错很难看出来。
MCP_PREFIX = "mcp__"
SEPARATOR = "__"

# 单个请求的超时。20 秒足够一个正常的工具调用；再长说明服务器卡住了，
# 而卡住的服务器会让整个 agent 一起卡——那是最难排查的一种"没反应"。
DEFAULT_TIMEOUT = 20.0

# 协议版本。写死一个我们实现了的版本，不假装支持所有版本：
# 服务器若返回别的版本，我们照样按这个版本的形状解析（tools 的形状一直没变）。
PROTOCOL_VERSION = "2025-06-18"

CLIENT_NAME = "guocoding"


class McpError(RuntimeError):
    """MCP 相关的可预期失败：起不来、超时、服务器返回 error、连接断了。

    继承 RuntimeError：CLI 已有的 `except RuntimeError` 能一并收口，
    不需要为它再加一条异常分支（和 SessionError 的处理方式一致）。
    """


@dataclass(frozen=True)
class ServerConfig:
    """一个服务器的启动方式。name 只用于工具前缀和日志，不参与协议。"""

    name: str
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = DEFAULT_TIMEOUT


# ── 配置 ──────────────────────────────────────────────────────


def load_config(root: Path, path: Path | None = None) -> tuple[list[ServerConfig], list[str]]:
    """读配置，返回 (服务器列表, 告警)。

    文件不存在是正常情况（大多数人不会配 MCP），静默返回空列表。
    文件存在但写错了必须告警——"配了没生效"比"没配"难发现得多，
    用户会以为模型能用上那些工具。
    """
    target = path or (root / CONFIG_REL)
    if not target.exists():
        return [], []

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        return [], [f"MCP 配置读不出来（{target}）：{exc}"]
    except json.JSONDecodeError as exc:
        return [], [f"MCP 配置不是合法 JSON（{target}）：第 {exc.lineno} 行 {exc.msg}"]

    if not isinstance(raw, dict):
        return [], [f"MCP 配置的顶层必须是对象（{target}）"]

    servers = raw.get("servers")
    if servers is None:
        return [], [f"MCP 配置缺少 servers 段（{target}）"]
    if not isinstance(servers, dict):
        return [], [f"MCP 配置的 servers 必须是对象（{target}）"]

    configs: list[ServerConfig] = []
    warnings: list[str] = []
    for name, entry in servers.items():
        where = f"servers.{name}"
        if not isinstance(entry, dict):
            warnings.append(f"{where} 必须是对象")
            continue
        command = entry.get("command")
        if isinstance(command, list):
            argv = [str(item) for item in command]
        elif isinstance(command, str):
            argv = split_command(command)
        else:
            warnings.append(f"{where} 缺少 command")
            continue
        if not argv:
            warnings.append(f"{where}.command 切不出任何参数")
            continue
        env = entry.get("env") or {}
        if not isinstance(env, dict):
            warnings.append(f"{where}.env 必须是对象")
            env = {}
        timeout = entry.get("timeout", DEFAULT_TIMEOUT)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            warnings.append(f"{where}.timeout 必须是正数（秒）")
            timeout = DEFAULT_TIMEOUT
        configs.append(
            ServerConfig(
                name=str(name),
                argv=argv,
                env={str(key): str(value) for key, value in env.items()},
                timeout=float(timeout),
            )
        )
    return configs, warnings


# ── 一个服务器 ────────────────────────────────────────────────


class McpClient:
    """一个 MCP 服务器的 stdio 客户端。

    读响应走一个后台线程 + `queue`，而不是直接 `stdout.readline()`：
    管道上的 readline 没法加超时（Windows 的 select 只对 socket 有效），
    而"服务器卡住 → 主进程永远卡住"是最不该出现的一种无响应。
    线程把行推进队列，主线程用 `queue.get(timeout=)` 就有了超时。
    """

    def __init__(self, config: ServerConfig):
        self.config = config
        self.process: subprocess.Popen | None = None
        self._queue: queue.Queue = queue.Queue()
        self._next_id = 0
        self._tools: list[dict] = []

    # ── 生命周期 ──────────────────────────────────────────
    def start(self) -> None:
        """起子进程并完成 initialize 握手。任何一步失败都抛 McpError。"""
        import os

        env = dict(os.environ)
        env.update(self.config.env)
        try:
            self.process = subprocess.Popen(
                self.config.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # stderr 继承父进程：服务器自己的日志直接给用户看。
                # 不捕获还有个好处——不用维护第二个读取线程，也不会因为
                # 缓冲区写满而把服务器阻塞住。
                stderr=None,
                cwd=None,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except (FileNotFoundError, OSError) as exc:
            raise McpError(f"起不了 MCP 服务器 {self.config.name}：{self.config.argv[0]}（{exc}）") from exc

        threading.Thread(target=self._pump, daemon=True, name=f"mcp-{self.config.name}").start()

        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": _version()},
                },
            )
        except McpError:
            self.close()
            raise
        # 握手第二步是通知（没有 id，不需要等回复）
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def close(self) -> None:
        """关掉服务器。先关 stdin（正常退出路径），不走就杀进程树。"""
        process = self.process
        self.process = None
        if process is None:
            return
        # 两个管道都要关：只关 stdin 会留下一个没关的 stdout 文件对象，
        # 长会话里几十个服务器就是几十个泄漏的句柄（ResourceWarning 的来源）。
        for stream in (process.stdin, process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # 不理会关闭信号：必须杀，否则下次启动会撞端口/锁文件
            kill_tree(process)
        except OSError:
            pass

    @property
    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    # ── 协议 ──────────────────────────────────────────────
    def _pump(self) -> None:
        """后台读 stdout，一行一条消息。

        容错两件事：服务器往 stdout 打非 JSON 的日志（违反协议但很常见），
        以及服务器退出（推一个 None 表示 EOF，让等待方立刻知道）。
        """
        process = self.process
        assert process is not None and process.stdout is not None
        try:
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._queue.put(json.loads(line))
                except json.JSONDecodeError:
                    # 不是 JSON 就当服务器日志丢掉；报出来反而会淹没真正的错误
                    continue
        except (ValueError, OSError):
            # close() 关掉管道时正在读：这是正常退出路径，不是错误。
            # 不接住的话，后台线程会往 stderr 甩一段异常栈，看起来像崩了。
            pass
        self._queue.put(None)

    def _send(self, message: dict) -> None:
        if not self.alive:
            raise McpError(f"MCP 服务器 {self.config.name} 已经退出")
        assert self.process is not None and self.process.stdin is not None
        try:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise McpError(f"写不进 MCP 服务器 {self.config.name} 的 stdin：{exc}") from exc

    def _read(self, timeout: float) -> dict:
        try:
            item = self._queue.get(timeout=max(timeout, 0.01))
        except queue.Empty:
            raise McpError(
                f"MCP 服务器 {self.config.name} 在 {timeout:g} 秒内没有响应"
            ) from None
        if item is None:
            raise McpError(f"MCP 服务器 {self.config.name} 关闭了连接")
        return item

    def _request(self, method: str, params: dict, timeout: float | None = None) -> dict:
        """发一个请求并等它自己的响应。

        为什么按 id 匹配而不是"读下一条"：服务器可以在任何时候发通知
        （日志、进度、resources 变更），也可能因为我们发了多个请求而乱序回复。
        按 id 找、跳过其它消息，是唯一稳的做法。
        """
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

        limit = self.config.timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError(f"MCP 服务器 {self.config.name} 在 {limit:g} 秒内没有响应 {method}")
            message = self._read(remaining)
            if message.get("id") != request_id:
                continue
            error = message.get("error")
            if error:
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise McpError(f"MCP 服务器 {self.config.name} 拒绝了 {method}：{detail}")
            return message.get("result") or {}

    # ── 能力 ──────────────────────────────────────────────
    def list_tools(self) -> list[dict]:
        """`tools/list`。只认有 name 的条目，其余静默跳过。"""
        result = self._request("tools/list", {})
        tools = result.get("tools") or []
        self._tools = [tool for tool in tools if isinstance(tool, dict) and tool.get("name")]
        return self._tools

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        """`tools/call`。把 MCP 的 content 块拼成一段文本。

        `isError` 是 MCP 自己的"这次调用失败了"标记，和 JSON-RPC 的 error 不是一回事：
        前者是工具执行失败（比如文件不存在），后者是协议层失败。
        前者应该变成 ToolResult(ok=False) 让模型看到并改道，后者应该抛。
        """
        try:
            result = self._request("tools/call", {"name": name, "arguments": arguments})
        except McpError as exc:
            return ToolResult(ok=False, error=str(exc))

        blocks = result.get("content") or []
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            else:
                # 图片/资源这类块先只报类型：把它们塞进文本上下文没有意义，
                # 而且体积不可控（上下文预算管的是文本）。
                parts.append(f"（{block.get('type')} 内容，未展开）")
        text = "\n".join(part for part in parts if part)

        if result.get("isError"):
            return ToolResult(ok=False, output=text, error=text or "MCP 工具返回了 isError")
        return ToolResult(ok=True, output=text)


# ── 工具包装 ──────────────────────────────────────────────────


@dataclass
class McpTool:
    """一个远程工具，长得和本地工具一样：可以被 `**arguments, root=...` 调用。

    为什么签名要收一个 `root`：主循环给每个工具都注入工作区（路径边界的锚点）。
    外部工具不需要它，但**必须能接受它**，否则每次调用都会撞成 TypeError，
    变成一条"参数不匹配"的失败结果——而那看起来像模型的错。
    """

    client: McpClient
    server: str
    name: str
    description: str
    input_schema: dict

    @property
    def full_name(self) -> str:
        return f"{MCP_PREFIX}{self.server}{SEPARATOR}{self.name}"

    @property
    def spec(self) -> dict:
        """转成 OpenAI / DeepSeek 的 function calling 格式。

        描述前缀写清来源：模型看到 `[mcp:fs]` 才知道这个工具是外部的、
        行为和本地工具可能不一样（比如它的路径是相对服务器的，不是相对工作区）。
        """
        return {
            "type": "function",
            "function": {
                "name": self.full_name,
                "description": f"[mcp:{self.server}] {self.description}",
                "parameters": self.input_schema or {"type": "object", "properties": {}},
            },
        }

    def __call__(self, *, root: Path | None = None, **arguments) -> ToolResult:
        # root 收下但不用：外部工具的"工作目录"由服务器自己决定，
        # 我们能做的只有把它的参数原样转过去。
        del root
        return self.client.call_tool(self.name, arguments)


class McpRegistry:
    """所有已连接的服务器。存在的意义只有一个：统一关掉它们。

    为什么不在 `McpTool` 上挂 `close`：一个服务器对应多个工具，
    让每个工具都能关服务器，就会出现"关了一次还在用"的顺序问题。
    """

    def __init__(self) -> None:
        self.clients: list[McpClient] = []
        self.tools: list[McpTool] = []
        self.warnings: list[str] = []

    def connect(self, configs: list[ServerConfig]) -> list[McpTool]:
        """逐个连上并列工具。单个服务器失败只告警，不影响其它服务器。"""
        for config in configs:
            client = McpClient(config)
            try:
                client.start()
                remote_tools = client.list_tools()
            except McpError as exc:
                client.close()
                self.warnings.append(f"MCP 服务器 {config.name} 用不了：{exc}")
                continue

            self.clients.append(client)
            for remote in remote_tools:
                self.tools.append(
                    McpTool(
                        client=client,
                        server=config.name,
                        name=str(remote["name"]),
                        description=str(remote.get("description") or ""),
                        input_schema=remote.get("inputSchema") or {},
                    )
                )
            if not remote_tools:
                self.warnings.append(f"MCP 服务器 {config.name} 没有提供任何工具")
        return self.tools

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.clients = []


def load_mcp(root: Path, path: Path | None = None) -> McpRegistry:
    """读配置 + 连接 + 列工具。永远不抛异常：MCP 是扩展，不是地基。

    失败全部变成 `registry.warnings`，由 CLI 打到 stderr。
    """
    registry = McpRegistry()
    configs, warnings = load_config(root, path)
    registry.warnings.extend(warnings)
    if configs:
        registry.connect(configs)
    return registry


def _version() -> str:
    # 延迟 import：mcp 会被 __main__ 在很早的时候 import，
    # 而 __init__ 里只有一行版本号，开销可以忽略，但循环 import 的风险不值得冒
    from . import __version__

    return __version__
