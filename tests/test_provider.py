"""DeepSeekProvider 的离线校验。

没有 API key 也要能验证「请求长得对不对、响应解析得对不对」：
把 urllib.request.urlopen 换成一个假的响应对象，网络这一步被摘掉，
剩下全是真实代码。
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from guocoding.providers import DeepSeekProvider
from guocoding.tools import TOOL_SPECS


class _FakeHTTPResponse:
    """够用的假响应：支持 with 语句，read() 返回预置字节。"""

    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        """HTTPError 在析构时会调用 fp.close()，补上空实现，否则测试输出会被噪音刷屏。"""
        return None


class DeepSeekProviderTestCase(unittest.TestCase):
    def test_request_and_parse(self) -> None:
        """检查请求三要素（地址 / 鉴权 / 结构），以及工具调用的解析。"""
        response_body = {
            "choices": [
                {
                    "message": {
                        "content": "我先读文件。",
                        "tool_calls": [
                            {
                                "id": "call_abc",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"path": "a.txt"}',
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

        provider = DeepSeekProvider(api_key="sk-test", model="deepseek-flash")
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["request"] = request
            captured["timeout"] = timeout
            return _FakeHTTPResponse(response_body)

        with patch("guocoding.providers.urllib.request.urlopen", fake_urlopen):
            reply = provider.complete(
                messages=[{"role": "user", "content": "读 a.txt"}],
                tools=TOOL_SPECS,
            )

        request = captured["request"]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-test")

        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "deepseek-flash")
        # 温度必须是 0：agent 要可复现，不要让模型自由发挥
        self.assertEqual(payload["temperature"], 0)
        # 思考模式默认开启，但带 tools 时必须回传 reasoning_content，否则 400，
        # 所以这里必须显式关掉（见 providers.py 里的注释）
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["tool_choice"], "auto")
        # 六个工具都在，且顺序固定：顺序变了会让提示前缀变化、缓存失效（FR-29）
        self.assertEqual(
            [tool["function"]["name"] for tool in payload["tools"]],
            ["read_file", "write_file", "edit_file", "list_files", "search_text", "run_shell"],
        )

        self.assertEqual(reply.text, "我先读文件。")
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertEqual(reply.tool_calls[0].id, "call_abc")
        self.assertEqual(reply.tool_calls[0].name, "read_file")
        # arguments 要已经从 JSON 字符串解析成 dict，loop 才能直接 **kwargs 调用
        self.assertEqual(reply.tool_calls[0].arguments, {"path": "a.txt"})

    def test_http_error_carries_body(self) -> None:
        """HTTP 出错时要把响应体带出来，否则 401 和 400 看起来一模一样。"""
        import urllib.error

        error = urllib.error.HTTPError(
            url="https://api.deepseek.com/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=_FakeHTTPResponse({"error": {"message": "invalid api key"}}),
        )
        provider = DeepSeekProvider(api_key="sk-wrong")

        with patch("guocoding.providers.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(RuntimeError) as context:
                provider.complete(messages=[{"role": "user", "content": "hi"}], tools=[])

        self.assertIn("401", str(context.exception))
        self.assertIn("invalid api key", str(context.exception))


if __name__ == "__main__":
    unittest.main()
