"""技能包 3/3：TikTok 素材流水线工具测试。

所有用例只读写临时 ``DATA_DIR``，不访问网络、不调用 yt-dlp，也不下载文件。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import registry
from tools import tiktok_pipeline_tools as tp


def _url(video_id: str, user: str = "user") -> str:
    """拼一个 TikTok 视频链接。"""
    return f"https://www.tiktok.com/@{user}/video/{video_id}"


class PipelineCase(unittest.TestCase):
    """为每个用例准备独立的临时 DATA_DIR。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-tiktok-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    @property
    def pipeline_file(self) -> Path:
        return self.root / tp.PIPELINE_FILENAME

    def seed(self, items: list[dict]) -> None:
        self.pipeline_file.write_text(
            json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8"
        )

    def stored_items(self) -> list[dict]:
        return json.loads(self.pipeline_file.read_text(encoding="utf-8"))["items"]

    def add(self, urls: list[str]) -> dict:
        return tp.pipeline_add({"urls": urls})

    def set_status(self, index: int, status: str) -> None:
        items = self.stored_items()
        items[index]["status"] = status
        self.seed(items)


# ---------------------------------------------------------------------------
# 1. pipeline_add：新增与去重
# ---------------------------------------------------------------------------
class AddTests(PipelineCase):
    def test_add_three_then_same_three_skipped(self) -> None:
        urls = [_url("1000000000000000001"), _url("1000000000000000002"), _url("1000000000000000003")]

        first = self.add(urls)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["added"], 3)
        self.assertEqual(first["data"]["skipped"], 0)
        self.assertEqual(len(self.stored_items()), 3)

        second = self.add(urls)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["added"], 0)
        self.assertEqual(second["data"]["skipped"], 3)
        self.assertEqual(len(self.stored_items()), 3)

    def test_add_requires_url_array(self) -> None:
        self.assertFalse(tp.pipeline_add({})["ok"])
        self.assertFalse(tp.pipeline_add({"urls": []})["ok"])
        self.assertFalse(tp.pipeline_add({"urls": "not-a-list"})["ok"])

    def test_add_stores_expected_fields(self) -> None:
        result = self.add([_url("123456")])
        self.assertTrue(result["ok"], result)
        item = self.stored_items()[0]
        self.assertEqual(item["id"], "t_001")
        self.assertEqual(item["video_id"], "123456")
        self.assertEqual(item["platform"], "tiktok")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["title"], "")
        self.assertEqual(item["group"], "")
        self.assertTrue(item["added_at"])


# ---------------------------------------------------------------------------
# 2. video_id 解析
# ---------------------------------------------------------------------------
class VideoIdTests(PipelineCase):
    def test_extract_video_id_from_path(self) -> None:
        self.assertEqual(
            tp.extract_video_id("https://www.tiktok.com/@user/video/123456"),
            "123456",
        )
        self.assertEqual(
            tp.extract_video_id("https://www.tiktok.com/@user/video/7421234567890123456?is_copy_url=1"),
            "7421234567890123456",
        )

    def test_extract_video_id_from_query_and_short_link(self) -> None:
        self.assertEqual(
            tp.extract_video_id("https://example.com/watch?aweme_id=987654321"),
            "987654321",
        )
        self.assertEqual(tp.extract_video_id("https://vt.tiktok.com/ZSabc/"), "")

    def test_added_item_keeps_parsed_video_id(self) -> None:
        self.add([_url("123456")])
        self.assertEqual(self.stored_items()[0]["video_id"], "123456")


# ---------------------------------------------------------------------------
# 3. pipeline_status
# ---------------------------------------------------------------------------
class StatusTests(PipelineCase):
    def test_status_counts_follow_stored_status(self) -> None:
        self.add([_url("111111"), _url("222222"), _url("333333")])

        initial = tp.pipeline_status({})
        self.assertTrue(initial["ok"], initial)
        self.assertEqual(initial["data"]["pending"], 3)
        self.assertEqual(initial["data"]["downloading"], 0)
        self.assertEqual(initial["data"]["done"], 0)
        self.assertEqual(initial["data"]["skipped"], 0)
        self.assertEqual(initial["data"]["total"], 3)

        self.set_status(0, "done")
        self.set_status(1, "downloading")
        self.set_status(2, "skipped")
        updated = tp.pipeline_status({})["data"]
        self.assertEqual(updated, {
            "pending": 0,
            "downloading": 1,
            "done": 1,
            "skipped": 1,
            "total": 3,
        })

    def test_status_on_empty_queue(self) -> None:
        data = tp.pipeline_status({})["data"]
        self.assertEqual(data, {
            "pending": 0,
            "downloading": 0,
            "done": 0,
            "skipped": 0,
            "total": 0,
        })


# ---------------------------------------------------------------------------
# 4. pipeline_group
# ---------------------------------------------------------------------------
class GroupTests(PipelineCase):
    def test_group_31_items_into_30_plus_1(self) -> None:
        urls = [_url(str(200000 + index)) for index in range(31)]
        self.assertTrue(self.add(urls)["ok"])

        result = tp.pipeline_group({})
        self.assertTrue(result["ok"], result)
        groups = result["data"]["groups"]
        self.assertEqual(result["data"]["total"], 31)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["platform"], "tiktok")
        self.assertEqual(groups[0]["count"], 30)
        self.assertEqual(groups[1]["count"], 1)
        self.assertTrue(groups[0]["group"])
        self.assertEqual(groups[0]["directory"], groups[0]["group"])
        self.assertNotEqual(groups[0]["group"], groups[1]["group"])

        stored = self.stored_items()
        self.assertEqual(stored[0]["group"], groups[0]["group"])
        self.assertEqual(stored[29]["group"], groups[0]["group"])
        self.assertEqual(stored[30]["group"], groups[1]["group"])
        self.assertTrue(all(item["group"] for item in stored))

    def test_group_separates_platforms(self) -> None:
        self.add([
            _url("111111"),
            "https://www.douyin.com/video/222222",
            _url("333333"),
        ])
        groups = tp.pipeline_group({})["data"]["groups"]
        platforms = {group["platform"] for group in groups}
        self.assertEqual(platforms, {"tiktok", "douyin"})
        self.assertEqual(sum(group["count"] for group in groups), 3)
        stored = self.stored_items()
        self.assertEqual(
            {item["platform"] for item in stored}, {"tiktok", "douyin"}
        )


# ---------------------------------------------------------------------------
# 5. pipeline_ledger
# ---------------------------------------------------------------------------
class LedgerTests(PipelineCase):
    def test_ledger_filter_by_status(self) -> None:
        self.add([_url("111111"), _url("222222"), _url("333333")])
        self.set_status(1, "done")

        all_items = tp.pipeline_ledger({})["data"]
        self.assertEqual(all_items["count"], 3)
        self.assertEqual(all_items["total"], 3)

        done = tp.pipeline_ledger({"status": "done"})["data"]
        self.assertEqual(done["count"], 1)
        self.assertEqual(done["items"][0]["id"], "t_002")

        pending = tp.pipeline_ledger({"status": "pending"})["data"]
        self.assertEqual(pending["count"], 2)

    def test_ledger_returns_most_recent_first_and_honours_limit(self) -> None:
        self.add([_url("111111"), _url("222222"), _url("333333")])
        result = tp.pipeline_ledger({"limit": 2})["data"]
        self.assertEqual(result["count"], 2)
        self.assertEqual([item["id"] for item in result["items"]], ["t_003", "t_002"])

    def test_ledger_rejects_bad_status_and_limit(self) -> None:
        self.assertFalse(tp.pipeline_ledger({"status": "unknown"})["ok"])
        self.assertFalse(tp.pipeline_ledger({"limit": 0})["ok"])


# ---------------------------------------------------------------------------
# 6. pipeline_dedup（只读查重）
# ---------------------------------------------------------------------------
class DedupTests(PipelineCase):
    def test_dedup_reports_repeated_video_id(self) -> None:
        self.seed([
            {"id": "t_001", "url": _url("123456"), "video_id": "123456"},
            {"id": "t_002", "url": _url("123456", user="other"), "video_id": "123456"},
            {"id": "t_003", "url": _url("654321"), "video_id": "654321"},
        ])

        result = tp.pipeline_dedup({})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["count"], 1)
        duplicate = result["data"]["duplicates"][0]
        self.assertEqual(duplicate["video_id"], "123456")
        self.assertEqual(duplicate["count"], 2)
        self.assertEqual(duplicate["ids"], ["t_001", "t_002"])

    def test_dedup_on_empty_queue(self) -> None:
        result = tp.pipeline_dedup({})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["count"], 0)
        self.assertEqual(result["data"]["duplicates"], [])


# ---------------------------------------------------------------------------
# 7. 注册表登记与权限标注
# ---------------------------------------------------------------------------
class RegistryTests(unittest.TestCase):
    def test_registered_with_expected_permissions(self) -> None:
        readonly = ("pipeline_dedup", "pipeline_status", "pipeline_ledger")
        low_risk_write = ("pipeline_add", "pipeline_group")

        for name in readonly:
            spec = registry.TOOL_REGISTRY.get(name)
            self.assertIsNotNone(spec, name)
            assert spec is not None
            self.assertFalse(spec.mutating, name)
            self.assertFalse(spec.confirm_required, name)

        for name in low_risk_write:
            spec = registry.TOOL_REGISTRY.get(name)
            self.assertIsNotNone(spec, name)
            assert spec is not None
            self.assertTrue(spec.mutating, name)
            self.assertFalse(spec.confirm_required, name)

        # R1：带能力标签的工具经 get_handler 守卫包装，spec 内保留原始 handler。
        self.assertIs(registry.TOOL_REGISTRY["pipeline_add"].handler, tp.pipeline_add)
        self.assertIs(registry.TOOL_REGISTRY["pipeline_ledger"].handler, tp.pipeline_ledger)
        self.assertTrue(callable(registry.get_handler("pipeline_add")))
        self.assertTrue(callable(registry.get_handler("pipeline_ledger")))

        names = {schema["function"]["name"] for schema in registry.get_tool_schemas()}
        self.assertLessEqual(
            {"pipeline_add", "pipeline_dedup", "pipeline_status",
             "pipeline_group", "pipeline_ledger"},
            names,
        )


if __name__ == "__main__":
    unittest.main()
