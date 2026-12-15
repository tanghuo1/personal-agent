"""阶段 D′ D3 本地文件索引工具测试。

所有用例只读写临时目录（DATA_DIR 与待索引目录都在 tempfile 下），
不访问网络，也不触碰真实用户数据。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import file_index_tools


class FileIndexCase(unittest.TestCase):
    """为每个用例准备独立的临时 DATA_DIR 与索引目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-file-index-")
        self.addCleanup(self._tmp.cleanup)
        # resolve()：Windows 临时目录可能是 8.3 短名，而工具内部 resolve()
        # 后是长名；不统一会让 is_relative_to 断言在 CI 上失败。
        base = Path(self._tmp.name).resolve()
        self.data_dir = base / "data"
        self.data_dir.mkdir()
        self.root = base / "docs"
        self.root.mkdir()
        env = patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    @property
    def db_file(self) -> Path:
        return self.data_dir / file_index_tools.INDEX_FILENAME

    def write_file(self, relative: str, text: str) -> Path:
        """在索引根目录下写一个 UTF-8 文本文件。"""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def touch_mtime(self, path: Path, delta: float = 5.0) -> None:
        """强制推进 mtime，避免文件系统时间精度导致增量判断失真。"""
        stat = path.stat()
        os.utime(path, (stat.st_atime, stat.st_mtime + delta))

    def build(self, **kwargs) -> dict:
        params = {"root": str(self.root), **kwargs}
        return file_index_tools.file_index_build(params)

    def search(self, query: str, **kwargs) -> dict:
        return file_index_tools.file_index_search({"query": query, **kwargs})


def _paths(result: dict) -> set[str]:
    return {item["path"] for item in result["data"]["results"]}


# ---------------------------------------------------------------------------
# 1. build 增量
# ---------------------------------------------------------------------------
class BuildIncrementalTests(FileIndexCase):
    def test_build_then_rerun_then_modify_one(self) -> None:
        """首次 indexed=3；重跑 indexed=0；改一个文件后 indexed=1。"""
        a = self.write_file("a.txt", "第一份文档，包含日历功能说明。")
        self.write_file("b.md", "Second document about indexing.")
        self.write_file("c.py", "def hello():\n    return 'world'\n")

        first = self.build()
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["indexed"], 3)
        self.assertEqual(first["data"]["skipped"], 0)
        self.assertEqual(first["data"]["removed"], 0)
        self.assertEqual(first["data"]["total"], 3)

        second = self.build()
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["indexed"], 0)
        self.assertEqual(second["data"]["skipped"], 3)
        self.assertEqual(second["data"]["total"], 3)

        a.write_text("第一份文档，内容已经更新。", encoding="utf-8")
        self.touch_mtime(a)
        third = self.build()
        self.assertTrue(third["ok"], third)
        self.assertEqual(third["data"]["indexed"], 1)
        self.assertEqual(third["data"]["skipped"], 2)
        self.assertEqual(third["data"]["total"], 3)

    def test_build_removes_deleted_file(self) -> None:
        """删掉一个文件后重跑，removed=1，total 减一。"""
        self.write_file("keep.txt", "保留的文件")
        victim = self.write_file("gone.txt", "即将被删除的文件")
        self.write_file("nested/deep.log", "日志内容")

        self.assertEqual(self.build()["data"]["indexed"], 3)

        victim.unlink()
        again = self.build()
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["data"]["removed"], 1)
        self.assertEqual(again["data"]["indexed"], 0)
        self.assertEqual(again["data"]["total"], 2)


# ---------------------------------------------------------------------------
# 2. search
# ---------------------------------------------------------------------------
class SearchTests(FileIndexCase):
    def test_chinese_and_english_hits_and_empty(self) -> None:
        """中文命中、英文命中，无结果时返回空数组。"""
        self.write_file("cn.txt", "这是一份项目说明，主要介绍日历功能的用法。")
        self.write_file("en.md", "The quick brown fox jumps over the lazy dog.")
        self.assertEqual(self.build()["data"]["indexed"], 2)

        chinese = self.search("日历功能")
        self.assertTrue(chinese["ok"], chinese)
        self.assertEqual(chinese["data"]["count"], 1)
        hit = chinese["data"]["results"][0]
        self.assertEqual(hit["name"], "cn.txt")
        self.assertTrue(hit["path"].endswith("cn.txt"))
        self.assertIn("日历功能", hit["snippet"])
        self.assertTrue(hit["mtime"])
        self.assertGreater(hit["size"], 0)

        # 2 字中文查询走 LIKE 兜底，也应命中。
        short_cn = self.search("日历")
        self.assertTrue(short_cn["ok"], short_cn)
        self.assertEqual(short_cn["data"]["count"], 1)

        english = self.search("brown fox")
        self.assertTrue(english["ok"], english)
        self.assertEqual(english["data"]["count"], 1)
        self.assertEqual(english["data"]["results"][0]["name"], "en.md")

        nothing = self.search("zzzz-not-present")
        self.assertTrue(nothing["ok"], nothing)
        self.assertEqual(nothing["data"]["results"], [])

    def test_search_limited_to_root(self) -> None:
        """root 参数只返回该目录内的命中。"""
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        (other / "other.txt").write_text("共享关键词 sharedkeyword 在另一个目录", encoding="utf-8")
        self.write_file("sub/inside.txt", "共享关键词 sharedkeyword 在当前目录")
        self.write_file("outside.md", "无关内容")

        self.assertEqual(self.build()["data"]["indexed"], 2)
        built_other = file_index_tools.file_index_build({"root": str(other)})
        self.assertEqual(built_other["data"]["indexed"], 1)

        both = self.search("sharedkeyword")
        self.assertTrue(both["ok"], both)
        self.assertEqual(both["data"]["count"], 2)

        limited = self.search("sharedkeyword", root=str(self.root))
        self.assertTrue(limited["ok"], limited)
        self.assertEqual(limited["data"]["count"], 1)
        only_path = limited["data"]["results"][0]["path"]
        self.assertTrue(only_path.endswith("inside.txt"))
        self.assertTrue(Path(only_path).is_relative_to(self.root))

        limited_other = self.search("sharedkeyword", root=str(other))
        self.assertEqual(limited_other["data"]["count"], 1)
        self.assertTrue(
            limited_other["data"]["results"][0]["path"].endswith("other.txt")
        )


# ---------------------------------------------------------------------------
# 3. clear
# ---------------------------------------------------------------------------
class ClearTests(FileIndexCase):
    def test_clear_all_then_search_empty(self) -> None:
        """清空索引后 search 返回 []。"""
        self.write_file("a.txt", "清理测试 clearkeyword 内容")
        self.assertEqual(self.build()["data"]["indexed"], 1)
        self.assertEqual(self.search("clearkeyword")["data"]["count"], 1)

        cleared = file_index_tools.file_index_clear({})
        self.assertTrue(cleared["ok"], cleared)
        self.assertEqual(cleared["data"]["removed"], 1)
        self.assertEqual(cleared["data"]["root"], None)

        after = self.search("clearkeyword")
        self.assertTrue(after["ok"], after)
        self.assertEqual(after["data"]["results"], [])

    def test_clear_one_root_keeps_other(self) -> None:
        """指定 root 只清该目录。"""
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        (other / "keep.txt").write_text("保留目录 keepkeyword", encoding="utf-8")
        self.write_file("drop.txt", "清理目录 dropkeyword")
        self.assertEqual(self.build()["data"]["indexed"], 1)
        self.assertEqual(
            file_index_tools.file_index_build({"root": str(other)})["data"]["indexed"],
            1,
        )

        cleared = file_index_tools.file_index_clear({"root": str(self.root)})
        self.assertTrue(cleared["ok"], cleared)
        self.assertEqual(cleared["data"]["removed"], 1)

        self.assertEqual(self.search("dropkeyword")["data"]["results"], [])
        self.assertEqual(self.search("keepkeyword")["data"]["count"], 1)


class StatusTests(FileIndexCase):
    def test_status_reports_roots_and_counts(self) -> None:
        """status 返回覆盖目录、文件数与构建时间。"""
        self.write_file("a.txt", "alpha")
        self.write_file("b.txt", "beta")
        self.build()

        status = file_index_tools.file_index_status({})
        self.assertTrue(status["ok"], status)
        data = status["data"]
        self.assertEqual(data["roots"], [str(self.root.resolve())])
        self.assertEqual(data["total_files"], 2)
        self.assertGreater(data["total_bytes"], 0)
        self.assertTrue(data["last_built"])

    def test_status_without_index_is_empty(self) -> None:
        """索引库不存在时返回空概况。"""
        status = file_index_tools.file_index_status({})
        self.assertTrue(status["ok"], status)
        self.assertEqual(status["data"]["roots"], [])
        self.assertEqual(status["data"]["total_files"], 0)
        self.assertIsNone(status["data"]["last_built"])


if __name__ == "__main__":
    unittest.main()
