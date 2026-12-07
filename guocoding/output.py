"""所有对外的输出：一份给人看，一份给机器看。

为什么要单独一个模块，而不是在每个 print 旁边加个 `if json_mode`：

JSON 模式（headless）的硬要求是 stdout 上**只有一个** JSON 对象。人类模式要打
十几行过程，两种诉求争的是同一个流。就地判断的话，总有一处会漏——而漏一处的
后果是调用方的 `json.load` 直接失败，并且只在某个分支上才复现（比如"恢复会话
被拒"这条路径）。集中到一个出口，只在这里判断模式，漏不掉。

三条约定：

1. **stdout 只放"结果"**：人类模式是最终回答，JSON 模式是那一个对象，
   JSONL 模式是逐行的事件流（最后一行 `type=result` 才是结论）。
2. **过程叙述（agent 做了哪几步）只在人类模式打**：脚本不读它，而它会污染 stdout。
   JSONL 模式下这些叙述改走 stderr——人盯着终端时还想看到"权限模式：ask"，
   但 stdout 必须保持纯粹的 JSON 行。
3. **提示与警示一律走 stderr**：审批问句、配置告警属于交互，不属于结果。
   JSON 模式下 stderr 不打进管道，脚本可以放心 `json.load(sys.stdin)`。

三种模式的分工（为什么要有 JSONL）：`--json` 要等全部结束才吐一个对象，
几十秒的长任务在 CI 里就是黑屏；`--jsonl` 边跑边吐，调用方可以先渲染进度、
再读最后一行的结论。两者的结构关系是「最后一行的 result ≈ --json 的那一个对象」。
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # 只为类型标注；运行时不导入，免得 output 拖上 loop→tools 那一串依赖。
    from .loop import RunResult


def short_tokens(value: int) -> str:
    """把 token 数压成人能一眼读的写法：12345 → 12.3k。"""
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return str(value)


def print_events(events: list[dict]) -> None:
    """把事件流打成一行一条，便于观察 loop 到底做了什么。"""
    for event in events:
        kind = event["type"]
        if kind == "user_message":
            print(f"[{event['seq']}] 你：{event['text']}")
        elif kind == "model_reply":
            calls = "、".join(event["tool_calls"]) or "无"
            # 模型文本可能很长，这里只给前 60 字，完整内容在最后的回答里
            summary = (event["text"] or "").replace("\n", " ")[:60]
            # 上下文读数跟在后面：这是唯一能让人"看见"烧了多少的地方。
            # 没有 context 字段的是旧会话重放出来的事件，留空即可。
            ctx = event.get("context") or {}
            percent = ctx.get("percent")
            usage = (
                f"｜上下文 {short_tokens(ctx.get('prompt_tokens', 0))}"
                f"/{short_tokens(ctx.get('limit', 0))}（{percent}%"
                f"{'，估算' if ctx.get('estimated') else ''}）"
                if percent is not None
                else ""
            )
            print(
                f"[{event['seq']}] 模型（第 {event['step']} 步）：{summary or '（无文本）'}"
                f"｜工具：{calls}{usage}"
            )
        elif kind == "tool_call":
            arguments = json.dumps(event["arguments"], ensure_ascii=False)
            print(f"[{event['seq']}] 调用 {event['name']}{arguments}")
        elif kind == "tool_result":
            if event["ok"]:
                note = "（已截断）" if event["truncated"] else ""
                print(f"[{event['seq']}] 结果 ok{note}，{event['chars']} 字符")
            else:
                print(f"[{event['seq']}] 结果失败：{event['error']}")
        elif kind == "context_compacted":
            # 把"丢了哪几次读"打出来：淘汰是无声的丢内容，不显示的话
            # 用户只会觉得"模型怎么突然忘了前面读过什么"。
            evicted = event["evicted"]
            freed = sum(item["tokens"] for item in evicted)
            names = "、".join(item["tool"] for item in evicted[:3])
            more = f" 等 {len(evicted)} 条" if len(evicted) > 3 else ""
            print(
                f"[{event['seq']}] 上下文淘汰：{names}{more}"
                f"（腾出约 {short_tokens(freed)} tokens）"
                f"→ 剩 {short_tokens(event['remaining'])}/{short_tokens(event['limit'])}"
            )
        elif kind == "approval":
            verdict = "允许" if event["decision"] == "allow" else "拒绝"
            # 理由和模式一起打：只看"拒绝"两个字，用户不知道是自己按了 N，
            # 还是策略本身就不允许——前者可以重试，后者重试一百次也一样。
            mode = event.get("mode", "")
            reason = event.get("reason", "")
            suffix = f"｜{reason}" if reason else ""
            print(f"[{event['seq']}] 审批：{event['name']} → {verdict}（{mode}）{suffix}")
        elif kind == "plan_mode":
            print(f"[{event['seq']}] 计划模式：{'开启（只读）' if event['enabled'] else '关闭（可以动手了）'}")
        elif kind == "resume":
            names = "、".join(event["dangling"]) or "无"
            print(f"[{event['seq']}] 恢复会话 {event['session']}：重放 {event['replayed']} 条事件，悬挂调用：{names}")
        elif kind == "resume_declined":
            print(f"[{event['seq']}] 放弃恢复：{'、'.join(event['calls'])} 的结果未知，你选择不继续")
        elif kind == "hook":
            # hook 是"在 agent 看不见的地方动了东西"，成功也要打一行：
            # 只在失败时说话的话，用户永远不知道它到底跑没跑。
            phase = "前" if event["phase"] == "pre_tool_use" else "后"
            if event["ok"]:
                print(f"[{event['seq']}] hook（工具{phase}，{event['tool']}）：{event['command']} → ok")
            else:
                reason = event.get("error") or f"退出码 {event['exit_code']}"
                # 失败时补一行 hook 自己说的话：lint 报错的第一行往往就是原因，
                # 不显示它的话用户还得去翻事件日志才知道为什么挂。
                first = next(
                    (line.strip() for line in (event.get("output") or "").splitlines() if line.strip()),
                    "",
                )
                if first:
                    reason += f"｜{first[:80]}"
                print(f"[{event['seq']}] hook（工具{phase}，{event['tool']}）：{event['command']} → 失败（{reason}）")
        elif kind == "done":
            print(f"[{event['seq']}] 结束：{event['reason']}（{event['steps']} 步）")


def result_payload(
    result: "RunResult",
    *,
    session_id: str,
    mode: str,
    provider: str,
    exit_code: int,
    plan: dict | None = None,
) -> dict:
    """把一次运行压成脚本需要的那份摘要。

    为什么不把 events 一起塞进来：一条 tool_result 可能是 16KB 原文，一个会话
    几十条，加起来几十 MB。塞进 stdout 会让调用方的 `json.load` 吃掉整个内存，
    也让"边跑边读"变成不可能。所以 JSON 是**结论 + 指针**：要细节就按
    session_id 去读 `.agent/sessions/<id>/events.jsonl`，那里是唯一事实来源
    （M2 定的规矩，不允许为了输出方便再存第二份）。

    ok 取 `exit_code == 0` 而不是 `reason == "completed"`：任务跑完了但有动作
    被拒（退出码 4），对脚本来说仍然是"这次没成"。reason 保留原始语义，
    两个字段各管一件事。
    """
    events = result.events
    context = result.context or {}

    payload = {
        "ok": exit_code == 0,
        "reason": result.reason,
        "exit_code": exit_code,
        "final_text": result.final_text,
        "session_id": session_id,
        "provider": provider,
        "mode": mode,
        "plan_mode": result.plan_mode,
        "denials": result.denials,
        # 两个计数分开：一次 run 里工具调用数 ≠ 模型调用轮次，脚本做配额或
        # 成本估算时通常要的是后者的对数关系，混成一个数会算错。
        "tool_calls": sum(1 for event in events if event["type"] == "tool_call"),
        "model_calls": sum(1 for event in events if event["type"] == "model_reply"),
        "usage": {
            "prompt_tokens": context.get("spent_prompt", 0),
            "completion_tokens": context.get("spent_completion", 0),
            # 假模型没有真实 usage，累计数就是估的。不标出来的话，有人会拿它
            # 去对账，然后发现和账单对不上。取 spent_estimated 而不是 estimated：
            # 后者只描述最后一轮，而这两个数是各轮相加的。
            "estimated": bool(context.get("spent_estimated", True)),
        },
        "context": {
            "window": context.get("window", 0),
            "limit": context.get("limit", 0),
            "evictions": context.get("evictions", 0),
            "evicted_tokens": context.get("evicted_tokens", 0),
        },
    }
    if plan is not None:
        payload["plan"] = plan
    return payload


class Emitter:
    """所有输出的唯一出口。

    `info` / `events` / `answer` 在机器模式下分别静默或改道，`warn` 永远走 stderr。
    这样 main 里不需要任何 `if args.json`，分支只存在这一个文件里。

    两种机器模式共用一套字段，只在**时序**上不同：
    - json ：全部攒到最后，输出一个对象；
    - jsonl：事件来一条吐一条，最后补一行 `type=result`。
    """

    def __init__(self, json_mode: bool = False, jsonl: bool = False) -> None:
        self.json_mode = json_mode
        self.jsonl = jsonl
        # 已经输出过结果了吗。机器模式必须恰好输出一次——多一次是噪音，
        # 少一次是脚本拿到空 stdin（它只会报"Expecting value"，看不出为什么）。
        self._finished = False
        # 事件是否已经实时吐过。实时吐过就不能在收尾时再整批打一遍，
        # 否则每一行都会出现两次，调用方还得自己去重。
        self._streamed = False

    @property
    def machine(self) -> bool:
        """机器模式：stdout 只许出现 JSON（对象或行）。"""
        return self.json_mode or self.jsonl

    # ── 过程：人类模式 stdout，JSONL 模式 stderr，JSON 模式丢弃 ─────
    def info(self, text: str = "") -> None:
        """启动信息：恢复哪条会话、什么模式、多大窗口。"""
        if self.jsonl:
            # 流式模式下 stdout 是给机器的，人要看的那几行挪到 stderr。
            # 不直接丢掉，是因为 CI 日志里 stderr 也会被收集——
            # "它到底跑在哪个模式"恰恰是出事时最想确认的一句话。
            print(text, file=sys.stderr)
        elif not self.json_mode:
            print(text)

    def event(self, event: dict) -> None:
        """实时输出一条事件。只有 JSONL 模式真的输出。

        它被当作回调交给主循环（`on_event`），所以每产生一条事件就打印一行。
        非 JSONL 模式什么都不做：人类模式怕和审批提示交错、JSON 模式要保持
        单对象，两者都只能在收尾时统一打。
        """
        if not self.jsonl:
            return
        self._streamed = True
        # flush：管道下游（`| while read`）需要立刻看到，攒在缓冲区里就等于没流式。
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def events(self, events: list[dict]) -> None:
        if self.jsonl:
            # 已经在产生时就吐过了，这里再打一遍等于每行重复两次。
            # 但如果调用方没接 on_event（库用法），就退化成"批量补吐"。
            if not self._streamed:
                for event in events:
                    self.event(event)
            return
        if not self.json_mode:
            print_events(events)

    def answer(self, text: str) -> None:
        """最终回答。空文本在人类模式给一句提示，机器模式不单独输出。"""
        if not self.machine:
            print("\n" + (text or "（模型没有给出最终回答）"))

    # ── 警示：两种模式都打，但一定走 stderr ─────────────────
    def warn(self, text: str) -> None:
        print(text, file=sys.stderr)

    # ── 结果：人类模式已由上面几个方法打完，机器模式在这里收口 ──
    def finish(self, payload: dict) -> None:
        """输出结论。调用方负责保证在每条 return 路径上都被调到。"""
        if not self.machine or self._finished:
            return
        self._finished = True
        record = {"type": "result"}
        record.update(payload)
        # 单行、不缩进：调用方要的是稳定可解析，缩进只对人有用。
        # ensure_ascii=False 让中文直出，出错时人工看一眼也好读。
        print(json.dumps(record, ensure_ascii=False), flush=True)
