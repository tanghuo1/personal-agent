"""桌面端打包脚本（Electron 壳 + Windows 安装包）。只依赖标准库。

用法（仓库根目录执行）::

    .venv/Scripts/python.exe scripts/build_desktop.py            # 完整构建
    .venv/Scripts/python.exe scripts/build_desktop.py --dry-run  # 只打印计划
    .venv/Scripts/python.exe scripts/build_desktop.py --skip-exe     # 复用现有 daemon 产物
    .venv/Scripts/python.exe scripts/build_desktop.py --skip-npm     # 只做 daemon + web + 归集

流程（版本号取自 cli/pyproject.toml / desktop/app/package.json）：

1. PyInstaller：复用 :mod:`scripts.build_exe` 的全部逻辑（hidden-imports、
   版本文件、随包 skills/prompts），产出 ``dist/personal-agent/personal-agent.exe``。
2. Web UI：``desktop/web/dist``（Vite 产物，存在才复制）→ ``dist/personal-agent/web/``；
   daemon 按「web_dir → PERSONAL_AGENT_WEB_DIR → <data_dir>/web → <exe_dir>/web」
   解析静态目录，``<exe_dir>/web`` 即本步落点。
3. npm：在 ``desktop/app/`` 里 ``npm install`` + ``npm run build``（electron-builder，
   NSIS 配置在 desktop/app/package.json 的 build 段；它把 ``../dist/personal-agent``
   作为 extraResources 打进 ``resources/daemon/``）。
4. 归集：``desktop/app/release/`` 的安装包、``*.blockmap`` 与更新清单 ``latest.yml``
   → ``dist/installer/``。``latest.yml`` 由 electron-builder 依据 build.publish
   （GitHub provider）生成，CI 会把它和安装包一起上传到 Release。
"""

from __future__ import annotations

import argparse
import json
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
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = PROJECT_ROOT / "cli"
APP_DIR = PROJECT_ROOT / "desktop" / "app"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
WEB_DIR = PROJECT_ROOT / "desktop" / "web"
WEB_SRC = WEB_DIR / "dist"
DIST_ROOT = PROJECT_ROOT / "dist"
RELEASE_DIR = APP_DIR / "release"

# 与 scripts/build_exe.py 的产物约定一致（onedir + exe 名 personal-agent）。
DAEMON_DIRNAME = "personal-agent"
DAEMON_INSTALL_DIR = DIST_ROOT / DAEMON_DIRNAME
DAEMON_EXE = DAEMON_INSTALL_DIR / f"{DAEMON_DIRNAME}.exe"
WEB_DEST = DAEMON_INSTALL_DIR / "web"
INSTALLER_DEST = DIST_ROOT / "installer"

# daemon 只在 ``serve`` 分支延迟导入，PyInstaller 静态分析看不到；整包子模块
# 收集（含 uvicorn 的 loops/protocols/lifespan 自动探测模块）。包不存在时
# collect_submodules 返回空列表，不会让构建失败。
DAEMON_HIDDEN_PACKAGES = ("daemon", "uvicorn", "starlette", "websockets")

# electron-builder 配置（环境变量决定是否签名；见 desktop/app/electron-builder.config.cjs）。
EB_CONFIG = APP_DIR / "electron-builder.config.cjs"
# 安装包目标：NSIS 安装器 + 便携版；两者 artifactName 都带 ${version}。
EB_TARGETS = ("nsis", "portable")
INSTALLER_SUFFIXES = (".exe", ".blockmap")
# electron-updater 的更新清单：electron-builder 在 app/release 里生成
# latest.yml（含 version / path / sha512）以及对应 .blockmap。两者必须和安装包
# 一起上传到 GitHub Release，客户端才能发现新版本、做差量下载。
UPDATE_MANIFEST = "latest.yml"
COLLECT_SUFFIXES = (*INSTALLER_SUFFIXES, ".yml")

# 签名相关环境变量（存在即尝试签名；缺失时仍能构建未签名产物）。
SIGN_ENV_PFX = ("CSC_LINK", "WIN_CSC_LINK")
SIGN_ENV_PASSWORD = ("CSC_KEY_PASSWORD", "WIN_CSC_KEY_PASSWORD")
SIGN_ENV_AZURE = {
    "endpoint": ("PA_AZURE_ENDPOINT", "AZURE_CODE_SIGNING_ENDPOINT"),
    "certificateProfileName": (
        "PA_AZURE_CERTIFICATE_PROFILE",
        "AZURE_CERTIFICATE_PROFILE_NAME",
    ),
    "codeSigningAccountName": (
        "PA_AZURE_CODE_SIGNING_ACCOUNT",
        "AZURE_CODE_SIGNING_ACCOUNT_NAME",
    ),
}


def _env_first(*names: str) -> str:
    """返回第一个非空环境变量值（去掉首尾空白）。"""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def signing_status() -> tuple[str, list[str]]:
    """判定本次构建是否签名。

    返回：``(mode, warnings)``，mode ∈ ``{"signtool", "azure", "unsigned"}``。
    只描述、不抛错 —— 缺凭据时构建未签名产物，并在控制台明确告警。
    """
    warnings: list[str] = []
    if _env_first(*SIGN_ENV_PFX):
        if not _env_first(*SIGN_ENV_PASSWORD):
            warnings.append(
                f"已设置 {SIGN_ENV_PFX[0]} 但缺少 {SIGN_ENV_PASSWORD[0]}；"
                "带密码的证书会导致 signtool 失败。"
            )
        return "signtool", warnings

    azure = {key: _env_first(*names) for key, names in SIGN_ENV_AZURE.items()}
    given = [key for key, value in azure.items() if value]
    if given:
        missing = [key for key, value in azure.items() if not value]
        if missing:
            warnings.append(
                "Azure Trusted Signing 参数不完整（缺少 "
                + "、".join(missing)
                + "）；本次按未签名构建。"
            )
            return "unsigned", warnings
        if not (_env_first("AZURE_TENANT_ID") and _env_first("AZURE_CLIENT_ID")):
            warnings.append(
                "Azure Trusted Signing 参数齐全，但缺少 AZURE_TENANT_ID / "
                "AZURE_CLIENT_ID 认证变量。"
            )
        return "azure", warnings

    warnings.append(
        "未发现签名凭据（CSC_LINK / CSC_KEY_PASSWORD 或 Azure Trusted Signing "
        "变量），构建未签名产物。"
    )
    return "unsigned", warnings


def _run(command: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> int:
    """执行子进程并实时透传输出；返回退出码（启动失败也返回非 0）。"""
    print(f"$ {' '.join(command)}   (cwd={cwd})", flush=True)
    try:
        completed = subprocess.run(command, cwd=str(cwd), env=env, check=False)
    except OSError as exc:
        print(f"启动命令失败：{exc}", file=sys.stderr)
        return 1
    return int(completed.returncode)


def _copy_tree(source: Path, dest: Path) -> int:
    """覆盖式复制目录；返回复制后的文件数（源不存在时返回 0）。"""
    if not source.is_dir():
        return 0
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(source, dest)
    return sum(1 for item in dest.rglob("*") if item.is_file())


def metadata_refresh_command() -> list[str]:
    """返回刷新 editable 安装元数据的 pip 命令。

    PyInstaller 的 onedir 产物会把 ``personal_agent_cli.egg-info/PKG-INFO``
    原样收进 ``_internal/``；editable 元数据不刷新时，冻结包里的版本和
    ``Requires-Dist`` 会停留在上次安装的状态。构建前重装本仓库即可让
    PKG-INFO 与 ``cli/pyproject.toml`` 一致，且 ``--no-deps`` 不联网升级依赖。
    """
    return [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-deps",
        "-e",
        str(CLI_ROOT),
    ]


def refresh_package_metadata(run: Callable[..., int] = _run) -> int:
    """在 PyInstaller 之前刷新 ``personal-agent-cli`` 的 editable 元数据。

    参数 ``run`` 仅用于测试注入（默认 :func:`_run`）。
    返回 pip 退出码；非 0 时调用方必须终止构建，不能带着旧 PKG-INFO 打包。
    """
    return run(metadata_refresh_command(), CLI_ROOT)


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
    if symbols is None and ooxml_files:
        raw = b"".join(item.read_bytes() for item in ooxml_files)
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


def _app_meta() -> dict[str, str]:
    data = json.loads((APP_DIR / "package.json").read_text(encoding="utf-8"))
    return {
        "name": str(data.get("name") or "personal-agent-desktop"),
        "version": str(data.get("version") or "0.0.0"),
        "product_name": str(data.get("productName") or "Personal Agent"),
    }


def _npm_command() -> list[str]:
    """解析 npm 调用方式。

    Windows 上 ``npm`` 是 ``npm.cmd``，CreateProcess 不能直接执行，必须经
    ``cmd.exe /d /c``。``PERSONAL_AGENT_NPM`` 可指向自定义可执行。
    """
    override = os.environ.get("PERSONAL_AGENT_NPM", "").strip()
    if override:
        return [override]
    npm = shutil.which("npm")
    if not npm:
        return ["npm"]
    if os.name == "nt" and Path(npm).suffix.lower() in {".cmd", ".bat"}:
        comspec = os.environ.get("COMSPEC", "").strip() or "cmd.exe"
        return [comspec, "/d", "/c", npm]
    return [npm]


def _npm(*args: str) -> list[str]:
    return [*_npm_command(), *args]


def plan(argv: list[str] | None = None) -> list[str]:
    """返回人读的构建计划（dry-run 与正式构建开头都会打印）。"""
    ns = _parse_args(argv)
    meta = _app_meta()
    version = _pyproject()["version"]
    has_web = WEB_SRC.is_dir()
    npm = "npm" if os.environ.get("PERSONAL_AGENT_NPM") is None else os.environ["PERSONAL_AGENT_NPM"]
    sign_mode, sign_warnings = signing_status()
    sign_line = {
        "signtool": "签名：signtool（CSC_LINK / CSC_KEY_PASSWORD）",
        "azure": "签名：Azure Trusted Signing",
        "unsigned": "签名：无 —— 构建未签名产物",
    }[sign_mode]
    targets = " ".join(EB_TARGETS)

    if ns.install_only:
        exe_plan = "   跳过（--install-only：不刷新包元数据、不跑 PyInstaller）"
        web_plan = "   跳过（--install-only）"
        npm_plan = "   跳过（--install-only：只归集已有安装包）"
    elif ns.skip_exe:
        exe_plan = (
            f"   跳过（--skip-exe，复用 {DAEMON_EXE}；不刷新包元数据）"
        )
        web_plan = (
            f"   构建 {WEB_DIR}（npm run build）并复制 {WEB_SRC} → {WEB_DEST}"
            if has_web
            else f"   跳过（{WEB_SRC} 不存在；daemon 将返回占位页）"
        )
        npm_plan = (
            "   跳过（--skip-npm：不装依赖、不打安装包）"
            if ns.skip_npm
            else f"   {npm} install --no-audit --no-fund\n"
            f"   {npm} run build  # electron-builder --win {targets} "
            f"-c {EB_CONFIG.name} → {RELEASE_DIR}"
        )
    else:
        exe_plan = (
            "   刷新 personal-agent-cli editable 元数据（pip install --no-deps -e cli）\n"
            f"   构建 → {DAEMON_EXE}（onedir，含 skills/ prompts/）"
        )
        web_plan = (
            f"   构建 {WEB_DIR}（npm run build）并复制 {WEB_SRC} → {WEB_DEST}"
            if has_web
            else f"   跳过（{WEB_SRC} 不存在；daemon 将返回占位页）"
        )
        npm_plan = (
            "   跳过（--skip-npm：不装依赖、不打安装包）"
            if ns.skip_npm
            else f"   {npm} install --no-audit --no-fund\n"
            f"   {npm} run build  # electron-builder --win {targets} "
            f"-c {EB_CONFIG.name} → {RELEASE_DIR}"
        )

    lines = [
        "== 桌面端构建计划 ==",
        f"工程根：{PROJECT_ROOT}",
        f"Python：{sys.executable}",
        f"npm：{npm}",
        f"版本：daemon {version}（cli/pyproject.toml）｜壳 {meta['version']}（desktop/app/package.json）",
        sign_line,
        *[f"   警告：{warning}" for warning in sign_warnings],
        "",
        "1. PyInstaller（复用 scripts/build_exe.py，cwd=" + str(CLI_ROOT) + "）",
        exe_plan,
        "",
        "2. Web UI 静态文件",
        web_plan,
        "",
        "3. Electron 壳（cwd=" + str(APP_DIR) + "）",
        npm_plan,
        f"   签名配置：{EB_CONFIG.name}（环境变量驱动；无凭据时未签名）",
        f"   extraResources：{DAEMON_INSTALL_DIR} → resources/daemon/",
        "",
        "4. 归集安装包（名称含版本）与更新清单",
        (
            f"   从 {RELEASE_DIR} 归集本版本安装包、*.blockmap 与 {UPDATE_MANIFEST} → {INSTALLER_DEST}"
            if ns.install_only
            else "   跳过（--skip-npm）"
            if ns.skip_npm
            else f"   {RELEASE_DIR}/PersonalAgent-Setup-{meta['version']}.exe → {INSTALLER_DEST}/\n"
            f"   {RELEASE_DIR}/PersonalAgent-Portable-{meta['version']}.exe → {INSTALLER_DEST}/\n"
            f"   {RELEASE_DIR}/PersonalAgent-Setup-{meta['version']}.exe.blockmap → {INSTALLER_DEST}/\n"
            f"   {RELEASE_DIR}/{UPDATE_MANIFEST} → {INSTALLER_DEST}/"
            "（electron-updater 更新清单，缺失即报错）"
        ),
        "",
    ]
    return lines


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="构建 Personal Agent 桌面端（Electron 壳 + NSIS 安装包）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不构建")
    parser.add_argument(
        "--skip-exe", action="store_true", help="跳过 PyInstaller，复用 dist/personal-agent"
    )
    parser.add_argument(
        "--skip-npm", action="store_true", help="跳过 npm install 与 electron-builder"
    )
    parser.add_argument(
        "--install-only",
        action="store_true",
        help="跳过 PyInstaller、Web UI 与 npm，只把 app/release 的产物归集到 dist/installer",
    )
    return parser.parse_args(argv)


def _build_daemon(run: Callable[..., int] = _run) -> int:
    """复用 scripts/build_exe.py 的元数据 / hidden-imports / 命令拼装来跑 PyInstaller。

    直接调用 :func:`build_exe.main` 会漏掉 daemon 的运行期依赖：``main.py``
    只在 ``serve`` 分支里延迟导入 ``daemon.server``，PyInstaller 静态分析看不到
    uvicorn / starlette / websockets。这里在 build_exe 的收集结果上追加它们，
    再走同一套 ``build_command`` / ``copy_data_dirs``。

    顺序固定为「刷新 editable 元数据 → PyInstaller」：pip 失败立即返回，
    绝不拿旧 PKG-INFO 继续打包。``run`` 仅用于测试注入。
    """
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import build_exe  # 延迟导入：dry-run 不需要

    meta = build_exe.project_metadata(build_exe.read_pyproject())
    hidden = set(build_exe.collect_hidden_imports())
    for package in DAEMON_HIDDEN_PACKAGES:
        hidden.update(build_exe.collect_submodules(package))
    hidden = sorted(hidden)

    distpath = DIST_ROOT.resolve()
    workpath = (PROJECT_ROOT / "build").resolve()
    command = build_exe.build_command(meta, distpath, workpath, hidden)
    print(f"hidden-imports：{len(hidden)}（含 daemon 运行期依赖）")

    code = refresh_package_metadata(run)
    if code != 0:
        print("刷新 personal-agent-cli 包元数据失败，终止构建", file=sys.stderr)
        return code

    code = run([sys.executable, "-m", "PyInstaller", *command], CLI_ROOT)
    if code != 0:
        return code
    if not DAEMON_EXE.is_file():
        print(f"PyInstaller 结束但未找到产物：{DAEMON_EXE}", file=sys.stderr)
        return 1
    try:
        build_exe.copy_data_dirs(DAEMON_INSTALL_DIR)
    except OSError as exc:
        print(f"复制随包资源失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _collect_installers(version: str) -> int:
    """把 app/release 里的安装器/便携版/更新清单复制到 dist/installer。

    收：本版本 ``*{version}*.exe``、对应 ``*.blockmap``，以及 ``latest.yml``
    （electron-updater 的版本清单，文件名不带版本号）。历史版本产物跳过。
    返回归集的文件数；0 表示未找到（调用方判定失败）。``latest.yml`` 缺失时
    会额外打印明确提示 —— CI 的 Release 上传与客户端更新都依赖它。
    """
    if not RELEASE_DIR.is_dir():
        print(f"未找到 release 目录：{RELEASE_DIR}", file=sys.stderr)
        return 0
    INSTALLER_DEST.mkdir(parents=True, exist_ok=True)
    copied = 0
    for artifact in sorted(RELEASE_DIR.iterdir()):
        if not artifact.is_file():
            continue
        if artifact.name == UPDATE_MANIFEST:
            # latest.yml 不带版本号：(electron-builder) 刚为本版本生成，直接归集。
            pass
        elif artifact.suffix.lower() not in COLLECT_SUFFIXES:
            continue
        elif version not in artifact.name:
            print(f"跳过非本版本产物：{artifact.name}")
            continue
        destination = INSTALLER_DEST / artifact.name
        shutil.copy2(artifact, destination)
        print(f"{artifact} → {destination}")
        copied += 1
    manifest = INSTALLER_DEST / UPDATE_MANIFEST
    if not manifest.is_file():
        print(
            f"缺少更新清单 {UPDATE_MANIFEST}（应在 {RELEASE_DIR}）。"
            "检查 desktop/app/package.json 的 build.publish 是否配置为 github —— "
            "electron-builder 只有配置 publish 时才会生成 latest.yml。",
            file=sys.stderr,
        )
    return copied


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    for line in plan(argv):
        print(line)
    if args.dry_run:
        print("== dry-run：未执行任何构建 ==")
        return 0

    if not (APP_DIR / "package.json").is_file():
        print(f"缺少 {APP_DIR / 'package.json'}", file=sys.stderr)
        return 1

    version = _app_meta()["version"]
    sign_mode, sign_warnings = signing_status()
    for warning in sign_warnings:
        print(f"警告：{warning}", file=sys.stderr)
    print(f"签名模式：{sign_mode}")

    if args.install_only:
        print("== 只归集：跳过 PyInstaller / Web UI / npm ==")
        if _collect_installers(version) == 0:
            print(f"未找到本版本产物（{version}）：{RELEASE_DIR}", file=sys.stderr)
            return 1
        print("== 桌面端构建完成 ==")
        return 0

    # 1. PyInstaller
    if args.skip_exe:
        print(f"== 步骤 1：跳过 PyInstaller，复用 {DAEMON_EXE}")
        if not DAEMON_EXE.is_file():
            print(f"--skip-exe 但产物不存在：{DAEMON_EXE}", file=sys.stderr)
            return 1
    else:
        print("== 步骤 1：PyInstaller ==")
        code = _build_daemon()
        if code != 0:
            print(f"PyInstaller 失败（退出码 {code}）", file=sys.stderr)
            return 1
        # 冻结产物自检：只查文件，不是已安装 E2E（见 FROZEN_ARCHIVE_INSPECTION_NOTE）。
        report = verify_frozen_archive(
            DAEMON_INSTALL_DIR, expected_version=_pyproject()["version"]
        )
        print(f"冻结产物自检（{report['note']}）：{'通过' if report['ok'] else '失败'}")
        for name, check in report["checks"].items():
            print(f"   {'OK' if check['ok'] else 'FAIL'} {name}：{check['detail']}")
        if not report["ok"]:
            for issue in report["issues"]:
                print(f"冻结产物自检失败：{issue}", file=sys.stderr)
            return 1

    # 2. Web UI → daemon 静态目录。先强制重建，避免把旧 dist 打进安装包。
    print("== 步骤 2：Web UI ==")
    if _run(_npm("run", "build"), WEB_DIR) != 0:
        print("Web UI 构建失败（npm run build）", file=sys.stderr)
        return 1
    copied = _copy_tree(WEB_SRC, WEB_DEST)
    print(
        f"复制 {copied} 个文件 → {WEB_DEST}"
        if copied
        else f"{WEB_SRC} 不存在，跳过（daemon 返回占位页）"
    )

    # 3. npm install + electron-builder
    if args.skip_npm:
        print("== 步骤 3：跳过 npm（--skip-npm）")
    else:
        print("== 步骤 3：npm ==")
        if _run(_npm("install", "--no-audit", "--no-fund"), APP_DIR) != 0:
            print("npm install 失败", file=sys.stderr)
            return 1
        # 目标列表与签名配置都在 desktop/app/package.json + electron-builder.config.cjs 里，
        # 不再经由 npm 追加参数（避免与脚本内的 nsis portable 重复）。
        if _run(_npm("run", "build"), APP_DIR) != 0:
            print("npm run build（electron-builder）失败", file=sys.stderr)
            return 1

        # 4. 安装包 + 更新清单归集（安装器 + 便携版 + .blockmap + latest.yml）
        print("== 步骤 4：归集安装包与更新清单 ==")
        if _collect_installers(version) == 0:
            print(
                f"未找到本版本安装包（{version}）：{RELEASE_DIR}"
                f"/*.{{exe,blockmap}}",
                file=sys.stderr,
            )
            return 1
        manifest = INSTALLER_DEST / UPDATE_MANIFEST
        if not manifest.is_file():
            print(
                f"未生成 {manifest}：electron-updater 无法发现新版本。"
                "确认 desktop/app/package.json 里有 build.publish（github provider），"
                "且 electron-builder 未被 --publish never 之外的参数改动。",
                file=sys.stderr,
            )
            return 1

    print("== 桌面端构建完成 ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())