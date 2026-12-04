"""P3-3 daemon ops API: /api/tasks, /api/mcp, /api/mcp/reload, /api/logs.

Offline only: temp dirs, no network, no Magpie. The background task manager
and the MCP bridge are injected through patched module functions, so no shell
command and no MCP server is ever started.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent.skills import PromptScan, PromptTemplate, Skill, SkillScan
from agent.tasks import BackgroundTask, BackgroundTaskManager
from daemon.server import (
    DEFAULT_LOG_LINES,
    MAX_LOG_LINES,
    MAX_PROJECT_RULE_BYTES,
    create_app,
)


def _ok_result(stdout: str = "hi\n", exit_code: int = 0) -> dict:
    """A canned ``run_shell`` success payload."""
    return {
        "ok": True,
        "data": {"stdout": stdout, "stderr": "", "exit_code": exit_code},
        "message": "",
    }


def _fail_result(message: str = "命令失败") -> dict:
    """A canned ``run_shell`` failure payload."""
    return {"ok": False, "data": {}, "message": message}


class DaemonP3OpsTest(unittest.TestCase):
    """HTTP surface of the P3-3 operations endpoints."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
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

    # -- auth -------------------------------------------------------------

    def test_all_endpoints_require_a_token(self) -> None:
        endpoints = [
            ("GET", "/api/tasks"),
            ("GET", "/api/tools"),
            ("GET", "/api/memory"),
            ("GET", "/api/project-rules"),
            ("GET", "/api/mcp"),
            ("POST", "/api/mcp/reload"),
            ("GET", "/api/logs?name=agent"),
            ("GET", "/api/logs?name=shell"),
        ]
        for method, url in endpoints:
            with self.subTest(url=url):
                response = self.client.request(method, url)
                self.assertEqual(response.status_code, 401)

    def test_wrong_token_is_rejected(self) -> None:
        response = self.client.get("/api/tasks", headers={"X-PA-Token": "nope"})
        self.assertEqual(response.status_code, 401)

    # -- /api/tasks -------------------------------------------------------

    def test_tasks_returns_records_and_active_count(self) -> None:
        manager = BackgroundTaskManager(max_tasks=1, timeout_s=5)
        self.addCleanup(manager.shutdown)
        with mock.patch("tools.shell_tool.run_shell", return_value=_ok_result()):
            task = manager.submit("echo hi")
            manager.wait(task.id, timeout=5)
            with mock.patch("agent.tasks.get_manager", return_value=manager):
                response = self.client.get("/api/tasks", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["active"], 0)
        self.assertEqual(len(payload["tasks"]), 1)

        record = payload["tasks"][0]
        self.assertEqual(record["id"], task.id)
        self.assertEqual(record["command"], "echo hi")
        self.assertEqual(record["status"], "ok")
        self.assertIsNotNone(record["startedAt"])
        self.assertIsNotNone(record["endedAt"])
        self.assertIsInstance(record["durationS"], float)
        self.assertEqual(record["exitCode"], 0)
        self.assertEqual(record["error"], "")
        self.assertEqual(record["output"], "hi\n")

    def test_tasks_reports_a_failed_task(self) -> None:
        manager = BackgroundTaskManager(max_tasks=1, timeout_s=5)
        self.addCleanup(manager.shutdown)
        with mock.patch("tools.shell_tool.run_shell", return_value=_fail_result()):
            task = manager.submit("boom")
            manager.wait(task.id, timeout=5)
            with mock.patch("agent.tasks.get_manager", return_value=manager):
                response = self.client.get("/api/tasks", headers=self.headers)
        payload = response.json()
        self.assertEqual(payload["active"], 0)
        record = payload["tasks"][0]
        self.assertEqual(record["status"], "error")
        self.assertIsNone(record["exitCode"])
        self.assertEqual(record["error"], "命令失败")

    def test_tasks_counts_running_tasks_as_active(self) -> None:
        manager = BackgroundTaskManager(max_tasks=1, timeout_s=5)
        self.addCleanup(manager.shutdown)
        started = threading.Event()
        release = threading.Event()

        def _blocking_shell(_params: dict) -> dict:
            started.set()
            release.wait(timeout=5)
            return _ok_result()

        with mock.patch("tools.shell_tool.run_shell", side_effect=_blocking_shell):
            task = manager.submit("sleep 5")
            self.assertTrue(started.wait(timeout=5))
            with mock.patch("agent.tasks.get_manager", return_value=manager):
                response = self.client.get("/api/tasks", headers=self.headers)
            release.set()
        payload = response.json()
        self.assertEqual(payload["active"], 1)
        self.assertEqual(payload["tasks"][0]["status"], "running")
        self.assertIsNone(payload["tasks"][0]["endedAt"])
        manager.wait(task.id, timeout=5)

    def test_tasks_is_empty_without_background_tasks(self) -> None:
        manager = BackgroundTaskManager(max_tasks=1, timeout_s=5)
        self.addCleanup(manager.shutdown)
        with mock.patch("agent.tasks.get_manager", return_value=manager):
            response = self.client.get("/api/tasks", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"tasks": [], "active": 0})

    # -- /api/mcp ---------------------------------------------------------

    def test_mcp_status_maps_the_bridge_summary(self) -> None:
        status = {
            "enabled": True,
            "servers": [
                {
                    "name": "filesystem",
                    "status": "online",
                    "error": None,
                    "tools": ["read_file", "write_file"],
                    "prompts": ["summarize"],
                    "prompt_count": 1,
                },
                {
                    "name": "remote",
                    "status": "offline",
                    "error": "连接失败",
                    "tools": [],
                    "prompts": [],
                    "prompt_count": 0,
                },
            ],
            "tool_count": 2,
            "prompt_count": 1,
            "errors": ["remote: 连接失败"],
        }
        with mock.patch("agent.mcp_bridge.get_mcp_status", return_value=status):
            response = self.client.get("/api/mcp", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["toolCount"], 2)
        self.assertEqual(payload["promptCount"], 1)
        self.assertEqual(payload["errors"], ["remote: 连接失败"])
        server = payload["servers"][0]
        self.assertEqual(server["name"], "filesystem")
        self.assertEqual(server["status"], "online")
        self.assertEqual(server["tools"], ["read_file", "write_file"])
        self.assertEqual(server["prompts"], ["summarize"])
        self.assertEqual(server["promptCount"], 1)
        self.assertIsNone(server["error"])
        self.assertEqual(payload["servers"][1]["error"], "连接失败")

    def test_mcp_status_without_servers(self) -> None:
        status = {
            "enabled": False,
            "servers": [],
            "tool_count": 0,
            "prompt_count": 0,
            "errors": [],
        }
        with mock.patch("agent.mcp_bridge.get_mcp_status", return_value=status):
            response = self.client.get("/api/mcp", headers=self.headers)
        payload = response.json()
        self.assertFalse(payload["enabled"])
        self.assertEqual(payload["servers"], [])
        self.assertEqual(payload["toolCount"], 0)

    def test_mcp_reload_restarts_the_bridge(self) -> None:
        calls: list[str] = []
        status = {
            "enabled": True,
            "servers": [
                {
                    "name": "filesystem",
                    "status": "online",
                    "error": None,
                    "tools": ["read_file"],
                    "prompts": [],
                    "prompt_count": 0,
                }
            ],
            "tool_count": 1,
            "prompt_count": 0,
            "errors": [],
        }

        def _shutdown() -> None:
            calls.append("shutdown")

        def _init() -> dict:
            calls.append("init")
            return status

        with mock.patch("agent.mcp_bridge.shutdown_mcp", side_effect=_shutdown), mock.patch(
            "agent.mcp_bridge.init_mcp", side_effect=_init
        ), mock.patch(
            "agent.mcp_bridge.get_mcp_status", return_value=status
        ):
            response = self.client.post("/api/mcp/reload", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, ["shutdown", "init"])
        payload = response.json()
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["toolCount"], 1)
        self.assertEqual(payload["servers"][0]["name"], "filesystem")

    # -- /api/logs --------------------------------------------------------

    def _write_shell_log(self, count: int) -> Path:
        path = self.data_dir / "shell.log"
        path.write_text(
            "".join(f"line {index}\n" for index in range(count)), encoding="utf-8"
        )
        return path

    def test_logs_tails_the_shell_log(self) -> None:
        path = self._write_shell_log(5)
        response = self.client.get("/api/logs?name=shell", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["name"], "shell")
        self.assertEqual(payload["path"], str(path))
        self.assertEqual(payload["lines"], [f"line {index}" for index in range(5)])

    def test_logs_limits_the_number_of_lines(self) -> None:
        self._write_shell_log(10)
        response = self.client.get("/api/logs?name=shell&lines=3", headers=self.headers)
        payload = response.json()
        self.assertEqual(payload["lines"], ["line 7", "line 8", "line 9"])

    def test_logs_caps_the_line_count(self) -> None:
        self._write_shell_log(3)
        response = self.client.get(
            f"/api/logs?name=shell&lines={MAX_LOG_LINES + 500}", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["lines"]), 3)

    def test_logs_uses_the_default_line_count(self) -> None:
        self._write_shell_log(DEFAULT_LOG_LINES + 50)
        response = self.client.get("/api/logs?name=shell", headers=self.headers)
        lines = response.json()["lines"]
        self.assertEqual(len(lines), DEFAULT_LOG_LINES)
        self.assertEqual(lines[-1], f"line {DEFAULT_LOG_LINES + 49}")

    def test_logs_reads_the_agent_log(self) -> None:
        log_file = self.data_dir / "agent.log"
        log_file.write_text("alpha\nbeta\n", encoding="utf-8")
        settings = mock.Mock()
        settings.log_file = log_file
        with mock.patch("agent.config.get_settings", return_value=settings):
            response = self.client.get("/api/logs?name=agent", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["name"], "agent")
        self.assertEqual(payload["path"], str(log_file))
        self.assertEqual(payload["lines"], ["alpha", "beta"])

    def test_logs_missing_file_is_404(self) -> None:
        response = self.client.get("/api/logs?name=shell", headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_logs_rejects_an_unknown_name(self) -> None:
        response = self.client.get("/api/logs?name=secret", headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_logs_rejects_a_traversal_name(self) -> None:
        for name in ("../secret", "..%2fsecret", "agent/../secret", "/etc/passwd"):
            with self.subTest(name=name):
                response = self.client.get(
                    f"/api/logs", params={"name": name}, headers=self.headers
                )
                self.assertEqual(response.status_code, 400)

    def test_logs_rejects_a_bad_line_count(self) -> None:
        self._write_shell_log(1)
        response = self.client.get("/api/logs?name=shell&lines=abc", headers=self.headers)
        self.assertEqual(response.status_code, 400)
        response = self.client.get("/api/logs?name=shell&lines=0", headers=self.headers)
        self.assertEqual(response.status_code, 400)
        response = self.client.get("/api/logs?name=shell&lines=-5", headers=self.headers)
        self.assertEqual(response.status_code, 400)


    # -- /api/tools -------------------------------------------------------

    def test_tools_returns_schema_and_skill_summaries(self) -> None:
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "read one file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        skills = SkillScan(
            skills=[
                Skill(
                    name="pdf",
                    description="read pdf",
                    body="SECRET SKILL BODY",
                    path=Path("skills/pdf/SKILL.md"),
                    source="project",
                )
            ],
            warnings=["skill warning"],
        )
        prompts = PromptScan(
            templates=[
                PromptTemplate(
                    name="review",
                    description="review code",
                    body="SECRET PROMPT BODY",
                    path=Path("prompts/review.md"),
                    source="user",
                )
            ],
            warnings=["prompt warning"],
        )
        with mock.patch(
            "tools.registry.get_tool_schemas", return_value=schemas
        ), mock.patch(
            "agent.skills.scan_skills", return_value=skills
        ), mock.patch(
            "agent.skills.scan_prompts", return_value=prompts
        ):
            response = self.client.get("/api/tools", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload["tools"],
            [
                {
                    "name": "read_file",
                    "description": "read one file",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        )
        self.assertEqual(
            payload["skills"],
            [{"name": "pdf", "description": "read pdf", "source": "project"}],
        )
        self.assertEqual(
            payload["prompts"],
            [{"name": "review", "description": "review code", "source": "user"}],
        )
        self.assertEqual(payload["warnings"], ["skill warning", "prompt warning"])
        self.assertNotIn("SECRET", response.text)

    def test_tools_uses_the_registry_without_handlers(self) -> None:
        response = self.client.get("/api/tools", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["tools"])
        self.assertIsInstance(payload["skills"], list)
        self.assertIsInstance(payload["prompts"], list)
        names = [tool["name"] for tool in payload["tools"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertNotIn("echo_params", names)
        for tool in payload["tools"]:
            self.assertIsInstance(tool["name"], str)
            self.assertIsInstance(tool["description"], str)
            self.assertNotIn("handler", tool)
            self.assertNotIn("function", tool)

    # -- /api/memory ------------------------------------------------------

    def test_memory_returns_facts_and_preferences(self) -> None:
        facts = [
            {
                "id": "fact_001",
                "text": "likes tea",
                "created_at": "2026-12-01T10:00:00",
            }
        ]
        (self.data_dir / "memory.json").write_text(
            json.dumps(facts, ensure_ascii=False), encoding="utf-8"
        )
        (self.data_dir / "preferences.json").write_text(
            json.dumps({"name": "老大", "tone": "简洁", "extra": {"lang": "zh"}}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}):
            response = self.client.get("/api/memory", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["facts"], facts)
        preferences = payload["preferences"]
        self.assertEqual(preferences["name"], "老大")
        self.assertEqual(preferences["tone"], "简洁")
        self.assertEqual(preferences["extra"], {"lang": "zh"})
        self.assertEqual(preferences["persona"], "companion")

    def test_memory_is_empty_without_stored_data(self) -> None:
        with mock.patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}):
            response = self.client.get("/api/memory", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["facts"], [])
        self.assertIsInstance(payload["preferences"], dict)
        self.assertIn("name", payload["preferences"])

    # -- /api/project-rules -----------------------------------------------

    def _workspace(self) -> Path:
        workspace = self.data_dir / "workspace"
        workspace.mkdir(exist_ok=True)
        return workspace

    def test_project_rules_empty_workspace(self) -> None:
        workspace = self._workspace()
        with mock.patch("agent.config.workspace_root", return_value=workspace):
            response = self.client.get("/api/project-rules", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"files": [], "warnings": []})

    def test_project_rules_reads_present_files_and_caps_content(self) -> None:
        workspace = self._workspace()
        (workspace / "AGENTS.md").write_text("project rules", encoding="utf-8")
        (workspace / "CLAUDE.md").write_text(
            "x" * (MAX_PROJECT_RULE_BYTES + 500), encoding="utf-8"
        )
        # A directory is not a regular file and must be ignored.
        (workspace / "PERSONAL_AGENT.md").mkdir()
        with mock.patch("agent.config.workspace_root", return_value=workspace):
            response = self.client.get("/api/project-rules", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["warnings"], [])
        files = {item["name"]: item for item in payload["files"]}
        self.assertEqual(set(files), {"AGENTS.md", "CLAUDE.md"})
        self.assertEqual(files["AGENTS.md"]["content"], "project rules")
        self.assertEqual(
            Path(files["AGENTS.md"]["path"]),
            (workspace / "AGENTS.md").resolve(),
        )
        self.assertEqual(
            len(files["CLAUDE.md"]["content"]), MAX_PROJECT_RULE_BYTES
        )

    def test_project_rules_does_not_read_outside_names(self) -> None:
        workspace = self._workspace()
        (self.data_dir / "secret.md").write_text("do not leak", encoding="utf-8")
        with mock.patch("agent.config.workspace_root", return_value=workspace):
            response = self.client.get("/api/project-rules", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["files"], [])
        self.assertNotIn("do not leak", response.text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
