"""M13 记忆确认：POST /api/memory/{id}/confirm 与过期推断事实降权。

覆盖：
1. ``POST /api/memory/{id}/confirm`` 把 ``inferred`` 置 False（带 x-pa-token）；
2. 无 token 调确认/删除接口返回 401；
3. ``facts.prompt_block`` 对 ``inferred=True`` 且 90 天未使用的事实降权（排到后面）。
"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from daemon.server import create_app


class MemoryConfirmApiTests(unittest.TestCase):
    """确认 / 删除事实的 HTTP 接口。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="memory-confirm-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        (self.data_dir / "memory.json").write_text(
            json.dumps(
                [
                    {
                        "id": "fact_001",
                        "text": "用户可能喜欢深色主题",
                        "created_at": "2026-12-01T10:00:00",
                        "source": "assistant",
                        "inferred": True,
                    },
                    {
                        "id": "fact_002",
                        "text": "用户使用 Windows",
                        "created_at": "2026-12-02T10:00:00",
                        "source": "user",
                        "inferred": False,
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.env = patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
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

    def _stored_facts(self) -> list[dict]:
        return json.loads((self.data_dir / "memory.json").read_text(encoding="utf-8"))

    def test_confirm_sets_inferred_false(self) -> None:
        facts_module = importlib.import_module("agent.memory.facts")
        response = self.client.post("/api/memory/fact_001/confirm", headers=self.headers)

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertIs(payload["ok"], True)
        self.assertIs(payload["fact"]["inferred"], False)
        self.assertEqual(payload["fact"]["id"], "fact_001")

        stored = self._stored_facts()
        self.assertIs(stored[0]["inferred"], False)
        facts = facts_module.list_facts()
        self.assertIs(facts[0]["inferred"], False)
        self.assertIs(facts[1]["inferred"], False)

    def test_confirm_missing_fact_returns_404(self) -> None:
        with patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False):
            response = self.client.post("/api/memory/fact_999/confirm", headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_confirm_and_delete_require_token(self) -> None:
        for method, url in (
            ("POST", "/api/memory/fact_001/confirm"),
            ("DELETE", "/api/memory/fact_001"),
        ):
            with self.subTest(url=url):
                response = self.client.request(method, url)
                self.assertEqual(response.status_code, 401)
                wrong = self.client.request(method, url, headers={"X-PA-Token": "nope"})
                self.assertEqual(wrong.status_code, 401)

    def test_delete_removes_fact(self) -> None:
        response = self.client.delete("/api/memory/fact_002", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in self._stored_facts()], ["fact_001"])


class StaleInferredDemotionTests(unittest.TestCase):
    """prompt_block 对 90 天未使用的推断事实降权。"""

    def setUp(self) -> None:
        self.facts = importlib.import_module("agent.memory.facts")
        self.temp = tempfile.TemporaryDirectory(prefix="memory-stale-")
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.temp.name}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.now = datetime.now()

    def _ts(self, days_ago: int) -> str:
        return (self.now - timedelta(days=days_ago)).isoformat(timespec="seconds")

    def _facts(self) -> list[dict]:
        return [
            {
                "id": "fact_001",
                "text": "用户喜欢喝茶",
                "created_at": self._ts(200),
                "updated_at": "",
                "source": "assistant",
                "inferred": True,
                "last_used_at": self._ts(120),
            },
            {
                "id": "fact_002",
                "text": "用户喜欢喝茶和咖啡",
                "created_at": self._ts(10),
                "updated_at": "",
                "source": "user",
                "inferred": False,
                "last_used_at": "",
            },
        ]

    def test_stale_inferred_is_demoted_without_query(self) -> None:
        block = self.facts.prompt_block(self._facts(), limit=1)
        self.assertIn("fact_002", block)
        self.assertNotIn("fact_001", block)

    def test_stale_inferred_ranked_after_on_equal_query(self) -> None:
        facts = self._facts()
        # 让两条文本完全一致，只比较推断/未推断与过期状态。
        facts[1]["text"] = facts[0]["text"]
        block = self.facts.prompt_block(facts, limit=1, query="喝茶")
        self.assertIn("fact_002", block)
        self.assertNotIn("fact_001", block)

        both = self.facts.prompt_block(facts, limit=2, query="喝茶")
        lines = both.splitlines()
        inferred_index = next(i for i, line in enumerate(lines) if "fact_001" in line)
        confirmed_index = next(i for i, line in enumerate(lines) if "fact_002" in line)
        self.assertGreater(inferred_index, confirmed_index)

    def test_inferred_recently_used_is_not_demoted(self) -> None:
        facts = [
            {
                "id": "fact_001",
                "text": "用户喜欢喝茶",
                "created_at": self._ts(200),
                "source": "assistant",
                "inferred": True,
                "last_used_at": self._ts(5),
            },
            {
                "id": "fact_002",
                "text": "用户的情况",
                "created_at": self._ts(1),
                "source": "user",
                "inferred": False,
                "last_used_at": "",
            },
        ]
        block = self.facts.prompt_block(facts, limit=1, query="喝茶")
        self.assertIn("fact_001", block)
        self.assertIn("（推断，未确认）", block)

    def test_add_fact_contains_last_used_at_field(self) -> None:
        added = self.facts.add_fact("用户使用 Windows")
        self.assertIn("last_used_at", added)
        self.assertEqual(self.facts.list_facts()[0]["last_used_at"], "")


if __name__ == "__main__":
    unittest.main()
