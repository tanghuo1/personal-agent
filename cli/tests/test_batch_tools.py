"""批量搜索/批量读取工具验收：grep_files 与 read_many。

隔离方式与 ``test_i_b_file_tools.py`` 一致：把 ``agent.config.PROJECT_ROOT``
patch 到临时目录，真实读写临时文件，不触碰仓库。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import batch_tools
from tools.registry import TOOL_REGISTRY, get_handler, get_tool_schemas


class BatchToolCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-batch-tools-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.root), True)

        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "PERMISSION_MODE": "auto",
                "NO_COLOR": "1",
                "AGENT_WORKSPACE": "",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        root_patch = patch.object(batch_tools._config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def write_text(self, relative: str, content: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        return path

    def assert_tool_result(self, result: object, expected_ok: bool) -> dict:
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)
        return result

    # -- grep_files --------------------------------------------------------

    def test_grep_finds_matches_across_files(self) -> None:
        self.write_text("a.py", "alpha\nneedle here\nomega\n")
        self.write_text("sub/b.py", "first\nneedle two\n")

        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "needle"}), True
        )
        self.assertEqual(result["data"]["count"], 2)
        self.assertFalse(result["data"]["truncated"])
        self.assertNotIn("notice", result["data"])
        matches = {
            (item["file"], item["line"], item["text"])
            for item in result["data"]["matches"]
        }
        self.assertIn(("a.py", 2, "needle here"), matches)
        self.assertIn(("sub/b.py", 2, "needle two"), matches)

    def test_grep_max_chars_caps_the_whole_result(self) -> None:
        # 故意要 600 条：max_chars 必须把整份返回压到 8000 字符以内。
        self.write_text(
            "many.txt", "\n".join(f"needle line {index}" for index in range(600)) + "\n"
        )

        result = self.assert_tool_result(
            batch_tools.grep_files(
                {"pattern": "needle", "max_results": 600, "max_chars": 8000}
            ),
            True,
        )
        self.assertTrue(result["data"]["truncated"])
        self.assertLess(result["data"]["count"], 600)
        self.assertLessEqual(result["data"]["total_chars"], 8000)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), 8000)
        self.assertIn("notice", result["data"])
        self.assertIn("结果已截断", result["data"]["notice"])
        self.assertIn("缩小 pattern 或 path 范围", result["data"]["notice"])
        self.assertEqual(
            result["data"]["total_chars"],
            len(json.dumps(result["data"]["matches"], ensure_ascii=False)),
        )

    def test_grep_regex_and_context_lines(self) -> None:
        self.write_text("ids.txt", "id=41\nid=42\nid=43\n")

        result = self.assert_tool_result(
            batch_tools.grep_files(
                {"pattern": r"id=4[23]", "context_lines": 1}
            ),
            True,
        )
        matches = result["data"]["matches"]
        self.assertEqual([item["line"] for item in matches], [2, 3])
        self.assertIn("1: id=41", matches[0]["context"])
        self.assertIn("2: id=42", matches[0]["context"])
        self.assertIn("3: id=43", matches[0]["context"])

    def test_grep_glob_filters_files_at_any_depth(self) -> None:
        self.write_text("top.py", "needle top\n")
        self.write_text("pkg/nested.py", "needle nested\n")
        self.write_text("notes.txt", "needle text\n")

        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "needle", "glob": "**/*.py"}),
            True,
        )
        files = {item["file"] for item in result["data"]["matches"]}
        self.assertEqual(files, {"top.py", "pkg/nested.py"})

    def test_grep_truncates_at_max_results(self) -> None:
        self.write_text("hits.txt", "\n".join("hit" for _ in range(5)) + "\n")

        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "hit", "max_results": 2}), True
        )
        self.assertEqual(result["data"]["count"], 2)
        self.assertTrue(result["data"]["truncated"])
        self.assertIn("截断", result["message"])

    def test_grep_skips_binary_files(self) -> None:
        (self.root / "bin.dat").write_bytes(b"needle\x00binary")
        self.write_text("text.txt", "needle text\n")

        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "needle"}), True
        )
        self.assertEqual([item["file"] for item in result["data"]["matches"]], ["text.txt"])

    def test_grep_rejects_path_outside_the_workspace(self) -> None:
        outside = Path(tempfile.mkdtemp(prefix="agent-batch-outside-")).resolve()
        self.addCleanup(shutil.rmtree, str(outside), True)
        (outside / "secret.py").write_text("needle\n", encoding="utf-8")

        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "needle", "path": str(outside)}),
            False,
        )
        self.assertIn("拒绝", result["message"])

    def test_grep_rejects_a_file_as_search_root(self) -> None:
        self.write_text("single.py", "needle\n")
        result = self.assert_tool_result(
            batch_tools.grep_files({"pattern": "needle", "path": "single.py"}),
            False,
        )
        self.assertIn("不是目录", result["message"])

    # -- read_many ---------------------------------------------------------

    def test_read_many_reads_batch_and_truncates(self) -> None:
        long_content = "x" * 200
        self.write_text("long.txt", long_content)
        self.write_text("short.txt", "hello")

        result = self.assert_tool_result(
            batch_tools.read_many(
                {"paths": ["long.txt", "short.txt"], "max_chars_per_file": 50}
            ),
            True,
        )
        self.assertEqual(result["data"]["ok_count"], 2)
        self.assertEqual(result["data"]["failed_count"], 0)
        long_item, short_item = result["data"]["files"]
        self.assertEqual(long_item["relativePath"], "long.txt")
        self.assertEqual(len(long_item["content"]), 50)
        self.assertTrue(long_item["truncated"])
        self.assertEqual(long_item["chars"], 200)
        self.assertEqual(long_item["returned_chars"], 50)
        self.assertFalse(result["data"]["partial"])
        self.assertIn("notice", result["data"])
        self.assertFalse(short_item["truncated"])
        self.assertEqual(short_item["content"], "hello")
        self.assertEqual(short_item["returned_chars"], 5)

    def test_read_many_max_total_chars_stops_and_marks_partial(self) -> None:
        self.write_text("a.txt", "a" * 1500)
        self.write_text("b.txt", "b" * 1500)
        self.write_text("c.txt", "c" * 10)

        result = self.assert_tool_result(
            batch_tools.read_many(
                {
                    "paths": ["a.txt", "b.txt", "c.txt"],
                    "max_chars_per_file": 2000,
                    "max_total_chars": 1000,
                }
            ),
            True,
        )
        data = result["data"]
        self.assertTrue(data["partial"])
        self.assertTrue(data["notice"])
        self.assertEqual(data["unread"], ["b.txt", "c.txt"])
        self.assertEqual(len(data["files"]), 1)
        first = data["files"][0]
        self.assertEqual(first["returned_chars"], 1000)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["chars"], 1500)
        self.assertEqual(
            sum(item["returned_chars"] for item in data["files"]),
            1000,
        )
        self.assertIn("结果已截断", data["notice"])

    def test_read_many_no_notice_when_nothing_is_truncated(self) -> None:
        self.write_text("a.txt", "hello")
        self.write_text("b.txt", "world")
        result = self.assert_tool_result(
            batch_tools.read_many({"paths": ["a.txt", "b.txt"]}), True
        )
        self.assertFalse(result["data"]["partial"])
        self.assertNotIn("notice", result["data"])
        self.assertEqual(
            [item["returned_chars"] for item in result["data"]["files"]], [5, 5]
        )

    def test_read_many_one_bad_path_does_not_break_others(self) -> None:
        self.write_text("ok1.txt", "one")
        self.write_text("ok2.txt", "two")

        result = self.assert_tool_result(
            batch_tools.read_many(
                {"paths": ["ok1.txt", "missing.txt", "ok2.txt"]}
            ),
            True,
        )
        self.assertEqual(result["data"]["ok_count"], 2)
        self.assertEqual(result["data"]["failed_count"], 1)
        missing = [
            item for item in result["data"]["files"] if item["path"] == "missing.txt"
        ]
        self.assertEqual(len(missing), 1)
        self.assertIn("不存在", missing[0]["error"])
        self.assertEqual(
            [item["content"] for item in result["data"]["files"] if "error" not in item],
            ["one", "two"],
        )

    def test_read_many_all_bad_paths_fail_the_call(self) -> None:
        result = self.assert_tool_result(
            batch_tools.read_many({"paths": ["missing-a.txt", "missing-b.txt"]}),
            False,
        )
        self.assertEqual(result["data"]["failed_count"], 2)

    def test_read_many_rejects_outside_path_per_item(self) -> None:
        self.write_text("inside.txt", "ok")
        result = self.assert_tool_result(
            batch_tools.read_many({"paths": ["../outside.txt", "inside.txt"]}),
            True,
        )
        outside_item = result["data"]["files"][0]
        self.assertIn("error", outside_item)
        self.assertIn("拒绝", outside_item["error"])
        self.assertEqual(result["data"]["ok_count"], 1)

    def test_read_many_caps_the_batch_size(self) -> None:
        result = self.assert_tool_result(
            batch_tools.read_many({"paths": [f"f{i}.txt" for i in range(21)]}),
            False,
        )
        self.assertIn("最多 20 个", result["message"])

    # -- registry ----------------------------------------------------------

    def test_registry_exposes_batch_tools(self) -> None:
        names = {item["function"]["name"] for item in get_tool_schemas()}
        self.assertIn("grep_files", names)
        self.assertIn("read_many", names)
        self.assertFalse(TOOL_REGISTRY["grep_files"].mutating)
        self.assertFalse(TOOL_REGISTRY["read_many"].mutating)
        for name in ("grep_files", "read_many"):
            self.assertTrue(callable(get_handler(name)))
        description = TOOL_REGISTRY["grep_files"].description
        self.assertIn("优先用这个", description)
        self.assertIn("优先用这个", TOOL_REGISTRY["read_many"].description)


if __name__ == "__main__":
    unittest.main()
