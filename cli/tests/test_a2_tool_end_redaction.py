"""A2（第六轮）：tool.end 事件、events.db 与事件重放不得外露命令里的密钥原文。

先红后绿：在修复前的代码上，本文件的新测试必须失败（tool.end 是明文）。
用真实的 run_shell handler（不替换 handler、不替换 subprocess）执行带密钥的命令；
模型下一轮看到的工具结果仍是原文。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from starlette.testclient import TestClient  # noqa: E402

from daemon import protocol  # noqa: E402
from daemon.server import create_app  # noqa: E402

SECRET_DB_PASS = "{{SECRET_qm4x7k2p}}"


def _message(content: str | None = None, tool_calls: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=None,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _tool_call(name: str, arguments: dict, call_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        ),
    )


class _RecordingChat:
    """按剧本回复，并记录每次调用时模型看到的 messages。"""

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.seen: list[str] = []

    def __call__(self, messages, **kwargs):
        del kwargs
        self.seen.append(
            json.dumps(messages, ensure_ascii=False, default=str)
        )
        if self.responses:
            return self.responses.pop(0)
        return _message("完成")


class ToolEndRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a2-tool-end-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "NO_COLOR": "1",
                "PERMISSION_MODE": "auto",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 10.0,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"x-pa-token": self.daemon.token}

    def _hello(self, socket, *, session_id: str = "s1", last_seq: int = 0) -> dict:
        hello = protocol.hello(self.daemon.token)
        hello.update(sessionId=session_id, lastSeq=last_seq)
        socket.send_json(hello)
        self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
        return socket.receive_json()

    def _run_turn(self, chat: _RecordingChat, session_id: str = "s1") -> list[dict]:
        messages: list[dict] = []
        with (
            mock.patch("agent.llm.chat", side_effect=chat),
            mock.patch(
                "agent.llm.get_client",
                side_effect=AssertionError("离线测试不应创建真实模型客户端"),
            ),
        ):
            with self.client.websocket_connect("/ws") as socket:
                snapshot = self._hello(socket, session_id=session_id)
                self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
                socket.send_json(
                    protocol.prompt("r1", session_id, "执行命令", permission="auto")
                )
                for _ in range(400):
                    message = socket.receive_json()
                    messages.append(message)
                    if message["type"] == protocol.SERVER_ERROR:
                        self.fail(f"daemon error: {message}")
                    if (
                        message["type"] == protocol.SERVER_RECEIPT
                        and message.get("status") == protocol.RECEIPT_REJECTED
                    ):
                        self.fail(f"daemon rejected prompt: {message}")
                    if (
                        message["type"] == protocol.SERVER_EVENT
                        and message.get("name") == protocol.EVENT_TURN_END
                    ):
                        break
                else:
                    self.fail("没有收到 turn.end")
        return messages

    def _echo_command(self) -> str:
        return (
            f'"{sys.executable}" -c '
            f'"print(\'DB_PASS={SECRET_DB_PASS}\')"'
        )

    def test_tool_end_events_store_replay_and_session_api_redact_secret(self) -> None:
        command = self._echo_command()
        chat = _RecordingChat(
            [
                _message(tool_calls=[_tool_call("run_shell", {"command": command}, "c1")]),
                _message("完成"),
            ]
        )
        messages = self._run_turn(chat)

        # tool.end 事件（发给客户端的那份）里没有密钥原文，且仍有结果结构。
        tool_end = [
            m
            for m in messages
            if m.get("type") == protocol.SERVER_EVENT
            and m.get("name") == protocol.EVENT_TOOL_END
        ]
        self.assertEqual(len(tool_end), 1, [m.get("name") for m in messages])
        self.assertNotIn(SECRET_DB_PASS, json.dumps(tool_end, ensure_ascii=False))
        self.assertIn("***", json.dumps(tool_end, ensure_ascii=False))
        self.assertTrue(tool_end[0]["data"]["ok"])
        self.assertNotIn(SECRET_DB_PASS, json.dumps(messages, ensure_ascii=False))

        # events.db 里落库的事件。
        stored = self.daemon.store.list_events("s1")
        self.assertNotIn(SECRET_DB_PASS, json.dumps(stored, ensure_ascii=False))
        self.assertTrue(
            any(item.get("name") == protocol.EVENT_TOOL_END for item in stored)
        )

        # 事件重放（新连接从 seq 0 开始）。
        backlog_seq = self.daemon.events.last_seq("s1")
        self.assertGreater(backlog_seq, 0)
        with self.client.websocket_connect("/ws") as replayer:
            replay_snap = self._hello(replayer, last_seq=0)
            self.assertNotIn(
                SECRET_DB_PASS, json.dumps(replay_snap, ensure_ascii=False)
            )
            replayed = [replayer.receive_json() for _ in range(backlog_seq)]
            self.assertNotIn(SECRET_DB_PASS, json.dumps(replayed, ensure_ascii=False))

        # GET /api/sessions/{id} 返回事件分页。
        response = self.client.get("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(SECRET_DB_PASS, response.text)

        # 模型下一轮看到的工具结果仍是原文（给模型的 payload["result"] 没被改）。
        self.assertGreaterEqual(len(chat.seen), 2)
        self.assertIn(SECRET_DB_PASS, chat.seen[1])

    def test_parse_failure_error_redacted(self) -> None:
        # 未闭合引号：tokenize 失败，失败信息里带命令原文。
        command = f'echo "DB_PASS={SECRET_DB_PASS}'
        chat = _RecordingChat(
            [
                _message(tool_calls=[_tool_call("run_shell", {"command": command}, "c1")]),
                _message("完成"),
            ]
        )
        messages = self._run_turn(chat, session_id="s2")

        tool_end = [
            m
            for m in messages
            if m.get("type") == protocol.SERVER_EVENT
            and m.get("name") == protocol.EVENT_TOOL_END
        ]
        self.assertEqual(len(tool_end), 1)
        self.assertFalse(tool_end[0]["data"]["ok"])
        error = tool_end[0]["data"].get("error") or ""
        self.assertTrue(error)
        self.assertNotIn(SECRET_DB_PASS, error)
        self.assertNotIn(SECRET_DB_PASS, json.dumps(messages, ensure_ascii=False))
        stored = self.daemon.store.list_events("s2")
        self.assertNotIn(SECRET_DB_PASS, json.dumps(stored, ensure_ascii=False))
        # 模型看到的失败信息仍是原文。
        self.assertIn(SECRET_DB_PASS, chat.seen[1])


if __name__ == "__main__":
    unittest.main()
