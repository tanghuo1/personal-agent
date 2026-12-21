"""A1：全盘模式回归（apply_patch 改 base 外文件、/undo 清理边界）。

先红后绿：其中两条核心用例在改动前（ffaa72e）必须失败：

- ``test_full_disk_apply_patch_modifies_absolute_file_outside_base``：
  base 外绝对路径文件被 ``_normalise_header_path`` 算成相对盘符根，
  ``_assert_target_unchanged`` 用 workspace_base 拼回去导致误报
  「目标路径在应用前发生变化，拒绝覆盖」；
- ``test_full_disk_undo_deletes_created_file_prunes_base_subdirs_and_keeps_base``：
  文件历史以盘符根为清理边界，/undo 会连 workspace_base() 本身一起删掉。

场景使用真实 ``workspace_root()`` / ``workspace_base()``（``PROJECT_ROOT``
指向临时工作区 + ``AGENT_WORKSPACE=*``），仅把「当前目录」解析固定到临时
目录根，使 ``workspace_root()`` 为包含工作区与外部文件的盘符根。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config, file_history  # noqa: E402
from cli import commands  # noqa: E402
from cli.commands import CommandContext  # noqa: E402
from tools import file_tools, patch_tool, registry  # noqa: E402


class _FakeSession:
    """只提供 /undo 需要的会话标识属性。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.id = session_id


class _A1FullDiskCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-full-disk-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        # base 的父目录放哨兵文件：改动前的 /undo 向上清理时会停在哨兵所在
        # 目录，不会把临时目录的上层一起删掉而干扰其他测试。
        self.sentinel = self.root / "sentinel.txt"
        self.sentinel.write_text("keep", encoding="utf-8")

        env = {
            "AGENT_WORKSPACE": "*",
            "PERSONAL_AGENT_WORKSPACE": "",
            "DATA_DIR": str(self.data_dir),
            "PERMISSION_MODE": "auto",
            "NO_COLOR": "1",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
        }
        env_patch = mock.patch.dict(os.environ, env, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

        project_patch = mock.patch.object(
            config, "PROJECT_ROOT", self.workspace
        )
        project_patch.start()
        self.addCleanup(project_patch.stop)
        # 全盘模式下 workspace_root() 取「当前目录」所在盘符根；固定到临时
        # 目录根，保证外部文件与工作区位于同一个盘符根之下。
        cwd_patch = mock.patch.object(
            config, "_configured_or_cwd_root", return_value=self.root
        )
        cwd_patch.start()
        self.addCleanup(cwd_patch.stop)

        token = config.set_permission_override(config.PERMISSION_MODE_AUTO)
        self.addCleanup(config.reset_permission_override, token)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)
        file_tools.clear_session_writes()
        self.addCleanup(file_tools.clear_session_writes)
        patch_tool._clear_approval_bindings()
        self.addCleanup(patch_tool._clear_approval_bindings)

    def in_turn(self, session_id: str, turn_id: str):
        return registry.action_context(session_id=session_id, turn_id=turn_id)

    def dispatch(self, text: str, session_id: str) -> str:
        ctx = CommandContext(session=_FakeSession(session_id))
        return commands.dispatch_command(text, ctx)

    def _assert_full_disk_split(self) -> tuple[Path, Path]:
        root = config.workspace_root()
        base = config.workspace_base()
        self.assertEqual(base.resolve(), self.workspace.resolve())
        self.assertNotEqual(
            os.path.normcase(str(root.resolve())),
            os.path.normcase(str(base.resolve())),
        )
        return root, base


class ApplyPatchFullDiskTests(_A1FullDiskCase):
    def test_full_disk_apply_patch_modifies_absolute_file_outside_base(self) -> None:
        """先红：全盘模式下 apply_patch 改 base 外绝对路径文件必须成功。"""
        self._assert_full_disk_split()
        outside = self.root / "outside" / "target.py"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("value = 1\n", encoding="utf-8")
        absolute = outside.resolve().as_posix()
        patch = (
            f"--- {absolute}\n+++ {absolute}\n"
            "@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n"
        )
        result = patch_tool.apply_patch({"patch": patch})
        self.assertTrue(result["ok"], result)
        self.assertEqual(outside.read_text(encoding="utf-8"), "value = 2\n")
        self.assertEqual(
            Path(result["data"]["files"][0]["path"]).resolve(), outside.resolve()
        )

    def test_full_disk_apply_patch_modifies_file_inside_base(self) -> None:
        """回归保护：全盘模式下 apply_patch 改 base 内文件照常成功。"""
        self._assert_full_disk_split()
        target = self.workspace / "inner.py"
        target.write_text("a = 1\n", encoding="utf-8")
        patch = (
            "--- a/inner.py\n+++ b/inner.py\n"
            "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n"
        )
        result = patch_tool.apply_patch({"patch": patch})
        self.assertTrue(result["ok"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "a = 2\n")
        self.assertEqual(result["data"]["files"][0]["path"], "inner.py")


class UndoFullDiskTests(_A1FullDiskCase):
    def test_full_disk_undo_deletes_created_file_prunes_base_subdirs_and_keeps_base(
        self,
    ) -> None:
        """先红：/undo 删新建文件、清理 base 内空父目录，但保留 workspace_base()。"""
        self._assert_full_disk_split()
        with self.in_turn("sess-a1", "turn-a1-create"):
            result = file_tools.write_file(
                {"path": "nested/deep/created.txt", "content": "fresh"}
            )
        self.assertTrue(result["ok"], result)
        created = self.workspace / "nested" / "deep" / "created.txt"
        self.assertTrue(created.is_file())

        manifest = file_history.load_manifest("turn-a1-create")
        self.assertIsNotNone(manifest)
        assert manifest is not None
        self.assertEqual(
            Path(str(manifest["workspace_root"])).resolve(), self.workspace.resolve()
        )
        entry = manifest["entries"][0]
        self.assertEqual(entry["relative_path"], "nested/deep/created.txt")

        listing = self.dispatch("/undo", session_id="sess-a1")
        self.assertIn("nested/deep/created.txt", listing)
        output = self.dispatch("/undo confirm", session_id="sess-a1")
        self.assertIn("已撤销", output)

        self.assertFalse(created.exists())
        self.assertFalse((self.workspace / "nested").exists())
        self.assertTrue(
            self.workspace.is_dir(), "workspace_base() 本身不得被 /undo 清理"
        )
        self.assertTrue(self.sentinel.is_file())

    def test_full_disk_old_manifest_rooted_at_drive_root_undo_keeps_workspace_base(
        self,
    ) -> None:
        """回归保护：旧格式清单（根为盘符根）照常撤销，不删 workspace_base()。"""
        keep = self.workspace / "keep.txt"
        keep.write_text("keep", encoding="utf-8")
        target = self.workspace / "old" / "created.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = b"old-format"
        target.write_bytes(payload)
        drive_root = Path(target.resolve().anchor)
        manifest = {
            "version": 1,
            "turn_id": "old-turn",
            "session_id": "sess-old",
            "workspace_root": str(drive_root),
            "created_at": time.time(),
            "updated_at": time.time(),
            "entries": [
                {
                    "path": str(target.resolve()),
                    "relative_path": target.resolve()
                    .relative_to(drive_root)
                    .as_posix(),
                    "action": "created",
                    "backup": None,
                    "size_before": 0,
                    "size_after": len(payload),
                    "before_sha256": None,
                    "after_sha256": hashlib.sha256(payload).hexdigest(),
                    "oversize": False,
                    "unbacked": False,
                    "order": 0,
                    "recorded_at": time.time(),
                }
            ],
        }
        turn_dir = self.data_dir / "file-history" / "old-turn"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        listing = self.dispatch("/undo", session_id="sess-old")
        self.assertIn("created.txt", listing)
        output = self.dispatch("/undo confirm", session_id="sess-old")
        self.assertIn("已撤销", output)

        self.assertFalse(target.exists())
        self.assertFalse((self.workspace / "old").exists())
        self.assertTrue(self.workspace.is_dir(), "workspace_base() 不得被清理")
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.sentinel.is_file())

    def test_full_disk_outside_file_recorded_absolute_and_undo_keeps_parents(
        self,
    ) -> None:
        """base 外文件按绝对路径记录/显示；撤销时不清理 base 外的父目录。"""
        self._assert_full_disk_split()
        outside = self.root / "outside" / "created.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        with self.in_turn("sess-a1-out", "turn-a1-out"):
            result = file_tools.write_file(
                {"path": str(outside), "content": "outside"}
            )
        self.assertTrue(result["ok"], result)
        self.assertTrue(outside.is_file())

        manifest = file_history.load_manifest("turn-a1-out")
        self.assertIsNotNone(manifest)
        assert manifest is not None
        entry = manifest["entries"][0]
        self.assertEqual(
            Path(str(entry["relative_path"])).resolve(), outside.resolve()
        )
        self.assertTrue(Path(str(entry["relative_path"])).is_absolute())

        listing = self.dispatch("/undo", session_id="sess-a1-out")
        self.assertIn(str(outside.resolve()), listing)
        output = self.dispatch("/undo confirm", session_id="sess-a1-out")
        self.assertIn("已撤销", output)

        self.assertFalse(outside.exists())
        self.assertTrue(
            outside.parent.is_dir(), "base 外目标撤销后不得清理其父目录"
        )
        self.assertTrue(self.workspace.is_dir())
        self.assertTrue(self.sentinel.is_file())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
