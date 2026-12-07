"""上下文预算：让 agent 在撞上 400 之前就知道自己装不装得下。

为什么需要这一层：模型的上下文窗口是硬约束，但主循环不知道。`max_steps`
只限制"问几轮"，不限制"每轮带多少"。一个 20 轮的会话，每轮回灌两三个 16KB
的工具输出，累积起来早就超过 128K 窗口了。那时请求会直接返回 400，
而用户看到的是一个网络错误——既不知道是"装满了",也不知道该丢掉哪一段。

这一层做三件事：

1. **估算**当前请求有多大。DeepSeek 没有 count_tokens 接口，只能按字符估，
   但每轮的真实 `usage.prompt_tokens` 能反过来校准估算系数，几轮之后就收敛。
2. **淘汰**：超过阈值时从最旧的工具输出开始，把内容换成一句"去哪里重读"的
   指针。工具输出是上下文的绝对大头，也是唯一"丢了还能从磁盘拿回来"的东西。
3. **终止**：可淘汰的都淘汰完还是装不下，就明确停下，不发那个必然失败的请求。

一条不会破的底线：**只改发给模型的 messages，事件日志一个字都不删**。
事件是恢复时的唯一事实来源（M2），为了省 token 删掉它，等于拿可恢复性
换一次请求的成功——那笔交易永远是亏的。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

# 窗口默认值。写死而不是去查接口：DeepSeek 没有"告诉我你的窗口"这种能力，
# 而这个值换模型就会变，所以留了环境变量口子（DEEPSEEK_CONTEXT_WINDOW）。
DEFAULT_WINDOW = 128_000

# 给模型的输出预留的位置。窗口是"输入 + 输出"共享的：把输入用满，
# 模型连一句话都说不完就撞上上限，表现为"回答被截断"——比 400 更难懂。
DEFAULT_OUTPUT_RESERVE = 8_000

# 用到这个比例就开始淘汰。留 30% 的余量，是为了避免"刚淘汰完，
# 下一轮的工具结果又把它顶回去"的抖动。
DEFAULT_COMPACT_AT = 0.70

# 淘汰的目标比例：比触发线再低 10 个点。只腾到触发线附近的话，
# 下一轮加几个工具结果就又超了——一次多腾一点，抖动会少很多。
COMPACT_SLACK = 0.10

WINDOW_ENV = "DEEPSEEK_CONTEXT_WINDOW"

# 估算口径：汉字按 1 字 1 token（保守，宁可高估），其余字符按 3.5 字符 1 token。
# 这些系数不必精确——`calibrate()` 会用真实 usage 把它们整体修正掉。
# 重要的是"稳定"：同一段文本每次估出来的数一样，否则淘汰的决策会自己抖。
_CJK_RANGES = (
    ("\u4e00", "\u9fff"),  # 基本汉字
    ("\u3040", "\u30ff"),  # 日文假名
    ("\uac00", "\ud7af"),  # 韩文音节
)

# 超过这个长度的文本改用采样估算：逐字符扫 2MB 要 100ms 以上，
# 而它带来的精度提升对"70% 触发线"这个量级的判断没有意义。
_SAMPLE_THRESHOLD = 200_000
_SAMPLE_SIZE = 50_000


def estimate_tokens(text: str) -> int:
    """粗估一段文本占多少 token。

    为什么不用"len/4"这种一刀切：中英文的 token 密度差三倍以上。中文代码
    注释和纯英文配置读同一个窗口，用同一个系数会让其中一边偏得离谱。
    """
    if not text:
        return 0

    if len(text) > _SAMPLE_THRESHOLD:
        # 采样外推：假设文本内部的字符分布是均匀的。对日志、代码这类内容
        # 基本成立；就算不成立，误差也远小于"完全不估"。
        head = text[:_SAMPLE_SIZE]
        return int(estimate_tokens(head) * len(text) / _SAMPLE_SIZE)

    cjk = 0
    for char in text:
        for low, high in _CJK_RANGES:
            if low <= char <= high:
                cjk += 1
                break
    other = len(text) - cjk
    return cjk + int(other / 3.5) + 1


def parse_window(raw: str | None) -> tuple[int, str]:
    """读环境变量里的窗口大小，返回（生效值, 错误说明）。

    错误说明为空表示没问题。不在这里打印：模块不该往终端写字，
    由 CLI 决定要不要告警——但**必须能告警**，静默用默认值会让用户
    以为自己调的窗口生效了。
    """
    if raw is None or not raw.strip():
        return DEFAULT_WINDOW, ""
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_WINDOW, f"{WINDOW_ENV}={raw!r} 不是整数，按默认 {DEFAULT_WINDOW} 处理"
    if value < 2_000:
        # 小于 2000 的窗口连系统提示都装不下，一定是写错了（比如填了 128 而不是 128000）
        return DEFAULT_WINDOW, f"{WINDOW_ENV}={value} 太小（至少 2000），按默认 {DEFAULT_WINDOW} 处理"
    return value, ""


def window_from_env() -> int:
    """方便调用方的简写：只要生效值，不要错误说明。"""
    return parse_window(os.environ.get(WINDOW_ENV))[0]


# 淘汰后留在原位的占位文本。它必须回答两个问题：
# 「原来这里是什么」和「我要怎么再看到它」。只说"已淘汰"等于把内容弄丢了。
_EVICTED_NOTE = (
    "[上下文预算淘汰] 这里原本是 {summary} 的输出（约 {tokens} tokens），"
    "已从上下文移除；文件内容仍在磁盘上，事件日志里也保留了原文。"
    "需要时用 read_file 的 offset/limit 分段重读，不要直接重跑整条命令。"
)


@dataclass
class ContextBudget:
    """一次会话的上下文预算：配置 + 运行时的统计与校准状态。

    配置和状态放在一起，是因为它们互相依赖：估算准不准取决于拿到了多少
    真实样本，而"要不要淘汰"又取决于估算值。
    """

    # ── 配置（构造时定，运行中不改）──
    window: int = DEFAULT_WINDOW
    output_reserve: int = DEFAULT_OUTPUT_RESERVE
    compact_at: float = DEFAULT_COMPACT_AT

    # ── 运行时状态（由 record / fit 更新）──
    # 估算校准系数：真实值 / 估算值。1.0 表示还没校准过。
    ratio: float = 1.0
    samples: int = 0
    # 最近一轮请求的实际大小（真实或估算）。它才是"现在装了多满"的答案。
    last_prompt: int = 0
    # 最近一次 fit() 算出来的"这次要发出去多大"。留着是因为调用方紧接着
    # 就要拿它去校准，重算一遍等于把整批 messages 又扫一遍。
    last_request: int = 0
    # 同一轮，但**校准前**的原始估算值。校准的分子分母必须来自同一口径：
    # 用"校准后的估算"去比"真实的 usage"，等于把系数自己套自己，
    # 收敛会变成一个没有不动点的迭代。这个值还会写进事件，
    # 恢复会话时靠它重放校准序列（见 warm_up）。
    last_raw: int = 0
    # 最近一轮的大小是估的还是真的。循环结束时已经没有那一轮的局部变量了，
    # 只能靠这个字段还原"这个数字能不能当账单看"。
    last_estimated: bool = True
    # 累计消耗：每轮的 prompt 相加 = 这次会话真实付了多少输入 token。
    spent_prompt: int = 0
    spent_completion: int = 0
    # 累计里有没有估算成分。只记"最后一轮"是不够的：spent_prompt 是各轮相加，
    # 只要有一轮没拿到 usage，这个总数就不完全等于账单，不能当账看。
    any_estimated: bool = False
    # 淘汰统计：发生了多少次、一共腾出多少 token。
    evictions: int = 0
    evicted_tokens: int = 0

    # 工具声明的成本是固定的，只算一次。用 id 判断是不是同一份 list：
    # loop 每轮传的是同一个对象，所以这个缓存命中率是 100%。
    _tools_id: int = field(default=0, repr=False)
    _tools_cost: int = field(default=0, repr=False)

    # ── 派生值 ────────────────────────────────────────────
    @property
    def reserve(self) -> int:
        """实际生效的输出预留。

        为什么要有这一层：`output_reserve` 是按 128K 窗口定的绝对值（8K ≈ 6%）。
        窗口一缩小，同一个绝对值就会吃掉全部空间——9K 的窗口留 8K 给输出，
        输入只剩 1K，连系统提示都装不下，于是每次运行都被判成"永远溢出"。
        封顶到窗口的四分之一，小窗口才还有得用。
        """
        return min(self.output_reserve, self.window // 4)

    @property
    def limit(self) -> int:
        """真正能用来装输入的 token 数。"""
        return max(1, self.window - self.reserve)

    @property
    def trigger(self) -> int:
        """到这个量就开始淘汰。"""
        return int(self.limit * self.compact_at)

    @property
    def goal(self) -> int:
        """一次淘汰要腾到的目标，比触发线再低一点。"""
        floor = max(0.30, self.compact_at - COMPACT_SLACK)
        return int(self.limit * floor)

    # ── 计量 ──────────────────────────────────────────────
    def tool_cost(self, tools: list[dict] | None) -> int:
        """工具声明占的 token。它每轮都随请求发出，是本可以避免却避不开的固定开销。"""
        if not tools:
            return 0
        if id(tools) != self._tools_id:
            self._tools_id = id(tools)
            self._tools_cost = sum(
                estimate_tokens(json.dumps(spec, ensure_ascii=False)) for spec in tools
            )
        return self._tools_cost

    def cost(self, message: dict) -> int:
        """单条消息的成本（已校准）。用于展示和 goal 比较。"""
        return int(self.raw_cost(message) * self.ratio) + 4

    def raw_cost(self, message: dict) -> int:
        """单条消息的未校准估算。和 cost() 的差别只有那个 ratio 和协议开销。"""
        return estimate_tokens(message.get("content") or "") + sum(
            estimate_tokens((call.get("function") or {}).get("name") or "")
            + estimate_tokens((call.get("function") or {}).get("arguments") or "")
            for call in message.get("tool_calls") or []
        )

    def measure(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        """当前这批 messages 发出去大约多少 token（含工具声明）。"""
        return self.tool_cost(tools) + sum(self.cost(message) for message in messages)

    def measure_raw(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        """同一批 messages 的**未校准**估算值。

        校准系数只用来回答"换算成真实 token 是多少"，不能参与"要不要淘汰"的
        判断——否则同一个会话重放两次（估算系数随 usage 在变）可能淘汰出
        不一样的结果。恢复会话时上下文会和崩溃前对不上，M2 的"逐字重放"就废了。
        所以决策走这个数，展示走 measure()。
        """
        return self.tool_cost(tools) + sum(self.raw_cost(message) for message in messages)

    def calibrate(self, estimated: int, actual: int) -> None:
        """用一轮真实的 prompt_tokens 修正估算系数。

        为什么用指数平滑而不是直接取 actual/estimated：单轮的偏差有一半来自
        "这一轮模型恰好话多/话少"，直接赋值会让系数跟着抖，淘汰决策也随之抖。
        平滑之后收敛慢一点，但稳得多。

        `estimated` 必须是**未校准**的值（raw）：拿校准后的估算去除真实值，
        等于 `ratio *= actual / (raw*ratio)`，收敛过程会自我抵消，
        永远到不了正确值。
        """
        if estimated <= 0 or actual <= 0:
            return
        target = actual / estimated
        self.ratio = 0.6 * self.ratio + 0.4 * target
        # 夹在合理区间：一次异常的 usage（比如服务端算错了）不该把系数带飞，
        # 那会让后面所有淘汰判断都错。
        self.ratio = min(max(self.ratio, 0.5), 8.0)
        self.samples += 1

    def warm_up(self, events: list[dict]) -> int:
        """恢复会话时，用事件里记的 (raw, 真实 usage) 重放校准序列。

        为什么必须重放：淘汰决策依赖 ratio，而 ratio 是从 usage 学出来的。
        如果恢复时让它从 1.0 开始，同一个会话在崩溃前后会淘汰出不同的结果——
        模型看到的上下文变了，但它不知道（它以为自己还是接着刚才的想法在做）。
        M2 的承诺是"重放出来的上下文和崩溃前逐字一致"，这一条是它的一部分：
        预算状态也要从事件重建，而不是凭空重置。

        返回重放的样本数。旧会话没有 raw_tokens 字段，跳过即可——
        少校准几轮只会让估算偏保守一点，不会算出错误结果。
        """
        samples = 0
        for event in events:
            if event.get("type") != "model_reply":
                continue
            context = event.get("context") or {}
            raw = int(context.get("raw_tokens") or 0)
            actual = int((event.get("usage") or {}).get("prompt_tokens") or 0)
            if raw > 0 and actual > 0:
                self.calibrate(raw, actual)
                samples += 1
        return samples

    def record(self, usage: dict, measured: int) -> dict:
        """记下一轮的真实用量，返回给事件流用的快照。

        有 usage 就用真实的（它是标准答案），没有就用估算并标记
        `estimated: true`——假模型和库调用方不会给 usage，那种情况下
        必须让读日志的人知道这个数字是估的。

        `measured` 是**未校准**的估算值（`last_raw`），校准的分母用它，
        理由见 calibrate()。
        """
        prompt = int((usage or {}).get("prompt_tokens") or 0)
        completion = int((usage or {}).get("completion_tokens") or 0)

        if prompt:
            self.calibrate(measured, prompt)
            self.last_prompt = prompt
        else:
            self.last_prompt = measured
        self.last_estimated = not prompt
        # 只要有一轮是估的，累计数就整体带上了估算成分——这个标记只增不减，
        # 因为它描述的是"已经发生过的账里有没有估的部分"，不会因为后面
        # 某一轮拿到真实值而变干净。
        if self.last_estimated:
            self.any_estimated = True

        self.spent_prompt += self.last_prompt
        self.spent_completion += completion

        return self.snapshot(estimated=not prompt, prompt=self.last_prompt)

    def snapshot(self, *, estimated: bool, prompt: int) -> dict:
        """当前状态的读数，直接写进事件和界面。"""
        percent = round(prompt / self.limit * 100, 1) if self.limit else 0.0
        return {
            "prompt_tokens": prompt,
            "estimated": estimated,
            "limit": self.limit,
            "window": self.window,
            "percent": percent,
            "trigger": self.trigger,
            "samples": self.samples,
            # 未校准的估算值。它只为一件事存在：恢复会话时重放校准序列
            # （warm_up），让淘汰决策在崩溃前后保持一致。
            "raw_tokens": self.last_raw,
            "evictions": self.evictions,
            "evicted_tokens": self.evicted_tokens,
            "spent_prompt": self.spent_prompt,
            "spent_completion": self.spent_completion,
            # spent_* 这组数字是否含估算。和上面的 estimated（当轮）分开：
            # 当轮读数用来判断"现在装多满"，累计读数用来对账，两者问的不是
            # 同一件事，共用一个标记必有一头是错的。
            "spent_estimated": self.any_estimated,
        }

    # ── 淘汰 ──────────────────────────────────────────────
    def fit(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
    ) -> tuple[list[dict], list[dict], bool]:
        """发请求之前调一次：装得下就原样返回，装不下就淘汰最旧的工具输出。

        返回（可能被改造过的 messages, 淘汰记录, 是否仍然装不下）。
        第三个值是真/说明"可淘汰的都淘汰完了还是超"——调用方必须因此停下，
        继续发只会拿到 400。
        """
        total = self.measure(messages, tools)
        # 未校准的同一批：它是校准的唯一可信分母（见 last_raw 的注释）。
        # 没有淘汰时它就等于"实际发出去的那一批"的大小，不用再算一遍。
        raw_total = self.measure_raw(messages, tools)
        self.last_raw = raw_total
        if total <= self.trigger:
            self.last_request = total
            return messages, [], False

        fixed = self.tool_cost(tools)
        # 目标按"messages 部分"折算：工具声明的成本无法淘汰，得先扣掉，
        # 否则永远腾不到目标，会把所有工具输出都清空还报"仍然超"。
        goal = max(1, self.goal - fixed)

        compacted, evicted, remaining = compact(messages, goal=goal, cost=self.cost)
        if evicted:
            self.evictions += len(evicted)
            self.evicted_tokens += sum(item["tokens"] for item in evicted)
            # 淘汰之后"实际发出去的那一批"变了，校准的分母也要跟着变——
            # 否则会把"没淘汰前的体积"当成这次请求的估算值，系数越校越偏。
            self.last_raw = self.measure_raw(compacted, tools)

        after = fixed + remaining
        self.last_request = after
        return compacted, evicted, after > self.limit


def _tail_start(messages: list[dict]) -> int:
    """最近一轮工具的起点：最后一个带 tool_calls 的 assistant 消息的下标。

    为什么从这里切开：最近一轮的工具结果绝对不能被淘汰。模型刚读到的文件
    如果立刻被丢掉，它唯一的反应就是再读一遍——然后又被丢掉。这不是省
    token，这是造一个死循环。
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            return index
    return len(messages)


def _tool_summaries(messages: list[dict]) -> dict[str, str]:
    """tool_call_id → "工具名(参数)"，用于淘汰时告诉模型原来这里是什么。

    tool 消息本身只有 tool_call_id，没有工具名和参数；要拿到它们只能回到
    对应的 assistant 消息里找。这也是为什么淘汰不能只处理 tool 消息。
    """
    index: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            call_id = call.get("id")
            if not call_id:
                continue
            function = call.get("function") or {}
            name = function.get("name") or "?"
            arguments = function.get("arguments") or "{}"
            if len(arguments) > 120:
                arguments = arguments[:120] + "…"
            index[call_id] = f"{name}({arguments})"
    return index


def compact(
    messages: list[dict],
    *,
    goal: int,
    cost,
) -> tuple[list[dict], list[dict], int]:
    """从最旧的工具输出开始，一条条换成"指针"，直到总量降到 goal 以下。

    返回（新的 messages, 淘汰记录, 剩余估算量）。

    为什么只淘汰 tool 消息：用户指令和模型自己的回答量小，而且删掉它们
    会让对话结构不合法（assistant 有 tool_calls 却没有对应结果）。工具输出
    既是最大头，又是唯一"磁盘上还有一份原文"的东西——淘汰它是唯一无损的减法。

    为什么用浅拷贝 + 逐条替换而不是重建：未被淘汰的消息要逐字保留，
    包括 tool_calls 这类嵌套结构。重建一遍等于有机会改坏它们。
    """
    total = sum(cost(message) for message in messages)
    if total <= goal:
        return messages, [], total

    boundary = _tail_start(messages)
    candidates = [
        index
        for index, message in enumerate(messages)
        if index < boundary and message.get("role") == "tool"
    ]
    if not candidates:
        # 没有可淘汰的工具输出（比如用户一次贴了 200KB 文本）：
        # 这个情况只能由调用方终止，不能硬凑。
        return messages, [], total

    summaries = _tool_summaries(messages)
    result = list(messages)
    evicted: list[dict] = []

    for index in candidates:  # 最旧的先：它离当前任务最远，丢了最不影响推理
        if total <= goal:
            break

        message = messages[index]
        original = message.get("content") or ""
        tokens = cost(message)
        call_id = message.get("tool_call_id")
        summary = summaries.get(call_id, "工具")
        note = _EVICTED_NOTE.format(summary=summary, tokens=tokens)

        replacement = {**message, "content": note}
        replaced_cost = cost(replacement)

        result[index] = replacement
        total -= tokens - replaced_cost
        evicted.append(
            {
                "id": call_id,
                # summary 里有工具名和参数，翻日志时能直接看出"丢的是哪次读"
                "tool": summary,
                "tokens": tokens,
            }
        )

    return result, evicted, max(total, 0)
