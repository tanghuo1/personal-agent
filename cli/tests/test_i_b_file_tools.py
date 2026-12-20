"""I-B 文件工具验收：``write_file`` / ``edit_file`` / ``list_dir``。

依据 ``MASTER-PLAN-2026-12-01.md`` P0 #4 与 ``tools/file_tools.py`` 的契约：
- 三个工具都返回 ``{"ok", "data", "message"}``，永不抛未捕获异常；
- 路径一律限制在项目根内：``..`` 穿越与根外绝对路径都拒绝；
- ``edit_file`` 要求 ``old`` 唯一命中，0 次与多次都报错（不猜测）；
- ``list_dir`` 输出目录树，排除 ``.git`` / ``.venv`` / ``__pycache__``。

隔离方式：把 ``agent.config.PROJECT_ROOT`` patch 到临时目录，真正在磁盘上写/读，
不触碰仓库文件；``DATA_DIR`` 同样指向临时目录。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class FileToolCase(unittest.TestCase):
    """把项目根与数据目录都切换到临时目录的公共装置。"""

    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.file_tools = require_module(self, "tools.file_tools")
        self.file_reader = require_module(self, "tools.file_reader")

        self.root = Path(tempfile.mkdtemp(prefix="agent-i-b-files-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.root), True)

        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "NO_COLOR": "1",
                # 本文件验收的是文件工具本身的契约（路径边界/替换语义/目录树），
                # 与写操作权限闸门无关；固定为 auto，避免默认 ask 模式要求 confirm。
                "PERMISSION_MODE": "auto",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        # 工具的安全根来自 config.PROJECT_ROOT；patch 后所有读写都落在临时目录。
        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def assert_tool_result(self, result: object, expected_ok: bool) -> dict:
        """校验工具统一返回结构，返回可继续断言的字典。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)  # 供静态检查收窄类型
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)
        json.dumps(result, ensure_ascii=False)  # 结果必须可 JSON 序列化
        return result

    def write_text(self, relative: str, content: str) -> Path:
        """在临时项目根下写一个真实文件，返回路径。

        用 ``newline=""`` 保持内容原样（与 ``write_file`` 一致），
        避免 Windows 把 ``\\n`` 自动转成 ``\\r\\n`` 导致字节数断言漂移。
        """
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        return path


class WriteFileTests(FileToolCase):
    """新建、覆盖与覆盖保护。"""

    def test_creates_file_and_reports_size(self) -> None:
        """P0 #4：新文件写入成功，返回字节数与创建标记。"""
        content = "你好，文件工具\n第二行\n"

        result = self.assert_tool_result(
            self.file_tools.write_file({"path": "docs/note.txt", "content": content}),
            True,
        )

        target = self.root / "docs" / "note.txt"
        self.assertTrue(target.is_file(), "write_file 未真正创建文件")
        self.assertEqual(target.read_text(encoding="utf-8"), content, "写入内容与原文不一致")
        self.assertEqual(result["data"]["bytes"], len(content.encode("utf-8")))
        self.assertIs(result["data"]["created"], True)
        self.assertIs(result["data"]["overwritten"], False)
        self.assertIs(result["data"]["parent_created"], True)
        # P0-1：path 回绝对路径（不写死机器路径），relativePath 保留相对形式。
        reported = Path(result["data"]["path"])
        self.assertTrue(reported.is_absolute(), f"write_file 应返回绝对路径：{reported}")
        self.assertTrue(
            reported.as_posix().endswith("docs/note.txt"),
            f"绝对路径应以 docs/note.txt 结尾：{reported}",
        )
        self.assertTrue(reported.is_file(), "返回的绝对路径应指向真实创建的文件")
        self.assertEqual(result["data"]["relativePath"], "docs/note.txt")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: mklink 目录 junction")
    def test_parent_junction_created_after_verify_is_rejected_by_lstat(self) -> None:
        """_verify_write_parent 通过后父目录被换成 junction，open 前 lstat 必须拒绝。"""
        outside = Path(tempfile.mkdtemp(prefix="agent-i-b-outside-verify-")).resolve()
        self.addCleanup(shutil.rmtree, str(outside), True)
        parent = self.root / "race-verify"

        def cleanup_parent() -> None:
            if not parent.exists():
                return
            try:
                os.rmdir(parent)
            except OSError:
                shutil.rmtree(parent, ignore_errors=True)

        self.addCleanup(cleanup_parent)
        original = self.file_tools._verify_write_parent
        created = {"value": False}

        def verify_then_link(target: Path) -> str | None:
            error = original(target)
            if error is None and target.parent == parent:
                if parent.exists():
                    os.rmdir(parent)
                completed = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(parent), str(outside)],
                    capture_output=True,
                    check=False,
                )
                created["value"] = completed.returncode == 0
            return error

        with patch.object(
            self.file_tools, "_verify_write_parent", side_effect=verify_then_link
        ):
            result = self.file_tools.write_file(
                {"path": "race-verify/out.txt", "content": "must not escape"}
            )
        if not created["value"]:
            self.skipTest("当前环境无法创建 junction")
        refused = self.assert_tool_result(result, False)
        self.assertIn("写入前被替换", refused["message"])
        self.assertFalse((outside / "out.txt").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: mklink 目录 junction")
    def test_parent_junction_created_after_resolve_is_rejected(self) -> None:
        """_resolve_in_root 之后父目录被换成 junction 时，写盘前复核必须拒绝。"""
        outside = Path(tempfile.mkdtemp(prefix="agent-i-b-outside-")).resolve()
        # addCleanup 是后进先出：junction 必须先于它指向的目录被删，
        # 否则 rmtree(outside) 会穿过 junction 触发 WinError 145（目录非空）。
        # 所以先注册 outside 的清理、再注册 parent 的，执行时 parent 先删。
        self.addCleanup(shutil.rmtree, str(outside), True)
        parent = self.root / "race"
        self.addCleanup(
            lambda: parent.exists() and os.rmdir(parent)  # rmdir 不跟随 junction
        )
        original = self.file_tools._resolve_in_root
        created = {"value": False}

        def resolve_then_link(raw: str):
            target, error = original(raw)
            if error is None and target.parent == parent:
                completed = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(parent), str(outside)],
                    capture_output=True,
                    check=False,
                )
                created["value"] = completed.returncode == 0
            return target, error

        with patch.object(self.file_tools, "_resolve_in_root", side_effect=resolve_then_link):
            result = self.file_tools.write_file(
                {"path": "race/out.txt", "content": "must not escape"}
            )
        if not created["value"]:
            self.skipTest("当前环境无法创建 junction")
        refused = self.assert_tool_result(result, False)
        self.assertIn("联接点", refused["message"])
        self.assertFalse((outside / "out.txt").exists())

    def test_existing_file_requires_overwrite_flag(self) -> None:
        """P0 #4：目标已存在且未指定 overwrite 时拒绝写入，原内容保持不变。"""
        self.write_text("keep.txt", "原始内容")

        refused = self.assert_tool_result(
            self.file_tools.write_file({"path": "keep.txt", "content": "覆盖内容"}),
            False,
        )

        self.assertIn("已存在", refused["message"], f"拒绝原因不可读：{refused['message']!r}")
        self.assertEqual(
            (self.root / "keep.txt").read_text(encoding="utf-8"),
            "原始内容",
            "未授权时仍然改写了文件",
        )

        overwritten = self.assert_tool_result(
            self.file_tools.write_file(
                {"path": "keep.txt", "content": "覆盖内容", "overwrite": True}
            ),
            True,
        )
        self.assertIs(overwritten["data"]["overwritten"], True)
        self.assertIs(overwritten["data"]["created"], False)
        self.assertEqual((self.root / "keep.txt").read_text(encoding="utf-8"), "覆盖内容")

    def test_written_file_can_be_read_back(self) -> None:
        """P0 #4：写与读共用同一安全根，写完可被 ``read_text_file`` 读回。"""
        self.assert_tool_result(
            self.file_tools.write_file({"path": "echo.txt", "content": "回读内容"}), True
        )

        read = self.assert_tool_result(
            self.file_reader.read_text_file({"path": "echo.txt"}), True
        )

        self.assertEqual(read["data"]["content"], "回读内容")

    def test_invalid_params_are_reported(self) -> None:
        """P0 #4：参数类型错误返回可读失败，不抛异常。"""
        cases = [
            ("非 dict", "params 必须是 dict 类型"),
            ({"path": "", "content": "x"}, "path 必须是非空字符串"),
            ({"path": "a.txt", "content": 123}, "content 必须是字符串"),
            ({"path": "a.txt", "content": "x", "overwrite": "yes"}, "overwrite 必须是布尔值"),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                result = self.assert_tool_result(self.file_tools.write_file(params), False)
                self.assertIn(expected, result["message"])

    def test_path_traversal_and_outside_root_rejected(self) -> None:
        """P0 #4：``..`` 穿越与根外绝对路径一律拒绝，不产生文件。"""
        outside = self.root.parent / "i-b-outside.txt"

        traversal = self.assert_tool_result(
            self.file_tools.write_file({"path": "../i-b-outside.txt", "content": "x"}),
            False,
        )
        absolute = self.assert_tool_result(
            self.file_tools.write_file({"path": str(outside), "content": "x"}), False
        )

        self.assertIn("穿越", traversal["message"])
        self.assertIn("超出项目根目录", absolute["message"])
        self.assertFalse(outside.exists(), "越界写入真的落盘了")


class ColonPathTests(FileToolCase):
    """A5：路径里的冒号（NTFS 数据流）在所有平台上拒绝，仅放行开头盘符。"""

    def test_colon_paths_rejected_uniformly(self) -> None:
        for raw_path in ("AGENTS.md::$DATA", "sub/a:b", "C:/x/a:b"):
            with self.subTest(raw_path=raw_path):
                target, err = self.file_tools._resolve_in_root(raw_path)
                self.assertIsNone(target)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("冒号", err)

        for raw_path in ("AGENTS.md::$DATA", "sub/a:b"):
            with self.subTest(tool_path=raw_path):
                result = self.assert_tool_result(
                    self.file_tools.write_file({"path": raw_path, "content": "x"}),
                    False,
                )
                self.assertIn("冒号", result["message"])
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertFalse((self.root / "AGENTS.md::$DATA").exists())
        self.assertFalse((self.root / "sub" / "a:b").exists())

    def test_drive_letter_prefix_is_not_rejected_for_colon(self) -> None:
        for raw_path in ("C:/x/a.txt", "C:\\x\\a.txt"):
            with self.subTest(raw_path=raw_path):
                _target, err = self.file_tools._resolve_in_root(raw_path)
                self.assertFalse(err is not None and "冒号" in err, err)


class EditFileTests(FileToolCase):
    """精确字符串替换：唯一命中才写入。"""

    def test_unique_match_replaces_once(self) -> None:
        """P0 #4：唯一命中时替换一次并重新落盘。"""
        self.write_text("edit.txt", "alpha beta alpha\n")

        result = self.assert_tool_result(
            self.file_tools.edit_file({"path": "edit.txt", "old": "beta", "new": "gamma"}),
            True,
        )

        self.assertEqual(result["data"]["replacements"], 1)
        self.assertEqual(
            (self.root / "edit.txt").read_text(encoding="utf-8"), "alpha gamma alpha\n"
        )

    def test_zero_matches_is_an_error(self) -> None:
        """P0 #4：``old`` 未命中时报错，不改写文件。"""
        self.write_text("edit.txt", "alpha beta\n")

        result = self.assert_tool_result(
            self.file_tools.edit_file({"path": "edit.txt", "old": "not-there", "new": "x"}),
            False,
        )

        self.assertIn("未找到待替换内容", result["message"])
        self.assertEqual((self.root / "edit.txt").read_text(encoding="utf-8"), "alpha beta\n")

    def test_multiple_matches_is_an_error(self) -> None:
        """P0 #4：多次命中也报错（不猜测替换哪一处），并提示补充上下文。"""
        self.write_text("edit.txt", "alpha\nalpha\n")

        result = self.assert_tool_result(
            self.file_tools.edit_file({"path": "edit.txt", "old": "alpha", "new": "beta"}),
            False,
        )

        self.assertIn("2 次", result["message"], f"未报告命中次数：{result['message']!r}")
        self.assertIn("唯一", result["message"])
        self.assertEqual(
            (self.root / "edit.txt").read_text(encoding="utf-8"),
            "alpha\nalpha\n",
            "多次命中时仍然改写了文件",
        )

    def test_missing_or_directory_target_is_readable(self) -> None:
        """P0 #4：文件不存在 / 目标是目录时返回可读失败。"""
        (self.root / "dir").mkdir()

        missing = self.assert_tool_result(
            self.file_tools.edit_file({"path": "missing.txt", "old": "a", "new": "b"}), False
        )
        directory = self.assert_tool_result(
            self.file_tools.edit_file({"path": "dir", "old": "a", "new": "b"}), False
        )

        self.assertIn("文件不存在", missing["message"])
        self.assertIn("路径不是文件", directory["message"])

    def test_empty_old_is_rejected(self) -> None:
        """P0 #4：``old`` 为空串无法定位替换位置，直接拒绝。"""
        self.write_text("edit.txt", "alpha\n")

        result = self.assert_tool_result(
            self.file_tools.edit_file({"path": "edit.txt", "old": "", "new": "x"}), False
        )

        self.assertIn("old 不能为空字符串", result["message"])

    def test_path_traversal_rejected(self) -> None:
        """P0 #4：编辑同样受项目根限制。"""
        result = self.assert_tool_result(
            self.file_tools.edit_file(
                {"path": "../i-b-outside.txt", "old": "a", "new": "b"}
            ),
            False,
        )
        self.assertIn("穿越", result["message"])


class ListDirTests(FileToolCase):
    """目录树、排除目录与深度限制。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_text("alpha.txt", "第一行\n第二行\n第三行\n")
        self.write_text("sub/beta.txt", "b\n")
        (self.root / "data.bin").write_bytes(b"\x00\x01\x02binary")
        for excluded in (".git", ".venv", "__pycache__"):
            (self.root / excluded).mkdir()
            (self.root / excluded / "inside.txt").write_text("x", encoding="utf-8")

    def names(self, result: dict) -> set[str]:
        return {entry["name"] for entry in result["data"]["entries"]}

    def test_lists_tree_and_excludes_noise_dirs(self) -> None:
        """P0 #4：列出文件与目录，排除 .git/.venv/__pycache__。"""
        result = self.assert_tool_result(self.file_tools.list_dir({"path": "."}), True)

        self.assertEqual(self.names(result), {"alpha.txt", "sub", "data.bin"})
        self.assertEqual(result["data"]["count"], len(result["data"]["entries"]))
        self.assertIs(result["data"]["truncated"], False)
        by_name = {entry["name"]: entry for entry in result["data"]["entries"]}
        self.assertEqual(by_name["sub"]["type"], "dir")
        self.assertEqual(by_name["sub"]["size"], "-")
        self.assertEqual(by_name["sub"]["lines"], "-")
        self.assertEqual(by_name["alpha.txt"]["type"], "file")
        self.assertEqual(by_name["alpha.txt"]["lines"], 3, "文本行数统计不正确")
        self.assertEqual(by_name["alpha.txt"]["size"], len("第一行\n第二行\n第三行\n".encode()))
        self.assertEqual(by_name["data.bin"]["lines"], "-", "二进制文件行数应为 -")

    def test_depth_two_expands_subdirectories(self) -> None:
        """P0 #4：depth=2 递归展开一层子目录。"""
        result = self.assert_tool_result(
            self.file_tools.list_dir({"path": ".", "depth": 2}), True
        )

        self.assertIn("beta.txt", self.names(result))
        by_name = {entry["name"]: entry for entry in result["data"]["entries"]}
        self.assertEqual(by_name["sub"]["depth"], 1)
        self.assertEqual(by_name["beta.txt"]["depth"], 2)

    def test_lists_subdirectory_directly(self) -> None:
        """P0 #4：可以只列出指定子目录。"""
        result = self.assert_tool_result(self.file_tools.list_dir({"path": "sub"}), True)

        self.assertEqual(self.names(result), {"beta.txt"})
        self.assertEqual(result["data"]["path"], "sub")

    def test_depth_out_of_range_rejected(self) -> None:
        """P0 #4：depth 只接受 1–3 的整数。"""
        for depth, expected in ((0, "depth 至少为 1"), (4, "depth 最多为 3"), (True, "depth 必须是整数")):
            with self.subTest(depth=depth):
                result = self.assert_tool_result(
                    self.file_tools.list_dir({"path": ".", "depth": depth}), False
                )
                self.assertIn(expected, result["message"])

    def test_missing_directory_and_file_target_rejected(self) -> None:
        """P0 #4：不存在的目录、以及指向文件的路径都返回可读失败。"""
        missing = self.assert_tool_result(
            self.file_tools.list_dir({"path": "no-such-dir"}), False
        )
        not_dir = self.assert_tool_result(
            self.file_tools.list_dir({"path": "alpha.txt"}), False
        )

        self.assertIn("目录不存在", missing["message"])
        self.assertIn("路径不是目录", not_dir["message"])

    def test_traversal_and_absolute_outside_rejected(self) -> None:
        """P0 #4：``..`` 与根外绝对路径都拒绝，避免读到根外内容。"""
        traversal = self.assert_tool_result(self.file_tools.list_dir({"path": ".."}), False)
        absolute = self.assert_tool_result(
            self.file_tools.list_dir({"path": str(self.root.parent)}), False
        )

        self.assertIn("穿越", traversal["message"])
        self.assertIn("超出项目根目录", absolute["message"])


class UnrestrictedWorkspaceTests(FileToolCase):
    """全盘模式（AGENT_WORKSPACE=*）：允许工作区外路径，但链接防护仍生效。"""

    def setUp(self) -> None:
        super().setUp()
        self.outside = Path(tempfile.mkdtemp(prefix="agent-i-b-outside-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.outside), True)
        env = patch.dict(os.environ, {"AGENT_WORKSPACE": "*"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def test_reads_file_outside_workspace(self) -> None:
        """全盘模式：工作区外的绝对路径可读。"""
        target = self.outside / "outside.txt"
        target.write_text("outside-content", encoding="utf-8")

        result = self.assert_tool_result(
            self.file_reader.read_text_file({"path": str(target)}), True
        )
        self.assertEqual(result["data"]["content"], "outside-content")
        self.assertEqual(result["data"]["path"], str(target))

    def test_writes_file_outside_workspace(self) -> None:
        """全盘模式：工作区外的绝对路径可写。"""
        target = self.outside / "created.txt"

        result = self.assert_tool_result(
            self.file_tools.write_file({"path": str(target), "content": "x"}), True
        )
        self.assertIs(result["data"]["created"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x")

    def test_traversal_still_rejected(self) -> None:
        """全盘模式也不放行 ``..`` 穿越。"""
        result = self.assert_tool_result(
            self.file_tools.write_file({"path": "../escape.txt", "content": "x"}), False
        )
        self.assertIn("穿越", result["message"])

    @unittest.skipUnless(os.name == "nt", "junction 仅 Windows")
    def test_junction_through_read_and_write_rejected(self) -> None:
        """全盘模式仍拒绝穿过 junction：resolve 不能把链接折叠成外部真实路径。"""
        link = self.root / "junc"
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(self.outside)],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            self.skipTest("无法创建 junction（权限不足）")
        self.addCleanup(lambda: link.exists() and os.rmdir(link))

        write = self.assert_tool_result(
            self.file_tools.write_file(
                {"path": str(link / "evil.txt"), "content": "x"}
            ),
            False,
        )
        self.assertIn("符号链接", write["message"])
        self.assertFalse((self.outside / "evil.txt").exists(), "junction 写入逃逸到外部")

        read = self.file_reader.read_text_file({"path": str(link / "outside.txt")})
        self.assertFalse(read["ok"])
        self.assertIn("符号链接", read["message"])

    def test_default_mode_still_rejects_outside(self) -> None:
        """去掉全盘模式后，同样的路径重新被拒绝（开关是唯一放行条件）。"""
        target = self.outside / "reachable.txt"
        target.write_text("data", encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_WORKSPACE": ""}, clear=False):
            result = self.file_reader.read_text_file({"path": str(target)})
        self.assertFalse(result["ok"])
        self.assertIn("超出项目根目录", result["message"])


class ToolSchemaScopeTests(unittest.TestCase):
    """工具说明必须与真实边界一致：模型会照说明自我设限。"""

    def _schemas(self) -> dict[str, dict]:
        from tools import registry

        return {item["function"]["name"]: item["function"] for item in registry.get_tool_schemas()}

    def test_unrestricted_descriptions_drop_project_root_wording(self) -> None:
        env = patch.dict(os.environ, {"AGENT_WORKSPACE": "*"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

        schemas = self._schemas()
        for name in ("read_text_file", "write_file", "list_dir"):
            description = schemas[name]["description"]
            self.assertIn("全盘模式", description, f"{name} 未标注全盘模式")
            self.assertNotIn("项目工作目录内", description, f"{name} 仍写着项目工作目录")
            path_hint = schemas[name]["parameters"]["properties"]["path"]["description"]
            self.assertNotIn("项目根目录内", path_hint, f"{name}.path 仍写着项目根")
            self.assertIn("本机路径", path_hint)

    def test_restricted_descriptions_keep_workspace_wording(self) -> None:
        env = patch.dict(os.environ, {"AGENT_WORKSPACE": ""}, clear=False)
        env.start()
        self.addCleanup(env.stop)

        schemas = self._schemas()
        description = schemas["read_text_file"]["description"]
        self.assertIn("工作目录内", description)
        # 受限模式不得出现全盘模式措辞（与全盘模式的用例互为反向断言）。
        self.assertNotIn("全盘模式", description)
        self.assertNotIn("本机任意位置", description)
        path_hint = schemas["read_text_file"]["parameters"]["properties"]["path"]["description"]
        self.assertIn("当前工作目录", path_hint)
        self.assertNotIn("本机路径", path_hint)


if __name__ == "__main__":
    unittest.main()
