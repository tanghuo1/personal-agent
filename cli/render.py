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
from math import ceil, isfinite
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
#: Header（v3 4.4 第 8 行）默认标语；与启动页标语同源。
HEADER_TAGLINE = SPLASH_TAGLINE

# ---------------------------------------------------------------------------
# Header 常量（SPEC-UI-replica-v3 4.1–4.6）
# ---------------------------------------------------------------------------
#: Header 总高：顶边框 1 + 内容 10 + 底边框 1。
HEADER_HEIGHT = 12
#: 内容行数（不含上下边框）。
HEADER_CONTENT_ROWS = 10
#: 列宽算法固定常量（v3 4.3，照抄，不自行调整）。
MIN_LEFT_WIDTH = 28
MIN_TIPS_WIDTH = 16
MAX_TIPS_WIDTH = 28
COLUMN_GAP = 3
#: Welcome 卡片最多显示的命令条数（v3 4.5 第 6–9 行）。
HEADER_MAX_COMMANDS = 4
#: Header 圆角线框字符（v3 4.2）。
_HEADER_BOX = {
    "tl": "╭",
    "tr": "╮",
    "bl": "╰",
    "br": "╯",
    "h": "─",
    "v": "│",
}
#: Header Logo 点阵：7 行 × 12 列，有效图形在第 3–6 行（v3 4.6 候选点阵）。
#: 渲染时每行 center 到左列宽再 padRight。
HEADER_LOGO: tuple[str, ...] = (
    "            ",
    "            ",
    "█████████   ",
    "   ███   ███",
    "   ███   ███",
    "   ███   ███",
    "            ",
)
#: Editor 左缩进列数（v3 8.1）。
EDITOR_FRAME_LEFT_INSET = 2
#: Working spinner 字符组（v3 14.3 待核对项 3；L3 固定 10 帧）。
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
#: Spinner 帧间隔（秒）：120ms 一帧。
SPINNER_INTERVAL_S = 0.120
#: Editor 工作态 spinner 文案模板（v3 8.1；首帧，向后兼容旧断言）。
EDITOR_WORKING_LABEL = f"{SPINNER_FRAMES[0]} working"
#: Thinking 隐藏原文时的单行摘要（L3：``thinking_off`` / debug 关闭时只看这行）。
THINKING_SUMMARY_LABEL = "…thinking…"
#: 上下文占用告警阈值（v3 7.3）：>70% warning，>90% error。
CONTEXT_WARN_RATIO = 0.70
CONTEXT_ERROR_RATIO = 0.90
#: 默认 truncate 省略号；footer 等右截断场景用 "..."（v3 7.1）。
_TRUNCATE_MARKER = "…"
_FOOTER_TRUNCATE_MARKER = "..."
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


def terminal_height(default: int = 24) -> int:
    """当前终端高度（行）；取不到时回退 ``default``。

    L2 全屏布局按宽度与高度一起分段（见 :mod:`cli.l2layout`）：
    宽度决定列宽，高度决定 Header / Footer / Editor 是否降级。
    """
    try:
        return shutil.get_terminal_size((80, default)).lines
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
    """单个字符的显示宽度（v3 10.1）：东亚宽/全角按 2 列，emoji 按终端宽规则。

    规则：
    - 组合符号（``unicodedata.combining``）与零宽字符计 0 列；
    - ``east_asian_width`` 为 ``W``（含绝大多数 emoji）或 ``F``（全角）计 2 列；
    - 其余（含 emoji 变体选择符、零宽连接符）按 0/1 列。
    """
    if not char:
        return 0
    if unicodedata.combining(char):
        return 0
    if char in _ZERO_WIDTH_CHARS:
        return 0
    if unicodedata.east_asian_width(char) in ("W", "F"):
        return 2
    return 1


#: 不占显示宽度的控制/连接字符（emoji ZWJ 序列与变体选择符）。
_ZERO_WIDTH_CHARS = frozenset(
    chr(code)
    for code in (
        0x200B,
        0x200C,
        0x200D,
        0x200E,
        0x200F,
        0x2060,
        0xFE0E,
        0xFE0F,
    )
)


def _text_width(text: str) -> int:
    """字符串显示宽度（忽略 ANSI 转义，中文按 2 列）。"""
    plain = _ANSI_RE.sub("", str(text))
    return sum(_char_width(char) for char in plain)


def _truncate(text: str, limit: int, *, marker: str = _TRUNCATE_MARKER) -> str:
    """按显示宽度截断，超出部分以省略号标注（ANSI 转义原样保留、不占宽度）。

    ``marker`` 缺省 ``…``；footer 等右截断场景可传 ``"..."``（v3 7.1）。
    """
    raw = str(text)
    limit = max(0, int(limit))
    if _text_width(raw) <= limit:
        return raw
    marker_width = _text_width(marker)
    if limit <= marker_width:
        return marker[: max(0, limit)]
    out: list[str] = []
    used = 0
    index = 0
    budget = limit - marker_width
    while index < len(raw):
        match = _ANSI_RE.match(raw, index)
        if match is not None:
            out.append(match.group(0))
            index = match.end()
            continue
        char = raw[index]
        width = _char_width(char)
        if used + width > budget:
            break
        out.append(char)
        used += width
        index += 1
    # 保留残余 ANSI 转义，避免丢复位后污染后续行。
    # 先丢掉尾部零宽字符（ZWJ / 变体选择符）：截断点恰好落在 emoji 组合序列中间时
    # 不能留下悬空的连接符，否则终端会把省略号拼进上一个 emoji（窄屏截断细节）。
    while out and _char_width(out[-1]) == 0:
        out.pop()
    for match in _ANSI_RE.finditer(raw, index):
        out.append(match.group(0))
    suffix = theme.ANSI_RESET if _ANSI_RE.search(raw) else ""
    return "".join(out) + marker + suffix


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


def _format_cost_usd(value: Any) -> str:
    """费用格式化：``$0.0012``（4–6 位小数）；不可用返回空串（调用方省略）。

    小数位口径：正常量级 4 位；小于 $0.001 时用 5 位；更小时用 6 位
    （避免真实费用被四舍五入成 $0.0000）。金额为 0 时显示 ``$0.0000``。
    """
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if not isfinite(number):
        return ""
    if number <= 0:
        return "$0.0000"
    magnitude = abs(number)
    if magnitude >= 0.001:
        return f"${number:.4f}"
    if magnitude >= 0.00001:
        return f"${number:.5f}"
    return f"${number:.6f}"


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

    # -- v3 新增语义方法（SPEC-UI-replica-v3 第 3 节）----------------------
    def text(self, text: str) -> str:
        """主文字、不加粗（助手正文，v3 6.2：不得整体 bold）。"""
        return self._wrap(text, "text")

    def faint(self, text: str) -> str:
        """更深一层次要色：路径、元信息、footer、``[Copy]`` 默认色（v3 3.1 dim）。"""
        return self._wrap(text, "dim")

    def border_accent(self, text: str) -> str:
        """强调边框（v3 3.1）；Header/Editor 边框实际优先用 ``accent``。"""
        return self._wrap(text, "border_accent")

    def border_muted(self, text: str) -> str:
        """次要分隔线（v3 3.1）。"""
        return self._wrap(text, "border_muted")

    def block(
        self,
        text: str,
        token: str = "text",
        bg_token: str | None = None,
        *,
        bold: bool = False,
    ) -> str:
        """局部组件底色包装（v3 3.4：只用于局部行，不铺满终端）。

        关闭颜色时原样返回，不输出任何背景 ANSI。
        """
        if not self.enabled or not text:
            return text
        prefix = theme.ansi_block(token, bg_token, bold=bold)
        return f"{prefix}{text}{theme.ANSI_RESET}"

    # -- L3：thinking 行（v3 3.5）-----------------------------------------
    def thinking(self, text: str, level: str | None = None) -> str:
        """thinking 行：级别色 + 斜体（v3 3.5，缺省回退 ``thinking_off`` 灰）。

        关闭颜色时原样返回纯文本（非 TTY / ``NO_COLOR`` 零 ANSI）。
        """
        if not self.enabled or not text:
            return text
        token = theme.thinking_token(level)
        return f"{theme.ansi(token, italic=True)}{text}{theme.ANSI_RESET}"

    def code_block_border(self, text: str) -> str:
        """代码框边线（v3 3.3 / 6.4：``md_code_block_border`` 边框色）。"""
        return self.block(text, "md_code_block_border")

    def code_block_body(self, text: str) -> str:
        """代码行（v3 3.3：``md_code_block`` 绿色）。"""
        return self.block(text, "md_code_block")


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

    兼容保留：v3 起 Header 改用 :func:`render_header`（12 行双列）；本函数只服务旧调用点。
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

    兼容保留：v3 起首屏改用 :func:`render_header`（12 行圆角框 + 7 行 Logo +
    命令卡片）；本函数只服务旧调用点与回归用例。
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
# Header（v3 第 4 节：12 行双列，``render_header``）
# ---------------------------------------------------------------------------
def header_columns(inner_width: int) -> tuple[int, int, bool]:
    """v3 4.3 列宽算法（常量与分支逐行照抄，不自行调整）。

    返回 ``(left, right, use_tips)``；``use_tips`` 为 ``False`` 时右列不出现。
    参考值：``W=100 → inner=98 → right=27, left=68``。
    """
    width = int(inner_width)
    if width <= 0:
        return 0, 0, False
    if width < MIN_LEFT_WIDTH + COLUMN_GAP + MIN_TIPS_WIDTH:
        return width, 0, False
    right = min(MAX_TIPS_WIDTH, max(MIN_TIPS_WIDTH, round(width * 0.28)))
    left = width - COLUMN_GAP - right
    if left < MIN_LEFT_WIDTH:
        left = MIN_LEFT_WIDTH
        right = width - COLUMN_GAP - left
    if left <= right:
        left = ceil((width - COLUMN_GAP) * 0.65)
        right = width - COLUMN_GAP - left
    if right < MIN_TIPS_WIDTH or left < MIN_LEFT_WIDTH:
        return width, 0, False
    return left, right, True


def display_cwd(cwd: Path | str) -> str:
    """当前目录的展示形式：home 目录前缀替为 ``~``（v3 4.4 第 10 行）。"""
    text = str(cwd or "")
    if not text:
        return ""
    try:
        home = str(Path.home())
    except Exception:  # noqa: BLE001 - 取不到 home 时原样展示
        return text
    if not home:
        return text
    for separator in (os.sep, "/"):
        prefix = home.rstrip("\\/") + separator
        if text.startswith(prefix):
            return "~" + separator + text[len(prefix) :]
    if text.rstrip("\\/") == home.rstrip("\\/"):
        return "~"
    return text


def _header_logo_rows(logo: Sequence[str], width: int, st: Style) -> list[str]:
    """Logo 7 行：每行补齐到 12 列，再 center 到左列宽并 padRight（v3 4.6）。"""
    rows: list[str] = []
    for raw in logo:
        text = str(raw)
        if _text_width(text) > width:
            text = _truncate(text, width)
        rows.append(st.accent(_pad(text, max(1, int(width)), "center")))
    return rows


def _header_left_rows(
    tagline: str,
    model_line: str,
    cwd_text: str,
    logo: Sequence[str],
    width: int,
    st: Style,
) -> list[str]:
    """左列 10 行：Logo 7 行 + 标语 + 模型行 + 目录行，整块居中（v3 4.4）。"""
    width = max(1, int(width))
    rows = _header_logo_rows(logo, width, st)
    rows.append(st.bold(_pad(_truncate(tagline, width), width, "center")) if tagline else "")
    rows.append(st.muted(_pad(_truncate(model_line, width), width, "center")) if model_line else "")
    rows.append(st.faint(_pad(_truncate(cwd_text, width), width, "center")) if cwd_text else "")
    return rows


def _header_right_rows(
    brand: str,
    commands: Sequence[str],
    width: int,
    st: Style,
) -> list[str]:
    """右列 10 行：Welcome 卡片，命令只列名称（v3 4.5）。"""
    width = max(1, int(width))
    rule = _HEADER_BOX["h"] * max(8, min(width, 22))
    rows: list[str] = [
        "",
        st.block("Welcome", "accent", bold=True),
        st.muted(_truncate(f"Ask {brand} anything", width)),
        st.accent(_truncate(rule, width)),
        st.block("Commands", "accent", bold=True),
    ]
    for name in list(commands)[:HEADER_MAX_COMMANDS]:
        rows.append(st.muted(_truncate(f"/{name}", width)))
    while len(rows) < HEADER_CONTENT_ROWS - 1:
        rows.append("")
    rows.append("")
    return rows[:HEADER_CONTENT_ROWS]


def _header_top_border(width: int, brand: str, version: str, st: Style) -> str:
    """顶边框：标题位 ``╭─── <品牌名> v<版本号> ─────╮``（v3 4.2）。"""
    box = _HEADER_BOX
    inner = max(0, int(width) - 2)
    lead = f"{box['h']}{box['h']}{box['h']} "
    title_plain = f"{brand} v{version}" if version else brand
    tail = " "
    used = _text_width(lead) + _text_width(title_plain) + _text_width(tail)
    fill = inner - used
    if width < 8 or not brand or fill < 0:
        return st.accent(box["tl"] + box["h"] * inner + box["tr"])
    head = st.accent(box["tl"] + lead) + st.block(brand, "accent", bold=True)
    if version:
        head += st.accent(" ") + st.text(f"v{version}")
    head += st.accent(" " + box["h"] * fill + box["tr"])
    return head


def render_header(
    version: str | None = None,
    *,
    name: str | None = None,
    tagline: str = HEADER_TAGLINE,
    model_line: str = "",
    cwd: Path | str = ".",
    welcome_commands: Sequence[Any] | None = None,
    logo: Sequence[str] | None = None,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Header：圆角框，三档宽度分级（SPEC-UI-replica-v3 第 4 节 + 10.2）。

    - ``W >= 100``：按 4.3 算法双列（``顶边框 1 + 内容 10 + 底边框 1 = 12`` 行）；
      参考值 ``W=100 → right=27, left=68``。
    - ``70 <= W < 100``：堆叠（10.2）——左列（Logo 7 行 + 标语 + 模型行 + 目录行）
      整块在上，中间空 1 行，Welcome 卡片在下，不预留空白行。
    - ``W < 70``：纯文本行序列，不画边框。

    左列文字整块居中；右列为 Welcome 卡片（命令只列名称，最多 4 条）。

    参数：
        version 缺省取 :func:`read_version`；传空串则标题位不显示版本；
        welcome_commands 接受 ``(命令名, 描述)`` 或纯命令名，描述不进入卡片；
        cwd 会做 home → ``~`` 替换（v3 4.4）。

    非 TTY / 不允许画边框时退化为纯文本行序列（无边框、无圆圈字符）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(8, int(width))
    brand = name or ASSISTANT_NAME
    resolved_version = read_version() if version is None else str(version)
    logo_rows = list(logo if logo is not None else HEADER_LOGO)
    command_names = [
        str(item[0] if isinstance(item, (tuple, list)) and item else item).lstrip("/")
        for item in (welcome_commands or ())
    ]
    command_names = [name for name in command_names if name][:HEADER_MAX_COMMANDS]
    cwd_text = display_cwd(cwd)

    if not box_enabled() or w < STACK_WIDTH:
        # v3 10.2：`<70` 列（或非 TTY / NO_COLOR 管道）退化为纯文本行序列，不画边框。
        # Logo 点阵宽 12 列，``w < 12`` 时无法成形，直接略去（避免折行错位）。
        lines = [st.accent(row.rstrip()) for row in logo_rows if row.strip() and w >= 12]
        if tagline:
            lines.append(st.bold(_truncate(tagline, w)))
        if model_line:
            lines.append(st.muted(_truncate(model_line, w)))
        if cwd_text:
            lines.append(st.faint(_truncate(cwd_text, w)))
        if command_names:
            lines.append(st.block("Welcome", "accent", bold=True))
            lines.append(st.muted(_truncate(f"Ask {brand} anything", w)))
            lines.append(st.accent(_HEADER_BOX["h"] * max(8, min(w, 22))))
            lines.append(st.block("Commands", "accent", bold=True))
            lines.append(st.muted(_truncate(", ".join(f"/{n}" for n in command_names), w)))
        return "\n".join(lines)

    inner = max(0, w - 2)
    box = _HEADER_BOX
    body: list[str] = []
    if w >= WIDE_WIDTH:
        # >=100：“4.3 列宽算法”双列（参考值 W=100 → right=27, left=68）。
        left_width, right_width, use_tips = header_columns(inner)
        if not use_tips or right_width <= 0:
            left_width, right_width, use_tips = inner, 0, False
        left_rows = _header_left_rows(tagline, model_line, cwd_text, logo_rows, left_width, st)
        right_rows = (
            _header_right_rows(brand, command_names, right_width, st) if use_tips else []
        )
        gap = st.accent(" " + box["v"] + " ") if use_tips else ""
        for index in range(HEADER_CONTENT_ROWS):
            left = _pad(left_rows[index] if index < len(left_rows) else "", left_width)
            if use_tips:
                right = _pad(right_rows[index] if index < len(right_rows) else "", right_width)
                body.append(left + gap + right)
            else:
                body.append(left)
    else:
        # 70–99：“10.2 堆叠”：左列整块在上，中间空 1 行，Welcome 卡片在下。
        left_rows = _header_left_rows(tagline, model_line, cwd_text, logo_rows, inner, st)
        body.extend(_pad(row, inner) for row in left_rows)
        card_rows = list(_header_right_rows(brand, command_names, inner, st)) if command_names else []
        while card_rows and not card_rows[0].strip():
            card_rows.pop(0)
        while card_rows and not card_rows[-1].strip():
            card_rows.pop()
        if card_rows:
            body.append(_pad("", inner))
            body.extend(_pad(row, inner) for row in card_rows)
    return "\n".join(
        [
            _header_top_border(w, brand, resolved_version, st),
            *[st.accent(box["v"]) + row + st.accent(box["v"]) for row in body],
            st.accent(box["bl"] + box["h"] * inner + box["br"]),
        ]
    )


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


def _wrap_item_rows(
    items: Sequence[str], first_width: int, cont_width: int, max_lines: int = 2
) -> tuple[list[list[str]], int]:
    """把条目按显示宽度分到最多 ``max_lines`` 行（返回每行条目与剩余数）。

    与 :func:`_wrap_items` 的区别：不在此处拼接颜色，只返回纯文本行内条目，
    让调用方逐条上色（名称 accent、路径/注记 dim，v3 5.1）。
    """
    rows: list[list[str]] = []
    consumed = 0
    limit = max(1, int(first_width))
    while consumed < len(items) and len(rows) < max_lines:
        row: list[str] = []
        used = 0
        while consumed < len(items):
            item = str(items[consumed])
            separator = 2 if row else 0
            need = separator + _text_width(item)
            if row and used + need > limit:
                break
            if not row and _text_width(item) > limit:
                item = _truncate(item, limit)
                need = _text_width(item)
            row.append(item)
            used += need
            consumed += 1
        rows.append(row)
        limit = max(1, int(cont_width))
    return rows, len(items) - consumed


def _paint_section_item(st: Style, item: str) -> str:
    """分区条目上色：资源名 accent，文件路径与 ``(注记)`` 用 dim（v3 5.1）。"""
    text = str(item)
    if not text:
        return text
    if "/" in text or "\\" in text:
        return st.faint(text)
    head, note = text, ""
    if text.rstrip().endswith(")") and "(" in text:
        index = text.rindex("(")
        # 只有尾部括号注记才拆色；名称里的括号保持原样。
        if index > 0:
            head, note = text[:index], text[index:]
    painted = st.accent(head)
    return painted + st.faint(note) if note else painted


def render_sections(
    sections: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """元信息分区：``[Skills]`` / ``[Prompts]`` / ``[Extensions]`` 一行式（v3 5.1）。

    规则：标签 dim、资源名 accent、路径与注记 dim；分区之间空 1 行；
    超宽自动换行，最多两行，超出部分以 ``+N`` 提示；空注册表整区隐藏。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    blocks: list[str] = []
    for raw_section in sections:
        label, items = _coerce_section(raw_section)
        cleaned = [item for item in items if item.strip()]
        if not label or not cleaned:
            continue
        prefix = f"[{label}]"
        first_width = max(8, w - _text_width(prefix) - 1)
        rows, leftover = _wrap_item_rows(cleaned, first_width, max(8, w - 2), max_lines=2)
        lines: list[str] = []
        for index, row in enumerate(rows):
            body = ", ".join(_paint_section_item(st, item) for item in row)
            if index == 0:
                lines.append(st.faint(prefix) + " " + body)
            else:
                lines.append("  " + body)
            if index == len(rows) - 1 and leftover:
                lines[-1] += st.faint(f" +{leftover}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_warning_tree(
    warnings: Iterable[Any],
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """Skill 冲突警告树（v3 5.3）。

    入参每项形如 ``{"name": "swarm", "entries": [{"path": "...",
    "selected": True, "skipped": False, "note": "auto (user)"}]}``；
    也容忍逐条平铺的 ``{"name", "path", "skipped"}`` 与纯字符串。

    样式：``[Skill warnings]`` 标签 dim；汇总行 ``⚠ N skill warning:`` 用 warning；
    明细行缩进 2 空格、``×`` 开头，名称 text、路径与 ``(skipped)`` dim。
    无冲突时返回空串（整区隐藏）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    details: list[tuple[str, str, bool, str]] = []
    for raw in warnings:
        if isinstance(raw, dict):
            name = str(raw.get("name") or "")
            entries = list(raw.get("entries") or [])
            if not entries:
                details.append(
                    (
                        name,
                        str(raw.get("path") or ""),
                        bool(raw.get("skipped")) or not bool(raw.get("selected", True)),
                        str(raw.get("note") or "").strip(),
                    )
                )
                continue
        else:
            name, entries = str(raw), []
        if not entries and name and not isinstance(raw, dict):
            details.append((name, "", False, ""))
        for entry in entries:
            if isinstance(entry, dict):
                details.append(
                    (
                        name,
                        str(entry.get("path") or ""),
                        bool(entry.get("skipped")) or not bool(entry.get("selected", True)),
                        str(entry.get("note") or "").strip(),
                    )
                )
            else:
                details.append((name, str(entry), False, ""))
    details = [item for item in details if any(part for part in item)]
    if not details:
        return ""
    out: list[str] = [
        st.faint("[Skill warnings]"),
        st.yellow(_truncate(f"⚠ {len(details)} skill warning:", w)),
    ]
    for name, path, skipped, note in details:
        tail = st.faint(" (skipped)") if skipped else ""
        note_text = st.faint(f" {note}") if note else ""
        head = "  " + st.accent("×") + " " + st.text(_truncate(name, max(1, w - 4)))
        room = max(1, w - _text_width(head) - _text_width(tail) - _text_width(note_text) - 2)
        body = head
        if path:
            body += "  " + st.faint(_truncate(path, room))
        out.append(body + note_text + tail)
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

#: Markdown 行内标记（行内代码 / 链接）；只上色，不删字符（v3 3.3 / 6.2）。
_MD_INLINE_RE = re.compile(r"`([^`]+)`|\[([^\]]+)\]\(([^)]*)\)")
_MD_HEADING_RE = re.compile(r"^(#{1,6})(\s+)(.*)$")
_MD_BULLET_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])(\s+)(.*)$")
_MD_QUOTE_RE = re.compile(r"^(\s*>+\s?)(.*)$")
_MD_HR_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")


#: Markdown 围栏行（``` / ~~~ 开头，可带语言名）。
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([^\s`~]*)\s*$")


@dataclass
class MarkdownBlock:
    """助手消息切出来的一个块（L3 代码块框线 / Copy 用）。

    属性：
        kind: ``text``（普通 Markdown 行）或 ``code``（围栏代码块）；
        lines: 块内原始行（``code`` 不含围栏行）；
        lang: 围栏的语言名（空串 = 无语言）。
    """

    kind: str = "text"
    lines: list[str] = field(default_factory=list)
    lang: str = ""

    @property
    def body(self) -> str:
        """块的纯文本内容（代码块即复制原文，不含围栏）。"""
        return "\n".join(self.lines)


def split_markdown_blocks(text: str) -> list[MarkdownBlock]:
    """把助手 Markdown 原文切成普通文本块与代码块（不重排、不改内容）。

    围栏未闭合时把剩余行整体当代码块（不丢用户/模型内容）；
    相邻普通行合并成一个 ``text`` 块，便于上层按块渲染。
    """
    blocks: list[MarkdownBlock] = []
    pending: list[str] = []
    in_code = False
    fence = ""
    code_lines: list[str] = []
    lang = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not in_code and (stripped.startswith("```") or stripped.startswith("~~~")):
            match = _MD_FENCE_RE.match(line)
            if pending:
                blocks.append(MarkdownBlock(kind="text", lines=pending))
                pending = []
            in_code = True
            fence = (match.group(1)[0] if match else "`")
            lang = (match.group(2) if match else "") or ""
            code_lines = []
            continue
        if in_code:
            if stripped.startswith(fence * 3):
                blocks.append(MarkdownBlock(kind="code", lines=code_lines, lang=lang))
                in_code = False
                code_lines = []
                continue
            code_lines.append(line)
            continue
        pending.append(line)
    if in_code:
        blocks.append(MarkdownBlock(kind="code", lines=code_lines, lang=lang))
    elif pending:
        blocks.append(MarkdownBlock(kind="text", lines=pending))
    return blocks


def code_block_head(
    lang: str = "",
    *,
    width: int,
    style: Style | None = None,
    label: str = COPY_LABEL,
) -> str:
    """代码块标题栏（v3 6.4 / L3）：``╭─ ts ───── [Copy] ╮``。

    边框走 ``md_code_block_border``；语言名 ``md_code_block``；``[Copy]`` 默认 dim。
    窄屏（<70 列）优先保留 ``[Copy]``：先丢语言名，再按**显示宽度**截断，
    中文/emoji 不会被切开（:func:`_truncate` 按字符宽度收口）。
    """
    st = style or Style()
    w = max(6, int(width))
    label_text = f" {label} ╮"

    def _lead(lang_value: str) -> str:
        """标题栏左侧骨架：``╭─ lang ``（无语言名时只有 ``╭─ ``）。"""
        return f"╭─ {lang_value} " if lang_value else "╭─ "

    lang_text = str(lang or "")
    lead = _lead(lang_text)
    if w - _text_width(lead) - _text_width(label_text) < 1:
        # 放不下语言名：只留 ``╭─ [Copy] ╮`` 骨架。
        lang_text = ""
        lead = _lead("")
    fill = w - _text_width(lead) - _text_width(label_text)
    if fill < 1:
        # 极窄：先退成``╭[Copy]╮``，再不行只留 ``[Copy]``（按显示宽度截断）。
        compact = f"╭{label}╮"
        if _text_width(compact) > w:
            compact = label
        return st.code_block_border(_truncate(compact, w))
    styled_lead = st.code_block_border("╭─ ")
    if lang_text:
        styled_lead += st.code_block_body(lang_text) + " "
    return (
        styled_lead
        + st.code_block_border("─" * fill)
        + " "
        + st.faint(label)
        + st.code_block_border(" ╮")
    )


def code_block_foot(*, width: int, style: Style | None = None) -> str:
    """代码块底边框 ``╰──╯``（宽度与标题栏一致）。"""
    st = style or Style()
    w = max(2, int(width))
    return st.code_block_border("╰" + "─" * max(0, w - 2) + "╯")


def render_code_block(
    lang: str,
    code: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """完整代码块（标题栏 + 代码行 + 底边框）；L1 无框路径的纯文本降级见下。"""
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    lines = [code_block_head(lang, width=w, style=st)]
    for line in str(code or "").splitlines() or [""]:
        lines.append(st.code_block_body(_truncate(line, w)))
    lines.append(code_block_foot(width=w, style=st))
    return "\n".join(lines)


def render_thinking(
    text: str,
    level: str | None = None,
    *,
    width: int | None = None,
    style: Style | None = None,
    hidden: bool = False,
) -> str:
    """Thinking 行（v3 3.5 / L3）：置灰斜体 + 级别色。

    - ``hidden=True``（``thinking_off`` 或 debug 关闭）时只留一行
      ``…thinking…`` 摘要，不输出原文；
    - 否则按显示宽度折行，每行都是级别色的斜体；
    - 关闭颜色时是纯文本（非 TTY 零 ANSI）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if hidden or not body:
        return st.thinking(THINKING_SUMMARY_LABEL, level)
    return "\n".join(
        st.thinking(_truncate(line, w), level) for line in _wrap_text(body, w)
    )


#: 助手消息行的类型（L3：代码块头部/底部需要挂 Copy 鼠标区域）。
ASSISTANT_ROW_TEXT = "text"
ASSISTANT_ROW_CODE_HEAD = "code_head"
ASSISTANT_ROW_CODE_BODY = "code_body"
ASSISTANT_ROW_CODE_FOOT = "code_foot"


def render_assistant_rows(
    text: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> list[tuple[str, str]]:
    """助手消息逐行渲染，带行类型（``[(kind, ansi_line), ...]``）。

    L3 起围栏代码块渲染成 ``╭─ lang ── [Copy] ╮`` + 代码行 + ``╰──╯``；
    上层（:mod:`cli.messages`）据 ``code_head`` 行挂鼠标 Copy 区域，
    复制文本从 :func:`split_markdown_blocks` 拿到（不含围栏）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return []
    rows: list[tuple[str, str]] = []
    for block in split_markdown_blocks(body):
        if block.kind == "code":
            rows.append(
                (ASSISTANT_ROW_CODE_HEAD, code_block_head(block.lang, width=w, style=st))
            )
            for line in block.lines:
                rows.append(
                    (ASSISTANT_ROW_CODE_BODY, st.code_block_body(_truncate(line, w)))
                )
            rows.append((ASSISTANT_ROW_CODE_FOOT, code_block_foot(width=w, style=st)))
            continue
        for line in _wrap_text(block.body, w):
            rows.append((ASSISTANT_ROW_TEXT, _style_md_line(st, line)))
    return rows


def spinner_char(index: int = 0) -> str:
    """Spinner 第 ``index`` 帧字符（模 10 循环）。"""
    return SPINNER_FRAMES[int(index) % len(SPINNER_FRAMES)]


def working_label(index: int = 0) -> str:
    """Editor 顶边框的工作态文案 ``⠙ working``（L3 spinner 帧）。"""
    return f"{spinner_char(index)} working"


def render_user_message(
    text: str,
    copy_label: bool = True,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """用户消息块（v3 6.1）。

    整行 ``user_message_bg`` 底色、左右各 1 空格 padding，文字 ``user_message_text``；
    ``[Copy]`` 在块下方右对齐、默认 dim。关闭颜色时不输出任何背景 ANSI，
    只保留布局空格。

    ``[Copy]`` 只是视觉标签；真正的复制由 ``/copy-last`` 承担，不做可点击控件。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    body = str(text or "").strip()
    if not body:
        return ""
    inner = max(4, w - 2)
    lines = [
        st.block(
            " " + _pad(_truncate(line, inner), inner) + " ",
            "user_message_text",
            "user_message_bg",
        )
        for line in _wrap_text(body, inner)
    ]
    if copy_label:
        lines.append(st.faint(_pad(COPY_LABEL, w, "right")))
    return "\n".join(lines)


def _style_md_line(st: Style, line: str) -> str:
    """单行 Markdown 上色（v3 3.3）；关闭颜色时原样返回。"""
    if not st.enabled or not line:
        return line
    if _MD_HR_RE.match(line):
        return st.block(line, "md_hr")
    heading = _MD_HEADING_RE.match(line)
    if heading is not None:
        marks, gap, rest = heading.groups()
        return st.block(marks, "md_heading", bold=True) + gap + st.block(rest, "md_heading")
    quote = _MD_QUOTE_RE.match(line)
    if quote is not None:
        prefix, rest = quote.groups()
        return st.block(prefix, "md_quote") + _style_md_inline(st, rest, fallback="md_quote")
    bullet = _MD_BULLET_RE.match(line)
    if bullet is not None:
        indent, mark, gap, rest = bullet.groups()
        return (
            indent
            + st.block(mark, "md_list_bullet")
            + gap
            + _style_md_inline(st, rest, fallback="text")
        )
    return _style_md_inline(st, line, fallback="text")


def _style_md_inline(st: Style, text: str, *, fallback: str = "text") -> str:
    """行内代码 / 链接上色；其余文字用 ``fallback`` 令牌。"""
    if not st.enabled or not text:
        return text
    out: list[str] = []
    last = 0
    for match in _MD_INLINE_RE.finditer(text):
        out.append(st.block(text[last : match.start()], fallback))
        if match.group(1) is not None:
            out.append(st.block(match.group(0), "md_code"))
        else:
            label, url = match.group(2), match.group(3) or ""
            out.append(st.block(label, "md_link"))
            out.append(st.block("(", "md_link_url") + st.block(url, "md_link_url") + st.block(")", "md_link_url"))
        last = match.end()
    out.append(st.block(text[last:], fallback))
    return "".join(out)


def render_assistant_message(
    text: str,
    *,
    width: int | None = None,
    style: Style | None = None,
) -> str:
    """助手消息块（v3 6.2）：无底色、无头像、无标题头、不整体 bold。

    正文常规字重；Markdown 按 v3 3.3 令牌上色：标题 warning、行内代码 accent、
    代码块绿 + muted 边框、列表符号 accent、链接 link。关闭颜色时输出纯文本。
    L3 起围栏代码块走标题栏 + ``[Copy]``（见 :func:`render_assistant_rows`）。
    """
    return "\n".join(
        line for _kind, line in render_assistant_rows(text, width=width, style=style)
    )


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
    """回复下的性能条（v3 9.4）：字段顺序固定，缺数据字段省略（不显示 0）。

    顺序：``↻ TPS … | ⚡ TTFT … | ✓ 耗时 …s | ⬆ 输入 | ⬇ 输出``。
    - ``usage`` 平铺字段或嵌套在 ``usage`` / ``metrics`` 子字典里都能读到；
    - TPS 缺失时按 ``n 9.2`` 用输出 token / 耗时计算，两者任一缺失则省略；
    - TTFT 缺失时省略（不伪造）；小于 1s 时以毫秒显示。
    没有任何可用字段时返回空串（整行不打印）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    source = usage
    if isinstance(usage, dict):
        nested = usage.get("metrics") or usage.get("usage")
        if isinstance(nested, dict):
            source = {**nested, **{k: v for k, v in usage.items() if k not in ("metrics", "usage")}}
    parts: list[str] = []
    duration = _usage_number(source, "duration_s", "elapsed_s", "seconds")
    output_tokens = _usage_number(source, "output", "output_tokens", "completion_tokens")
    tps = _usage_number(source, "tps", "tokens_per_second")
    if tps is None and output_tokens is not None and duration is not None:
        tps = output_tokens / duration
    if tps is not None:
        parts.append(f"↻ TPS {tps:.1f} tok/s")
    ttft = _usage_number(source, "ttft_s", "ttft", "first_token_s")
    if ttft is None:
        ttft_ms = _usage_number(source, "ttft_ms")
        if ttft_ms is not None:
            ttft = ttft_ms / 1000.0
            if ttft < 1.0:
                parts.append(f"⚡ TTFT {ttft_ms:.0f}ms")
                ttft = None
    if ttft is not None:
        parts.append(f"⚡ TTFT {ttft:.1f}s")
    if duration is not None:
        parts.append(f"✓ {duration:.1f}s")
    input_tokens = _usage_number(source, "input", "input_tokens", "prompt_tokens")
    if input_tokens is not None:
        parts.append(f"⬆ {_format_count(int(input_tokens))}")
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
    version: str | None = None,
    provider: str | None = None,
    skills: int | None = None,
    prompts: int | None = None,
    mcp_online: int | None = None,
    gateway_online: bool | None = None,
    permission: str | None = None,
    packaged: str | bool | None = None,
    width: int | None = None,
) -> str:
    """底部三列状态栏 + cwd 行 + 模型行 + 最底环境行（v3 7.1 / 7.3）。

    字段顺序固定：左列面包屑（可带版本）/分支/待办/状态耗时 → 中列菜单标记 +
    进度块 + 百分比 + ``已用/上限``（上限未知只显示已用）→ 右列出/入 token + 费用。

    参数：
        ``model`` 仅在未传 ``model_line`` 时作为兜底模型行；
        ``branch`` 为 ``None`` 时自动探测 git 分支，传空串可显式关闭；
        ``breadcrumb`` 缺省用助理名；
        ``env_line``、``model_line`` 在窄屏（``< STACK_WIDTH``）隐藏；
        v3 新增（全部为可选项，缺省不输出、不改变旧调用点行为）：
        ``version`` 版本号、``provider`` 供模型段拼接 ``provider/model``、
        ``skills`` / ``prompts`` 计数、``mcp_online`` MCP 在线数、
        ``gateway_online`` 网关状态、``permission`` 权限模式、``packaged`` 打包态。

    上下文占用 >70% 用 warning、>90% 用 error（v3 7.3）；宽度超限先截右并 ``...``。
    返回：多行文本（状态栏、cwd、模型行、环境行）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(20, int(width))
    done_branch = detect_git_branch(cwd) if branch is None else str(branch or "")
    pending = max(0, int(pending_todos))
    crumb = breadcrumb or ASSISTANT_NAME
    if model_line is None:
        model_line = f"⌁ {model}" if model else ""
    if provider and model and "/" not in str(model) and not str(model_line or "").startswith(
        f"{provider}/"
    ):
        # provider/model 拼接（v3 7.2 扩展模型段）；不重复已经带前缀的字符串。
        model_line = f"⌁ {provider}/{model}"

    def _left(include_pending: bool, include_elapsed: bool) -> str:
        parts = [f"🤖 {crumb}"]
        if version:
            parts[0] += st.faint(f" v{version}")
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
            body = (
                f"≡ {_progress_bar(ratio)} {ratio * 100:.1f}%"
                f" · {_format_count(used)}/{_format_count(limit)}"
            )
            if ratio > CONTEXT_ERROR_RATIO:
                return st.red(body)
            if ratio > CONTEXT_WARN_RATIO:
                return st.yellow(body)
            return body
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
            # 价格缺失时整段省略（不写 $0.00）；有真实金额才显示。
            cost_text = _format_cost_usd(cost_usd)
            if cost_text:
                parts.append(cost_text)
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
            first_line = _truncate(candidate, w, marker=_FOOTER_TRUNCATE_MARKER)
            break

    lines = [first_line]
    cwd_text = display_cwd(cwd)
    if cwd_text:
        if w < STACK_WIDTH:
            cwd_text = shorten_path(cwd_text, 2)
        lines.append(st.faint(_truncate(cwd_text, w, marker=_FOOTER_TRUNCATE_MARKER)))
    if w >= STACK_WIDTH:
        if model_line:
            lines.append(st.muted(_truncate(model_line, w, marker=_FOOTER_TRUNCATE_MARKER)))
        status_line = _footer_status_line(
            st,
            skills=skills,
            prompts=prompts,
            mcp_online=mcp_online,
            gateway_online=gateway_online,
            permission=permission,
            packaged=packaged,
        )
        env_text = " ".join(part for part in (str(env_line or "").strip(),) if part)
        if env_text and status_line:
            combined = st.faint(env_text) + st.faint(" · ") + status_line
        elif env_text:
            combined = st.faint(env_text)
        else:
            combined = status_line
        if combined:
            lines.append(_truncate(combined, w, marker=_FOOTER_TRUNCATE_MARKER))
    return "\n".join(line for line in lines if line)


def _footer_status_line(
    st: Style,
    *,
    skills: int | None = None,
    prompts: int | None = None,
    mcp_online: int | None = None,
    gateway_online: bool | None = None,
    permission: str | None = None,
    packaged: str | bool | None = None,
) -> str:
    """Footer 环境段的 v3 新增字段拼接（v3 7.2/7.3）；全部缺省时返回空串。"""
    parts: list[str] = []
    counts: list[str] = []
    if skills is not None:
        counts.append(f"skills {max(0, int(skills))}")
    if prompts is not None:
        counts.append(f"prompts {max(0, int(prompts))}")
    if counts:
        parts.append(st.muted(" · ".join(counts)))
    if mcp_online is not None:
        count = max(0, int(mcp_online))
        parts.append(st.muted(f"MCP {count} online"))
    if gateway_online is True:
        parts.append(st.green("网关 online"))
    elif gateway_online is False:
        parts.append(st.red("网关 offline"))
    if permission:
        parts.append(st.muted(f"权限 {permission}"))
    if packaged:
        label = packaged if isinstance(packaged, str) else "打包态"
        if str(label).strip():
            parts.append(st.muted(str(label).strip()))
    return st.faint(" · ").join(parts)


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


def _tool_line(text: str, token: str, bg: str, st: Style, width: int) -> str:
    """工具行公共包装：次要色单行 + 状态底色（v3 6.3）。

    不画气泡、不加标题头；关闭颜色时不输出背景 ANSI。
    """
    body = _pad(_truncate(text, width), width)
    return st.block(body, token, bg)


def tool_call_line(
    name: str,
    style: Style | None = None,
    *,
    width: int | None = None,
) -> str:
    """工具调用前的提示行（v3 6.3）：只显示工具名，不展示参数原文。

    次要色单行，底色 ``tool_pending_bg``；不做对话气泡。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
    return _tool_line(f"⏳ 调用工具：{name}", "muted", "tool_pending_bg", st, w)


def tool_result_line(
    name: str,
    result: dict[str, Any],
    style: Style | None = None,
    *,
    width: int | None = None,
) -> str:
    """工具完成后的业务摘要行（v3 6.3；默认不暴露原始 JSON）。

    成功行 ``tool_success_bg``、失败行 ``tool_error_bg``；均为次要色单行。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(10, int(width))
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
        return _tool_line(f"✗ 工具 {name} 失败：{detail}", "error", "tool_error_bg", st, w)
    text = f"✓ 工具 {name}{'：' + summary if summary else ''}"
    return _tool_line(text, "muted", "tool_success_bg", st, w)


def render_editor(
    placeholder: str = "",
    working: bool = False,
    *,
    width: int | None = None,
    style: Style | None = None,
    frame: int = 0,
) -> str:
    """输入框静态圆角边框（v3 8.1）：返回整块字符串，由调用方打印。

    结构::

        ╭─ ⠋ working ────────────╮
        │ > placeholder          │
        ╰───────────────────────╯

    - 圆角框字符 ``╭ ╮ ╰ ╯ ─``，边框 accent；
    - 左缩进 ``EDITOR_FRAME_LEFT_INSET``（2 列）；
    - 提示符 ``> `` accent；空输入显示 ``placeholder``（dim）；
    - ``working=True`` 时上边框标题位显示 spinner 文案。

    非 TTY / 不允许画边框时退化为裸 ``> placeholder`` 文本（不画框）。
    """
    st = style or Style()
    w = terminal_width() if width is None else max(12, int(width))
    warm = " " * EDITOR_FRAME_LEFT_INSET
    hint = _truncate(str(placeholder or ""), max(4, w - len(warm) - 4))
    if not box_enabled():
        return f"{warm}> {hint}" if hint else f"{warm}> "

    box = _HEADER_BOX
    outer = max(16, w - EDITOR_FRAME_LEFT_INSET)
    inner = outer - 2
    title = working_label(frame) if working else ""
    if title:
        head = f"{box['h']} {title} "
        top = (
            st.accent(box["tl"] + head)
            + st.accent(box["h"] * max(0, inner - _text_width(head)) + box["tr"])
        )
    else:
        top = st.accent(box["tl"] + box["h"] * inner + box["tr"])

    content_width = max(1, inner - 4)
    prompt = st.accent("> ")
    body = st.faint(_pad(_truncate(hint, content_width), content_width))
    middle = st.accent(box["v"] + " ") + prompt + body + st.accent(" " + box["v"])
    bottom = st.accent(box["bl"] + box["h"] * inner + box["br"])
    return "\n".join(warm + line for line in (top, middle, bottom))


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
