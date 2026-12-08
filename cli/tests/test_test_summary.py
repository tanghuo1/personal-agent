"""``scripts/test_summary.py`` 的自测：用临时合成套件验证 JSON 计数与 profile。

合成套件不依赖本仓库测试：
- 普通通过 / 失败 / 错误 / 跳过；
- ``setUpClass`` 整类跳过（模拟缺 Chrome 的 B11），确认汇总把它展开成
  具体测试 ID，而不是只报一条含糊的 skip；
- 通过 CLI 写 JSON 文件，确认输出可被 ``json`` 解析且退出码跟随 unittest。
"""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import textwrap
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import test_summary  # noqa: E402


SAMPLE = '''
import unittest


class MixedCase(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)

    def test_fail(self):
        self.assertEqual(1, 2)

    @unittest.skip("synthetic skip")
    def test_skip(self):
        pass


class BrowserToolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("本机没有可用的 Chrome，跳过 B11")

    def test_browser_alpha(self):
        pass

    def test_browser_beta(self):
        pass


class ErrorCase(unittest.TestCase):
    def test_error(self):
        raise RuntimeError("synthetic error")
'''


def _make_suite(root: Path, source: str = SAMPLE) -> tuple[Path, str]:
    # 每次用唯一模块名：unittest discover 按模块名走 sys.modules，复用
    # “test_sample” 会让第二个临时目录被判定为重复导入。
    module = f"test_{uuid.uuid4().hex}"
    package = root / module
    package.mkdir()
    (package / f"{module}.py").write_text(
        textwrap.dedent(source).lstrip(), encoding="utf-8"
    )
    return package, module


class SummaryTests(unittest.TestCase):
    def _report(self, source: str = SAMPLE):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        package, module = _make_suite(Path(self.temp.name), source)
        suite = test_summary.load_suite(package)
        discovered = len(list(test_summary.iter_tests(suite)))
        result, duration = test_summary.run_suite(suite, stream=io.StringIO())
        report = test_summary.build_report(
            result,
            suite,
            command="python -m unittest discover -s synthetic",
            duration=duration,
            exit_code=0 if result.wasSuccessful() else 1,
            profile="baseline",
            discovered=discovered,
        )
        report["_module"] = module  # 仅测试断言用，不参与 CLI 输出。
        return suite, result, duration, report

    def test_counts_and_reconciliation_follow_unittest_semantics(self) -> None:
        suite, result, duration, report = self._report()
        self.assertEqual(report["discovered"], 6)
        # testsRun 包含普通跳过，但不含 setUpClass 整类跳过。
        self.assertEqual(report["testsRun"], 4)
        self.assertEqual(report["skipped"], 2)  # 1 普通 skip + 1 条整类伪 skip
        self.assertEqual(report["skippedTestCases"], 1)
        self.assertEqual(report["skippedClassTests"], 2)
        self.assertEqual(report["failures"], 1)
        self.assertEqual(report["errors"], 1)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["exit"], 1)
        self.assertGreater(duration, 0.0)
        self.assertEqual(report["reconciliation"]["startedIdsMatchTestsRun"], True)
        self.assertEqual(report["reconciliation"]["passedFormula"], True)
        self.assertEqual(
            report["reconciliation"]["discoveredMatchesRunPlusClassSkips"], True
        )
        self.assertTrue(report["reconciled"])
        self.assertEqual(report["command"], "python -m unittest discover -s synthetic")
        self.assertTrue(report["python"])
        self.assertTrue(report["cwd"])
        self.assertTrue(report["commit"] is None or re.fullmatch(r"[0-9a-f]{7,40}", report["commit"]))
        json.dumps(report)  # 必须可序列化

    def test_class_skip_expands_to_individual_b11_ids(self) -> None:
        _, _, _, report = self._report()
        classes = report["skippedClasses"]
        self.assertEqual(len(classes), 1)
        entry = classes[0]
        module = report["_module"]
        self.assertEqual(entry["kind"], "class")
        self.assertEqual(entry["target"], f"{module}.BrowserToolTest")
        self.assertEqual(entry["count"], 2)
        self.assertEqual(
            sorted(entry["testIds"]),
            [
                f"{module}.BrowserToolTest.test_browser_alpha",
                f"{module}.BrowserToolTest.test_browser_beta",
            ],
        )
        self.assertIn(f"{module}.BrowserToolTest.test_browser_alpha", report["skip_ids"])
        self.assertIn(f"{module}.BrowserToolTest.test_browser_beta", report["skip_ids"])
        self.assertTrue(any(item.endswith("MixedCase.test_skip") for item in report["skip_ids"]))
        # 含糊的伪 ID 不占 skip_ids；它只保留在 skippedClasses 里。
        self.assertFalse(any(item.startswith("setUpClass") for item in report["skip_ids"]))

    def test_missing_chrome_profile_manifest_lists_b11_ids(self) -> None:
        with mock.patch.object(test_summary, "_find_chrome", return_value=(None, None)):
            with mock.patch.object(test_summary, "_find_node", return_value=None):
                _, _, _, report = self._report()
        profile = report["profile"]
        self.assertEqual(profile["name"], "baseline")
        self.assertEqual(profile["detected"], "baseline")
        self.assertFalse(profile["chrome"]["available"])
        self.assertFalse(profile["node"]["available"])
        self.assertTrue(profile["b11"]["classSkipped"])
        self.assertEqual(profile["b11"]["skippedClassCount"], 1)
        self.assertEqual(profile["b11"]["skippedTestCount"], 2)
        self.assertEqual(len(profile["b11"]["testIds"]), 2)
        self.assertIn("Chrome", profile["b11"]["reason"])

    def test_chrome_detection_uses_caller_environment_not_hardcoded_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            fake = Path(temp) / "chrome.exe"
            fake.write_bytes(b"fake")
            with mock.patch.dict(
                test_summary.os.environ,
                {"BROWSER_TOOL_CHROME": str(fake)},
                clear=False,
            ):
                path, source = test_summary._find_chrome()
            self.assertEqual(path, str(fake))
            self.assertEqual(source, "env:BROWSER_TOOL_CHROME")
        source_text = Path(test_summary.__file__).read_text(encoding="utf-8")
        self.assertNotIn("Antigravity", source_text)
        self.assertNotIn("C:\\Users", source_text)

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows 环境变量布局")
    def test_appdata_candidate_is_used_from_caller_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            fake = (
                Path(temp)
                / "Google"
                / "Chrome"
                / "Application"
                / "chrome.exe"
            )
            fake.parent.mkdir(parents=True)
            fake.write_bytes(b"fake")
            with mock.patch.dict(
                test_summary.os.environ,
                {"APPDATA": temp, "PATH": ""},
                clear=True,
            ):
                path, source = test_summary._find_chrome()
        self.assertEqual(path, str(fake))
        self.assertEqual(source, "env:APPDATA")

    def test_cli_json_file_is_machine_readable_and_exit_follows_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package, _ = _make_suite(root)
            destination = root / "summary.json"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = test_summary.main(
                    [
                        "--start-dir",
                        str(package),
                        "--json",
                        str(destination),
                    ]
                )
            payload = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual(payload["exit"], 1)
        self.assertEqual(payload["discovered"], 6)
        self.assertEqual(payload["testsRun"], 4)
        self.assertIn("skip_ids", payload)

    def test_passing_suite_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "passing_suite"
            package.mkdir()
            (package / "test_ok.py").write_text(
                "import unittest\n\n"
                "class OK(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = test_summary.main(["--start-dir", str(package)])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
