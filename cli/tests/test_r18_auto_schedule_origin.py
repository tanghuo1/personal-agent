"""R18：auto 模式定位、模式 × tainted 拦截矩阵、定时任务 created_by 来源与迁移。

先红后绿：新增用例在改动前的代码上必须失败（迁移/来源/模式/通知/前端标记）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sqlite3
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config, graph  # noqa: E402
from daemon import notifications, protocol  # noqa: E402
from daemon.schedule import ScheduleStore  # noqa: E402
from daemon.server import create_app  # noqa: E402
from tools import registry, schedule_tools  # noqa: E402


def _sentinel_handler(params: dict) -> dict:
    return {"ok": True, "data": {"handler_called": True}, "message": "called"}


_HIGH_RISK_CALLS: dict[str, dict] = {
    "run_shell": {"command": 'python -c "print(1)"'},
    "mail_send": {
        "to": "known@example.com",
        "subject": "周报",
        "body": "正文",
    },
    "schedule_create": {"cron": "0 8 * * *", "prompt": "每天汇报"},
    "calendar_remove": {"id": "evt_001"},
}


class R18ModeMatrixTests(unittest.TestCase):
    """默认模式保持 ask；三种模式 × tainted 真/假的拦截矩阵。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r18-matrix-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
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

    def test_default_permission_mode_is_ask(self) -> None:
        with mock.patch.dict(os.environ, {"PERMISSION_MODE": ""}, clear=False):
            self.assertEqual(config.DEFAULT_PERMISSION_MODE, config.PERMISSION_MODE_ASK)
            self.assertEqual(config.get_permission_mode(), config.PERMISSION_MODE_ASK)

    def test_modes_by_tainted_interception_matrix(self) -> None:
        registry.set_tainted(False)
        with mock.patch.object(
            registry, "known_recipients", return_value={"known@example.com"}
        ):
            for mode in (
                config.PERMISSION_MODE_READONLY,
                config.PERMISSION_MODE_ASK,
                config.PERMISSION_MODE_AUTO,
            ):
                for tainted in (False, True):
                    for name, params in _HIGH_RISK_CALLS.items():
                        spec = registry.TOOL_REGISTRY[name]
                        patched = dataclasses.replace(spec, handler=_sentinel_handler)
                        with mock.patch.dict(
                            registry.TOOL_REGISTRY, {name: patched}
                        ):
                            with registry.tainted_scope(tainted):
                                result = graph._execute_tool(
                                    name, dict(params), permission_mode=mode
                                )
                        label = f"mode={mode} tainted={tainted} tool={name}"
                        with self.subTest(label):
                            if mode == config.PERMISSION_MODE_READONLY:
                                self.assertIs(result["ok"], False, result)
                                self.assertEqual(
                                    result["data"].get("permission_blocked"),
                                    "readonly",
                                    result,
                                )
                            elif mode == config.PERMISSION_MODE_ASK:
                                # ask 在未 tainted 时也需确认；tainted 时同样拦截。
                                self.assertIs(result["ok"], False, result)
                                self.assertIs(
                                    result["data"].get("needs_confirmation"),
                                    True,
                                    result,
                                )
                            elif not tainted:
                                # auto 只在未 tainted 时免确认。
                                self.assertIs(result["ok"], True, result)
                                self.assertIs(
                                    result["data"].get("handler_called"),
                                    True,
                                    result,
                                )
                            else:
                                # auto 在 tainted 下与 ask 一致：拦截并要求确认。
                                self.assertIs(result["ok"], False, result)
                                self.assertIs(
                                    result["data"].get("needs_confirmation"),
                                    True,
                                    result,
                                )
                                self.assertEqual(
                                    result["data"].get("reason"),
                                    "tainted",
                                    result,
                                )


class R18ScheduleOriginTests(unittest.TestCase):
    """created_by 来源标记、工具默认写入与旧库补列迁移。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r18-origin-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root / "data")},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_tool_created_schedule_is_agent_and_store_default_is_user(self) -> None:
        result = schedule_tools.schedule_create(
            {"cron": "0 8 * * *", "prompt": "每天汇报", "name": "晨报"}
        )
        self.assertTrue(result["ok"], result)
        store = ScheduleStore(Path(os.environ["DATA_DIR"]) / "daemon" / "events.db")
        tool_row = store.get(result["data"]["id"])
        self.assertIsNotNone(tool_row)
        self.assertEqual(tool_row["created_by"], "agent")

        user_row = store.create("s1", "用户任务", "0 9 * * *", name="人工")
        self.assertEqual(user_row["created_by"], "user")

        agent_row = store.create(
            "s1", "助手任务", "0 10 * * *", name="助手", created_by="agent"
        )
        self.assertEqual(agent_row["created_by"], "agent")
        self.assertEqual(store.get(agent_row["id"])["created_by"], "agent")

    def test_old_schedules_table_migration_adds_column_with_backup(self) -> None:
        data_dir = self.root / "old-data"
        db_path = data_dir / "daemon" / "events.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(db_path))
        try:
            connection.executescript(
                """
                CREATE TABLE schedules (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    cron TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_run_at REAL,
                    next_run_at REAL,
                    name TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX schedules_due_idx
                    ON schedules(enabled, next_run_at);
                INSERT INTO schedules(
                    id, session_id, prompt, cron, enabled, created_at,
                    last_run_at, next_run_at, name
                ) VALUES (
                    'old1', 's1', '旧任务', '0 8 * * *', 1, 1000,
                    NULL, 2000, '旧名'
                );
                """
            )
            connection.commit()
        finally:
            connection.close()

        store = ScheduleStore(db_path)
        check_conn = sqlite3.connect(str(db_path))
        try:
            columns = {
                str(row[1])
                for row in check_conn.execute(
                    "PRAGMA table_info(schedules)"
                ).fetchall()
            }
        finally:
            check_conn.close()
        self.assertIn("created_by", columns)
        old = store.get("old1")
        self.assertIsNotNone(old)
        self.assertEqual(old["created_by"], "user")
        self.assertEqual(old["name"], "旧名")

        backup_dir = data_dir / "backups"
        backups = sorted(backup_dir.glob("*.zip"))
        self.assertEqual(len(backups), 1, backups)
        with zipfile.ZipFile(backups[0]) as archive:
            self.assertIn("daemon/events.db", archive.namelist())
            raw = archive.read("daemon/events.db")
        snapshot = self.root / "snapshot.db"
        snapshot.write_bytes(raw)
        snap_conn = sqlite3.connect(str(snapshot))
        try:
            snap_columns = {
                str(row[1])
                for row in snap_conn.execute("PRAGMA table_info(schedules)").fetchall()
            }
            self.assertNotIn("created_by", snap_columns, "备份应发生在 ALTER 之前")
        finally:
            snap_conn.close()

        # 幂等：再次打开不报错、不重复建备份、存量数据仍在。
        store_again = ScheduleStore(db_path)
        self.assertEqual(store_again.get("old1")["created_by"], "user")
        self.assertEqual(sorted(backup_dir.glob("*.zip")), backups)

        created = store_again.create(
            "s2", "新任务", "* * * * *", created_by="agent"
        )
        self.assertEqual(created["created_by"], "agent")


class _AgentRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.request_approval = False
        self.approval_decision: object = None

    def __call__(self, text: str, **kwargs):
        context = kwargs.get("context")
        self.calls.append(
            {
                "text": text,
                "permission": getattr(context, "permission_mode", None),
            }
        )
        callbacks = kwargs.get("callbacks")
        if callbacks is not None:
            callbacks.fire_chunk("reply")
        if self.request_approval:
            handler = kwargs.get("approval_handler")
            self.approval_decision = handler(
                "schedule_create",
                {"cron": "* * * * *", "prompt": "定时检查"},
                {
                    "message": "需要用户确认后才能执行",
                    "data": {
                        "needs_confirmation": True,
                        "tool": "schedule_create",
                    },
                },
            )
        return "完成"


class R18DaemonScheduleTests(unittest.TestCase):
    """daemon 侧：/api/schedules 来源、两种来源的模式与审批通知。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r18-daemon-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "BARK_KEY": "",
            "NTFY_TOPIC": "",
            "FEISHU_WEBHOOK_URL": "",
            "MAIL_ACCOUNTS": "",
            "NOTIFY_DESKTOP": "0",
            "OUTBOUND_PROXY": "",
            "MCP_ENABLED": "0",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = create_app(
            {
                "data_dir": self.root,
                "web_dir": self.root / "missing-web",
                "schedule_tick_seconds": 3600,
                "approval_timeout": 5.0,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}
        # 每次 tick 用同一个固定时刻；若像以前那样每次重新取 time.time()+3600，
        # 两次 tick 之间跨过整分钟会让 * * * * * 的旧任务再次到期（返回 2）。
        self._tick_now = time.time() + 3600
        self.recorder = _AgentRecorder()
        agent_patch = mock.patch(
            "daemon.runtime.run_agent", side_effect=self.recorder
        )
        agent_patch.start()
        self.addCleanup(agent_patch.stop)

    def _tick(self) -> int:
        return asyncio.run(self.daemon.tick_schedules(now=self._tick_now))

    def _wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("等待条件超时")

    def _wait_idle(self, session_id: str, calls: int) -> None:
        self._wait_for(
            lambda: (
                len(self.recorder.calls) >= calls
                and not self.daemon.runtime.is_streaming(session_id)
            )
        )
        # 等定时结果通知线程落库，避免临时目录清理与 SQLite 写并发。
        self._wait_for(
            lambda: sum(
                1
                for item in notifications.list_notifications()
                if item["source"] == "schedule"
            )
            >= calls
        )

    def test_api_and_tool_created_by_payload(self) -> None:
        response = self.client.post(
            "/api/schedules",
            json={
                "sessionId": "s-api",
                "prompt": "API 创建",
                "cron": "0 8 * * *",
                "name": "API 任务",
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["schedule"]["createdBy"], "user")

        tool_result = schedule_tools.schedule_create(
            {"cron": "0 9 * * *", "prompt": "助手创建", "name": "助手任务"}
        )
        self.assertTrue(tool_result["ok"], tool_result)

        listed = self.client.get("/api/schedules", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        rows = {item["name"]: item for item in listed.json()["schedules"]}
        self.assertEqual(rows["API 任务"]["createdBy"], "user")
        self.assertEqual(rows["助手任务"]["createdBy"], "agent")

    def test_agent_schedule_forces_ask_and_user_schedule_inherits_auto(self) -> None:
        self.daemon.store.upsert_session("s-mode", model="m1", permission_mode="auto")
        self.daemon.schedules.create(
            "s-mode", "用户人工任务", "* * * * *", name="人工任务"
        )
        self.assertEqual(self._tick(), 1)
        self._wait_idle("s-mode", 1)
        self.assertEqual(self.recorder.calls[-1]["permission"], "auto")

        self.daemon.schedules.create(
            "s-mode",
            "助手创建的任务",
            "* * * * *",
            name="助手任务",
            created_by="agent",
        )
        self.assertEqual(self._tick(), 1)
        self._wait_idle("s-mode", 2)
        self.assertEqual(self.recorder.calls[-1]["permission"], "ask")
        session = self.daemon.store.get_session("s-mode")
        self.assertEqual(session["permission_mode"], "auto")

    def test_agent_schedule_confirmation_queues_approval_and_notifies(self) -> None:
        self.daemon.store.upsert_session("s-agent", model="m1", permission_mode="auto")
        created = self.daemon.schedules.create(
            "s-agent",
            "需要确认的任务",
            "* * * * *",
            name="助手任务",
            created_by="agent",
        )
        self.recorder.request_approval = True
        self.assertEqual(self._tick(), 1)

        def ready():
            pending = self.daemon.approvals.pending("s-agent")
            notices = [
                item
                for item in notifications.list_notifications()
                if item["source"] == "approval"
            ]
            if pending and notices:
                return pending, notices
            return None

        pending, notices = self._wait_for(ready)
        approval = pending[0]
        self.assertEqual(approval["tool"], "schedule_create")
        stored = self.daemon.store.pending_approvals("s-agent")
        self.assertTrue(
            any(row["id"] == approval["id"] for row in stored),
            stored,
        )
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["schedule_id"], created["id"])
        self.assertEqual(notices[0]["session_id"], "s-agent")
        self.assertIn("确认", notices[0]["title"])
        self.assertIn("schedule_create", notices[0]["body"])

        self.daemon.approvals.resolve(approval["id"], protocol.APPROVAL_DENY)
        self._wait_idle("s-agent", 1)
        self.assertEqual(self.recorder.calls[0]["permission"], "ask")
        self.assertIn("deny", str(self.recorder.approval_decision))


if __name__ == "__main__":
    unittest.main()
