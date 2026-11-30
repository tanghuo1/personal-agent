"""CLI 渲染层：状态栏、颜色开关、工具调用展示与结果摘要（规格 3.2 / 3.4 / 3.5）。

本模块只做格式化，不做业务判断，也不直接读写记忆文件：
- 状态栏数据由调用方（模型名、工作目录、待办数）传入；
- 工具结果摘要只提取关键业务字段，默认不暴露原始 JSON；
- 颜色仅用标准库 ANSI 转义序列，``NO_COLOR`` 或配置关闭时全部退化为纯文本。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from agent import config
from agent.logging_setup import debug_enabled

# Rich 仅用于展示（F3 面板）；导入失败时全部退化为纯文本，不影响 CLI 运行。
try:  # pragma: no cover - 依赖可用性是环境相关的分支
    import importlib.util as _importlib_util

    _RICH_AVAILABLE = _importlib_util.find_spec("rich") is not None
except Exception:  # noqa: BLE001 - 探测失败按不可用处理
    _RICH_AVAILABLE = False

# ---------------------------------------------------------------------------
# 颜色开关（规格 3.5）
# ---------------------------------------------------------------------------
_ANSI_RESET = "\033[0m"
_ANSI_CODES: dict[str, str] = {
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
}

# 视为“关闭”的字符串取值
_FALSE_VALUES = {"0", "false", "no", "off", "none", "disable", "disabled"}

# 品牌与启动页常量（Spec v3 4.2 / 4.4）。
ASSISTANT_NAME = "私人助理"
SPLASH_TAGLINE = "随和陪伴型私人助理 · 工作干脆，闲聊放松"
# 占位 ASCII logo；命令名定稿后整体替换即可。
_SPLASH_LOGO = (
    "      .-\"\"\"\"-.",
    "     /  o   o  \\",
    "    |     ^     |",
    "    |    '-'    |",
    "     \\  \\___/  /",
    "      '-.....-'",
)
# 终端宽度低于该值时启动页精简为两行。
_NARROW_WIDTH = 50

# git 分支探测缓存：避免每轮 footer 都起子进程；进程内复用。
_GIT_BRANCH_CACHE: dict[str, str | None] = {}


def terminal_width(default: int = 80) -> int:
    """当前终端宽度（列）；取不到时回退 ``default``。"""
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:  # noqa: BLE001 - 非常规终端
        return default


def detect_git_branch(cwd: Path | str) -> str | None:
    """探测工作目录的 git 分支名；不可用时返回 ``None`` 且不报错。

    仅当目录存在时尝试，``git`` 缺失、非仓库或超时都静默降级。
    """
    key = str(cwd)
    if key in _GIT_BRANCH_CACHE:
        return _GIT_BRANCH_CACHE[key]

    branch: str | None = None
    try:
        if Path(cwd).exists():
            completed = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=key,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            name = (completed.stdout or "").strip()
            if completed.returncode == 0 and name and name != "HEAD":
                branch = name
    except Exception:  # noqa: BLE001 - git 不可用/非仓库/超时：省略分支
        branch = None
    _GIT_BRANCH_CACHE[key] = branch
    return branch


def use_rich() -> bool:
    """是否启用 Rich 富文本展示：需要已安装、允许颜色且标准输出为 TTY。

    ``NO_COLOR``（或 ``COLOR`` 关）或非 TTY（重定向/管道）时返回 False，
    由调用方走纯文本降级路径。
    """
    if not _RICH_AVAILABLE or not color_enabled():
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - 非常规流
        return False


def color_enabled() -> bool:
    """判断当前是否允许输出 ANSI 颜色。

    关闭条件（规格 3.5）：
    - 环境变量 ``NO_COLOR`` 非空且不是假值；
    - 配置层提供 ``color`` 字段且为假值（当前配置层尚未提供该字段，
      预留读取以便后续开启）；配置层未提供时回退看环境变量 ``COLOR``。

    返回：True 表示允许输出颜色。
    """
    no_color = os.environ.get("NO_COLOR", "").strip()
    if no_color and no_color.lower() not in _FALSE_VALUES:
        return False

    setting: Any = getattr(config.get_settings(), "color", None)
    if setting is None:
        setting = os.environ.get("COLOR", "")
    if isinstance(setting, bool):
        return setting
    if isinstance(setting, str) and setting.strip():
        return setting.strip().lower() not in _FALSE_VALUES
    return True


class Style:
    """简易 ANSI 样式包装；关闭颜色时原样返回文本。"""

    def __init__(self, enabled: bool | None = None) -> None:
        self.enabled = color_enabled() if enabled is None else bool(enabled)

    def _wrap(self, text: str, code: str) -> str:
        if not self.enabled or not text:
            return text
        return f"{code}{text}{_ANSI_RESET}"

    def bold(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["bold"])

    def dim(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["dim"])

    def red(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["red"])

    def green(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["green"])

    def yellow(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["yellow"])

    def cyan(self, text: str) -> str:
        return self._wrap(text, _ANSI_CODES["cyan"])


# ---------------------------------------------------------------------------
# 状态栏（规格 3.2）
# ---------------------------------------------------------------------------
def render_status_bar(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    style: Style | None = None,
    *,
    git_branch: str | None = None,
    tokens: int | None = None,
    session_tokens: int | None = None,
) -> str:
    """生成每轮对话前的一行底部状态栏（Spec v3 4.4）。

    字段顺序：助理标识 → 当前模型 → 工作目录（可附 git 分支）→
    待办 pending 数 → token（网关返回 usage 后才显示，否则省略）。

    参数：
        model 为当前模型名；cwd 为当前工作目录；pending_todos 为待办数；
        git_branch 为已知分支名（``None`` 时自动探测，不可用则省略）；
        tokens 为本轮 token 数；``None`` 时不展示该字段；
        session_tokens 为会话累计 token，仅在与本轮不同时附加展示。
    返回：形如
        ``🤖 私人助理 | 模型: gpt-4o-mini | 目录: /path (main) | 待办: 3 | tokens: 128``。
    """
    st = style or Style()
    model_text = model or "未配置"
    cwd_text = str(cwd)
    branch = git_branch if git_branch is not None else detect_git_branch(cwd)
    if branch:
        cwd_text = f"{cwd_text} ({branch})"

    parts = [
        f"🤖 {ASSISTANT_NAME}",
        f"模型: {model_text}",
        f"目录: {cwd_text}",
        f"待办: {max(0, int(pending_todos))}",
    ]
    if tokens is not None:
        token_text = f"tokens: {max(0, int(tokens))}"
        if session_tokens is not None and max(0, int(session_tokens)) != max(0, int(tokens)):
            token_text += f"（会话 {max(0, int(session_tokens))}）"
        parts.append(token_text)
    return st.dim(" | ".join(parts))


# 兼容旧名：status_bar 与 render_status_bar 等价。
status_bar = render_status_bar


# ---------------------------------------------------------------------------
# 工具调用与结果摘要（规格 3.4）
# ---------------------------------------------------------------------------
def _shorten(text: str, limit: int = 60) -> str:
    """把长文本截断到指定长度，超出部分用省略号标注。"""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


def _summarize_summarize_items(data: dict[str, Any]) -> str:
    """summarize_items：展示主题、条目数、待跟进与后续动作等业务字段。"""
    topic = str(data.get("topic") or "").strip()
    count = data.get("count")
    follow_ups = data.get("follow_ups")
    actions = data.get("actions")
    parts = []
    if topic:
        parts.append(f"主题：{_shorten(topic)}")
    if isinstance(count, int):
        parts.append(f"条目数：{count}")
    if isinstance(follow_ups, list) and follow_ups:
        parts.append(f"待跟进：{_shorten(str(follow_ups[0]))}")
    if isinstance(actions, list) and actions:
        parts.append(f"后续动作：{len(actions)} 项")
    return "；".join(parts)


def _summarize_todo_entry(data: dict[str, Any]) -> str:
    """add_todo / complete_todo：展示待办条目关键字段。"""
    parts = []
    todo_id = str(data.get("id") or "").strip()
    text = str(data.get("text") or "").strip()
    status = str(data.get("status") or "").strip()
    if todo_id:
        parts.append(todo_id)
    if text:
        parts.append(_shorten(text))
    if status:
        parts.append(status)
    return " ".join(parts)


def _summarize_list_todos(data: dict[str, Any]) -> str:
    """list_todos：展示待办条数。"""
    todos = data.get("todos")
    count = data.get("count")
    if isinstance(count, int):
        return f"共 {count} 条待办"
    if isinstance(todos, list):
        return f"共 {len(todos)} 条待办"
    return ""


def _summarize_read_text_file(data: dict[str, Any]) -> str:
    """read_text_file：展示路径与字符数。"""
    parts = []
    path = str(data.get("path") or "").strip()
    total = data.get("total_chars")
    if path:
        parts.append(path)
    if isinstance(total, int):
        parts.append(f"{total} 字符")
    if data.get("truncated"):
        parts.append("已截断")
    return "，".join(parts)


# 工具名 → 业务摘要提取函数
_TOOL_SUMMARIZERS = {
    "summarize_items": _summarize_summarize_items,
    "list_todos": _summarize_list_todos,
    "add_todo": _summarize_todo_entry,
    "complete_todo": _summarize_todo_entry,
    "read_text_file": _summarize_read_text_file,
}


def tool_call_line(name: str, style: Style | None = None) -> str:
    """工具调用前的提示行：只显示工具名，不展示参数原文。"""
    st = style or Style()
    return st.cyan(f"🔧 调用工具：{name}")


def tool_result_line(name: str, result: dict[str, Any], style: Style | None = None) -> str:
    """工具完成后的业务摘要行（规格 3.4：默认不暴露原始 JSON）。"""
    st = style or Style()
    ok = bool(result.get("ok"))
    message = str(result.get("message") or "").strip()
    data = result.get("data")
    data = data if isinstance(data, dict) else {}

    summary = ""
    summarizer = _TOOL_SUMMARIZERS.get(name)
    if summarizer is not None:
        summary = summarizer(data).strip()
    if not summary:
        # 未知工具：只回退到 message，不整体倾倒 data。
        summary = message

    if not ok:
        detail = message or "执行失败"
        return st.red(f"✗ 工具 {name} 失败：{detail}")
    return st.green(f"✓ 工具 {name}{'：' + summary if summary else ''}")


def tool_debug_json(result: dict[str, Any]) -> str:
    """调试开关开启时输出工具原始 JSON。"""
    try:
        return json.dumps(result, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):  # 极端情况：结果不可序列化
        return repr(result)


# ---------------------------------------------------------------------------
# 回复文本
# ---------------------------------------------------------------------------
def reply_line(text: str, style: Style | None = None) -> str:
    """格式化助理回复：去掉首尾空白并统一前缀。"""
    st = style or Style()
    body = str(text or "").strip()
    if not body:
        return ""
    return st.bold(f"助理：{body}")


def error_line(text: str, style: Style | None = None) -> str:
    """格式化错误提示行。"""
    st = style or Style()
    return st.red(str(text or "").strip())


# ---------------------------------------------------------------------------
# F2 启动品牌页（splash）
# ---------------------------------------------------------------------------
def render_splash(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    command_names: list[str] | tuple[str, ...] | None = None,
    style: Style | None = None,
) -> str:
    """生成交互模式启动页（仅 REPL 首次进入时打印一次）。

    内容：ASCII logo、标语、关键信息行（模型/目录/待办）、命令速览；
    终端过窄时精简为两行。不包含任何 Key 或网关鉴权信息。

    参数：
        command_names 为命令名列表（来自 ``cli.commands.COMMAND_HELP``，
        与 ``/help`` 同源）；``None`` 时省略命令速览。
    """
    st = style or Style()
    model_text = model or "未配置"
    pending = max(0, int(pending_todos))
    names = list(command_names or [])
    width = terminal_width()

    if width < _NARROW_WIDTH:
        # 过窄终端：精简为两行，避免折行错乱。
        line1 = st.bold(f"🤖 {ASSISTANT_NAME}") + st.dim(
            f" · 模型: {model_text} · 待办: {pending}"
        )
        hint = "/help 查看命令" if names else "输入内容开始对话"
        line2 = st.dim(f"{SPLASH_TAGLINE} · {hint}")
        return f"{line1}\n{line2}"

    lines = [st.cyan(line) for line in _SPLASH_LOGO]
    lines.append(st.bold(f"  {ASSISTANT_NAME}"))
    lines.append(st.dim(f"  {SPLASH_TAGLINE}"))
    lines.append(
        st.dim(f"  模型: {model_text} · 目录: {cwd} · 待办: {pending}")
    )
    if names:
        quick = "  ".join(f"/{name}" for name in names)
        lines.append(st.dim(f"  命令速览: {quick}"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# F3 欢迎与命令面板
# ---------------------------------------------------------------------------
def _welcome_plain(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    notice: str | None,
    style: Style,
) -> str:
    """纯文本欢迎面板（Rich 不可用 / NO_COLOR / 非 TTY 时使用）。"""
    sep = "-" * 40
    lines = [style.bold("会话状态"), style.dim(sep)]
    lines.append(f"  模型：{model or '未配置'}")
    lines.append(f"  目录：{cwd}")
    lines.append(f"  待办：{max(0, int(pending_todos))} 项待完成")
    lines.append(f"  轮次：{max(0, int(turns))}")
    if notice:
        lines.append(style.yellow(f"  提示：{notice}"))
    lines.append(style.bold("命令（输入 /help 查看全部）"))
    lines.append(style.dim(sep))
    for name, description in commands:
        lines.append(f"  /{name:<7} {description}")
    return "\n".join(lines)


def _welcome_rich(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    notice: str | None,
) -> str:
    """Rich 面板：会话状态表 + 命令表，统一包在一个 Panel 内。"""
    # 局部导入：仅在实际启用 Rich 时加载，避免模块级未绑定符号。
    from rich.console import Console, Group  # pyright: ignore[reportMissingImports]
    from rich.panel import Panel  # pyright: ignore[reportMissingImports]
    from rich.table import Table  # pyright: ignore[reportMissingImports]
    from rich.text import Text  # pyright: ignore[reportMissingImports]

    status = Table.grid(padding=(0, 2))
    status.add_column(style="cyan", no_wrap=True)
    status.add_column()
    status.add_row("模型", model or "未配置")
    status.add_row("目录", str(cwd))
    status.add_row("待办", f"{max(0, int(pending_todos))} 项待完成")
    status.add_row("轮次", str(max(0, int(turns))))

    table = Table(title="命令（/help 查看全部）", title_justify="left", show_edge=False, box=None)
    table.add_column("命令", style="green", no_wrap=True)
    table.add_column("用途")
    for name, description in commands:
        table.add_row(f"/{name}", description)

    body: list[Any] = [Text("会话状态", style="bold"), status]
    if notice:
        body.append(Text(f"提示：{notice}", style="yellow"))
    body.append(Text(""))
    body.append(table)

    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=True,
        width=terminal_width(),
        highlight=False,
    )
    console.print(Panel(Group(*body), title=ASSISTANT_NAME, border_style="cyan"))
    return buffer.getvalue().rstrip("\n")


def render_welcome_panel(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    notice: str | None = None,
    style: Style | None = None,
) -> str:
    """生成欢迎/命令面板（Spec v3 4.3）。

    优先使用 Rich ``Panel`` + ``Table``；Rich 不可用、``NO_COLOR`` 或非 TTY
    时降级为纯文本。``commands`` 直接传入 ``cli.commands.COMMAND_HELP``，
    保证命令表与 ``/help`` 同源。网关/模型异常以 ``notice`` 形式可读展示，
    本函数不抛异常。
    """
    st = style or Style()
    if use_rich():
        try:
            return _welcome_rich(model, cwd, pending_todos, turns, commands, notice)
        except Exception:  # noqa: BLE001 - Rich 渲染失败时纯文本兜底
            pass
    return _welcome_plain(model, cwd, pending_todos, turns, commands, notice, st)
