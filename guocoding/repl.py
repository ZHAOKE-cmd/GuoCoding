"""常驻交互模式（REPL）：一次进程，连续对话，随时切权限。

为什么值得单独一个模块，而不是在 `__main__` 里加个 `while True`：

- 交互模式和一次性模式的分支不一样。一次性模式每一轮都要重新走"读 .env → 建会话 →
  重放上下文"，而交互模式要维护的是"同一份 loop 和 session"。这两种控制流塞进
  同一个函数，`main()` 会变成一棵谁都不敢改的树。
- 它还要处理两件一次性模式没有的事：**一轮被 Ctrl+C 打断后继续**，
  和**用一条命令改权限模式**（`/mode`）。这两件的状态更新都有讲究（见下面各处注释），
  值得有自己的位置。

底座其实已经有了：`TurnLoop.run()` 每轮都从 `session.events` 重放 messages，
所以"连续对话"不需要新的上下文机制——同一个 loop 重复 run 就是连续的。
这也是为什么这个模块只有两百行：真正的工作在 M2 的重放和 M1 的策略里。

一条边界：**REPL 只服务人**。`--json` / `--jsonl` 是给脚本的，和交互模式互斥
（CLI 会在入口处直接报错）。机器模式要的是"一次进程一个结论"，常驻进程恰好相反。
"""

from __future__ import annotations

import sys
from typing import Callable

from .loop import RunResult, TurnLoop
from .output import Emitter, short_tokens
from .policy import MODES
from .store import Session

# 帮助文本。命令刻意只有五个：交互模式里每多一条命令，用户就要多记一条，
# 而真正高频的只有"切模式"和"退出"。
HELP = """可用命令：
  /mode <档位>     切权限模式：read-only / ask / auto-edit / full-auto
  /plan [on|off]   开关计划模式（开启后只能读，先交计划）
  /status          当前模式、会话、事件数、上下文用量
  /help            这张表
  /exit  /quit     退出（Ctrl+D 也一样）

不带 / 的行就是给 agent 的话。Ctrl+C 只打断当前这一轮，不会退出。"""


class Repl:
    """交互循环。所有终端读写都从构造参数进，测试才能喂一串输入跑完它。"""

    def __init__(
        self,
        loop: TurnLoop,
        session: Session,
        emitter: Emitter,
        *,
        first: str | None = None,
        ask: Callable[[str], str] | None = None,
        say: Callable[[str], None] | None = None,
    ):
        self.loop = loop
        self.session = session
        self.emitter = emitter
        # `--repl "第一句"` 可以直接把这句话当成第一条指令，省一次输入
        self.first = first
        # 注入点：测试喂固定答案，真实运行时就是 input/print。
        # 不直接调 input 还有个好处——所有交互都从这两个出口走，
        # 以后想换成 readline（历史、补全）只要换一个函数。
        self._ask = ask or input
        self._say = say or print
        self._exited = False
        # 本轮是否在计划模式下给出了计划。用它决定"要不要问批准"。
        self._plan_pending = ""

    # ── 主循环 ────────────────────────────────────────────────
    def run(self) -> int:
        """跑到用户退出。返回进程退出码。"""
        self._banner()
        pending = self.first
        while not self._exited:
            if pending is None:
                try:
                    line = self._ask(self._prompt())
                except (EOFError, KeyboardInterrupt):
                    # Ctrl+D / Ctrl+C 停在提示符上：都是"不想再输入了"。
                    # 这里必须自己接住——让它冒到 main 会被翻译成退出码 3，
                    # 而"正常关掉 REPL"不该是一个错误码。
                    self._say("")
                    break
                line = line.strip()
                if not line:
                    continue
                if line.startswith("/"):
                    self._command(line)
                    continue
                pending = line
            text, pending = pending, None
            self._turn(text)
        return 0

    # ── 一轮对话 ──────────────────────────────────────────────
    def _turn(self, text: str) -> None:
        """把一句话交给 agent，处理它的四种结局：正常、被中断、失败、出计划。"""
        result = self._run_once(text)
        if result is None:
            return

        # 计划模式下"交出一份计划"和"任务做完了"长得一模一样（都是 completed），
        # 区别只在 plan_mode 还是 true。所以出口放在这里：先给计划，问一句批准。
        if self.loop.plan_mode and result.reason == "completed" and result.final_text:
            self._offer_plan(result.final_text)

    def _run_once(self, text: str) -> RunResult | None:
        """跑一轮，把结局翻译成"打点什么"或"再来一轮"。失败不许退出 REPL。

        为什么不复用 `__main__.drive()`：那个函数会 `session.close()`，
        而 REPL 的会话必须一直开着——关掉之后下一轮的事件就写不进去了。
        一次性模式和常驻模式在"失败之后要做什么"上本来就不同：
        前者结束进程，后者回到提示符。
        """
        baseline = len(self.session.events)
        try:
            result = self.loop.run(text)
        except KeyboardInterrupt:
            # 打断发生在任意位置，包括"工具已经跑完、结果还没落盘"的中间态。
            # 所以下一轮开始时，loop 会在这份事件里找到悬挂调用并问一句
            # "上次那个结果未知，还继续吗"——这不是 bug，是 M2 的正确行为。
            self.session.set_status("interrupted")
            self._say("\n（已中断这一轮。上下文保留，接着说就行）")
            return None
        except RuntimeError as exc:
            # provider 失败（网络、鉴权）不该让整个 REPL 退出：用户改完 key
            # 还能接着说。状态记 failed，下一轮开头会重新写成 running。
            self.session.set_status("failed")
            self._say(f"\n运行失败：{exc}")
            return None

        self.emitter.events(result.events[baseline:])
        self.emitter.answer(result.final_text)
        self._turn_summary(result)
        return result

    def _turn_summary(self, result: RunResult) -> None:
        """每轮末尾一行小字。不打印的话，"这轮花了我多少"在交互模式里完全不可见。"""
        context = result.context or {}
        if not context.get("spent_prompt"):
            return
        self.emitter.info(
            f"（本轮 {context.get('spent_prompt', 0):,} token 输入"
            f" · 上下文 {short_tokens(self.loop.budget.last_prompt)}"
            f"/{short_tokens(self.loop.budget.limit)}）"
        )

    # ── 计划模式出口 ──────────────────────────────────────────
    def _offer_plan(self, plan: str) -> None:
        """展示计划全文，问一句批准；批了就**在同一会话里**接着跑。

        为什么不把计划只打一行摘要：用户要批的东西必须完整可见，
        批一段自己没读过的计划和盲签没有区别。
        """
        self._say("\n" + "=" * 60)
        self._say("计划模式：模型给出的是计划，还没有动任何文件。")
        self._say("-" * 60)
        self._say(plan)
        self._say("=" * 60)

        if not self._confirm("批准这个计划并开始执行吗？[y/N] "):
            self._say("（未批准。计划模式仍然开着，可以继续让它改计划）")
            return

        # 批准只代表"可以按这个方向动手"，不代表往后都不用问：
        # 关掉计划模式后仍然按当前 --mode 跑，写文件照旧过审批门。
        self.loop.set_plan_mode(False)
        self._say("（已关闭计划模式，开始执行）")
        self._run_once("计划已批准。请按上面的计划开始执行。")

    def _confirm(self, question: str) -> bool:
        """问一句 y/N。非交互（管道）时一律按"不批准"，和 CLI 的约定一致。"""
        try:
            answer = self._ask(question)
        except (EOFError, KeyboardInterrupt):
            # input() 的提示走 stdout，被中断时补一个换行，否则提示符会和下一行粘住
            self._say("")
            return False
        return str(answer).strip().lower() in {"y", "yes", "是", "好"}

    # ── 元命令 ────────────────────────────────────────────────
    def _command(self, line: str) -> None:
        """处理一条 / 开头的行。认不出就提示，不退出——打错一个命令不该丢掉整段对话。"""
        parts = line.split()
        name = parts[0].lower()
        argument = parts[1] if len(parts) > 1 else ""

        if name in {"/exit", "/quit", "/q"}:
            self._exited = True
            return
        if name in {"/help", "/h", "/?"}:
            self._say(HELP)
            return
        if name == "/mode":
            self._set_mode(argument)
            return
        if name == "/plan":
            self._set_plan(argument)
            return
        if name == "/status":
            self._status()
            return
        self._say(f"认不出 {name}。/help 可以看全部命令。")

    def _set_mode(self, name: str) -> None:
        """切权限模式。

        meta 必须立刻更新，而不是等下一轮 `run()` 开头那次统一写：
        用户切完模式、下一个瞬间进程被杀（Ctrl+C 停在提示符上很常见），
        恢复出来会退回旧模式——"我记得我设了只读"就这么变成一场误解。
        """
        if not name:
            self._say(f"当前权限模式：{self.loop.mode}（可用：{'、'.join(MODES)}）")
            return
        if name not in MODES:
            self._say(f"未知模式：{name}（可用：{'、'.join(MODES)}）")
            return
        self.loop.mode = name
        self.session.update_meta(mode=name)
        self._say(f"权限模式已切到 {name}")

    def _set_plan(self, argument: str) -> None:
        """开关计划模式。不带参数就是"切换"。

        `set_plan_mode()` 会发一条 `plan_mode` 事件——它原本只在"批准后关闭"时调用，
        但用户手动开关同样该留痕：翻日志时要能看出"从第几条开始它不能写文件了"。
        """
        lowered = argument.strip().lower()
        if lowered in {"on", "1", "true", "开"}:
            enabled = True
        elif lowered in {"off", "0", "false", "关"}:
            enabled = False
        elif lowered:
            self._say(f"/plan 只认 on 或 off（收到 {argument!r}）")
            return
        else:
            enabled = not self.loop.plan_mode

        self.loop.set_plan_mode(enabled)
        self._say("计划模式：开启（只能读，先交计划）" if enabled else "计划模式：关闭")

    def _status(self) -> None:
        budget = self.loop.budget
        plan = "开" if self.loop.plan_mode else "关"
        self._say(
            f"会话：{self.session.id}（{self.session.meta.get('status', '?')}，"
            f"{len(self.session.events)} 条事件）\n"
            f"权限模式：{self.loop.mode}｜计划模式：{plan}｜步数上限：{self.loop.max_steps}\n"
            f"上下文：{short_tokens(budget.last_prompt)}/{short_tokens(budget.limit)}"
            f"（窗口 {short_tokens(budget.window)}，淘汰 {budget.evictions} 次）\n"
            f"累计用量：输入 {budget.spent_prompt:,} + 输出 {budget.spent_completion:,} token"
        )

    # ── 提示符 ────────────────────────────────────────────────
    def _prompt(self) -> str:
        """提示符里带上当前模式。

        这不是装饰：在交互模式里，用户最容易犯的错就是"以为现在是 ask，其实是
        auto-edit"，然后一路回车看着它改文件。把模式放在光标左边，是成本最低的提醒。
        """
        suffix = "+plan" if self.loop.plan_mode else ""
        return f"guocoding[{self.loop.mode}{suffix}]> "

    def _banner(self) -> None:
        plan = "｜计划模式 开" if self.loop.plan_mode else ""
        self._say(
            f"GuoCoding 交互模式｜会话 {self.session.id}\n"
            f"权限模式 {self.loop.mode}{plan}｜Ctrl+D 或 /exit 退出｜/help 看命令"
        )


def run_repl(
    loop: TurnLoop,
    session: Session,
    emitter: Emitter,
    *,
    first: str | None = None,
) -> int:
    """`__main__` 的入口。刻意只收三个东西：循环、会话、输出。

    为什么不在这里读参数：参数解析属于 CLI，REPL 不该知道 `--mode` 长什么样——
    它只认"我已经被配置好的这个 loop"。
    """
    repl = Repl(loop, session, emitter, first=first)

    # 恢复会话的说明交给主循环的 `resume` 事件去说（它会带"重放了几条"和
    # "有哪些悬挂调用"）。这里再报一遍，用户会看到两行几乎一样的话。

    # 真实运行时把 stdin 关掉会让 REPL 直接退出；如果它不是 tty（被管道接上），
    # 说一句，免得用户以为程序卡住了。
    if not sys.stdin.isatty():
        emitter.warn("注意：stdin 不是终端，输入会按行读；EOF 即退出。")
    return repl.run()
