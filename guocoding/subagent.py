"""只读子代理（M4）：把"翻代码找线索"外包出去。

动机只有一条：**上下文预算**。主 agent 读五个文件才凑出一个结论，那五份原文
就永久占着它的窗口，而它真正需要的只是结论。子代理有自己的对话和预算，
用完即弃——主上下文里只留下几百字的回答。

为什么是只读的：

- 子代理拿不到 `write_file` / `edit_file` / `run_shell`，所以它**不可能**改坏东西，
  主循环也就不必为它再走一遍审批。审批是给人看的，而人一次只能看一件事。
- 委派真正危险的地方不是"子代理做错"，是"主 agent 把不该外包的判断外包了"。
  只读把这个风险压到最小：最坏情况是一段错误的调研结论，而不是一个被改坏的文件。

为什么它不能调 `task`：工具清单是白名单，只读三件套里没有它，递归天然不存在。

和 M4 需求里"子代理"的差距：这里是**同步、一次性、只读**。没有并行多子代理、
没有子代理之间通信、没有"子代理改文件后主 agent 复核"。那些都要先有 ACP 那样的
协议层，是 M4 的后半段，不在这一步。
"""

from __future__ import annotations

from pathlib import Path

from .context import ContextBudget
from .loop import TurnLoop
from .policy import READ_TOOLS
from .providers import Provider
from .store import Session
from .tools import TOOL_SPECS, TOOLS, ToolResult

# 子代理的系统提示。刻意和主 agent 不同：
# - 没有"改文件前先读原文"这类纪律，因为它根本不能改；
# - 强调"给结论 + 证据"，因为它的输出要进主上下文，啰嗦等于浪费。
SUBAGENT_PROMPT = """你是一个只读调研子代理，在一个代码库里替主 agent 查东西。

规则：
1. 你只有 read_file / list_files / search_text 三个工具，不能写文件、不能跑命令。
2. 只回答被问到的问题。给出可以直接使用的事实：路径、行号、原文关键片段。
3. 不要复述整个文件。先给结论，再给支撑它的那几行证据。
4. 找不到就明确说没找到，不要猜——主 agent 会拿你的结论去做决定。
5. 你只能看到被分派的那一句话，看不到主对话。所以不要问"还需要我做什么"。
"""

# 子代理一次能跑几步。比主 agent（默认 8）小，是因为它的任务范围窄：
# "找一样东西"正常两三次读就结束，跑到 6 步说明方向错了，再多也是烧钱。
DEFAULT_MAX_STEPS = 6

# 子代理输出进主上下文的上限。不设的话，它可以一次吐回 16KB 的原文，
# 那就等于把"外包"这件事白做了。
OUTPUT_CAP_CHARS = 8000

# 子代理能用哪些工具。从 policy.READ_TOOLS 取，而不是在这里再列一遍：
# 只读的定义只有一份，两处各写一个集合，早晚会出现"策略说只读、子代理却能写"。
READ_TOOL_NAMES = tuple(sorted(READ_TOOLS))


class Subagent:
    """一个只读的、一次性的子 agent。

    刻意做得很薄：它不持有会话、不记事件、不参与主循环的预算。
    每次 `run()` 都是一次干干净净的对话，跑完只剩一段字符串。
    那种"子代理可以接着上次继续"的设计，会把它的生命周期变成主循环要管的东西，
    而它存在的意义恰恰是"用完就丢"。
    """

    def __init__(
        self,
        provider: Provider,
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        window: int | None = None,
    ):
        self.provider = provider
        self.max_steps = max_steps
        # 子代理的窗口可以和主 agent 不同。默认跟主的一样（128K）：
        # 它读的文件不多，撞窗口是主 agent 的事。
        self.window = window
        self.tools = {name: TOOLS[name] for name in READ_TOOL_NAMES}
        self.tool_specs = [
            spec for spec in TOOL_SPECS if spec["function"]["name"] in READ_TOOL_NAMES
        ]

    def run(self, prompt: str, root: Path) -> ToolResult:
        """跑一次调研，把结局收成一个 ToolResult。

        为什么失败也要返回 `output`：子代理没完成时，它的最后一段话往往正是
        主 agent 需要的信息（"文件读不完，上下文装满了"）。只给一个 error
        会逼主 agent 再派一次，而它连失败原因都不知道。
        """
        if not prompt.strip():
            return ToolResult(ok=False, error="task 的 prompt 不能为空")

        # 每次新建一个 loop：子代理的预算、模式、步数上限都独立于主循环。
        # 复用主 loop 会把它的事件写进主会话——那正好是"外包"要避免的事。
        loop = TurnLoop(
            provider=self.provider,
            tools=self.tools,
            tool_specs=self.tool_specs,
            workspace=root,
            mode="read-only",
            max_steps=self.max_steps,
            session=Session.memory(),
            system_prompt=SUBAGENT_PROMPT,
            budget=ContextBudget(window=self.window) if self.window else ContextBudget(),
        )

        try:
            result = loop.run(prompt)
        except RuntimeError as exc:
            # provider 失败（网络、鉴权）。子代理挂了不该让主 agent 也挂：
            # 主 agent 看到失败结果，可以自己读文件，也可以告诉用户。
            return ToolResult(ok=False, error=f"子代理运行失败：{exc}")

        text = result.final_text or ""
        truncated = len(text) > OUTPUT_CAP_CHARS
        if truncated:
            # 截断必须标注：主 agent 会把这段当事实用，不知道前面还有内容
            # 就会基于半句话下结论。
            text = text[:OUTPUT_CAP_CHARS] + f"\n\n（子代理的结论超过 {OUTPUT_CAP_CHARS} 字，已截断）"

        if result.reason != "completed":
            return ToolResult(
                ok=False,
                output=text,
                error=f"子代理没能完成（{result.reason}）",
                truncated=truncated,
            )
        if not text.strip():
            return ToolResult(
                ok=False,
                error="子代理没有给出结论（可能一直在调工具，步数用完了）",
            )
        return ToolResult(ok=True, output=text, truncated=truncated)
