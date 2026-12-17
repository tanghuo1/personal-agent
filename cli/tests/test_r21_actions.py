"""R21（阶段 E · F11）：操作记录页与后端 actions 表。

先红后绿：本文件在改动前运行会因 daemon.actions 缺失 / /api/actions 404 /
前端未提供操作记录页签而失败。
"""

from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import secrets  # noqa: E402
from agent.context import TurnContext  # noqa: E402
from daemon.schedule import default_db_path  # noqa: E402
from daemon.server import create_app  # noqa: E402
from tools import registry  # noqa: E402


def _ok_handler(params: dict) -> dict:
    return {"ok": True, "data": {"handler_called": True}, "message": "ok"}


def _fail_handler(params: dict) -> dict:
    return {"ok": False, "data": {}, "message": "模拟失败"}


def _boom_handler(params: dict) -> dict:
    raise RuntimeError("handler 爆炸")


class _ActionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r21-actions-")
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
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)
        self._saved_known = set(secrets._KNOWN_VALUES)
        self.addCleanup(self._restore_known)

    def _restore_known(self) -> None:
        secrets._KNOWN_VALUES.clear()
        secrets._KNOWN_VALUES.update(self._saved_known)

    def _invoke(
        self,
        name: str,
        params: dict,
        handler=_ok_handler,
    ) -> dict:
        """用桩 handler 替换注册表里同名工具并经 get_handler 执行。"""
        spec = registry.TOOL_REGISTRY[name]
        patched = dataclasses.replace(spec, handler=handler)
        with mock.patch.dict(registry.TOOL_REGISTRY, {name: patched}):
            fn = registry.get_handler(name)
            assert fn is not None
            return fn(params)


class ActionRecordingTests(_ActionTestBase):
    def test_every_capability_class_is_recorded(self) -> None:
        from daemon import actions as actions_store

        cases = [
            (
                "write_file",
                {"path": "notes/a.md", "content": "a\nb\n"},
                "write_workspace",
            ),
            (
                "write_file",
                {"path": "../outside-escape/secret.txt", "content": "x"},
                "write_outside",
            ),
            ("read_text_file", {"path": "README.md"}, "read_local"),
            ("web_search", {"query": "tiktok"}, "read_external"),
            ("run_shell", {"command": "python -c \"print(1)\""}, "execute"),
            (
                "mail_send",
                {"to": "a@b.com", "subject": "周报", "body": "正文内容"},
                "send_external",
            ),
            ("schedule_create", {"cron": "0 8 * * *", "prompt": "每日汇报"}, "persist"),
            ("calendar_remove", {"id": "evt-001"}, "delete"),
        ]
        before = len(actions_store.list_actions())
        for index, (tool, params, expected_cap) in enumerate(cases):
            with self.subTest(tool=tool, capability=expected_cap):
                with mock.patch.object(
                    registry, "known_recipients", return_value={"a@b.com"}
                ):
                    with registry.action_context(session_id="sess-all"):
                        self._invoke(tool, params)
                rows = actions_store.list_actions()
                self.assertEqual(len(rows), before + index + 1)
                latest = rows[0]
                self.assertEqual(latest["tool"], tool)
                self.assertIn(expected_cap, latest["capabilities"])
                self.assertEqual(latest["result"], "ok")
                self.assertTrue(latest["id"])
                self.assertGreater(latest["ts"], 0)

    def test_failure_and_exception_are_recorded_as_error(self) -> None:
        from daemon import actions as actions_store

        with registry.action_context(session_id="sess-err"):
            self._invoke("run_shell", {"command": "false"}, handler=_fail_handler)
        latest = actions_store.list_actions()[0]
        self.assertEqual(latest["tool"], "run_shell")
        self.assertEqual(latest["result"], "error")

        with registry.action_context(session_id="sess-err"):
            with self.assertRaises(RuntimeError):
                self._invoke("run_shell", {"command": "boom"}, handler=_boom_handler)
        latest = actions_store.list_actions()[0]
        self.assertEqual(latest["tool"], "run_shell")
        self.assertEqual(latest["result"], "error")

    def test_summary_examples_and_no_body(self) -> None:
        from daemon import actions as actions_store

        content = "line1\nline2\nline3\n" + "x\n" * 39
        with registry.action_context(session_id="sess-sum"):
            self._invoke(
                "write_file",
                {"path": "notes/plan.md", "content": content},
            )
        write_row = actions_store.list_actions()[0]
        self.assertEqual(write_row["summary"], "写入 notes/plan.md（+42 行）")
        self.assertIn("notes/plan.md", write_row["target"])

        body = "这是邮件正文，不应进入操作记录"
        with registry.action_context(session_id="sess-sum"):
            with mock.patch.object(
                registry, "known_recipients", return_value={"a@b.com"}
            ):
                self._invoke(
                    "mail_send",
                    {"to": "a@b.com", "subject": "话题 X", "body": body},
                )
        mail_row = actions_store.list_actions()[0]
        self.assertEqual(mail_row["summary"], "发送邮件给 a@b.com：主题 话题 X")
        self.assertEqual(mail_row["target"], "a@b.com")
        self.assertNotIn(body, str(mail_row))

    def test_secret_params_are_redacted(self) -> None:
        from daemon import actions as actions_store

        known = "known-secret-value-please-redact"
        secrets.register_secret_value(known)
        sk_key = "sk-" + "Z" * 24
        command = f"curl -H 'Authorization: Bearer abc123token' --key {sk_key} --pw {known}"
        with registry.action_context(session_id="sess-redact"):
            self._invoke("run_shell", {"command": command})
            with mock.patch.object(
                registry, "known_recipients", return_value={"a@b.com"}
            ):
                self._invoke(
                    "mail_send",
                    {
                        "to": "a@b.com",
                        "subject": f"密钥 {sk_key}",
                        "body": f"正文含 {known}",
                    },
                )
        rows = actions_store.list_actions()
        blob = repr(rows)
        for needle in (known, sk_key, "Bearer abc123token"):
            self.assertNotIn(needle, blob)

        # 直接读库确认没有任何列落盘密钥。
        db = sqlite3.connect(str(default_db_path()))
        try:
            raw_rows = db.execute("SELECT * FROM actions").fetchall()
        finally:
            db.close()
        flat = repr(raw_rows)
        for needle in (known, sk_key, "Bearer abc123token"):
            self.assertNotIn(needle, flat)

    def test_session_turn_and_approved_by_from_context(self) -> None:
        from daemon import actions as actions_store

        with registry.action_context(session_id="sess-1", turn_id="turn-1"):
            self._invoke("run_shell", {"command": "echo one"})
        row = actions_store.list_actions()[0]
        self.assertEqual(row["session_id"], "sess-1")
        self.assertEqual(row["turn_id"], "turn-1")
        self.assertEqual(row["approved_by"], "")

        with registry.action_context(session_id="sess-1", turn_id="turn-2"):
            with registry.approved_tool_call("run_shell"):
                self._invoke("run_shell", {"command": "echo two"})
        row = actions_store.list_actions()[0]
        self.assertEqual(row["turn_id"], "turn-2")
        self.assertEqual(row["approved_by"], "user")

    def test_graph_tool_node_uses_turn_context(self) -> None:
        from daemon import actions as actions_store

        state = {
            "pending_tool_calls": [
                {"name": "run_shell", "params": {"command": "echo graph"}}
            ],
            "tool_results": [],
            "context": TurnContext(session_id="sess-graph", turn_id="turn-graph"),
            "mode": "normal",
        }
        with mock.patch(
            "agent.graph.check_tool_permission", return_value=None
        ):
            spec = registry.TOOL_REGISTRY["run_shell"]
            patched = dataclasses.replace(spec, handler=_ok_handler)
            with mock.patch.dict(registry.TOOL_REGISTRY, {"run_shell": patched}):
                agent.graph.tool_node(state)
        row = actions_store.list_actions()[0]
        self.assertEqual(row["session_id"], "sess-graph")
        self.assertEqual(row["turn_id"], "turn-graph")

    def test_90_day_retention_cleanup(self) -> None:
        from daemon import actions as actions_store

        actions_store.purge_expired()
        now = time.time()
        old_ts = now - 91 * 86400
        fresh_ts = now - 89 * 86400
        db = sqlite3.connect(str(default_db_path()))
        try:
            with db:
                db.execute(
                    "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        "old-1",
                        old_ts,
                        "s1",
                        "t1",
                        "run_shell",
                        '["execute"]',
                        "旧记录",
                        "",
                        "",
                        "ok",
                    ),
                )
                db.execute(
                    "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        "fresh-1",
                        fresh_ts,
                        "s1",
                        "t1",
                        "run_shell",
                        '["execute"]',
                        "新记录",
                        "",
                        "",
                        "ok",
                    ),
                )
        finally:
            db.close()
        self.assertEqual(actions_store.purge_expired(), 1)
        ids = [row["id"] for row in actions_store.list_actions()]
        self.assertNotIn("old-1", ids)
        self.assertIn("fresh-1", ids)

        # 新记录写入时顺带清理过期行。
        db = sqlite3.connect(str(default_db_path()))
        try:
            with db:
                db.execute(
                    "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        "old-2",
                        old_ts,
                        "s1",
                        "t1",
                        "run_shell",
                        '["execute"]',
                        "旧记录2",
                        "",
                        "",
                        "ok",
                    ),
                )
        finally:
            db.close()
        with registry.action_context(session_id="sess-retention"):
            self._invoke("run_shell", {"command": "python -c \"print(1)\""})
        ids = [row["id"] for row in actions_store.list_actions()]
        self.assertNotIn("old-2", ids)


class ActionApiTests(_ActionTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}

    def _seed(self) -> None:
        from daemon import actions as actions_store

        with registry.action_context(session_id="s1", turn_id="t1"):
            self._invoke("run_shell", {"command": "python -c \"print(1)\""})
        with mock.patch.object(
            registry, "known_recipients", return_value={"a@b.com"}
        ):
            with registry.action_context(session_id="s2", turn_id="t2"):
                self._invoke(
                    "mail_send", {"to": "a@b.com", "subject": "周报", "body": "x"}
                )
        self.assertEqual(len(actions_store.list_actions()), 2)

    def test_actions_endpoint_requires_token(self) -> None:
        response = self.client.get("/api/actions")
        self.assertEqual(response.status_code, 401)
        response = self.client.post("/api/actions/clear")
        self.assertEqual(response.status_code, 401)

    def test_list_and_filters(self) -> None:
        self._seed()
        response = self.client.get("/api/actions", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["actions"]), 2)
        first = payload["actions"][0]
        self.assertEqual(first["sessionId"], "s2")
        self.assertEqual(first["turnId"], "t2")
        self.assertEqual(first["tool"], "mail_send")
        self.assertEqual(first["result"], "ok")
        self.assertIn("send_external", first["capabilities"])
        self.assertEqual(first["summary"], "发送邮件给 a@b.com：主题 周报")
        self.assertNotIn("body", first)

        by_session = self.client.get(
            "/api/actions?session=s1", headers=self.headers
        ).json()["actions"]
        self.assertEqual([row["tool"] for row in by_session], ["run_shell"])

        by_cap = self.client.get(
            "/api/actions?capability=send_external", headers=self.headers
        ).json()["actions"]
        self.assertEqual([row["tool"] for row in by_cap], ["mail_send"])

        since = self.client.get(
            f"/api/actions?since={time.time() + 60}", headers=self.headers
        ).json()["actions"]
        self.assertEqual(since, [])

    def test_since_validation(self) -> None:
        response = self.client.get("/api/actions?since=not-a-time", headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_clear_actions(self) -> None:
        self._seed()
        response = self.client.post("/api/actions/clear", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["deleted"], 2)
        listed = self.client.get("/api/actions", headers=self.headers).json()
        self.assertEqual(listed["actions"], [])


if __name__ == "__main__":
    unittest.main()
