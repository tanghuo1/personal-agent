"""任务级工具预算：单轮耗尽后自动续跑，同一 turn 内完成或最终暂停。"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import create_app
from daemon.store import STATUS_PAUSED_BUDGET


class TaskBudgetContinueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-task-budget-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.3,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token

    @contextmanager
    def open_socket(self, session_id: str = "s1"):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=0)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    @staticmethod
    def collect_until_turn_end(socket, request_id: str, text: str) -> list[dict]:
        socket.send_json(protocol.prompt(request_id, "s1", text))
        events: list[dict] = []
        for _ in range(500):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if (
                message["type"] == protocol.SERVER_RECEIPT
                and message["status"] == protocol.RECEIPT_REJECTED
            ):
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == protocol.SERVER_EVENT:
                events.append(message)
                if message["name"] == protocol.EVENT_TURN_END:
                    return events
        raise AssertionError("Did not receive turn.end")

    @staticmethod
    def pending(completed: list[str] | None = None) -> dict:
        return {
            "completed": completed or ["read_file a.py", "read_file b.py"],
            "blockedAt": "还剩 6 个文件未读，报告未写",
            "resumable": True,
            "limit": 12,
            "used": 12,
        }

    def test_paused_round_auto_continues_until_done(self) -> None:
        calls: list[str] = []

        def fake_agent(text: str, **kwargs) -> str:
            calls.append(text)
            if len(calls) == 1:
                kwargs["budget_observer"](
                    {
                        "limit": 12,
                        "used": 12,
                        "exhausted": True,
                        "pending": self.pending(),
                    }
                )
                return "第一轮：读了 11 个，还剩 6 个，报告未写。"
            kwargs["budget_observer"](
                {"limit": 12, "used": 12, "exhausted": False, "pending": None}
            )
            return "完整报告已写完。"

        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "TOOL_CALL_LIMIT": "12",
                "TASK_TOOL_BUDGET": "36",
                "TASK_TIMEOUT": "600",
            },
        ):
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket("s1") as socket:
                    events = self.collect_until_turn_end(
                        socket, "r1", "审计 17 个文件并写 tools-audit.md"
                    )

        starts = [e for e in events if e["name"] == protocol.EVENT_TURN_START]
        continuing = [
            e for e in events if e["name"] == protocol.EVENT_TURN_CONTINUING
        ]
        end = events[-1]

        self.assertEqual(len(calls), 2, "第一轮暂停后应自动开第二轮")
        self.assertEqual(len(starts), 2)
        self.assertEqual({e["turnId"] for e in starts + continuing + [end]}, {starts[0]["turnId"]})
        self.assertEqual([e["data"]["subRound"] for e in starts], [1, 2])
        self.assertEqual(len(continuing), 1)
        self.assertEqual(
            continuing[0]["data"], {"round": 2, "used": 12, "limit": 36}
        )
        self.assertIn("read_file a.py", calls[1])
        self.assertIn("自动续跑", calls[1])

        self.assertEqual(end["data"]["status"], "done")
        self.assertEqual(end["data"]["reply"], "完整报告已写完。")
        self.assertEqual(
            end["data"]["budget"],
            {"limit": 12, "used": 24, "exhausted": False},
        )

        turns = self.app.state.store.list_turns("s1")
        self.assertEqual(len(turns), 1, "一个任务只能落一条 turn 记录")
        self.assertEqual(turns[0]["status"], "done")
        self.assertEqual(turns[0]["toolCalls"], 24)
        self.assertFalse(turns[0]["budgetExhausted"])
        self.assertIsNone(self.app.state.store.get_session_pending("s1"))

    def test_three_rounds_without_completion_stop_paused(self) -> None:
        calls: list[str] = []

        def fake_agent(text: str, **kwargs) -> str:
            calls.append(text)
            kwargs["budget_observer"](
                {
                    "limit": 12,
                    "used": 12,
                    "exhausted": True,
                    "pending": self.pending(),
                }
            )
            return f"第 {len(calls)} 轮仍未完成。"

        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "TOOL_CALL_LIMIT": "12",
                "TASK_TOOL_BUDGET": "36",
                "TASK_TIMEOUT": "600",
            },
        ):
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket("s1") as socket:
                    events = self.collect_until_turn_end(
                        socket, "r1", "审计 17 个文件并写 tools-audit.md"
                    )

        starts = [e for e in events if e["name"] == protocol.EVENT_TURN_START]
        continuing = [
            e for e in events if e["name"] == protocol.EVENT_TURN_CONTINUING
        ]
        end = events[-1]

        self.assertEqual(len(calls), 3, "任务额度 36 = 3 轮 × 单轮 12")
        self.assertEqual(len(starts), 3)
        self.assertEqual(len(continuing), 2)
        self.assertEqual(end["data"]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(
            end["data"]["budget"],
            {"limit": 12, "used": 36, "exhausted": True},
        )
        self.assertEqual(end["data"]["pending"]["blockedAt"], self.pending()["blockedAt"])

        turns = self.app.state.store.list_turns("s1")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(turns[0]["toolCalls"], 36)
        self.assertTrue(turns[0]["budgetExhausted"])
        self.assertIsNotNone(self.app.state.store.get_session_pending("s1"))

    def test_abort_stops_immediately_without_continuation(self) -> None:
        entered = threading.Event()
        calls = 0

        def fake_agent(text: str, **kwargs) -> str:
            nonlocal calls
            calls += 1
            entered.set()
            active = self.app.state.runtime._active["s1"]
            while not active.cancel.is_set():
                kwargs["callbacks"].fire_first_content(0.0)
                threading.Event().wait(0.005)
            return ""

        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "TOOL_CALL_LIMIT": "12",
                "TASK_TOOL_BUDGET": "36",
                "TASK_TIMEOUT": "600",
            },
        ):
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket("s1") as socket:
                    socket.send_json(protocol.prompt("r1", "s1", "审计 17 个文件"))
                    # Windows runner 上从 socket 发送到 fake_agent 线程进入可能
                    # 超过 1 秒（CI 首次失败 6f86ecb→0892089 记录）；等待窗口放宽
                    # 到 10 秒，语义不变（entered.set() 在 fake_agent 首行立即触发）。
                    self.assertTrue(entered.wait(10))
                    socket.send_json(protocol.abort("r1", "s1"))
                    events: list[dict] = []
                    for _ in range(200):
                        message = socket.receive_json()
                        protocol.validate_server_message(message)
                        if (
                            message["type"] == protocol.SERVER_EVENT
                            and message["name"] == protocol.EVENT_TURN_END
                        ):
                            events.append(message)
                            break
                        if message["type"] == protocol.SERVER_EVENT:
                            events.append(message)

        self.assertEqual(calls, 1, "abort 后不允许再开下一轮")
        self.assertFalse(
            any(e["name"] == protocol.EVENT_TURN_CONTINUING for e in events),
            "abort 后不应出现续跑事件",
        )
        self.assertEqual(events[-1]["data"]["status"], "aborted")
        turns = self.app.state.store.list_turns("s1")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "aborted")

    def test_task_timeout_stops_after_round(self) -> None:
        calls: list[str] = []

        def fake_agent(text: str, **kwargs) -> str:
            calls.append(text)
            time.sleep(1.05)  # 超过 TASK_TIMEOUT=1
            kwargs["budget_observer"](
                {
                    "limit": 12,
                    "used": 12,
                    "exhausted": True,
                    "pending": self.pending(),
                }
            )
            return "仍未完成。"

        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "TOOL_CALL_LIMIT": "12",
                "TASK_TOOL_BUDGET": "36",
                "TASK_TIMEOUT": "1",
            },
        ):
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket("s1") as socket:
                    events = self.collect_until_turn_end(
                        socket, "r1", "审计 17 个文件并写 tools-audit.md"
                    )

        self.assertEqual(len(calls), 1, "超时后不应再续跑")
        self.assertFalse(
            any(e["name"] == protocol.EVENT_TURN_CONTINUING for e in events)
        )
        end = events[-1]
        self.assertEqual(end["data"]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(
            end["data"]["budget"],
            {"limit": 12, "used": 12, "exhausted": True},
        )
        turns = self.app.state.store.list_turns("s1")
        self.assertEqual(turns[0]["toolCalls"], 12)


if __name__ == "__main__":
    unittest.main()