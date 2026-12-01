"""主题层：配色令牌的单一来源（v4 阶段 IV-UI，``MASTER-PLAN`` 7.5）。

设计约束：
- 渲染层（``cli/render.py``）不得再出现零散色值或裸 ANSI 转义，一律经本模块取；
- 令牌表与 ``MASTER-PLAN-2026-12-01.md`` 7.5 一一对应，浅色主题后续另出令牌包；
- 本模块只管“颜色是什么”，不管“何时关闭颜色”（开关在 ``cli.render``，
  ``NO_COLOR`` 语义沿用 Spec v3 3.5）。

用法::

    from cli import theme

    theme.hex_of("accent")            # "#A78BFA"
    theme.ansi("accent")              # 24 位前景色转义前缀
    theme.rich_style("muted")         # Rich 样式字符串 "#9BA1A8"
    theme.rich_style("text", bold=True)  # "bold #E7E8EA"
"""

from __future__ import annotations

from typing import Final

# ---------------------------------------------------------------------------
# 令牌定义（7.5 深色基准）
# ---------------------------------------------------------------------------
#: 令牌顺序固定：背景 → 面板底 → 边框 → 主文字 → 次要文字 → 强调紫 →
#: 成功绿 → 警告黄 → 错误红 → 链接蓝。
TOKENS: Final[tuple[str, ...]] = (
    "bg",
    "surface",
    "border",
    "text",
    "muted",
    "accent",
    "success",
    "warning",
    "error",
    "link",
)

#: 令牌 → 色值（7.5 表格逐行照抄）。
TOKEN_HEX: Final[dict[str, str]] = {
    "bg": "#1F2025",       # 背景：终端主底色
    "surface": "#27282F",  # 面板底：Hero、Welcome 卡片、输入框
    "border": "#3A3B43",   # 边框：面板、输入框描边
    "text": "#E7E8EA",     # 主文字：回复、标签、命令
    "muted": "#9BA1A8",    # 次要文字：目录、路径、说明、元信息
    "accent": "#A78BFA",   # 强调紫：Logo、当前模型、选中高亮
    "success": "#7BC96F",  # 成功绿：工具成功、在线、✓
    "warning": "#E8B33D",  # 警告黄：分区标签、冲突、更新提示、待确认
    "error": "#E5646E",    # 错误红：✗、工具失败、配置错误
    "link": "#8AB4F8",     # 链接蓝：文档 / 版本链接
}

#: 令牌 → 中文用途（便于自检脚本与文档对齐，不参与渲染）。
TOKEN_LABELS: Final[dict[str, str]] = {
    "bg": "背景",
    "surface": "面板底",
    "border": "边框",
    "text": "主文字",
    "muted": "次要文字",
    "accent": "强调紫",
    "success": "成功绿",
    "warning": "警告黄",
    "error": "错误红",
    "link": "链接蓝",
}

#: ANSI 复位序列（唯一来源）。
ANSI_RESET: Final[str] = "\033[0m"
_ANSI_BOLD: Final[str] = "\033[1m"


def _check(token: str) -> str:
    """校验令牌名，未知令牌直接抛 ``KeyError``（拼写错误不静默）。"""
    if token not in TOKEN_HEX:
        raise KeyError(f"未知主题令牌：{token!r}（可用：{', '.join(TOKENS)}）")
    return token


def hex_of(token: str) -> str:
    """返回令牌的颜色字符串（``#RRGGBB``）。"""
    return TOKEN_HEX[_check(token)]


def rgb(token: str) -> tuple[int, int, int]:
    """返回令牌的 ``(r, g, b)`` 三元组。"""
    value = hex_of(token).lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


# ---------------------------------------------------------------------------
# 两种下游消费形态：ANSI（纯文本渲染）与 Rich 样式字符串
# ---------------------------------------------------------------------------
def ansi_fg(token: str) -> str:
    """返回 24 位前景色 ANSI 前缀（不含复位）。"""
    red, green, blue = rgb(token)
    return f"\033[38;2;{red};{green};{blue}m"


def ansi(token: str, *, bold: bool = False) -> str:
    """返回组合后的 ANSI 前缀：可选加粗 + 令牌前景色。"""
    _check(token)
    prefix = _ANSI_BOLD if bold else ""
    return prefix + ansi_fg(token)


def rich_style(token: str, *, bold: bool = False) -> str:
    """返回 Rich 样式字符串（``bold #RRGGBB`` 形式）。"""
    value = hex_of(token)
    return f"bold {value}" if bold else value


def token_table() -> list[tuple[str, str, str]]:
    """返回 ``(令牌, 色值, 用途)`` 三元组列表，供自检/文档生成。"""
    return [(token, TOKEN_HEX[token], TOKEN_LABELS[token]) for token in TOKENS]
