"""Turn loop：agent 的主循环（需求文档 6.1 的状态机）。

一次任务就是「问模型 → 它要调工具 → 执行 → 把结果喂回去 → 再问」，
直到它不再要工具，或者步数用完。

状态顺序（对应 6.1）：
    IDLE → CALL_MODEL → PARSE → VALIDATE → APPROVE → DISPATCH → OBSERVE → 回到 CALL_MODEL / END
本阶段的安全措施有三道：路径边界（工具只能碰工作区内）、权限策略
（policy.py：四档模式、计划模式、危险命令分级、受保护路径）和审批门
（策略说"问"的时候问人，拒绝即整批不执行）。

M2 起，事件不再只是内存里的打印素材：它们会同时写进
`<工作区>/.agent/sessions/<id>/events.jsonl`，`run()` 可以从事件重放恢复上下文。
事件是唯一事实来源，不额外存 messages 快照——两份状态一定会打架。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .context import ContextBudget
from .hooks import POST, PRE, HookSpec, run_hooks
from .mcp import MCP_PREFIX
from .policy import (
    ALLOW,
    DEFAULT_MODE,
    DENY,
    MODES,
    READ_TOOLS,
    classify_command,
    decide,
    grant_key,
)
from .providers import ModelReply, Provider, ToolCall
from .store import Session, dangling_calls, replay_messages
from .tools import SERIAL_TOOLS, TASK_SPEC, TOOL_SPECS, TOOLS, ToolResult

# 系统提示刻意短。它每一轮都随请求发出，写长了既费 token 又容易和用户指令打架。
SYSTEM_PROMPT = """你是一个本地 coding agent，在用户的项目目录里工作。

规则：
1. 需要知道文件内容时调用工具读取，不要凭猜测回答。
2. 只做用户要求的事，不要顺手改动无关文件。
3. 工具结果里 truncated=true 表示你只看到了文件的一部分，回答时要说明这一点。
4. 修改文件前先用 read_file 确认原文；edit_file 的 old_text 必须逐字一致且唯一。
5. 跑命令用 run_shell，一次一条（没有管道和 &&）；先跑只读命令看清楚现状，再动手改。
"""


@dataclass
class RunResult:
    """一次 run 的结果：给用户看的最终文本 + 给程序看的事件流。

    reason 让 CLI 能把「为什么停下」翻译成退出码；denials 让脚本知道
    「这次跑完了，但有些动作没获批准」——只看 final_text 是看不出来的。
    """

    final_text: str
    events: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    reason: str = "completed"
    denials: int = 0
    # 跑完时计划模式是否还开着。CLI 靠它决定"要不要把这段文本当计划去问批准"：
    # 同样一句"我打算改这三个文件"，在计划模式下是待批的计划，
    # 在普通模式下只是模型的叙述，不该拿去问。
    plan_mode: bool = False
    # 最后一轮的上下文读数（含累计消耗、淘汰次数）。CLI 打总账用。
    # 空 dict 表示这一轮根本没发出请求（比如恢复被拒），没有可报的量。
    context: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Block:
    """被拦下的那只调用，以及要原样回灌给模型的原因。

    为什么不只返回 ToolCall、让调用方自己编原因：原因分成"策略拒绝"和
    "人不同意"两类，模型对它们的反应完全不一样——前者要它换方案，
    后者要它停下来问用户。把原因和调用绑在一起，就不会在调用方手里走丢。
    """

    call: ToolCall
    message: str
    # 这次拦截要不要算进"有动作被拒"（决定退出码 4）。
    # 计划模式下被拒是模式的正常行为，不算——否则"计划已出、等你批准"会以
    # 失败码结束，脚本把它当成了"出问题"。
    counts: bool = True


def _deny_all(call: ToolCall) -> bool:
    """没有审批通道时的默认策略：一律拒绝。

    fail-closed 是刻意的。写操作是唯一能造成不可逆后果的动作，
    在没人能点头的情况下放行，等于没有边界。

    （为什么不在这里返回 APPROVE_DENY 字符串：它同时要充当"用户当场说不行"
    和"这里根本没人在"两种情形，而两者在下游是同一件事——拒绝。返回
    最短的那个值就够了，_normalize 会把它归成 APPROVE_DENY。）
    """
    return False


# 审批通道的形状：给它一次调用，它回答"这一次""本会话同类都不问了""不行"。
# 返回 bool 也算数（True=这一次，False=拒绝），因为库调用方和测试用
# `lambda call: True` 表达"我批准"最自然，没理由为了三档而让它们改写。
# 字符串取值的常量见下，拼错一律按拒绝处理（fail-closed）。
Approver = Callable[[ToolCall], object]

# 一次审批的三种回答。
APPROVE_ONCE = "once"
APPROVE_SESSION = "session"
APPROVE_DENY = "deny"

# 恢复时的确认通道：给它一批「结果未知」的调用，它说要不要继续。
# 和 approver 分开，是因为问的不是同一件事：approver 问「这个动作能做吗」，
# 这里问「上次可能已经做了，你还想接着往下走吗」。
DanglingConfirmer = Callable[[list[dict]], bool]


def _normalize(answer: object) -> str:
    """把审批通道的回答收敛成三种取值之一。

    为什么在这里做而不是要求所有人返回字符串：`lambda call: True` 是表达
    "我批准"最自然的写法，测试和库调用方都在用。让它们为了三档改写，
    换来的只是一句更啰嗦的 lambda。

    拼错/意料之外的返回值一律按**拒绝**处理：这是 fail-closed 的延续。
    一个把 "yes " 写成 "yess" 的调用方，应该得到"没批准"，而不是
    "看起来不像拒绝所以放行"。
    """
    if answer is True:
        return APPROVE_ONCE
    if answer is False or answer is None:
        return APPROVE_DENY
    text = str(answer).strip().lower()
    if text in {APPROVE_ONCE, "y", "yes", "是", "好"}:
        return APPROVE_ONCE
    if text in {APPROVE_SESSION, "a", "always"}:
        return APPROVE_SESSION
    return APPROVE_DENY


def _allow_dangling(calls: list[dict]) -> bool:
    """没有确认通道时的默认策略：继续。

    和 approver 的 fail-closed 相反，这里默认放行，理由是风险已经由别处兜住了：
    悬挂调用不会自动重跑，模型若要重试必须再过一次审批门。确认通道的价值是
    「少一次多余的模型调用」，不是「最后一道安全屏障」——所以库调用方不给它，
    行为退化成 M2 之前那样，不会突然跑不动。
    """
    return True


def _is_serial(name: str) -> bool:
    """这次调用要不要串行执行。

    本地写工具和 `run_shell` 必须串行，理由见 `_execute`。
    外部工具（`mcp__` 开头）也串行：我们看不出它会不会写磁盘、会不会抢端口，
    而"看不出"在这里只能按最坏情况处理。同一个服务器上并发两个调用，
    还可能让某些实现把请求和响应搅乱。
    """
    return name in SERIAL_TOOLS or name.startswith(MCP_PREFIX)


def _has_side_effect(call: dict) -> bool:
    """这次悬挂调用有没有可能已经改了磁盘。

    判断标准从"工具名"细化到"命令内容"：`run_shell` 悬着一条 `git status`，
    重跑一次只是再看一眼现状，没有不可逆后果；拿这种问题去打断用户，
    只会让"结果未知"这个提示变成噪音，真正危险的那次反而被按成了回车。

    normal 级（比如 `make`、`npm test`）仍按"有副作用"处理：看不出副作用
    不等于没有，错误地少问一次比多问一次的代价大得多。
    """
    name = call.get("name")
    if name.startswith(MCP_PREFIX):
        # 外部工具的能力我们不知道。正常级命令都能改磁盘，外部工具更没理由乐观。
        return True
    if name == "task":
        # 子代理只读：重跑一次只是再花一次 token，没有不可逆后果。
        # 拿它去打断用户，会让"结果未知"这个提示变成噪音。
        return False
    if name not in SERIAL_TOOLS:
        return False
    if name != "run_shell":
        # write_file / edit_file：只要发出过请求，文件就可能已经被改过
        return True
    arguments = call.get("arguments") or {}
    level, _ = classify_command(str(arguments.get("command", "")))
    return level != "safe"


class TurnLoop:
    """把 provider 和工具串成一个循环。"""

    def __init__(
        self,
        provider: Provider,
        tools: dict = TOOLS,
        tool_specs: list[dict] = TOOL_SPECS,
        max_steps: int = 8,
        workspace: str | Path | None = None,
        approver: Approver | None = None,
        session: Session | None = None,
        dangling_confirmer: DanglingConfirmer | None = None,
        mode: str = DEFAULT_MODE,
        plan_mode: bool = False,
        budget: ContextBudget | None = None,
        on_event: Callable[[dict], None] | None = None,
        hooks: list[HookSpec] | None = None,
        system_prompt: str = SYSTEM_PROMPT,
        subagent=None,
    ):
        if mode not in MODES:
            # 拼错的模式名必须立刻炸，不能悄悄退回默认值：
            # 用户以为自己开了 read-only，实际是 ask，那一刻的信任是补不回来的。
            raise ValueError(f"未知权限模式：{mode!r}（可选：{'、'.join(MODES)}）")
        self.provider = provider
        # 子代理（M4）：不传就没有 `task` 工具，模型也就看不到它。
        # 它是**可选**能力，因为每用一次就多一整轮子对话——用户该知道自己开了什么。
        self.subagent = subagent
        self.tool_specs = list(tool_specs)
        if subagent is None:
            self.tools = tools
        else:
            # 复制一份再挂 task：`tools` 默认是模块级的 TOOLS 字典，
            # 就地写入会让"开着子代理的进程"污染同一进程里的其它 loop。
            self.tools = dict(tools)
            self.tools["task"] = self._run_subagent
            self.tool_specs = [*self.tool_specs, TASK_SPEC]
        # 系统提示可以换：只读子代理用的那一份和主 agent 完全不同
        # （见 subagent.SUBAGENT_PROMPT）。写死成模块常量的话，子代理只能继承
        # "改文件前先读原文"这类它根本用不上的纪律。
        self.system_prompt = system_prompt
        # 步数上限是死循环的兜底。没有它，模型可以无限要求调工具，
        # 一路烧 token 到上下文爆掉。
        self.max_steps = max_steps
        # 工作区根：所有工具路径必须落在它内部。默认取启动时的 cwd，
        # 这是 M1 权限策略的锚点——以后只换「来源」（配置/参数），不改形状。
        self.workspace = Path(workspace).resolve() if workspace else Path.cwd().resolve()
        # 审批通道：CLI 注入终端 y/N，测试注入固定回答。不传就是「一律拒绝」，
        # 所以库调用方必须显式给出通道才写得动文件——这是有意的。
        self.approver = approver or _deny_all
        # 会话：事件的落点，也是恢复时的来源。不传就是纯内存会话，
        # 行为和 M0 一致（测试和库调用方不需要在磁盘上留垃圾）。
        self.session = session or Session.memory()
        # 「这份会话是从磁盘读回来的、还没在本进程里跑过」——只有这种情况下
        # 才该发 resume 事件、重放预算校准。不能用 session.resumed（事件非空）判：
        # REPL 里第二轮的事件列表同样非空，但那只是同一进程里的上一句话。
        self._restored = self.session.resumed
        # 恢复确认：只在「上次有副作用操作结果未知」时才被调用。
        # 默认放行，见 _allow_dangling 里的理由。
        self.dangling_confirmer = dangling_confirmer or _allow_dangling
        # 权限模式（FR-14）。它只影响策略判定，不影响工具本身能不能用——
        # 换句话说，模式是"谁来决定"，不是"有没有这个能力"。
        self.mode = mode
        # 计划模式（FR-17）：工具层强制只读。和 read-only 的区别在语义：
        # read-only 是"我今天只想看看"，计划模式是"你先交一份计划，我批了再动"。
        # 后者有一个明确的出口（批准），前者没有。
        self.plan_mode = plan_mode
        # 上下文预算：发请求前估一次量、超阈值就淘汰最旧的工具输出。
        # 默认按 128K 窗口构造，所以库调用方什么都不传也不会撞 400；
        # 测试可以注入一个很小的窗口来验证淘汰路径，不用真的造 100KB 数据。
        self.budget = budget or ContextBudget()
        # 事件回调：CLI 用它在 --jsonl 模式下边跑边吐，库调用方一般不给。
        # 为什么放在这里而不是让调用方订阅 session：事件是"刚发生"的东西，
        # 只有循环自己知道它产生的确切时刻；事后从 events 列表里扫，就丢了时序。
        self.on_event = on_event
        # 工具前后要跑的外部命令（FR-18）。空列表就是零开销：
        # 没有 hook 的会话连一次 subprocess 都不会起。
        self.hooks: list[HookSpec] = hooks or []
        # 本会话内的授权：grant_key → 批准理由。
        # 只活在内存里，不写 meta、不跨 resume——用户看不见的地方不续权。
        # 这是他批过的范围，不是"他以后都会同意"的承诺。
        self.grants: dict[str, str] = {}
        # 从工具声明里反推必填参数，避免「校验表」和「specs」两处各维护一份，
        # 改一处忘一处就是这个项目以后最容易出的 bug。
        # 从 self.tool_specs 生成，不是入参：开了子代理之后清单里多一个 task，
        # 用它做必填校验才对得上（用入参的话，task 会落到"没有必填参数"，
        # 模型漏掉 prompt 也能通过校验，然后在实现里炸）。
        self._required = {
            spec["function"]["name"]: spec["function"]["parameters"].get("required", [])
            for spec in self.tool_specs
        }

    def run(self, user_input: str | None = None) -> RunResult:
        """跑完一次任务：从一句用户输入，到一段最终回答。

        整个 agent 就只有这一个循环，没有别的魔法。画出流程图就是：

            ┌─ CALL_MODEL ─ 把 messages 整体发给模型
            │        ↓
            │   PARSE ─ 这次回复里有 tool_calls 吗？
            │        ├─ 没有 → 模型认为任务做完了 → 返回答案，结束
            │        └─ 有   → 把这条 assistant 消息记进历史
            │                  ↓
            │              DISPATCH ─ 逐个执行工具
            │                  ↓
            │              OBSERVE ─ 把每个结果作为 tool 消息追加进历史
            │                  ↓
            └──────────── 回到 CALL_MODEL（下一轮）

        为什么「执行完工具」不算结束：模型自己是不记状态的，每一轮都要把完整
        messages 重新发过去。所以工具跑完必须再问一次模型「现在你要做什么」，
        它才可能给出最终回答。这是理解整个 agent 的关键。

        参数：
            user_input  用户原话，原样作为一条 user 消息。恢复会话时可以传 None，
                        表示"接着上次的上下文继续，不追加新指令"。
        返回：
            RunResult，含最终文本、事件流、以及最后一刻的完整 messages
            （messages 留着是为了恢复和调试，测试里也用它验证回灌格式）。
        """
        # ── RESUME：把历史事件重放成 messages ──────────────────
        # 恢复不是"读一个存档"，而是"重演一遍发生了什么"。因此事件里存了
        # 工具的完整输出，重放出来的上下文必须和崩溃前逐字一致。
        # 空会话重放的产物就是 [system]，下面再追加用户输入，和全新运行完全同一条路径。
        messages = replay_messages(self.session.events, self.system_prompt)
        # "从磁盘接管了历史"和"会话里已经有事件"不是一回事。REPL 里每轮都会
        # 看到非空的事件列表，但它只是同一进程里的上一条消息，不是恢复。
        # 用 session.resumed（事件非空）判会每轮都发一条 resume 事件、
        # 并把校准序列重放一遍——预算系数被同一批样本反复平滑，会渐渐偏向历史值。
        restored = self._restored
        if restored:
            self._restored = False
            # 预算状态也"重放"，不是重置：淘汰决策依赖估算系数，而它是从历史
            # usage 学出来的。不重放的话，同一个会话在崩溃前后淘汰出不同结果，
            # 模型看到的上下文悄悄变了——M2 的"逐字重放"就只对了一半。
            self.budget.warm_up(self.session.events)
            self._emit(
                "resume",
                session=self.session.id,
                replayed=len(self.session.events),
                dangling=[call.get("name") for call in dangling_calls(self.session.events)],
            )

        # 悬挂检查每轮都要做，不能只在恢复时做：REPL 里 Ctrl+C 打断一轮，
        # 同样会留下"请求过但没有结果"的调用。不补这一条，下一轮发出去的
        # messages 里就有个 assistant 声称调过工具、却没有任何 tool 消息——
        # 真实模型会直接 400。
        dangling = dangling_calls(self.session.events)
        if dangling:
            # 有请求没结果的调用 = 崩溃点。不自动重跑：它可能已经生效了
            # （命令跑完了、文件写完了，只是结果没来得及落盘）。
            #
            # 只读调用不用问：读一个文件重跑一次没有任何后果，问了纯属噪音。
            # 有副作用的那批必须先得到一句"继续"，因为它可能已经改过磁盘了——
            # 用户有权在模型继续之前知道这件事，而不是从后面的报错里猜出来。
            # 这里按"命令内容"判，不按工具名判：`run_shell` 也会跑 `git status`。
            side_effects = [call for call in dangling if _has_side_effect(call)]
            if side_effects and not self.dangling_confirmer(side_effects):
                self._emit(
                    "resume_declined",
                    calls=[call.get("name") for call in side_effects],
                    ids=[call.get("id") for call in side_effects],
                )
                self.session.set_status("interrupted")
                text = (
                    f"已放弃恢复：上次有 {len(side_effects)} 个副作用操作（"
                    + "、".join(str(call.get("name")) for call in side_effects)
                    + "）结果未知，可能已经生效。"
                    "建议先用只读方式确认现状，再决定要不要继续。"
                )
                self._emit("done", reason="resume_declined", steps=0)
                return RunResult(
                    final_text=text,
                    events=self.session.events,
                    messages=messages,
                    reason="resume_declined",
                    plan_mode=self.plan_mode,
                )
            messages = self._settle_dangling(messages, dangling)

        if user_input:
            # 历史消息用 OpenAI 的对话格式组织，这样 provider 层不用再做格式翻译。
            # 第一条永远是 system：定角色和纪律，且每轮都随请求发出（所以写得很短）。
            messages.append({"role": "user", "content": user_input})
            self._emit("user_message", text=user_input)
        elif not restored:
            raise RuntimeError("空会话必须给一句用户输入")

        final_text = ""
        # 从这一刻起就是"正在跑"。除了状态，还把当前生效的权限模式记进 meta：
        # 下次 --resume 不给 --mode 时，就按这条恢复——用户上次明确选了只读，
        # 隔天恢复时突然变成"每次问"，是一种很难察觉的信任错位。
        # 写一次而不是两次（set_status + update_meta），因为每次都会原子重写整个文件。
        self.session.update_meta(status="running", mode=self.mode, plan_mode=self.plan_mode)
        # 被用户拒绝的次数：跑完仍然是 completed，但脚本需要知道「有动作没获批准」
        denials = 0
        # 每一轮 = 一次模型调用。上限是防跑飞的唯一保险：
        # 没有它，模型可以无限要工具，一路烧 token 直到上下文爆掉。
        for step in range(1, self.max_steps + 1):
            # ── COMPACT：发请求之前先确认装得下 ──────────────────
            # 为什么放在这里而不是循环末尾：最后一批工具结果同样要让模型看到，
            # 不先算一遍就会带着一个必然 400 的请求冲出去。
            # 淘汰只改 messages，事件日志一个字都不删——那是 M2 定的底线，
            # 恢复时要靠事件重放，删掉等于用可恢复性换一次请求的成功。
            messages, evicted, overflow = self.budget.fit(messages, self.tool_specs)
            if evicted:
                self._emit(
                    "context_compacted",
                    step=step,
                    evicted=evicted,
                    remaining=self.budget.last_request,
                    limit=self.budget.limit,
                )
            if overflow:
                # 可淘汰的工具输出都淘汰完了还是装不下：这个请求发出去只会 400。
                # 明确停下并说清"怎么办"，比让用户看一个网络错误有用得多。
                self._emit("done", reason="context_overflow", steps=step - 1)
                self.session.set_status("context_overflow")
                text = (
                    f"上下文已经装满：大约 {self.budget.last_request:,} token，"
                    f"可用上限 {self.budget.limit:,}（窗口 {self.budget.window:,}，"
                    f"为输出预留 {self.budget.reserve:,}）。\n"
                    "所有能淘汰的工具输出都已移除，仍然装不下。继续发这个请求只会拿到 400，所以停了。\n"
                    "建议：① 把任务拆小、开新会话（--resume 可以让新会话读旧会话的结论）；"
                    "② 大文件用 read_file 的 offset/limit 分段读；"
                    "③ 用 run_shell 配合 findstr/grep 先定位，别整篇读。"
                )
                return RunResult(
                    final_text=text,
                    events=self.session.events,
                    messages=messages,
                    reason="context_overflow",
                    denials=denials,
                    plan_mode=self.plan_mode,
                    context=self.budget.snapshot(estimated=True, prompt=self.budget.last_request),
                )

            # ── CALL_MODEL ──────────────────────────────────────
            # 注意传的是 messages 整体，不是「上一句」。模型能看到全部历史，
            # 包括之前每一次工具调用和它的结果。
            reply = self.provider.complete(messages, self.tool_specs)
            # 有真实 usage 就用它（标准答案），没有就报估算并标记，别让人
            # 把估算值当账单看。
            # 校准的分母必须是未校准的估算值：拿校准后的去比真实 usage，
            # 系数会自己套自己，收敛到哪儿全看运气（见 calibrate 的注释）。
            info = self.budget.record(reply.usage, self.budget.last_raw)
            self._emit(
                "model_reply",
                step=step,
                text=reply.text,
                tool_calls=[call.name for call in reply.tool_calls],
                usage=reply.usage,
                context=info,
            )

            # ── PARSE ───────────────────────────────────────────
            # 判断是否结束只看 tool_calls 是否为空，不看 text 是否为空：
            # 模型经常「说一句 + 同时调工具」，有文本不代表它做完了。
            if not reply.tool_calls:
                # 这是终局消息，也要记进历史，保证 messages 读起来是一段完整对话
                messages.append({"role": "assistant", "content": reply.text})
                final_text = reply.text
                self._emit("done", reason="completed", steps=step)
                self.session.set_status("completed")
                return RunResult(
                    final_text=final_text,
                    events=self.session.events,
                    messages=messages,
                    reason="completed",
                    denials=denials,
                    plan_mode=self.plan_mode,
                    context=info,
                )

            # 有工具调用：先把这条 assistant 消息原样记进历史，再执行工具。
            # 顺序不能反——模型下一轮要靠这里的 tool_calls 才能确认
            # 「我确实请求过这些调用」，缺了这段历史它会重复调用同一个工具。
            messages.append(self._assistant_message(reply))

            # ── VALIDATE：先把整批调用校验一遍 ──────────────────
            # FR-07 的两阶段派发。为什么校验不通过就整批不执行，而不是
            # 「跳过坏的、执行好的」：一批调用通常是模型的一次计划，偷偷执行
            # 一半会让它以为计划全成功了，接着基于错误的现状继续改文件。
            errors = [self._validate(call) for call in reply.tool_calls]
            for call in reply.tool_calls:
                self._emit("tool_call", step=step, id=call.id, name=call.name, arguments=call.arguments)

            if any(errors):
                # 整批拒绝，但每个调用都要有对应的结果，否则模型会认为
                # 某些 tool_call 的回复丢了，进而重复发起。
                results = [
                    ToolResult(ok=False, error=error or "本批还有其他调用不合法，整批均未执行")
                    for error in errors
                ]
            else:
                # ── APPROVE：按策略判定"放行 / 问人 / 拒绝" ────────
                block = self._gate(reply.tool_calls, step)
                if block is None:
                    # ── DISPATCH：只读并行、写入串行 ────────────
                    results = self._execute(reply.tool_calls, step)
                else:
                    # 拒绝同样按「整批」处理：模型的一批调用是一次计划，
                    # 只执行其中一半会让它以为计划成立，接着在错误现状上继续。
                    if block.counts:
                        denials += 1
                    results = [
                        ToolResult(
                            ok=False,
                            error=(
                                f"{block.message}，本次调用被取消"
                                if call is block.call
                                else f"同批的 {block.call.name} 未通过权限检查，整批均未执行"
                            ),
                        )
                        for call in reply.tool_calls
                    ]

            # ── OBSERVE ─────────────────────────────────────────
            for call, result in zip(reply.tool_calls, results):
                # 结果以 JSON 字符串回灌：模型能同时看到 ok / truncated / error，
                # 不会把「被截断的前 16KB」误当成全文。
                # tool_call_id 必须原样带上：一次回复里可能有多个调用，
                # 模型靠这个 id 把结果和请求配对，丢了它就会认为结果没回来。
                payload = json.dumps(result.to_payload(), ensure_ascii=False)
                self._emit(
                    "tool_result",
                    step=step,
                    id=call.id,
                    name=call.name,
                    ok=result.ok,
                    truncated=result.truncated,
                    error=result.error,
                    chars=len(result.output),
                    # content 是留给恢复用的：事件必须能重放出逐字一致的上下文，
                    # 只存"ok + 多少字符"的话，恢复出来的对话是残缺的。
                    content=payload,
                )
                messages.append({"role": "tool", "tool_call_id": call.id, "content": payload})

        # 走到这里说明步数用完了还没收敛。
        # 明确返回 max_steps，不假装完成——假装完成比报错更危险，
        # 因为它会让上层以为任务真的做完了。
        self._emit("done", reason="max_steps", steps=self.max_steps)
        self.session.set_status("max_steps")
        return RunResult(
            final_text=final_text,
            events=self.session.events,
            messages=messages,
            reason="max_steps",
            denials=denials,
            plan_mode=self.plan_mode,
            context=self.budget.snapshot(
                estimated=self.budget.last_estimated,
                prompt=self.budget.last_prompt,
            ),
        )

    def _settle_dangling(self, messages: list[dict], dangling: list[dict]) -> list[dict]:
        """给「请求过但没有结果」的调用补一条"结果未知"，让对话结构重新合法。

        为什么不重跑：旧调用可能已经生效（命令执行完了、文件写完了，只是结果
        没落盘）。自动重跑一次 rm 或 git commit，是恢复里最危险的一种"好心"。

        这里只管「让对话结构合法」，不管「要不要继续」——那是 run() 里
        dangling_confirmer 的事。两层分开：确认决定「继不继续」，这一步决定
        「继续时模型看到什么」。
        """
        for call in dangling:
            payload = json.dumps(
                {
                    "ok": False,
                    "output": "",
                    "error": (
                        f"上一次运行在这里中断，{call.get('name')} 的结果未知。"
                        "它可能已经生效，也可能没有。请先用只读方式确认现状，不要直接重跑。"
                    ),
                    "truncated": False,
                },
                ensure_ascii=False,
            )
            self._emit(
                "tool_result",
                step=call.get("step"),
                id=call.get("id"),
                name=call.get("name"),
                ok=False,
                truncated=False,
                error="上一次运行中断，结果未知",
                chars=0,
                content=payload,
                synthetic=True,
            )
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": payload})
        return messages

    def _validate(self, call: ToolCall) -> str:
        """校验一次调用：合法返回空字符串，不合法返回给模型看的原因。

        只判断「能不能执行」，不执行、不碰文件。所以它可以安全地在任何
        真实副作用发生之前跑完整批——这正是两阶段派发的意义。
        """
        if call.name not in self.tools:
            return f"未知工具：{call.name}"
        if not isinstance(call.arguments, dict):
            # 模型偶尔会把 arguments 写成字符串（真 provider 解析失败时也会落到 {}）
            return f"参数必须是 JSON 对象：{call.name}"
        missing = [key for key in self._required.get(call.name, []) if key not in call.arguments]
        if missing:
            return f"缺少必填参数：{'、'.join(missing)}"
        return ""

    def set_plan_mode(self, enabled: bool) -> None:
        """切换计划模式，并发一条事件。

        只该在"计划被批准"那一刻调用。事件单独发一条而不是混进 approval：
        以后翻日志时要能一眼看出"从第几条开始它真的能写文件了"。

        meta 也要跟手更新：这个函数是唯一会中途改模式的入口，如果只改内存，
        进程在"批准后、下一条事件前"被杀，恢复出来又会退回到计划模式。
        """
        self.plan_mode = enabled
        self._emit("plan_mode", enabled=enabled)
        self.session.update_meta(plan_mode=enabled)

    def _gate(self, calls: list[ToolCall], step: int) -> Block | None:
        """逐条判定，返回第一只被拦下的调用；全部通过返回 None。

        三个顺序上的选择：
        - 先判完再执行，而不是判一个执行一个：不然判到第二个才被拦时，
          第一个已经落盘了，用户以为「整体取消了」其实没有。
        - 只对"策略说要问"的调用发问（read-only 模式下一次都不问、直接拒），
          每次写文件都拦会让审批变成噪音，用户很快就开始无脑按 y。
        - 放行也记事件（只读工具除外）：read-only 之外的自动放行同样需要留痕，
          否则"这个文件是谁在没人同意的情况下改的"永远查不出来。
        """
        for call in calls:
            decision = decide(call, root=self.workspace, mode=self.mode, plan_mode=self.plan_mode)

            if decision.action == ALLOW:
                if call.name not in READ_TOOLS:
                    # 自动放行也要落一条：审计看的是"发生了什么"，
                    # 而"没人问就改了"恰恰是最需要解释的那类。
                    self._emit(
                        "approval",
                        step=step,
                        id=call.id,
                        name=call.name,
                        decision=ALLOW,
                        mode=self.mode,
                        plan_mode=self.plan_mode,
                        reason=decision.reason,
                        risk=decision.risk,
                        arguments=call.arguments,
                    )
                continue

            if decision.action == DENY:
                # 策略拒绝没有"用户点头"这条出路，所以不经过 approver。
                # 记事件是因为这是审计里最有价值的一行：谁试图做什么、被哪条规则挡住。
                self._emit(
                    "approval",
                    step=step,
                    id=call.id,
                    name=call.name,
                    decision=DENY,
                    mode=self.mode,
                    plan_mode=self.plan_mode,
                    reason=decision.reason,
                    risk=decision.risk,
                    arguments=call.arguments,
                )
                return Block(call, f"策略拒绝（{decision.reason}）", counts=not decision.expected)

            # ── ASK：问人，或者沿用本会话内已经给过的授权 ──────────
            # 先看有没有可沿用的授权：用户说过"这类别再问了"，就不该再问一遍。
            # 这也是"一次审批"和"会话审批"唯一分开的地方。
            key = grant_key(call)
            if key is not None and key in self.grants:
                self._emit(
                    "approval",
                    step=step,
                    id=call.id,
                    name=call.name,
                    decision=ALLOW,
                    mode=self.mode,
                    plan_mode=self.plan_mode,
                    reason=f"沿用本会话的授权：{self.grants[key]}",
                    risk=decision.risk,
                    # scope 让审计能分清"这是人这一次点的头"还是"之前某次点头的余波"。
                    # 事后追查"谁批准了这个写入"时，这两种情况的结论完全不同。
                    scope=APPROVE_SESSION,
                    arguments=call.arguments,
                )
                continue

            answer = _normalize(self.approver(call))
            scope = APPROVE_ONCE
            if answer == APPROVE_SESSION:
                # 危险命令不记忆：用户按了 a 也不该让"下一次 rm -rf"免检。
                # key 为 None 就降级成一次性，事件里说明为什么，别让他以为记住了。
                if key is None:
                    scope = APPROVE_ONCE
                    note = "（这类操作不接受会话级授权，本次仍按单次批准处理）"
                else:
                    self.grants[key] = decision.reason
                    scope = APPROVE_SESSION
                    note = f"（本会话内 {key} 同类操作不再询问）"
            else:
                note = ""

            self._emit(
                "approval",
                step=step,
                id=call.id,
                name=call.name,
                decision=ALLOW if answer != APPROVE_DENY else DENY,
                mode=self.mode,
                plan_mode=self.plan_mode,
                reason=decision.reason + note,
                risk=decision.risk,
                scope=scope,
                arguments=call.arguments,
            )
            if answer == APPROVE_DENY:
                return Block(call, f"未获批准：{call.name}")
        return None

    def _execute(self, calls: list[ToolCall], step: int) -> list[ToolResult]:
        """执行一批已校验通过的调用：只读并行、写入串行，结果按原顺序返回。

        为什么只读可以并行：它们没有副作用，谁先谁后不影响结果，
        而一次回复里读多个文件是很常见的。
        为什么其余必须串行：两次写同一文件时，并行会让最终内容取决于谁先落盘；
        两条命令同时跑则会互相抢端口、抢锁、抢 cwd 里的临时文件。

        hook 的执行记录先攒在本地，回到这里（主线程）再统一发事件：
        `Session.write` 用 `len(events)+1` 分配 seq，两个线程同时写就会撞号，
        日志里会出现重复的 seq 甚至半行 JSON——恢复时直接解析失败。
        """
        results: list[ToolResult | None] = [None] * len(calls)
        hook_records: dict[int, list[dict]] = {}

        reads = [(index, call) for index, call in enumerate(calls) if not _is_serial(call.name)]
        if reads:
            # 线程数不用调：一次回复里的只读调用通常只有几个。
            # 4 个够用，再多只是在磁盘上互相抢。
            with ThreadPoolExecutor(max_workers=min(4, len(reads))) as pool:
                futures = [(pool.submit(self._dispatch, call), index) for index, call in reads]
                for future, index in futures:
                    # future.result() 不会抛：_dispatch 内部已经把异常收成 ToolResult
                    results[index], hook_records[index] = future.result()

        for index, call in enumerate(calls):
            if _is_serial(call.name):
                results[index], hook_records[index] = self._dispatch(call)

        # 每条 hook 都留一条事件：hook 是"在 agent 看不见的地方动了东西"，
        # 不记录的话，出了问题只能靠猜（FR-18 要求"日志有记录"）。
        for index in sorted(hook_records):
            for record in hook_records[index]:
                self._emit("hook", step=step, tool=calls[index].name, **record)

        # 理论上不会有 None（每个位置要么在 reads 要么在 writes），
        # 但类型检查和「未来加了第三种工具」时这行能立刻暴露漏派发。
        return [result or ToolResult(ok=False, error="调用未被处理") for result in results]

    def _run_subagent(self, prompt: str, root: Path) -> ToolResult:
        """`task` 工具的实现：把这次调用转给只读子代理。

        为什么 `_emit` 放在这里而不是子代理内部：子代理跑在自己的内存会话里
        （那是"不占主上下文"的实现方式），它看不到主会话。由主循环在**串行**阶段
        统一发一条 `subagent` 事件，审计才能看出"这一步花了一次完整子对话"。

        这条事件只记规模，不记内容：子代理的结论已经在紧跟着的 `tool_result` 里，
        再存一份就是两份事实。
        """
        result = self.subagent.run(prompt, root)
        self._emit(
            "subagent",
            prompt=prompt[:200],
            ok=result.ok,
            error=result.error,
            chars=len(result.output),
            truncated=result.truncated,
            max_steps=self.subagent.max_steps,
        )
        return result

    def _dispatch(self, call: ToolCall) -> tuple[ToolResult, list[dict]]:
        """真正执行一次调用。任何异常都变成失败结果，不让进程崩。

        返回 (结果, hook 记录)。hook 记录用返回值带出去而不是就地发事件，
        因为只读调用跑在线程池里（见 `_execute`）。
        """
        arguments = dict(call.arguments) if isinstance(call.arguments, dict) else {}
        records = run_hooks(
            self.hooks, PRE, root=self.workspace, tool=call.name, arguments=arguments
        )
        implementation = self.tools[call.name]
        try:
            # root 从这里注入，而不是让模型在参数里给：模型若能指定 root，
            # 路径边界就形同虚设。它要是真塞一个 root 进来，会撞成 TypeError，
            # 变成一个失败结果——正好。
            result = implementation(**call.arguments, root=self.workspace)
        except TypeError as exc:
            # 参数名/个数不对，是模型的锅，它看到错误后能在下一轮改
            result = ToolResult(ok=False, error=f"参数不匹配：{exc}")
        except Exception as exc:  # noqa: BLE001
            # 工具内部崩了也只是「这次调用失败」：模型看到原因能换策略，
            # 进程崩了就什么都没有了（FR-04）。
            # 宽泛捕获在这里是刻意的，不是偷懒。
            result = ToolResult(ok=False, error=f"工具执行异常：{type(exc).__name__}: {exc}")

        # POST 在失败时也跑：失败的调用恰恰是"记审计/发通知"最需要的时刻。
        records += run_hooks(
            self.hooks,
            POST,
            root=self.workspace,
            tool=call.name,
            arguments=arguments,
            result={"ok": result.ok, "error": result.error, "output": result.output},
        )
        return result, records

    @staticmethod
    def _assistant_message(reply: ModelReply) -> dict:
        """把 ModelReply 还原成协议要求的 assistant 消息格式。"""
        message = {"role": "assistant", "content": reply.text or ""}
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    # arguments 必须是 JSON 字符串而不是对象，这是协议规定
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in reply.tool_calls
        ]
        return message

    def _emit(self, event_type: str, **fields) -> dict:
        """追加一条事件：内存一份（打印用），磁盘一份（恢复用）。

        事件的形状是「seq + type + 字段」，seq 由 Session 统一分配。
        M2 之后这里不再只是给 CLI 打日志：写进 events.jsonl 的每一行，
        都是恢复时重放上下文的原料，所以字段只许加、不许删。

        回调在最外面包一层 OSError：`--jsonl | head -3` 时下游会提前关管道，
        而"读进度的人看够了"不该让一次已经跑到一半的任务崩在写输出上。
        出错后把回调摘掉，避免每条事件都再撞一次同样的错。
        """
        event = self.session.write(event_type, **fields)
        if self.on_event is not None:
            try:
                self.on_event(event)
            except OSError:
                self.on_event = None
        return event
