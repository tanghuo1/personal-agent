"""统一的 unittest 运行摘要（JSON + 一行控制台输出）。

用法（仓库根目录）::

    .venv/Scripts/python.exe scripts/test_summary.py                # JSON → stdout，摘要 → stderr
    .venv/Scripts/python.exe scripts/test_summary.py --json out.json  # JSON → 文件，摘要 → stdout
    .venv/Scripts/python.exe scripts/test_summary.py --profile local-browser

计数口径（与 unittest 自身一致，别按其别名误解）：

- ``discovered``：从 ``unittest discover`` 加载到的具体测试方法数。
- ``testsRun``：真正开始执行的测试数。**包含普通跳过的测试**
  （装饰器/方法内 ``skipTest``），但**不包含** ``setUpClass`` 抛 ``SkipTest``
  被整类跳过的情况 —— unittest 只记录一条
  ``setUpClass (module.Class)`` 伪跳过，``testsRun`` 为 0。
- ``skipped``：``TestResult.skipped`` 的长度，即 unittest 汇总行里的 skip 数；
  它是「普通跳过 + 整类伪跳过条目」的和。``skippedTestCases`` 是普通跳过数。
- 因此：``discovered == testsRun + 整类跳过展开后的测试数``；
  ``passed == testsRun - skippedTestCases - failures - errors - expectedFailures
  - unexpectedSuccesses``。
- ``skip_ids`` 把整类跳过展开成**具体测试 ID**；同时 ``skippedClasses`` 给出
  每类的 ID、原因与测试数。缺 Chrome 时 B11 不是一个模糊的 “1 skip”，而是
  该类里所有测试的 ID（或在无法展开时给出明确的 class count）。

``profile`` 只做环境标记：baseline = 无 Chrome/Node，local-browser = 两者
可用。Chrome 定位只看调用方的环境变量（``BROWSER_TOOL_CHROME`` /
``CHROME_PATH``、``PROGRAMFILES`` / ``PROGRAMFILES(X86)`` / ``LOCALAPPDATA``、
``PATH``），不写死任何用户目录或特定浏览器的安装路径。

退出码与 unittest 一致：成功 0，失败/错误 1。不做任何过滤，运行范围内全部
测试都会执行。
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any, Iterable

# 全量回归默认关闭「每轮后自动事实提炼」（阶段 C′ M1）：
# 该功能会在每轮对话结束后多发一次 LLM 请求，既拉长跑分时间，也会让
# 「断言上游调用次数」的用例失真。专项用例自己在 setUp 里 patch.dict 打开即可。
os.environ.setdefault("MEMORY_AUTOEXTRACT_ENABLED", "0")

# 测试不准写仓库目录：未显式设置 DATA_DIR 时指到临时目录，
# 否则 agent.log / preferences.json 会落到 cli/data/ 弄脏工作区。
if not os.environ.get("DATA_DIR"):
    os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="pa-test-data-")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_START_DIR = REPO_ROOT / "cli" / "tests"
DEFAULT_TOP_LEVEL = REPO_ROOT / "cli"

_CLASS_SKIP = re.compile(r"^setUpClass \((?P<target>.+)\)$")
_MODULE_SKIP = re.compile(r"^setUpModule \((?P<target>.+)\)$")


class SummaryResult(unittest.TextTestResult):
    """记录开始/通过的测试 ID，供 JSON 摘要做精确对账。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.started_ids: list[str] = []
        self.passed_ids: list[str] = []

    def startTest(self, test: unittest.TestCase) -> None:  # noqa: N802 - unittest API
        self.started_ids.append(test.id())
        super().startTest(test)

    def addSuccess(self, test: unittest.TestCase) -> None:  # noqa: N802 - unittest API
        self.passed_ids.append(test.id())
        super().addSuccess(test)


def iter_tests(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    """递归展开 TestSuite，保留加载顺序与重复项。"""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        else:
            yield item


def _ensure_import_paths(*paths: Path) -> None:
    for path in paths:
        text = str(path)
        if path.is_dir() and text not in sys.path:
            sys.path.insert(0, text)


def load_suite(
    start_dir: Path,
    *,
    pattern: str = "test*.py",
    top_level_dir: Path | None = None,
) -> unittest.TestSuite:
    """按 ``unittest discover`` 的相同参数加载套件（不过滤）。"""
    start = Path(start_dir).resolve()
    if not start.is_dir():
        raise SystemExit(f"测试目录不存在：{start}")
    top = Path(top_level_dir).resolve() if top_level_dir is not None else start
    # 测试模块以 agent/daemon/tools 为顶层包导入；CLI 根必须在 sys.path 上。
    _ensure_import_paths(DEFAULT_TOP_LEVEL, top, start)
    return unittest.defaultTestLoader.discover(
        str(start), pattern=pattern, top_level_dir=str(top)
    )


def _command_text(start_dir: Path, pattern: str, top_level_dir: Path | None) -> str:
    parts = [sys.executable, "-m", "unittest", "discover", "-s", str(start_dir)]
    if top_level_dir is not None:
        parts.extend(["-t", str(top_level_dir)])
    if pattern != "test*.py":
        parts.extend(["-p", pattern])
    return " ".join(parts)


def _git_commit() -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    commit = completed.stdout.strip()
    return commit or None


def _import_target(target: str) -> tuple[str | None, Any]:
    """按最长可导入前缀解析 ``module.Class`` / ``module``。"""
    parts = target.split(".")
    for index in range(len(parts), 0, -1):
        module_name = ".".join(parts[:index])
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 - 展开失败只影响计数
            continue
        obj: Any = module
        for attribute in parts[index:]:
            obj = getattr(obj, attribute, None)
            if obj is None:
                return None, None
        return module_name, obj
    return None, None


def _expand_skip(raw_id: str, reason: str) -> dict[str, Any]:
    """把 unittest 的伪跳过 ID 展开成具体测试 ID。

    普通跳过原样保留；``setUpClass`` / ``setUpModule`` 伪跳过导入目标后列出
    其全部测试方法。导入失败时 ``testIds`` 为空、``count`` 为 None，但仍保留
    明确的目标名，避免汇总成含义模糊的 “1 skip”。
    """
    for regex, kind in ((_CLASS_SKIP, "class"), (_MODULE_SKIP, "module")):
        match = regex.match(raw_id.strip())
        if not match:
            continue
        target = match.group("target").strip()
        module_name, obj = _import_target(target)
        test_ids: list[str] = []
        if obj is not None:
            loader = unittest.TestLoader()
            if isinstance(obj, ModuleType):
                test_ids = [test.id() for test in iter_tests(loader.loadTestsFromModule(obj))]
            else:
                test_ids = [f"{target}.{name}" for name in loader.getTestCaseNames(obj)]
        return {
            "kind": kind,
            "id": raw_id,
            "target": target,
            "module": module_name,
            "reason": reason,
            "count": len(test_ids) if test_ids else None,
            "testIds": test_ids,
        }
    return {
        "kind": "test",
        "id": raw_id,
        "target": raw_id,
        "module": None,
        "reason": reason,
        "count": 1,
        "testIds": [raw_id],
    }


def _failed_ids(result: unittest.TestResult, entries: list[tuple[unittest.TestCase, str]]) -> set[str]:
    """把（可能带 subTest 参数的）失败 ID 归并回已开始的父测试 ID。"""
    started = set(result.started_ids)
    ids: set[str] = set()
    for test, _ in entries:
        raw = test.id()
        match = next(
            (known for known in started if raw == known or raw.startswith(f"{known} ")),
            None,
        )
        ids.add(match or raw)
    return ids


def _last_traceback_line(traceback_text: str, limit: int = 300) -> str:
    """取 traceback 最后一条非空行（异常类型 + 消息），去空白并截断。"""
    for line in reversed(str(traceback_text or "").splitlines()):
        text = line.strip()
        if text:
            return text[:limit]
    return ""


def _failure_records(
    result: unittest.TestResult,
    entries: list[tuple[unittest.TestCase, str]],
    kind: str,
) -> list[dict[str, Any]]:
    """把 unittest 的 failures/errors 转成可诊断的 ``failed_tests`` 条目。"""
    started = set(result.started_ids)
    records: list[dict[str, Any]] = []
    for test, traceback_text in entries:
        raw = test.id()
        test_id = next(
            (known for known in started if raw == known or raw.startswith(f"{known} ")),
            raw,
        )
        records.append(
            {
                "id": test_id,
                "kind": kind,
                "message": _last_traceback_line(traceback_text),
            }
        )
    return records


def _find_chrome() -> tuple[str | None, str | None]:
    """按调用方环境定位 Chrome；返回 (path, source)。不写死用户路径。"""
    for name in ("BROWSER_TOOL_CHROME", "CHROME_PATH"):
        value = os.environ.get(name, "").strip()
        if value and Path(value).is_file():
            return value, f"env:{name}"
    if sys.platform.startswith("win"):
        for root_name in (
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "LOCALAPPDATA",
            "APPDATA",
        ):
            root = os.environ.get(root_name, "").strip()
            if not root:
                continue
            candidate = Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if candidate.is_file():
                return str(candidate), f"env:{root_name}"
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                return found, "PATH"
    for name in ("chrome", "chrome.exe", "chromium", "chromium.exe"):
        found = shutil.which(name)
        if found:
            return found, "PATH"
    return None, None


def _find_node() -> str | None:
    return shutil.which("node") or shutil.which("node.exe")


def _profile_manifest(name: str, skip_details: list[dict[str, Any]]) -> dict[str, Any]:
    chrome_path, chrome_source = _find_chrome()
    node_path = _find_node()
    detected = "local-browser" if chrome_path and node_path else "baseline"
    warnings: list[str] = []
    if name == "local-browser" and detected == "baseline":
        warnings.append("local-browser profile 但未同时找到 Chrome 与 Node；B11 会整类跳过")
    if name == "baseline" and detected == "local-browser":
        warnings.append("请求 baseline profile，但本机存在 Chrome 与 Node；结果不代表无浏览器环境")

    b11_entries = [
        entry
        for entry in skip_details
        if "BrowserToolTest" in str(entry.get("target"))
        or "browser_tool" in str(entry.get("target"))
    ]
    b11_classes = [entry for entry in b11_entries if entry.get("kind") == "class"]
    b11_ids = [test_id for entry in b11_entries for test_id in entry.get("testIds") or []]
    b11_count = sum(
        entry.get("count") or 0 for entry in b11_entries if entry.get("count") is not None
    )
    return {
        "name": name,
        "detected": detected,
        "platform": sys.platform,
        "chrome": {"available": bool(chrome_path), "path": chrome_path, "source": chrome_source},
        "node": {"available": bool(node_path), "path": node_path},
        "warnings": warnings,
        "b11": {
            "classSkipped": bool(b11_classes),
            "skippedClassCount": len(b11_classes),
            "skippedTestCount": b11_count if b11_entries else 0,
            "testIds": b11_ids,
            "reason": b11_entries[0]["reason"] if b11_entries else None,
        },
    }


def build_report(
    result: SummaryResult,
    suite: unittest.TestSuite,
    *,
    command: str,
    duration: float,
    exit_code: int,
    profile: str = "auto",
    discovered: int | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """把 unittest 结果转成稳定的 JSON 摘要，并做计数对账。

    ``discovered`` 必须在测试运行前统计：unittest 跑完会从 TestSuite 里移除
    测试对象（``_cleanup``），运行后数 suite 会得到错误的 0/1。
    """
    if discovered is None:
        discovered = len(list(iter_tests(suite)))
    raw_skips = [(test, reason) for test, reason in result.skipped]
    skip_details = [_expand_skip(test.id(), reason) for test, reason in raw_skips]
    concrete_skips = [entry for entry in skip_details if entry["kind"] == "test"]
    skipped_classes = [entry for entry in skip_details if entry["kind"] != "test"]

    expanded_ids: list[str] = []
    for entry in skip_details:
        expanded_ids.extend(entry.get("testIds") or [entry["id"]])
    skip_ids = list(dict.fromkeys(expanded_ids))

    class_skip_tests = sum(
        entry["count"] for entry in skipped_classes if entry.get("count") is not None
    )
    class_skip_unknown = any(entry.get("count") is None for entry in skipped_classes)

    started = set(result.started_ids)
    failed = _failed_ids(result, result.failures)
    errored = _failed_ids(result, result.errors)
    expected_failed = _failed_ids(result, result.expectedFailures)
    unexpected = _failed_ids(result, result.unexpectedSuccesses)
    failed_tests = _failure_records(result, result.failures, "failure") + _failure_records(
        result, result.errors, "error"
    )
    passed = len(set(result.passed_ids))
    non_pass = len(concrete_skips) + len(failed | errored | expected_failed | unexpected)

    checks = {
        "startedIdsMatchTestsRun": len(result.started_ids) == result.testsRun,
        "passedFormula": passed == max(0, result.testsRun - non_pass),
        "discoveredMatchesRunPlusClassSkips": (
            discovered == result.testsRun + class_skip_tests
            if not class_skip_unknown
            else None
        ),
    }
    reconciled = all(value is not False for value in checks.values())

    resolved_profile = profile
    if profile == "auto":
        chrome_path, _ = _find_chrome()
        resolved_profile = "local-browser" if chrome_path and _find_node() else "baseline"

    report = {
        "commit": _git_commit(),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "cwd": str(cwd if cwd is not None else Path.cwd()),
        "command": command,
        "discovered": discovered,
        "testsRun": result.testsRun,
        "passed": passed,
        "skipped": len(result.skipped),
        "skippedTestCases": len(concrete_skips),
        "skippedClassTests": class_skip_tests,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "failed_tests": failed_tests,
        "expectedFailures": len(result.expectedFailures),
        "unexpectedSuccesses": len(result.unexpectedSuccesses),
        "skip_ids": skip_ids,
        "skippedClasses": skipped_classes,
        "duration": round(duration, 6),
        "exit": exit_code,
        "reconciled": reconciled,
        "reconciliation": checks,
        "profile": _profile_manifest(resolved_profile, skip_details),
    }
    return report


def concise_line(report: dict[str, Any]) -> str:
    """一行人读摘要；JSON 留给 stdout/文件。"""
    classes = report.get("skippedClasses") or []
    return (
        f"tests discovered={report['discovered']} ran={report['testsRun']} "
        f"passed={report['passed']} skipped={report['skipped']} "
        f"(tests={report['skippedTestCases']}, classes={len(classes)}, "
        f"classTests={report.get('skippedClassTests', 0)}) "
        f"failures={report['failures']} errors={report['errors']} "
        f"duration={report['duration']:.2f}s exit={report['exit']}"
    )


def print_failure_details(
    report: dict[str, Any],
    *,
    stream: Any | None = None,
    max_items: int = 20,
) -> None:
    """在 concise_line 之后把失败/错误逐条写到 stderr（JSON 里仍是全量）。"""
    if int(report.get("failures") or 0) + int(report.get("errors") or 0) <= 0:
        return
    records = report.get("failed_tests") or []
    output = stream if stream is not None else sys.stderr
    for record in records[:max_items]:
        tag = "FAIL" if record.get("kind") == "failure" else "ERROR"
        print(
            f"{tag} {record.get('id', '')}: {record.get('message', '')}",
            file=output,
        )
    remaining = len(records) - max_items
    if remaining > 0:
        print(f"... and {remaining} more", file=output)


def run_suite(
    suite: unittest.TestSuite,
    *,
    stream: Any | None = None,
    verbosity: int = 1,
) -> tuple[SummaryResult, float]:
    """执行套件，返回自定义结果与耗时。"""
    runner = unittest.TextTestRunner(
        stream=stream if stream is not None else sys.stderr,
        verbosity=verbosity,
        resultclass=SummaryResult,
    )
    started = time.perf_counter()
    result = runner.run(suite)
    return result, time.perf_counter() - started


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="运行 unittest discover，输出机器可读 JSON 摘要"
    )
    parser.add_argument(
        "--start-dir",
        default=str(DEFAULT_START_DIR),
        help=f"测试目录（默认 {DEFAULT_START_DIR}）",
    )
    parser.add_argument(
        "--top-level-dir",
        default=None,
        help="传给 discover -t 的顶层目录；默认等于 --start-dir",
    )
    parser.add_argument("--pattern", default="test*.py", help="测试文件模式")
    parser.add_argument(
        "--cwd",
        default=str(DEFAULT_TOP_LEVEL),
        help="执行测试时的工作目录（默认 cli/，与 CI 的 unittest discover 一致）",
    )
    parser.add_argument(
        "--json",
        default=None,
        metavar="PATH",
        help="把 JSON 写入文件；默认写到 stdout。传 '-' 等价于默认",
    )
    parser.add_argument(
        "--profile",
        choices=("auto", "baseline", "local-browser"),
        default="auto",
        help="环境 profile 标签（auto 按 Chrome/Node 探测）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="unittest 逐条输出")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    start = Path(args.start_dir).resolve()
    top = Path(args.top_level_dir).resolve() if args.top_level_dir else None
    test_cwd = Path(args.cwd).resolve()
    if not test_cwd.is_dir():
        raise SystemExit(f"测试工作目录不存在：{test_cwd}")
    invoked_cwd = Path.cwd()
    # 与 CI 的 `cd cli && python -m unittest discover -s tests` 对齐：
    # 部分测试（如相对 DATA_DIR）以 cli/ 为项目根，从仓库根直跑会误报。
    with contextlib.chdir(test_cwd):
        suite = load_suite(start, pattern=args.pattern, top_level_dir=top)
        discovered = len(list(iter_tests(suite)))
        result, duration = run_suite(suite, verbosity=2 if args.verbose else 1)
        exit_code = 0 if result.wasSuccessful() else 1
        report = build_report(
            result,
            suite,
            command=_command_text(start, args.pattern, top),
            duration=duration,
            exit_code=exit_code,
            profile=args.profile,
            discovered=discovered,
            cwd=test_cwd,
        )
    report["invokedCwd"] = str(invoked_cwd)
    line = concise_line(report)
    for warning in report["profile"]["warnings"]:
        print(f"profile 警告：{warning}", file=sys.stderr)

    if args.json and args.json != "-":
        destination = Path(args.json)
        destination.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(line)
        print(f"JSON: {destination}")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(line, file=sys.stderr)
    print_failure_details(report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
