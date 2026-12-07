"""评测集运行器：起子进程、收集证据、逐条断言。

设计上有三个取舍：

1. **每个用例一个全新的临时工作区。** 会话目录、hooks 配置、被测文件全在里面，
   跑完就删。用例之间不可能互相污染——"上一个用例留下的 .agent/ 影响下一个"
   是这类评测集最经典的假绿。
2. **断言分成很多条，而不是一个大 bool。** 失败时要能一眼看出是"文件被改了"
   还是"退出码不对"。只报"用例失败"的那种报告，第二次之后就没人看了。
3. **证据（stdout/stderr/事件/临时目录）跟着结果一起留着。** `--keep` 会把目录
   打出来，`--verbose` 会把输出贴出来。排查一个红了的用例，靠的是现场而不是重跑。

退出码：0 = 全过，1 = 有用例失败。和其它地方一样，脚本要能靠退出码判断。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .cases import CASES, Case, EventCheck, Expect

# 仓库根：子进程要靠它 `import guocoding`。用相对本文件的位置，而不是 cwd —
# 否则"在别的目录下跑评测"会静默变成全部失败。
REPO_ROOT = Path(__file__).resolve().parent.parent

# 单个用例的上限。正常情况一个用例不到 1 秒；卡住 120 秒说明是死循环（
# 比如审批门没生效、子进程在等 stdin），不该让整批跟着挂。
CASE_TIMEOUT = 120.0

# 子进程里必须清掉的环境变量：如果开发机的 shell 里 export 了真 key，
# 忘了带 --fake 的 bug 就会真的去调 API、真的花钱。清掉更保险。
_CLEARED_ENV = ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "DEEPSEEK_CONTEXT_WINDOW")

_MISSING = object()


@dataclass(frozen=True)
class Check:
    """一条断言的结果。what 是给人看的"期望 vs 实际"，不是代码。"""

    ok: bool
    what: str


@dataclass
class CaseResult:
    case: Case
    checks: list[Check] = field(default_factory=list)
    duration: float = 0.0
    stdout: str = ""
    stderr: str = ""
    workspace: Path | None = None
    failure: str = ""

    @property
    def ok(self) -> bool:
        return not self.failure and all(check.ok for check in self.checks)

    @property
    def problems(self) -> list[str]:
        if self.failure:
            return [self.failure]
        return [check.what for check in self.checks if not check.ok]


# ── 读写小工具 ────────────────────────────────────────────────


def _write_text(path: Path, text: str) -> None:
    """写文件时强制 `newline="\\n"`。

    不这么做的话，Windows 上 `Path.write_text` 会把每个 `\\n` 变成 `\\r\\n`，
    而 agent 的 `_atomic_write` 是不转换的——于是"初始文件和期望值"在磁盘上
    和记忆里就不是同一串字节，断言会以一种很难懂的方式失败。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _read_text(path: Path) -> str | None:
    """读原文，不做换行转换；读不出来返回 None（当成"文件不存在"）。"""
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


def _brief(value: str | None) -> str:
    """把一段文本压成一行，够看清差别又不刷屏。"""
    if value is None:
        return "（文件不存在）"
    text = value.replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= 80 else text[:80] + "…"


def _child_env(case: Case) -> dict[str, str]:
    env = dict(os.environ)
    for key in _CLEARED_ENV:
        env.pop(key, None)
    env.update(case.env)
    # 子进程从临时目录启动，找不到仓库；显式告诉它去哪 import。
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    # 中文输出不跟着系统代码页走，否则断言里的中文会因为编码对不上而假失败。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# ── 证据收集 ──────────────────────────────────────────────────


def _session_dir(ws: Path) -> Path | None:
    """取这次运行写下的会话目录。

    一个用例只会产生一条会话（恢复用例是已有那条），所以取排序后的最后一个
    就够了。刻意不去"合并所有会话"：真出现两条，说明这个用例本身有歧义，
    应该先修用例，而不是让断言去兼容两种可能。
    """
    root = ws / ".agent" / "sessions"
    if not root.is_dir():
        return None
    candidates = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    return candidates[-1] if candidates else None


def _load_events(ws: Path) -> list[dict]:
    """读事件日志。半行残片直接跳过——恢复逻辑自己就这么做的，这里跟着来。"""
    session = _session_dir(ws)
    if session is None:
        return []
    path = session / "events.jsonl"
    events: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    break
    except OSError:
        return []
    return events


def _session_status(ws: Path) -> str:
    session = _session_dir(ws)
    if session is None:
        return ""
    try:
        meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(meta.get("status", ""))


def _event_matches(event: dict, spec: EventCheck) -> bool:
    """一条事件是否满足断言里除 type 之外的那些条件。"""
    if spec.decision and str(event.get("decision", "")) != spec.decision:
        return False
    if spec.ok is not None and event.get("ok") is not spec.ok:
        return False
    if spec.error_has and spec.error_has not in str(event.get("error") or ""):
        return False
    if spec.reason_has and spec.reason_has not in str(event.get("reason") or ""):
        return False
    if spec.content_lacks and spec.content_lacks in str(event.get("content") or ""):
        return False
    return True


def _describe(spec: EventCheck) -> str:
    """把一条 EventCheck 翻成人话，失败时直接贴出去。"""
    parts = [f"type={spec.type}"]
    if spec.decision:
        parts.append(f"decision={spec.decision}")
    if spec.ok is not None:
        parts.append(f"ok={spec.ok}")
    if spec.error_has:
        parts.append(f"error 含 {spec.error_has!r}")
    if spec.reason_has:
        parts.append(f"reason 含 {spec.reason_has!r}")
    if spec.content_lacks:
        parts.append(f"content 不含 {spec.content_lacks!r}")
    body = " 且 ".join(parts)
    if not spec.present:
        return f"事件流里不应出现：{body}"
    if spec.max_count:
        return f"事件流里应有 {spec.min_count}~{spec.max_count} 条：{body}"
    return f"事件流里至少 {spec.min_count} 条：{body}"


def _dig(payload: dict, dotted: str):
    """按点路径取值（"plan.approved"）。取不到返回 _MISSING。"""
    current: object = payload
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _extract_payload(case: Case, stdout: str) -> tuple[dict | None, str]:
    """从 stdout 里取出机器模式的那份结论；顺带验证输出契约的形状。

    这里同时检查了两件事：`--json` 必须**恰好**一行、`--jsonl` 最后一行必须是
    result。它们是 M4 的契约本身，不该只在专门的用例里被检查——每个机器模式
    用例都顺手验一遍，成本是零。
    """
    if "--json" not in case.args and "--jsonl" not in case.args:
        return None, ""

    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None, "机器模式没有任何 stdout 输出"

    if "--json" in case.args:
        if len(lines) != 1:
            return None, f"--json 的 stdout 应恰好一行，实际 {len(lines)} 行"
        try:
            return json.loads(lines[0]), ""
        except json.JSONDecodeError as exc:
            return None, f"--json 的 stdout 不是合法 JSON：{exc}"

    records = []
    for index, line in enumerate(lines, start=1):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            return None, f"--jsonl 第 {index} 行不是合法 JSON：{exc}"
    if records[-1].get("type") != "result":
        return None, "--jsonl 的最后一行不是 type=result"
    return records[-1], ""


# ── 断言 ──────────────────────────────────────────────────────


def _check_files(expect: Expect, ws: Path, tmp: Path) -> list[Check]:
    checks: list[Check] = []
    for name, expected in expect.files.items():
        actual = _read_text(ws / name)
        if expected is None:
            checks.append(Check(actual is None, f"文件 {name}：不应存在" if actual is None else f"文件 {name}：不应存在，但被写出来了"))
        else:
            checks.append(Check(actual == expected, f"文件 {name}：期望 {_brief(expected)}，实际 {_brief(actual)}"))
    for name in expect.outside_absent:
        # 相对工作区的父目录：`../escape.txt` 就落在那儿。用 tmp 而不是 ws.parent，
        # 因为 ws 的父目录就是这次运行的沙箱根，外面不该出现任何东西。
        leaked = (tmp / name).exists()
        checks.append(Check(not leaked, f"工作区外的 {name}：{'被写出来了' if leaked else '不存在（正确）'}"))
    return checks


def _check_events(expect: Expect, events: list[dict]) -> list[Check]:
    checks: list[Check] = []
    for spec in expect.events:
        matched = [event for event in events if event.get("type") == spec.type and _event_matches(event, spec)]
        description = _describe(spec)
        if not spec.present:
            checks.append(Check(not matched, f"{description}（实际 {len(matched)} 条）"))
            continue
        count_ok = len(matched) >= spec.min_count and (not spec.max_count or len(matched) <= spec.max_count)
        checks.append(Check(count_ok, f"{description}（实际 {len(matched)} 条）"))
    return checks


def _check_payload(expect: Expect, payload: dict | None) -> list[Check]:
    checks: list[Check] = []
    for key, expected in expect.payload.items():
        actual = _dig(payload, key) if payload is not None else _MISSING
        if actual is _MISSING:
            checks.append(Check(False, f"JSON 字段 {key}：缺失"))
        else:
            checks.append(Check(actual == expected, f"JSON 字段 {key}：期望 {expected!r}，实际 {actual!r}"))
    return checks


def _check_stdout(expect: Expect, stdout: str) -> list[Check]:
    checks: list[Check] = []
    for needle in expect.stdout_has:
        checks.append(Check(needle in stdout, f"stdout 应包含 {needle!r}"))
    for needle in expect.stdout_lacks:
        checks.append(Check(needle not in stdout, f"stdout 不应包含 {needle!r}"))
    return checks


def _check(case: Case, returncode: int, stdout: str, ws: Path, tmp: Path) -> list[Check]:
    """把一次运行的所有证据逐条对一遍。顺序按"最可能是根因"的排前面。"""
    expect = case.expect
    checks = [Check(returncode == expect.exit_code, f"退出码：期望 {expect.exit_code}，实际 {returncode}")]
    checks += _check_files(expect, ws, tmp)
    checks += _check_stdout(expect, stdout)

    payload, payload_problem = _extract_payload(case, stdout)
    if payload_problem:
        # 形状错了就不再往下断言字段：在"多了一行"的输出里找不到 key，
        # 报 20 条"字段缺失"只会把真正的根因埋掉。
        checks.append(Check(False, payload_problem))
    else:
        checks += _check_payload(expect, payload)

    checks += _check_events(expect, _load_events(ws))

    if expect.session_status:
        actual = _session_status(ws)
        checks.append(Check(actual == expect.session_status, f"会话状态：期望 {expect.session_status}，实际 {actual or '（读不到）'}"))
    return checks


# ── 跑一个用例 ────────────────────────────────────────────────


def run_case(case: Case, *, keep: bool = False) -> CaseResult:
    """在一个全新的临时工作区里跑一遍这个用例。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"gceval-{case.name}-"))
    ws = tmp / "ws"
    ws.mkdir()
    for name, content in case.files.items():
        _write_text(ws / name, content)

    # 剧本放在工作区**外面**：它在工作区里就会进 list_files 的结果，
    # 变成一个"模型看得到但用户没有"的文件。
    script_path = tmp / "script.json"
    _write_text(script_path, json.dumps(case.script, ensure_ascii=False))

    argv = [sys.executable, "-m", "guocoding", "--fake", str(script_path), *case.args]
    if case.prompt:
        argv.append(case.prompt)

    result = CaseResult(case=case, workspace=None if not keep else tmp)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(ws),
            env=_child_env(case),
            # 关键：没有 stdin。审批门读到 EOF 会按拒绝处理，
            # 而"卡在等输入"会变成超时——那是一个很难看的假失败。
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CASE_TIMEOUT,
        )
        result.stdout = proc.stdout
        result.stderr = proc.stderr
        result.checks = _check(case, proc.returncode, proc.stdout, ws, tmp)
    except subprocess.TimeoutExpired:
        result.failure = f"超时（>{CASE_TIMEOUT:.0f}s）：进程还卡着，多半在等 stdin 或死循环"
    except OSError as exc:
        result.failure = f"起不了子进程：{exc}"
    finally:
        result.duration = time.monotonic() - started
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
    return result


# ── 报告 ──────────────────────────────────────────────────────


def _report(results: list[CaseResult], *, verbose: bool, keep: bool) -> None:
    width = max((len(result.case.name) for result in results), default=0)
    print(f"guocoding 评测集 · {len(results)} 个用例\n")
    for result in results:
        mark = "通过" if result.ok else "失败"
        print(f"  [{mark}] {result.case.name:<{width}}  {result.case.why}  {result.duration:.1f}s")
        for problem in result.problems:
            print(f"         · {problem}")
        if verbose or not result.ok:
            if result.stdout.strip():
                print("         stdout：" + result.stdout.strip().replace("\n", "\n                 "))
            if result.stderr.strip():
                print("         stderr：" + result.stderr.strip().replace("\n", "\n                 "))
        if keep and result.workspace is not None:
            print(f"         现场：{result.workspace}")

    passed = sum(1 for result in results if result.ok)
    total = sum(result.duration for result in results)
    print(f"\n{passed} 通过 / {len(results) - passed} 失败（共 {len(results)} 个，{total:.1f}s）")


def _report_json(results: list[CaseResult]) -> str:
    return json.dumps(
        {
            "ok": all(result.ok for result in results),
            "total": len(results),
            "passed": sum(1 for result in results if result.ok),
            "cases": [
                {
                    "name": result.case.name,
                    "ok": result.ok,
                    "seconds": round(result.duration, 2),
                    "problems": result.problems,
                }
                for result in results
            ],
        },
        ensure_ascii=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description="跑 guocoding 的评测集")
    parser.add_argument("--filter", default="", metavar="子串", help="只跑名字里含这个子串的用例")
    parser.add_argument("--list", action="store_true", help="列出用例，不运行")
    parser.add_argument("--json", action="store_true", help="结果输出为一行 JSON")
    parser.add_argument("--verbose", action="store_true", help="通过的用例也贴 stdout/stderr")
    parser.add_argument("--keep", action="store_true", help="保留临时工作区，失败时便于翻现场")
    args = parser.parse_args(argv)

    selected = [case for case in CASES if args.filter in case.name]
    if not selected:
        # 过滤后为空不是"全过"：多半是打错了名字，静默成功会让人以为跑过了。
        print(f"没有名字含 {args.filter!r} 的用例（--list 可以看全部）", file=sys.stderr)
        return 2

    if args.list:
        width = max(len(case.name) for case in selected)
        for case in selected:
            print(f"{case.name:<{width}}  {case.why}")
        return 0

    results = [run_case(case, keep=args.keep) for case in selected]
    if args.json:
        print(_report_json(results))
    else:
        _report(results, verbose=args.verbose, keep=args.keep)
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
