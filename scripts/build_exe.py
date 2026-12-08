"""Windows exe 打包脚本（规格 6.1 - 6.4）。

用法（在本仓库根目录执行；源码入口在 cli/）::

    .venv/Scripts/python.exe scripts/build_exe.py
    .venv/Scripts/python.exe scripts/build_exe.py --dry-run   # 只打印参数不构建

要点：

- 形态：onedir（目录分发），保留控制台窗口（CLI 是终端应用）。
- 入口：``main.py``。
- 版本与依赖：全部从 ``cli/pyproject.toml`` 读取，脚本内不硬编码任何版本号，
  避免与 ``requirements.txt`` / ``pyproject.toml`` 不一致。
- 脚本只依赖标准库：PyInstaller 以子进程方式调用（``python -m PyInstaller``），
  因此不会把构建期依赖混进运行时 requirements。
- 数据外置：``.env``、记忆 JSON、日志都不打进 exe；打包态由
  ``agent.config`` 在 ``%APPDATA%\\personal-agent\\`` 下自动创建。
- 动态依赖：``prompt_toolkit``（阶段 I-A 补全输入）与 ``mcp``（阶段 II MCP 客户端）
  都是运行期按需导入的第三方包，PyInstaller 静态分析看不到，必须显式收集；
  两者是否可收集一律由「已安装就收」判断，缺包时只告警不阻塞。
- 产物：``dist/personal-agent/personal-agent.exe``（``build/`` 与 ``dist/``
  已在 .gitignore 中，不入库）。
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import pkgutil
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
PYPROJECT = CLI_ROOT / "pyproject.toml"
ENTRY_SCRIPT = CLI_ROOT / "main.py"

# 随包分发的只读资源目录（仓库 → 安装目录）。
# 打包态 ``agent.config.PROJECT_ROOT`` 等于 exe 所在目录，``skills/`` 与
# ``prompts/`` 从安装目录读取，因此必须复制到 ``dist/personal-agent/`` 下，
# 否则 /skills、/prompts、/skill:<名> 在 exe 里都是空的。
# 只读资源：写操作（记忆、日志、.env）仍落在 ``%APPDATA%\\personal-agent``。
BUNDLED_DATA_DIRS = ("skills", "prompts")

# 需要显式收集的包及其原因（PyInstaller 自带 hook 覆盖不到的那些）。
#  - openai / httpx / python-dotenv：PyInstaller 6.x 没有对应 hook，
#    SDK 内部大量使用动态导入与延迟导入，必须显式 hidden-imports。
#  - langgraph：contrib 只提供 langchain / langchain_core 的 hook，
#    langgraph 自身按字符串动态导入 checkpoint / prebuilt 等子模块。
#  - rich：虽有 contrib hook，仍显式收集以覆盖 rich.console / rich.markup
#    等动态引用。
#  - httpcore / h11 / anyio / certifi / idna / sniffio：httpx 的传递依赖，
#    由 httpx 动态引用。
#  - prompt_toolkit：阶段 I-A 的 REPL 输入与斜杠命令补全（cli/completion.py）。
#    cli.app 是延迟导入，静态分析抓不到；内部按平台/后端再延迟导入
#    （output.vt100 / input.win32 / key_binding 等），必须整包子模块收集，
#    否则打包后 `PERSONAL_AGENT_INPUT=prompt` 会 ImportError 降级成裸 input()。
#  - wcwidth：prompt_toolkit 处理宽字符的传递依赖，动态导入。
#  - mcp：阶段 II 的 MCP 客户端（agent/mcp_bridge.py 用 importlib.import_module
#    按字符串加载，PyInstaller 完全看不到），整包子模块收集。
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
    "prompt_toolkit",
    "wcwidth",
    "mcp",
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
    # agent/mcp_bridge.py 里 importlib.import_module("...") 的字面量模块名。
    # 包扫描（collect_submodules）也会覆盖到，这里保留是为了让「MCP 需要哪几个
    # 传输模块」在脚本里一眼可见，且包扫描被跳过时仍能打包。
    "mcp.client.stdio",
    "mcp.client.streamable_http",
)

# prompt_toolkit 只在个别能力上用到 pygments（语法高亮 / pygments 配色）。
# pygments 不是本项目在 pyproject 里声明的依赖，只作为 prompt_toolkit 的传递依赖
# 出现；已安装时补进包内，避免将来启用 PygmentsLexer 时缺模块。
# 只收常用核心模块，不做 pygments.lexers 全量扫描（那是上千个模块、十几 MB，
# 本 CLI 没有语法高亮需求）。
OPTIONAL_HIDDEN_IMPORTS = (
    "pygments",
    "pygments.style",
    "pygments.styles",
    "pygments.token",
    "pygments.util",
)

# 需要额外 extras 才能导入的子模块：缺失依赖时整棵子树跳过，
# 否则 hidden-import 会成为「模块不存在」的噪声告警（或构建期直接抛错）。
# 键为子模块前缀，值为它额外需要的顶层包（已安装才收集）。
OPTIONAL_SUBTREE_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    # mcp.cli 的 __init__ 在缺少 typer 时直接 sys.exit（`pip install mcp[cli]`）。
    "mcp.cli": ("typer",),
    # asyncssh 只被 prompt_toolkit 的 SSH 服务示例用到。
    "prompt_toolkit.contrib.ssh": ("asyncssh",),
}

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


def _module_spec(name: str) -> Any:
    """取模块的 spec（只定位，不执行模块体）。

    参数：name 为完整模块名（可含 ``.sub``）。
    返回：``importlib.machinery.ModuleSpec``；找不到时返回 None。
    """
    try:
        return importlib.util.find_spec(name)
    except (ImportError, AttributeError, ValueError, TypeError):
        return None


def _module_available(name: str) -> bool:
    """模块是否可定位（用于「已安装就收」判断）。"""
    return _module_spec(name) is not None


def _skipped_subtree(module: str) -> bool:
    """该模块是否属于「需要额外 extras 但依赖缺失」的子树。

    参数：module 为完整模块名。
    返回：True 表示应跳过（不加入 hidden-imports）。
    """
    for prefix, requirements in OPTIONAL_SUBTREE_REQUIREMENTS.items():
        if module == prefix or module.startswith(f"{prefix}."):
            if not all(_module_available(requirement) for requirement in requirements):
                return True
    return False


def collect_submodules(package: str) -> list[str]:
    """收集包的子模块名（只用标准库，避免依赖构建期工具）。

    实现要点：不 ``import`` 子模块，只用 ``find_spec`` 定位 —— 不少第三方包
    （如 ``mcp.cli`` 缺 typer 时）在导入阶段就 ``sys.exit``，一旦真的导入就会
    把整个构建脚本带走。

    参数：package 为顶层包名。
    返回：模块名列表；包不存在时返回空列表。
    """
    if _module_spec(package) is None or _skipped_subtree(package):
        return []
    names = [package]
    pending = [package]
    while pending:
        current = pending.pop()
        spec = _module_spec(current)
        locations = getattr(spec, "submodule_search_locations", None)
        if not locations:
            continue
        try:
            children = list(pkgutil.iter_modules(list(locations), prefix=f"{current}."))
        except Exception:  # noqa: BLE001 - 扫描失败不阻塞打包
            continue
        for info in children:
            if _skipped_subtree(info.name):
                continue
            names.append(info.name)
            if info.ispkg:
                pending.append(info.name)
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
    for module in OPTIONAL_HIDDEN_IMPORTS:
        # 可选传递依赖：已安装才收，缺失时不影响构建。
        if _module_available(module):
            modules.add(module)
    # 已收集的模块名不再重复下发（排序后天然去重，这里只做保底）。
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


def write_hooks_dir(hidden: list[str], target: Path) -> Path:
    """把 hidden-imports 写成 PyInstaller hook 文件（而不是命令行参数）。

    原因：Windows 命令行上限 32767 字符，hidden-imports 超过一千个时
    ``--hidden-import`` 逐个下发会直接 ``WinError 206``（文件名或扩展名太长）。
    hook 文件没有长度限制，也不会被 shell 转义规则截断。

    参数：hidden 为 hidden-imports 列表；target 为中间目录（``build/``）。
    返回：生成 hooks 目录的路径。
    """
    hooks_dir = target / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 由 scripts/build_exe.py 自动生成，请勿手工编辑。",
        "# hiddenimports 取自 pyproject 依赖在构建环境里的实际安装内容。",
        "hiddenimports = [",
    ]
    lines.extend(f"    {module!r}," for module in hidden)
    lines.append("]")
    content = "\n".join(lines) + "\n"
    # 入口脚本（main）与 ``agent`` 包各写一份：PyInstaller 各版本「是否对入口
    # 脚本应用 hook」行为不一致，两处都放，任一生效即达到效果（内容相同）。
    for hook_name in ("hook-main.py", "hook-agent.py"):
        (hooks_dir / hook_name).write_text(content, encoding="utf-8")
    return hooks_dir


def build_command(
    meta: dict[str, Any], distpath: Path, workpath: Path, hidden: list[str]
) -> list[str]:
    """拼装 PyInstaller 参数。

    参数：meta 为项目元数据；distpath / workpath 为产物与中间目录；
          hidden 为 hidden-imports 列表。
    返回：参数列表。
    """
    version_file = write_version_file(meta["version"], workpath / "version_info.txt")
    hooks_dir = write_hooks_dir(hidden, workpath)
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
        "--additional-hooks-dir",
        str(hooks_dir),
        "--paths",
        str(CLI_ROOT),
        "--version-file",
        str(version_file),
    ]
    for module in EXCLUDED_MODULES:
        args.extend(["--exclude-module", module])
    # B11：浏览器工具的 Node CDP 管道 helper 必须随包分发；运行时
    # browser_tool.py 通过自身目录查找该文件。
    cdp_helper = CLI_ROOT / "tools" / "cdp_pipe_proxy.mjs"
    if cdp_helper.is_file():
        args.extend(["--add-data", f"{cdp_helper}{os.pathsep}tools"])
    return args


def copy_data_dirs(target: Path, source_root: Path | None = None) -> list[tuple[str, int, int]]:
    """把仓库里的只读资源目录复制到安装目录（每次构建覆盖）。

    参数：target 为安装目录（``dist/personal-agent``）；
          source_root 为 CLI 根，省略时用 ``CLI_ROOT``。
    返回：``[(目录名, 文件数, 字节数)]``；仓库里不存在的目录直接跳过。
    异常：复制失败时抛 :class:`OSError`（资源缺失会让 /skills 静默为空，不能静默放过）。
    """
    source_base = CLI_ROOT if source_root is None else Path(source_root)
    copied: list[tuple[str, int, int]] = []
    for name in BUNDLED_DATA_DIRS:
        source = source_base / name
        if not source.is_dir():
            print(f"[资源跳过] 仓库没有 {name}/ 目录")
            continue
        destination = target / name
        try:
            if destination.exists():
                # 先删后拷：源仓库里已移除的技能/模板不残留在 dist。
                shutil.rmtree(destination)
            shutil.copytree(source, destination)
        except OSError as exc:
            raise OSError(f"复制资源目录失败：{source} → {destination}（{exc}）") from exc
        files = [item for item in destination.rglob("*") if item.is_file()]
        copied.append((name, len(files), sum(item.stat().st_size for item in files)))
    return copied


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

    distpath = (REPO_ROOT / args.distpath).resolve()
    workpath = (REPO_ROOT / args.workpath).resolve()

    hidden = collect_hidden_imports()
    command = build_command(meta, distpath, workpath, hidden)

    print("== 打包参数 ==")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"hidden-imports 数量：{len(hidden)}")
    print(f"exe 名称：{meta['exe_name']}｜入口：{ENTRY_SCRIPT.name}")
    print("形态：onedir（目录分发）｜控制台窗口：保留")
    print(f"随包资源目录：{'、'.join(BUNDLED_DATA_DIRS)}（复制到 {args.distpath}/{meta['exe_name']}/）")
    if args.dry_run:
        print("== dry-run：不构建 ==")
        print(" ".join(command[:40]) + " ...")
        return 0

    # PyInstaller 以子进程方式调用（构建期依赖不进运行时 requirements）。
    build_cmd = [sys.executable, "-m", "PyInstaller", *command]
    print("== 开始构建 ==")
    try:
        completed = subprocess.run(build_cmd, cwd=str(CLI_ROOT), check=False)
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
    # 只读资源（skills/、prompts/）复制进安装目录：打包态项目根 = exe 所在目录。
    try:
        copied = copy_data_dirs(distpath / meta["exe_name"])
    except OSError as exc:
        print(f"复制随包资源失败：{exc}", file=sys.stderr)
        return 1
    exe_size = directory_size(exe_path)
    total_size = directory_size(distpath / meta["exe_name"])
    print("== 构建结果 ==")
    print(f"exe：{exe_path}")
    print(f"exe 体积：{exe_size / 1024 / 1024:.1f} MB")
    print(f"分发目录体积：{total_size / 1024 / 1024:.1f} MB")
    for name, count, size in copied:
        print(f"随包资源：{name}/（{count} 个文件，{size / 1024:.0f} KB）")
    print(f"版本：{meta['version']}（来自 pyproject.toml）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
