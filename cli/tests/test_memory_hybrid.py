"""M12 混合检索：fastembed 向量缓存、0.6/0.4 加权、未安装退回关键词。"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class FakeEmbedder:
    """假 fastembed：按文本返回固定向量。"""

    def __init__(self, mapping: dict[str, list[float]]):
        self.mapping = mapping
        self.calls: list[list[str]] = []

    def embed(self, texts):
        items = list(texts)
        self.calls.append(items)
        return [self.mapping[text] for text in items]


class MemoryHybridTests(unittest.TestCase):
    def setUp(self) -> None:
        self.facts = importlib.import_module("agent.memory.facts")
        self.temp = tempfile.TemporaryDirectory(prefix="memory-hybrid-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MEMORY_AUTOEXTRACT_ENABLED": "0",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _vector_rows(self) -> dict[str, bytes]:
        path = self.facts.vectors_path()
        self.assertTrue(path.is_file(), "fact_vectors.sqlite 未创建")
        conn = sqlite3.connect(str(path))
        try:
            rows = conn.execute(
                "SELECT fact_id, vector FROM fact_vectors"
            ).fetchall()
        finally:
            conn.close()
        return {str(fact_id): vector for fact_id, vector in rows}

    def test_add_and_update_fact_cache_vectors_in_sqlite(self) -> None:
        embedder = FakeEmbedder(
            {
                "事实A": [1.0, 0.0],
                "事实A更新": [0.0, 1.0],
            }
        )
        with patch.object(self.facts, "_get_embedder", return_value=embedder):
            added = self.facts.add_fact("事实A")
            rows = self._vector_rows()
            self.assertIn(added["id"], rows)
            self.assertEqual(
                self.facts._unpack_vector(rows[added["id"]]), [1.0, 0.0]
            )

            self.assertTrue(self.facts.update_fact(added["id"], "事实A更新"))
            rows = self._vector_rows()
            self.assertEqual(
                self.facts._unpack_vector(rows[added["id"]]), [0.0, 1.0]
            )

    def test_hybrid_ranking_uses_060_vector_040_keyword(self) -> None:
        embedder = FakeEmbedder(
            {
                "苹果 香蕉": [0.0, 1.0],
                "完全无关": [1.0, 0.0],
                "苹果": [1.0, 0.0],
            }
        )
        with patch.object(self.facts, "_get_embedder", return_value=embedder):
            self.facts.add_fact("苹果 香蕉")  # 关键词命中高，但向量语义为 0
            self.facts.add_fact("完全无关")  # 关键词 0，但向量语义为 1

            block = self.facts.prompt_block(
                self.facts.list_facts(), limit=1, query="苹果"
            )
        # 语义 1*0.6 + 关键词 0 = 0.6 > 关键词 1*0.4 + 语义 0 = 0.4
        self.assertIn("fact_002", block)
        self.assertNotIn("fact_001", block)

    def test_without_fastembed_falls_back_to_keyword_only(self) -> None:
        with patch.object(self.facts, "_get_embedder", return_value=None):
            self.facts.add_fact("苹果 香蕉")
            self.facts.add_fact("完全无关")
            self.assertFalse(self.facts.vectors_path().exists())
            block = self.facts.prompt_block(
                self.facts.list_facts(), limit=1, query="苹果"
            )
        self.assertIn("fact_001", block)
        self.assertNotIn("fact_002", block)
        self.assertFalse(self.facts.vectors_path().exists())

    def test_existing_facts_are_lazily_backfilled_on_first_search(self) -> None:
        (self.data_dir / "memory.json").write_text(
            json.dumps(
                [
                    {
                        "id": "fact_001",
                        "text": "旧事实一",
                        "created_at": "2026-01-01T00:00:00",
                    },
                    {
                        "id": "fact_002",
                        "text": "旧事实二",
                        "created_at": "2026-01-02T00:00:00",
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        embedder = FakeEmbedder(
            {
                "旧事实一": [1.0, 0.0],
                "旧事实二": [0.0, 1.0],
                "查询": [1.0, 0.0],
            }
        )
        with patch.object(self.facts, "_get_embedder", return_value=embedder):
            block = self.facts.prompt_block(
                self.facts.list_facts(), limit=1, query="查询"
            )
        self.assertIn("fact_001", block)
        rows = self._vector_rows()
        self.assertEqual(set(rows), {"fact_001", "fact_002"})
        self.assertEqual(
            self.facts._unpack_vector(rows["fact_001"]), [1.0, 0.0]
        )


if __name__ == "__main__":
    unittest.main()
