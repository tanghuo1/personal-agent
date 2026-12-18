"""F13：文件改动可撤销（file-history + /undo）。

先红后绿：本文件在改动前运行会因配置常量/``agent.file_history`` 缺失、
``/undo`` 未注册、工具不备份原文件、桌面会话菜单没有入口而失败。

覆盖任务书「测试」四类要求：
1. 改（write_file/edit_file/apply_patch）、建（write_file/write_office_document）、
   删（file_history.record_delete）三类文件改动后 ``/undo`` 完全复原；
2. 文件在撤销前又被用户手动改过时提示冲突并跳过该文件；
3. 单文件 > 20 MB 不备份并在工具结果里提示；
4. 配额清理：保留最近 50 轮或 1 GB，先到先清。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from cli import commands  # noqa: E402
from cli.commands import CommandContext  # noqa: E402
from tools import file_tools, ooxml_tool, patch_tool, registry  # noqa: E402


class _FakeSession:
    """只提供 /undo 需要的会话标识属性。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.id = session_id


class _F13Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f13-file-undo-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.data_dir = self.root / "data"
        env = {
            "DATA_DIR": str(self.data_dir),
            "PERMISSION_MODE": "auto",
            "AGENT_WORKSPACE": "",
            "NO_COLOR": "1",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "FILE_HISTORY_MAX_TURNS",
            "FILE_HISTORY_MAX_BYTES",
            "FILE_HISTORY_MAX_FILE_BYTES",
        ):
            os.environ.pop(key, None)
        workspace = mock.patch.object(
            config, "PROJECT_ROOT", self.workspace
        )
        workspace.start()
        self.addCleanup(workspace.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)
        file_tools.clear_session_writes()
        self.addCleanup(file_tools.clear_session_writes)

    def write_raw(self, relative: str, data: bytes) -> Path:
        target = self.workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def write_text(self, relative: str, text: str) -> Path:
        return self.write_raw(relative, text.encode("utf-8"))

    def read_text(self, relative: str) -> str:
        return (self.workspace / relative).read_text(encoding="utf-8")

    def dispatch(self, text: str, session_id: str | None = "sess-f13") -> str:
        ctx = CommandContext()
        if session_id:
            ctx = CommandContext(session=_FakeSession(session_id))
        return commands.dispatch_command(text, ctx)

    def in_turn(self, session_id: str = "sess-f13", turn_id: str = "turn-1"):
        return registry.action_context(session_id=session_id, turn_id=turn_id)

    def history_dir(self, turn_id: str = "turn-1") -> Path:
        return self.data_dir / "file-history" / turn_id

    def backup_path(self, relative: str, turn_id: str = "turn-1") -> Path:
        return self.history_dir(turn_id) / relative


class ConfigTests(_F13Case):
    def test_defaults_and_env_overrides(self) -> None:
        self.assertEqual(config.FILE_HISTORY_DIRNAME, "file-history")
        self.assertEqual(config.FILE_HISTORY_MAX_TURNS, 50)
        self.assertEqual(config.FILE_HISTORY_MAX_BYTES, 1024 * 1024 * 1024)
        self.assertEqual(config.FILE_HISTORY_MAX_FILE_BYTES, 20 * 1024 * 1024)
        self.assertEqual(config.get_file_history_max_turns(), 50)
        self.assertEqual(config.get_file_history_max_bytes(), 1024 * 1024 * 1024)
        self.assertEqual(
            config.get_file_history_max_file_bytes(), 20 * 1024 * 1024
        )
        settings = config.get_settings()
        self.assertEqual(settings.file_history_max_turns, 50)
        self.assertEqual(settings.file_history_max_bytes, 1024 * 1024 * 1024)
        self.assertEqual(
            settings.file_history_max_file_bytes, 20 * 1024 * 1024
        )

        os.environ["FILE_HISTORY_MAX_TURNS"] = "7"
        os.environ["FILE_HISTORY_MAX_BYTES"] = "1234"
        os.environ["FILE_HISTORY_MAX_FILE_BYTES"] = "99"
        self.assertEqual(config.get_file_history_max_turns(), 7)
        self.assertEqual(config.get_file_history_max_bytes(), 1234)
        self.assertEqual(config.get_file_history_max_file_bytes(), 99)
        os.environ["FILE_HISTORY_MAX_TURNS"] = "bad"
        self.assertEqual(config.get_file_history_max_turns(), 50)


class BackupAndUndoTests(_F13Case):
    def test_tool_writes_copy_original_to_turn_directory(self) -> None:
        self.write_text("notes/overwrite.txt", "old write")
        self.write_text("notes/edit.txt", "alpha beta\n")
        self.write_text("notes/patched.txt", "value = 1\n")
        patch = (
            "--- a/notes/patched.txt\n+++ b/notes/patched.txt\n"
            "@@ -1 +1 @@\n-value = 1\n+value = 2\n"
        )
        with self.in_turn(session_id="sess-backup", turn_id="turn-backup"):
            overwritten = file_tools.write_file(
                {"path": "notes/overwrite.txt", "content": "new write", "overwrite": True}
            )
            edited = file_tools.edit_file(
                {"path": "notes/edit.txt", "old": "beta", "new": "gamma"}
            )
            patched = patch_tool.apply_patch({"patch": patch})
            created = file_tools.write_file(
                {"path": "notes/created.txt", "content": "fresh"}
            )
            office = ooxml_tool.write_office_document(
                {"path": "notes/generated.docx", "paragraphs": ["hello"]}
            )
        for result in (overwritten, edited, patched, created, office):
            self.assertIs(result["ok"], True, result)

        base = self.data_dir / "file-history" / "turn-backup"
        self.assertEqual((base / "notes" / "overwrite.txt").read_text(encoding="utf-8"), "old write")
        self.assertEqual((base / "notes" / "edit.txt").read_text(encoding="utf-8"), "alpha beta\n")
        self.assertEqual((base / "notes" / "patched.txt").read_text(encoding="utf-8"), "value = 1\n")
        # 新建文件只记路径，不复制原文件（本来就没有原文件）。
        self.assertFalse((base / "notes" / "created.txt").exists())
        self.assertFalse((base / "notes" / "generated.docx").exists())
        manifest = (base / "manifest.json").read_text(encoding="utf-8")
        self.assertIn("created.txt", manifest)
        self.assertIn("generated.docx", manifest)

    def test_undo_restores_modified_created_and_deleted_files(self) -> None:
        self.write_text("mod-write.txt", "original-write")
        self.write_text("mod-edit.txt", "before edit\n")
        self.write_text("mod-patch.txt", "x = 1\n")
        self.write_text("to-delete.txt", "delete me later")
        patch = (
            "--- a/mod-patch.txt\n+++ b/mod-patch.txt\n"
            "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        )
        with self.in_turn(session_id="sess-undo", turn_id="turn-undo"):
            self.assertTrue(
                file_tools.write_file(
                    {"path": "mod-write.txt", "content": "changed", "overwrite": True}
                )["ok"]
            )
            self.assertTrue(
                file_tools.edit_file(
                    {"path": "mod-edit.txt", "old": "before edit", "new": "after edit"}
                )["ok"]
            )
            self.assertTrue(patch_tool.apply_patch({"patch": patch})["ok"])
            self.assertTrue(
                file_tools.write_file({"path": "brand-new.txt", "content": "new"})["ok"]
            )
            self.assertTrue(
                ooxml_tool.write_office_document(
                    {"path": "new-doc.docx", "paragraphs": ["hi"]}
                )["ok"]
            )
            # 「删」：记录删除原文件后从磁盘移除。
            from agent import file_history

            deleted = file_history.record_delete(self.workspace / "to-delete.txt")
            self.assertIsNotNone(deleted)
            (self.workspace / "to-delete.txt").unlink()

        self.assertEqual(self.read_text("mod-write.txt"), "changed")
        self.assertEqual(self.read_text("mod-edit.txt"), "after edit\n")
        self.assertEqual(self.read_text("mod-patch.txt"), "x = 2\n")
        self.assertTrue((self.workspace / "brand-new.txt").is_file())
        self.assertTrue((self.workspace / "new-doc.docx").is_file())
        self.assertFalse((self.workspace / "to-delete.txt").exists())

        # 预览：列出清单，不修改任何文件。
        preview = self.dispatch("/undo", session_id="sess-undo")
        for needle in ("mod-write.txt", "mod-edit.txt", "mod-patch.txt", "brand-new.txt", "to-delete.txt"):
            self.assertIn(needle, preview)
        self.assertEqual(self.read_text("mod-write.txt"), "changed")
        self.assertTrue((self.workspace / "brand-new.txt").is_file())

        # 确认恢复：改的还原、建的删除、删的恢复。
        result = self.dispatch("/undo confirm", session_id="sess-undo")
        self.assertIn("已撤销", result)
        self.assertEqual(self.read_text("mod-write.txt"), "original-write")
        self.assertEqual(self.read_text("mod-edit.txt"), "before edit\n")
        self.assertEqual(self.read_text("mod-patch.txt"), "x = 1\n")
        self.assertFalse((self.workspace / "brand-new.txt").exists())
        self.assertFalse((self.workspace / "new-doc.docx").exists())
        self.assertEqual(self.read_text("to-delete.txt"), "delete me later")

        # 恢复本身写入 F11 actions 记录。
        from daemon import actions as actions_store

        rows = actions_store.list_actions(session_id="sess-undo")
        self.assertTrue(rows, "撤销恢复必须写入 F11 操作记录")
        self.assertEqual(rows[0]["tool"], "undo")
        self.assertEqual(rows[0]["turn_id"], "turn-undo")
        self.assertEqual(rows[0]["result"], "ok")

        # 本轮历史已消费；再次 /undo 提示没有可撤销内容。
        self.assertIn("没有可撤销", self.dispatch("/undo", session_id="sess-undo"))

    def test_undo_y_without_prior_listing_only_lists(self) -> None:
        """B2：没先列过清单时，/undo y 也只列清单，不直接回退。"""
        self.write_text("undo-y.txt", "original")
        with self.in_turn(session_id="sess-undoy", turn_id="turn-undoy"):
            self.assertTrue(
                file_tools.write_file(
                    {"path": "undo-y.txt", "content": "changed", "overwrite": True}
                )["ok"]
            )
        self.assertEqual(self.read_text("undo-y.txt"), "changed")

        output = self.dispatch("/undo y", session_id="sess-undoy")
        self.assertIn("undo-y.txt", output)
        self.assertNotIn("已撤销", output)
        self.assertEqual(self.read_text("undo-y.txt"), "changed")

        # 列过清单之后，再确认才会真正恢复。
        result = self.dispatch("/undo confirm", session_id="sess-undoy")
        self.assertIn("已撤销", result)
        self.assertEqual(self.read_text("undo-y.txt"), "original")

    def test_conflict_file_is_reported_and_skipped(self) -> None:
        self.write_text("conflict.txt", "v0")
        self.write_text("clean.txt", "clean-0")
        with self.in_turn(session_id="sess-conflict", turn_id="turn-conflict"):
            file_tools.write_file(
                {"path": "conflict.txt", "content": "v1", "overwrite": True}
            )
            file_tools.write_file(
                {"path": "clean.txt", "content": "clean-1", "overwrite": True}
            )
        # 用户手动改了冲突文件。
        self.write_text("conflict.txt", "user manual edit")

        preview = self.dispatch("/undo", session_id="sess-conflict")
        self.assertIn("冲突", preview)
        self.assertIn("conflict.txt", preview)

        result = self.dispatch("/undo confirm", session_id="sess-conflict")
        self.assertIn("跳过", result)
        self.assertIn("冲突", result)
        self.assertEqual(self.read_text("conflict.txt"), "user manual edit")
        self.assertEqual(self.read_text("clean.txt"), "clean-0")

    def test_oversized_file_is_not_backed_up_and_notice_returned(self) -> None:
        big_size = 20 * 1024 * 1024 + 16
        big = self.workspace / "big.bin"
        marker = "UNIQUE_MARKER"
        replacement = "CHANGED_MARK!!"
        with open(big, "wb") as handle:
            handle.write(marker.encode("utf-8"))
            handle.write(b"x" * (big_size - len(marker)))
        with self.in_turn(session_id="sess-big", turn_id="turn-big"):
            result = file_tools.edit_file(
                {"path": "big.bin", "old": marker, "new": replacement}
            )
        self.assertIs(result["ok"], True, result)
        self.assertIn("20 MB", result["message"])
        self.assertIn("未备份", result["message"])
        turn_dir = self.data_dir / "file-history" / "turn-big"
        backups = [p for p in turn_dir.rglob("*") if p.is_file() and p.name != "manifest.json"]
        self.assertEqual(backups, [])

        preview = self.dispatch("/undo", session_id="sess-big")
        self.assertIn("big.bin", preview)
        self.assertIn("未备份", preview)
        self.dispatch("/undo confirm", session_id="sess-big")
        # 没有备份，无法还原；文件保持本轮写入后的内容。
        self.assertTrue(big.read_bytes().startswith(replacement.encode("utf-8")))

    def test_quota_keeps_newest_turns_and_cleans_oldest(self) -> None:
        from agent import file_history

        os.environ["FILE_HISTORY_MAX_TURNS"] = "3"
        for index in range(5):
            self.write_text("shared.txt", f"original-{index}")
            turn_id = f"turn-q{index}"
            with self.in_turn(session_id="sess-quota", turn_id=turn_id):
                result = file_tools.write_file(
                    {"path": "shared.txt", "content": f"new-{index}", "overwrite": True}
                )
                self.assertIs(result["ok"], True, result)
        base = self.data_dir / "file-history"
        remaining = sorted(path.name for path in base.iterdir() if path.is_dir())
        self.assertEqual(remaining, ["turn-q2", "turn-q3", "turn-q4"])

        # 字节配额：先到先清，超限时删除最旧的轮次。
        os.environ["FILE_HISTORY_MAX_TURNS"] = "50"
        sizes = {
            path.name: sum(
                item.stat().st_size for item in path.rglob("*") if item.is_file()
            )
            for path in base.iterdir()
            if path.is_dir()
        }
        total_before = sum(sizes.values())
        os.environ["FILE_HISTORY_MAX_BYTES"] = str(total_before - sizes["turn-q2"])
        removed = file_history.prune_turns()
        remaining = sorted(path.name for path in base.iterdir() if path.is_dir())
        self.assertEqual(removed, ["turn-q2"])
        self.assertEqual(remaining, ["turn-q3", "turn-q4"])


if __name__ == "__main__":
    unittest.main()
