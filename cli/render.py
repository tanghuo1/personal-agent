"""CLI 渲染层：主题化布局、状态栏、工具调用展示与结果摘要。

职责边界（规格 3.2 / 3.4 / 3.5，v4 阶段 IV-UI ``MASTER-PLAN`` 7.2–7.9）：
- 本模块只做格式化，不做业务判断，也不直接读写记忆文件；
- 所有颜色一律取自 :mod:`cli.theme` 的令牌表（7.5），本模块内不写零散色值或裸 ANSI；
- ``NO_COLOR``（或配置层 ``color`` 关）时全部退化为纯文本，语义沿用 Spec v3 3.5；
- 非 TTY（管道 / 重定向 / 一次性模式）不画边框，只输出可读纯文本行（7.8）。

布局降级（7.8）：
- ``width >= 100``（``WIDE_WIDTH``）：Hero 双列 + 命令表「命令 / 用途」两列；
- ``70 <= width < 100``（``STACK_WIDTH``）：Hero 上下堆叠 + 命令单列；
- ``width < 70``：纯文本行序列，边框与进度条省略。

自检时可强制布局（终端不是 TTY 也能看线框）：``PERSONAL_AGENT_UI=rich`` 强制画边框，
``PERSONAL_AGENT_UI=plain`` 强制纯文本；配合 ``COLUMNS`` 指定宽度。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import unicodedata
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path
from typing import Any, Iterable, Sequence

from agent import config
from agent.logging_setup import debug_enabled

from . import theme

# Rich 仅用于展示（欢迎面板）；导入失败时全部退化为纯文本，不影响 CLI 运行。
try:  # pragma: no cover - 依赖可用性是环境相关的分支
    import importlib.util as _importlib_util

    _RICH_AVAILABLE = _importlib_util.find_spec("rich") is not None
except Exception:  # noqa: BLE001 - 探测失败按不可用处理
    _RICH_AVAILABLE = False

# ---------------------------------------------------------------------------
# 颜色开关（规格 3.5）
# ---------------------------------------------------------------------------
# 视为“关闭”的字符串取值
_FALSE_VALUES = {"0", "false", "no", "off", "none", "disable", "disabled"}

#: 布局强制开关（仅用于自检/调试，不改变生产默认行为）。
UI_MODE_ENV = "PERSONAL_AGENT_UI"
_UI_RICH_VALUES = {"rich", "box", "full", "on", "1", "true"}
_UI_PLAIN_VALUES = {"plain", "text", "off", "0", "false"}

# 品牌与启动页常量（Spec v3 4.2 / 4.4）。
ASSISTANT_NAME = "私人助理"
SPLASH_TAGLINE = "随和陪伴型私人助理 · 工作干脆，闲聊放松"
# 占位 ASCII logo（Spec v3 启动页仍在用）。
_SPLASH_LOGO = (
    "      .-\"\"\"\"-.",
    "     /  o   o  \\",
    "    |     ^     |",
    "    |    '-'    |",
    "     \\  \\___/  /",
    "      '-.....-'",
)
#: Hero 自有方块标记（7.3 #3：不复制 Pi 标志图形，只用自有方块符号）。
HERO_LOGO: tuple[str, ...] = (
    "▄▄▄▄▄▄▄▄",
    "█ ▄▄▄▄ █",
    "█ ████ █",
    "█▄▄▄▄▄▄█",
)
#: 终端宽度的三个档位（7.8）。
WIDE_WIDTH = 100
STACK_WIDTH = 70
# 终端宽度低于该值时启动页精简为两行（Spec v3 4.2，旧 splash 行为）。
_NARROW_WIDTH = 50
#: Hero / 面板线框字符（只在允许画边框时输出）。
_BOX = {
    "tl": "┌",
    "tr": "┐",
    "bl": "└",
    "br": "┘",
    "h": "─",
    "v": "│",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# git 分支探测缓存：避免每轮 footer 都起子进程；进程内复用。
_GIT_BRANCH_CACHE: dict[str, str | None] = {}
# 版本号缓存：pyproject 只解析一次。
_VERSION_CACHE: dict[str, str] = {}


# ---------------------------------------------------------------------------
# 基础度量与文本工具
# ---------------------------------------------------------------------------
def terminal_width(default: int = 80) -> int:
    """当前终端宽度（列）；取不到时回退 ``default``。"""
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:  # noqa: BLE001 - 非常规终端
        return default


def _is_tty() -> bool:
    """标准输出是否为交互终端（异常流按非 TTY 处理）。"""
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - 非常规流
        return False


def box_enabled() -> bool:
    """是否绘制线框（7.8：非 TTY 不画边框）。

    ``PERSONAL_AGENT_UI=rich`` 可强制绘制（自检截图/文本粘贴用），
    ``=plain`` 可强制纯文本。
    """
    override = os.environ.get(UI_MODE_ENV, "").strip().lower()
    if override in _UI_RICH_VALUES:
        return True
    if override in _UI_PLAIN_VALUES:
        return False
    return _is_tty()


def _char_width(char: str) -> int:
    """单个字符的显示宽度：东亚宽/全角字符按 2 列计。"""
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _text_width(text: str) -> int:
    """字符串显示宽度（忽略 ANSI 转义，中文按 2 列）。"""
    plain = _ANSI_RE.sub("", str(text))
    return sum(_char_width(char) for char in plain)


def _truncate(text: str, limit: int) -> str:
    """按显示宽度截断，超出部分以省略号标注（ANSI 转义原样保留、不占宽度）。"""
    raw = str(text)
    limit = max(0, int(limit))
    if _text_width(raw) <= limit:
        return raw
    if limit <= 1:
        return "…"[:limit]
    out: list[str] = []
    used = 0
    index = 0
    while index < len(raw):
        match = _ANSI_RE.match(raw, index)
        if match is not None:
            out.append(match.group(0))
            index = match.end()
            continue
        char = raw[index]
        width = _char_width(char)
        if used + width > limit - 1:
            break
        out.append(char)
        used += width
        index += 1
    suffix = theme.ANSI_RESET if _ANSI_RE.search(raw) else ""
    return "".join(out) + "…" + suffix


def _pad(text: str, width: int, align: str = "left") -> str:
    """按显示宽度补空格到 ``width``（``left`` / ``right`` / ``center``）。"""
    raw = str(text)
    gap = max(0, int(width) - _text_width(raw))
    if align == "right":
        return " " * gap + raw
    if align == "center":
        left = gap // 2
        return " " * left + raw + " " * (gap - left)
    return raw + " " * gap


def _wrap_text(text: str, limit: int) -> list[str]:
    """按显示宽度折行（CJK 友好：任意字符处可断，行尾空格丢弃）。"""
    limit = max(1, int(limit))
    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        current: list[str] = []
        used = 0
        for char in paragraph:
            width = _char_width(char)
            if current and used + width > limit:
                lines.append("".join(current).rstrip())
                current = []
                used = 0
                if char == " ":
                    continue
            current.append(char)
            used += width
        lines.append("".join(current).rstrip())
    return lines


def _wrap_items(
    items: Sequence[str], first_width: int, cont_width: int, max_lines: int = 2
) -> tuple[list[str], int]:
    """把条目按显示宽度排进最多 ``max_lines`` 行（逗号分隔）。

    返回 ``(每行文本, 未排下的条目数)``；未排下的条目由调用方以 ``+N`` 呈现。
    """
    texts = [str(item) for item in items]
    lines: list[str] = []
    consumed = 0
    limit = max(1, int(first_width))
    while consumed < len(texts) and len(lines) < max_lines:
        current: list[str] = []
        used = 0
        while consumed < len(texts):
            text = texts[consumed]
            separator = 2 if current else 0
            need = separator + _text_width(text)
            if current and used + need > limit:
                break
            if not current and _text_width(text) > limit:
                text = _truncate(text, limit)
                need = _text_width(text)
            current.append(text)
            used += need
            consumed += 1
        lines.append(", ".join(current))
        limit = max(1, int(cont_width))
    return lines, len(texts) - consumed


def shorten_path(path: Path | str, parts: int = 2) -> str:
    """超长路径缩写为末 ``parts`` 级（7.3 #6 / 7.8）。"""
    text = str(path)
    if not text:
        return ""
    drive = ""
    match = re.match(r"^([A-Za-z]:)[\\/]", text)
    if match:
        drive = match.group(1) + ("\\" if "\\" in text else "/")
        rest = text[len(drive) :]
    else:
        rest = text.lstrip("/\\")
        drive = "/" if text.startswith("/") else ""
    chunks = [chunk for chunk in re.split(r"[\\/]+", rest) if chunk]
    if len(chunks) <= max(1, int(parts)):
        return text
    separator = "\\" if "\\" in text else "/"
    return drive + separator.join(chunks[-max(1, int(parts)) :])


def _format_count(value: int | None) -> str:
    """token 数的紧凑写法：``986`` / ``9.7k`` / ``960k`` / ``1.2M``。"""
    if value is None:
        return ""
    number = int(value)
    if number < 1000:
        return str(number)
    if number < 1_000_000:
        return f"{number / 1000:.1f}k".replace(".0k", "k")
    return f"{number / 1_000_000:.1f}M".replace(".0M", "M")


def _positive(value: Any) -> int | None:
    """把入参规整为正整数；非正数/不可解析返回 ``None``（不显示 0）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _progress_bar(ratio: float, width: int = 10) -> str:
    """文本进度块（``████░░░░░░``）；比例为 0 时不画实心块。"""
    clamped = max(0.0, min(1.0, float(ratio)))
    filled = int(round(clamped * width))
    if clamped > 0:
        filled = max(1, filled)
    filled = min(width, filled)
    return "█" * filled + "░" * (width - filled)


def read_version(default: str | None = None) -> str:
    """读取项目版本：优先 ``pyproject.toml`` 的 ``[project].version``（7.3 #1）。

    找不到 ``pyproject.toml`` 时回退 ``agent.__version__``；两者都没有则返回空串，
    由调用方决定省略版本号。
    """
    if "value" in _VERSION_CACHE:
        version = _VERSION_CACHE["value"]
        return version or (default or "")
    version = ""
    candidates = (
        Path(__file__).resolve().parents[1] / "pyproject.toml",
        Path.cwd() / "pyproject.toml",
    )
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 解析失败按“没有版本”处理
            continue
        project = data.get("project")
        if isinstance(project, dict):
            version = str(project.get("version") or "").strip()
        if version:
            break
    if not version:
        try:
            from agent import __version__

            version = str(__version__)
        except Exception:  # noqa: BLE001 - 版本不可用时留空
            version = ""
    _VERSION_CACHE["value"] = version
    return version or (default or "")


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
    return _is_tty()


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
    """主题样式包装；关闭颜色时原样返回文本。

    ``dim`` 与 ``muted`` 等价（7.5 次要文字），``cyan`` 保留旧名但取强调紫，
    保证旧调用点语义不变而色值统一来自 :mod:`cli.theme`。

    默认开关： ``NO_COLOR`` / 配置层 ``color`` 关 **或** 标准输出不是 TTY 时
    不输出 ANSI（7.8：管道 / 重定向保持可读纯文本）；
    ``PERSONAL_AGENT_UI=rich`` 可强制着色（自检 / 粘贴文本用）。
    """

    def __init__(self, enabled: bool | None = None) -> None:
        if enabled is None:
            forced = os.environ.get(UI_MODE_ENV, "").strip().lower() in _UI_RICH_VALUES
            enabled = color_enabled() and (forced or _is_tty())
        self.enabled = bool(enabled)

    def _wrap(self, text: str, token: str, *, bold: bool = False) -> str:
        if not self.enabled or not text:
            return text
        return f"{theme.ansi(token, bold=bold)}{text}{theme.ANSI_RESET}"

    def bold(self, text: str) -> str:
        """主文字 + 加粗（标签、回复）。"""
        return self._wrap(text, "text", bold=True)

    def dim(self, text: str) -> str:
        """次要文字（目录、路径、说明、元信息）。"""
        return self._wrap(text, "muted")

    def muted(self, text: str) -> str:
        """次要文字（``dim`` 的语义别名）。"""
        return self._wrap(text, "muted")

    def red(self, text: str) -> str:
        """错误红（✗、工具失败、配置错误）。"""
        return self._wrap(text, "error")

    def green(self, text: str) -> str:
        """成功绿（工具成功、在线、✓）。"""
        return self._wrap(text, "success")

    def yellow(self, text: str) -> str:
        """警告黄（分区标签、冲突、更新提示）。"""
        return self._wrap(text, "warning")

    def cyan(self, text: str) -> str:
        """旧名兼容：强调紫（Logo、当前模型、选中高亮）。"""
        return self._wrap(text, "accent")

    def accent(self, text: str) -> str:
        """强调紫（Logo、当前模型、选中高亮）。"""
        return self._wrap(text, "accent")

    def link(self, text: str) -> str:
        """链接蓝（文档 / 版本链接）。"""
        return self._wrap(text, "link")

    def border(self, text: str) -> str:
        """边框描边色。"""
        return self._wrap(text, "border")


# ---------------------------------------------------------------------------
# 标题行（7.3 #1 / 7.7 render_title_row）
# ---------------------------------------------------------------------------
def render_title_row(
    version: str = "",
    online: bool | None = None,
    mode: str = "",
    *,
    name: str | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """左上品牌 + 右侧在线状态与模式（7.2 顶部标题行）。

    参数：
        version 为版本号（``read_version()``，自 pyproject）；空串时省略；
        online 为 ``True``（● online）/ ``False``（○ offline）/ ``None``（不臆断，省略）；
        mode 为权限/运行模式标签（如「普通」「确认」）；
        width 默认取 :func:`terminal_width`。
    返回：单行文本；窄于 ``STACK_WIDTH`` 时只显示名称（7.8）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    brand = name or ASSISTANT_NAME

    if w < STACK_WIDTH:
        return st.bold(brand)

    left = st.bold(brand) + (st.dim(f" v{version}") if version else "")
    right_parts: list[str] = []
    if online is True:
        right_parts.append(st.green("● online"))
    elif online is False:
        right_parts.append(st.red("○ offline"))
    if mode:
        right_parts.append(st.dim(mode))
    if not right_parts:
        return left

    right = " │ ".join(right_parts)
    left_w = _text_width(left)
    right_w = _text_width(right)
    if box_enabled() and left_w + right_w + 4 <= w:
        fill = max(1, w - left_w - right_w - 2)
        return left + " " + st.border(_BOX["h"] * fill) + " " + right
    gap = w - left_w - right_w
    if gap >= 2:
        return left + " " * gap + right
    return left + " " + right


# ---------------------------------------------------------------------------
# Hero 面板（7.2 / 7.3 / 7.4 / 7.7 render_hero）
# ---------------------------------------------------------------------------
def _box(lines: Sequence[str], width: int, st: Style, *, title: str = "") -> list[str]:
    """把若干行包进单线边框；每行强制按显示宽度补齐。"""
    width = max(6, int(width))
    inner = width - 2
    content = max(1, inner - 2)
    if title:
        head = f"{_BOX['h']} {title} "
        top_body = head + _BOX["h"] * max(0, inner - _text_width(head))
    else:
        top_body = _BOX["h"] * inner
    out = [st.border(_BOX["tl"] + top_body + _BOX["tr"])]
    for line in lines:
        out.append(
            st.border(_BOX["v"])
            + " "
            + _pad(_truncate(line, content), content)
            + " "
            + st.border(_BOX["v"])
        )
    out.append(st.border(_BOX["bl"] + _BOX["h"] * inner + _BOX["br"]))
    return out


def _hero_left_lines(
    tagline: str,
    model_line: str,
    cwd_text: str,
    session_text: str,
    logo: Sequence[str],
    width: int,
    st: Style,
    *,
    centered: bool,
) -> list[str]:
    """Hero 左区：Logo + 标语 + 模型行 + 目录行 + 会话状态行（7.2 左半）。"""
    align = "center" if centered else "left"
    lines: list[str] = []
    for row in logo:
        lines.append(st.accent(_pad(row, width, align)))
    if tagline:
        lines.append("")
        lines.append(st.bold(_pad(tagline, width, align)))
    if model_line:
        lines.append(st.dim(_pad(model_line, width, align)))
    if cwd_text:
        lines.append(st.dim(_pad(cwd_text, width, align)))
    if session_text:
        lines.append(st.dim(_pad(session_text, width, align)))
    return lines


def _card_rows(
    commands: Sequence[tuple[str, str]],
    width: int,
    st: Style,
    *,
    detailed: bool,
) -> list[str]:
    """Welcome 卡片行：标题 / 提示 / 分隔线 / Commands / 命令表（7.3 #7）。"""
    rows = [
        st.bold("Welcome"),
        st.dim(f"Ask {ASSISTANT_NAME} anything …"),
        st.border(_BOX["h"] * max(1, int(width))),
        st.bold("Commands"),
    ]
    if not commands:
        return rows
    if detailed:
        name_column = min(12, max(_text_width(f"/{name}") for name, _ in commands))
        for name, description in commands:
            head = f"/{name}"
            gap = " " * max(1, name_column - _text_width(head))
            head_width = _text_width(head) + _text_width(gap)
            desc = _truncate(str(description), max(1, width - head_width))
            rows.append(st.muted(head) + st.muted(gap) + st.dim(desc))
        return rows
    items = [f"/{name}" for name, _ in commands]
    wrapped, leftover = _wrap_items(items, width, width, max_lines=2)
    if not wrapped:
        wrapped = [""]
    if leftover:
        wrapped[-1] = f"{wrapped[-1]} +{leftover}"
    rows.extend(st.dim(_truncate(line, width)) for line in wrapped)
    return rows


def _hero_stacked_rows(
    tagline: str,
    model_line: str,
    cwd_text: str,
    session_text: str,
    logo_rows: Sequence[str],
    commands: Sequence[tuple[str, str]],
    content_width: int,
    st: Style,
) -> list[str]:
    """堆叠布局的行序列（70–99 列）：左区在上、Welcome 卡片在下。"""
    rows = _hero_left_lines(
        tagline, model_line, cwd_text, session_text, logo_rows, content_width, st, centered=True
    )
    if commands:
        rows.append(st.border(_BOX["h"] * content_width))
        rows.extend(_card_rows(commands, content_width, st, detailed=False))
    return rows


def render_hero(
    logo: Sequence[str] | None = None,
    tagline: str = SPLASH_TAGLINE,
    model_line: str = "",
    cwd: Path | str = ".",
    welcome_commands: Sequence[tuple[str, str]] | None = None,
    *,
    session_line: str = "",
    notice: str | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Hero 面板：合并旧 splash 与欢迎面板（7.4 / 7.7 render_hero）。

    左区：自有方块 Logo、标语、模型行、目录行、会话状态行；
    右区：Welcome 卡片（Welcome / Ask / Commands，命令与 ``COMMAND_HELP`` 同源）。

    降级（7.8）：``>=100`` 双列 → ``70–99`` 上下堆叠 → ``<70`` 纯文本行序列；
    非 TTY 或 ``PERSONAL_AGENT_UI=plain`` 时不画边框。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    logo_rows = list(logo if logo is not None else HERO_LOGO)
    commands = [(str(name), str(desc)) for name, desc in (welcome_commands or ())]
    cwd_text = str(cwd or "")
    if w < WIDE_WIDTH and cwd_text:
        cwd_text = shorten_path(cwd_text, 2)
    session_text = f"会话状态 {session_line}" if session_line else ""

    if not box_enabled() or w < STACK_WIDTH:
        lines: list[str] = [st.accent(row) for row in logo_rows]
        if tagline:
            lines.append(st.bold(tagline))
        if model_line:
            lines.append(st.dim(_truncate(model_line, w)))
        if cwd_text:
            lines.append(st.dim(_truncate(cwd_text, w)))
        if session_text:
            lines.append(st.dim(_truncate(session_text, w)))
        if notice:
            lines.append(st.yellow(_truncate(f"提示：{notice}", w)))
        if commands:
            lines.extend(_card_rows(commands, w, st, detailed=w >= STACK_WIDTH))
        return "\n".join(lines)

    outer = max(30, w - 1)
    content_width = max(10, outer - 4)
    right_width = 0
    if w >= WIDE_WIDTH:
        right_width = max(34, min(52, int(content_width * 0.42)))
        right_width = min(right_width, content_width - 24)
    left_width = content_width - right_width - 2

    if w < WIDE_WIDTH or left_width < 20:
        rows = _hero_stacked_rows(
            tagline, model_line, cwd_text, session_text, logo_rows, commands, content_width, st
        )
        if notice:
            rows.append("")
            rows.append(st.yellow(_pad(f"提示：{notice}", content_width, "center")))
        return "\n".join(_box(rows, outer, st))

    left_rows = _hero_left_lines(
        tagline, model_line, cwd_text, session_text, logo_rows, left_width, st, centered=True
    )
    card_rows = _card_rows(commands, right_width - 4, st, detailed=True)
    card_box = _box(card_rows, right_width, st) if commands else []
    merged: list[str] = []
    for left, right in zip_longest(left_rows, card_box, fillvalue=""):
        merged.append(_pad(left, left_width) + "  " + _pad(right, right_width))
    if notice:
        merged.append(_pad(st.yellow(_truncate(f"提示：{notice}", content_width)), content_width))
    return "\n".join(_box(merged, outer, st))


# ---------------------------------------------------------------------------
# 元信息分区（7.3 #8–#10 / 7.4 / 7.7 render_sections）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Section:
    """一个元信息分区：``[标签] 条目, 条目 …``（7.4）。

    ``items`` 保持 ``list[str]`` 形状不变：技能 / 模板 / MCP 列表由注册表提供，
    渲染层不负责加载（第一批只接空注册表）。
    """

    label: str
    items: Sequence[str] = field(default_factory=tuple)


def _coerce_section(section: Any) -> tuple[str, list[str]]:
    """接受 ``Section`` / ``(label, items)`` / ``dict`` 三种入参形态。"""
    if isinstance(section, Section):
        return section.label, [str(item) for item in section.items]
    if isinstance(section, dict):
        return str(section.get("label") or ""), [str(i) for i in (section.get("items") or [])]
    if isinstance(section, (tuple, list)) and len(section) == 2:
        label, items = section
        return str(label), [str(item) for item in (items or [])]
    return str(section), []


def render_sections(
    sections: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """元信息分区：每区一行，方括号标签 + 逗号分隔条目（7.4）。

    标签用警告黄、条目次要灰；超宽换行续排两个空格，超出两行以 ``+N`` 提示；
    空分区整区隐藏（空注册表不出空行）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    out: list[str] = []
    for raw_section in sections:
        label, items = _coerce_section(raw_section)
        cleaned = [item for item in items if item.strip()]
        if not label or not cleaned:
            continue
        prefix = f"[{label}]"
        first_width = max(8, w - _text_width(prefix) - 1)
        lines, leftover = _wrap_items(cleaned, first_width, max(8, w - 2), max_lines=2)
        for index, line in enumerate(lines):
            if index == 0:
                body = st.yellow(prefix) + " " + st.muted(line)
            else:
                body = "  " + st.muted(line)
            if index == len(lines) - 1 and leftover:
                body += st.dim(f" +{leftover}")
            out.append(body)
    return "\n".join(out)


def render_warning_tree(
    warnings: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """同名技能/模板冲突树（7.3 #11 / 7.4）。

    入参每项形如 ``{"name": "swarm", "entries": [{"path": "...", "selected": True,
    "note": "auto (user)"}]}``；✓ 绿采用、✗ 红跳过，路径置灰，冲突名加引号。
    无冲突时返回空串（整区隐藏）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    conflicts: list[tuple[str, list[Any]]] = []
    for raw in warnings:
        if isinstance(raw, dict):
            name = str(raw.get("name") or "")
            entries = list(raw.get("entries") or [])
        else:
            name, entries = str(raw), []
        if name:
            conflicts.append((name, entries))
    if not conflicts:
        return ""
    out: list[str] = [st.yellow("[Skill warnings]")]
    for name, entries in conflicts:
        out.append(st.bold(_truncate(f'  "{name}" collision:', w)))
        for entry in entries:
            if isinstance(entry, dict):
                path = str(entry.get("path") or "")
                selected = bool(entry.get("selected"))
                note = str(entry.get("note") or "").strip()
            else:
                path, selected, note = str(entry), True, ""
            mark = st.green("✓") if selected else st.red("✗")
            head = f"    {mark} {note}  " if note else f"    {mark} "
            tail = "" if selected else " (skipped)"
            room = max(1, w - _text_width(head) - _text_width(tail))
            out.append(head + st.muted(_truncate(path, room)) + st.dim(tail))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 横幅（7.3 #12 / 7.7 render_banner）
# ---------------------------------------------------------------------------
_BANNER_TOKENS = {"info": "border", "warning": "warning", "error": "error"}


def render_banner(
    level: str = "info",
    text: str = "",
    link: str | None = None,
    *,
    title: str = "",
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """单行卡片横幅：更新提示 / 网关离线 / 配置警告（7.4）。

    ``level`` 取 ``info`` / ``warning`` / ``error``，决定细线颜色；
    ``link`` 为纯文本链接（跟在 ``Changelog:`` 之后，不做可点击控件）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    token = _BANNER_TOKENS.get(str(level).lower(), "border")
    paint = {"border": st.border, "warning": st.yellow, "error": st.red}[token]
    body = str(text or "").strip()
    lines: list[str] = []
    header = str(title or "").strip()
    if box_enabled() and w >= STACK_WIDTH:
        if header:
            head = f"{_BOX['h']} {header} "
            rule = head + _BOX["h"] * max(0, w - _text_width(head) - 1)
        else:
            rule = _BOX["h"] * max(1, w - 1)
        lines.append(paint(rule))
    elif header:
        lines.append(paint(header))
    if body:
        lines.extend(_wrap_text(body, w))
    if link:
        lines.append(st.muted("Changelog: ") + st.link(link))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 对话区（7.3 #13–#16 / 7.7）
# ---------------------------------------------------------------------------
COPY_LABEL = "[Copy]"


def render_user_message(
    text: str,
    copy_label: bool = True,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """用户消息块：靠右整块，行尾 ``[Copy]``（7.4）。

    ``[Copy]`` 只是视觉标签；真正的复制由 ``/copy-last`` 承担，不做可点击控件。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return ""
    suffix = f" {COPY_LABEL}" if copy_label else ""
    reserved = _text_width(suffix)
    wrapped = _wrap_text(body, max(4, w - reserved))
    lines: list[str] = []
    for index, line in enumerate(wrapped):
        tail = suffix if index == len(wrapped) - 1 else ""
        lines.append(_pad(line + tail, w, "right"))
    return st.bold("\n".join(lines))


def render_assistant_message(
    text: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """助手消息块：靠左多行（7.3 #15），不额外加前缀。"""
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return ""
    return st.bold("\n".join(_wrap_text(body, w)))


def _usage_number(usage: Any, *names: str) -> float | None:
    """从 usage 快照里取第一个可用数值；缺失返回 ``None``（不显示 0）。"""
    if not isinstance(usage, dict):
        return None
    for name in names:
        if name not in usage:
            continue
        value = usage[name]
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return None


def render_perf_strip(
    usage: Any,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """回复下的性能条（7.3 #16）：字段顺序固定，缺数据字段省略。

    顺序：``↻ TPS … | ⚡ TTFT … | ✓ 耗时 …s | ⬆ 输入 | ⬇ 输出``；
    没有任何可用字段时返回空串（整行不打印）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    parts: list[str] = []
    tps = _usage_number(usage, "tps", "tokens_per_second")
    if tps is not None:
        parts.append(f"↻ TPS {tps:.1f} tok/s")
    ttft = _usage_number(usage, "ttft_s", "ttft", "first_token_s")
    if ttft is None:
        ttft_ms = _usage_number(usage, "ttft_ms")
        ttft = ttft_ms / 1000.0 if ttft_ms is not None else None
    if ttft is not None:
        parts.append(f"⚡ TTFT {ttft:.1f}s")
    duration = _usage_number(usage, "duration_s", "elapsed_s", "seconds")
    if duration is not None:
        parts.append(f"✓ {duration:.1f}s")
    input_tokens = _usage_number(usage, "input", "input_tokens", "prompt_tokens")
    if input_tokens is not None:
        parts.append(f"⬆ {_format_count(int(input_tokens))}")
    output_tokens = _usage_number(usage, "output", "output_tokens", "completion_tokens")
    if output_tokens is not None:
        parts.append(f"⬇ {_format_count(int(output_tokens))}")
    if not parts:
        return ""
    return st.muted(_truncate("(" + " | ".join(parts) + ")", w))


# ---------------------------------------------------------------------------
# 底部三列状态栏（7.2 / 7.3 #18–#22 / 7.7 render_footer_bar）
# ---------------------------------------------------------------------------
def _state_text(state: str | None, elapsed_s: float | None) -> str:
    """状态 + 本轮耗时（``✓ done 5s``）；两者都缺省返回空串。"""
    parts: list[str] = []
    if state:
        parts.append(str(state))
    if elapsed_s is not None:
        try:
            seconds = max(0.0, float(elapsed_s))
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None:
            parts.append(f"{seconds:.0f}s")
    return " ".join(parts)


def render_footer_bar(
    model: str = "",
    cwd: Path | str = ".",
    pending_todos: int = 0,
    style: Style | None = None,
    *,
    breadcrumb: str | None = None,
    branch: str | None = None,
    state: str | None = None,
    elapsed_s: float | None = None,
    used_tokens: int | None = None,
    limit_tokens: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    model_line: str | None = None,
    env_line: str | None = None,
    width: int | None = None,
) -> str:
    """底部三列状态栏 + cwd 行 + 模型行 + 最底环境行（7.4）。

    字段顺序固定：左列面包屑/分支/待办/状态耗时 → 中列菜单标记 + 进度块 +
    百分比 + ``已用/上限``（上限未知只显示已用）→ 右列出/入 token + 费用。

    参数：
        ``model`` 仅在未传 ``model_line`` 时作为兜底模型行；
        ``branch`` 为 ``None`` 时自动探测 git 分支，传空串可显式关闭；
        ``breadcrumb`` 缺省用助理名；
        ``env_line``、``model_line`` 在窄屏（``< STACK_WIDTH``）隐藏。
    返回：多行文本（状态栏、cwd、模型行、环境行）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    done_branch = detect_git_branch(cwd) if branch is None else str(branch or "")
    pending = max(0, int(pending_todos))
    crumb = breadcrumb or ASSISTANT_NAME
    if model_line is None:
        model_line = f"⌁ {model}" if model else ""

    def _left(include_pending: bool, include_elapsed: bool) -> str:
        parts = [f"🤖 {crumb}"]
        if done_branch:
            parts.append(done_branch)
        if include_pending and pending:
            parts.append(f"待办 {pending}")
        state_text = _state_text(state, elapsed_s if include_elapsed else None)
        if state_text:
            parts.append(state_text)
        return "  ".join(parts)

    def _mid(compact: bool) -> str:
        used = _positive(used_tokens)
        if used is None:
            return ""
        limit = _positive(limit_tokens)
        if compact:
            # 窄屏不画进度块：只保留已用/上限（无上限只显示已用）。
            if limit:
                return f"≡ {_format_count(used)}/{_format_count(limit)}"
            return f"≡ {_format_count(used)}"
        if limit:
            ratio = min(1.0, used / limit)
            return (
                f"≡ {_progress_bar(ratio)} {ratio * 100:.1f}%"
                f" · {_format_count(used)}/{_format_count(limit)}"
            )
        return f"≡ {_format_count(used)}"

    def _right(include_cost: bool) -> str:
        parts: list[str] = []
        take_in = _positive(input_tokens)
        if take_in is not None:
            parts.append(f"⬆{_format_count(take_in)}")
        take_out = _positive(output_tokens)
        if take_out is not None:
            parts.append(f"⬇{_format_count(take_out)}")
        if include_cost and cost_usd is not None:
            parts.append(f"${float(cost_usd):.3f}")
        return "  ".join(parts)

    def _columns(left: str, mid: str, right: str) -> str:
        """宽屏三列：左靠左、中居中留有空白、右靠右。"""
        if not mid and not right:
            return left
        if not mid:
            gap = w - _text_width(left) - _text_width(right)
            return left + " " * max(2, gap) + right
        if not right:
            return left + "  " + mid
        gap = w - _text_width(left) - _text_width(mid) - _text_width(right) - 2
        return left + "  " + mid + " " * max(2, gap) + right

    # 裁剪优先级（7.8）：先砍费用，再砍待办，再砍耗时，最后砍 token 列。
    plans = (
        (True, True, True, True),
        (False, True, True, True),
        (False, False, True, True),
        (False, False, False, True),
        (False, False, False, False),
    )
    compact = w < STACK_WIDTH
    first_line = ""
    for index, (include_cost, include_pending, include_elapsed, include_tokens) in enumerate(plans):
        left = _left(include_pending, include_elapsed)
        mid = _mid(compact)
        right = _right(include_cost) if include_tokens else ""
        last = index == len(plans) - 1
        if compact:
            candidate = "  ".join(part for part in (left, mid, right) if part)
        else:
            candidate = _columns(left, mid, right)
        if _text_width(candidate) <= w or last:
            first_line = _truncate(candidate, w)
            break

    lines = [first_line]
    cwd_text = str(cwd or "")
    if cwd_text:
        if w < STACK_WIDTH:
            cwd_text = shorten_path(cwd_text, 2)
        lines.append(st.dim(_truncate(cwd_text, w)))
    if w >= STACK_WIDTH:
        if model_line:
            lines.append(st.dim(_truncate(model_line, w)))
        if env_line:
            lines.append(st.dim(_truncate(env_line, w)))
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# 状态栏（规格 3.2，旧版单行接口，保留兼容）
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
    """生成每轮对话前的一行底部状态栏（Spec v3 4.4，兼容保留）。

    字段顺序：助理标识 → 当前模型 → 工作目录（可附 git 分支）→
    待办 pending 数 → token（网关返回 usage 后才显示，否则省略）。

    参数：
        model 为当前模型名；cwd 为当前工作目录；pending_todos 为待办数；
        git_branch 为已知分支名（``None`` 时自动探测，不可用则省略）；
        tokens 为本轮 token 数；``None`` 时不展示该字段；
        session_tokens 为会话累计 token，仅在与本轮不同时附加展示。
    返回：形如
        ``🤖 私人助理 | 模型: gpt-4o-mini | 目录: /path (main) | 待办: 3 | tokens: 128``。

    说明：v4 阶段的 REPL 已改用 :func:`render_footer_bar`（三列 + cwd/模型/环境行）；
    本函数保留给旧脚本与回归用例，签名与输出顺序不变。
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
    return st.accent(f"🔧 调用工具：{name}")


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
    """格式化助理回复（一次性模式）：去掉首尾空白并统一前缀。"""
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
# F2 启动品牌页（splash，旧版接口，保留兼容）
# ---------------------------------------------------------------------------
def render_splash(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    command_names: list[str] | tuple[str, ...] | None = None,
    style: Style | None = None,
) -> str:
    """生成交互模式启动页（Spec v3 4.2，兼容保留）。

    内容：ASCII logo、标语、关键信息行（模型/目录/待办）、命令速览；
    终端过窄时精简为两行。不包含任何 Key 或网关鉴权信息。

    v4 阶段 IV-UI 起 REPL 首屏改用 :func:`render_title_row` + :func:`render_hero`，
    本函数保留给旧脚本与回归用例。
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

    lines = [st.accent(line) for line in _SPLASH_LOGO]
    lines.append(st.bold(f"  {ASSISTANT_NAME}"))
    lines.append(st.dim(f"  {SPLASH_TAGLINE}"))
    lines.append(st.dim(f"  模型: {model_text} · 目录: {cwd} · 待办: {pending}"))
    if names:
        quick = "  ".join(f"/{name}" for name in names)
        lines.append(st.dim(f"  命令速览: {quick}"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# F3 欢迎与命令面板（旧版接口，保留兼容）
# ---------------------------------------------------------------------------
def _welcome_plain(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: Sequence[tuple[str, str]],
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
    commands: Sequence[tuple[str, str]],
    notice: str | None,
) -> str:
    """Rich 面板：会话状态表 + 命令表，统一包在一个 Panel 内。"""
    # 局部导入：仅在实际启用 Rich 时加载，避免模块级未绑定符号。
    from rich.console import Console, Group  # pyright: ignore[reportMissingImports]
    from rich.panel import Panel  # pyright: ignore[reportMissingImports]
    from rich.table import Table  # pyright: ignore[reportMissingImports]
    from rich.text import Text  # pyright: ignore[reportMissingImports]

    status = Table.grid(padding=(0, 2))
    status.add_column(style=theme.rich_style("muted"), no_wrap=True)
    status.add_column(style=theme.rich_style("text"))
    status.add_row("模型", model or "未配置")
    status.add_row("目录", str(cwd))
    status.add_row("待办", f"{max(0, int(pending_todos))} 项待完成")
    status.add_row("轮次", str(max(0, int(turns))))

    table = Table(title="命令（/help 查看全部）", title_justify="left", show_edge=False, box=None)
    table.add_column("命令", style=theme.rich_style("accent"), no_wrap=True)
    table.add_column("用途", style=theme.rich_style("text"))
    for name, description in commands:
        table.add_row(f"/{name}", description)

    body: list[Any] = [
        Text("会话状态", style=theme.rich_style("text", bold=True)),
        status,
    ]
    if notice:
        body.append(Text(f"提示：{notice}", style=theme.rich_style("warning")))
    body.append(Text(""))
    body.append(table)

    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=True,
        width=terminal_width(),
        highlight=False,
    )
    console.print(
        Panel(
            Group(*body),
            title=ASSISTANT_NAME,
            border_style=theme.rich_style("border"),
        )
    )
    return buffer.getvalue().rstrip("\n")


def render_welcome_panel(
    model: str,
    cwd: Path | str,
    pending_todos: int,
    turns: int,
    commands: Sequence[tuple[str, str]],
    notice: str | None = None,
    style: Style | None = None,
) -> str:
    """生成欢迎/命令面板（Spec v3 4.3，兼容保留）。

    优先使用 Rich ``Panel`` + ``Table``；Rich 不可用、``NO_COLOR`` 或非 TTY
    时降级为纯文本。``commands`` 直接传入 ``cli.commands.COMMAND_HELP``，
    保证命令表与 ``/help`` 同源。网关/模型异常以 ``notice`` 形式可读展示，
    本函数不抛异常。

    v4 阶段 IV-UI 起 REPL 首屏改用 :func:`render_hero`（左区 + Welcome 卡片合并），
    本函数保留给旧脚本与回归用例。
    """
    st = style or Style()
    if use_rich():
        try:
            return _welcome_rich(model, cwd, pending_todos, turns, commands, notice)
        except Exception:  # noqa: BLE001 - Rich 渲染失败时纯文本兜底
            pass
    return _welcome_plain(model, cwd, pending_todos, turns, commands, notice, st)
