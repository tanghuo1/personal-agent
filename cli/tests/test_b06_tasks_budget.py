"""B06：run 记录、工具预算、预算暂停与取消回归。

全部离线：假模型（``agent.llm.chat``）按固定顺序返回工具调用，临时数据目录，
不发真实模型/搜索/MCP 请求。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient

from agent.graph import build_graph, run_agent
from daemon import protocol
from daemon.server import create_app
from daemon.store import STATUS_PAUSED_BUDGET


def make_tool_call(name: str, arguments: str, call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def initial_state(user_input: str) -> dict:
    return {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }


def summarize_call(index: int) -> dict:
    return make_tool_call(
        "summarize_items",
        json.dumps({"items": [f"步骤 {index}"]}, ensure_ascii=False),
        f"call-{index}",
    )


class GraphBudgetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b06-graph-")
        self.addCleanup(self.temp.cleanup)

    def test_six_tool_calls_complete_under_default_budget(self) -> None:
        """默认预算 12：一轮 6 次工具调用可以正常跑完，不误报预算耗尽。"""
        responses = [
            SimpleNamespace(content=None, tool_calls=[summarize_call(index)])
            for index in range(6)
        ] + [SimpleNamespace(content="六个步骤已处理。", tool_calls=None)]
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TOOL_CALL_LIMIT": ""},
        ):
            with mock.patch("agent.llm.chat", side_effect=responses) as chat:
                result = build_graph().invoke(
                    initial_state("分六步处理"),
                    config={"recursion_limit": 40},
                )

        self.assertEqual(len(result["tool_results"]), 6)
        self.assertTrue(all(item["result"]["ok"] for item in result["tool_results"]))
        self.assertFalse(result["budget_exhausted"])
        self.assertEqual(result["reply"], "六个步骤已处理。")
        self.assertEqual(chat.call_count, 7)

    def test_exceeded_budget_sets_exhausted_signal(self) -> None:
        """预算 2 时第三次工具请求被丢弃，图明确发出 budget_exhausted。

        预算耗尽后内核会补一次**不带 tools** 的收尾调用：工具轮次仍是 3 次
        （2 次执行 + 第 3 次被丢弃的请求），多出来的第 4 次是收尾调用。
        """
        tool_responses = [
            SimpleNamespace(content=None, tool_calls=[summarize_call(index)])
            for index in range(3)
        ]
        summary_text = "预算用尽收尾：已完成 2 步，卡在第 3 步。"
        tool_rounds: list[int] = []
        summary_rounds: list[int] = []

        def fake_chat(messages, *args, **kwargs):
            """带 tools schema 的是工具轮；收尾调用不带 tools。"""
            if kwargs.get("tools"):
                tool_rounds.append(len(tool_rounds))
                return tool_responses[len(tool_rounds) - 1]
            summary_rounds.append(len(summary_rounds))
            return SimpleNamespace(content=summary_text, tool_calls=None)

        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TOOL_CALL_LIMIT": "2"},
        ):
            with mock.patch("agent.llm.chat", side_effect=fake_chat) as chat:
                result = build_graph().invoke(
                    initial_state("分三步处理"),
                    config={"recursion_limit": 40},
                )

        self.assertEqual(len(result["tool_results"]), 2)
        self.assertTrue(result["budget_exhausted"])
        self.assertEqual(len(tool_rounds), 3, "工具请求轮次不应因收尾调用而变化")
        self.assertEqual(len(summary_rounds), 1, "预算耗尽后应且只应有一次收尾调用")
        self.assertEqual(chat.call_count, 4)
        self.assertEqual(result["reply"], summary_text)
        self.assertNotEqual(result["reply"], "工具已执行，但未能生成回复。")
        pending = result["pending_progress"]
        self.assertIsInstance(pending, dict)
        self.assertEqual(
            set(pending), {"completed", "blockedAt", "resumable", "limit", "used"}
        )
        self.assertTrue(pending.get("resumable"))
        self.assertEqual(pending.get("used"), 2)
        self.assertEqual(pending.get("limit"), 2)

    def test_default_budget_exhaustion_does_not_hit_recursion_limit(self) -> None:
        """默认预算 12 用满后第 13 次调用被丢弃，仍返回 paused 信号而非递归错误。"""
        tool_responses = [
            SimpleNamespace(content=None, tool_calls=[summarize_call(index)])
            for index in range(13)
        ]
        summary_text = "预算用尽收尾：已完成 12 步，卡在第 13 步。"
        tool_rounds: list[int] = []
        summary_rounds: list[int] = []

        def fake_chat(messages, *args, **kwargs):
            """带 tools schema 的是工具轮；收尾调用不带 tools。"""
            if kwargs.get("tools"):
                tool_rounds.append(len(tool_rounds))
                return tool_responses[len(tool_rounds) - 1]
            summary_rounds.append(len(summary_rounds))
            return SimpleNamespace(content=summary_text, tool_calls=None)

        budget_events: list[dict] = []
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TOOL_CALL_LIMIT": ""},
        ):
            with (
                mock.patch("agent.llm.chat", side_effect=fake_chat) as chat,
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                reply = run_agent(
                    "分十三步处理",
                    history=[],
                    persist_history=False,
                    budget_observer=budget_events.append,
                )

        self.assertTrue(reply)
        self.assertEqual(len(tool_rounds), 13, "工具请求轮次不应因收尾调用而变化")
        self.assertEqual(len(summary_rounds), 1, "预算耗尽后应且只应有一次收尾调用")
        self.assertEqual(chat.call_count, 14)
        self.assertEqual(reply, summary_text)
        self.assertNotEqual(reply, "工具已执行，但未能生成回复。")
        self.assertEqual(len(budget_events), 1)
        event = budget_events[0]
        self.assertEqual(set(event), {"limit", "used", "exhausted", "pending"})
        self.assertEqual(event["limit"], 12)
        self.assertEqual(event["used"], 12)
        self.assertTrue(event["exhausted"])
        pending = event["pending"]
        self.assertIsInstance(pending, dict)
        self.assertEqual(
            set(pending), {"completed", "blockedAt", "resumable", "limit", "used"}
        )
        self.assertTrue(pending.get("resumable"))
        self.assertEqual(pending.get("used"), 12)
        self.assertEqual(pending.get("limit"), 12)


class DaemonRunsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b06-daemon-")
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
        self.headers = {"X-PA-Token": self.token}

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
    def until(socket, kind: str, name: str | None = None) -> dict:
        for _ in range(200):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if (
                message["type"] == protocol.SERVER_RECEIPT
                and message["status"] == protocol.RECEIPT_REJECTED
            ):
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def test_runs_endpoint_requires_auth_and_returns_run_fields(self) -> None:
        response = self.client.get("/api/runs?sessionId=s1")
        self.assertEqual(response.status_code, 401)

        store = self.app.state.store
        store.upsert_session("s1")
        turn = store.create_turn("s1", "req-1", "整理仓库", tool_budget=12)
        store.finish_turn(
            turn["id"],
            STATUS_PAUSED_BUDGET,
            reply="已达到单轮工具调用上限",
            tool_calls=12,
            tool_budget=12,
            budget_exhausted=True,
        )

        response = self.client.get("/api/runs?sessionId=s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["runs"]), 1)
        run = payload["runs"][0]
        self.assertEqual(
            set(run),
            {
                "id",
                "requestId",
                "sessionId",
                "status",
                "prompt",
                "reply",
                "error",
                "startedAt",
                "finishedAt",
                "fingerprintKnown",
                "tools",
                "budget",
            },
        )
        self.assertEqual(run["id"], turn["id"])
        self.assertEqual(run["requestId"], "req-1")
        self.assertEqual(run["sessionId"], "s1")
        self.assertEqual(run["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(run["prompt"], "整理仓库")
        # create_turn() without a fingerprint is a legacy row.
        self.assertFalse(run["fingerprintKnown"])
        self.assertEqual(run["tools"], [])
        self.assertEqual(run["reply"], "已达到单轮工具调用上限")
        self.assertIsNone(run["error"])
        self.assertIsInstance(run["startedAt"], float)
        self.assertIsInstance(run["finishedAt"], float)
        self.assertEqual(run["budget"], {"limit": 12, "used": 12, "exhausted": True})
        self.assertNotIn(self.token, response.text)

    def test_runs_endpoint_rejects_missing_and_unknown_sessions(self) -> None:
        self.assertEqual(self.client.get("/api/runs", headers=self.headers).status_code, 400)
        self.assertEqual(
            self.client.get("/api/runs?sessionId=../x", headers=self.headers).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/runs?sessionId=missing", headers=self.headers).status_code,
            404,
        )

    def test_runs_are_newest_first_and_limited(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1")
        first = store.create_turn("s1", "req-1", "first", tool_budget=12)
        store.finish_turn(first["id"], "done", reply="ok", tool_calls=1, tool_budget=12)
        second = store.create_turn("s1", "req-2", "second", tool_budget=12)
        store.finish_turn(second["id"], "done", reply="ok", tool_calls=2, tool_budget=12)

        response = self.client.get(
            "/api/runs?sessionId=s1&limit=1", headers=self.headers
        )
        runs = response.json()["runs"]
        self.assertEqual([run["id"] for run in runs], [second["id"]])

    def test_daemon_finishes_budget_exhausted_run_as_paused(self) -> None:
        def fake_agent(text, **kwargs):
            kwargs["budget_observer"]({"limit": 2, "used": 2, "exhausted": True})
            return "模型仍想继续调用工具。"

        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TASK_TOOL_BUDGET": "2"},
        ):
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                with self.open_socket("s1") as socket:
                    socket.send_json(protocol.prompt("r1", "s1", "做一个三步任务"))
                    end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

        self.assertEqual(end["data"]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(end["data"]["budget"], {"limit": 2, "used": 2, "exhausted": True})
        stored = self.app.state.store.active_turn("s1")
        self.assertIsNone(stored)
        runs = self.app.state.store.list_turns("s1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], STATUS_PAUSED_BUDGET)
        self.assertTrue(runs[0]["budgetExhausted"])
        self.assertEqual(runs[0]["toolCalls"], 2)

    def test_fake_model_limit_run_persists_paused_budget(self) -> None:
        """真实图 + 假模型：预算 2 的第 3 次工具请求让本轮落为 paused_budget。"""
        responses = [
            SimpleNamespace(content=None, tool_calls=[summarize_call(index)])
            for index in range(3)
        ]
        with mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "TOOL_CALL_LIMIT": "2",
                # 任务级额度也钉在 2：本用例只验证单轮暂停落库。
                "TASK_TOOL_BUDGET": "2",
            },
        ):
            with (
                mock.patch("agent.llm.chat", side_effect=responses),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                with self.open_socket("s1") as socket:
                    socket.send_json(protocol.prompt("r1", "s1", "分三步处理"))
                    end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

        self.assertEqual(end["data"]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(end["data"]["budget"], {"limit": 2, "used": 2, "exhausted": True})
        runs = self.app.state.store.list_turns("s1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(runs[0]["toolCalls"], 2)
        self.assertTrue(runs[0]["budgetExhausted"])

    def test_abort_still_marks_aborted_and_does_not_replay(self) -> None:
        entered = threading.Event()
        calls = 0

        def fake_agent(text, **kwargs):
            nonlocal calls
            calls += 1
            entered.set()
            active = self.app.state.runtime._active["s1"]
            while not active.cancel.is_set():
                kwargs["callbacks"].fire_first_content(0.0)
                threading.Event().wait(0.005)
            return ""

        with self.open_socket("s1") as socket:
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                socket.send_json(protocol.prompt("r1", "s1", "长任务"))
                self.assertTrue(entered.wait(1))
                socket.send_json(protocol.abort("r1", "s1"))
                end = self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

        self.assertEqual(end["data"]["status"], "aborted")
        self.assertFalse(end["data"]["budget"]["exhausted"])
        self.assertEqual(calls, 1)
        runs = self.app.state.store.list_turns("s1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "aborted")


if __name__ == "__main__":
    unittest.main()
