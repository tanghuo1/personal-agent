"""build_desktop.py 的冻结产物自检与版本元数据读取（从主脚本拆出）。

只依赖标准库；由 :mod:`build_desktop` 导入并 re-export，保持原公开/私有
导入路径不变。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import types
from email.parser import Parser
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = PROJECT_ROOT / "cli"
DAEMON_DIRNAME = "personal-agent"


#: 冻结产物检查只读取磁盘上的文件，不启动安装后的 daemon，也不做联网冒烟。
#: 验收/发布记录引用本检查时必须同时说明它不是已安装端到端（E2E）测试。
FROZEN_ARCHIVE_INSPECTION_NOTE = (
    "archive inspection only; not an installed end-to-end execution"
)


def _read_pkg_info(path: Path) -> tuple[str | None, list[str]]:
    """读取 PKG-INFO / METADATA 的版本与 Requires-Dist 列表。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, []
    message = Parser().parsestr(text)
    version = (message.get("Version") or "").strip() or None
    requirements = [
        value.strip()
        for value in (message.get_all("Requires-Dist") or [])
        if value.strip()
    ]
    return version, requirements


def _find_frozen_pkg_info(install_dir: Path) -> tuple[Path | None, str | None, list[str]]:
    """定位 onedir 里随包的包元数据（egg-info 或 dist-info）。"""
    internal = install_dir / "_internal"
    candidates = [
        *sorted(internal.glob("personal_agent_cli*.egg-info/PKG-INFO")),
        *sorted(internal.glob("personal_agent_cli*.dist-info/METADATA")),
        *sorted(install_dir.glob("personal_agent_cli*.egg-info/PKG-INFO")),
        *sorted(install_dir.glob("personal_agent_cli*.dist-info/METADATA")),
    ]
    for candidate in candidates:
        if candidate.is_file():
            version, requirements = _read_pkg_info(candidate)
            return candidate, version, requirements
    return None, None, []


def _frozen_archive_modules(exe: Path) -> set[str] | None:
    """用 PyInstaller archive viewer 列出冻结 exe 的模块名。

    返回 None 表示 viewer 不可用或不是有效 PyInstaller 产物；调用方应退回
    文件级检查，避免把“无法证实”误判成“缺失”。
    """
    candidates = [
        Path(sys.executable).with_name("pyi-archive_viewer.exe"),
        Path(sys.executable).with_name("pyi-archive_viewer"),
    ]
    viewer = next((path for path in candidates if path.is_file()), None)
    if viewer is None:
        found = shutil.which("pyi-archive_viewer")
        viewer = Path(found) if found else None
    if viewer is None:
        return None
    try:
        completed = subprocess.run(
            [str(viewer), "-l", "-r", "-b", str(exe)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    names: set[str] = set()
    for line in completed.stdout.splitlines():
        name = line.strip()
        if not name or name.startswith(("Contents of", "Options in", "position,")):
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name):
            names.add(name)
    return names


def _frozen_module_symbols(exe: Path, module: str) -> set[str] | None:
    """返回冻结 PYZ 中某模块的 co_names 与字符串常量；无法读取时返回 None。"""
    try:
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
    except Exception:  # noqa: BLE001 - 自检降级为文件级检查
        return None
    temp_name: str | None = None
    try:
        archive = CArchiveReader(str(exe))
        pyz_names = [name for name in archive.toc if name.endswith(".pyz")]
        if not pyz_names:
            return None
        payload = archive.extract(pyz_names[0])
        with tempfile.NamedTemporaryFile(suffix=".pyz", delete=False) as handle:
            handle.write(payload)
            temp_name = handle.name
        pyz = ZlibArchiveReader(temp_name, check_pymagic=True)
        if module not in pyz.toc:
            return set()
        code = pyz.extract(module)
        symbols: set[str] = set()

        def walk(item: object) -> None:
            if not isinstance(item, types.CodeType):
                return
            symbols.update(item.co_names)
            for value in item.co_consts:
                if isinstance(value, str):
                    symbols.add(value)
                else:
                    walk(value)

        walk(code)
        return symbols
    except Exception:  # noqa: BLE001 - 产物损坏/版本差异由模块检查兜底
        return None
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def verify_frozen_archive(
    install_dir: Path, *, expected_version: str | None = None
) -> dict[str, Any]:
    """检查 PyInstaller onedir 产物是否具备 daemon 运行所需的关键文件。

    检查项（全部是文件级检查，见 :data:`FROZEN_ARCHIVE_INSPECTION_NOTE`）：

    - 入口 exe 存在；
    - 随包 ``personal-agent-cli`` 元数据的版本等于 ``cli/pyproject.toml``，
      且声明 ``uvicorn[standard]``（否则冻结包会缺 WebSocket 传输依赖）；
    - ``_internal/websockets`` 包被收集；
    - ``_internal/tools/cdp_pipe_proxy.mjs``（B11 CDP helper）随包分发；
    - ``_internal/daemon/server`` 模块与 exe 一起存在（daemon 入口）；
    - ``tools.ooxml_tool`` 模块与 ``_verify_output_parent``/``link_rejected``
      及 fail-closed 错误文案在冻结 PYZ 中存在。

    **这不是已安装 E2E**：只证明产物里有这些文件，不启动 daemon、不连接
    端口、不验证运行期导入。返回值可直接序列化为 JSON。
    """
    install = Path(install_dir)
    internal = install / "_internal"
    expected = expected_version if expected_version is not None else _pyproject()["version"]
    checks: dict[str, dict[str, Any]] = {}
    issues: list[str] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks[name] = {"ok": ok, "detail": detail}
        if not ok:
            issues.append(f"{name}: {detail}")

    exe = install / f"{DAEMON_DIRNAME}.exe"
    record(
        "entryExe",
        exe.is_file(),
        f"{exe} {'存在' if exe.is_file() else '缺失'}",
    )

    pkg_info, frozen_version, requirements = _find_frozen_pkg_info(install)
    if pkg_info is None:
        record("packageMetadata", False, "未找到 personal_agent_cli 的 egg-info/dist-info")
    else:
        version_ok = frozen_version == expected
        record(
            "packageMetadataVersion",
            version_ok,
            f"{pkg_info.name} 版本 {frozen_version!r}，pyproject 为 {expected!r}"
            if not version_ok
            else f"{pkg_info.name} 版本 {frozen_version}",
        )
        uvicorn = [
            requirement
            for requirement in requirements
            if requirement.split(";")[0].strip().lower().startswith("uvicorn")
        ]
        standard_ok = any(
            requirement.split(";")[0].strip().lower().startswith("uvicorn[standard]")
            for requirement in uvicorn
        )
        record(
            "packageMetadataUvicornStandard",
            standard_ok,
            f"Requires-Dist uvicorn[standard] {'存在' if standard_ok else '缺失'}"
            + (f"（实际：{', '.join(uvicorn)}）" if uvicorn and not standard_ok else ""),
        )

    archive_modules = _frozen_archive_modules(exe) if exe.is_file() else None

    websockets = internal / "websockets"
    websockets_ok = (
        websockets.is_dir()
        and any(item.is_file() for item in websockets.iterdir())
    ) or (archive_modules is not None and "websockets" in archive_modules)
    record(
        "websocketsPackage",
        websockets_ok,
        f"{websockets} {'存在' if websockets.is_dir() else '缺失'}"
        + (
            "；archive 模块 websockets 存在"
            if archive_modules is not None and "websockets" in archive_modules
            else ""
        ),
    )

    cdp_helper = internal / "tools" / "cdp_pipe_proxy.mjs"
    record(
        "cdpHelper",
        cdp_helper.is_file(),
        f"{cdp_helper} {'存在' if cdp_helper.is_file() else '缺失'}",
    )

    daemon_dir = internal / "daemon"
    daemon_files = [
        item
        for item in daemon_dir.glob("server.*")
        if item.suffix in {".py", ".pyc", ".pyz"} and item.is_file()
    ] if daemon_dir.is_dir() else []
    daemon_ok = bool(daemon_files) or (
        archive_modules is not None and "daemon.server" in archive_modules
    )
    record(
        "daemonEntry",
        daemon_ok,
        f"{daemon_dir}/server.{{py,pyc,pyz}} "
        f"{'存在' if daemon_files else '缺失'}"
        + (
            "；archive 模块 daemon.server 存在"
            if archive_modules is not None and "daemon.server" in archive_modules
            else ""
        )
        + "（daemon 只在 serve 分支延迟导入）",
    )

    ooxml_dir = internal / "tools"
    ooxml_files = [
        item
        for item in ooxml_dir.glob("ooxml_tool.*")
        if item.suffix in {".py", ".pyc"} and item.is_file()
    ] if ooxml_dir.is_dir() else []
    ooxml_module_ok = bool(ooxml_files) or (
        archive_modules is not None and "tools.ooxml_tool" in archive_modules
    )
    required_symbols = {
        "_verify_output_parent",
        "link_rejected",
        "输出父目录包含符号链接/联接点，拒绝写入",
    }
    symbols = _frozen_module_symbols(exe, "tools.ooxml_tool") if exe.is_file() else None
    if symbols is not None:
        # F9 拆分后一批 ooxml 安全符号与错误文案位于私有子模块（_ooxml_*），
        # 一起纳入检查（同一批必需符号，不放松要求）。
        for extra_module in (
            "tools._ooxml_base",
            "tools._ooxml_read",
            "tools._ooxml_write",
            "tools._ooxml_archive",
        ):
            extra_symbols = _frozen_module_symbols(exe, extra_module)
            if extra_symbols:
                symbols |= extra_symbols
    if symbols is None and ooxml_files:
        sibling_files = [
            item
            for item in ooxml_dir.glob("_ooxml_*.*")
            if item.suffix in {".py", ".pyc"} and item.is_file()
        ] if ooxml_dir.is_dir() else []
        raw = b"".join(item.read_bytes() for item in ooxml_files + sibling_files)
        symbols = {
            needle
            for needle in required_symbols
            if needle.encode("utf-8") in raw
        }
    missing = sorted(required_symbols - (symbols or set()))
    ooxml_ok = ooxml_module_ok and not missing
    record(
        "ooxmlSafety",
        ooxml_ok,
        (
            f"{ooxml_dir}/ooxml_tool.{{py,pyc}} "
            f"{'存在' if ooxml_files else '缺失'}"
            + (
                "；archive 模块 tools.ooxml_tool 存在"
                if archive_modules is not None and "tools.ooxml_tool" in archive_modules
                else ""
            )
            + (
                "；缺少符号：" + ", ".join(missing)
                if missing
                else "；_verify_output_parent/link_rejected/错误文案均存在"
            )
        ),
    )

    return {
        "installDir": str(install),
        "expectedVersion": expected,
        "ok": not issues,
        "issues": issues,
        "checks": checks,
        "note": FROZEN_ARCHIVE_INSPECTION_NOTE,
    }


def _pyproject() -> dict[str, str]:
    with (CLI_ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle).get("project") or {}
    return {"version": str(project.get("version") or "0.0.0")}


