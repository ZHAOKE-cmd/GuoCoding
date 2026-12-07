"""会话存储与恢复的自检。

这里测的不是"文件写出来了没有"，而是三件更硬的事：
1. 重放出来的 messages 必须和崩溃前逐字一致——否则恢复等于换了个残缺的上下文；
2. 悬挂调用绝不自动重跑——它可能已经生效了；
3. 批准不跨会话——昨天的"允许写 a.py"不能给今天的 a.py 背书。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from guocoding.loop import SYSTEM_PROMPT, TurnLoop
from guocoding.providers import FakeProvider
from guocoding.store import Session, SessionError, dangling_calls, replay_messages


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        # ignore_cleanup_errors：用例失败时断言后面的 close 不会执行，文件句柄还开着，
        # Windows 下会直接报"另一个程序正在使用此文件"。这里不让清理阶段的噪音
        # 掩盖真正的断言失败。
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name).resolve()
        # 用 bytes 写，避免 Windows 的 write_text 把 \n 变成 \r\n，
        # 让"内容原样返回"这条断言被平台差异干扰。
        (self.workspace / "a.txt").write_bytes(b"hello\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class SessionFileTestCase(StoreTestCase):
    def test_events_are_flushed_immediately(self) -> None:
        """每条事件都要立刻落盘：崩溃时丢掉的恰好是最关键的那几条。"""
        session = Session.create(self.workspace)
        session.write("user_message", text="你好")

        raw = (session.path / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("user_message", raw)
        self.assertTrue(raw.endswith("\n"))
        session.close()

    def test_meta_records_workspace_and_status(self) -> None:
        session = Session.create(self.workspace, model="fake")
        meta = json.loads((session.path / "meta.json").read_text(encoding="utf-8"))

        self.assertEqual(meta["cwd"], str(self.workspace))
        self.assertEqual(meta["status"], "running")
        self.assertEqual(meta["model"], "fake")
        session.close("completed")
        self.assertEqual(json.loads((session.path / "meta.json").read_text(encoding="utf-8"))["status"], "completed")

    def test_seq_continues_after_reload(self) -> None:
        """seq 必须连续：断了就分不清"事件丢失"和"编号从 1 重来"。"""
        session = Session.create(self.workspace)
        session.write("user_message", text="第一条")
        session.write("model_reply", step=1, text="", tool_calls=[], usage={})
        session.close()

        reloaded = Session.load(self.workspace, session.id)
        event = reloaded.write("done", reason="completed", steps=1)
        self.assertEqual(event["seq"], 3)
        reloaded.close()

    def test_partial_last_line_is_tolerated(self) -> None:
        """强杀可能留下半行 JSON。前面的事件全都有效，不能整体解析失败。"""
        session = Session.create(self.workspace)
        session.write("user_message", text="第一条")
        path = session.path / "events.jsonl"
        session.close()
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"seq": 2, "type": "tool_res')

        reloaded = Session.load(self.workspace, session.id)
        self.assertEqual([e["type"] for e in reloaded.events], ["user_message"])
        reloaded.close()

    def test_duplicate_id_is_rejected(self) -> None:
        session = Session.create(self.workspace)
        session.close()
        with self.assertRaises(SessionError):
            Session.create(self.workspace, session_id=session.id)

    def test_path_traversal_id_is_rejected(self) -> None:
        """--resume 是用户输入，不能让它变成目录穿越。"""
        for bad in ("../etc", "..\\x", "a/b", ""):
            with self.assertRaises(SessionError):
                Session.load(self.workspace, bad)

    def test_list_sessions_shows_status_and_prompt(self) -> None:
        first = Session.create(self.workspace)
        first.write("user_message", text="读一下 a.txt")
        first.close("completed")

        items = Session.list_sessions(self.workspace)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], first.id)
        self.assertEqual(items[0]["status"], "completed")
        self.assertEqual(items[0]["prompt"], "读一下 a.txt")


class MetaUpdateTestCase(StoreTestCase):
    """meta 不只记"会话是什么"，还记"用户让它怎么干"。

    为什么这件事要落盘：权限模式是用户的明确意图。恢复时如果它悄悄回到默认，
    用户会在"以为自己还在只读"的情况下看到审批提示并顺手按 y。
    """

    def test_policy_is_written_and_survives_reload(self) -> None:
        session = Session.create(self.workspace)
        session.update_meta(mode="read-only", plan_mode=True)
        session.close()

        reloaded = Session.load(self.workspace, session.id)
        self.assertEqual(reloaded.meta["mode"], "read-only")
        self.assertTrue(reloaded.meta["plan_mode"])
        reloaded.close()

    def test_update_meta_bumps_updated_at(self) -> None:
        session = Session.create(self.workspace)
        before = session.meta["updated_at"]
        session.update_meta(mode="auto-edit")
        self.assertGreaterEqual(session.meta["updated_at"], before)
        session.close()

    def test_memory_session_ignores_meta_updates(self) -> None:
        """纯内存会话没有磁盘位置：写不进去也不该报错，否则库调用方被迫建目录。"""
        session = Session.memory()
        session.update_meta(mode="read-only")
        self.assertEqual(session.meta["mode"], "read-only")
        self.assertIsNone(session.path)


class ReplayTestCase(StoreTestCase):
    def test_replay_matches_live_messages(self) -> None:
        """最强的一条断言：重放结果与实跑时的 messages 完全相等。

        只要事件漏存一个字段（比如工具输出），这里就会失败——这正是我们要的。
        """
        script = [
            {"tool_calls": [{"id": "call_a", "name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "文件里是 hello"},
        ]
        session = Session.create(self.workspace)
        result = TurnLoop(FakeProvider(script), workspace=self.workspace, session=session).run("读一下 a.txt")
        session.close()

        reloaded = Session.load(self.workspace, session.id)
        self.assertEqual(replay_messages(reloaded.events, SYSTEM_PROMPT), result.messages)
        reloaded.close()

    def test_replay_keeps_tool_output_exactly(self) -> None:
        """工具输出必须一字不差地回来，包括换行。"""
        script = [
            {"tool_calls": [{"id": "call_a", "name": "read_file", "arguments": {"path": "a.txt"}}]},
            {"text": "ok"},
        ]
        session = Session.create(self.workspace)
        TurnLoop(FakeProvider(script), workspace=self.workspace, session=session).run("读")
        session.close()

        reloaded = Session.load(self.workspace, session.id)
        messages = replay_messages(reloaded.events, SYSTEM_PROMPT)
        tool_messages = [m for m in messages if m["role"] == "tool"]
        self.assertEqual(json.loads(tool_messages[0]["content"])["output"], "hello\n")
        reloaded.close()


class DanglingTestCase(StoreTestCase):
    def _crash_after_tool_call(self, path: str = "b.txt") -> Session:
        """手工造一个"请求了写文件、但结果没写进日志"的崩溃现场。"""
        session = Session.create(self.workspace)
        session.write("user_message", text="建一个 b.txt")
        session.write("model_reply", step=1, text="", tool_calls=["write_file"], usage={})
        session.write("tool_call", step=1, id="call_w", name="write_file", arguments={"path": path, "content": "x"})
        session.close()  # 状态停在 running，正是被强杀的样子
        return session

    def test_dangling_is_detected(self) -> None:
        session = self._crash_after_tool_call()
        reloaded = Session.load(self.workspace, session.id)
        calls = dangling_calls(reloaded.events)
        self.assertEqual([call["id"] for call in calls], ["call_w"])
        reloaded.close()

    def test_dangling_is_not_reexecuted(self) -> None:
        """最危险的一种"恢复"就是自动重跑：命令可能已经执行过了。"""
        session = self._crash_after_tool_call()
        reloaded = Session.load(self.workspace, session.id)

        loop = TurnLoop(FakeProvider([{"text": "上次中断了，我没动文件"}]), workspace=self.workspace, session=reloaded, approver=lambda call: True)
        result = loop.run()

        self.assertFalse((self.workspace / "b.txt").exists(), "悬挂的写操作被自动重跑了")
        self.assertTrue(any(event.get("synthetic") for event in result.events if event["type"] == "tool_result"))
        # 模型看到的是"结果未知"，而不是"失败"或"成功"
        tool_messages = [m for m in result.messages if m["role"] == "tool"]
        self.assertIn("结果未知", tool_messages[-1]["content"])
        reloaded.close()

    def test_resume_marks_running_and_reports_event(self) -> None:
        session = self._crash_after_tool_call()
        reloaded = Session.load(self.workspace, session.id)
        TurnLoop(FakeProvider([{"text": "好"}]), workspace=self.workspace, session=reloaded).run()

        resume = [e for e in reloaded.events if e["type"] == "resume"][0]
        self.assertEqual(resume["session"], session.id)
        self.assertEqual(resume["dangling"], ["write_file"])
        reloaded.close()

    def test_approval_does_not_survive_resume(self) -> None:
        """批准是"对这一次动作"的，不是"对这个会话"的。

        恢复后模型再要写同一个文件，必须重新问人——文件内容可能已经变了。
        """
        session = self._crash_after_tool_call()
        session.close()
        reloaded = Session.load(self.workspace, session.id)

        asked: list[str] = []
        script = [
            {"tool_calls": [{"id": "call_2", "name": "write_file", "arguments": {"path": "b.txt", "content": "y"}}]},
            {"text": "没批准，那我不写了"},
        ]
        loop = TurnLoop(FakeProvider(script), workspace=self.workspace, session=reloaded, approver=lambda call: asked.append(call.name) or False)
        loop.run("再试一次")

        self.assertEqual(asked, ["write_file"])
        self.assertFalse((self.workspace / "b.txt").exists())
        reloaded.close()

    def test_resume_without_input_or_history_is_rejected(self) -> None:
        session = Session.create(self.workspace)
        with self.assertRaises(RuntimeError):
            TurnLoop(FakeProvider([{"text": "x"}]), workspace=self.workspace, session=session).run()
        session.close()


if __name__ == "__main__":
    unittest.main()
