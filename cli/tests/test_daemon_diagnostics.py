"""CLI-P0-01/05 diagnostics: ``GET /api/diagnostics`` and the helper report.

Offline only: the gateway probe is pointed at a closed loopback port (or a
mocked ``httpx.Client``), so no real model gateway or search provider is
contacted. Temporary data dirs only.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent.diagnostics import collect_diagnostics
from daemon import protocol
from daemon.server import create_app

CHECK_IDS = [
    "data-dir",
    "sessions-dir",
    "workspace",
    "model-gateway",
    "search",
    "outbound",
    "tools",
    "skills-injected",
    "daemon",
]

PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")

GATEWAY_SECRET = "gateway-secret-value-do-not-return"
SEARCH_SECRET = "search-secret-value-do-not-return"
PROXY_SECRET = "proxy-secret-value-do-not-return"


def _clear_proxy_env() -> None:
    """Remove proxy variables in every casing so the test is deterministic."""
    for name in PROXY_ENV_KEYS:
        for candidate in (name, name.lower()):
            os.environ.pop(candidate, None)


def _closed_port() -> int:
    """A loopback port nobody listens on: connection is refused immediately."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _check(report: dict, check_id: str) -> dict:
    return next(item for item in report["checks"] if item["id"] == check_id)


class DiagnosticsEndpointTest(unittest.TestCase):
    """HTTP surface and auth of the self-check endpoint."""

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
        self.closed = _closed_port()
        self.workspace = self.data_dir / "workspace"
        self.workspace.mkdir()
        env = {
            "MAGPIE_BASE_URL": f"http://127.0.0.1:{self.closed}/v1",
            "MAGPIE_API_KEY": GATEWAY_SECRET,
            "SEARCH_PROVIDER": "tavily",
            "SEARCH_API_KEY": SEARCH_SECRET,
            "HTTP_PROXY": f"http://user:{PROXY_SECRET}@proxy.invalid:3128",
            "PERSONAL_AGENT_WORKSPACE": "",
            "AGENT_WORKSPACE": str(self.workspace),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_requires_token(self) -> None:
        response = self.client.get("/api/diagnostics")
        self.assertEqual(response.status_code, 401)
        response = self.client.get(
            "/api/diagnostics", headers={"X-PA-Token": "wrong"}
        )
        self.assertEqual(response.status_code, 401)

    def test_report_shape_and_no_secrets(self) -> None:
        with mock.patch(
            "agent.diagnostics.agent_config.is_frozen", return_value=True
        ):
            response = self.client.get("/api/diagnostics", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()

        self.assertEqual(set(payload), {"ok", "checks", "security", "generatedAt"})
        self.assertIsInstance(payload["security"], list)
        self.assertIsInstance(payload["ok"], bool)
        self.assertIsInstance(payload["generatedAt"], str)
        self.assertEqual([item["id"] for item in payload["checks"]], CHECK_IDS)
        for item in payload["checks"]:
            self.assertEqual(set(item), {"id", "status", "summary", "detail"})
            self.assertIn(item["status"], {"ok", "warn", "error"})
            self.assertIsInstance(item["summary"], str)

        self.assertEqual(
            payload["ok"],
            all(item["status"] != "error" for item in payload["checks"]),
        )

        gateway = _check(payload, "model-gateway")["detail"]
        self.assertEqual(gateway["provider"], "magpie")
        self.assertEqual(gateway["baseUrl"], f"http://127.0.0.1:{self.closed}/v1")
        self.assertTrue(gateway["keyConfigured"])
        self.assertFalse(gateway["reachable"])
        self.assertIn(_check(payload, "model-gateway")["status"], {"warn", "error"})

        search = _check(payload, "search")
        self.assertEqual(search["status"], "ok")
        self.assertTrue(search["detail"]["keyConfigured"])
        self.assertTrue(search["detail"]["webSearch"])
        self.assertTrue(search["detail"]["fetchUrl"])

        outbound = _check(payload, "outbound")
        self.assertEqual(outbound["status"], "warn")
        self.assertEqual(outbound["detail"]["mode"], "direct-only")
        self.assertIn("HTTP_PROXY", outbound["detail"]["proxyEnvConfigured"])
        self.assertEqual(
            outbound["detail"]["guidance"],
            "tool fetch/download do not use environment proxy; "
            "configure direct access or accept direct-only",
        )
        self.assertNotIn(PROXY_SECRET, response.text)
        self.assertNotIn("proxy.invalid", response.text)

        tools = _check(payload, "tools")["detail"]
        self.assertGreater(tools["count"], 0)
        self.assertEqual(tools["count"], len(tools["names"]))
        self.assertIn("web_search", tools["names"])
        self.assertNotIn("echo_params", tools["names"])  # hidden tools excluded
        for forbidden in ("handler", "parameters", "description"):
            self.assertNotIn(forbidden, tools)

        workspace = _check(payload, "workspace")["detail"]
        self.assertEqual(workspace["source"], "packaged default")
        self.assertEqual(workspace["path"], str(self.workspace.resolve()))
        self.assertTrue(workspace["exists"])
        self.assertTrue(workspace["writable"])

        daemon_detail = _check(payload, "daemon")["detail"]
        self.assertEqual(daemon_detail["protocolVersion"], protocol.PROTOCOL_VERSION)
        self.assertEqual(daemon_detail["pid"], os.getpid())
        self.assertIn("version", daemon_detail)

        self.assertNotIn(GATEWAY_SECRET, response.text)
        self.assertNotIn(SEARCH_SECRET, response.text)


class CollectDiagnosticsTest(unittest.TestCase):
    """Direct tests of the pure-ish helper."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.closed = _closed_port()
        env = {
            "MAGPIE_BASE_URL": f"http://127.0.0.1:{self.closed}/v1",
            "MAGPIE_API_KEY": GATEWAY_SECRET,
            "SEARCH_PROVIDER": "tavily",
            "SEARCH_API_KEY": SEARCH_SECRET,
            "PERSONAL_AGENT_WORKSPACE": "",
            "AGENT_WORKSPACE": "",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_data_and_sessions_dirs_are_probed_writable(self) -> None:
        report = collect_diagnostics(
            data_dir=self.data_dir,
            protocol_version=protocol.PROTOCOL_VERSION,
            gateway_timeout=0.5,
        )
        self.assertEqual(_check(report, "data-dir")["status"], "ok")
        self.assertEqual(_check(report, "sessions-dir")["status"], "ok")
        self.assertTrue(_check(report, "data-dir")["detail"]["writable"])
        self.assertEqual(
            _check(report, "data-dir")["detail"]["path"], str(self.data_dir)
        )
        self.assertEqual(
            _check(report, "sessions-dir")["detail"]["path"],
            str(self.data_dir / "sessions"),
        )
        # The probe file is temporary and must not linger in either directory.
        for directory in (self.data_dir, self.data_dir / "sessions"):
            self.assertEqual(
                [path for path in directory.iterdir() if path.name.startswith(".diagnostics-")],
                [],
            )

    def test_unwritable_data_dir_is_an_error(self) -> None:
        blocker = Path(self.temp.name) / "data-is-a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        report = collect_diagnostics(
            data_dir=blocker,
            protocol_version=protocol.PROTOCOL_VERSION,
            gateway_timeout=0.5,
        )
        self.assertFalse(report["ok"])
        self.assertEqual(_check(report, "data-dir")["status"], "error")
        self.assertFalse(_check(report, "data-dir")["detail"]["writable"])
        self.assertEqual(_check(report, "sessions-dir")["status"], "error")

    def test_outbound_is_ok_without_proxy_environment(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            report = collect_diagnostics(data_dir=self.data_dir, gateway_timeout=0.5)
        outbound = _check(report, "outbound")
        self.assertEqual(outbound["status"], "ok")
        self.assertEqual(outbound["detail"]["mode"], "direct-only")
        self.assertEqual(outbound["detail"]["proxyEnvConfigured"], [])
        self.assertFalse(any(outbound["detail"]["proxyEnv"].values()))
        self.assertNotIn("guidance", outbound["detail"])

    def test_outbound_warns_for_each_proxy_environment_variable(self) -> None:
        cases = (
            ("HTTP_PROXY", "http://user:pw@proxy.invalid:3128"),
            ("HTTPS_PROXY", "https://user:pw@proxy.invalid:8443"),
            ("ALL_PROXY", "socks5://user:pw@proxy.invalid:1080"),
            ("NO_PROXY", "internal.invalid,10.0.0.0/8"),
            ("http_proxy", "http://user:pw@proxy.invalid:3128"),
        )
        for name, value in cases:
            with self.subTest(name=name):
                with mock.patch.dict(os.environ, {}, clear=False):
                    _clear_proxy_env()
                    os.environ[name] = value
                    report = collect_diagnostics(
                        data_dir=self.data_dir, gateway_timeout=0.5
                    )
                outbound = _check(report, "outbound")
                detail = outbound["detail"]
                self.assertEqual(outbound["status"], "warn")
                self.assertEqual(detail["mode"], "direct-only")
                canonical = name.upper()
                self.assertTrue(detail["proxyEnv"][canonical])
                self.assertIn(canonical, detail["proxyEnvConfigured"])
                self.assertEqual(
                    detail["guidance"],
                    "tool fetch/download do not use environment proxy; "
                    "configure direct access or accept direct-only",
                )
                rendered = json.dumps(detail)
                self.assertNotIn("user:pw", rendered)
                self.assertNotIn("proxy.invalid", rendered)
                self.assertNotIn("http://", rendered)
                self.assertNotIn("https://", rendered)

    def test_missing_search_key_warns_and_present_key_is_ok(self) -> None:
        clean_env = {
            "SEARCH_PROVIDER": "tavily",
            "SEARCH_API_KEY": "",
            "TAVILY_API_KEY": "",
            "BRAVE_API_KEY": "",
        }
        with mock.patch.dict(os.environ, clean_env):
            report = collect_diagnostics(data_dir=self.data_dir, gateway_timeout=0.5)
        missing = _check(report, "search")
        self.assertEqual(missing["status"], "warn")
        self.assertFalse(missing["detail"]["keyConfigured"])

        secret = "brave-secret-value-do-not-return"
        with mock.patch.dict(
            os.environ,
            {
                "SEARCH_PROVIDER": "brave",
                "SEARCH_API_KEY": "",
                "BRAVE_API_KEY": secret,
            },
        ):
            report = collect_diagnostics(data_dir=self.data_dir, gateway_timeout=0.5)
        present = _check(report, "search")
        self.assertEqual(present["status"], "ok")
        self.assertTrue(present["detail"]["keyConfigured"])
        self.assertEqual(present["detail"]["keySource"], "BRAVE_API_KEY")
        self.assertNotIn(secret, json.dumps(present["detail"]))

    def test_gateway_failure_is_reported_without_the_key(self) -> None:
        report = collect_diagnostics(
            data_dir=self.data_dir,
            protocol_version=protocol.PROTOCOL_VERSION,
            gateway_timeout=0.5,
        )
        gateway = _check(report, "model-gateway")
        self.assertIn(gateway["status"], {"warn", "error"})
        self.assertFalse(gateway["detail"]["reachable"])
        self.assertIsNone(gateway["detail"]["statusCode"])
        self.assertTrue(gateway["detail"]["error"])
        self.assertNotIn(GATEWAY_SECRET, json.dumps(report))

    def test_gateway_http_200_is_ok_without_returning_the_key(self) -> None:
        response = mock.MagicMock(status_code=200)
        client = mock.MagicMock()
        client.__enter__.return_value.get.return_value = response
        with mock.patch("agent.diagnostics.httpx.Client", return_value=client):
            report = collect_diagnostics(
                data_dir=self.data_dir,
                protocol_version=protocol.PROTOCOL_VERSION,
            )
        gateway = _check(report, "model-gateway")
        self.assertEqual(gateway["status"], "ok")
        self.assertTrue(gateway["detail"]["reachable"])
        self.assertEqual(gateway["detail"]["statusCode"], 200)
        self.assertIsNone(gateway["detail"]["error"])
        self.assertNotIn(GATEWAY_SECRET, json.dumps(report))
        sent_headers = client.__enter__.return_value.get.call_args.kwargs["headers"]
        self.assertIn("Authorization", sent_headers)


    def test_workspace_defaults_to_repository_root(self) -> None:
        with mock.patch(
            "agent.diagnostics.agent_config.workspace_base",
            return_value=self.data_dir,
        ):
            report = collect_diagnostics(
                data_dir=self.data_dir, gateway_timeout=0.5
            )
        workspace = _check(report, "workspace")
        self.assertEqual(workspace["status"], "ok")
        self.assertEqual(workspace["detail"]["source"], "cwd")
        self.assertEqual(workspace["detail"]["path"], str(self.data_dir))
        self.assertTrue(workspace["detail"]["exists"])
        self.assertTrue(workspace["detail"]["writable"])

    def test_personal_agent_workspace_override_is_reported(self) -> None:
        override = self.data_dir / "custom workspace"
        override.mkdir()
        with mock.patch(
            "agent.diagnostics.agent_config.is_frozen", return_value=True
        ):
            with mock.patch.dict(
                os.environ, {"PERSONAL_AGENT_WORKSPACE": str(override)}
            ):
                report = collect_diagnostics(
                    data_dir=self.data_dir, gateway_timeout=0.5
                )
        workspace = _check(report, "workspace")
        self.assertEqual(workspace["status"], "ok")
        self.assertEqual(
            workspace["detail"]["source"], "PERSONAL_AGENT_WORKSPACE"
        )
        self.assertEqual(workspace["detail"]["path"], str(override.resolve()))
        self.assertTrue(workspace["detail"]["writable"])
        self.assertEqual(
            [path for path in override.iterdir() if path.name.startswith(".diagnostics-")],
            [],
        )

    def test_agent_workspace_is_reported_as_packaged_default(self) -> None:
        packaged = self.data_dir / "packaged-workspace"
        packaged.mkdir()
        with mock.patch(
            "agent.diagnostics.agent_config.is_frozen", return_value=True
        ):
            with mock.patch.dict(
                os.environ,
                {"AGENT_WORKSPACE": str(packaged), "PERSONAL_AGENT_WORKSPACE": ""},
            ):
                report = collect_diagnostics(
                    data_dir=self.data_dir, gateway_timeout=0.5
                )
        workspace = _check(report, "workspace")
        self.assertEqual(workspace["status"], "ok")
        self.assertEqual(workspace["detail"]["source"], "packaged default")
        self.assertEqual(workspace["detail"]["path"], str(packaged.resolve()))

    def test_missing_workspace_warns_without_creating_it(self) -> None:
        missing = self.data_dir / "missing-workspace"
        with mock.patch(
            "agent.diagnostics.agent_config.is_frozen", return_value=True
        ):
            with mock.patch.dict(
                os.environ, {"PERSONAL_AGENT_WORKSPACE": str(missing)}
            ):
                report = collect_diagnostics(
                    data_dir=self.data_dir, gateway_timeout=0.5
                )
        workspace = _check(report, "workspace")
        self.assertEqual(workspace["status"], "warn")
        self.assertFalse(workspace["detail"]["exists"])
        self.assertFalse(workspace["detail"]["writable"])
        self.assertFalse(missing.exists())

    def test_workspace_that_is_a_file_is_an_error(self) -> None:
        blocker = self.data_dir / "workspace-is-a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        with mock.patch(
            "agent.diagnostics.agent_config.is_frozen", return_value=True
        ):
            with mock.patch.dict(
                os.environ, {"PERSONAL_AGENT_WORKSPACE": str(blocker)}
            ):
                report = collect_diagnostics(
                    data_dir=self.data_dir, gateway_timeout=0.5
                )
        workspace = _check(report, "workspace")
        self.assertEqual(workspace["status"], "error")
        self.assertTrue(workspace["detail"]["exists"])
        self.assertFalse(workspace["detail"]["writable"])


if __name__ == "__main__":
    unittest.main()
