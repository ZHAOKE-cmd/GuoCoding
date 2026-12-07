"""崩溃恢复的硬验证：真的把进程杀掉，再看日志和悬挂调用。

为什么不用「手工构造半截日志」代替：
手工构造只能证明「读到半截日志时不崩」，证明不了「进程被杀的那一刻，
已经发生的事是否真的落到了磁盘上」。而后者正是 M2 的全部价值——
flush 少一次，丢掉的恰好是崩溃前那几条最需要看的事件。

所以这里起真子进程，用 TerminateProcess 硬杀（Windows 上等同 SIGKILL）：
不给它任何清理机会，模拟真崩溃。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from guocoding.loop import TurnLoop
from guocoding.providers import ModelReply, Provider
from guocoding.store import Session, dangling_calls

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 子进程剧本 1：不停写事件，等着被杀。每写一条都 flush，所以被杀前写下的
# 事件必须全部可读——这是对 store.write() 的直接检验。
CHILD_WRITER = """
import sys, time
from guocoding.store import Session
session = Session.create(sys.argv[1])
sys.stdout.write("ready\\n")
sys.stdout.flush()
i = 0
while True:
    session.write("user_message", text="n=%d" % i)
    i += 1
    time.sleep(0.005)
"""

# 子进程剧本 2：发起一个慢命令，然后在命令执行中间被硬杀。
# 这样会留下「有 tool_call、没有 tool_result」的现场——真实崩溃的样子。
# 关键点：approver 恒 True，命令本身 sleep 2 秒，杀掉父进程时它还没结束。
CHILD_HANGING = """
import sys
from guocoding.loop import TurnLoop
from guocoding.providers import FakeProvider
from guocoding.store import Session

workspace = sys.argv[1]
command = '"%s" -c "import time; time.sleep(2)"' % sys.executable
script = [{"tool_calls": [{"name": "run_shell", "arguments": {"command": command, "timeout": 30}}]}]
session = Session.create(workspace)
loop = TurnLoop(
    FakeProvider(script),
    workspace=workspace,
    approver=lambda call: True,
    session=session,
)
loop.run("跑一个很慢的命令")
"""


class _Recorder(Provider):
    """记下被调用次数的 provider：用来证明「确认被拒时模型一次都没被叫」。"""

    def __init__(self, replies: list[ModelReply]):
        self._replies = list(replies)
        self.calls = 0
        self.seen: list[list[dict]] = []

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        self.calls += 1
        self.seen.append([dict(message) for message in messages])
        return self._replies.pop(0)


def _wait_for(predicate, timeout: float = 15.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class HardKillTestCase(unittest.TestCase):
    """真杀进程，看落盘的东西还站不站得住。"""

    def setUp(self) -> None:
        # 不用 TemporaryDirectory：被杀的进程留下孤儿（sleep 的子进程），
        # 它的 cwd 还在这个目录里，Windows 上 rmtree 会失败。
        self.workspace = Path(tempfile.mkdtemp(prefix="gc-crash-"))
        self.log = self.workspace / ".agent" / "sessions"

    def tearDown(self) -> None:
        shutil.rmtree(self.workspace, ignore_errors=True)

    def _spawn(self, code: str) -> subprocess.Popen:
        # cwd 用项目根：子进程要 import guocoding；工作区靠 argv 传，两者分开
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(self.workspace)],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.addCleanup(self._stop, child)
        return child

    @staticmethod
    def _stop(child: subprocess.Popen) -> None:
        """杀干净并关管道。可以重复调用（显式杀一次 + 清理时再杀一次）。"""
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()

    def _event_file(self) -> Path | None:
        sessions = sorted(self.log.iterdir()) if self.log.is_dir() else []
        return sessions[0] / "events.jsonl" if sessions else None

    def test_hard_kill_keeps_every_flushed_event(self) -> None:
        """硬杀之后：每一条已 flush 的事件都必须完整可解析，seq 连续。"""
        child = self._spawn(CHILD_WRITER)
        self.assertEqual(child.stdout.readline().strip(), "ready")

        # 等它写够一定量，避免「刚启动就被杀」这种没有意义的样本。
        # 注意每次都要重新取路径：会话目录是子进程建的，第一次取值时还不存在。
        self.assertTrue(
            _wait_for(lambda: (self._event_file() or Path()).is_file() and self._event_file().stat().st_size > 4000),
            "子进程没有写出足够的事件",
        )
        child.kill()  # TerminateProcess：不给任何清理机会
        child.wait(timeout=10)

        path = self._event_file()
        raw_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreater(len(raw_lines), 50)

        # 只有换行结尾的行才算完整；最后一截残片允许存在（崩溃可能打断一次 write）
        complete = [line for line in raw_lines if line.endswith("}")]
        events = [json.loads(line) for line in complete]
        self.assertEqual([event["seq"] for event in events], list(range(1, len(events) + 1)))

        # 再从磁盘读一遍：读出来的条数和磁盘上的完整行数必须对得上
        session = Session.load(self.workspace, path.parent.name)
        try:
            self.assertEqual(len(session.events), len(events))
            self.assertEqual(session.events[-1]["seq"], len(events))
        finally:
            session.close()

    def test_hard_kill_during_tool_leaves_dangling_call(self) -> None:
        """在命令执行中间被杀：留下悬挂调用，状态停在 running。"""
        child = self._spawn(CHILD_HANGING)

        self.assertTrue(
            _wait_for(lambda: (self._event_file() or Path()).is_file() and "tool_call" in self._event_file().read_text(encoding="utf-8")),
            "子进程没有走到工具调用",
        )
        child.kill()
        child.wait(timeout=10)

        path = self._event_file()
        session = Session.load(self.workspace, path.parent.name)
        try:
            pending = dangling_calls(session.events)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["name"], "run_shell")
            # 被杀 = 没有走到 set_status，所以状态永远停在 running：
            # 不需要锁文件或 pid 探测，光是这个值就够了
            self.assertEqual(session.meta["status"], "running")
            # 有请求、没有结果，正是「结果未知」的现场
            self.assertEqual([e["type"] for e in session.events].count("tool_result"), 0)
        finally:
            session.close()


class DanglingConfirmTestCase(unittest.TestCase):
    """恢复时的确认分支：问不问、拒了会怎样。"""

    def _session(self, tool_name: str = "run_shell", command: str = "rm a.txt") -> Session:
        # 手工造一份「请求已发出、结果没落盘」的会话。
        # 比起子进程快，而且能精确控制是哪一类工具、哪一条命令。
        session = Session.memory()
        session.write("user_message", text="删掉 a.txt")
        session.write("model_reply", step=1, text="", tool_calls=[tool_name])
        session.write(
            "tool_call",
            step=1,
            id="call_1",
            name=tool_name,
            arguments={"command": command} if tool_name == "run_shell" else {"path": "a.txt"},
        )
        return session

    def test_declined_never_calls_the_model(self) -> None:
        """用户说不继续：模型一次都不该被叫，也不该碰磁盘。"""
        session = self._session()
        provider = _Recorder([ModelReply(text="不该走到这里")])
        loop = TurnLoop(provider, session=session, dangling_confirmer=lambda calls: False)

        result = loop.run(None)

        self.assertEqual(result.reason, "resume_declined")
        self.assertEqual(provider.calls, 0)
        self.assertIn("结果未知", result.final_text)
        # 状态要落成 interrupted，否则下次一看还是 running，像又崩了一次
        self.assertEqual(session.meta["status"], "interrupted")
        self.assertEqual(session.events[-1]["type"], "done")
        self.assertEqual([e["type"] for e in session.events].count("resume_declined"), 1)

    def test_allowed_continues_and_model_sees_unknown_result(self) -> None:
        """说继续：模型必须看到「结果未知」，而不是「成功」或「失败」。"""
        session = self._session()
        provider = _Recorder([ModelReply(text="我先只读确认一下现状")])
        seen: list[list[dict]] = []

        def confirmer(calls: list[dict]) -> bool:
            seen.append(calls)
            return True

        loop = TurnLoop(provider, session=session, dangling_confirmer=confirmer)
        result = loop.run(None)

        self.assertEqual(result.reason, "completed")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0]["name"], "run_shell")

        tool_messages = [m for m in provider.seen[0] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_1")
        self.assertIn("结果未知", tool_messages[0]["content"])
        # synthetic 标记让人一眼分清「真跑过」和「补出来的」结果
        self.assertTrue([e for e in session.events if e.get("synthetic")])

    def test_read_only_shell_dangling_does_not_ask(self) -> None:
        """`git status` 悬着不用问：重跑一次只是再看一眼现状，没有不可逆后果。

        判断依据从"工具名"细化到"命令内容"——按工具名的话，`run_shell`
        一律算有副作用，用户每次恢复都会看到一个本来不需要回答的问题。
        """
        session = self._session("run_shell", command="git status")
        provider = _Recorder([ModelReply(text="好的")])
        asked: list[list[dict]] = []
        loop = TurnLoop(provider, session=session, dangling_confirmer=lambda calls: asked.append(calls) or True)

        loop.run(None)

        self.assertEqual(asked, [])
        self.assertEqual(provider.calls, 1)

    def test_unclassified_shell_dangling_still_asks(self) -> None:
        """看不出副作用的命令（normal 级）仍按"有副作用"处理。

        错误地少问一次的代价比多问一次大得多：`make` 可能正在生成文件，
        而"看起来像只读"不是证据。
        """
        session = self._session("run_shell", command="make build")
        provider = _Recorder([ModelReply(text="好的")])
        asked: list[list[dict]] = []
        loop = TurnLoop(provider, session=session, dangling_confirmer=lambda calls: asked.append(calls) or True)

        loop.run(None)

        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][0]["name"], "run_shell")

    def test_read_only_dangling_does_not_ask(self) -> None:
        """只读调用悬着不用问：重读一次没有后果，问了纯属噪音。"""
        session = self._session("read_file")
        provider = _Recorder([ModelReply(text="好的")])
        asked: list[list[dict]] = []
        loop = TurnLoop(provider, session=session, dangling_confirmer=lambda calls: asked.append(calls) or True)

        loop.run(None)

        self.assertEqual(asked, [])
        self.assertEqual(provider.calls, 1)


if __name__ == "__main__":
    unittest.main()
