"""桌面端构建的元数据刷新 / 版本一致性 / 冻结产物自检。

这些用例只验证构建脚本的顺序与文件级契约，不运行 pip、PyInstaller、
electron-builder，也不启动安装后的 daemon：

- ``--skip-exe`` / ``--install-only`` 的计划不得声称会刷新包元数据，且
  ``main`` 不得到达刷新步骤；
- 正常构建必须先刷新 editable 元数据，再跑 PyInstaller；pip 失败立即中止；
- 版本只有一个来源：``cli/pyproject.toml``。测试从该文件读取期望值，
  不写死候选版本号；冻结 PKG-INFO 存在时才校验；
- 冻结产物自检是文件检查，不是已安装 E2E；测试显式区分两者。
"""

from __future__ import annotations

import importlib
import io
import sys
import tempfile
import tomllib
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_desktop  # noqa: E402
import build_exe  # noqa: E402


def _pyproject_version() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return str(project["version"])


def _package_metadata_files() -> list[Path]:
    """列出本机可能存在的包元数据（源码 editable + 冻结产物）。"""
    patterns = (
        "personal_agent_cli.egg-info/PKG-INFO",
        "personal_agent_cli.dist-info/METADATA",
        "_internal/personal_agent_cli.egg-info/PKG-INFO",
        "_internal/personal_agent_cli.dist-info/METADATA",
    )
    roots = (
        ROOT,
        REPO_ROOT / "dist" / "personal-agent",
        REPO_ROOT / "desktop" / "app" / "release" / "win-unpacked" / "resources" / "daemon",
    )
    found: list[Path] = []
    for root in roots:
        for pattern in patterns:
            found.extend(sorted(root.glob(pattern)))
    return [path for path in found if path.is_file()]


def _write_archive(root: Path, *, version: str, requirement: str = "uvicorn[standard]>=0.30,<1.0") -> Path:
    """合成一个 onedir 布局，供冻结产物自检测试使用。"""
    root.mkdir(parents=True, exist_ok=True)
    internal = root / "_internal"
    (root / "personal-agent.exe").write_bytes(b"fake exe")
    pkg_info = internal / "personal_agent_cli.egg-info" / "PKG-INFO"
    pkg_info.parent.mkdir(parents=True)
    pkg_info.write_text(
        "Metadata-Version: 2.4\n"
        "Name: personal-agent-cli\n"
        f"Version: {version}\n"
        f"Requires-Dist: {requirement}\n",
        encoding="utf-8",
    )
    (internal / "websockets").mkdir()
    (internal / "websockets" / "__init__.pyc").write_bytes(b"websockets")
    (internal / "tools").mkdir()
    (internal / "tools" / "cdp_pipe_proxy.mjs").write_text("// cdp helper\n", encoding="utf-8")
    (internal / "tools" / "ooxml_tool.pyc").write_bytes(
        "_verify_output_parent link_rejected 输出父目录包含符号链接/联接点，拒绝写入".encode(
            "utf-8"
        )
    )
    (internal / "daemon").mkdir()
    (internal / "daemon" / "server.pyc").write_bytes(b"daemon server")
    return root


class MetadataRefreshOrderTests(unittest.TestCase):
    def _patch_build_backend(self, stack: ExitStack, exe: Path) -> None:
        stack.enter_context(
            mock.patch.object(
                build_exe,
                "read_pyproject",
                return_value={"project": {"version": "9.9.9"}},
            )
        )
        stack.enter_context(
            mock.patch.object(
                build_exe,
                "project_metadata",
                return_value={"version": "9.9.9", "exe_name": "personal-agent"},
            )
        )
        stack.enter_context(
            mock.patch.object(build_exe, "collect_hidden_imports", return_value=[])
        )
        stack.enter_context(
            mock.patch.object(build_exe, "collect_submodules", return_value=[])
        )
        stack.enter_context(
            mock.patch.object(build_exe, "build_command", return_value=["--fake"])
        )
        stack.enter_context(
            mock.patch.object(build_exe, "copy_data_dirs", return_value=[])
        )
        stack.enter_context(mock.patch.object(build_desktop, "DAEMON_EXE", exe))

    def test_refresh_runs_before_pyinstaller(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "dist" / "personal-agent" / "personal-agent.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fake")
            calls: list[list[str]] = []

            def fake_run(command: list[str], cwd: Path, *, env=None) -> int:
                calls.append(list(command))
                return 0

            with ExitStack() as stack:
                self._patch_build_backend(stack, exe)
                stack.enter_context(redirect_stdout(io.StringIO()))
                code = build_desktop._build_daemon(run=fake_run)

        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2, calls)
        refresh, pyinstaller = calls
        self.assertEqual(refresh[:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("--no-deps", refresh)
        self.assertEqual(refresh[-2:], ["-e", str(build_desktop.CLI_ROOT)])
        self.assertEqual(pyinstaller[:3], [sys.executable, "-m", "PyInstaller"])

    def test_pip_failure_aborts_before_pyinstaller(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "dist" / "personal-agent" / "personal-agent.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fake")
            calls: list[list[str]] = []
            stderr = io.StringIO()

            def fake_run(command: list[str], cwd: Path, *, env=None) -> int:
                calls.append(list(command))
                return 1 if "pip" in command else 0

            with ExitStack() as stack:
                self._patch_build_backend(stack, exe)
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(stderr))
                code = build_desktop._build_daemon(run=fake_run)

        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("pip", calls[0])
        self.assertIn("元数据", stderr.getvalue())
        self.assertTrue(
            all("PyInstaller" not in part for part in calls[0]),
            "pip 失败后不得再启动 PyInstaller",
        )

    def test_skip_exe_plan_does_not_claim_refresh(self) -> None:
        plan = "\n".join(build_desktop.plan(["--skip-exe"]))
        self.assertNotIn("刷新 personal-agent-cli", plan)
        self.assertIn("不刷新包元数据", plan)

    def test_install_only_plan_does_not_claim_refresh(self) -> None:
        plan = "\n".join(build_desktop.plan(["--install-only"]))
        self.assertNotIn("刷新 personal-agent-cli", plan)
        self.assertIn("不刷新包元数据", plan)

    def test_normal_plan_claims_refresh(self) -> None:
        plan = "\n".join(build_desktop.plan([]))
        self.assertIn("刷新 personal-agent-cli editable 元数据", plan)

    def test_skip_exe_main_never_reaches_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "personal-agent.exe"
            exe.write_bytes(b"fake")
            calls: list[tuple[list[str], Path]] = []

            def fake_run(command: list[str], cwd: Path, *, env=None) -> int:
                calls.append((list(command), cwd))
                return 0

            with ExitStack() as stack:
                stack.enter_context(mock.patch.object(build_desktop, "DAEMON_EXE", exe))
                stack.enter_context(
                    mock.patch.object(build_desktop, "_build_daemon", side_effect=AssertionError)
                )
                stack.enter_context(
                    mock.patch.object(
                        build_desktop,
                        "refresh_package_metadata",
                        side_effect=AssertionError("skip-exe must not refresh"),
                    )
                )
                stack.enter_context(
                    mock.patch.object(build_desktop, "_run", side_effect=fake_run)
                )
                stack.enter_context(
                    mock.patch.object(build_desktop, "_copy_tree", return_value=0)
                )
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(io.StringIO()))
                code = build_desktop.main(["--skip-exe", "--skip-npm"])

        self.assertEqual(code, 0)
        self.assertEqual(calls[0][1], build_desktop.WEB_DIR)
        self.assertIn("build", calls[0][0])

    def test_install_only_main_never_reaches_refresh(self) -> None:
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(
                    build_desktop,
                    "refresh_package_metadata",
                    side_effect=AssertionError("install-only must not refresh"),
                )
            )
            stack.enter_context(
                mock.patch.object(build_desktop, "_collect_installers", return_value=1)
            )
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            code = build_desktop.main(["--install-only"])

        self.assertEqual(code, 0)


class VersionConsistencyTests(unittest.TestCase):
    def test_pyproject_version_matches_agent_version(self) -> None:
        agent = importlib.import_module("agent")
        self.assertEqual(agent.__version__, _pyproject_version())

    def test_frozen_or_editable_pkg_info_tracks_single_source(self) -> None:
        expected = _pyproject_version()
        metadata_files = _package_metadata_files()
        if not metadata_files:
            self.skipTest("本机没有可检查的 PKG-INFO/METADATA")
        for path in metadata_files:
            version, requirements = build_desktop._read_pkg_info(path)
            with self.subTest(path=str(path)):
                self.assertEqual(version, expected, f"{path} 的版本未跟随 pyproject.toml")
                self.assertTrue(
                    any(
                        item.split(";")[0].strip().lower().startswith("uvicorn[standard]")
                        for item in requirements
                    ),
                    f"{path} 缺少 Requires-Dist: uvicorn[standard]",
                )

    def test_daemon_health_version_comes_from_package_metadata(self) -> None:
        from daemon import server

        self.assertEqual(server.DAEMON_VERSION, server._package_version())
        with mock.patch(
            "importlib.metadata.version", return_value="9.9.9"
        ) as version:
            self.assertEqual(server._package_version(), "9.9.9")
            version.assert_called_once_with("personal-agent-cli")
        with mock.patch("importlib.metadata.version", side_effect=Exception("broken")):
            self.assertEqual(server._package_version(), "0.0.0")

    def test_daemon_health_endpoint_reports_daemon_version(self) -> None:
        from daemon import server

        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            app = server.create_app(
                {"data_dir": data_dir, "web_dir": data_dir / "missing-web"}
            )
            # 先在 with 里关掉 client（停掉 lifespan 的后台循环），再让临时目录被清理：
            # 后台 tick 的 SQLite 连接会在 Windows 上把 events.db 锁住，
            # 原写法在 with 块结束时临时目录先被删，慢机器上偶发 WinError 32。
            with TestClient(app) as client:
                response = client.get(
                    "/api/health",
                    headers={"x-pa-token": app.state.daemon.token},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["version"], server.DAEMON_VERSION)
        self.assertTrue(response.json()["version"])


class FrozenArchiveVerificationTests(unittest.TestCase):
    def test_complete_archive_passes_and_notes_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertTrue(report["ok"], report["issues"])
        self.assertEqual(
            report["note"], build_desktop.FROZEN_ARCHIVE_INSPECTION_NOTE
        )
        self.assertIn("not an installed end-to-end", report["note"])
        self.assertTrue(all(check["ok"] for check in report["checks"].values()))

    def test_missing_cdp_helper_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            (archive / "_internal" / "tools" / "cdp_pipe_proxy.mjs").unlink()
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["cdpHelper"]["ok"])

    def test_missing_ooxml_module_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            (archive / "_internal" / "tools" / "ooxml_tool.pyc").unlink()
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["ooxmlSafety"]["ok"])

    def test_missing_ooxml_symbol_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            (archive / "_internal" / "tools" / "ooxml_tool.pyc").write_bytes(
                b"_verify_output_parent link_rejected"
            )
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["ooxmlSafety"]["ok"])

    def test_missing_websockets_package_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            (archive / "_internal" / "websockets" / "__init__.pyc").unlink()
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["websocketsPackage"]["ok"])

    def test_missing_daemon_entry_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(Path(temp) / "personal-agent", version="1.2.3")
            (archive / "_internal" / "daemon" / "server.pyc").unlink()
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="1.2.3"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["daemonEntry"]["ok"])

    def test_metadata_version_mismatch_and_missing_extra_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            archive = _write_archive(
                Path(temp) / "personal-agent",
                version="1.2.3",
                requirement="uvicorn>=0.30,<1.0",
            )
            report = build_desktop.verify_frozen_archive(
                archive, expected_version="2.0.0"
            )
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["packageMetadataVersion"]["ok"])
        self.assertFalse(report["checks"]["packageMetadataUvicornStandard"]["ok"])

    def test_archive_inspection_is_not_installed_e2e(self) -> None:
        self.assertEqual(
            build_desktop.FROZEN_ARCHIVE_INSPECTION_NOTE,
            "archive inspection only; not an installed end-to-end execution",
        )
        self.assertTrue(hasattr(build_desktop, "verify_frozen_archive"))

    def test_real_desktop_archive_when_present(self) -> None:
        archive = build_desktop.DAEMON_INSTALL_DIR
        if not (archive / "personal-agent.exe").is_file():
            self.skipTest("本机没有桌面端冻结产物（只有 CLI 产物或未构建）")
        report = build_desktop.verify_frozen_archive(
            archive, expected_version=_pyproject_version()
        )
        self.assertTrue(report["ok"], report["issues"])


if __name__ == "__main__":
    unittest.main()
