"""桌面端打包脚本（Electron 壳 + Windows 安装包）。只依赖标准库。

用法（仓库根目录执行）::

    .venv/Scripts/python.exe scripts/build_desktop.py            # 完整构建
    .venv/Scripts/python.exe scripts/build_desktop.py --dry-run  # 只打印计划
    .venv/Scripts/python.exe scripts/build_desktop.py --skip-exe     # 复用现有 daemon 产物
    .venv/Scripts/python.exe scripts/build_desktop.py --skip-npm     # 只做 daemon + web + 归集

流程（版本号全部取自 pyproject.toml / app/package.json，脚本不硬编码）：

1. PyInstaller：复用 :mod:`scripts.build_exe` 的全部逻辑（hidden-imports、
   版本文件、随包 skills/prompts），产出 ``dist/personal-agent/personal-agent.exe``。
2. Web UI：``desktop/dist``（Vite 产物，存在才复制）→ ``dist/personal-agent/web/``；
   daemon 按「web_dir → PERSONAL_AGENT_WEB_DIR → <data_dir>/web → <exe_dir>/web」
   解析静态目录，``<exe_dir>/web`` 即本步落点。
3. npm：在 ``app/`` 里 ``npm install`` + ``npm run build``（electron-builder，
   NSIS 配置在 app/package.json 的 build 段；它把 ``../dist/personal-agent``
   作为 extraResources 打进 ``resources/daemon/``）。
4. 归集：``app/release/`` 的安装包 → ``dist/installer/``。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = PROJECT_ROOT / "app"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
WEB_SRC = PROJECT_ROOT / "desktop" / "dist"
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


def _pyproject() -> dict[str, str]:
    with (PROJECT_ROOT / "pyproject.toml").open("rb") as handle:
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
    lines = [
        "== 桌面端构建计划 ==",
        f"工程根：{PROJECT_ROOT}",
        f"Python：{sys.executable}",
        f"npm：{npm}",
        f"版本：daemon {version}（pyproject.toml）｜壳 {meta['version']}（app/package.json）",
        "",
        "1. PyInstaller（复用 scripts/build_exe.py，cwd=" + str(PROJECT_ROOT) + "）",
        (
            f"   跳过（--skip-exe，复用 {DAEMON_EXE}）"
            if ns.skip_exe
            else f"   构建 → {DAEMON_EXE}（onedir，含 skills/ prompts/）"
        ),
        "",
        "2. Web UI 静态文件",
        (
            f"   复制 {WEB_SRC} → {WEB_DEST}"
            if has_web
            else f"   跳过（{WEB_SRC} 不存在；daemon 将返回占位页）"
        ),
        "",
        "3. Electron 壳（cwd=" + str(APP_DIR) + "）",
        (
            "   跳过（--skip-npm：不装依赖、不打安装包）"
            if ns.skip_npm
            else f"   {npm} install --no-audit --no-fund\n"
            f"   {npm} run build  # electron-builder --win nsis → {RELEASE_DIR}"
        ),
        f"   extraResources：{DAEMON_INSTALL_DIR} → resources/daemon/",
        "",
        "4. 归集安装包",
        (
            "   跳过（--skip-npm）"
            if ns.skip_npm
            else f"   {RELEASE_DIR}/*.exe → {INSTALLER_DEST}/"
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
    return parser.parse_args(argv)


def _build_daemon() -> int:
    """复用 scripts/build_exe.py 的元数据 / hidden-imports / 命令拼装来跑 PyInstaller。

    直接调用 :func:`build_exe.main` 会漏掉 daemon 的运行期依赖：``main.py``
    只在 ``serve`` 分支里延迟导入 ``daemon.server``，PyInstaller 静态分析看不到
    uvicorn / starlette / websockets。这里在 build_exe 的收集结果上追加它们，
    再走同一套 ``build_command`` / ``copy_data_dirs``。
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

    code = _run([sys.executable, "-m", "PyInstaller", *command], PROJECT_ROOT)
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

    # 2. Web UI → daemon 静态目录
    print("== 步骤 2：Web UI ==")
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
        if _run(_npm("run", "build"), APP_DIR) != 0:
            print("npm run build（electron-builder）失败", file=sys.stderr)
            return 1

        # 4. 安装包归集
        print("== 步骤 4：归集安装包 ==")
        installers = sorted(RELEASE_DIR.glob("*.exe")) if RELEASE_DIR.is_dir() else []
        if not installers:
            print(f"未找到安装包：{RELEASE_DIR}/*.exe", file=sys.stderr)
            return 1
        INSTALLER_DEST.mkdir(parents=True, exist_ok=True)
        for installer in installers:
            shutil.copy2(installer, INSTALLER_DEST / installer.name)
            print(f"{installer} → {INSTALLER_DEST / installer.name}")

    print("== 桌面端构建完成 ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())