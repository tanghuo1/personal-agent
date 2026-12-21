"""C3 安全体检：collect_diagnostics 的 security 一节、/doctor 与接口不泄漏密钥。"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent import config as agent_config
from agent.diagnostics import collect_diagnostics
from agent.security_checks import collect_security_checks
from cli import commands
from daemon.schedule import ScheduleStore
from daemon.server import create_app
from daemon.store import Store

SECURITY_IDS = [
    "permission-mode",
    "unrestricted-workspace",
    "mail-withdraw-window",
    "browser-act-origins",
    "mobile-enabled",
    "mail-keyring",
    "agent-schedules",
    "workspace-overlap",
]

GATEWAY_SECRET = "c3-gateway-secret-do-not-return"
SEARCH_SECRET = "c3-search-secret-do-not-return"
MAIL_SECRET = "c3-mail-secret-do-not-return"


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _SecurityCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c3-security-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.closed = _closed_port()
        self.base_env = {
            "DATA_DIR": str(self.data_dir),
            "PERMISSION_MODE": "ask",
            "AGENT_WORKSPACE": "",
            "PERSONAL_AGENT_WORKSPACE": "",
            "MAIL_SEND_DELAY_SECONDS": "",
            "BROWSER_ACT_ORIGINS": "",
            "MOBILE_ENABLED": "",
            "MAIL_ACCOUNTS": "",
            "MAGPIE_BASE_URL": f"http://127.0.0.1:{self.closed}/v1",
            "MAGPIE_API_KEY": GATEWAY_SECRET,
            "OPENAI_API_KEY": "",
            "SEARCH_PROVIDER": "tavily",
            "SEARCH_API_KEY": SEARCH_SECRET,
            "APPDATA": str(self.root / "appdata"),
        }

    def _security(self, extra: dict[str, str] | None = None, *, data_dir: Path | None = None) -> dict:
        env = dict(self.base_env)
        if extra:
            env.update(extra)
        with mock.patch.dict(os.environ, env):
            settings = agent_config.get_settings()
            security = collect_security_checks(
                data_dir=data_dir or self.data_dir,
                settings=settings,
            )
            return {"security": security}

    def _report(self, extra: dict[str, str] | None = None, *, data_dir: Path | None = None) -> dict:
        env = dict(self.base_env)
        if extra:
            env.update(extra)
        with mock.patch.dict(os.environ, env):
            return collect_diagnostics(
                data_dir=data_dir or self.data_dir,
                gateway_timeout=0.2,
            )

    def _security_item(self, report: dict, item_id: str) -> dict:
        matches = [item for item in report["security"] if item["id"] == item_id]
        self.assertEqual(len(matches), 1, f"missing security item {item_id}")
        return matches[0]

    def assert_item_fields(self, item: dict) -> None:
        self.assertIn(item["status"], {"ok", "warn"})
        self.assertTrue(item["title"])
        self.assertTrue(item["summary"])
        self.assertTrue(item["why"])
        self.assertTrue(item["howToFix"])


class SecurityChecksTest(_SecurityCase):
    def test_01_permission_mode_warn_global_auto(self) -> None:
        report = self._security({"PERMISSION_MODE": "auto"})
        item = self._security_item(report, "permission-mode")
        self.assertEqual(item["status"], "warn")
        self.assert_item_fields(item)
        self.assertEqual(item["detail"]["globalMode"], "auto")

    def test_01_permission_mode_warn_sessions_auto(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1", model="m", permission_mode="auto")
        store.upsert_session("s2", model="m", permission_mode="auto")
        store.upsert_session("s3", model="m", permission_mode="ask")
        report = self._security({"PERMISSION_MODE": "ask"})
        item = self._security_item(report, "permission-mode")
        self.assertEqual(item["status"], "warn")
        self.assertEqual(item["detail"]["autoSessionCount"], 2)
        self.assertIn("2", item["summary"])

    def test_01_permission_mode_ok(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1", model="m", permission_mode="ask")
        report = self._security({"PERMISSION_MODE": "ask"})
        item = self._security_item(report, "permission-mode")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["autoSessionCount"], 0)
        self.assert_item_fields(item)

    def test_02_unrestricted_workspace_warn(self) -> None:
        report = self._security({"AGENT_WORKSPACE": "*"})
        item = self._security_item(report, "unrestricted-workspace")
        self.assertEqual(item["status"], "warn")
        self.assertTrue(item["detail"]["unrestricted"])
        self.assert_item_fields(item)

    def test_02_unrestricted_workspace_ok(self) -> None:
        report = self._security({"AGENT_WORKSPACE": str(self.workspace)})
        item = self._security_item(report, "unrestricted-workspace")
        self.assertEqual(item["status"], "ok")
        self.assertFalse(item["detail"]["unrestricted"])
        self.assert_item_fields(item)

    def test_03_withdraw_window_warn_zero(self) -> None:
        report = self._security({"MAIL_SEND_DELAY_SECONDS": "0"})
        item = self._security_item(report, "mail-withdraw-window")
        self.assertEqual(item["status"], "warn")
        self.assertEqual(item["detail"]["delaySeconds"], 0)
        self.assert_item_fields(item)

    def test_03_withdraw_window_ok_positive(self) -> None:
        report = self._security({"MAIL_SEND_DELAY_SECONDS": "30"})
        item = self._security_item(report, "mail-withdraw-window")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["delaySeconds"], 30)
        self.assert_item_fields(item)

    def test_04_browser_act_origins_warn(self) -> None:
        report = self._security({"BROWSER_ACT_ORIGINS": "example.com, shop.example.com"})
        item = self._security_item(report, "browser-act-origins")
        self.assertEqual(item["status"], "warn")
        self.assertEqual(item["detail"]["origins"], ["example.com", "shop.example.com"])
        self.assertIn("example.com", item["summary"])
        self.assert_item_fields(item)

    def test_04_browser_act_origins_ok(self) -> None:
        report = self._security({"BROWSER_ACT_ORIGINS": ""})
        item = self._security_item(report, "browser-act-origins")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["origins"], [])
        self.assert_item_fields(item)

    def test_05_mobile_enabled_warn(self) -> None:
        report = self._security({"MOBILE_ENABLED": "1"})
        item = self._security_item(report, "mobile-enabled")
        self.assertEqual(item["status"], "warn")
        self.assertTrue(item["detail"]["enabled"])
        self.assert_item_fields(item)

    def test_05_mobile_enabled_ok(self) -> None:
        report = self._security({"MOBILE_ENABLED": ""})
        item = self._security_item(report, "mobile-enabled")
        self.assertEqual(item["status"], "ok")
        self.assertFalse(item["detail"]["enabled"])
        self.assert_item_fields(item)

    def test_06_mail_plaintext_warn_and_secret_not_returned(self) -> None:
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "user": "tester@qq.com",
            "pass": MAIL_SECRET,
        }
        report = self._security({"MAIL_ACCOUNTS": json.dumps([account])})
        item = self._security_item(report, "mail-keyring")
        self.assertEqual(item["status"], "warn")
        self.assertGreaterEqual(item["detail"]["plaintextCount"], 1)
        self.assertNotIn(MAIL_SECRET, json.dumps(report, ensure_ascii=False))
        self.assert_item_fields(item)

    def test_06_mail_secret_ref_ok(self) -> None:
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "user": "tester@qq.com",
            "pass": "secret://mail/qq",
        }
        report = self._security({"MAIL_ACCOUNTS": json.dumps([account])})
        item = self._security_item(report, "mail-keyring")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["plaintextCount"], 0)
        self.assertNotIn("secret://", json.dumps(item["detail"]))
        self.assert_item_fields(item)

    def test_07_agent_schedules_warn(self) -> None:
        schedules = ScheduleStore(self.data_dir / "daemon" / "events.db")
        schedules.create("s1", "prompt-agent", "0 8 * * *", created_by="agent")
        schedules.create("s1", "prompt-user", "0 9 * * *", created_by="user")
        report = self._security()
        item = self._security_item(report, "agent-schedules")
        self.assertEqual(item["status"], "warn")
        self.assertEqual(item["detail"]["agentScheduleCount"], 1)
        self.assertIn("1", item["summary"])
        self.assert_item_fields(item)

    def test_07_agent_schedules_ok(self) -> None:
        schedules = ScheduleStore(self.data_dir / "daemon" / "events.db")
        schedules.create("s1", "prompt-user", "0 9 * * *", created_by="user")
        report = self._security()
        item = self._security_item(report, "agent-schedules")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["agentScheduleCount"], 0)
        self.assert_item_fields(item)

    def test_08_workspace_overlap_warn(self) -> None:
        env = {"AGENT_WORKSPACE": str(self.workspace)}
        with mock.patch("agent.config.is_frozen", return_value=True):
            report = self._security(env, data_dir=self.workspace / "data")
        item = self._security_item(report, "workspace-overlap")
        self.assertEqual(item["status"], "warn")
        self.assertTrue(item["detail"]["overlaps"])
        self.assert_item_fields(item)

    def test_08_workspace_overlap_normal(self) -> None:
        env = {"AGENT_WORKSPACE": str(self.workspace)}
        with mock.patch("agent.config.is_frozen", return_value=True):
            report = self._security(env, data_dir=self.data_dir)
        item = self._security_item(report, "workspace-overlap")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["detail"]["overlaps"], [])
        self.assert_item_fields(item)


class SecurityReportShapeTest(_SecurityCase):
    def test_report_has_exactly_eight_security_items(self) -> None:
        report = self._report()
        self.assertIsInstance(report["security"], list)
        self.assertEqual([item["id"] for item in report["security"]], SECURITY_IDS)
        # security 的「注意」不影响整体 ok（其余检查均无 error 时）。
        self.assertTrue(report["ok"])

    def test_security_warn_does_not_flip_overall_ok(self) -> None:
        report = self._report(
            {
                "PERMISSION_MODE": "auto",
                "MOBILE_ENABLED": "1",
                "BROWSER_ACT_ORIGINS": "example.com",
            }
        )
        statuses = [item["status"] for item in report["security"]]
        self.assertIn("warn", statuses)
        self.assertTrue(report["ok"])

    def test_endpoint_returns_security_without_any_secret(self) -> None:
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "user": "tester@qq.com",
            "pass": MAIL_SECRET,
        }
        env = dict(self.base_env)
        env.update(
            {
                "PERMISSION_MODE": "auto",
                "MOBILE_ENABLED": "1",
                "BROWSER_ACT_ORIGINS": "shop.example.com",
                "MAIL_SEND_DELAY_SECONDS": "0",
                "MAIL_ACCOUNTS": json.dumps([account]),
            }
        )
        with mock.patch.dict(os.environ, env):
            app = create_app(
                {
                    "data_dir": self.data_dir,
                    "web_dir": self.data_dir / "missing-web",
                }
            )
            client = TestClient(app)
            client.__enter__()
            try:
                response = client.get(
                    "/api/diagnostics",
                    headers={"X-PA-Token": app.state.daemon.token},
                )
            finally:
                client.__exit__(None, None, None)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([item["id"] for item in payload["security"]], SECURITY_IDS)
        self.assertIn("warn", [item["status"] for item in payload["security"]])
        rendered = response.text
        for secret in (MAIL_SECRET, GATEWAY_SECRET, SEARCH_SECRET):
            self.assertNotIn(secret, rendered)


class DoctorCommandTest(_SecurityCase):
    def test_doctor_prints_security_section_without_secrets(self) -> None:
        account = {
            "name": "qq",
            "imap_host": "imap.qq.com",
            "smtp_host": "smtp.qq.com",
            "user": "tester@qq.com",
            "pass": MAIL_SECRET,
        }
        env = dict(self.base_env)
        env.update(
            {
                "PERMISSION_MODE": "auto",
                "MOBILE_ENABLED": "1",
                "BROWSER_ACT_ORIGINS": "shop.example.com",
                "MAIL_SEND_DELAY_SECONDS": "0",
                "MAIL_ACCOUNTS": json.dumps([account]),
            }
        )
        with mock.patch.dict(os.environ, env):
            output = commands.dispatch_command("/doctor")
        self.assertNotIn("未识别的命令", output)
        self.assertIn("安全体检", output)
        self.assertIn("注意", output)
        self.assertIn("正常", output)
        self.assertIn("为什么", output)
        self.assertIn("怎么改", output)
        for keyword in ("权限模式", "全盘模式", "撤回窗口", "浏览器", "手机入口", "密钥库", "定时任务", "重叠"):
            self.assertIn(keyword, output)
        self.assertNotIn(MAIL_SECRET, output)
        self.assertNotIn(GATEWAY_SECRET, output)
        self.assertNotIn(SEARCH_SECRET, output)

    def test_doctor_available_on_desktop_command_endpoint(self) -> None:
        with mock.patch.dict(os.environ, self.base_env):
            app = create_app(
                {
                    "data_dir": self.data_dir,
                    "web_dir": self.data_dir / "missing-web",
                }
            )
            client = TestClient(app)
            client.__enter__()
            try:
                response = client.post(
                    "/api/command",
                    json={"text": "/doctor"},
                    headers={"X-PA-Token": app.state.daemon.token},
                )
            finally:
                client.__exit__(None, None, None)
        self.assertEqual(response.status_code, 200)
        self.assertIn("安全体检", response.json()["output"])


if __name__ == "__main__":
    unittest.main()
