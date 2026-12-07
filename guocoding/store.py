"""会话存储（M2）：事件写 JSONL，崩溃后可恢复。

为什么用 JSONL 而不是 SQLite：
- 追加一行就是一个事件，崩溃最多丢最后半行，不需要事务；
- 纯文本能直接用编辑器打开看，学习阶段这点比性能重要得多。

为什么事件里要存工具的完整输出，而不只是"成功/失败了几个字符"：
恢复时要把 messages 一字不差地重建出来。只存摘要的话，重放出来的
上下文和崩溃前不是同一份，模型会基于残缺信息继续做——那比不恢复更危险。
所以 tool_result 事件里带 content（回灌给模型的那段 JSON 字符串）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

# 会话根目录，相对工作区。放项目里而不是用户目录，是为了能直接翻日志；
# .gitignore 里排掉，避免污染提交。
SESSION_ROOT = Path(".agent") / "sessions"

# 会话 id 允许的字符。拒绝路径分隔符和 ..，否则 --resume 就成了目录穿越。
_SESSION_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")

# 这些状态代表「这次运行已经有结论了」。其余（running）意味着进程没走到结尾，
# 可能是崩溃或强杀——恢复时据此判断"上次没跑完"。
TERMINAL_STATUSES = {"completed", "max_steps", "interrupted", "failed"}


class SessionError(RuntimeError):
    """会话相关的可预期失败（不存在、id 非法、目录写不进去）。

    继承 RuntimeError 是为了让 CLI 现有的 `except RuntimeError` 能一并收口，
    不需要为存储层再加一条异常分支。
    """


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_session_id() -> str:
    """时间 + 随机后缀。

    只用时间会在同一秒内两次启动时撞车；只用 uuid 又不好按时间排序翻日志。
    """
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def _validate_id(session_id: str) -> str:
    if not _SESSION_ID_RE.match(session_id or ""):
        raise SessionError(f"会话 id 不合法：{session_id!r}（只允许字母、数字、点、下划线和短横线）")
    return session_id


class Session:
    """一个会话：事件列表 + 磁盘上的 JSONL + meta。

    path 为 None 时是纯内存会话——库调用方和单元测试不需要在磁盘上留垃圾。
    """

    def __init__(self, path: Path | None, meta: dict, events: list[dict]):
        self.path = path
        self.meta = meta
        self.events = events
        self._handle = None
        if path is not None:
            try:
                # 追加模式：resume 时接着往后写，不覆盖旧事件
                self._handle = (path / "events.jsonl").open("a", encoding="utf-8", newline="\n")
            except OSError as exc:
                raise SessionError(f"打不开会话日志：{path / 'events.jsonl'}（{exc}）") from exc

    # ── 构造 ────────────────────────────────────────────────────
    @classmethod
    def memory(cls) -> "Session":
        """纯内存会话。loop 不传 session 时用它，行为和 M0 完全一致。"""
        return cls(None, {"id": "memory", "status": "running"}, [])

    @classmethod
    def create(cls, workspace: str | Path, model: str = "", session_id: str | None = None) -> "Session":
        """在工作区下新建一个会话目录。"""
        workspace = Path(workspace).resolve()
        root = workspace / SESSION_ROOT
        session_id = session_id or new_session_id()
        _validate_id(session_id)
        path = root / session_id
        try:
            path.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise SessionError(f"会话已存在：{session_id}（换个 id，或用 --resume 继续它）") from exc
        except OSError as exc:
            raise SessionError(f"建不了会话目录：{path}（{exc}）") from exc

        meta = {
            "id": session_id,
            "cwd": str(workspace),
            "created_at": _now(),
            "updated_at": _now(),
            "model": model,
            # 建的时候就是 running；正常结束会改成 completed/max_steps。
            # 如果进程被强杀，这里会永远停在 running——这正是恢复时要找的信号。
            "status": "running",
        }
        session = cls(path, meta, [])
        session._write_meta()
        return session

    @classmethod
    def load(cls, workspace: str | Path, session_id: str) -> "Session":
        """读回一个已存在的会话。session_id 为 "last" 时取最近一个。"""
        workspace = Path(workspace).resolve()
        root = workspace / SESSION_ROOT
        if session_id == "last":
            candidates = sorted((p.name for p in root.iterdir() if p.is_dir()), reverse=True) if root.is_dir() else []
            if not candidates:
                raise SessionError(f"找不到任何会话（目录：{root}）")
            session_id = candidates[0]
        _validate_id(session_id)

        path = root / session_id
        if not path.is_dir():
            raise SessionError(f"会话不存在：{session_id}（目录：{path}）")

        meta_path = path / "meta.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SessionError(f"meta.json 读不出来：{meta_path}（{exc}）") from exc
        meta.setdefault("id", session_id)
        meta.setdefault("cwd", str(workspace))
        meta.setdefault("status", "unknown")

        events = _read_events(path / "events.jsonl")
        return cls(path, meta, events)

    # ── 写 ──────────────────────────────────────────────────────
    def write(self, event_type: str, **fields) -> dict:
        """追加一条事件：进内存列表，同时立刻落盘并 flush。

        为什么每条都 flush：不 flush 的话，最后几条会留在缓冲区里，
        而进程崩溃时丢掉的恰好是最关键的那几条（崩溃前发生了什么）。
        代价是每条一次系统调用，本地学习项目完全可以接受。
        """
        event = {"seq": len(self.events) + 1, "type": event_type, "ts": round(time.time(), 3), **fields}
        self.events.append(event)
        if self._handle is not None:
            try:
                self._handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                self._handle.flush()
            except OSError as exc:
                # 日志写不进去不该中断任务本身：任务的价值大于日志的完整性。
                # 但要立刻让调用方知道，否则用户会以为"有记录"其实没有。
                raise SessionError(f"写会话日志失败：{self.path}（{exc}）") from exc
        return event

    def set_status(self, status: str) -> None:
        self.meta["status"] = status
        self.meta["updated_at"] = _now()
        self._write_meta()

    def update_meta(self, **fields) -> None:
        """改几个 meta 字段并落盘。

        为什么要有这个通用入口，而不是给每个字段写一个 set_xxx：
        meta 会继续往下长（模型、模式、工作区、提示词版本……），
        每个都配一个方法，等于把 Session 变成一个字段清单。
        原子性由 _write_meta 保证（临时文件 + replace）。

        纯内存会话也要改内存里的 meta（否则 `session.meta['mode']` 读不到），
        只是不落盘：它没有磁盘位置，写不了也不该报错——测试和库调用方用
        memory()，不该为了"记录模式"而被迫建目录。
        """
        self.meta.update(fields)
        self.meta["updated_at"] = _now()
        if self.path is None:
            return
        self._write_meta()

    def close(self, status: str | None = None) -> None:
        """收尾：更新状态、关文件。可以重复调用。"""
        if status:
            self.set_status(status)
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _write_meta(self) -> None:
        if self.path is None:
            return
        try:
            # 原子写：meta.json 半截会直接毁掉这个会话（读的时候 JSON 解析失败）
            tmp = self.path / "meta.json.tmp"
            tmp.write_text(json.dumps(self.meta, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path / "meta.json")
        except OSError as exc:
            raise SessionError(f"写 meta.json 失败：{self.path}（{exc}）") from exc

    # ── 读 ──────────────────────────────────────────────────────
    @property
    def id(self) -> str:
        return self.meta.get("id", "memory")

    @property
    def resumed(self) -> bool:
        return bool(self.events)

    @staticmethod
    def list_sessions(workspace: str | Path) -> list[dict]:
        """列出会话，最近的在前。只读 meta 和前几条事件，不加载全量。"""
        root = Path(workspace).resolve() / SESSION_ROOT
        if not root.is_dir():
            return []
        summaries: list[dict] = []
        for path in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
            meta = {}
            try:
                meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {"id": path.name, "status": "unknown"}
            prompt = ""
            try:
                with (path / "events.jsonl").open("r", encoding="utf-8") as handle:
                    for line in handle:
                        event = json.loads(line)
                        if event.get("type") == "user_message":
                            prompt = (event.get("text") or "").replace("\n", " ")[:40]
                            break
            except (OSError, json.JSONDecodeError):
                pass
            summaries.append({"id": meta.get("id", path.name), "status": meta.get("status", "unknown"), "created_at": meta.get("created_at", ""), "prompt": prompt})
        return summaries


def _read_events(path: Path) -> list[dict]:
    """读事件日志，容忍最后一行不完整。

    崩溃可能发生在 write() 的正中间，留下一行没有换行符的残片。
    这时不能整体失败：前面的事件全都有效，恢复的绝大部分价值就在那里。
    """
    if not path.exists():
        return []
    events: list[dict] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                # 残片之后不会再有完整事件（追加写），直接停
                break
    return events


def dangling_calls(events: list[dict]) -> list[dict]:
    """找出「请求过、但没有结果」的调用——崩溃点就在这里。

    判断依据只能是事件：有 tool_call 没有对应 tool_result。
    注意这批调用可能已经生效了（比如命令已经执行完，只是结果没来得及写），
    所以调用方绝不能自动重跑，必须当成「结果未知」。
    """
    calls = [event for event in events if event.get("type") == "tool_call"]
    finished = {event.get("id") for event in events if event.get("type") == "tool_result"}
    return [call for call in calls if call.get("id") not in finished]


def replay_messages(events: list[dict], system_prompt: str) -> list[dict]:
    """按事件重放，重建崩溃前那一刻的 messages。

    规则只有三条：
    - user_message  → 一条 user 消息
    - model_reply   → 有 tool_calls 就等结果出现时再一并写入（因为 assistant 消息
                      必须同时携带全部调用的 id 和参数，而参数在随后的 tool_call 事件里）
                      没有 tool_calls 就是终局回答，直接写入
    - tool_result   → 一条 tool 消息，content 原样取事件里存的字符串

    为什么 assistant 消息要"等一等"：OpenAI 协议要求 assistant 的 tool_calls
    和 tool 消息的 tool_call_id 严格配对。先写 assistant 再写 tool 是最自然的，
    但 assistant 里需要全部调用的参数，而那些参数分散在后面几条事件里。
    """
    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    pending: list[dict] = []
    reply_text = ""
    awaiting_flush = False  # 有一条带工具调用的 assistant 消息还没写进 messages

    def flush_assistant() -> None:
        nonlocal awaiting_flush
        if not awaiting_flush:
            return
        messages.append(
            {
                "role": "assistant",
                "content": reply_text or "",
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {"name": call["name"], "arguments": json.dumps(call.get("arguments", {}), ensure_ascii=False)},
                    }
                    for call in pending
                ],
            }
        )
        awaiting_flush = False

    for event in events:
        kind = event.get("type")
        if kind == "user_message":
            flush_assistant()
            messages.append({"role": "user", "content": event.get("text", "")})
        elif kind == "model_reply":
            reply_text = event.get("text", "") or ""
            pending = []
            awaiting_flush = bool(event.get("tool_calls"))
            if not awaiting_flush:
                messages.append({"role": "assistant", "content": reply_text})
        elif kind == "tool_call":
            pending.append(event)
        elif kind == "tool_result":
            flush_assistant()
            content = event.get("content")
            if content is None:
                # 兼容早期没有 content 字段的日志：用摘要兜底，至少结构不丢
                content = json.dumps(
                    {"ok": event.get("ok", False), "output": "", "error": event.get("error", ""), "truncated": event.get("truncated", False)},
                    ensure_ascii=False,
                )
            messages.append({"role": "tool", "tool_call_id": event.get("id"), "content": content})

    # 崩溃点如果整批调用都没有结果，上面永远不会触发 flush；
    # 这里补一次，否则后面追加的 tool 消息会成为"没有对应请求"的孤儿，API 直接 400。
    flush_assistant()
    return messages
