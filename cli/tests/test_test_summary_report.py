"""test_summary 报告可诊断性 + 测试端口避让的回归用例。"""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import test_summary  # noqa: E402

from tests.testing_ports import (  # noqa: E402
    CHROME_UNSAFE_PORTS,
    is_chrome_unsafe_port,
    pick_free_port,
)


def _make_case(
    class_name: str, method_name: str, method: object
) -> type[unittest.TestCase]:
    """运行时生成测试类（不落盘），避免被 discover 当作真实用例收集。"""
    return type(
        class_name,
        (unittest.TestCase,),
        {"__module__": __name__, method_name: method},
    )


class TestSummaryReportTests(unittest.TestCase):
    def _build_report(self, case_type: type[unittest.TestCase], method: str) -> dict:
        suite = unittest.TestSuite([case_type(method)])
        result, _ = test_summary.run_suite(suite, stream=io.StringIO())
        return test_summary.build_report(
            result,
            suite,
            command="unit-test",
            duration=0.0,
            exit_code=0 if result.wasSuccessful() else 1,
            discovered=1,
        )

    def test_failed_tests_records_failure_id_kind_and_message(self) -> None:
        case = _make_case("_ReportFailureCase", "test_fail", lambda self: self.fail("x" * 500))
        report = self._build_report(case, "test_fail")
        self.assertEqual(report["failures"], 1)
        self.assertEqual(len(report["failed_tests"]), 1)
        record = report["failed_tests"][0]
        self.assertEqual(record["kind"], "failure")
        self.assertTrue(record["id"].endswith("_ReportFailureCase.test_fail"))
        self.assertIn("AssertionError", record["message"])
        self.assertLessEqual(len(record["message"]), 300)

    def test_failed_tests_records_errors(self) -> None:
        def _raise(_self):
            raise RuntimeError("dynamic error message")
        case = _make_case("_ReportErrorCase", "test_error", _raise)
        report = self._build_report(case, "test_error")
        self.assertEqual(report["errors"], 1)
        record = report["failed_tests"][0]
        self.assertEqual(record["kind"], "error")
        self.assertTrue(record["id"].endswith("_ReportErrorCase.test_error"))
        self.assertIn("RuntimeError", record["message"])
        self.assertLessEqual(len(record["message"]), 300)

    def test_all_green_has_empty_failed_tests(self) -> None:
        case = _make_case("_ReportPassCase", "test_ok", lambda self: self.assertTrue(True))
        report = self._build_report(case, "test_ok")
        self.assertEqual(report["failures"], 0)
        self.assertEqual(report["errors"], 0)
        self.assertEqual(report["failed_tests"], [])
        self.assertEqual(report["exit"], 0)

    def test_pick_free_port_avoids_chrome_unsafe_ports(self) -> None:
        for port in (6000, 6001, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080):
            with self.subTest(port=port):
                self.assertTrue(is_chrome_unsafe_port(port))
                self.assertIn(port, CHROME_UNSAFE_PORTS)
        for port in (8080, 12345, 65535):
            with self.subTest(port=port):
                self.assertFalse(is_chrome_unsafe_port(port))
        port = pick_free_port()
        self.assertGreaterEqual(port, 1)
        self.assertLessEqual(port, 65535)
        self.assertFalse(is_chrome_unsafe_port(port))


if __name__ == "__main__":
    unittest.main()
