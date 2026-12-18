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
# 面板/消息/工具渲染拆到同包子模块；这里 re-export 保持原导入路径不变。
# ---------------------------------------------------------------------------
from .render_panels import (  # noqa: E402, F401
    render_title_row,
    _box,
    _hero_left_lines,
    _card_rows,
    _hero_stacked_rows,
    render_hero,
    header_columns,
    display_cwd,
    _header_logo_rows,
    _header_left_rows,
    _header_right_rows,
    _header_top_border,
    render_header,
    Section,
    _coerce_section,
    _wrap_item_rows,
    _paint_section_item,
    render_sections,
    render_warning_tree,
    _BANNER_TOKENS,
    render_banner,
)
from .render_messages import (  # noqa: E402, F401
    COPY_LABEL,
    _MD_INLINE_RE,
    _MD_HEADING_RE,
    _MD_BULLET_RE,
    _MD_QUOTE_RE,
    _MD_HR_RE,
    _MD_FENCE_RE,
    MarkdownBlock,
    split_markdown_blocks,
    code_block_head,
    code_block_foot,
    render_code_block,
    render_thinking,
    ASSISTANT_ROW_TEXT,
    ASSISTANT_ROW_CODE_HEAD,
    ASSISTANT_ROW_CODE_BODY,
    ASSISTANT_ROW_CODE_FOOT,
    render_assistant_rows,
    spinner_char,
    working_label,
    render_user_message,
    _style_md_line,
    _style_md_inline,
    render_assistant_message,
    _usage_number,
    render_perf_strip,
    _state_text,
    render_footer_bar,
    _footer_status_line,
    render_status_bar,
    status_bar,
)
from .render_tools import (  # noqa: E402, F401
    _shorten,
    _summarize_summarize_items,
    _summarize_todo_entry,
    _summarize_list_todos,
    _summarize_read_text_file,
    _TOOL_SUMMARIZERS,
    _tool_line,
    tool_call_line,
    tool_result_line,
    render_editor,
    tool_debug_json,
    reply_line,
    error_line,
    render_splash,
    _welcome_plain,
    _welcome_rich,
    render_welcome_panel,
)
