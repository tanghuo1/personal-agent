"""P1 daemon endpoints: model catalog and session config PATCH."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import create_app
from agent import provider


class P1EndpointsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token
        self.headers = {"X-PA-Token": self.token}

    def test_models_requires_token(self) -> None:
        self.assertEqual(self.client.get("/api/models").status_code, 401)
        self.assertEqual(
            self.client.get("/api/models", headers={"X-PA-Token": "wrong"}).status_code,
            401,
        )

    def test_models_shape_and_cache(self) -> None:
        details = [
            {
                "id": "m1",
                "display_name": "Model One",
                "context_window": 100000,
                "max_output": 4096,
            },
            {
                "id": "m2",
                "display_name": None,
                "context_window": None,
                "max_output": None,
            },
        ]
        with mock.patch(
            "daemon.server.provider.list_model_details", return_value=details
        ) as mocked:
            response = self.client.get("/api/models", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body["source"], "magpie")
            self.assertEqual(body["models"][0]["id"], "m1")
            self.assertEqual(body["models"][0]["displayName"], "Model One")
            self.assertEqual(body["models"][0]["contextWindow"], 100000)
            self.assertEqual(body["models"][0]["maxOutputTokens"], 4096)
            self.assertEqual(body["models"][1]["displayName"], "m2")
            self.client.get("/api/models", headers=self.headers)
            self.assertEqual(mocked.call_count, 1)

    def test_models_provider_failure_is_502(self) -> None:
        with mock.patch(
            "daemon.server.provider.list_model_details",
            side_effect=provider.GatewayUnavailableError("down"),
        ):
            response = self.client.get("/api/models", headers=self.headers)
        self.assertEqual(response.status_code, 502)
        self.assertIn("down", response.json()["error"])

    def test_patch_requires_token_and_known_session(self) -> None:
        self.assertEqual(
            self.client.patch("/api/sessions/s1", json={"model": "m"}).status_code,
            401,
        )
        response = self.client.patch(
            "/api/sessions/s1", json={"model": "m"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 404)

    def test_patch_persists_and_publishes(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1", model="old", permission_mode="ask", mode="normal")
        response = self.client.patch(
            "/api/sessions/s1",
            json={"model": "new", "permissionMode": "auto"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        session = response.json()["session"]
        self.assertEqual(session["model"], "new")
        self.assertEqual(session["permissionMode"], "auto")
        stored = store.get_session("s1")
        self.assertEqual(stored["model"], "new")
        self.assertEqual(stored["permission_mode"], "auto")
        events = store.list_events("s1")
        self.assertTrue(events)
        self.assertEqual(events[-1]["name"], protocol.EVENT_SESSION_UPDATED)

    def test_patch_rejects_invalid_fields(self) -> None:
        self.app.state.store.upsert_session("s1")
        cases = [
            {"permissionMode": "yolo"},
            {"mode": "turbo"},
            {"model": ""},
            {"unknown": 1},
            {},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.client.patch(
                    "/api/sessions/s1", json=body, headers=self.headers
                )
                self.assertEqual(response.status_code, 400)

    def test_permission_change_clears_always_allowed(self) -> None:
        store = self.app.state.store
        store.upsert_session("s1", model="m", permission_mode="ask", mode="normal")
        store.create_approval(
            "s1",
            "write_file",
            {},
            {"needs_confirmation": True},
            approval_id="a1",
        )
        store.resolve_approval("a1", protocol.APPROVAL_ALLOW_ALWAYS)
        self.assertTrue(store.is_tool_always_allowed("s1", "write_file"))
        response = self.client.patch(
            "/api/sessions/s1",
            json={"permissionMode": "auto"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(store.is_tool_always_allowed("s1", "write_file"))


if __name__ == "__main__":
    unittest.main()
