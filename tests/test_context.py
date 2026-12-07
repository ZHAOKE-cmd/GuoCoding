"""上下文预算的自检：估算、校准、淘汰、终止。

这些用例直接构造 messages 调预算层，不经过 loop——"淘汰算法对不对"和
"循环有没有按时调用它"是两个问题，混在一个测试里，失败时看不出该看哪层。
"""

from __future__ import annotations

import json
import unittest

from guocoding.context import (
    DEFAULT_WINDOW,
    ContextBudget,
    compact,
    estimate_tokens,
    parse_window,
)


def build_messages(turns: int, *, size: int = 4_000, system: str = "系统提示", user: str = "看看这些文件"):
    """造一份有 N 轮工具调用的对话，每轮一个 size 字符的工具输出。

    结构必须和真实回灌一致：assistant 带 tool_calls，紧跟一条 tool 结果。
    少了这个配对，淘汰时拿不到工具名，测出来的"占位符"就是假的。
    """
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    for index in range(turns):
        call_id = f"call_{index}"
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": f"f{index}.txt"}),
                        },
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": call_id, "content": "x" * size})
    return messages


class EstimateTestCase(unittest.TestCase):
    def test_empty_text_is_zero(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)

    def test_chinese_costs_more_than_ascii(self) -> None:
        """同样字符数，中文占的 token 明显更多。

        这条断言就是在保护"不能用 len/4 一刀切"那个判断：
        一刀切的系数会让中文文件被低估三倍，淘汰永远不触发。
        """
        chinese = estimate_tokens("上" * 1000)
        ascii_text = estimate_tokens("a" * 1000)
        self.assertGreater(chinese, ascii_text * 2)

    def test_same_text_gives_same_number(self) -> None:
        """同样的输入必须估出同样的值。

        估算抖动会让淘汰决策自己抖：同一批 messages 上一轮说超了、
        下一轮说没超，于是反复淘汰又反复重读。
        """
        text = "abc中文混排" * 100
        self.assertEqual(estimate_tokens(text), estimate_tokens(text))

    def test_long_text_is_sampled_not_scanned(self) -> None:
        """超长文本走采样，结果仍在合理量级。

        采样是为了不让一次 2MB 的扫描拖慢每一轮；但它不能估出离谱的值，
        否则淘汰会误判。
        """
        text = "a" * 500_000
        value = estimate_tokens(text)
        self.assertGreater(value, 100_000)
        self.assertLess(value, 200_000)


class WindowTestCase(unittest.TestCase):
    def test_missing_env_uses_default(self) -> None:
        self.assertEqual(parse_window(None), (DEFAULT_WINDOW, ""))
        self.assertEqual(parse_window("   "), (DEFAULT_WINDOW, ""))

    def test_valid_value_is_used(self) -> None:
        self.assertEqual(parse_window("64000"), (64_000, ""))

    def test_garbage_falls_back_but_says_so(self) -> None:
        """解析失败必须带一句说明：静默退回默认值，用户会以为自己的设置生效了。"""
        value, note = parse_window("128k")
        self.assertEqual(value, DEFAULT_WINDOW)
        self.assertIn("不是整数", note)

    def test_absurdly_small_value_is_rejected(self) -> None:
        """填成 128 而不是 128000 是很容易犯的错，这种值连系统提示都装不下。"""
        value, note = parse_window("128")
        self.assertEqual(value, DEFAULT_WINDOW)
        self.assertIn("太小", note)


class CalibrateTestCase(unittest.TestCase):
    def test_ratio_converges_to_truth(self) -> None:
        """真实值一直是估算的两倍，系数就该慢慢收敛到 2。

        为什么用平滑而不是直接赋值：平滑慢一点，但不会被单轮抖动带跑。
        所以这里断言的是"在逼近"，不是"立刻等于"。
        """
        budget = ContextBudget(window=100_000, output_reserve=0)
        for _ in range(20):
            budget.calibrate(1_000, 2_000)
        self.assertAlmostEqual(budget.ratio, 2.0, delta=0.05)

    def test_absurd_usage_is_clamped(self) -> None:
        """一次异常的 usage 不该把系数带飞——它会污染后面所有淘汰判断。"""
        budget = ContextBudget(window=100_000, output_reserve=0)
        budget.calibrate(100, 1_000_000)
        self.assertLessEqual(budget.ratio, 8.0)

    def test_record_without_usage_is_marked_estimated(self) -> None:
        """假模型不给 usage，数字就必须标成估算的。

        把估算值当账单看，是这类工具最常见的谎言来源。
        """
        budget = ContextBudget(window=100_000, output_reserve=0)
        info = budget.record({}, 1_234)
        self.assertTrue(info["estimated"])
        self.assertEqual(info["prompt_tokens"], 1_234)

    def test_record_with_usage_is_exact(self) -> None:
        budget = ContextBudget(window=100_000, output_reserve=0)
        info = budget.record({"prompt_tokens": 900, "completion_tokens": 50}, 1_200)
        self.assertFalse(info["estimated"])
        self.assertEqual(info["prompt_tokens"], 900)
        # 累计消耗是这次会话的账单，要加上输出那部分
        self.assertEqual(info["spent_prompt"], 900)
        self.assertEqual(info["spent_completion"], 50)

    def test_spent_estimate_flag_covers_all_turns(self) -> None:
        """累计数的"估/真"标记要被任何一轮的估算污染，且不会洗掉。

        具体场景：前两轮没拿到 usage（网络代理改写了响应、或走的是假模型），
        第三轮拿到了真实值。此时 `estimated`（当轮）是 False，但各轮相加的
        `spent_prompt` 里混着前两轮的估算——拿它去对账会差一截。
        两个标记分开，才问得清"现在装多满"和"这次花了多少"。
        """
        budget = ContextBudget(window=100_000, output_reserve=0)
        budget.record({}, 1_000)
        budget.record({}, 1_100)
        info = budget.record({"prompt_tokens": 1_200}, 1_300)

        self.assertFalse(info["estimated"], "最后一轮确实是真实值")
        self.assertTrue(info["spent_estimated"], "但累计数里含估算，不能当账单")
        self.assertEqual(info["spent_prompt"], 1_000 + 1_100 + 1_200)

    def test_fully_real_session_is_not_marked_estimated(self) -> None:
        """全程有 usage 时不能误标——否则真实账单会被当成估算，白丢一个可信信号。"""
        budget = ContextBudget(window=100_000, output_reserve=0)
        budget.record({"prompt_tokens": 800}, 900)
        info = budget.record({"prompt_tokens": 950}, 1_000)
        self.assertFalse(info["spent_estimated"])


class CompactTestCase(unittest.TestCase):
    def setUp(self) -> None:
        # 窗口调小，让几条 4000 字符的工具输出就能触发，不用造 100KB 数据
        self.budget = ContextBudget(window=3_000, output_reserve=0, compact_at=0.7)

    def test_oldest_tool_output_goes_first(self) -> None:
        """淘汰必须从最旧的开始：它离当前任务最远，丢了最不影响推理。"""
        messages = build_messages(3)
        result, evicted, _ = compact(messages, goal=1_500, cost=self.budget.cost)

        self.assertTrue(evicted)
        # 第一条被淘汰的是 call_0（最旧），不是 call_2（最近）
        self.assertEqual(evicted[0]["id"], "call_0")
        # summary 里给模型看的是"读了哪个文件"，这比 call_id 有用得多：
        # 它要据此决定去重读什么，而不是去查一个它无法使用的内部编号。
        self.assertIn("f0.txt", evicted[0]["tool"])

    def test_recent_turn_is_protected(self) -> None:
        """最近一轮的工具结果不能被淘汰。

        模型刚读到的文件立刻消失，它只会再读一遍——然后又被丢掉。
        那不是省 token，是造一个死循环。
        """
        messages = build_messages(3)
        result, evicted, _ = compact(messages, goal=10, cost=self.budget.cost)

        evicted_ids = {item["id"] for item in evicted}
        self.assertNotIn("call_2", evicted_ids)
        # 只剩最近一轮时，再淘汰也腾不出更多空间
        last_tool = [m for m in result if m.get("role") == "tool"][-1]
        self.assertEqual(last_tool["content"], "x" * 4_000)

    def test_evicted_slot_says_what_was_there(self) -> None:
        """占位符必须说清"原来是哪次调用"，否则模型不知道怎么补回来。"""
        messages = build_messages(2)
        result, evicted, _ = compact(messages, goal=100, cost=self.budget.cost)

        replaced = result[3]["content"]
        self.assertIn("预算淘汰", replaced)
        self.assertIn("read_file", replaced)
        self.assertIn("offset/limit", replaced)
        self.assertIn(str(evicted[0]["tokens"]), replaced)

    def test_untouched_messages_are_identical(self) -> None:
        """没被淘汰的消息要逐字保留，包括嵌套的 tool_calls。"""
        messages = build_messages(2)
        result, _, _ = compact(messages, goal=100, cost=self.budget.cost)

        self.assertEqual(result[0], messages[0])
        self.assertEqual(result[1], messages[1])
        self.assertEqual(result[2], messages[2])
        self.assertEqual(result[-1], messages[-1])

    def test_fits_already_means_no_change(self) -> None:
        messages = build_messages(1, size=100)
        result, evicted, remaining = compact(messages, goal=100_000, cost=self.budget.cost)

        self.assertEqual(evicted, [])
        self.assertIs(result, messages)
        self.assertGreater(remaining, 0)

    def test_no_tool_messages_cannot_be_compacted(self) -> None:
        """用户一次贴了 200KB 文本时，没有任何东西可淘汰——不能硬凑。"""
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "x" * 10_000},
        ]
        result, evicted, remaining = compact(messages, goal=10, cost=self.budget.cost)

        self.assertEqual(evicted, [])
        self.assertIs(result, messages)
        self.assertGreater(remaining, 10)


class FitTestCase(unittest.TestCase):
    def test_below_trigger_returns_untouched(self) -> None:
        budget = ContextBudget(window=100_000, output_reserve=0)
        messages = build_messages(1, size=100)

        result, evicted, overflow = budget.fit(messages, [])

        self.assertIs(result, messages)
        self.assertEqual(evicted, [])
        self.assertFalse(overflow)
        # last_request 要记下来，调用方紧接着拿它去校准
        self.assertEqual(budget.last_request, budget.measure(messages, []))

    def test_over_trigger_compacts_down_to_goal(self) -> None:
        budget = ContextBudget(window=3_000, output_reserve=0)
        messages = build_messages(3)

        result, evicted, overflow = budget.fit(messages, [])

        self.assertTrue(evicted)
        self.assertFalse(overflow)
        # 淘汰之后的量要落回目标线以下，否则下一轮立刻又得淘汰
        self.assertLessEqual(budget.last_request, budget.goal + 50)
        self.assertEqual(budget.evictions, len(evicted))

    def test_overflow_when_nothing_left_to_drop(self) -> None:
        """连 system + user 都装不下时，必须明确终止而不是硬发。

        发出去只会拿到 400，而用户看到的是一个看不懂的网络错误。
        """
        budget = ContextBudget(window=200, output_reserve=0)
        messages = [
            {"role": "system", "content": "系" * 1_000},
            {"role": "user", "content": "再看一遍"},
        ]

        result, evicted, overflow = budget.fit(messages, [])

        self.assertTrue(overflow)
        self.assertEqual(evicted, [])

    def test_small_window_does_not_starve_the_input(self) -> None:
        """小窗口不能因为"给输出预留 8K"就一点输入空间都不剩。

        这条是手工演示时发现的：`DEEPSEEK_CONTEXT_WINDOW=9000` 配上默认的
        8000 预留，可用输入只剩 1000，连系统提示都装不下，于是每次运行
        都被判成"永久溢出"——用户在环境变量里调小窗口，得到的是一句
        "上下文已装满"，完全看不懂发生了什么。
        """
        budget = ContextBudget(window=9_000)
        self.assertGreaterEqual(budget.limit, 9_000 * 0.7)
        self.assertLess(budget.reserve, 9_000)

    def test_large_window_keeps_the_configured_reserve(self) -> None:
        """大窗口下预留量仍是配置的那个值：别把"封顶"变成"永远按比例"。"""
        budget = ContextBudget(window=DEFAULT_WINDOW)
        self.assertEqual(budget.reserve, 8_000)
        self.assertEqual(budget.limit, DEFAULT_WINDOW - 8_000)

    def test_tool_specs_are_counted(self) -> None:
        """工具声明每轮都随请求发出，是本可以避免却避不开的固定开销，必须计入。"""
        budget = ContextBudget(window=100_000, output_reserve=0)
        messages = build_messages(1, size=100)
        tools = [{"type": "function", "function": {"name": "read_file", "description": "读" * 500}}]

        self.assertGreater(
            budget.measure(messages, tools),
            budget.measure(messages, []),
        )


class DeterminismTestCase(unittest.TestCase):
    """同样的历史 + 同样的窗口，必须淘汰出同样的结果。

    为什么这条重要到要单独一个类：M2 承诺"恢复是重放，不是读存档"，
    而淘汰决策依赖一个从 usage 学出来的估算系数。系数如果不重放，
    同一个会话在崩溃前后会淘汰出不同的段落——模型看到的上下文悄悄变了，
    它却以为自己还在接着刚才的想法做事。那是最难查的一类错：
    没有报错，只有"它怎么突然忘了前面读过什么"。
    """

    def history(self) -> list[dict]:
        """造一段"真实值一直是估算 1.5 倍"的历史事件。"""
        return [
            {
                "type": "model_reply",
                "usage": {"prompt_tokens": 1_500},
                "context": {"raw_tokens": 1_000},
            },
            {
                "type": "model_reply",
                "usage": {"prompt_tokens": 3_000},
                "context": {"raw_tokens": 2_000},
            },
        ]

    def test_warm_up_reproduces_the_same_ratio(self) -> None:
        """重放校准序列必须得到和线上完全一样的系数。"""
        live = ContextBudget(window=100_000, output_reserve=0)
        for event in self.history():
            live.calibrate(event["context"]["raw_tokens"], event["usage"]["prompt_tokens"])

        resumed = ContextBudget(window=100_000, output_reserve=0)
        samples = resumed.warm_up(self.history())

        self.assertEqual(samples, 2)
        self.assertAlmostEqual(resumed.ratio, live.ratio, places=9)
        self.assertEqual(resumed.samples, live.samples)

    def test_eviction_matches_after_resume(self) -> None:
        """同一个 messages，线上跑一次、恢复后跑一次，淘汰的必须逐条相同。"""
        messages = build_messages(6, size=6_000)
        live = ContextBudget(window=8_000, output_reserve=0)
        for event in self.history():
            live.calibrate(event["context"]["raw_tokens"], event["usage"]["prompt_tokens"])
        _, live_evicted, _ = live.fit(list(messages))

        resumed = ContextBudget(window=8_000, output_reserve=0)
        resumed.warm_up(self.history())
        _, resumed_evicted, _ = resumed.fit(list(messages))

        self.assertTrue(live_evicted, "这条用例没有触发淘汰，什么都没证明")
        self.assertEqual(
            [item["id"] for item in live_evicted],
            [item["id"] for item in resumed_evicted],
        )

    def test_without_history_the_decision_differs(self) -> None:
        """反证：不重放校准（系数从 1.0 起步）时，淘汰结果确实会不一样。

        没有这一条，上面那条可能只是因为"两个都淘汰了同样多"而碰巧通过。
        """
        messages = build_messages(6, size=6_000)
        live = ContextBudget(window=8_000, output_reserve=0)
        for event in self.history():
            live.calibrate(event["context"]["raw_tokens"], event["usage"]["prompt_tokens"])
        _, live_evicted, _ = live.fit(list(messages))

        cold = ContextBudget(window=8_000, output_reserve=0)
        _, cold_evicted, _ = cold.fit(list(messages))

        self.assertNotEqual(len(live_evicted), len(cold_evicted))

    def test_raw_tokens_survive_in_the_snapshot(self) -> None:
        """raw_tokens 必须落进事件，否则下一次恢复就没有重放的原料。"""
        budget = ContextBudget(window=20_000, output_reserve=0)
        messages = build_messages(2, size=100)
        budget.fit(messages)
        info = budget.record({}, budget.last_raw)
        self.assertGreater(info["raw_tokens"], 0)

    def test_old_events_without_raw_tokens_are_skipped(self) -> None:
        """旧会话没有这个字段：跳过即可，少校准几轮只会让估算偏保守。"""
        budget = ContextBudget(window=100_000, output_reserve=0)
        samples = budget.warm_up(
            [{"type": "model_reply", "usage": {"prompt_tokens": 900}, "context": {}}]
        )
        self.assertEqual(samples, 0)
        self.assertEqual(budget.ratio, 1.0)


if __name__ == "__main__":
    unittest.main()
