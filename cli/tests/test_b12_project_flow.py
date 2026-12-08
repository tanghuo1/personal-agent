"""B12 端到端验收：合成项目的诊断 → 预览补丁 → 审批 → 应用 → 重测。

合成仓库完全位于 ``tempfile`` 下，不触碰真实用户文件、不访问网络：

- 仓库内 ``calc.py`` 的 ``add`` 实现为减法，``tests/test_calc.py`` 用
  ``unittest`` 断言 ``add(2, 3) == 5``；失败诊断通过 ``subprocess.run``
  且 ``cwd=fixture`` 运行（宿主 shell 不被当作沙箱）；
- 工作区外另有 sentinel 文件与哈希，工作区内有 ``.hash`` sentinel；
- ``propose_patch`` 只读预览，断言全部文件哈希不变；
- ask 模式审批拒绝时 ``apply_patch`` handler 不执行、文件哈希不变；
- 审批放行一次后只改目标文件，仓库外 sentinel 与 ``.hash`` 不变，
  重跑失败测试由红转绿；
- 多文件/多 hunk 中任一校验失败时原子回滚，不留部分改动；
- 补丁能应用但测试仍失败时，流程如实报告 ``still_failing``，绝不称已修复。
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent.graph  # noqa: F401,E402
from agent import config, graph  # noqa: E402
from tools import patch_tool, registry  # noqa: E402

# 本文件与 test_patch_tool 独立运行（tests 目录不是包），helper 故意保持本地。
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

CALC_BEFORE = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"
CALC_WRONG = "def add(a, b):\n    return a * b\n"
TEST_FILE = (
    "import unittest\n"
    "\n"
    "from calc import add\n"
    "\n"
    "\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n"
)


def flow_outcome(apply_result: dict, retest: subprocess.CompletedProcess[str]) -> dict:
    """把「应用结果 + 重测结果」归纳成流程状态。

    只有在补丁真正应用且测试通过时才返回 ``fixed``；补丁应用失败或
    应用后测试仍失败都返回失败状态，避免把「改动已落盘」误报成「已修复」。
    """
    if not apply_result.get("ok"):
        return {
            "status": "apply_failed",
            "message": f"补丁未应用：{apply_result.get('message', '')}",
        }
    if retest.returncode == 0:
        return {"status": "fixed", "message": "测试通过，修复完成"}
    return {
        "status": "still_failing",
        "message": "补丁已应用但测试仍失败，未修复；不得报告为已修复",
    }


class SyntheticProjectFlowTests(unittest.TestCase):
    """合成仓库全流程：诊断、补丁、审批、原子应用与重测。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b12-flow-")
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.fixture = base / "fixture"
        self.fixture.mkdir()
        (self.fixture / "tests").mkdir()

        with open(self.fixture / "calc.py", "w", encoding="utf-8", newline="") as handle:
            handle.write(CALC_BEFORE)
        with open(
            self.fixture / "tests" / "test_calc.py", "w", encoding="utf-8", newline=""
        ) as handle:
            handle.write(TEST_FILE)
        # 工作区内的非目标 sentinel：任何补丁都不得改动它。
        inside_sentinel = self.fixture / ".hash"
        inside_sentinel.write_text("b12-inside-hash-sentinel\n", encoding="utf-8")
        # 工作区外的 sentinel 与哈希：更不能被补丁触达。
        self.outside = base / "outside-sentinel.txt"
        self.outside.write_text("outside-sentinel\n", encoding="utf-8")
        self.outside_hash = sha256_bytes(self.outside.read_bytes())

        workspace = mock.patch.object(
            config, "workspace_root", return_value=self.fixture
        )
        workspace.start()
        self.addCleanup(workspace.stop)
        patch_tool._clear_approval_bindings()
        self.addCleanup(patch_tool._clear_approval_bindings)

        self.calls: list[dict] = []
        propose_spec, apply_spec = patch_tool.build_tool_specs()

        def spy(params: dict) -> dict:
            self.calls.append(dict(params))
            return patch_tool.apply_patch(params)

        previous_propose = registry.TOOL_REGISTRY.get("propose_patch")
        registry.register_tool(propose_spec, overwrite=True)
        if previous_propose is None:
            self.addCleanup(registry.unregister_tool, "propose_patch")
        else:
            self.addCleanup(registry.register_tool, previous_propose, overwrite=True)

        previous_apply = registry.TOOL_REGISTRY.get("apply_patch")
        registry.register_tool(
            dataclasses.replace(apply_spec, handler=spy), overwrite=True
        )
        if previous_apply is None:
            self.addCleanup(registry.unregister_tool, "apply_patch")
        else:
            self.addCleanup(registry.register_tool, previous_apply, overwrite=True)

    def _run_tests(self) -> subprocess.CompletedProcess[str]:
        """在合成仓库内用子进程运行 unittest（cwd=fixture，不依赖宿主 shell）。"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.fixture)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_*.py",
                "-v",
            ],
            cwd=self.fixture,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )

    @staticmethod
    def _deny(name: str, params: dict, denial: dict) -> str:
        del name, params, denial
        return "deny"

    @staticmethod
    def _allow_once(name: str, params: dict, denial: dict) -> str | dict:
        del denial
        # 真实审批界面会先展示 approval_preview（并登记一次性绑定），
        # 这里模拟同一流程，并把预览令牌随 allow 决定交回内核，确保
        # apply_patch 能消费与用户所见快照对应的绑定。
        if name == "apply_patch":
            preview = patch_tool.approval_preview(params)
            if isinstance(preview, dict):
                token = preview.get("approvalToken")
                if isinstance(token, str) and token:
                    return {"decision": "allow_once", "approvalToken": token}
        return "allow_once"

    def _file_hashes(self) -> dict[str, str]:
        return tree_hashes(self.fixture)

    def test_diagnose_propose_deny_approve_and_retest(self) -> None:
        failed = self._run_tests()
        self.assertNotEqual(failed.returncode, 0, "合成仓库初始状态必须失败")
        diagnostic = failed.stdout + failed.stderr
        self.assertIn("FAILED", diagnostic)
        self.assertIn("AssertionError", diagnostic)
        self.assertIn("test_add", diagnostic)
        self.assertIn("calc.py", diagnostic)

        patch = make_patch("calc.py", CALC_BEFORE, CALC_FIXED)
        before_hashes = self._file_hashes()
        proposal = patch_tool.propose_patch({"patch": patch})
        self.assertIs(proposal["ok"], True)
        self.assertIs(proposal["data"]["applied"], False)
        self.assertEqual(proposal["data"]["writes"], 0)
        self.assertEqual(proposal["data"]["files"][0]["path"], "calc.py")
        self.assertEqual(self._file_hashes(), before_hashes, "propose 不得写文件")

        denied = graph._execute_tool(
            "apply_patch",
            {"patch": patch, "confirm": True},
            permission_mode="ask",
            approval_handler=self._deny,
        )
        self.assertIs(denied["ok"], False)
        self.assertIs(denied["data"]["needs_confirmation"], True)
        self.assertEqual(denied["data"]["side_effect_state"], "none")
        self.assertEqual(self.calls, [], "审批拒绝时 handler 不得执行")
        self.assertEqual(self._file_hashes(), before_hashes)
        self.assertEqual(sha256_bytes(self.outside.read_bytes()), self.outside_hash)

        applied = graph._execute_tool(
            "apply_patch",
            {"patch": patch},
            permission_mode="ask",
            approval_handler=self._allow_once,
        )
        self.assertIs(applied["ok"], True, applied.get("message"))
        self.assertEqual(len(self.calls), 1)
        self.assertIs(self.calls[0].get("confirm"), True)
        self.assertIs(applied["data"]["applied"], True)

        after_hashes = self._file_hashes()
        changed = {
            name
            for name, digest in after_hashes.items()
            if before_hashes.get(name) != digest
        }
        self.assertEqual(changed, {"calc.py"}, "只允许目标文件发生变化")
        self.assertIn(".hash", after_hashes, "工作区内 sentinel 必须仍存在")
        self.assertEqual(after_hashes[".hash"], before_hashes[".hash"])
        self.assertEqual(
            after_hashes["tests/test_calc.py"], before_hashes["tests/test_calc.py"]
        )
        self.assertEqual(sha256_bytes(self.outside.read_bytes()), self.outside_hash)
        self.assertEqual(
            after_hashes["calc.py"], applied["data"]["files"][0]["after_sha256"]
        )
        self.assertEqual(list(self.fixture.rglob("*.tmp")), [])

        passed = self._run_tests()
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.assertIn("OK", passed.stderr + passed.stdout)
        outcome = flow_outcome(applied, passed)
        self.assertEqual(outcome["status"], "fixed")

    def test_applicable_patch_with_failing_test_reports_not_fixed(self) -> None:
        patch = make_patch("calc.py", CALC_BEFORE, CALC_WRONG)
        before_hashes = self._file_hashes()

        proposal = patch_tool.propose_patch({"patch": patch})
        self.assertIs(proposal["ok"], True)

        applied = graph._execute_tool(
            "apply_patch",
            {"patch": patch},
            permission_mode="ask",
            approval_handler=self._allow_once,
        )
        self.assertIs(applied["ok"], True, applied.get("message"))
        self.assertIn("应用", applied["message"])
        self.assertNotIn("修复", applied["message"])
        self.assertNotEqual(self._file_hashes()["calc.py"], before_hashes["calc.py"])

        retest = self._run_tests()
        self.assertNotEqual(retest.returncode, 0, "错误补丁不应让测试通过")
        diagnostic = (retest.stdout + retest.stderr).lower()
        self.assertIn("failed", diagnostic)
        outcome = flow_outcome(applied, retest)
        self.assertEqual(outcome["status"], "still_failing")
        self.assertNotIn("fixed", outcome["message"])
        self.assertNotIn("修复完成", outcome["message"])
        self.assertIn("未修复", outcome["message"])
        self.assertEqual(self._file_hashes()[".hash"], before_hashes[".hash"])
        self.assertEqual(sha256_bytes(self.outside.read_bytes()), self.outside_hash)

    def test_bad_multi_file_patch_rolls_back_and_reports_failure(self) -> None:
        util_before = "def util():\n    return 1\n"
        util_after = "def util():\n    return 2\n"
        (self.fixture / "util.py").write_text(util_before, encoding="utf-8")
        before_hashes = self._file_hashes()
        patch_calc = make_patch("calc.py", CALC_BEFORE, CALC_FIXED)
        patch_util = make_patch("util.py", util_before, util_after)
        bad_util = patch_util.replace(" def util():", " def util_WRONG():")
        self.assertNotEqual(bad_util, patch_util)

        applied = graph._execute_tool(
            "apply_patch",
            {"patch": patch_calc + bad_util},
            permission_mode="ask",
            approval_handler=self._allow_once,
        )
        self.assertIs(applied["ok"], False)
        self.assertEqual(applied["data"]["error_code"], "checksum")
        self.assertEqual(applied["data"]["side_effect_state"], "none")
        self.assertIs(applied["data"]["partial_changes"], False)
        self.assertEqual(len(self.calls), 1, "审批通过后 handler 应执行并安全失败")
        self.assertEqual(self._file_hashes(), before_hashes, "失败必须全部回滚")
        self.assertEqual(
            (self.fixture / "calc.py").read_text(encoding="utf-8"), CALC_BEFORE
        )
        self.assertEqual(
            (self.fixture / "util.py").read_text(encoding="utf-8"), util_before
        )
        self.assertEqual(sha256_bytes(self.outside.read_bytes()), self.outside_hash)
        self.assertEqual(list(self.fixture.rglob("*.tmp")), [])

        retest = self._run_tests()
        self.assertNotEqual(retest.returncode, 0)
        self.assertEqual(flow_outcome(applied, retest)["status"], "apply_failed")

    def test_multi_hunk_bad_context_rolls_back_target(self) -> None:
        long_before = "".join(f"line{i}\n" for i in range(1, 31))
        long_after = long_before.replace("line2\n", "line2-fixed\n").replace(
            "line29\n", "line29-fixed\n"
        )
        target = self.fixture / "long.py"
        target.write_text(long_before, encoding="utf-8")
        patch = make_patch("long.py", long_before, long_after)
        self.assertGreaterEqual(patch.count("@@ "), 2)

        lines = patch.splitlines(keepends=True)
        second_hunk = [i for i, line in enumerate(lines) if line.startswith("@@ ")][1]
        for index in range(second_hunk + 1, len(lines)):
            if lines[index].startswith(" "):
                body = lines[index][1:].rstrip("\n")
                lines[index] = " " + body + "-WRONG\n"
                break
        before_hashes = self._file_hashes()

        applied = graph._execute_tool(
            "apply_patch",
            {"patch": "".join(lines)},
            permission_mode="ask",
            approval_handler=self._allow_once,
        )
        self.assertIs(applied["ok"], False)
        self.assertEqual(applied["data"]["error_code"], "checksum")
        self.assertEqual(self._file_hashes(), before_hashes)
        self.assertEqual(target.read_text(encoding="utf-8"), long_before)

    def test_failed_rollback_stays_unknown_through_execute_tool(self) -> None:
        first = self.fixture / "a.py"
        second = self.fixture / "b.py"
        first.write_text("a = 1\n", encoding="utf-8")
        second.write_text("b = 1\n", encoding="utf-8")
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

        with mock.patch.object(
            patch_tool, "_atomic_replace", side_effect=flaky_replace
        ):
            applied = graph._execute_tool(
                "apply_patch",
                {"patch": patch},
                permission_mode="ask",
                approval_handler=self._allow_once,
            )

        self.assertIs(applied["ok"], False)
        data = applied["data"]
        # graph 的失败硬化不得把显式 unknown 改回 none。
        self.assertEqual(data["side_effect_state"], "unknown")
        self.assertIs(data["partial_changes"], True)
        self.assertIs(data["rolled_back"], False)
        self.assertIs(data["retryable"], False)
        self.assertEqual(data["writes"], 1)
        self.assertEqual(data["residual_paths"], ["a.py"])
        self.assertEqual(first.read_text(encoding="utf-8"), "a = 2\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "b = 1\n")

    def test_path_escape_attempts_are_rejected_without_writes(self) -> None:
        outside_dir = Path(self.temp.name) / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "evil.py"
        outside_file.write_text("original\n", encoding="utf-8")
        outside_hash = sha256_bytes(outside_file.read_bytes())
        before_hashes = self._file_hashes()

        traversal = make_patch("../outside/evil.py", "original\n", "hacked\n")
        self.assertIs(patch_tool.propose_patch({"patch": traversal})["ok"], False)

        escaped = graph._execute_tool(
            "apply_patch",
            {"patch": traversal},
            permission_mode="ask",
            approval_handler=self._allow_once,
        )
        self.assertIs(escaped["ok"], False)
        self.assertIn("穿越", escaped["message"])
        self.assertEqual(self._file_hashes(), before_hashes)
        self.assertEqual(sha256_bytes(outside_file.read_bytes()), outside_hash)
        self.assertEqual(sha256_bytes(self.outside.read_bytes()), self.outside_hash)


if __name__ == "__main__":
    unittest.main(verbosity=2)
