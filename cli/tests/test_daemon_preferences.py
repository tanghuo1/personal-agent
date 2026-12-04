"""PATCH /api/preferences: auth, validation, merge/persist, GET /api/memory.

Offline only: a temp ``DATA_DIR`` holds both the daemon state and the memory
files, so no user data is ever read or written.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon.server import create_app


class DaemonPreferencesTest(unittest.TestCase):
    """HTTP surface of the stage-3 personalization endpoint."""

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

    def _request(self, method: str, url: str, *, headers: dict | None = None, **kwargs):
        """Issue a request with ``DATA_DIR`` pointed at this test's temp dir."""
        with mock.patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}):
            return self.client.request(
                method,
                url,
                headers=self.headers if headers is None else headers,
                **kwargs,
            )

    # -- auth -------------------------------------------------------------

    def test_patch_requires_a_valid_token(self) -> None:
        response = self._request(
            "PATCH", "/api/preferences", json={"name": "小王"}, headers={}
        )
        self.assertEqual(response.status_code, 401)

        response = self._request(
            "PATCH",
            "/api/preferences",
            json={"name": "小王"},
            headers={"X-PA-Token": "wrong-token"},
        )
        self.assertEqual(response.status_code, 401)

    # -- happy path -------------------------------------------------------

    def test_partial_update_merges_and_persists(self) -> None:
        response = self._request(
            "PATCH",
            "/api/preferences",
            json={
                "name": "小王",
                "reply_length": "detailed",
                "extra": {"lang": "zh", "verbosity": 3, "verbose": True},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        preferences = response.json()["preferences"]
        self.assertEqual(preferences["name"], "小王")
        self.assertEqual(preferences["reply_length"], "detailed")
        self.assertEqual(
            preferences["extra"], {"lang": "zh", "verbosity": 3, "verbose": True}
        )
        # Untouched fields keep the stored/default values.
        self.assertEqual(preferences["persona"], "companion")
        self.assertEqual(preferences["structure"], "conclusion-first")

        stored = json.loads(
            (self.data_dir / "preferences.json").read_text(encoding="utf-8")
        )
        self.assertEqual(stored["name"], "小王")
        self.assertEqual(stored["reply_length"], "detailed")
        self.assertEqual(
            stored["extra"], {"lang": "zh", "verbosity": 3, "verbose": True}
        )

    def test_get_memory_reflects_saved_preferences(self) -> None:
        patched = self._request(
            "PATCH",
            "/api/preferences",
            json={"tone": "温柔一点，先给结论", "persona": "coach"},
        )
        self.assertEqual(patched.status_code, 200, patched.text)

        response = self._request("GET", "/api/memory")
        self.assertEqual(response.status_code, 200, response.text)
        preferences = response.json()["preferences"]
        self.assertEqual(preferences["tone"], "温柔一点，先给结论")
        self.assertEqual(preferences["persona"], "coach")
        self.assertEqual(preferences["name"], "老大")

    # -- invalid bodies ---------------------------------------------------

    def test_invalid_reply_length_returns_400(self) -> None:
        response = self._request(
            "PATCH", "/api/preferences", json={"reply_length": "verbose"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("reply_length", response.json()["error"])
        self.assertFalse((self.data_dir / "preferences.json").exists())

    def test_non_object_body_returns_400(self) -> None:
        response = self._request("PATCH", "/api/preferences", json=["name"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("对象", response.json()["error"])

        response = self._request(
            "PATCH",
            "/api/preferences",
            headers={**self.headers, "Content-Type": "application/json"},
            content=b"not json",
        )
        self.assertEqual(response.status_code, 400)

        response = self._request("PATCH", "/api/preferences", json={})
        self.assertEqual(response.status_code, 400)

    def test_rejects_unknown_fields_and_out_of_range_values(self) -> None:
        cases = [
            ({"unknown": 1}, "未知字段"),
            ({"name": "x" * 41}, "name"),
            ({"name": 7}, "name"),
            ({"tone": "x" * 201}, "tone"),
            ({"persona": "wizard"}, "persona"),
            ({"structure": "random"}, "structure"),
            ({"extra": {"nested": {"a": 1}}}, "extra"),
            ({"extra": {f"k{index}": index for index in range(21)}}, "extra"),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                response = self._request("PATCH", "/api/preferences", json=payload)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn(expected, response.json()["error"])
                self.assertFalse((self.data_dir / "preferences.json").exists())

    # -- storage failure --------------------------------------------------

    def test_storage_failure_returns_502(self) -> None:
        # save_preferences swallows write failures; the endpoint must notice
        # that the requested field did not land and report 502.
        with mock.patch("agent.memory.save_preferences"):
            response = self._request(
                "PATCH", "/api/preferences", json={"name": "阿强"}
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("偏好保存失败", response.json()["error"])


if __name__ == "__main__":
    unittest.main()
