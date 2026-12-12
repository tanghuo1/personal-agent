"""P2-3：history.json 的 JSONL 追加式存储。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.memory import history as history_module
from agent.memory.history import (
    append_history,
    count_history,
    load_history,
    read_history,
    write_history,
)


def contents(entries: list[dict]) -> list[str]:
    return [str(item.get("content")) for item in entries]


class HistoryJsonlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-history-jsonl-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.json"

    def test_append_writes_jsonl_and_reads_back(self) -> None:
        append_history({"role": "user", "content": "第一条"}, path=self.path)
        append_history({"role": "assistant", "content": "第二条"}, path=self.path)

        raw = self.path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "JSONL 不应带 BOM")
        self.assertTrue(raw.endswith(b"\n"), "最后一行应以 \\n 结尾")
        self.assertNotIn(b"\r\n", raw, "行尾必须是 \\n")
        lines = raw.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIsInstance(json.loads(line), dict)

        entries = load_history(10, path=self.path)
        self.assertEqual(contents(entries), ["第一条", "第二条"])
        self.assertTrue(all(item.get("timestamp") for item in entries))

    def test_load_history_returns_last_limit_in_order(self) -> None:
        for index in range(10):
            append_history({"role": "user", "content": f"历史-{index}"}, path=self.path)

        entries = load_history(3, path=self.path)
        self.assertEqual(contents(entries), ["历史-7", "历史-8", "历史-9"])
        self.assertEqual(count_history(self.path), 10)

    def test_load_history_returns_empty_for_non_positive_limit(self) -> None:
        append_history({"role": "user", "content": "x"}, path=self.path)
        self.assertEqual(load_history(0, path=self.path), [])
        self.assertEqual(load_history(-1, path=self.path), [])

    def test_legacy_array_is_read_and_migrated_on_append(self) -> None:
        legacy = [
            {"role": "user", "content": "旧-1"},
            {"role": "assistant", "content": "旧-2"},
            {"role": "user", "content": "旧-3"},
        ]
        self.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

        self.assertEqual(contents(load_history(10, path=self.path)), contents(legacy))
        self.assertEqual(count_history(self.path), 3)

        append_history({"role": "assistant", "content": "新-4"}, path=self.path)

        raw = self.path.read_bytes()
        self.assertFalse(raw.lstrip(b"\xef\xbb\xbf").lstrip().startswith(b"["))
        lines = [line for line in raw.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertIsInstance(json.loads(line), dict)
        self.assertEqual(
            contents(load_history(10, path=self.path)),
            contents(legacy) + ["新-4"],
        )

    def test_compact_when_over_limit(self) -> None:
        with mock.patch.dict(os.environ, {"HISTORY_MAX_ENTRIES": "5"}):
            for index in range(7):
                append_history(
                    {"role": "user", "content": f"第-{index}"}, path=self.path
                )
            entries = load_history(10, path=self.path)
            count = count_history(self.path)

        lines = [
            line
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(lines), 5, "超限后文件应只保留上限条数")
        self.assertEqual(count, 5)
        self.assertEqual(contents(entries), ["第-2", "第-3", "第-4", "第-5", "第-6"])

    def test_bad_and_blank_lines_are_skipped(self) -> None:
        good1 = json.dumps({"role": "user", "content": "好-1"}, ensure_ascii=False)
        good2 = json.dumps({"role": "assistant", "content": "好-2"}, ensure_ascii=False)
        self.path.write_text(
            f"{good1}\n\nnot-json\n[1,2,3]\n{good2}\n",
            encoding="utf-8",
        )

        entries = load_history(10, path=self.path)
        self.assertEqual(contents(entries), ["好-1", "好-2"])
        self.assertEqual(count_history(self.path), 2)

    def test_write_history_roundtrip_and_type_filter(self) -> None:
        write_history(
            [
                {"role": "user", "content": "a"},
                "not-a-dict",  # type: ignore[list-item]
                {"role": "assistant", "content": "b"},
            ],
            path=self.path,
        )
        self.assertEqual(contents(read_history(self.path)), ["a", "b"])
        self.assertEqual(count_history(self.path), 2)

    def test_legacy_migration_failure_keeps_original_file(self) -> None:
        legacy = [{"role": "user", "content": "保底"}]
        original = json.dumps(legacy, ensure_ascii=False)
        self.path.write_text(original, encoding="utf-8")

        with mock.patch.object(
            history_module,
            "_write_history_atomic",
            side_effect=OSError("disk full"),
        ):
            append_history({"role": "user", "content": "新条目"}, path=self.path)

        self.assertEqual(
            self.path.read_text(encoding="utf-8"), original, "迁移失败不得丢原数据"
        )
        self.assertEqual(contents(load_history(10, path=self.path)), ["保底"])

    def test_tail_read_of_large_file_returns_last_entries(self) -> None:
        entries = [
            {"role": "user", "content": f"大文件-{index}"} for index in range(1000)
        ]
        write_history(entries, path=self.path)

        tail = load_history(5, path=self.path)
        self.assertEqual(contents(tail), [f"大文件-{index}" for index in range(995, 1000)])

    def test_single_append_io_stays_under_10kb(self) -> None:
        """1000 条约 1KB 的历史，单次 append 只应写入新增的一行。"""
        entries = [
            {"role": "user", "content": "x" * 1000} for _ in range(1000)
        ]
        write_history(entries, path=self.path)
        size_before = self.path.stat().st_size

        with mock.patch.dict(os.environ, {"HISTORY_MAX_ENTRIES": "2000"}):
            append_history({"role": "assistant", "content": "y" * 1000}, path=self.path)

        size_after = self.path.stat().st_size
        written = size_after - size_before
        print(f"[P2-3] 1000 条历史下单次 append 实际写入 {written} 字节")
        self.assertGreater(written, 0)
        self.assertLess(written, 10 * 1024, f"单次 append 写入过多：{written} 字节")
        self.assertEqual(contents(load_history(1, path=self.path)), ["y" * 1000])


if __name__ == "__main__":
    unittest.main()