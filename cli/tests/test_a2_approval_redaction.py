"""A2：确认提示与审批卡片/审批记录不得外露密钥原文。

先红后绿：在 A2 改动前的代码上，本文件的新测试必须失败。

覆盖：
1. CLI 确认提示：run_shell 命令带密钥时，完整 stdout 不含任何密钥原文；
   有规范化预览时只打印预览，不再重复打印「目标：」；
   没有预览时「目标：」一行同样经过脱敏。
2. daemon 出口：审批请求事件、事件重放、快照、手机 /api/approvals、
   approvals 表、tool.start 事件都不含密钥原文，而工具执行时收到的仍是原值。
3. 嵌套 dict/list 参数里的字符串同样被递归脱敏。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from starlette.testclient import TestClient  # noqa: E402

from daemon import mobile, protocol  # noqa: E402
from daemon.approvals import ApprovalRegistry  # noqa: E402
from daemon.server import create_app  # noqa: E402
from daemon.store import Store  # noqa: E402
from tools import registry  # noqa: E402

SECRET_USER_PASS = "RawPassw0rd987"
SECRET_DB_PASS = "DbSecretPass4321"
SECRET_COMMAND = (
    f"curl -u admin:{SECRET_USER_PASS} https://x; "
    f"export DB_PASS={SECRET_DB_PASS}"
)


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


class _ScriptedChat:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)

    def __call__(self, messages, **kwargs):
        del messages, kwargs
        if self.responses:
            return self.responses.pop(0)
        return _message("完成")


class CliApprovalRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a2-cli-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(Path(self.temp.name) / "data"), "MCP_ENABLED": "0"},
        )
        env.start()
        self.addCleanup(env.stop)

    def _run_terminal_approval(
        self, name: str, params: dict
    ) -> tuple[object, str]:
        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="n"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                name, params, {"data": {"needs_confirmation": True}}
            )
        return decision, "\n".join(outputs)

    def test_run_shell_approval_stdout_contains_no_secret(self) -> None:
        decision, rendered = self._run_terminal_approval(
            "run_shell", {"command": SECRET_COMMAND}
        )
        self.assertEqual(decision, "deny")
        self.assertIn("命令预览", rendered)
        self.assertIn("***", rendered)
        self.assertNotIn(SECRET_USER_PASS, rendered)
        self.assertNotIn(SECRET_DB_PASS, rendered)
        # 有规范化预览时只打印预览，不再重复打印「目标：」。
        self.assertNotIn("目标：", rendered)

    def test_target_line_without_preview_is_redacted(self) -> None:
        decision, rendered = self._run_terminal_approval(
            "custom_confirm_tool", {"command": SECRET_COMMAND}
        )
        self.assertEqual(decision, "deny")
        self.assertIn("目标：", rendered)
        self.assertIn("***", rendered)
        self.assertNotIn(SECRET_USER_PASS, rendered)
        self.assertNotIn(SECRET_DB_PASS, rendered)


class DaemonExitRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a2-exit-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name) / "data"
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "NO_COLOR": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_nested_params_redacted_in_pending_snapshot_and_store(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        params = {
            "to": ["a@b.com"],
            "nested": {
                "deep": [
                    f"DB_PASS={SECRET_DB_PASS}",
                    f"curl -u admin:{SECRET_USER_PASS} https://x",
                ],
                "count": 3,
            },
            "flag": True,
        }
        registry_pending = ApprovalRegistry()
        item = registry_pending.create("mail_send", params, {}, session_id="s1")
        pending_text = json.dumps(registry_pending.pending("s1"), ensure_ascii=False)
        self.assertIn("***", pending_text)
        self.assertNotIn(SECRET_USER_PASS, pending_text)
        self.assertNotIn(SECRET_DB_PASS, pending_text)
        # 脱敏只作用于出口副本，内部登记的原始参数不被改写。
        self.assertEqual(item.params, params)

        row = store.create_approval("s1", "mail_send", params, {})
        stored_text = json.dumps(row, ensure_ascii=False)
        self.assertIn("***", stored_text)
        self.assertNotIn(SECRET_USER_PASS, stored_text)
        self.assertNotIn(SECRET_DB_PASS, stored_text)
        with contextlib.closing(sqlite3.connect(store.db_path)) as connection:
            raw = connection.execute(
                "SELECT params FROM approvals WHERE id = ?", (row["id"],)
            ).fetchone()[0]
        self.assertIn("***", str(raw))
        self.assertNotIn(SECRET_USER_PASS, str(raw))
        self.assertNotIn(SECRET_DB_PASS, str(raw))


class DaemonApprovalRedactionE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a2-daemon-")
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

    def _hello(self, socket, *, session_id: str = "s1", last_seq: int = 0) -> dict:
        hello = protocol.hello(self.daemon.token)
        hello.update(sessionId=session_id, lastSeq=last_seq)
        socket.send_json(hello)
        self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
        return socket.receive_json()

    def _assert_no_secret(self, text: str) -> None:
        self.assertNotIn(SECRET_USER_PASS, text)
        self.assertNotIn(SECRET_DB_PASS, text)

    def test_approval_surfaces_redacted_but_tool_gets_raw_params(self) -> None:
        received: list[dict] = []

        def fake_shell(params: dict) -> dict:
            received.append(dict(params))
            return {"ok": True, "data": {"stdout": "ok"}, "message": "已执行"}

        shell_spec = dataclasses.replace(
            registry.TOOL_REGISTRY["run_shell"], handler=fake_shell
        )
        chat = _ScriptedChat(
            [
                _message(
                    tool_calls=[
                        _tool_call("run_shell", {"command": SECRET_COMMAND}, "c1")
                    ]
                ),
                _message("完成"),
            ]
        )
        with (
            mock.patch.dict(registry.TOOL_REGISTRY, {"run_shell": shell_spec}),
            mock.patch("agent.llm.chat", side_effect=chat),
            mock.patch(
                "agent.llm.get_client",
                side_effect=AssertionError("离线测试不应创建真实模型客户端"),
            ),
        ):
            with self.client.websocket_connect("/ws") as socket:
                snapshot = self._hello(socket)
                self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
                socket.send_json(
                    protocol.prompt("r1", "s1", "执行命令", permission="ask")
                )
                approval_request = None
                for _ in range(200):
                    message = socket.receive_json()
                    if message["type"] == protocol.SERVER_ERROR:
                        self.fail(f"daemon error: {message}")
                    if (
                        message["type"] == protocol.SERVER_RECEIPT
                        and message.get("status") == protocol.RECEIPT_REJECTED
                    ):
                        self.fail(f"daemon rejected prompt: {message}")
                    if message["type"] == protocol.SERVER_APPROVAL_REQUEST:
                        approval_request = message
                        break
                self.assertIsNotNone(approval_request)
                assert approval_request is not None
                request_text = json.dumps(approval_request, ensure_ascii=False)
                self._assert_no_secret(request_text)
                self.assertIn(
                    "***",
                    json.dumps(approval_request["params"], ensure_ascii=False),
                )

                # 快照里的待审批列表。
                with self.client.websocket_connect("/ws") as other:
                    snap = self._hello(other)
                    self.assertEqual(snap["type"], protocol.SERVER_SNAPSHOT)
                    self._assert_no_secret(json.dumps(snap, ensure_ascii=False))
                    pending = snap["pendingApprovals"]
                    self.assertEqual(len(pending), 1)
                    self.assertIn(
                        "***", json.dumps(pending[0]["params"], ensure_ascii=False)
                    )

                # 事件重放（新连接从 seq 0 开始）。
                backlog_seq = self.daemon.events.last_seq("s1")
                self.assertGreater(backlog_seq, 0)
                with self.client.websocket_connect("/ws") as replayer:
                    replay_snap = self._hello(replayer, last_seq=0)
                    self._assert_no_secret(
                        json.dumps(replay_snap, ensure_ascii=False)
                    )
                    replayed = [
                        replayer.receive_json() for _ in range(backlog_seq)
                    ]
                    replay_text = json.dumps(replayed, ensure_ascii=False)
                    self._assert_no_secret(replay_text)
                    self.assertIn(
                        protocol.EVENT_APPROVAL_REQUEST,
                        [item.get("name") for item in replayed],
                    )

                # 手机接口 /api/approvals。
                mobile_token = mobile.load_or_create_mobile_token(
                    self.daemon.daemon_dir, main_token=self.daemon.token
                )
                mobile_client = TestClient(
                    mobile.create_mobile_app(self.daemon, mobile_token)
                )
                response = mobile_client.get(
                    "/api/approvals",
                    headers={"x-pa-mobile-token": mobile_token},
                )
                self.assertEqual(response.status_code, 200)
                self._assert_no_secret(response.text)
                self.assertIn("***", response.text)

                # approvals 表（解析后的行与数据库原始 params 列）。
                row = self.daemon.store.get_approval(approval_request["id"])
                self.assertIsNotNone(row)
                assert row is not None
                self._assert_no_secret(json.dumps(row, ensure_ascii=False))
                with contextlib.closing(
                    sqlite3.connect(self.daemon.store.db_path)
                ) as connection:
                    raw_params = connection.execute(
                        "SELECT params FROM approvals WHERE id = ?",
                        (approval_request["id"],),
                    ).fetchone()[0]
                self.assertIn("***", str(raw_params))
                self._assert_no_secret(str(raw_params))

                # 批准并等待回合结束；工具执行收到的是原始参数。
                socket.send_json(
                    protocol.approval_response(
                        approval_request["id"], protocol.APPROVAL_ALLOW_ONCE
                    )
                )
                ended = False
                for _ in range(400):
                    message = socket.receive_json()
                    if message["type"] == protocol.SERVER_ERROR:
                        self.fail(f"daemon error: {message}")
                    if (
                        message["type"] == protocol.SERVER_EVENT
                        and message["name"] == protocol.EVENT_TURN_END
                    ):
                        ended = True
                        break
                self.assertTrue(ended, "turn did not end")
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["command"], SECRET_COMMAND)

            # tool.start 事件（落库后）与终态完整重放都不含密钥原文。
            events = self.daemon.store.list_events("s1", 0)
            self._assert_no_secret(json.dumps(events, ensure_ascii=False))
            tool_starts = [
                event
                for event in events
                if event["name"] == protocol.EVENT_TOOL_START
            ]
            self.assertTrue(tool_starts)
            tool_params_text = json.dumps(
                tool_starts[0]["data"]["params"], ensure_ascii=False
            )
            self.assertIn("***", tool_params_text)
            self._assert_no_secret(tool_params_text)
            self.assertIn(
                "curl -u ***",
                tool_starts[0]["data"]["params"]["command"],
            )

            final_seq = self.daemon.events.last_seq("s1")
            with self.client.websocket_connect("/ws") as final_replay:
                self._hello(final_replay, last_seq=0)
                frames = [final_replay.receive_json() for _ in range(final_seq)]
                self._assert_no_secret(json.dumps(frames, ensure_ascii=False))


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
