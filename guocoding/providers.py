"""模型提供方：把「调用一次大模型」收成同一个接口。

为什么要抽象这一层：loop 不应该知道 HTTP、JSON、重试这些东西。有了这层，
测试时换成 FakeProvider 就能完全离线跑，接真模型只改一行构造参数。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field

DEFAULT_BASE_URL = "https://api.deepseek.com"
# 当前正式模型名是 deepseek-flash（对应 DeepSeek-V4.1-Flash-1017）。
# 旧的 deepseek-chat / deepseek-reasoner 已于 2026-07-24 停用，不在官方模型列表里，
# 继续用会直接报错。
DEFAULT_MODEL = "deepseek-flash"


@dataclass
class ToolCall:
    """模型要求调用的一次工具。

    id 必须原样回传给模型：一次回复里可能有多个工具调用，模型靠 id 把
    返回结果和调用对应起来，丢了 id 它会认为这些结果没回来。
    """

    id: str
    name: str
    arguments: dict


@dataclass
class ModelReply:
    """一次模型回复的归一化结果。

    text 和 tool_calls 可以同时存在（模型常先说一句再调工具），所以不要
    用「有没有 text」来判断是否结束，要看 tool_calls 是否为空。
    """

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class ProviderError(RuntimeError):
    """调用模型失败，并且**能说清是哪一类失败**。

    为什么不用一个 RuntimeError 了事：退出码只能回答"成没成"，回答不了
    "该改什么"。`401` 要去换 key，`429` 要等一会儿再跑，`400` 多半是上下文
    太长要去改窗口或分段读，`URLError` 是网线没插——四件事的下一步动作
    完全不同，混成一句"运行失败"等于让用户从零开始排查。

    kind 的取值是稳定的字符串（会写进 JSON 和日志），所以不用 Enum：
    多一层翻译，调用方还得再查一张表。
    """

    def __init__(self, message: str, *, kind: str = "unknown", status: int = 0) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


class Provider:
    """所有 provider 的接口约定：只有一个 complete。"""

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        raise NotImplementedError


class FakeProvider(Provider):
    """按脚本回放的假模型，用于离线开发和测试。

    脚本是一个列表，每次 complete 取一条。这样「模型说什么」变成数据而不是
    代码，加一个测试场景只需要加一个 JSON。
    """

    def __init__(self, script: list[dict]):
        if not script:
            raise ValueError("假模型脚本不能为空")
        self._script = list(script)
        self._index = 0

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        if self._index >= len(self._script):
            # 不返回空回复：脚本用尽说明「模型该说的话」写少了，
            # 静默返回空会让测试假通过。
            raise ProviderError(
                f"假模型脚本已用尽（共 {len(self._script)} 步），"
                "但 loop 还在请求下一轮；检查脚本是否漏写了最终回答",
                # script 不是网络问题：它是"测试剧本写错了"，不该被当成基础设施故障
                kind="script",
            )

        step = self._script[self._index]
        self._index += 1

        calls = []
        for position, raw in enumerate(step.get("tool_calls") or [], start=1):
            # 假模型的 id 由我们生成，保持和真模型一样「每个调用有唯一 id」的约定
            calls.append(
                ToolCall(
                    id=raw.get("id") or f"call_{self._index}_{position}",
                    name=raw.get("name", ""),
                    arguments=raw.get("arguments") or {},
                )
            )

        return ModelReply(text=step.get("text", ""), tool_calls=calls)


def _kind_for_status(status: int) -> str:
    """把 HTTP 状态码折成几类"下一步该做什么"。

    分这么细不是为了好看，而是因为每一类对应的动作完全不同：
    auth 去换 key、rate_limit 等一会儿、bad_request 改参数或窗口、
    server 是对方的锅（重试可能有用）、其余归 unknown 不要瞎猜。
    """
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if 400 <= status < 500:
        return "bad_request"
    if status >= 500:
        return "server"
    return "unknown"


def _hint_for_status(status: int, detail: str) -> str:
    """给一句"接下来做什么"。

    为什么值得为 400 单独写一句：它最常见的成因是上下文超长，而报错文本
    来自服务端，用户看不出这和 `DEEPSEEK_CONTEXT_WINDOW` 或"整篇读大文件"
    有什么关系。代码这边知道自己的预算机制，就应该替他指出方向。
    """
    lowered = detail.lower()
    if status == 401:
        return "\n建议：检查 .env 里的 DEEPSEEK_API_KEY 是否正确、有没有多余空格。"
    if status == 402:
        return "\n建议：账户余额不足，去控制台充值。"
    if status == 429:
        return "\n建议：触发限流，等几秒再重跑；如果是并发脚本，降低并发数。"
    if status == 400 and ("context length" in lowered or "too long" in lowered or "max_tokens" in lowered):
        return (
            "\n建议：上下文超出模型窗口。调小 DEEPSEEK_CONTEXT_WINDOW，"
            "或让 agent 用 read_file 的 offset/limit 分段读大文件。"
        )
    return ""


class DeepSeekProvider(Provider):
    """DeepSeek 的真实 provider（OpenAI 兼容协议，走标准库 urllib）。

    不引 openai SDK：这里只需要一个 POST，多一个依赖就多一份版本风险。
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 120.0,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            # DeepSeek 的思考模式默认是开的，这里显式关掉，两个原因：
            # 1) 思考模式下 temperature 不生效，而 agent 需要可复现的行为；
            # 2) 更要紧的是——请求带 tools 时，官方要求把历史每一轮的
            #    reasoning_content 原样回传，漏传会直接返回 400。M0 不做思维链
            #    回传，所以关掉思考最省事。
            # 将来要开：改成 enabled，同时在 loop 里把 reasoning_content 存进
            # assistant 消息带回，否则工具循环的第二轮就会 400。
            "thinking": {"type": "disabled"},
            # 温度 0：非思考模式下生效，让同样的输入得到尽量同样的输出
            "temperature": 0,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        request = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # HTTP 错误必须把响应体带出来：401 是 key 错，400 是参数错，
            # 只报状态码会让人无从下手
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            kind = _kind_for_status(exc.code)
            hint = _hint_for_status(exc.code, detail)
            raise ProviderError(
                f"DeepSeek 返回 {exc.code}：{detail}{hint}", kind=kind, status=exc.code
            ) from exc
        except urllib.error.URLError as exc:
            # 超时也走这里：urllib 把 socket 超时包成 URLError(reason=timeout(...))
            raise ProviderError(
                f"连不上 DeepSeek（{self.base_url}）：{exc.reason}（网络/代理/证书问题）",
                kind="network",
            ) from exc
        except TimeoutError as exc:
            # 读响应时超时不会包成 URLError，是裸的 TimeoutError，得单独接
            raise ProviderError(
                f"等待 DeepSeek 响应超时（{self.timeout} 秒）", kind="network"
            ) from exc

        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise ProviderError(f"DeepSeek 响应结构异常：{body}", kind="server") from exc

        calls = []
        for position, raw in enumerate(message.get("tool_calls") or [], start=1):
            function = raw.get("function") or {}
            raw_arguments = function.get("arguments") or "{}"
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                # 模型偶尔吐出非法 JSON。这里不替它修，交给工具层报「参数错误」，
                # 让模型在下一轮看到失败原因并自行改正。
                arguments = {}
            calls.append(
                ToolCall(
                    id=raw.get("id") or f"call_{position}",
                    name=function.get("name", ""),
                    arguments=arguments,
                )
            )

        return ModelReply(
            text=message.get("content") or "",
            tool_calls=calls,
            usage=body.get("usage") or {},
        )
