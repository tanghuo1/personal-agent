"""Windows exe 打包脚本（规格 6.1 - 6.4）。

用法（在本仓库根目录执行）::

    .venv/Scripts/python.exe scripts/build_exe.py
    .venv/Scripts/python.exe scripts/build_exe.py --dry-run   # 只打印参数不构建

要点：

- 形态：onedir（目录分发），保留控制台窗口（CLI 是终端应用）。
- 入口：``main.py``。
- 版本与依赖：全部从 ``pyproject.toml`` 读取，脚本内不硬编码任何版本号，
  避免与 ``requirements.txt`` / ``pyproject.toml`` 不一致。
- 脚本只依赖标准库：PyInstaller 以子进程方式调用（``python -m PyInstaller``），
  因此不会把构建期依赖混进运行时 requirements。
- 数据外置：``.env``、记忆 JSON、日志都不打进 exe；打包态由
  ``agent.config`` 在 ``%APPDATA%\\personal-agent\\`` 下自动创建。
- 产物：``dist/personal-agent/personal-agent.exe``（``build/`` 与 ``dist/``
  已在 .gitignore 中，不入库）。
"""

from __future__ import annotations

import argparse
import importlib
import json
import pkgutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = PROJECT_ROOT / "pyproject.toml"
ENTRY_SCRIPT = PROJECT_ROOT / "main.py"

# 需要显式收集的包及其原因（PyInstaller 自带 hook 覆盖不到的那些）。
#  - openai / httpx / python-dotenv：PyInstaller 6.x 没有对应 hook，
#    SDK 内部大量使用动态导入与延迟导入，必须显式 hidden-imports。
#  - langgraph：contrib 只提供 langchain / langchain_core 的 hook，
#    langgraph 自身按字符串动态导入 checkpoint / prebuilt 等子模块。
#  - rich：虽有 contrib hook，仍显式收集以覆盖 rich.console / rich.markup
#    等动态引用。
#  - httpcore / h11 / anyio / certifi / idna / sniffio：httpx 的传递依赖，
#    由 httpx 动态引用。
HIDDEN_IMPORT_PACKAGES = (
    "openai",
    "httpx",
    "httpcore",
    "h11",
    "anyio",
    "certifi",
    "idna",
    "sniffio",
    "dotenv",
    "langgraph",
    "langchain_core",
    "rich",
)

# langgraph 的动态子模块（包扫描抓不到的命名空间包）。
EXTRA_HIDDEN_IMPORTS = (
    "langgraph.checkpoint",
    "langgraph.checkpoint.memory",
    "langgraph.checkpoint.sqlite",
    "langgraph.prebuilt",
    "langgraph.prebuilt.tool_node",
    "langgraph.graph",
    "langgraph.graph.state",
    "langgraph.pregel",
    "langchain_core.runnables",
    "langchain_core.tools",
    "langchain_core.messages",
)

# 排除用不到的大依赖，压缩产物体积。
EXCLUDED_MODULES = (
    "tkinter",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "PIL",
    "IPython",
    "jupyter",
    "notebook",
    "pytest",
    "hypothesis",
    "PyQt5",
    "PySide2",
    "wx",
    "pyglet",
    "setuptools",
    "pip",
)


def read_pyproject() -> dict[str, Any]:
    """读取 pyproject.toml 的项目元数据。

    返回：``tomllib`` 解析后的完整字典。
    异常：文件缺失或不是合法 TOML 时抛 OSError / tomllib.TOMLDecodeError。
    """
    if not PYPROJECT.is_file():
        raise OSError(f"未找到 {PYPROJECT}，无法读取版本与依赖")
    try:
        with PYPROJECT.open("rb") as handle:
            return tomllib.load(handle)
    except OSError as exc:
        raise OSError(f"读取 {PYPROJECT} 失败：{exc}") from exc


def project_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    """从 pyproject 元数据中取出名称、版本、依赖与可执行名。

    参数：meta 为 pyproject 解析结果。
    返回：含 name / version / dependencies / exe_name 的字典。
    """
    project = meta.get("project") or {}
    name = str(project.get("name") or "personal-agent-cli")
    version = str(project.get("version") or "0.0.0")
    dependencies = [str(item) for item in (project.get("dependencies") or [])]
    scripts = project.get("scripts") or {}
    # [project.scripts] 里的可执行名（personal-agent）作为 exe 名。
    exe_name = "personal-agent"
    for script_name in scripts:
        exe_name = str(script_name)
        break
    return {
        "name": name,
        "version": version,
        "dependencies": dependencies,
        "exe_name": exe_name,
    }


def _parse_version(value: str) -> tuple[int, ...]:
    """把版本串解析成数字元组（只取数字部分，忽略后缀）。"""
    parts: list[int] = []
    for chunk in value.strip().split("."):
        digits = "".join(char for char in chunk if char.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) if parts else (0,)


def _version_satisfies(installed: str, expected: str) -> bool:
    """按简单比较符校验版本是否满足声明（仅用标准库）。

    参数：installed 为已安装版本；expected 为声明的后缀（可能含多个约束）。
    返回：满足时返回 True；无法判断时返回 True（不阻塞构建）。
    """
    current = _parse_version(installed)
    for clause in expected.split(","):
        clause = clause.strip()
        if not clause:
            continue
        for operator in (">=", "<=", "==", "!=", ">", "<", "~="):
            if not clause.startswith(operator):
                continue
            target = _parse_version(clause[len(operator) :])
            if operator == ">=" and current < target:
                return False
            if operator == "<=" and current > target:
                return False
            if operator == ">" and current <= target:
                return False
            if operator == "<" and current >= target:
                return False
            if operator == "==" and current != target:
                return False
            if operator == "!=" and current == target:
                return False
            if operator == "~=" and current < target:
                return False
            break
    return True


def check_dependencies(dependencies: list[str]) -> list[str]:
    """校验已安装版本是否满足 pyproject 声明的依赖范围。

    参数：dependencies 为 pyproject 中的依赖声明列表。
    返回：告警信息列表（缺包或版本不符时给出可读提示）。
    """
    import importlib.metadata as metadata

    warnings: list[str] = []
    for requirement in dependencies:
        raw_name = requirement.split(";")[0].strip()
        name = raw_name.split("[")[0].strip()
        for separator in ("==", ">=", "<=", "~=", "!=", ">", "<"):
            name = name.split(separator)[0].strip()
        if not name:
            continue
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            warnings.append(f"缺少依赖 {name}（pyproject 要求 {requirement}）")
            continue
        expected = raw_name[len(name) :].strip()
        if expected and not _version_satisfies(installed, expected):
            warnings.append(
                f"依赖 {name} 版本不符：已安装 {installed}，pyproject 要求 {requirement}"
            )
    return warnings


def collect_submodules(package: str) -> list[str]:
    """收集包的子模块名（只用标准库 pkgutil，避免依赖构建期工具）。

    参数：package 为顶层包名。
    返回：模块名列表；包不可导入时返回空列表。
    """
    try:
        module = importlib.import_module(package)
    except Exception:  # noqa: BLE001 - 缺少可选依赖时跳过该包
        return []
    names = [package]
    paths = getattr(module, "__path__", None)
    if not paths:
        return names
    try:
        for info in pkgutil.walk_packages(paths, prefix=f"{package}."):
            names.append(info.name)
    except Exception:  # noqa: BLE001 - 扫描失败不阻塞打包
        pass
    return names


def collect_hidden_imports() -> list[str]:
    """收集需要显式下发的 hidden-imports。

    返回：模块名列表（已去重排序）。
    """
    modules: set[str] = set(EXTRA_HIDDEN_IMPORTS)
    for package in HIDDEN_IMPORT_PACKAGES:
        for module in collect_submodules(package):
            # 跳过第三方包自带的测试模块（sniffio._tests 等），无助于运行。
            if "._tests" in module or module.endswith("_test"):
                continue
            modules.add(module)
    return sorted(modules)


def write_version_file(version: str, target: Path) -> Path:
    """按 pyproject 版本生成 Windows 版本信息文件。

    参数：version 为 pyproject 中的版本号；target 为输出路径。
    返回：版本文件路径。
    """
    try:
        parts = [int(part) for part in version.split(".")[:4]]
    except ValueError:
        parts = []
    while len(parts) < 4:
        parts.append(0)
    file_version = tuple(parts)
    content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={file_version},
    prodvers={file_version},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '040904B0',
          [StringStruct('CompanyName', 'personal-agent'),
           StringStruct('FileDescription', 'personal-agent CLI'),
           StringStruct('FileVersion', '{version}'),
           StringStruct('InternalName', 'personal-agent'),
           StringStruct('OriginalFilename', 'personal-agent.exe'),
           StringStruct('ProductName', 'personal-agent'),
           StringStruct('ProductVersion', '{version}')])
      ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def build_command(
    meta: dict[str, Any], distpath: Path, workpath: Path, hidden: list[str]
) -> list[str]:
    """拼装 PyInstaller 参数。

    参数：meta 为项目元数据；distpath / workpath 为产物与中间目录；
          hidden 为 hidden-imports 列表。
    返回：参数列表。
    """
    version_file = write_version_file(meta["version"], workpath / "version_info.txt")
    args = [
        str(ENTRY_SCRIPT),
        "--name",
        meta["exe_name"],
        "--onedir",  # 目录分发：启动快（规格 6.1）
        "--console",  # 保留控制台窗口：CLI 是终端应用
        "--noconfirm",
        "--clean",
        "--distpath",
        str(distpath),
        "--workpath",
        str(workpath),
        "--specpath",
        str(workpath),
        "--paths",
        str(PROJECT_ROOT),
        "--version-file",
        str(version_file),
    ]
    for module in hidden:
        args.extend(["--hidden-import", module])
    for module in EXCLUDED_MODULES:
        args.extend(["--exclude-module", module])
    return args


def directory_size(path: Path) -> int:
    """统计目录占用字节数。

    参数：path 为目录或文件路径。
    返回：字节数；路径不存在时返回 0。
    """
    if path.is_file():
        return path.stat().st_size
    if not path.is_dir():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def main(argv: list[str] | None = None) -> int:
    """执行打包流程。

    参数：argv 为命令行参数（默认取 sys.argv[1:]）。
    返回：0 构建成功；1 构建失败。
    """
    parser = argparse.ArgumentParser(description="构建 personal-agent Windows exe")
    parser.add_argument("--dry-run", action="store_true", help="只打印参数不构建")
    parser.add_argument("--distpath", default="dist", help="产物目录（默认 dist）")
    parser.add_argument("--workpath", default="build", help="中间目录（默认 build）")
    parser.add_argument(
        "--skip-deps-check", action="store_true", help="跳过依赖版本校验"
    )
    args = parser.parse_args(argv)

    try:
        meta = project_metadata(read_pyproject())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"读取 pyproject.toml 失败：{exc}", file=sys.stderr)
        return 1

    if not args.skip_deps_check:
        for warning in check_dependencies(meta["dependencies"]):
            print(f"[依赖告警] {warning}", file=sys.stderr)

    distpath = (PROJECT_ROOT / args.distpath).resolve()
    workpath = (PROJECT_ROOT / args.workpath).resolve()

    hidden = collect_hidden_imports()
    command = build_command(meta, distpath, workpath, hidden)

    print("== 打包参数 ==")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"hidden-imports 数量：{len(hidden)}")
    print(f"exe 名称：{meta['exe_name']}｜入口：{ENTRY_SCRIPT.name}")
    print("形态：onedir（目录分发）｜控制台窗口：保留")
    if args.dry_run:
        print("== dry-run：不构建 ==")
        print(" ".join(command[:40]) + " ...")
        return 0

    # PyInstaller 以子进程方式调用（构建期依赖不进运行时 requirements）。
    build_cmd = [sys.executable, "-m", "PyInstaller", *command]
    print("== 开始构建 ==")
    try:
        completed = subprocess.run(build_cmd, cwd=str(PROJECT_ROOT), check=False)
    except OSError as exc:
        print(f"启动 PyInstaller 失败：{exc}", file=sys.stderr)
        return 1
    if completed.returncode != 0:
        print(f"PyInstaller 构建失败，退出码 {completed.returncode}", file=sys.stderr)
        return 1

    exe_path = distpath / meta["exe_name"] / f"{meta['exe_name']}.exe"
    if not exe_path.is_file():
        print(f"构建结束但未找到产物：{exe_path}", file=sys.stderr)
        return 1
    exe_size = directory_size(exe_path)
    total_size = directory_size(distpath / meta["exe_name"])
    print("== 构建结果 ==")
    print(f"exe：{exe_path}")
    print(f"exe 体积：{exe_size / 1024 / 1024:.1f} MB")
    print(f"分发目录体积：{total_size / 1024 / 1024:.1f} MB")
    print(f"版本：{meta['version']}（来自 pyproject.toml）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
