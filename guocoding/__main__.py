"""命令行入口。

用法：
    python -m guocoding "读一下 a.txt 并告诉我内容"
    python -m guocoding --fake fixtures/basic.json "读一下 a.txt"   # 离线演示，不花钱
    python -m guocoding --resume last                                # 接着上次的会话继续
    python -m guocoding --sessions                                   # 看本工作区有哪些会话
    python -m guocoding --mode read-only "这个项目是干什么的"           # 只读，不许动文件
    python -m guocoding --plan "给 b.txt 加一个标题"                    # 先出计划，批了再动手
    python -m guocoding --json "给 b.txt 加个标题"                      # 给脚本调：stdout 只有一个 JSON
    python -m guocoding --jsonl "给 b.txt 加个标题"                     # 同上，但事件逐行实时输出
    python -m guocoding --repl                                       # 交互模式：连续对话、/mode 切权限
    python -m guocoding --subagent "在代码库里找出所有读 config 的地方"  # 允许把调研外包给只读子代理
    # 外部工具：在 .agent/mcp.json 里声明服务器，工具以 mcp__<服务器>__<工具> 出现

输出分两路：stdout 只放结果（人类模式是最终回答，机器模式是 JSON 行或对象），
过程叙述与告警走各自的通道。具体规则见 output.py 的模块注释。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, env
from .context import ContextBudget, WINDOW_ENV, parse_window
from .hooks import load_hooks
from .mcp import McpRegistry, load_mcp
from .loop import RunResult, TurnLoop
from .output import Emitter, result_payload, short_tokens
from .policy import DEFAULT_MODE, MODES, grant_key
from .repl import run_repl
from .providers import DEFAULT_BASE_URL, DEFAULT_MODEL, DeepSeekProvider, FakeProvider, ToolCall
from .store import SESSION_ROOT, Session, SessionError
from .subagent import Subagent
from .tools import TOOL_SPECS, TOOLS


class ConfigError(RuntimeError):
    """配置缺失（通常是没填 API key）。

    和"跑起来之后失败"分成两类，因为退出码不同（2 vs 1）：前者要用户去填配置，
    后者要用户去看日志。混成同一个退出码，脚本就只能靠 grep 中文分辨。
    """


def build_providers(args: argparse.Namespace):
    """按参数和 .env 决定用哪个 provider。返回 (主 agent 的, 子代理的)。

    为什么返回两个：子代理是**另一个 agent**，它需要自己的对话。真模型下两者
    可以是同一个实例（provider 无状态，多一次 complete 而已），但假模型不行——
    一份线性剧本同时喂两个 agent，步骤会互相吃掉，测试和演示都会变成一团乱麻。
    所以剧本文件支持两种形状：

        [...]                          → 只有主 agent 的剧本（老格式，仍然可用）
        {"main": [...], "sub": [...]}  → 两个 agent 各一份

    这个形状是给 `--fake` 专用的。真模型没有"剧本"这个概念，自然不需要它。
    """
    if args.fake:
        # 假模型的剧本放在 JSON 里：换场景不用改代码
        data = json.loads(Path(args.fake).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            main_script = data.get("main") or []
            sub_script = data.get("sub") or []
            if not main_script:
                raise ConfigError('剧本里 { "main": [...] } 这一份不能是空的')
            if args.subagent and not sub_script:
                raise ConfigError(
                    '--subagent 需要剧本里有 sub 段，例如：\n'
                    '    { "main": [ ... ], "sub": [ ... ] }\n'
                    '（一份线性剧本同时喂两个 agent，步骤会互相吃掉）'
                )
            return FakeProvider(main_script), FakeProvider(sub_script) if sub_script else None

        if args.subagent:
            # 老格式（纯数组）只能喂一个 agent。这里不猜"哪几步是子代理的"，
            # 猜错的后果是主 agent 的步骤被提前消耗掉，表现为"模型乱答"。
            raise ConfigError(
                '--subagent 与 --fake 一起用时，剧本要写成 { "main": [...], "sub": [...] }，'
                "不能是纯数组——一份线性剧本同时喂两个 agent，步骤会互相吃掉"
            )
        return FakeProvider(data), None

    api_key = env.get("DEEPSEEK_API_KEY")
    if not api_key:
        # 缺 key 是最常见的第一次运行失败原因，报错要直接给出下一步动作。
        # 抛出去而不是就地 print+exit：退出码要由 main 统一处理，
        # JSON 模式还得把同一个原因写进 JSON，两处各写一遍必然会走形。
        raise ConfigError(
            "没有找到 DEEPSEEK_API_KEY。\n"
            "请在项目根目录的 .env 里填：\n"
            "    DEEPSEEK_API_KEY=sk-你的key\n"
            "（也可以临时 export DEEPSEEK_API_KEY=...）\n"
            "想先离线看效果，用：python -m guocoding --fake fixtures/basic.json \"读 a.txt\""
        )

    provider = DeepSeekProvider(
        api_key=api_key,
        base_url=env.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL,
        model=env.get("DEEPSEEK_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL,
    )
    # 子代理共用同一个 provider：它没有会话状态，只是"再发一次请求"。
    return provider, provider


def _ask(prompt: str) -> str:
    """在 stderr 上问一句，从 stdin 读答案。

    为什么不用 `input(prompt)`：input 的提示写的是 **stdout**。
    非 JSON 模式下这只是洁癖，JSON 模式下它是硬伤——调用方 `json.load` 会因为
    多出来的一行"允许执行吗？"直接失败，而且只在真的有调用要审批时才复现。
    提示属于交互，不属于结果。

    空串表示"没答"（EOF / Ctrl+C / 直接回车），三处调用都按拒绝处理。
    """
    print(prompt, end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        # Ctrl+C / Ctrl+D 都当作「不批准」，不要让它变成进程崩溃
        print(file=sys.stderr)
        return ""


def ask_user(call: ToolCall) -> str:
    """终端审批：把这次要做的事打出来，等一个回答。

    三种回答（和 loop 的 APPROVE_* 一致）：
      y → 只这一次
      a → 本会话内同类操作都不再问（危险命令不提供这个选项）
      N → 拒绝

    三个刻意的设计：
    - 把参数打印出来再问。只说「要写文件」等于没问，用户必须看到写哪个文件。
    - 非交互环境（管道、CI、重定向）直接拒绝。没有人在场就没有人能批准，
      而卡住等输入会把脚本挂死——拒绝至少是个明确的结局。
    - `a` 不是每次都提供：`grant_key()` 为 None 的操作（删库、提权、内联代码）
      不提供，因为"记住这次"在那些操作上等于"以后不再看第二眼"。
      少一个选项，比给了一个用不了的选项更有诚意。
    """
    arguments = json.dumps(call.arguments, ensure_ascii=False)
    if len(arguments) > 200:
        arguments = arguments[:200] + "…"
    print(f"\n需要批准：{call.name} {arguments}", file=sys.stderr)

    if not sys.stdin.isatty():
        print("  非交互环境，按拒绝处理（没有人在场批准）", file=sys.stderr)
        return "deny"

    if grant_key(call) is None:
        choices = "  允许执行吗？[y/N] "
    else:
        choices = "  允许执行吗？[y=这一次 / a=本会话同类都允许 / N=拒绝] "
    answer = _ask(choices)
    if answer in {"a", "always"} and grant_key(call) is not None:
        return "session"
    return "once" if answer in {"y", "yes", "是", "好"} else "deny"


def confirm_dangling(calls: list[dict]) -> bool:
    """恢复时的那一句「上次这批操作结果未知，还继续吗」。

    为什么要单独问，而不是让模型自己查清楚：此刻用户手里有一个模型没有的信息
    ——他可能刚看过磁盘、刚跑过 git status。问一句比让模型多跑两轮探测便宜，
    也避免了「模型判断没生效，于是又 rm 一次」这种最坏情况。

    非交互环境按放弃处理：没人能确认，就不该替人继续。
    """
    print("\n上次运行中断，下面这些操作的结果未知（可能已经生效，也可能没有）：", file=sys.stderr)
    for call in calls:
        arguments = json.dumps(call.get("arguments", {}), ensure_ascii=False)
        if len(arguments) > 160:
            arguments = arguments[:160] + "…"
        print(f"  - {call.get('name')} {arguments}", file=sys.stderr)

    if not sys.stdin.isatty():
        print("  非交互环境，按放弃处理（没有人在场确认）", file=sys.stderr)
        return False

    return _ask("  仍然继续这个会话吗？[y/N] ") in {"y", "yes", "是", "好"}


def confirm_plan(plan_text: str) -> bool:
    """计划模式下，模型交出计划之后问的那一句「批准吗」。

    为什么把计划完整再打一遍：上面的事件流把模型文本截到了 60 字。
    用户要批的东西必须完整可见——批一段自己没读过的计划，和盲签没有区别。

    批准只代表"可以按这个方向动手"，不代表往后都不用问：批准后仍在原来的
    权限模式里跑（默认 ask），每一处写文件和命令照旧过审批门。想一路放开，
    得显式换 --mode，而不是靠批一次计划顺手获得。
    """
    print("\n" + "=" * 64, file=sys.stderr)
    print("计划模式：模型给出的是计划，还没有动任何文件。", file=sys.stderr)
    print("-" * 64, file=sys.stderr)
    print(plan_text, file=sys.stderr)
    print("=" * 64, file=sys.stderr)

    if not sys.stdin.isatty():
        print(
            "  非交互环境，不自动执行计划。确认无误后去掉 --plan 重跑，或 --resume 继续。",
            file=sys.stderr,
        )
        return False

    return _ask("  批准这个计划并开始执行吗？[y/N] ") in {"y", "yes", "是", "好"}


def drive(
    loop: TurnLoop, session: Session, user_input: str | None
) -> tuple[RunResult | None, int, str, str]:
    """跑一次主循环，把异常结局翻译成 (结果, 退出码, 原因)。

    抽成函数是为了"计划批准后再跑一次"能复用同一套收口逻辑。复制一段
    try/except 的最可能后果是：第二次忘了捕获 KeyboardInterrupt，
    于是 Ctrl+C 从"优雅退出"退化成"异常栈"。

    失败时返回 (None, 退出码, 一句人话)。这里不打印也不构造 JSON——展示归
    main 管，否则"要不要输出 JSON"这个判断会散到三条路径上，漏一条脚本就收到空。
    也不关 session——两次 run 之间必须保持文件句柄打开，由 main 统一关。
    """
    try:
        return loop.run(user_input), 0, "", ""
    except KeyboardInterrupt:
        # Ctrl+C 是最常见的「我不想让它继续了」，单独给退出码 3，
        # 不要和网络错误混成同一个 1。
        # 状态写成 interrupted 而不是留在 running：下次 --resume 能一眼看出
        # "这次是被中断的"，而不是"崩了"。
        session.close("interrupted")
        return None, 3, "已取消（用户中断）", ""
    except RuntimeError as exc:
        # provider 的错（网络、鉴权、假模型脚本用尽）和存储的错都在这里收口。
        # 不让异常栈直接糊到终端：给一句人能读的原因 + 非零退出码，脚本才能判断失败。
        #
        # 第四项是"哪一类失败"。它只对 ProviderError 有值，其余给 unknown——
        # 有值和没值的区别很重要：调用方据此决定"要不要重试"，而 blanket
        # 的重试（比如 key 错了也重试三次）既浪费时间又掩盖问题。
        session.close("failed")
        return None, 1, f"运行失败：{exc}", str(getattr(exc, "kind", "unknown") or "unknown")


def _fail(
    emitter: Emitter, code: int, reason: str, error: str = "", *, kind: str = "", **extra
) -> int:
    """统一的失败出口：一句人话（stderr）+ 一份 JSON（stdout）+ 退出码。

    为什么要收成一个函数：失败路径有六条（缺 key、会话打不开、用法错误、
    中断、运行失败、计划批准后失败）。分散写的话，总有一条会忘了
    `emitter.finish`——而那一条上的调用方拿到的是空 stdout，只能看到
    "Expecting value: line 1 column 1"，比看中文报错还难查。
    """
    if error:
        emitter.warn(error)
    payload = {"ok": False, "reason": reason, "exit_code": code}
    if error:
        payload["error"] = error
    if kind:
        # 只在知道类别时出现：给个恒定的 "unknown" 会让调用方以为它总能拿到信息。
        payload["error_kind"] = kind
    payload.update(extra)
    emitter.finish(payload)
    return code


def resolve_policy(args: argparse.Namespace, session: Session) -> tuple[str, bool]:
    """决定这次用哪档模式和要不要计划模式：命令行显式给 > 会话里记着的 > 默认。

    为什么恢复会话也要沿用上次的模式：用户上次明确写了 `--mode read-only`，
    隔天 `--resume` 时不带参数，如果悄悄变回 ask，他会在"以为只读"的情况下
    看到审批提示并顺手按了 y——权限模式的记忆比默认值更接近用户的真实意图。

    反过来，命令行显式给了就必须覆盖，哪怕和 meta 里的不一样：
    用户当场说的话永远优先于历史记录。

    这里的告警直接写 stderr 而不经过 Emitter：它只影响"人要不要知道"，
    不会往 stdout 写东西，所以没有污染 JSON 的风险；也就不用为了统一
    而给这个纯函数塞一个 emitter 参数（那样测试和库调用方都得陪着造一个）。
    """
    mode = args.mode or session.meta.get("mode") or DEFAULT_MODE
    if mode not in MODES:
        # meta 被手改坏、或来自更早的版本：退回默认，但不能静默——
        # 悄悄降级成 ask 会让"我记得我设了只读"变成一场误解。
        print(f"会话里记录的模式 {mode!r} 无法识别，本次退回 {DEFAULT_MODE}", file=sys.stderr)
        mode = DEFAULT_MODE

    if args.plan is None:
        plan_mode = bool(session.meta.get("plan_mode", False))
    else:
        plan_mode = args.plan
    return mode, plan_mode


def exit_code_for(result: RunResult) -> int:
    """把「为什么停下」翻译成需求文档 9.1 的退出码。

    为什么退出码值得单独一个函数：0 和 4 打印出来可能一模一样，
    但一个代表「做完了」，一个代表「做完了，但有动作被拒绝」。
    脚本调用方只能靠退出码分辨，靠 grep 输出里的中文是不行的。
    """
    if result.reason == "resume_declined":
        # 用户主动放弃了恢复：和「动作被拒」同一类，任务没往下做
        return 4
    if result.reason == "context_overflow":
        # 上下文装满了：不是"没做完"，是"做不下去了且换不成新做法"。
        # 单独一个码，才分得清"再跑一次可能成功"和"必须拆任务"。
        return 6
    if result.reason == "max_steps":
        # 步数用完优先于拒绝：任务没收敛比「某个动作被拒」更严重，
        # 告诉调用方「它根本没做完」，而不是「它做完了但被拦了一下」。
        return 5
    if result.denials:
        return 4
    return 0


def print_sessions(workspace: Path, *, json_mode: bool = False) -> int:
    """列出会话：id、状态、创建时间、第一句指令。

    状态是这里最有用的信息：`running` 意味着上次没走到结尾（崩溃或强杀），
    正是该恢复的那些。
    """
    sessions = Session.list_sessions(workspace)

    if json_mode:
        # 只挑这几个稳定字段：list_sessions 以后加内部字段（目录路径、事件
        # 字节数）时，脚本拿到的结构不该跟着变。取 .get 而不是 []，
        # 老会话的 meta 缺字段时给 null，而不是整条查询崩掉。
        picked = [
            {key: item.get(key) for key in ("id", "status", "created_at", "prompt")}
            for item in sessions
        ]
        print(json.dumps({"ok": True, "sessions": picked}, ensure_ascii=False))
        return 0

    if not sessions:
        print(f"还没有会话。会话会建在 {workspace / SESSION_ROOT}/ 下。")
        return 0
    print(f"{'会话 ID':<24}{'状态':<12}{'创建时间':<26}指令")
    for item in sessions:
        print(f"{item['id']:<24}{item['status']:<12}{item['created_at']:<26}{item['prompt']}")
    print("\n恢复：python -m guocoding --resume <会话ID>（或 --resume last）")
    return 0


def main(argv: list[str] | None = None) -> int:
    """程序入口：解析参数 → 装配置 → 开会话 → 组装主循环 → 调用主循环 → 打印结果。

    返回值即进程退出码，约定（与 9.1 一致）：
        0 = 正常跑完
        1 = 运行中失败（网络、鉴权、假模型脚本用尽、会话读不出来）
        2 = 参数或配置缺失（没填 API key、既没指令也没 --resume）
        3 = 用户取消（Ctrl+C）
        4 = 有动作没获批准
        5 = 达到最大步数
        6 = 上下文装满，无法继续（可淘汰的都淘汰完了）

    argv 允许外部传入，是为了写测试时能直接构造参数，不用真起一个进程。
    """
    # ── 1. 解析命令行 ──────────────────────────────────────────
    # prompt 用 nargs="*" 而不是 "+"：恢复会话时可能不带新指令，只让它接着做。
    # 多个词会被拆成多个元素，join 回去就是原句，所以用户不必手动加引号。
    parser = argparse.ArgumentParser(prog="guocoding", description="本地 coding agent")
    # --version 直接由 argparse 处理并 SystemExit(0)：这条路径上不该建会话、
    # 不该读 .env，否则"我想看看装的是哪个版本"会先被要求填 API key。
    parser.add_argument("--version", action="version", version=f"guocoding {__version__}")
    parser.add_argument("prompt", nargs="*", help="要对 agent 说的话")
    parser.add_argument("--fake", metavar="剧本.json", help="用假模型按脚本回放，离线运行")
    parser.add_argument("--max-steps", type=int, default=8, help="最多几轮模型调用（默认 8）")
    parser.add_argument("--resume", metavar="会话ID|last", help="恢复一个已有会话；last 表示最近一个")
    parser.add_argument("--sessions", action="store_true", help="列出本工作区的会话")
    # choices 用的是 policy.MODES：模式清单只有一份，命令行提示和策略判断
    # 从同一张表长出来，加一档模式不会出现"能写却写不进"的错位。
    # default=None 而不是 DEFAULT_MODE：argparse 的默认值分不清"用户没写"和
    # "用户写了个跟默认一样的值"。恢复会话时前者该沿用上次的设置，后者该覆盖。
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=None,
        help="权限模式：read-only 只读 / ask 每次问（默认） / auto-edit 写文件不问 / full-auto 白名单命令不问",
    )
    plan_group = parser.add_mutually_exclusive_group()
    plan_group.add_argument("--plan", dest="plan", action="store_true", help="计划模式：只读，先交计划，批准后才动手")
    plan_group.add_argument(
        "--no-plan",
        dest="plan",
        action="store_false",
        help="强制关掉计划模式（不给时沿用会话里记录的状态）",
    )
    parser.set_defaults(plan=None)
    # --json 与 --jsonl 互斥：一个说"最后给我一个对象"，一个说"边跑边给我事件"，
    # 同时打开的话 stdout 上既有事件行又有对象，调用方反而要自己判断哪行是结论。
    stream_group = parser.add_mutually_exclusive_group()
    stream_group.add_argument(
        "--json",
        action="store_true",
        help="给脚本调：stdout 只输出一个 JSON 对象，过程信息与提示全部走 stderr",
    )
    stream_group.add_argument(
        "--jsonl",
        action="store_true",
        help="给脚本调：每行一个 JSON 事件（实时），最后一行的 type 是 result",
    )
    # hook 默认从工作区的 .agent/hooks.json 读（不存在就没有）。为什么默认按位置读
    # 而不是按参数读：它属于"这个项目的约定"，应该和人一起 checkout 下来。
    # --hooks 只是给"Hook 放在别处"的例外留口子。
    # 交互模式。为什么是开关而不是子命令（`guocoding repl`）：只有一个子命令时，
    # 用开关能保住"`guocoding "读一下 a.txt"`"这个主用法不变，也省掉一层子解析器。
    parser.add_argument(
        "--repl",
        action="store_true",
        help="交互模式：一次进程连续对话；/mode 切权限、/plan 切计划模式、/exit 退出",
    )
    # 子代理默认关闭：它会多花一整轮子对话的钱，用户该明确选择要不要。
    parser.add_argument(
        "--subagent",
        action="store_true",
        help="允许把只读调研外包给子代理（多一个 task 工具）；子代理的上下文不占主上下文",
    )
    # MCP 默认跟随 .agent/mcp.json（和 hooks 一致：项目约定应该跟代码一起 checkout）。
    parser.add_argument("--no-mcp", action="store_true", help="忽略 .agent/mcp.json，本次不连任何 MCP 服务器")
    parser.add_argument("--hooks", metavar="文件", help="hook 配置路径（默认 .agent/hooks.json）")
    parser.add_argument("--no-hooks", action="store_true", help="忽略 hook 配置，本次不跑任何 hook")
    args = parser.parse_args(argv)

    # Emitter 在解析参数之后立刻建：下面每条 return 路径都要靠它保证
    # "机器模式下恰好输出一次结果"。
    emitter = Emitter(json_mode=args.json, jsonl=args.jsonl)
    machine = emitter.machine
    workspace = Path.cwd().resolve()

    # 纯查看操作：不需要 key，也不需要建会话
    if args.sessions:
        return print_sessions(workspace, json_mode=machine)

    if args.repl and machine:
        # 机器模式要的是"一次进程一个结论"，常驻进程恰好相反：它会一直占着 stdout。
        # 两者凑在一起只会让调用方等一个永远不来的结果。
        return _fail(emitter, 2, "usage", "--repl 是交互模式，不能和 --json / --jsonl 一起用")

    # --repl 允许不带指令：交互模式的第一句话本来就是进去之后才说的。
    if not args.prompt and not args.resume and not args.repl:
        if machine:
            # 不用 parser.error：它会打一屏 usage 到 stderr 再 exit。
            # 脚本要的是"为什么"，不是用法手册；而机器模式本来就该给 JSON。
            return _fail(emitter, 2, "usage", "请给一句指令，或用 --resume 继续已有会话")
        parser.error("请给一句指令，或用 --resume 继续已有会话（--sessions 可以列出会话）")

    # ── 2. 装配置 ─────────────────────────────────────────────
    # 必须放在构造 provider 之前：build_providers 要读 DEEPSEEK_API_KEY。
    env.load_dotenv()

    try:
        provider, sub_provider = build_providers(args)
    except ConfigError as exc:
        return _fail(emitter, 2, "config", str(exc))
    model = "fake" if args.fake else (env.get("DEEPSEEK_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL)

    # ── 3. 开会话 ─────────────────────────────────────────────
    # 先建 provider 再建会话：缺 key 时直接退出，不该留下一个空会话目录。
    try:
        if args.resume:
            session = Session.load(workspace, args.resume)
            emitter.info(f"恢复会话 {session.id}：{len(session.events)} 条事件，上次状态 {session.meta.get('status')}")
        else:
            session = Session.create(workspace, model=model)
    except SessionError as exc:
        return _fail(emitter, 1, "session", f"会话打不开：{exc}")

    # 打印时只显示本次新产生的事件。历史事件已经看过了，重播一遍会把终端刷满。
    baseline = len(session.events)

    # 模式要在开会话之后才能定：恢复会话时它可能来自 meta。
    # 也必须打在开始之前，而不是结束之后——跑完再说"刚才其实是只读模式"，
    # 用户已经在审批提示里按过 y 了。
    mode, plan_mode = resolve_policy(args, session)
    plan_note = "·计划模式（只读）" if plan_mode else ""
    inherited = "（沿用会话）" if args.mode is None and session.meta.get("mode") else ""
    emitter.info(f"权限模式：{mode}{plan_note}{inherited}")

    # 窗口从环境变量读。为什么不写死：换模型窗口就变，而这个数一错就是
    # "要么明明装得下却开始丢东西，要么装不下还硬发"。读失败必须说出来，
    # 静默用默认值会让用户以为自己调的生效了。
    window, warning = parse_window(os.environ.get(WINDOW_ENV))
    if warning:
        emitter.warn(f"注意：{warning}")
    budget = ContextBudget(window=window)
    emitter.info(
        f"上下文：{short_tokens(window)} 窗口 / 可用输入 {short_tokens(budget.limit)}"
        f"（到 {short_tokens(budget.trigger)} 开始淘汰最旧的工具输出）"
    )

    # ── 3.5 hook 配置 ────────────────────────────────────────
    # 放在组装循环之前：配置有问题要在这里说出来，而不是等到第一次写文件才发现
    # "formatter 其实一次都没跑过"。
    hooks: list = []
    if not args.no_hooks:
        hook_path = Path(args.hooks) if args.hooks else None
        if hook_path is not None and not hook_path.exists():
            # 显式指定了文件却不存在：这和"默认位置没配"不是一回事，
            # 用户是在等一个他以为存在的配置生效。
            emitter.warn(f"注意：指定的 hook 配置不存在：{hook_path}")
        else:
            hooks, hook_warnings = load_hooks(workspace, hook_path)
            for warning in hook_warnings:
                emitter.warn(f"注意：{warning}")
        if hooks:
            # 打出来是必要的：hook 会在这条会话的每次工具调用前后动手，
            # 用户有权在第一条命令跑之前知道自己放出去了什么。
            pre = sum(1 for spec in hooks if spec.phase == "pre_tool_use")
            emitter.info(f"hooks：{len(hooks)} 条（工具前 {pre} / 工具后 {len(hooks) - pre}）")

    # ── 3.6 MCP 服务器 ──────────────────────────────────────
    # 起子进程（可能慢几秒），所以放在 hook 之后、组装循环之前。
    # 失败一律 fail-open：MCP 是扩展能力，它挂了本地六个工具照常干活。
    mcp_registry = McpRegistry()
    if not args.no_mcp:
        mcp_registry = load_mcp(workspace)
        for warning in mcp_registry.warnings:
            emitter.warn(f"注意：{warning}")
        if mcp_registry.tools:
            # 报了数就够了，不逐个列工具名：服务器可能带几十个，
            # 打出来会把真正要看的那几行（模式、窗口）挤出屏幕。
            emitter.info(
                f"MCP：{len(mcp_registry.tools)} 个工具（{len(mcp_registry.clients)} 个服务器）"
            )

    # ── 4. 组装主循环 ─────────────────────────────────────────
    #   provider   → 谁负责回答（真模型 / 假模型脚本）
    #   max_steps  → 最多问几轮，防止模型无限要工具
    #   workspace  → 不传，默认取启动时的 cwd，作为所有工具路径的边界
    #   approver   → 策略说"要问"时的那声「问一下」
    #   session    → 事件的落点；不传是纯内存，CLI 一律落盘
    #   dangling_confirmer → 恢复时「上次有副作用操作结果未知，还继续吗」
    #   mode / plan_mode   → 谁能不经过人动手（见 policy.py）
    subagent = Subagent(sub_provider) if args.subagent else None
    if subagent is not None:
        emitter.info(f"子代理：开启（只读，最多 {subagent.max_steps} 步）")

    # 外部工具并进同一张表：对模型来说它们和本地工具没有区别（都是 function），
    # 对 policy 来说它们落在"未知工具 → 问人"那条兜底上——这正是我们要的。
    tools = dict(TOOLS)
    tool_specs = list(TOOL_SPECS)
    for tool in mcp_registry.tools:
        tools[tool.full_name] = tool
        tool_specs.append(tool.spec)

    loop = TurnLoop(
        provider=provider,
        tools=tools,
        tool_specs=tool_specs,
        max_steps=args.max_steps,
        approver=ask_user,
        session=session,
        dangling_confirmer=confirm_dangling,
        mode=mode,
        plan_mode=plan_mode,
        budget=budget,
        # 只有流式模式才接回调：别的模式下事件要攒到最后统一打印，
        # 边跑边打会让审批提示和事件行交错，终端看起来是乱的。
        on_event=emitter.event if args.jsonl else None,
        hooks=hooks,
        subagent=subagent,
    )
    user_input = " ".join(args.prompt) or None

    try:
        if args.repl:
            # ── 交互模式：同一个 loop 反复 run，上下文靠事件重放天然连续 ──
            # 只有一条路要走：进程退出时由 finally 关掉会话。
            # 每一轮结束时状态会被 run() 自己写成 completed，不需要这里补。
            return run_repl(loop, session, emitter, first=user_input)

        # ── 5. 调用主循环（阻塞直到任务结束）────────────────────
        # 注意：这一行看起来只是一次函数调用，但内部会反复「调模型 → 执行工具
        # → 再调模型」，可能持续几秒到几十秒。返回时只有两种结局：
        # 模型不再要工具，或步数用完。
        result, code, error, kind = drive(loop, session, user_input)
        if result is None:
            return _fail(emitter, code, "interrupted" if code == 3 else "failed", error, kind=kind)

        # ── 6. 输出 ──────────────────────────────────────────
        # 先打事件流（过程），再打最终回答（结果）。分开打是有意的：
        # 事件流让人看清 agent 做了什么，回答才是给人读的结论。
        # JSON 模式下这两步都静默，最后统一由 emitter.finish 输出一个对象。
        emitter.events(result.events[baseline:])
        emitter.answer(result.final_text)

        # 计划信息要在第一次 run 之后固定下来：批准后 final_text 会变成执行结果，
        # 那时再取 text 拿到的是"干完了什么"，不是"计划是什么"。
        plan_info: dict | None = None
        if plan_mode:
            plan_info = {
                # 只有"正常收敛"的文本才是计划。溢出/步数用尽时那句是错误说明，
                # 拿它当计划会让脚本以为模型给出了方案。
                "text": result.final_text if result.reason == "completed" else "",
                "approved": False,
                "executed": False,
            }

        # ── 7. 计划模式的出口：批了就继续，不批就到此为止 ────────
        # 为什么要有这一步：计划模式下模型只能交计划，如果没人做"批准"
        # 这个动作，它就永远停在只读状态——那这个模式等于废了。
        # 只在"正常收敛"时问：步数用尽或被拒时那句文本不是计划，不该拿去批。
        if loop.plan_mode and result.reason == "completed" and result.final_text:
            if confirm_plan(result.final_text):
                loop.set_plan_mode(False)
                baseline = len(session.events)
                result, code, error, kind = drive(loop, session, "计划已批准。请按上面的计划开始执行。")
                if result is None:
                    # 计划批了，执行却挂了（网络、中断）。这份 JSON 必须同时说清
                    # 两件事，否则调用方只知道"失败了"，会当成计划本身没批过。
                    return _fail(
                        emitter,
                        code,
                        "interrupted" if code == 3 else "failed",
                        error,
                        kind=kind,
                        session_id=session.id,
                        plan=plan_info,
                    )
                assert plan_info is not None  # 走到这里必然经历过计划模式
                plan_info["approved"] = True
                plan_info["executed"] = True
                emitter.events(result.events[baseline:])
                emitter.answer(result.final_text)

        emitter.info(f"\n会话：{session.id}（继续：python -m guocoding --resume {session.id}）")

        # ── 8. 用量总账 ───────────────────────────────────────
        # 每轮的 prompt_tokens 相加才是真实输入量（缓存命中的也照算体积）。
        # 只报"最后一轮多大"会让人误以为这次很便宜：真正烧钱的是十轮累积。
        ctx = result.context or {}
        if ctx.get("spent_prompt"):
            # 判定用 spent_estimated：这行说的是"这组累计数能不能当账单看"，
            # 而 estimated 只描述最后一轮。
            note = "（估算，假模型没有真实 usage）" if ctx.get("spent_estimated") else ""
            emitter.info(
                f"用量：输入 {ctx['spent_prompt']:,} + 输出 {ctx['spent_completion']:,} token{note}"
            )
            if ctx.get("evictions"):
                # 淘汰是"无声的丢内容"，报出来才知道发生过。
                emitter.info(f"上下文淘汰 {ctx['evictions']} 次，共腾出 {ctx['evicted_tokens']:,} token")

        # ── 9. 结果收口 ───────────────────────────────────────
        # 退出码先算一次存着：它同时决定 ok 字段和进程返回值，算两次可能不一致。
        code = exit_code_for(result)
        emitter.finish(
            result_payload(
                result,
                session_id=session.id,
                mode=mode,
                provider=model,
                exit_code=code,
                plan=plan_info,
            )
        )
        return code
    finally:
        # 正常路径下 loop 已经写好 completed/max_steps，close 只是关文件。
        # 放在 finally 是为了让中断/失败分支也一定关掉句柄；
        # 也必须在两次 run 都结束之后才关——中途关掉，第二次 run 就没地方写事件了。
        session.close()
        # MCP 子进程必须在这里关：提前 return（计划未批、REPL 退出、任何 _fail）
        # 都会跳过后面的代码，而留下一个没人管的子进程是最脏的一种泄漏。
        mcp_registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
