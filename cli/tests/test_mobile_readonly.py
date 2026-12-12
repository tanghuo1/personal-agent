"""P5-1 手机只读端：双向 token 隔离、只读接口与审批写操作。"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock

from starlette.testclient import TestClient

from daemon import mobile, protocol
from daemon.server import create_app


class MobileReadonlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agent-mobile-")
        self.addCleanup(self.temp.cleanup)
        self.main_app = create_app(
            {
                "data_dir": self.temp.name,
                "web_dir": f"{self.temp.name}/missing-web",
                "approval_timeout": 0.3,
            }
        )
        self.daemon = self.main_app.state.daemon
        self.mobile_token = mobile.load_or_create_mobile_token(
            self.daemon.daemon_dir, main_token=self.daemon.token
        )
        self.mobile_app = mobile.create_mobile_app(
            self.daemon, self.mobile_token
        )
        self.client = TestClient(self.mobile_app)
        self.main_client = TestClient(self.main_app)

    def headers(self) -> dict[str, str]:
        return {"x-pa-mobile-token": self.mobile_token}

    def test_missing_and_wrong_token_are_401(self) -> None:
        self.assertEqual(self.client.get("/api/summary").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/api/summary", headers={"x-pa-mobile-token": "wrong"}
            ).status_code,
            401,
        )
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_main_token_is_rejected_by_mobile(self) -> None:
        response = self.client.get(
            "/api/summary", headers={"x-pa-mobile-token": self.daemon.token}
        )
        self.assertEqual(response.status_code, 401)

    def test_mobile_token_is_rejected_by_main_daemon(self) -> None:
        response = self.main_client.get(
            "/api/sessions", headers={"x-pa-token": self.mobile_token}
        )
        self.assertEqual(response.status_code, 401)

    def test_token_file_is_created_and_differs_from_main(self) -> None:
        path = self.daemon.daemon_dir / mobile.MOBILE_TOKEN_FILENAME
        self.assertTrue(path.is_file())
        self.assertNotEqual(self.mobile_token, self.daemon.token)
        self.assertEqual(
            mobile.load_or_create_mobile_token(
                self.daemon.daemon_dir, main_token=self.daemon.token
            ),
            self.mobile_token,
        )

    def test_query_token_auth_works(self) -> None:
        response = self.client.get(f"/api/summary?t={self.mobile_token}")
        self.assertEqual(response.status_code, 200)

    def test_summary_active_and_idle(self) -> None:
        self.daemon.store.upsert_session("s1", model="m1", title="会话一")
        self.daemon.store.create_turn(
            "s1", "req-mobile", "hello", turn_id="turn-mobile"
        )
        self.daemon.events.publish(
            "s1",
            "turn-mobile",
            protocol.EVENT_TOOL_START,
            {"name": "run_shell", "params": {"command": "whoami"}},
        )
        active = {
            "turnId": "turn-mobile",
            "requestId": "req-mobile",
            "startedAt": 1.0,
            "elapsedMs": 1234,
            "status": "running",
            "currentTool": "run_shell",
            "toolCount": 2,
            "lastEventAt": 2.0,
        }
        with mock.patch.object(
            self.daemon.runtime,
            "active_turn_snapshots",
            return_value=[
                {
                    "sessionId": "s1",
                    "turnId": "turn-mobile",
                    "requestId": "req-mobile",
                }
            ],
        ):
            data = self.client.get(
                "/api/summary", headers=self.headers()
            ).json()
        self.assertEqual(data["activeCount"], 1)
        session = next(item for item in data["sessions"] if item["id"] == "s1")
        self.assertEqual(session["status"], "running")
        self.assertEqual(session["active"]["currentTool"], "run_shell")
        self.assertEqual(session["active"]["toolCount"], 1)
        self.assertGreaterEqual(session["active"]["elapsedMs"], 0)
        self.assertIn("version", data["daemon"])

        with mock.patch.object(
            self.daemon.runtime, "active_turn_snapshots", return_value=[]
        ):
            idle = self.client.get(
                "/api/summary", headers=self.headers()
            ).json()
        self.assertEqual(idle["activeCount"], 0)
        idle_session = next(
            item for item in idle["sessions"] if item["id"] == "s1"
        )
        self.assertIsNone(idle_session["active"])

    def test_transcript_is_read_only_and_caps_limit(self) -> None:
        self.daemon.store.upsert_session("s1", model="m1", title="会话一")
        self.daemon.store.create_turn(
            "s1", "req-1", "第一问", turn_id="turn-1"
        )
        self.daemon.store.finish_turn("turn-1", "done", reply="第一答")
        self.daemon.store.update_session_config(
            "s1", archived=True, archived_set=True
        )
        response = self.client.get(
            "/api/sessions/s1/transcript?limit=500", headers=self.headers()
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["sessionId"], "s1")
        self.assertEqual(len(data["turns"]), 1)
        turn = data["turns"][0]
        self.assertEqual(turn["prompt"], "第一问")
        self.assertEqual(turn["reply"], "第一答")
        self.assertEqual(turn["status"], "done")
        self.assertIn("startedAt", turn)
        self.assertIn("finishedAt", turn)
        self.assertEqual(
            self.client.get(
                "/api/sessions/nope/transcript", headers=self.headers()
            ).status_code,
            404,
        )

    def test_approvals_listed_with_truncated_params(self) -> None:
        pending = self.daemon.approvals.create(
            "run_shell",
            {"command": "x" * 5000},
            {"risk": "high"},
            session_id="s1",
        )
        response = self.client.get(
            "/api/approvals", headers=self.headers()
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 1)
        item = data["approvals"][0]
        self.assertEqual(item["id"], pending.id)
        self.assertEqual(item["tool"], "run_shell")
        self.assertEqual(item["risk"], "high")
        self.assertTrue(item["paramsTruncated"])
        self.assertLessEqual(
            len(item["params"]), mobile.MAX_APPROVAL_PARAMS_CHARS
        )

    def test_post_allow_resolves_registry_and_store(self) -> None:
        self.daemon.store.upsert_session("s1", model="m1")
        pending = self.daemon.approvals.create(
            "run_shell", {"command": "whoami"}, {}, session_id="s1"
        )
        self.daemon.store.create_approval(
            "s1",
            "run_shell",
            {"command": "whoami"},
            {},
            approval_id=pending.id,
        )
        response = self.client.post(
            f"/api/approvals/{pending.id}",
            headers=self.headers(),
            json={"decision": "allow"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.daemon.approvals.wait(pending.id, timeout=0.1),
            protocol.APPROVAL_ALLOW_ONCE,
        )
        row = self.daemon.store.get_approval(pending.id)
        assert row is not None
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["decision"], protocol.APPROVAL_ALLOW_ONCE)

    def test_unknown_and_invalid_decision(self) -> None:
        self.assertEqual(
            self.client.post(
                "/api/approvals/does-not-exist",
                headers=self.headers(),
                json={"decision": "allow"},
            ).status_code,
            404,
        )
        pending = self.daemon.approvals.create(
            "run_shell", {"command": "whoami"}, {}, session_id="s1"
        )
        self.assertEqual(
            self.client.post(
                f"/api/approvals/{pending.id}",
                headers=self.headers(),
                json={"decision": "maybe"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/approvals/{pending.id}",
                headers=self.headers(),
                content=b"not-json",
            ).status_code,
            400,
        )

    def test_write_routes_are_rejected(self) -> None:
        cases = [
            ("post", "/api/prompt", 404),
            ("patch", "/api/sessions/s1", 404),
            ("delete", "/api/sessions/s1", 404),
            ("post", "/api/schedules", 404),
            ("post", "/api/summary", 405),
        ]
        for method, path, expected in cases:
            with self.subTest(method=method, path=path):
                kwargs = {"headers": self.headers()}
                if method != "delete":
                    kwargs["json"] = {}
                response = getattr(self.client, method)(path, **kwargs)
                self.assertEqual(response.status_code, expected)

    def test_root_serves_mobile_html(self) -> None:
        response = self.client.get("/", headers=self.headers())
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers.get("content-type", ""))
        self.assertIn("/api/summary", response.text)
        self.assertIn("viewport", response.text)


if __name__ == "__main__":
    unittest.main()
