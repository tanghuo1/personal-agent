"""M11 实体化记忆：提炼输出实体、按 name 去重、事实挂 entity_id、旧数据兼容。"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def _reply(content: str) -> SimpleNamespace:
    return SimpleNamespace(content=content)


def _turn(count: int = 4) -> list[dict]:
    return [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"消息 {index}"}
        for index in range(count)
    ]


class MemoryEntitiesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.memory = importlib.import_module("agent.memory")
        self.temp = tempfile.TemporaryDirectory(prefix="memory-entities-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp.name,
                "MEMORY_AUTOEXTRACT_ENABLED": "1",
                "MEMORY_AUTOEXTRACT_MIN_TURNS": "4",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.facts_file = self.data_dir / "memory.json"

    def test_extract_writes_entities_and_links_fact_entity_id(self) -> None:
        llm_call = Mock(
            return_value=_reply(
                json.dumps(
                    {
                        "facts": [
                            {
                                "text": "张三负责项目 Alpha",
                                "action": "add",
                                "source": "user",
                                "inferred": False,
                                "entity": "张三",
                            }
                        ],
                        "entities": [
                            {
                                "type": "person",
                                "name": "张三",
                                "aliases": ["老张"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        )
        written = self.memory.maybe_extract_facts(_turn(), llm_call=llm_call)
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0]["entity_id"], "ent_001")

        prompt = llm_call.call_args.args[0][0]["content"]
        self.assertIn("entities", prompt)
        self.assertIn("person", prompt)

        raw = json.loads(self.facts_file.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        self.assertEqual(len(raw["entities"]), 1)
        entity = raw["entities"][0]
        self.assertEqual(entity["id"], "ent_001")
        self.assertEqual(entity["type"], "person")
        self.assertEqual(entity["name"], "张三")
        self.assertEqual(entity["aliases"], ["老张"])
        self.assertEqual(raw["facts"][0]["entity_id"], "ent_001")
        self.assertEqual(self.memory.list_entities(), raw["entities"])

    def test_entity_same_name_is_deduplicated_and_aliases_merged(self) -> None:
        llm_call = Mock(
            return_value=_reply(
                json.dumps(
                    {
                        "facts": [
                            {"text": "张三住在北京", "entity": "张三"},
                            {"text": "张三喜欢咖啡", "entity": "张三"},
                        ],
                        "entities": [
                            {"type": "person", "name": "张三", "aliases": ["老张"]},
                            {"type": "person", "name": "张三", "aliases": ["小张"]},
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        )
        written = self.memory.maybe_extract_facts(_turn(), llm_call=llm_call)
        self.assertEqual(len(written), 2)
        self.assertTrue(all(item["entity_id"] == "ent_001" for item in written))

        # 第二次提炼再次出现同名实体：仍只有 1 个实体，id 不变，别名合并。
        llm_call_2 = Mock(
            return_value=_reply(
                json.dumps(
                    {
                        "facts": [
                            {"text": "张三下个月去上海", "entity": "张三"},
                        ],
                        "entities": [
                            {"type": "person", "name": "张三", "aliases": ["三哥"]}
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        )
        self.memory.maybe_extract_facts(_turn(), llm_call=llm_call_2)
        entities = self.memory.list_entities()
        self.assertEqual(len(entities), 1)
        self.assertEqual(entities[0]["id"], "ent_001")
        self.assertEqual(
            set(entities[0]["aliases"]), {"老张", "小张", "三哥"}
        )
        facts = self.memory.list_facts()
        self.assertEqual(len(facts), 3)
        self.assertTrue(all(item.get("entity_id") == "ent_001" for item in facts))

    def test_legacy_data_without_entities_is_readable(self) -> None:
        legacy = [
            {
                "id": "fact_001",
                "text": "旧格式事实",
                "created_at": "2026-01-01T00:00:00",
                "source": "user",
                "inferred": False,
            }
        ]
        self.facts_file.write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
        )
        self.assertEqual(
            [item["text"] for item in self.memory.list_facts()], ["旧格式事实"]
        )
        self.assertEqual(self.memory.list_entities(), [])
        block = self.memory.facts_prompt_block()
        self.assertIn("旧格式事实", block)

        # 旧对象格式（没有 entities 字段）同样可读。
        self.facts_file.write_text(
            json.dumps({"facts": legacy}, ensure_ascii=False), encoding="utf-8"
        )
        self.assertEqual(len(self.memory.list_facts()), 1)
        self.assertEqual(self.memory.list_entities(), [])

    def test_add_fact_accepts_optional_entity_id(self) -> None:
        first = self.memory.add_fact("带实体的事实", entity_id="ent_001")
        second = self.memory.add_fact("无实体的事实")
        self.assertEqual(first["entity_id"], "ent_001")
        self.assertNotIn("entity_id", second)
        facts = self.memory.list_facts()
        self.assertEqual(facts[0].get("entity_id"), "ent_001")
        self.assertNotIn("entity_id", facts[1])


if __name__ == "__main__":
    unittest.main()
