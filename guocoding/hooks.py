"""工具执行前后的外部钩子（FR-18）。

存在的理由：agent 能改文件，但它不知道这个项目"改完文件之后要做什么"——
跑 formatter、跑 lint、发通知、记审计。这些事每个项目都不一样，写死在
agent 里既做不全也做不对；交给用户在配置里声明，才是合适的位置。

## 三条硬约定

1. **失败不阻断**（fail-open）。hook 崩了、超时了、配错了，原调用照常继续。
   FR-18 明确要求"hook 崩溃时原调用继续，日志有记录"。
   这不是妥协，是定位：hook 是**便利设施**，不是安全边界。把它当门禁用的
   后果是——某天你的 lint 脚本因为少装一个依赖退出 1，整个 agent 突然
   什么都不能写，而且报错在 hook 里，看不出根因。
2. **参数走 stdin，不做字符串替换。** 绝不支持 `command: "black {path}"` 这种
   模板。`{path}` 是**模型**给的值，把它拼进命令行等于让模型有机会写
   `a.txt; rm -rf /`——而这个命令是拿用户的 shell 权限跑的。改成把调用信息
   以 JSON 从 stdin 喂给 hook，注入面直接消失。
3. **hook 的输出不回流给模型。** 它是给用户和日志看的。回流会带来一个新问题：
   hook 的输出体积不受控（一次 lint 可能吐 200 行），而模型上下文是有限的。
   要让它进上下文，就变成"上下文预算"该管的事，不该从这里偷偷开口子。

## 配置

放在工作区的 `.agent/hooks.json`（agent 自己写不了：`.agent/` 是受保护路径，
这也是选它的原因——hook 的配置不该由被 hook 的一方修改）：

    {
      "pre_tool_use":  [{"match": "write_file", "command": "python tools/snapshot.py"}],
      "post_tool_use": [{"match": "*", "command": "python tools/fmt.py", "timeout": 5}]
    }

`match` 是工具名或 `"*"`；`timeout` 是单条 hook 的秒数（默认 10）。
写错的地方不会静默丢掉：`load_hooks()` 会带着一句人话回来，由 CLI 打到 stderr。
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .tools import kill_tree, split_command

# 两个钩子点。名字和 FR-18 一致，不另起中文别名：
# 用户查文档、看别人的配置时用的是同一套词。
PRE = "pre_tool_use"
POST = "post_tool_use"
PHASES = (PRE, POST)

# 配置位置固定，不给"从任意路径加载"的开关（CLI 的 --hooks 例外，见 __main__）。
# 一个能指向任意文件的默认加载器，等于让模型有机会改某个它写得到的地方来影响自己。
CONFIG_REL = Path(".agent") / "hooks.json"

DEFAULT_TIMEOUT = 10.0
# 单条 hook 输出留多少字符进日志。够看清"哪一行报错"，又不会让事件日志
# 因为 lint 跑一次就膨胀几十 KB。
OUTPUT_CAP = 2000


@dataclass(frozen=True)
class HookSpec:
    """一条 hook：在哪个阶段、对哪个工具、跑什么命令。"""

    phase: str
    match: str
    command: str
    timeout: float = DEFAULT_TIMEOUT

    def applies_to(self, tool_name: str) -> bool:
        """`*` 表示所有工具。故意不支持正则：
        正则的匹配范围很难一眼看懂，而配错一个 hook 的代价是它悄悄不生效。"""
        return self.match in ("*", tool_name)


def load_hooks(root: Path, path: Path | None = None) -> tuple[list[HookSpec], list[str]]:
    """读取配置，返回 (hooks, 告警)。

    文件不存在是正常情况（大多数人不会配 hook），静默返回空列表。
    文件存在但读不通/写错了，则必须告警：用户明明写了配置却没生效，
    比"没配"更难发现——他会以为 formatter 跑过了。
    """
    target = path or (root / CONFIG_REL)
    if not target.exists():
        return [], []

    warnings: list[str] = []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        return [], [f"hooks 配置读不出来（{target}）：{exc}"]
    except json.JSONDecodeError as exc:
        # 解析失败一律当作"没有 hook"：带着半个配置跑，比一条都不跑更难解释。
        return [], [f"hooks 配置不是合法 JSON（{target}）：第 {exc.lineno} 行 {exc.msg}"]

    if not isinstance(raw, dict):
        return [], [f"hooks 配置的顶层必须是对象（{target}）"]

    specs: list[HookSpec] = []
    for phase in raw:
        if phase not in PHASES:
            # 常见笔误：写成 "preToolUse"。不报错的话它会永久静默失效。
            warnings.append(f"hooks 里有无法识别的阶段 {phase!r}（可用：{'、'.join(PHASES)}）")

    for phase in PHASES:
        entries = raw.get(phase, [])
        if not isinstance(entries, list):
            warnings.append(f"hooks.{phase} 必须是数组")
            continue
        for index, entry in enumerate(entries):
            spec, problem = _parse_one(phase, index, entry)
            if spec is None:
                warnings.append(problem)
            else:
                specs.append(spec)

    return specs, warnings


def _parse_one(phase: str, index: int, entry: object) -> tuple[HookSpec | None, str]:
    """解析单条配置。返回值二选一：合法的 spec，或者一句能定位到条目的告警。"""
    where = f"hooks.{phase}[{index}]"
    if not isinstance(entry, dict):
        return None, f"{where} 必须是对象"
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, f"{where} 缺少 command"
    match = entry.get("match", "*")
    if not isinstance(match, str) or not match:
        return None, f"{where}.match 必须是非空字符串"
    timeout = entry.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        # 0 或负数在这里会变成"立刻超时"，表现得像 hook 从没跑过
        return None, f"{where}.timeout 必须是正数（秒）"
    return HookSpec(phase=phase, match=match, command=command.strip(), timeout=float(timeout)), ""


def run_hooks(
    specs: list[HookSpec],
    phase: str,
    *,
    root: Path,
    tool: str,
    arguments: dict,
    result: dict | None = None,
) -> list[dict]:
    """跑某个阶段的全部匹配 hook，返回每条的执行记录（给事件日志用）。

    永远不抛异常：hook 的问题只能变成一条记录，不能变成 agent 的故障。
    `result` 只在 POST 阶段给，而且只给摘要（ok/error/截断后的 output）——
    把 16KB 工具输出原样塞给 hook 的 stdin，会让人写 hook 时莫名其妙地慢。
    """
    records: list[dict] = []
    for spec in specs:
        if spec.phase != phase or not spec.applies_to(tool):
            continue
        records.append(_run_one(spec, root=root, tool=tool, arguments=arguments, result=result))
    return records


def _run_one(
    spec: HookSpec, *, root: Path, tool: str, arguments: dict, result: dict | None
) -> dict:
    payload: dict = {"phase": spec.phase, "tool": tool, "arguments": arguments}
    if result is not None:
        payload["result"] = {
            "ok": result.get("ok"),
            "error": result.get("error", ""),
            "output": (result.get("output") or "")[:OUTPUT_CAP],
        }

    argv = split_command(spec.command)
    record = {"phase": spec.phase, "command": spec.command, "ok": False, "exit_code": None}
    if not argv:
        record["error"] = "命令为空"
        return record

    extra: dict = {}
    if os.name == "nt":
        # 和 run_shell 一样独立进程组：超时才有整组可杀。
        extra["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        extra["start_new_session"] = True

    try:
        process = subprocess.Popen(
            argv,
            cwd=str(root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            **extra,
        )
    except (FileNotFoundError, OSError) as exc:
        # 没装这个工具、路径写错：报出来，但原调用继续（fail-open）
        record["error"] = f"hook 启动失败：{argv[0]}（{exc}）"
        return record

    timed_out = False
    try:
        output, _ = process.communicate(json.dumps(payload, ensure_ascii=False), timeout=spec.timeout)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        # 杀完再收一次：卡住之前已经吐出来的那几行往往正是原因
        output, _ = process.communicate()
        timed_out = True

    text = output or ""
    record.update(
        {
            "ok": (not timed_out) and process.returncode == 0,
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "chars": len(text),
            "output": text[:OUTPUT_CAP],
        }
    )
    if timed_out:
        record["error"] = f"hook 超时（超过 {spec.timeout:g} 秒），已终止进程树"
    return record
