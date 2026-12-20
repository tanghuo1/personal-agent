"""B12 单元验收：受限 unified diff 的 propose/apply 边界与原子性。

覆盖：

- ``propose_patch`` 只读：解析文件/增删行数/前后 sha256/规范化预览，
  调用前后工作区文件哈希完全不变；
- 边界：补丁字节数、文件数、hunk 数、单 hunk 行数上限；
- 安全：``..`` 穿越、根外绝对路径、符号链接/Windows 目录联接点、
  目标二进制/非 UTF-8、补丁 NUL/非字符串全部拒绝；根内绝对路径可解析；
- 权限：ask 未审批（含模型自带 confirm）拒绝、readonly 拒绝、
  真实 ``approved_tool_call`` 放行；模型 confirm 不构成授权；
- 原子性：多文件/多 hunk 中任一上下文校验失败时所有文件保持原样；
  写入中途失败会回滚已替换文件并清理临时文件；
- 注册表契约：propose 为只读、apply 为 mutating+confirm_required，
  schema/描述/权限闸门正确。
"""

from __future__ import annotations

import difflib
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# 先按生产入口顺序初始化 graph，避免 tools.registry 的导入反噬缓存。
import agent.graph  # noqa: F401,E402
from agent import config, graph  # noqa: E402
from tools import patch_tool, registry  # noqa: E402

TOOL_NAMES = ("propose_patch", "apply_patch")


def sha256_bytes(data: bytes) -> str:
    """返回字节内容的十六进制 sha256。"""
    return hashlib.sha256(data).hexdigest()


def tree_hashes(root: Path) -> dict[str, str]:
    """递归记录工作区内所有普通文件的相对路径 → sha256。"""
    return {
        path.relative_to(root).as_posix(): sha256_bytes(path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def make_patch(path: str, before: str, after: str) -> str:
    """用 difflib 生成标准 unified diff（``a/``、``b/`` 前缀）。"""
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="\n",
    )
    text = "".join(diff)
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def make_dir_link(link: Path, target: Path) -> bool:
    """在 Windows 上优先创建目录联接点，失败再尝试符号链接。"""
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        if completed.returncode == 0:
            return True
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


class PatchToolCase(unittest.TestCase):
    """共享临时工作区、动态注册与权限还原。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b12-patch-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        patch_tool._clear_approval_bindings()
        self.addCleanup(patch_tool._clear_approval_bindings)
        self.approval_token: str | None = None

        workspace = mock.patch.object(
            config, "workspace_root", return_value=self.root
        )
        workspace.start()
        self.addCleanup(workspace.stop)

        for spec in patch_tool.build_tool_specs():
            previous = registry.TOOL_REGISTRY.get(spec.name)
            registry.register_tool(spec, overwrite=True)
            if previous is None:
                self.addCleanup(registry.unregister_tool, spec.name)
            else:
                # 集成后注册表已有静态条目：测试结束恢复原 spec，避免污染后续用例。
                self.addCleanup(registry.register_tool, previous, overwrite=True)

    def write(self, relative: str, text: str) -> Path:
        """写入 UTF-8 文本并返回路径（保留内容原样）。"""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return path

    def write_bytes(self, relative: str, data: bytes) -> Path:
        """写入原始字节并返回路径。"""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def mode(self, mode: str):
        """设置权限模式覆盖，测试结束自动还原。"""
        token = config.set_permission_override(mode)
        self.addCleanup(config.reset_permission_override, token)
        return token

    def preview(self, patch: str) -> dict:
        """生成审批预览并登记一次性绑定；记录令牌并断言成功返回。"""
        preview = patch_tool.approval_preview({"patch": patch})
        self.assertIsNotNone(preview)
        assert preview is not None
        self.approval_token = preview["approvalToken"]
        self.assertIsInstance(self.approval_token, str)
        return preview

    def approve(self):
        """用最近一次预览的令牌建立真实审批作用域（没有令牌时为空）。"""
        return registry.approved_tool_call("apply_patch", self.approval_token)

    def assert_result_shape(self, result: object, expected_ok: bool) -> dict:
        """校验固定返回结构并返回结果。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(result["ok"], expected_ok)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        return result


class ProposePatchTests(PatchToolCase):
    """propose_patch：只读解析、预览与边界拒绝。"""

    def test_reports_patch_and_never_writes(self) -> None:
        before_text = "def add(a, b):\n    return a - b\n"
        after_text = "def add(a, b):\n    return a + b\n"
        self.write("calc.py", before_text)
        self.write("sentinel/.hash", "do-not-touch\n")
        patch = make_patch("calc.py", before_text, after_text)

        before_hashes = tree_hashes(self.root)
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": patch}), True
        )
        self.assertEqual(tree_hashes(self.root), before_hashes, "propose 不得写文件")

        data = result["data"]
        self.assertIs(data["applied"], False)
        self.assertEqual(data["writes"], 0)
        self.assertEqual(data["file_count"], 1)
        self.assertEqual(data["additions"], 1)
        self.assertEqual(data["deletions"], 1)
        self.assertEqual(data["hunks"], 1)
        self.assertEqual(data["files"][0]["path"], "calc.py")
        self.assertEqual(
            data["files"][0]["before_sha256"], sha256_bytes(before_text.encode())
        )
        self.assertEqual(
            data["files"][0]["after_sha256"], sha256_bytes(after_text.encode())
        )
        self.assertIn("+    return a + b", data["preview"])
        self.assertIn("--- a/calc.py", data["preview"])
        self.assertEqual((self.root / "calc.py").read_text(encoding="utf-8"), before_text)

    def test_absolute_path_inside_workspace_is_normalised(self) -> None:
        before_text = "value = 1\n"
        after_text = "value = 2\n"
        target = self.write("calc.py", before_text)
        patch = make_patch(str(target), before_text, after_text)

        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": patch}), True
        )
        self.assertEqual(result["data"]["files"][0]["path"], "calc.py")

    def test_size_file_hunk_and_line_limits(self) -> None:
        self.write("calc.py", "def add(a, b):\n    return a - b\n")

        too_big = self.assert_result_shape(
            patch_tool.propose_patch({"patch": "x" * (patch_tool.MAX_PATCH_BYTES + 1)}),
            False,
        )
        self.assertEqual(too_big["data"]["error_code"], "too_large")
        self.assertEqual(too_big["data"]["writes"], 0)

        many_files = []
        for index in range(patch_tool.MAX_FILES + 1):
            name = f"f{index}.py"
            self.write(name, "x = 1\n")
            many_files.append(make_patch(name, "x = 1\n", "x = 2\n"))
        file_limit = self.assert_result_shape(
            patch_tool.propose_patch({"patch": "".join(many_files)}), False
        )
        self.assertEqual(file_limit["data"]["error_code"], "too_large")

        one_line = "def add(a, b):\n"
        hunk = "@@ -1,1 +1,1 @@\n def add(a, b):\n"
        many_hunks = (
            "--- a/calc.py\n+++ b/calc.py\n"
            + hunk * (patch_tool.MAX_HUNKS + 1)
        )
        hunk_limit = self.assert_result_shape(
            patch_tool.propose_patch({"patch": many_hunks}), False
        )
        self.assertEqual(hunk_limit["data"]["error_code"], "too_large")

        huge_hunk = (
            "--- a/calc.py\n+++ b/calc.py\n"
            f"@@ -1,{patch_tool.MAX_HUNK_LINES + 1} "
            f"+1,{patch_tool.MAX_HUNK_LINES + 1} @@\n"
            + (" " + one_line) * (patch_tool.MAX_HUNK_LINES + 1)
        )
        line_limit = self.assert_result_shape(
            patch_tool.propose_patch({"patch": huge_hunk}), False
        )
        self.assertEqual(line_limit["data"]["error_code"], "too_large")

    def test_rejects_traversal_and_absolute_outside(self) -> None:
        outside_dir = Path(self.temp.name) / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "evil.py"
        outside_file.write_text("original\n", encoding="utf-8")
        outside_hash = sha256_bytes(outside_file.read_bytes())

        traversal = make_patch("../outside/evil.py", "original\n", "hacked\n")
        traversed = self.assert_result_shape(
            patch_tool.propose_patch({"patch": traversal}), False
        )
        self.assertIn("穿越", traversed["message"])

        absolute = make_patch(str(outside_file), "original\n", "hacked\n")
        escaped = self.assert_result_shape(
            patch_tool.propose_patch({"patch": absolute}), False
        )
        self.assertIn("超出工作区", escaped["message"])
        self.assertEqual(sha256_bytes(outside_file.read_bytes()), outside_hash)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: 符号链接/目录联接点")
    def test_rejects_symlink_or_junction(self) -> None:
        outside_dir = Path(self.temp.name) / "outside-dir"
        outside_dir.mkdir()
        target = outside_dir / "evil.py"
        target.write_text("original\n", encoding="utf-8")
        link = self.root / "linked"
        if not make_dir_link(link, outside_dir):
            self.skipTest("当前环境无法创建符号链接/目录联接点")

        patch = make_patch("linked/evil.py", "original\n", "hacked\n")
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": patch}), False
        )
        self.assertIn("符号链接或目录联接点", result["message"])
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")

    def test_rejects_colon_data_stream_paths_all_platforms(self) -> None:
        for raw_path in ("AGENTS.md::$DATA", "sub/a:b", "C:/x/a:b"):
            with self.subTest(raw_path=raw_path):
                patch = make_patch(raw_path, "original\n", "hacked\n")
                result = self.assert_result_shape(
                    patch_tool.propose_patch({"patch": patch}), False
                )
                self.assertIn("冒号", result["message"])

        # C:/x/a.txt 不应因冒号被拒（在 Linux 上可能因其他原因失败）。
        allowed = patch_tool.propose_patch(
            {"patch": make_patch("C:/x/a.txt", "original\n", "hacked\n")}
        )
        self.assertIsInstance(allowed, dict)
        self.assertNotIn("冒号", str(allowed.get("message", "")))

    def test_rejects_new_delete_rename_missing_and_mode_changes(self) -> None:
        self.write("calc.py", "x = 1\n")
        self.write("other.py", "y = 1\n")

        created = (
            "--- /dev/null\n+++ b/new.py\n"
            "@@ -0,0 +1,1 @@\n+x = 1\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": created}), False
        )
        self.assertEqual(result["data"]["error_code"], "unsupported_patch")

        deleted = (
            "--- a/calc.py\n+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n-x = 1\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": deleted}), False
        )
        self.assertEqual(result["data"]["error_code"], "unsupported_patch")

        missing = make_patch("missing.py", "a = 1\n", "a = 2\n")
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": missing}), False
        )
        self.assertEqual(result["data"]["error_code"], "missing_file")

        rename = (
            "--- a/calc.py\n+++ b/other.py\n"
            "@@ -1,1 +1,1 @@\n-x = 1\n+y = 1\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": rename}), False
        )
        self.assertEqual(result["data"]["error_code"], "unsupported_patch")

        mode_change = (
            "diff --git a/calc.py b/calc.py\n"
            "old mode 100644\n"
            "new mode 100755\n"
            "--- a/calc.py\n+++ b/calc.py\n"
            "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": mode_change}), False
        )
        self.assertEqual(result["data"]["error_code"], "unsupported_patch")

    def test_deletion_line_starting_with_dashes_applies(self) -> None:
        before_text = "-- keep\nvalue = 1\n"
        after_text = "value = 1\n"
        self.write("dash.py", before_text)
        patch = make_patch("dash.py", before_text, after_text)
        self.assertIn("\n--- keep\n", patch)

        proposal = self.assert_result_shape(
            patch_tool.propose_patch({"patch": patch}), True
        )
        self.assertEqual(proposal["data"]["deletions"], 1)

        self.mode(config.PERMISSION_MODE_ASK)
        self.preview(patch)
        with self.approve():
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(
            (self.root / "dash.py").read_text(encoding="utf-8"), after_text
        )

    def test_crlf_and_missing_final_newline_are_preserved(self) -> None:
        before_text = "a\r\nb"
        after_text = "a\r\nc"
        target = self.write("crlf.py", before_text)
        # difflib 不会生成 “No newline at end of file” 标记，这里手写标准 diff。
        patch = (
            "--- a/crlf.py\n+++ b/crlf.py\n"
            "@@ -1,2 +1,2 @@\n"
            " a\r\n"
            "-b\n"
            "\\ No newline at end of file\n"
            "+c\n"
            "\\ No newline at end of file\n"
        )
        self.mode(config.PERMISSION_MODE_ASK)

        self.preview(patch)
        with self.approve():
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(target.read_bytes(), after_text.encode("utf-8"))

        before_crlf = "a\r\nb\r\n"
        after_crlf = "a\r\nc\r\n"
        self.write("crlf2.py", before_crlf)
        patch_crlf = make_patch("crlf2.py", before_crlf, after_crlf)
        self.preview(patch_crlf)
        with self.approve():
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch_crlf}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(
            (self.root / "crlf2.py").read_bytes(), after_crlf.encode("utf-8")
        )

    def test_rejects_binary_nul_and_non_utf8(self) -> None:
        self.write_bytes("bin.dat", b"\x00\x01\x02")
        binary_target = (
            "--- a/bin.dat\n+++ b/bin.dat\n"
            "@@ -1,1 +1,1 @@\n-abc\n+abd\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": binary_target}), False
        )
        self.assertEqual(result["data"]["error_code"], "binary_file")

        self.write_bytes("latin.dat", b"\xff\xfe\n")
        non_utf8 = (
            "--- a/latin.dat\n+++ b/latin.dat\n"
            "@@ -1,1 +1,1 @@\n-abc\n+abd\n"
        )
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": non_utf8}), False
        )
        self.assertEqual(result["data"]["error_code"], "binary_file")

        self.write("calc.py", "x = 1\n")
        valid = make_patch("calc.py", "x = 1\n", "x = 2\n")
        nul_patch = self.assert_result_shape(
            patch_tool.propose_patch({"patch": valid + "\x00"}), False
        )
        self.assertEqual(nul_patch["data"]["error_code"], "binary_patch")

        bytes_patch = self.assert_result_shape(
            patch_tool.propose_patch({"patch": valid.encode("utf-8")}), False
        )
        self.assertEqual(bytes_patch["data"]["error_code"], "invalid_params")


class ApplyPatchTests(PatchToolCase):
    """apply_patch：权限、原子写入、回滚与校验。"""

    def _calc_patch(self) -> tuple[Path, str, str]:
        before_text = "def add(a, b):\n    return a - b\n"
        after_text = "def add(a, b):\n    return a + b\n"
        target = self.write("calc.py", before_text)
        return target, before_text, make_patch("calc.py", before_text, after_text)

    def test_ask_and_readonly_deny_without_writes(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target, before_text, patch = self._calc_patch()
        before_hash = sha256_bytes(target.read_bytes())

        denied = self.assert_result_shape(
            patch_tool.apply_patch({"patch": patch, "confirm": True}), False
        )
        self.assertIs(denied["data"]["needs_confirmation"], True)
        self.assertEqual(denied["data"]["side_effect_state"], "none")
        self.assertEqual(sha256_bytes(target.read_bytes()), before_hash)
        self.assertEqual(target.read_text(encoding="utf-8"), before_text)

        self.mode(config.PERMISSION_MODE_READONLY)
        readonly = self.assert_result_shape(
            patch_tool.apply_patch({"patch": patch}), False
        )
        self.assertIn("只读", readonly["message"])
        self.assertEqual(sha256_bytes(target.read_bytes()), before_hash)

    def test_approved_applies_only_target_and_returns_hashes(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target, before_text, patch = self._calc_patch()
        self.write(".hash", "inside-sentinel\n")
        outside = Path(self.temp.name) / "outside-sentinel.txt"
        outside.write_text("outside\n", encoding="utf-8")
        before_hashes = tree_hashes(self.root)
        outside_hash = sha256_bytes(outside.read_bytes())

        self.preview(patch)
        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), True
            )

        data = result["data"]
        self.assertIs(data["applied"], True)
        self.assertEqual(data["side_effect_state"], "applied")
        self.assertEqual(data["files"][0]["path"], "calc.py")
        self.assertEqual(
            data["files"][0]["before_sha256"], sha256_bytes(before_text.encode())
        )
        after_hashes = tree_hashes(self.root)
        self.assertNotEqual(after_hashes["calc.py"], before_hashes["calc.py"])
        for name, digest in before_hashes.items():
            if name != "calc.py":
                self.assertEqual(after_hashes[name], digest, f"{name} 被意外修改")
        self.assertEqual(
            after_hashes["calc.py"], data["files"][0]["after_sha256"]
        )
        self.assertEqual(sha256_bytes(outside.read_bytes()), outside_hash)
        self.assertEqual(
            target.read_text(encoding="utf-8"),
            "def add(a, b):\n    return a + b\n",
        )
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_multi_file_bad_context_rolls_back_everything(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        first = self.write("a.py", "a = 1\n")
        second = self.write("b.py", "b = 1\n")
        patch_a = make_patch("a.py", "a = 1\n", "a = 2\n")
        patch_b = make_patch("b.py", "b = 1\n", "b = 2\n")
        # 行数仍与头部一致，但第二份补丁的删除行内容故意写错。
        bad_patch_b = patch_b.replace("-b = 1", "-b = WRONG")
        self.assertNotEqual(bad_patch_b, patch_b)
        before_hashes = tree_hashes(self.root)

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch_a + bad_patch_b}), False
            )

        self.assertEqual(result["data"]["error_code"], "checksum")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertIs(result["data"]["partial_changes"], False)
        self.assertEqual(tree_hashes(self.root), before_hashes)
        self.assertEqual(first.read_text(encoding="utf-8"), "a = 1\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b = 1\n")

    def test_multi_hunk_bad_context_rolls_back_same_file(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        before_text = "".join(f"line{i}\n" for i in range(1, 31))
        after_text = before_text.replace("line2\n", "line2-changed\n").replace(
            "line29\n", "line29-changed\n"
        )
        target = self.write("multi.py", before_text)
        patch = make_patch("multi.py", before_text, after_text)
        self.assertGreaterEqual(patch.count("@@ "), 2, "测试需要至少两个 hunk")

        lines = patch.splitlines(keepends=True)
        second_hunk = [i for i, line in enumerate(lines) if line.startswith("@@ ")][1]
        for index in range(second_hunk + 1, len(lines)):
            if lines[index].startswith(" "):
                body = lines[index][1:].rstrip("\n")
                lines[index] = " " + body + "-WRONG\n"
                break
        bad_patch = "".join(lines)
        before_hash = sha256_bytes(target.read_bytes())

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": bad_patch}), False
            )
        self.assertEqual(result["data"]["error_code"], "checksum")
        self.assertEqual(sha256_bytes(target.read_bytes()), before_hash)

    def test_write_failure_rolls_back_replaced_files(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        first = self.write("a.py", "a = 1\n")
        second = self.write("b.py", "b = 1\n")
        patch = make_patch("a.py", "a = 1\n", "a = 2\n") + make_patch(
            "b.py", "b = 1\n", "b = 2\n"
        )
        before_hashes = tree_hashes(self.root)
        real_replace = patch_tool._atomic_replace
        calls = {"count": 0}

        def flaky_replace(source: Path, target: Path) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("simulated disk full")
            real_replace(source, target)

        self.preview(patch)
        with (
            self.approve(),
            mock.patch.object(patch_tool, "_atomic_replace", side_effect=flaky_replace),
        ):
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), False
            )

        self.assertEqual(result["data"]["error_code"], "apply_failed")
        self.assertIs(result["data"]["rolled_back"], True)
        self.assertEqual(tree_hashes(self.root), before_hashes)
        self.assertEqual(first.read_text(encoding="utf-8"), "a = 1\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b = 1\n")
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_failed_rollback_reports_unknown_and_residual_path(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        first = self.write("a.py", "a = 1\n")
        second = self.write("b.py", "b = 1\n")
        patch = make_patch("a.py", "a = 1\n", "a = 2\n") + make_patch(
            "b.py", "b = 1\n", "b = 2\n"
        )
        real_replace = patch_tool._atomic_replace
        calls = {"count": 0}

        def flaky_replace(source: Path, target: Path) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                real_replace(source, target)
                return
            if calls["count"] == 2:
                raise OSError("simulated write failure")
            raise OSError("simulated rollback failure")

        self.preview(patch)
        with (
            self.approve(),
            mock.patch.object(patch_tool, "_atomic_replace", side_effect=flaky_replace),
        ):
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), False
            )

        data = result["data"]
        self.assertEqual(data["error_code"], "apply_failed")
        self.assertEqual(data["side_effect_state"], "unknown")
        self.assertIs(data["partial_changes"], True)
        self.assertIs(data["rolled_back"], False)
        self.assertIs(data["retryable"], False)
        self.assertEqual(data["writes"], 1)
        self.assertEqual(data["residual_paths"], ["a.py"])
        self.assertEqual(data["rollback_errors"][0]["path"], "a.py")
        self.assertIn("simulated rollback failure", data["rollback_errors"][0]["error"])
        # 回滚失败的文件保留补丁后的内容；失败发生前未替换的文件保持原样。
        self.assertEqual(first.read_text(encoding="utf-8"), "a = 2\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b = 1\n")
        self.assertEqual(list(self.root.rglob("*.tmp")), [])


class ApprovalPreviewTests(PatchToolCase):
    """apply_patch 审批预览：规范化、只读、有界，并接入终端审批输出。"""

    def test_preview_has_paths_counts_hashes_and_normalized_diff(self) -> None:
        target = self.write("calc.py", "x = 1\n")
        before_sha = sha256_bytes(target.read_bytes())
        patch = make_patch("calc.py", "x = 1\n", "x = 2\n")
        after_sha = sha256_bytes(b"x = 2\n")

        preview = patch_tool.approval_preview({"patch": patch})
        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertEqual(preview["kind"], "apply_patch")
        self.assertEqual(preview["fileCount"], 1)
        self.assertEqual(preview["additions"], 1)
        self.assertEqual(preview["deletions"], 1)
        self.assertEqual(
            preview["files"],
            [
                {
                    "path": "calc.py",
                    "hunks": 1,
                    "additions": 1,
                    "deletions": 1,
                    "beforeSha256": before_sha,
                    "afterSha256": after_sha,
                }
            ],
        )
        self.assertIn("--- a/calc.py", preview["diff"])
        self.assertIn("-x = 1", preview["diff"])
        self.assertIn("+x = 2", preview["diff"])
        self.assertIs(preview["diffTruncated"], False)
        # 仅预览，不得写盘。
        self.assertEqual(sha256_bytes(target.read_bytes()), before_sha)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\n")

    def test_preview_truncates_overlong_diff_with_marker(self) -> None:
        self.write("big.txt", "old\n")
        after = "".join(f"line{i:03d} {'x' * 80}\n" for i in range(150))
        patch = make_patch("big.txt", "old\n", after)
        preview = patch_tool.approval_preview({"patch": patch})
        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertIs(preview["diffTruncated"], True)
        self.assertIn("预览已截断", preview["diff"])
        self.assertGreater(len(preview["diff"]), patch_tool.APPROVAL_PREVIEW_MAX_DIFF)
        self.assertLessEqual(
            len(preview["diff"]), patch_tool.APPROVAL_PREVIEW_MAX_DIFF + 200
        )

    def test_terminal_approval_prints_path_diff_and_hashes(self) -> None:
        from types import SimpleNamespace

        from cli import app as cli_app

        target = self.write("cli.py", "x = 1\n")
        before_sha = sha256_bytes(target.read_bytes())
        after_sha = sha256_bytes(b"x = 2\n")
        patch = make_patch("cli.py", "x = 1\n", "x = 2\n")
        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)

        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="y"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "apply_patch", {"patch": patch}, {"data": {}}
            )

        self.assertIsInstance(decision, dict)
        assert isinstance(decision, dict)
        self.assertEqual(decision["decision"], "allow_once")
        token = decision["approvalToken"]
        self.assertIsInstance(token, str)
        rendered = "\n".join(outputs)
        self.assertIn("cli.py", rendered)
        self.assertIn("+1 -1", rendered)
        self.assertIn(before_sha, rendered)
        self.assertIn(after_sha, rendered)
        self.assertIn("-x = 1", rendered)
        self.assertIn("+x = 2", rendered)
        self.assertNotIn(token, rendered, "审批令牌不得打印到终端")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\n")

        # 终端返回的令牌可直接驱动真实审批作用域并应用该预览快照。
        with registry.approved_tool_call("apply_patch", token):
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": patch}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 2\n")

    def _terminal_decision(
        self, patch: str
    ) -> tuple[str, str, mock.Mock]:
        """在 TTY 下调用终端审批，捕获输出与 input mock（不真正读取）。"""
        from types import SimpleNamespace

        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        prompt = mock.Mock(return_value="y")
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", prompt),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "apply_patch", {"patch": patch}, {"data": {}}
            )
        return decision, "\n".join(outputs), prompt

    def test_parse_failure_denies_without_prompting(self) -> None:
        patch = "this is not a diff\n"
        decision, rendered, prompt = self._terminal_decision(patch)

        self.assertEqual(decision, "deny")
        prompt.assert_not_called()
        self.assertIn("预览不可用，已拒绝", rendered)
        self.assertNotIn("允许本次操作", rendered)
        self.assertIn("apply_patch", rendered)
        self.assertIn(sha256_bytes(patch.encode("utf-8")), rendered)
        self.assertIn(f"{len(patch.encode('utf-8'))} 字节", rendered)

    def test_read_failure_denies_with_fallback_paths_without_prompting(self) -> None:
        target = self.write_bytes("bin.dat", b"\x00\x01\n")
        patch = (
            "--- a/bin.dat\n+++ b/bin.dat\n"
            "@@ -1,1 +1,1 @@\n-old\n+new\n"
        )
        before = target.read_bytes()
        decision, rendered, prompt = self._terminal_decision(patch)

        self.assertEqual(decision, "deny")
        prompt.assert_not_called()
        self.assertIn("预览不可用，已拒绝", rendered)
        self.assertIn("bin.dat", rendered, "可解析路径应出现在回退信息里")
        self.assertIn(sha256_bytes(patch.encode("utf-8")), rendered)
        self.assertEqual(target.read_bytes(), before, "拒绝时不得写文件")

    def test_preview_exception_denies_without_prompting(self) -> None:
        """预览生成抛异常时终端必须直接拒绝，不能提示用户批准。"""
        self.write("calc.py", "x = 1\n")
        patch = "--- a/calc.py\n+++ b/calc.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n"
        with mock.patch.object(
            patch_tool,
            "approval_preview",
            side_effect=RuntimeError("preview backend failed"),
        ):
            decision, rendered, prompt = self._terminal_decision(patch)

        self.assertEqual(decision, "deny")
        prompt.assert_not_called()
        self.assertIn("预览不可用，已拒绝", rendered)
        self.assertNotIn("允许本次操作", rendered)


class ApprovalBindingTests(PatchToolCase):
    """ask 模式必须消费与审批预览完全匹配的一次性绑定。"""

    PATCH = (
        "--- a/calc.py\n+++ b/calc.py\n"
        "@@ -1,1 +1,1 @@\n-x = 1\n+x = 9\n"
    )

    def _setup_target(self) -> Path:
        return self.write("calc.py", "x = 1\ny = 2\n")

    def test_change_outside_hunk_rejects_without_writing(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        # 改动落在 hunk 之外：补丁仍可解析，但应用前哈希与审批快照不一致。
        target.write_text("x = 1\ny = changed\n", encoding="utf-8")
        before = target.read_bytes()

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )

        data = result["data"]
        self.assertEqual(data["error_code"], "approval_snapshot_changed")
        self.assertEqual(data["side_effect_state"], "none")
        self.assertEqual(data["writes"], 0)
        self.assertIs(data["requires_reapproval"], True)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_schema_failure_after_approval_discards_binding(self) -> None:
        """审批后 schema 校验失败：handler 不执行、绑定不可再被消费。"""
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        token = self.approval_token
        self.assertIsNotNone(token)
        before = target.read_bytes()

        result = graph._execute_tool(
            "apply_patch",
            {"patch": self.PATCH, "unexpected": "model-controlled"},
            permission_mode=config.PERMISSION_MODE_ASK,
            approval_handler=lambda *_: {
                "decision": "allow_once",
                "approvalToken": token,
            },
        )
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "invalid_params")
        self.assertEqual(target.read_bytes(), before)

        # schema 失败发生在 handler 前；绑定必须已丢弃，旧 token 不能补写。
        with registry.approved_tool_call("apply_patch", token):
            retry = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(retry["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_bytes(), before)

    def test_handler_exception_after_approval_discards_binding(self) -> None:
        """审批后 handler 提前抛异常：绑定被清理，旧 token 不能再写。"""
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        token = self.approval_token
        self.assertIsNotNone(token)
        before = target.read_bytes()

        def boom(_params: dict) -> dict:
            raise RuntimeError("handler failed before consuming token")

        with mock.patch.object(graph, "_resolve_handler", return_value=boom):
            result = graph._execute_tool(
                "apply_patch",
                {"patch": self.PATCH},
                permission_mode=config.PERMISSION_MODE_ASK,
                approval_handler=lambda *_: {
                    "decision": "allow_once",
                    "approvalToken": token,
                },
            )
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "handler_exception")
        self.assertEqual(target.read_bytes(), before)

        with registry.approved_tool_call("apply_patch", token):
            retry = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(retry["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_bytes(), before)

    def test_missing_binding_rejects_even_when_approved(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        before = target.read_bytes()

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )

        data = result["data"]
        self.assertEqual(data["error_code"], "approval_binding_missing")
        self.assertEqual(data["side_effect_state"], "none")
        self.assertEqual(data["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

    def test_model_supplied_hashes_are_not_a_binding(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        before = target.read_bytes()

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch(
                    {
                        "patch": self.PATCH,
                        "confirm": True,
                        "beforeSha256": sha256_bytes(before),
                        "afterSha256": sha256_bytes(b"x = 9\ny = 2\n"),
                    }
                ),
                False,
            )

        self.assertEqual(result["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

    def test_expired_binding_rejects(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        before = target.read_bytes()
        start = 1000.0
        with mock.patch.object(patch_tool, "_now", return_value=start):
            self.preview(self.PATCH)

        with mock.patch.object(
            patch_tool,
            "_now",
            return_value=start + patch_tool.APPROVAL_BINDING_TTL_SECONDS + 1,
        ):
            with self.approve():
                result = self.assert_result_shape(
                    patch_tool.apply_patch({"patch": self.PATCH}), False
                )

        self.assertEqual(result["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

    def test_exact_snapshot_applies_and_binding_is_one_shot(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)

        with self.approve():
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = 2\n")

        # 恢复原内容但不再预览：同一绑定已被消费，必须重新审批。
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        with self.approve():
            reused = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(reused["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

    def test_failed_apply_does_not_leave_reusable_binding(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)

        with (
            self.approve(),
            mock.patch.object(
                patch_tool, "_atomic_replace", side_effect=OSError("simulated")
            ),
        ):
            failed = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(failed["data"]["error_code"], "apply_failed")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

        with self.approve():
            retried = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(retried["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

    def test_context_failure_after_preview_consumes_binding(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        # hunk 上下文被改动：本次 apply 在写盘前就失败。
        target.write_text("x = WRONG\ny = 2\n", encoding="utf-8")
        with self.approve():
            failed = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(failed["data"]["error_code"], "checksum")
        self.assertEqual(failed["data"]["writes"], 0)

        # 恢复原内容后也不能复用上次绑定：必须重新预览/审批。
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        with self.approve():
            retried = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(retried["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

    def test_different_patch_digest_is_not_accepted(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        other = self.write("other.py", "z = 1\n")
        other_patch = (
            "--- a/other.py\n+++ b/other.py\n"
            "@@ -1,1 +1,1 @@\n-z = 1\n+z = 2\n"
        )
        before = target.read_bytes()
        other_before = other.read_bytes()

        with self.approve():
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": other_patch}), False
            )

        # 令牌存在但快照不匹配：拒绝为 snapshot_changed，绝不改写到其他文件。
        self.assertEqual(result["data"]["error_code"], "approval_snapshot_changed")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(other.read_bytes(), other_before)

    def test_target_set_change_same_digest_rejects(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        # 同一个相对路径与内容，但工作区根换成了另一个目录：规范化摘要相同，
        # 目标绝对路径不同，必须按快照变化拒绝。
        other_root = Path(self.temp.name) / "other-repo"
        other_root.mkdir()
        other_target = other_root / "calc.py"
        other_target.write_text("x = 1\ny = 2\n", encoding="utf-8")

        with mock.patch.object(config, "workspace_root", return_value=other_root):
            with self.approve():
                result = self.assert_result_shape(
                    patch_tool.apply_patch({"patch": self.PATCH}), False
                )

        self.assertEqual(result["data"]["error_code"], "approval_snapshot_changed")
        self.assertEqual(other_target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

    def test_same_digest_previews_get_independent_tokens(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        first = self.preview(self.PATCH)
        second = self.preview(self.PATCH)
        self.assertNotEqual(first["approvalToken"], second["approvalToken"])
        with patch_tool._APPROVAL_BINDINGS_LOCK:
            self.assertIn(first["approvalToken"], patch_tool._APPROVAL_BINDINGS)
            self.assertIn(second["approvalToken"], patch_tool._APPROVAL_BINDINGS)

        with registry.approved_tool_call(
            "apply_patch", first["approvalToken"]
        ):
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), True
            )
        self.assertIs(applied["data"]["applied"], True)

        # 第一个令牌已一次性消费；恢复文件后仍不能用它，但第二个令牌可用。
        target.write_bytes(b"x = 1\ny = 2\n")
        with registry.approved_tool_call(
            "apply_patch", first["approvalToken"]
        ):
            reused = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(reused["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\ny = 2\n")

        with registry.approved_tool_call(
            "apply_patch", second["approvalToken"]
        ):
            second_applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), True
            )
        self.assertIs(second_applied["data"]["applied"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = 2\n")

    def test_interleaved_previews_cannot_consume_each_others_snapshot(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()

        # A 预览时看到 y = 2；随后 hunk 外被改成 y = changed。
        first = self.preview(self.PATCH)
        target.write_text("x = 1\ny = changed\n", encoding="utf-8")
        # B 在同一补丁摘要上重新预览，绑定的是改动后的快照。
        second = self.preview(self.PATCH)
        self.assertNotEqual(first["approvalToken"], second["approvalToken"])
        before = target.read_bytes()

        # A 的令牌必须因快照变化被拒绝，不能消耗 B 的绑定。
        with registry.approved_tool_call(
            "apply_patch", first["approvalToken"]
        ):
            denied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )
        self.assertEqual(denied["data"]["error_code"], "approval_snapshot_changed")
        self.assertEqual(denied["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

        # B 的令牌仍对应它看到的快照，可以正常应用。
        with registry.approved_tool_call(
            "apply_patch", second["approvalToken"]
        ):
            applied = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), True
            )
        self.assertIs(applied["data"]["applied"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = changed\n")

    def test_concurrent_approvals_use_their_own_token(self) -> None:
        """两个线程各自持有 A/B 预览令牌，只能分别消费自己的快照。"""
        self.mode(config.PERMISSION_MODE_ASK)
        first = self.write("first.py", "a = 1\n")
        second = self.write("second.py", "b = 1\n")
        first_patch = (
            "--- a/first.py\n+++ b/first.py\n"
            "@@ -1,1 +1,1 @@\n-a = 1\n+a = 2\n"
        )
        second_patch = (
            "--- a/second.py\n+++ b/second.py\n"
            "@@ -1,1 +1,1 @@\n-b = 1\n+b = 2\n"
        )
        first_preview = self.preview(first_patch)
        second_preview = self.preview(second_patch)
        self.assertNotEqual(
            first_preview["approvalToken"], second_preview["approvalToken"]
        )
        barrier = threading.Barrier(2)
        results: dict[str, dict] = {}

        def apply(label: str, patch: str, token: str) -> None:
            with registry.approved_tool_call("apply_patch", token):
                barrier.wait(timeout=5)
                results[label] = patch_tool.apply_patch({"patch": patch})

        workers = [
            threading.Thread(
                target=apply,
                args=("first", first_patch, first_preview["approvalToken"]),
            ),
            threading.Thread(
                target=apply,
                args=("second", second_patch, second_preview["approvalToken"]),
            ),
        ]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=5)

        self.assertEqual(set(results), {"first", "second"})
        for label in results:
            self.assertIs(results[label]["ok"], True, results[label]["message"])
        self.assertEqual(first.read_text(encoding="utf-8"), "a = 2\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b = 2\n")
        # 两个令牌都已被消费；恢复内容也不能复用其中任何一个。
        first.write_text("a = 1\n", encoding="utf-8")
        with registry.approved_tool_call(
            "apply_patch", first_preview["approvalToken"]
        ):
            reused = self.assert_result_shape(
                patch_tool.apply_patch({"patch": first_patch}), False
            )
        self.assertEqual(reused["data"]["error_code"], "approval_binding_missing")

    def test_model_supplied_token_is_not_a_binding(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        preview = self.preview(self.PATCH)
        before = target.read_bytes()

        with registry.approved_tool_call("apply_patch"):
            result = self.assert_result_shape(
                patch_tool.apply_patch(
                    {"patch": self.PATCH, "approvalToken": preview["approvalToken"]}
                ),
                False,
            )

        # 模型参数里的令牌永远不被读取：没有受信上下文令牌 -> fail-closed。
        self.assertEqual(result["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

    def test_legacy_string_approval_cannot_apply_bound_preview(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        target = self._setup_target()
        self.preview(self.PATCH)
        before = target.read_bytes()

        # 旧回调只返回 "allow_once"、没有令牌：必须 fail-closed，绝不按摘要回退。
        with registry.approved_tool_call("apply_patch"):
            result = self.assert_result_shape(
                patch_tool.apply_patch({"patch": self.PATCH}), False
            )

        self.assertEqual(result["data"]["error_code"], "approval_binding_missing")
        self.assertEqual(result["data"]["writes"], 0)
        self.assertEqual(target.read_bytes(), before)

    def test_auto_mode_applies_without_binding(self) -> None:
        self.mode(config.PERMISSION_MODE_AUTO)
        target = self._setup_target()
        result = self.assert_result_shape(
            patch_tool.apply_patch({"patch": self.PATCH}), True
        )
        self.assertIs(result["data"]["applied"], True)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 9\ny = 2\n")

    def test_binding_store_is_bounded_and_prunes_expired(self) -> None:
        self.mode(config.PERMISSION_MODE_ASK)
        self._setup_target()
        for index in range(patch_tool.MAX_APPROVAL_BINDINGS + 2):
            name = f"f{index}.py"
            self.write(name, "x = 1\n")
            patch = (
                f"--- a/{name}\n+++ b/{name}\n"
                "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n"
            )
            self.preview(patch)
        with patch_tool._APPROVAL_BINDINGS_LOCK:
            self.assertEqual(
                len(patch_tool._APPROVAL_BINDINGS),
                patch_tool.MAX_APPROVAL_BINDINGS,
            )

        patch_tool._clear_approval_bindings()
        start = 5000.0
        with mock.patch.object(patch_tool, "_now", return_value=start):
            self.preview(self.PATCH)
        self.write("later.py", "x = 1\n")
        later = (
            "--- a/later.py\n+++ b/later.py\n"
            "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n"
        )
        with mock.patch.object(
            patch_tool,
            "_now",
            return_value=start + patch_tool.APPROVAL_BINDING_TTL_SECONDS + 1,
        ):
            self.preview(later)
        with patch_tool._APPROVAL_BINDINGS_LOCK:
            self.assertEqual(len(patch_tool._APPROVAL_BINDINGS), 1)


class PatchRegistryTests(PatchToolCase):
    """注册表契约与全局闸门。"""

    def test_specs_and_gate_contract(self) -> None:
        specs = {spec.name: spec for spec in patch_tool.build_tool_specs()}
        self.assertEqual(set(specs), set(TOOL_NAMES))

        propose = specs["propose_patch"]
        apply_spec = specs["apply_patch"]
        self.assertIs(propose.mutating, False)
        self.assertIs(apply_spec.mutating, True)
        self.assertIs(apply_spec.confirm_required, True)
        self.assertIs(propose.handler, patch_tool.propose_patch)
        self.assertIs(apply_spec.handler, patch_tool.apply_patch)
        self.assertIn("工作区（workspace）", propose.description)
        self.assertIn("工作区（workspace）", apply_spec.description)
        self.assertEqual(apply_spec.parameters["required"], ["patch"])
        self.assertIs(apply_spec.parameters["additionalProperties"], False)
        self.assertEqual(
            apply_spec.parameters["properties"]["patch"]["maxLength"],
            patch_tool.MAX_PATCH_BYTES,
        )

        # R1：所有带能力标签的工具经 get_handler 守卫包装，spec 内保留原始 handler。
        self.assertIs(
            registry.TOOL_REGISTRY["propose_patch"].handler, patch_tool.propose_patch
        )
        self.assertIs(
            registry.TOOL_REGISTRY["apply_patch"].handler, patch_tool.apply_patch
        )
        self.assertTrue(callable(registry.get_handler("propose_patch")))
        self.assertTrue(callable(registry.get_handler("apply_patch")))
        names = {item["function"]["name"] for item in registry.get_tool_schemas()}
        self.assertTrue(set(TOOL_NAMES) <= names)

        ask = registry.check_tool_permission(
            "apply_patch", {"patch": "x"}, permission_mode="ask"
        )
        self.assertIsNotNone(ask)
        assert ask is not None
        self.assertIs(ask["data"]["needs_confirmation"], True)

        approved = registry.check_tool_permission(
            "apply_patch", {"patch": "x"}, permission_mode="ask", approved=True
        )
        self.assertIsNone(approved)

        readonly = registry.check_tool_permission(
            "apply_patch", {"patch": "x"}, permission_mode="readonly"
        )
        self.assertIsNotNone(readonly)
        assert readonly is not None
        self.assertEqual(readonly["data"]["permission_blocked"], "readonly")

        self.assertIsNone(
            registry.check_tool_permission(
                "propose_patch", {"patch": "x"}, permission_mode="readonly"
            )
        )

    def test_readonly_mode_still_allows_propose(self) -> None:
        self.write("calc.py", "x = 1\n")
        patch = make_patch("calc.py", "x = 1\n", "x = 2\n")
        self.mode(config.PERMISSION_MODE_READONLY)
        result = self.assert_result_shape(
            patch_tool.propose_patch({"patch": patch}), True
        )
        self.assertEqual(result["data"]["writes"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
