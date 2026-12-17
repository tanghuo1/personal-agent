"""F3 记忆搜索：facts.search_facts 混合检索与 GET /api/memory?q= 过滤。"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from daemon.server import create_app


def _write_facts(path: Path, items: list[dict]) -> None:
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


class MemorySearchApiTests(unittest.TestCase):
    """GET /api/memory?q=：按关键词检索命中事实，不带 q 保持原有全量返回。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="memory-search-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        _write_facts(
            self.data_dir / "memory.json",
            [
                {
                    "id": "fact_001",
                    "text": "用户喜欢喝乌龙茶",
                    "created_at": "2026-12-01T10:00:00",
                    "source": "user",
                    "inferred": False,
                },
                {
                    "id": "fact_002",
                    "text": "用户养了一只猫",
                    "created_at": "2026-12-02T10:00:00",
                    "source": "user",
                    "inferred": False,
                },
                {
                    "id": "fact_003",
                    "text": "用户偏好用简体中文回答",
                    "created_at": "2026-12-03T10:00:00",
                    "source": "user",
                    "inferred": False,
                },
            ],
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
        self.headers = {"X-PA-Token": self.app.state.daemon.token}

    def test_get_memory_q_filters_facts(self) -> None:
        response = self.client.get("/api/memory", params={"q": "乌龙茶"}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        ids = [str(item["id"]) for item in payload["facts"]]
        self.assertEqual(ids, ["fact_001"])
        self.assertIn("preferences", payload)

    def test_get_memory_without_q_returns_all_facts(self) -> None:
        response = self.client.get("/api/memory", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        ids = [str(item["id"]) for item in response.json()["facts"]]
        self.assertEqual(ids, ["fact_001", "fact_002", "fact_003"])

    def test_get_memory_q_with_no_hits_returns_empty_list(self) -> None:
        response = self.client.get("/api/memory", params={"q": "量子力学"}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["facts"], [])

    def test_get_memory_blank_q_returns_all_facts(self) -> None:
        response = self.client.get("/api/memory", params={"q": "   "}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["facts"]), 3)


class SearchFactsUnitTests(unittest.TestCase):
    """facts.search_facts：只返回命中的事实（不补满无关条目），按相关性排序。"""

    def setUp(self) -> None:
        self.facts = importlib.import_module("agent.memory.facts")
        self.temp = tempfile.TemporaryDirectory(prefix="memory-search-unit-")
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.temp.name}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_search_facts_returns_relevant_hits_only(self) -> None:
        with patch.object(self.facts, "_get_embedder", return_value=None):
            self.facts.add_fact("用户喜欢喝乌龙茶")
            self.facts.add_fact("用户养了一只猫")
            hits = self.facts.search_facts("乌龙茶")
        self.assertEqual([item["text"] for item in hits], ["用户喜欢喝乌龙茶"])

    def test_search_facts_blank_query_returns_all_facts(self) -> None:
        self.facts.add_fact("事实一")
        self.facts.add_fact("事实二")
        hits = self.facts.search_facts("  ")
        self.assertEqual(len(hits), 2)


if __name__ == "__main__":
    unittest.main()
