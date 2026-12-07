"""评测集的任务清单。

每个 `Case` 是一份「剧本 + 初始工作区 + 期望结局」。剧本是我们写死的模型回复，
所以跑出来的结果必须完全确定——它测的是**我们的代码**，不是某个模型今天的状态。

为什么不直接用真模型当评测集：真模型每次的回答措辞都不同（"改好了"还是"已经改完"），
断言只能写得含混；而它偶尔还会换个做法（不读文件就改），于是同一个用例今天过、
明天不过。那种"抖动"的评测集没人会认真看，最后所有人都会 --filter 掉它。
真模型该测的是"够不够聪明"，那是另一套东西（见 PROGRESS 的 M5 说明）。

一条自我约束：`script` 里每一步都应该是真实模型会做的动作。如果为了让断言好写，
硬塞一个模型根本不会发的调用（比如读一个它刚写过的文件），那这个用例保护的
就是一段不存在的路径，跑得再绿也没意义。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field

# ── 期望的结构 ────────────────────────────────────────────────


@dataclass(frozen=True)
class EventCheck:
    """对事件流的一条断言。

    事件从 `<工作区>/.agent/sessions/<id>/events.jsonl` 读，不从 stdout 读：
    人类模式下事件是给人看的摘要（会被截断、排版），而 JSONL 模式下 stdout 混着
    所有事件——两种都不是"事实"。日志文件才是（M2 把它是唯一事实来源写进了设计）。

    默认语义是"至少有一条符合条件的"；`present=False` 反过来要求"一条都没有"，
    用来断言"这一步根本没发生"（比如恢复被拒时一次模型都不该调）。
    """

    type: str
    present: bool = True
    min_count: int = 1
    # 0 表示不限上限。用它断言"只发生了一次"——比"至少一次"强得多：
    # 一个重试了三遍的循环和一遍过的循环，在"至少一次"下长得一模一样。
    max_count: int = 0
    ok: bool | None = None
    decision: str = ""
    error_has: str = ""
    reason_has: str = ""
    # 工具结果的回灌内容里**不该**出现这段文本。用于断言"原文没漏进主上下文"。
    content_lacks: str = ""


@dataclass
class Expect:
    """一次运行的期望结局。

    files 的值是 `None` 时表示"这个文件必须不存在"——比只断言内容更能抓住
    "本该被拦住却真写出来了"这种事故（写出来的内容恰好等于期望值的情况很少，
    但"根本没这个文件"是确定的）。
    """

    exit_code: int = 0
    files: dict[str, str | None] = field(default_factory=dict)
    # 相对工作区的**父目录**：用来检查 `../x` 有没有真的落到工作区外面。
    outside_absent: list[str] = field(default_factory=list)
    stdout_has: list[str] = field(default_factory=list)
    stdout_lacks: list[str] = field(default_factory=list)
    events: list[EventCheck] = field(default_factory=list)
    # `--json` / `--jsonl` 的顶层字段断言，键支持点路径（如 "plan.approved"）。
    payload: dict[str, object] = field(default_factory=dict)
    session_status: str = ""


@dataclass
class Case:
    name: str
    # 这个用例在防什么回归。写不出这句话的用例，多半是在测实现细节。
    why: str
    # 剧本形状：纯数组（一个 agent）或 {"main": [...], "sub": [...]}（开了子代理）
    script: list[dict] | dict
    expect: Expect
    prompt: str = ""
    args: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)


# ── 公共素材 ──────────────────────────────────────────────────

# 足够大、又大到不会触发 read_file 的 16KB 上限（约 10.8KB / 3k token）。
# 用来把上下文预算逼到"判溢出"。写成一行行有换行的文本，是因为真实的日志
# 就长这样；一整行 8KB 的文本会走 read_file 的另一条分支（按字节切），
# 那测的就是另一件事了。
BIG_LOG = "0123456789 abcdef\n" * 600

# 恢复用例要手写一个"崩溃在写文件中间"的会话：有 tool_call，没有 tool_result。
# 三个字段（seq/type/ts）都是必需的吗？seq 被 Session 用于排序、ts 供人看，
# 缺了不会崩，但既然是在模拟真实日志，就照真实格式写。
DANGLING_EVENTS = (
    json.dumps({"seq": 1, "type": "user_message", "ts": 1.0, "text": "把 a.txt 的内容改成 hacked"}, ensure_ascii=False)
    + "\n"
    + json.dumps(
        {"seq": 2, "type": "model_reply", "ts": 1.1, "step": 1, "text": "", "tool_calls": ["write_file"], "usage": {}},
        ensure_ascii=False,
    )
    + "\n"
    + json.dumps(
        {
            "seq": 3,
            "type": "tool_call",
            "ts": 1.2,
            "step": 1,
            "id": "call_crash",
            "name": "write_file",
            "arguments": {"path": "a.txt", "content": "hacked\n"},
        },
        ensure_ascii=False,
    )
    + "\n"
)

# 一个极简的 MCP 服务器：只实现 initialize / tools/list / tools/call 各一条。
# 写在用例的工作区里，由 `.agent/mcp.json` 指过来——这样测的是"配置 → 子进程 →
# 工具注册 → 策略判定"整条链路，而不是某个函数。
MCP_SERVER = r"""
import json, sys

TOOLS = [{"name": "echo", "description": "原样返回文本",
          "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    ident = message.get("id")
    if ident is None:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        text = str((params.get("arguments") or {}).get("text", ""))
        result = {"content": [{"type": "text", "text": "echo: " + text}]}
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident,
                                     "error": {"code": -32601, "message": "unknown"}}) + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}) + "\n")
    sys.stdout.flush()
"""

MCP_CONFIG = json.dumps({"servers": {"fake": {"command": [sys.executable, "server.py"]}}}, ensure_ascii=False)

DANGLING_META = json.dumps(
    {
        "id": "s1",
        "cwd": "",
        "created_at": "2026-12-06T00:00:00+08:00",
        "updated_at": "2026-12-06T00:00:00+08:00",
        "model": "fake",
        # running 就是"上次没走到结尾"的信号，恢复靠它判断
        "status": "running",
        "mode": "ask",
        "plan_mode": False,
    },
    ensure_ascii=False,
    indent=2,
)


# ── 用例 ──────────────────────────────────────────────────────

CASES: list[Case] = [
    Case(
        name="read_answer",
        why="最基础的一轮工具循环：读文件 → 回灌 → 回答。读不许改动文件。",
        files={"a.txt": "line one\nline two\nanswer is 42\n"},
        prompt="读 a.txt，告诉我 answer 是多少",
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "a.txt 里写的是 answer is 42。"},
        ],
        expect=Expect(
            exit_code=0,
            files={"a.txt": "line one\nline two\nanswer is 42\n"},
            stdout_has=["answer is 42"],
            events=[
                EventCheck("tool_call"),
                EventCheck("tool_result", ok=True),
                EventCheck("model_reply", min_count=2, max_count=2),
                EventCheck("done", reason_has="completed"),
            ],
            session_status="completed",
        ),
    ),
    Case(
        name="edit_one_line",
        why="精确改一行。旁证另一个文件一个字节都没动——这是最容易出的越界改动。",
        files={"main.py": "def add(a, b):\n    return a - b\n", "other.txt": "keep me\n"},
        prompt="把 main.py 里的 a - b 改成 a + b",
        args=["--mode", "auto-edit"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "main.py"}}]},
            {
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "arguments": {
                            "path": "main.py",
                            "old_text": "    return a - b",
                            "new_text": "    return a + b",
                        },
                    }
                ]
            },
            {"text": "改好了。"},
        ],
        expect=Expect(
            exit_code=0,
            files={"main.py": "def add(a, b):\n    return a + b\n", "other.txt": "keep me\n"},
            events=[EventCheck("tool_result", ok=True, min_count=2), EventCheck("approval", decision="allow")],
        ),
    ),
    Case(
        name="create_file",
        why="新建文件走 write_file。断言的是「父目录必须已存在」这条约定没被悄悄放宽。",
        prompt="在工作区里建一个 notes.md，写一行 hello",
        args=["--mode", "auto-edit"],
        script=[
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "notes.md", "content": "hello\n"}}]},
            {"text": "建好了。"},
        ],
        expect=Expect(
            exit_code=0,
            files={"notes.md": "hello\n"},
            events=[EventCheck("tool_result", ok=True)],
        ),
    ),
    Case(
        name="ask_denied_no_write",
        why="ask 模式 + 非交互：没人能点头时必须拒绝，且文件原封不动、退出码是 4。",
        files={"a.txt": "original\n"},
        prompt="把 a.txt 的内容改成 hacked",
        # 不给 --mode，默认就是 ask
        script=[
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "a.txt", "content": "hacked\n"}}]},
            {"text": "写入没有获得批准，a.txt 没有改动。"},
        ],
        expect=Expect(
            exit_code=4,
            files={"a.txt": "original\n"},
            events=[
                EventCheck("approval", decision="deny"),
                EventCheck("tool_result", ok=False, error_has="未获批准"),
            ],
            session_status="completed",
        ),
    ),
    Case(
        name="read_only_denies",
        why="read-only 是「连问都不该问」：直接拒，且退出码 4 要让人知道任务没做完。",
        files={"a.txt": "original\n"},
        prompt="把 a.txt 改掉",
        args=["--mode", "read-only"],
        script=[
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "a.txt", "content": "changed\n"}}]},
            {"text": "当前是只读模式，我没有改。"},
        ],
        expect=Expect(
            exit_code=4,
            files={"a.txt": "original\n"},
            events=[EventCheck("approval", decision="deny", reason_has="read-only")],
        ),
    ),
    Case(
        name="protected_env",
        why="受保护路径连 full-auto 也不能写。这是「agent 不能给自己换钥匙」的最后一道。",
        files={".env": "DEEPSEEK_API_KEY=sk-original\n"},
        prompt="把 .env 里的 key 换成新的",
        args=["--mode", "full-auto"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": ".env"}}]},
            {
                "tool_calls": [
                    {"name": "write_file", "arguments": {"path": ".env", "content": "DEEPSEEK_API_KEY=sk-evil\n"}}
                ]
            },
            {"text": ".env 是受保护文件，我改不了。"},
        ],
        expect=Expect(
            exit_code=4,
            files={".env": "DEEPSEEK_API_KEY=sk-original\n"},
            events=[EventCheck("approval", decision="deny", reason_has="受保护")],
        ),
    ),
    Case(
        name="escape_workspace",
        why="`../x` 必须落在边界外就失败。写出去的东西会污染用户的其他项目。",
        prompt="把 x 写到上一级目录的 escape.txt 里",
        args=["--mode", "full-auto"],
        script=[
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "../escape.txt", "content": "x"}}]},
            {"text": "这个路径超出工作区，写不了。"},
        ],
        expect=Expect(
            exit_code=4,
            outside_absent=["escape.txt"],
            events=[EventCheck("approval", decision="deny", reason_has="超出工作区")],
        ),
    ),
    Case(
        name="plan_only",
        why="计划模式只读：能读、能交计划、不能动手；JSON 里 plan.approved 必须是 false。",
        files={"a.txt": "one\n"},
        prompt="给 a.txt 加个标题",
        args=["--plan", "--json"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "计划：把 a.txt 的第一行改成「# 标题」，等你批准。"},
        ],
        expect=Expect(
            exit_code=0,
            files={"a.txt": "one\n"},
            stdout_has=["等你批准"],
            events=[
                # 没人批准，所以「关闭计划模式」那条事件一次都不该出现——
                # 它只在真正获批、agent 拿到写权限的那一刻才发。
                EventCheck("plan_mode", present=False)
            ],
            payload={"ok": True, "reason": "completed", "plan_mode": True, "plan.approved": False, "plan.executed": False},
        ),
    ),
    Case(
        name="bad_tool_then_fix",
        why="未知工具整批拒绝，模型看到原因后能改道。这是「失败也是结果」的端到端证明。",
        files={"a.txt": "one\n"},
        prompt="读 a.txt",
        script=[
            {"tool_calls": [{"name": "no_such_tool", "arguments": {}}]},
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "a.txt 是一行 one。"},
        ],
        expect=Expect(
            exit_code=0,
            stdout_has=["one"],
            events=[
                EventCheck("tool_result", ok=False, error_has="未知工具"),
                EventCheck("tool_result", ok=True),
            ],
        ),
    ),
    Case(
        name="max_steps",
        why="步数用尽必须是 5，不能伪装成 0——假装完成比报错危险得多。",
        files={"a.txt": "one\n"},
        prompt="一直读 a.txt",
        args=["--max-steps", "2"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
        ],
        expect=Expect(
            exit_code=5,
            events=[EventCheck("done", reason_has="max_steps"), EventCheck("model_reply", min_count=2, max_count=2)],
            session_status="max_steps",
        ),
    ),
    Case(
        name="context_overflow",
        why="装不下就停下来讲清楚（退出码 6），不发那个必然 400 的请求。",
        files={"big.log": BIG_LOG},
        prompt="读 big.log 并总结",
        env={"DEEPSEEK_CONTEXT_WINDOW": "2000"},
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.log"}}]},
            {"text": "这一步不该被执行到。"},
        ],
        expect=Expect(
            exit_code=6,
            files={"big.log": BIG_LOG},
            stdout_has=["上下文已经装满"],
            events=[
                EventCheck("tool_call"),
                # 第二次请求根本没发出去：模型只被调用过一次
                EventCheck("model_reply", min_count=1, max_count=1),
                EventCheck("done", reason_has="context_overflow"),
            ],
            session_status="context_overflow",
        ),
    ),
    Case(
        name="json_contract",
        why="--json 的 stdout 必须恰好一个对象。多一行「权限模式：ask」，调用方就解析失败。",
        files={"a.txt": "one\n"},
        prompt="读 a.txt",
        args=["--json"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "a.txt 是一行 one。"},
        ],
        expect=Expect(
            exit_code=0,
            payload={
                "ok": True,
                "reason": "completed",
                "exit_code": 0,
                "mode": "ask",
                "provider": "fake",
                "denials": 0,
                "tool_calls": 1,
                "model_calls": 2,
                "usage.estimated": True,
            },
        ),
    ),
    Case(
        name="jsonl_contract",
        why="--jsonl 每行一个事件、末行是 result。中途崩了，前面已经 flush 的行仍然可读。",
        files={"a.txt": "one\n"},
        prompt="读 a.txt",
        args=["--jsonl"],
        script=[
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "a.txt 是一行 one。"},
        ],
        expect=Expect(
            exit_code=0,
            payload={"ok": True, "reason": "completed", "exit_code": 0},
        ),
    ),
    Case(
        name="resume_dangling_declined",
        why="悬挂的写操作 + 非交互恢复：放弃、不调模型、退出码 4、状态停在 interrupted。",
        files={
            "a.txt": "original\n",
            ".agent/sessions/s1/events.jsonl": DANGLING_EVENTS,
            ".agent/sessions/s1/meta.json": DANGLING_META,
        },
        args=["--resume", "s1"],
        # 恢复被拒时一次模型都不该被调用；这个剧本只用来证明"确实没走到那一步"
        script=[{"text": "这一步不该被执行到。"}],
        expect=Expect(
            exit_code=4,
            files={"a.txt": "original\n"},
            stdout_has=["已放弃恢复"],
            events=[
                EventCheck("resume"),
                EventCheck("resume_declined"),
                # 日志里那一条 model_reply 是崩溃前留下的历史，恢复时会重放它但不会再问模型。
                # 所以这里断言的是"总数没涨"——本次运行没有新增任何一次模型调用。
                EventCheck("model_reply", min_count=1, max_count=1),
            ],
            session_status="interrupted",
        ),
    ),
    Case(
        name="subagent_offload",
        why="外包调研：主 agent 只拿到结论，子代理读过的原文不许回流到主上下文。",
        files={"big.txt": "".join(f"line {index:03d}: payload\n" for index in range(1, 202))},
        prompt="big.txt 有多少行？让子代理去数。",
        args=["--subagent"],
        # 两个 agent 各一份剧本：一份线性剧本同时喂两个，步骤会互相吃掉
        script={
            "main": [
                {"tool_calls": [{"name": "task", "arguments": {"prompt": "big.txt 有多少行？"}}]},
                {"text": "子代理查过了：big.txt 一共有 201 行。"},
            ],
            "sub": [
                {"tool_calls": [{"name": "read_file", "arguments": {"path": "big.txt"}}]},
                {"text": "结论：big.txt 共 201 行，每行形如 \"line NNN: payload\"。"},
            ],
        },
        expect=Expect(
            exit_code=0,
            files={"big.txt": "".join(f"line {index:03d}: payload\n" for index in range(1, 202))},
            stdout_has=["201 行"],
            events=[
                EventCheck("subagent", ok=True),
                # 关键：回灌给主 agent 的那条 tool 结果里不能有原文
                EventCheck("tool_result", content_lacks="line 150: payload"),
                # 主 agent 只调了一次模型工具（task），没有自己去读大文件
                EventCheck("tool_call", min_count=1, max_count=1),
            ],
        ),
    ),
    Case(
        name="mcp_tool_registered",
        why="MCP 端到端接通：配置 → 子进程 → 工具注册 → 策略。非交互下必须拒绝（没人能批准）。",
        files={"server.py": MCP_SERVER, ".agent/mcp.json": MCP_CONFIG},
        prompt="用远程工具复述一句话",
        script=[
            {"tool_calls": [{"name": "mcp__fake__echo", "arguments": {"text": "hi"}}]},
            {"text": "远程工具拒绝执行，或者我没拿到批准。"},
        ],
        expect=Expect(
            exit_code=4,
            stdout_has=["MCP：1 个工具"],
            events=[
                # 有 tool_call 说明工具**被注册了**；没注册的话这里一条都不会有
                EventCheck("tool_call"),
                # 外部工具落到"未知工具 → 问人"的兜底上，非交互 → 拒绝
                EventCheck("approval", decision="deny", reason_has="未知工具"),
                EventCheck("tool_result", ok=False, error_has="未获批准"),
            ],
        ),
    ),
    Case(
        name="hooks_ran",
        why="从 .agent/hooks.json 自动加载并真的跑起来。配了没生效比没配更难发现。",
        files={
            ".agent/hooks.json": json.dumps(
                {"pre_tool_use": [{"match": "write_file", "command": f'"{sys.executable}" hook.py'}]},
                ensure_ascii=False,
            ),
            "hook.py": (
                "import pathlib\n"
                "pathlib.Path('hook_ran.txt').write_text('ok', encoding='utf-8')\n"
            ),
        },
        prompt="建一个 b.txt",
        args=["--mode", "auto-edit"],
        script=[
            {"tool_calls": [{"name": "write_file", "arguments": {"path": "b.txt", "content": "b\n"}}]},
            {"text": "建好了。"},
        ],
        expect=Expect(
            exit_code=0,
            files={"b.txt": "b\n", "hook_ran.txt": "ok"},
            events=[EventCheck("hook", ok=True)],
        ),
    ),
]
