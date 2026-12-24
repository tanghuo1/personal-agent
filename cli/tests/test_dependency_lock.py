"""L9 依赖锁定：Windows / Linux 双锁文件存在且 CI 用 --require-hashes 安装。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

CLI_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = CLI_ROOT.parent
REQUIREMENTS_PATH = CLI_ROOT / "requirements.txt"
WINDOWS_LOCK_PATH = CLI_ROOT / "requirements-windows.lock"
LINUX_LOCK_PATH = CLI_ROOT / "requirements-linux.lock"
OLD_LOCK_PATH = CLI_ROOT / "requirements.lock"
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
MONTHLY_PATH = REPO_ROOT / ".github" / "workflows" / "requirements-lock.yml"

LOCK_ENTRY_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]+\])?==([^\s\\;]+)"
)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> dict[str, list[str]]:
    """返回 {规范化包名: [hash, ...]}；同时断言每个包条目都带 --hash=。"""
    packages: dict[str, list[str]] = {}
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--hash="):
            if current is None:
                raise AssertionError(f"{path.name} 的 --hash= 出现在任何包之前：{raw!r}")
            packages[current].append(line.split()[0].split("=", 1)[1])
            continue
        if line.startswith("--"):
            continue
        if not raw.startswith((" ", "\t")):
            match = LOCK_ENTRY_RE.match(line)
            if not match:
                raise AssertionError(f"{path.name} 存在无法解析的行：{raw!r}")
            current = normalize_name(match.group(1))
            packages.setdefault(current, [])
            rest = line[match.end():]
            for value in re.findall(r"--hash=([A-Za-z0-9]+:[0-9a-fA-F]+)", rest):
                packages[current].append(value)
    return packages


def direct_requirements() -> list[str]:
    names: list[str] = []
    for raw in REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if not match:
            raise AssertionError(f"requirements.txt 存在无法解析的行：{raw!r}")
        names.append(normalize_name(match.group(1)))
    return names


def step_runs(job: dict) -> list[str]:
    return [
        str(step.get("run", ""))
        for step in job.get("steps", [])
        if isinstance(step, dict)
    ]


class DependencyLockTests(unittest.TestCase):
    def test_both_platform_locks_exist_with_pinned_hashes(self) -> None:
        self.assertFalse(
            OLD_LOCK_PATH.exists(),
            "旧 cli/requirements.lock 应已删除，改为分平台的两个锁文件",
        )
        for lock_path in (WINDOWS_LOCK_PATH, LINUX_LOCK_PATH):
            with self.subTest(lock=lock_path.name):
                self.assertTrue(lock_path.is_file(), f"缺少 cli/{lock_path.name}")
                text = lock_path.read_text(encoding="utf-8")
                self.assertIn("--hash=sha256:", text)
                packages = parse_lock(lock_path)
                self.assertGreater(len(packages), 10)
                missing = sorted(name for name, hashes in packages.items() if not hashes)
                self.assertEqual(missing, [], f"{lock_path.name} 有包缺少 --hash=")
        # pywin32 只能在 Windows 锁里，Linux 锁必须可被 Linux pip 解析。
        self.assertIn("pywin32", parse_lock(WINDOWS_LOCK_PATH))
        self.assertNotIn("pywin32", parse_lock(LINUX_LOCK_PATH))

    def test_every_direct_dependency_is_locked_on_both_platforms(self) -> None:
        direct = direct_requirements()
        self.assertGreater(len(direct), 5)
        for lock_path in (WINDOWS_LOCK_PATH, LINUX_LOCK_PATH):
            with self.subTest(lock=lock_path.name):
                packages = parse_lock(lock_path)
                missing = [name for name in direct if name not in packages]
                self.assertEqual(
                    missing,
                    [],
                    f"requirements.txt 的直接依赖未出现在 {lock_path.name}：{missing}",
                )

    def test_ci_python_jobs_install_platform_locks_before_editable_install(self) -> None:
        workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
        self.assertIn("jobs", workflow)
        expected_locks = {
            "test": "cli/requirements-windows.lock",
            "test-linux": "cli/requirements-linux.lock",
            "e2e": "cli/requirements-windows.lock",
            "e2e-linux": "cli/requirements-linux.lock",
            "desktop": "cli/requirements-windows.lock",
        }
        for job_name, lock_ref in expected_locks.items():
            with self.subTest(job=job_name):
                self.assertIn(job_name, workflow["jobs"])
                runs = step_runs(workflow["jobs"][job_name])
                lock_indexes = [
                    index
                    for index, command in enumerate(runs)
                    if "--require-hashes" in command and f"-r {lock_ref}" in command
                ]
                editable_indexes = [
                    index
                    for index, command in enumerate(runs)
                    if "pip install -e cli --no-deps" in command
                ]
                self.assertEqual(
                    len(lock_indexes),
                    1,
                    f"{job_name} job 缺少 -r {lock_ref} 的 --require-hashes 安装步骤",
                )
                self.assertEqual(
                    len(editable_indexes),
                    1,
                    f"{job_name} job 缺少 pip install -e cli --no-deps",
                )
                self.assertLess(lock_indexes[0], editable_indexes[0])

    def test_monthly_lock_refresh_workflow_regenerates_both_platforms(self) -> None:
        self.assertTrue(MONTHLY_PATH.is_file())
        text = MONTHLY_PATH.read_text(encoding="utf-8")
        workflow = yaml.safe_load(text)
        # PyYAML 按 YAML 1.1 把未加引号的 on 解析成 True，两种键都兼容。
        triggers = workflow.get("on", workflow.get(True))
        self.assertIsInstance(triggers, dict)
        schedule = triggers.get("schedule")
        self.assertIsInstance(schedule, list)
        self.assertTrue(schedule)
        cron = str(schedule[0].get("cron", ""))
        self.assertEqual(len(cron.split()), 5, f"cron 应为 5 段：{cron!r}")

        self.assertIn("--generate-hashes", text)
        self.assertIn("create-pull-request", text)
        self.assertIn("requirements-windows.lock", text)
        self.assertIn("requirements-linux.lock", text)

        jobs = workflow["jobs"]
        regenerate = None
        for job in jobs.values():
            matrix = (job.get("strategy") or {}).get("matrix") or {}
            include = matrix.get("include") or []
            platforms = {entry.get("platform"): entry.get("runner") for entry in include}
            if "windows" in platforms or "linux" in platforms:
                regenerate = (job, platforms)
                break
        self.assertIsNotNone(regenerate, "requirements-lock.yml 缺少 windows/linux matrix job")
        job, platforms = regenerate
        self.assertEqual(platforms.get("windows"), "windows-latest")
        self.assertEqual(platforms.get("linux"), "ubuntu-latest")
        self.assertTrue(
            any("requirements-${{ matrix.platform }}.lock" in command for command in step_runs(job)),
            "matrix job 应按平台生成 requirements-<platform>.lock",
        )
        # 两个平台的锁合到同一个 PR：需要下游 job 汇总，而不是每个 matrix 各开一个 PR。
        pr_jobs = [
            candidate
            for candidate in jobs.values()
            if any("create-pull-request" in str(step.get("uses", "")) for step in candidate.get("steps", []))
        ]
        self.assertEqual(len(pr_jobs), 1, "应只有一个开 PR 的 job，把两个平台的锁合在一起")
        self.assertTrue(pr_jobs[0].get("needs"), "开 PR 的 job 应依赖 matrix 生成 job")


if __name__ == "__main__":
    unittest.main()
