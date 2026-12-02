"""主题层：配色令牌的单一来源（v3 令牌表，``SPEC-UI-replica-v3.md`` 第 3 节）。

设计约束：
- 渲染层（``cli/render.py``）不得出现零散色值或裸 ANSI 转义，一律经本模块取；
- 令牌表逐行照抄 v3 规格第 3.1–3.5 节；旧 v4 令牌名（``TOKENS``）保留为别名子集，
  既有调用点与 ``tests/test_ui_v4.py`` 无需改动；
- **不输出全屏背景填充**（v3 3.4）：``bg`` / ``surface`` 仅作参考色，本模块不提供
  全屏背景包装；只有用户消息、工具状态、自定义消息允许使用专用局部底色；
- 本模块只管“颜色是什么”，不管“何时关闭颜色”（开关在 ``cli.render``，
  ``NO_COLOR`` 语义沿用 Spec v3 3.5）。

色值写法统一为大写 ``#RRGGBB``（与 v4 令牌表大小写风格一致，色值本身与 v3 规格相同）。

用法::

    from cli import theme

    theme.hex_of("accent")               # "#A798D7"
    theme.ansi("accent")                 # 24 位前景色转义前缀
    theme.ansi_bg("user_message_bg")     # 24 位背景色转义前缀（仅局部组件）
    theme.rich_style("muted")            # Rich 样式字符串 "#9DA5A9"
    theme.rich_style("user_message_text", bg="user_message_bg")  # 前景 + 背景
"""

from __future__ import annotations

from typing import Final, Sequence

# ---------------------------------------------------------------------------
# 令牌定义
# ---------------------------------------------------------------------------
#: 旧 v4 令牌名（顺序固定）：背景 → 面板底 → 边框 → 主文字 → 次要文字 →
#: 强调紫 → 成功绿 → 警告黄 → 错误红 → 链接蓝。v3 里名称全部保留（色值更新）。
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

#: v3 全量令牌（v3 3.1–3.5 逐项）。``TOKENS`` 是其子集（旧名别名）。
V3_TOKENS: Final[tuple[str, ...]] = (
    # 3.1 基础前景与状态色
    "accent",
    "border",
    "border_accent",
    "border_muted",
    "text",
    "muted",
    "dim",
    "success",
    "warning",
    "error",
    "link",
    # 3.4 参考背景（不得全屏填充，只留档）
    "bg",
    "surface",
    # 3.2 消息与工具底色
    "user_message_bg",
    "user_message_text",
    "custom_message_bg",
    "tool_pending_bg",
    "tool_success_bg",
    "tool_error_bg",
    # 3.3 Markdown 色
    "md_heading",
    "md_link",
    "md_link_url",
    "md_code",
    "md_code_block",
    "md_code_block_border",
    "md_quote",
    "md_hr",
    "md_list_bullet",
    # 3.5 Thinking 分级色（L3 使用，L1 只定义不启用）
    "thinking_off",
    "thinking_minimal",
    "thinking_low",
    "thinking_medium",
    "thinking_high",
    "thinking_xhigh",
    "thinking_max",
    "thinking_bash",
)

#: 全量令牌（对外别名，语义等同 ``V3_TOKENS``）。
ALL_TOKENS: Final[tuple[str, ...]] = V3_TOKENS

#: 令牌 → 色值（v3 第 3.1–3.5 节逐行照抄）。
TOKEN_HEX: Final[dict[str, str]] = {
    # ---- 3.1 基础前景与状态色 ----
    "accent": "#A798D7",          # Logo、边框、命令名、列表项、行内代码、提示符
    "border": "#5FA8CC",          # 普通边框（Pi 中使用较少）
    "border_accent": "#A08ED5",   # 强调边框（Header/Editor 实际优先 accent）
    "border_muted": "#768186",    # 次要分隔线
    "text": "#DEE0E1",            # 主文字
    "muted": "#9DA5A9",           # 次要文字、命令、说明
    "dim": "#7E888E",             # 路径、元信息、footer、Copy 默认色
    "success": "#68B78D",         # 工具成功、在线、diff 新增
    "warning": "#CD9A22",         # 警告、Markdown 标题、上下文高占用
    "error": "#EA7F81",           # 错误、diff 删除、上下文超限
    "link": "#69ADD0",            # Markdown 链接
    # ---- 3.4 参考背景（不得全屏填充）----
    "bg": "#1F2025",              # 仅供文档参考；渲染层不得输出全屏背景
    "surface": "#27282F",         # 局部面板底色（不得铺满终端）
    # ---- 3.2 消息与工具底色 ----
    "user_message_bg": "#213B49",     # 用户消息整行底色；选中项同色
    "user_message_text": "#DEE0E1",   # 用户消息文字
    "custom_message_bg": "#3A3055",   # 自定义系统消息底色
    "tool_pending_bg": "#34383A",     # 工具运行中底色
    "tool_success_bg": "#254131",     # 工具成功底色
    "tool_error_bg": "#5B282A",       # 工具失败底色
    # ---- 3.3 Markdown 色 ----
    "md_heading": "#CD9A22",
    "md_link": "#69ADD0",
    "md_link_url": "#9DA5A9",
    "md_code": "#A798D7",
    "md_code_block": "#68B78D",
    "md_code_block_border": "#9DA5A9",
    "md_quote": "#9DA5A9",
    "md_hr": "#9DA5A9",
    "md_list_bullet": "#A798D7",
    # ---- 3.5 Thinking 分级色（L3 启用）----
    "thinking_off": "#6C767B",
    "thinking_minimal": "#68808D",
    "thinking_low": "#5489A4",
    "thinking_medium": "#6185CC",
    "thinking_high": "#9776E5",
    "thinking_xhigh": "#DE54C1",
    "thinking_max": "#FE5462",
    "thinking_bash": "#5EB286",
}

#: 令牌 → 中文用途（便于自检脚本与文档对齐，不参与渲染）。
TOKEN_LABELS: Final[dict[str, str]] = {
    # 3.1
    "accent": "强调紫",
    "border": "普通边框",
    "border_accent": "强调边框",
    "border_muted": "次要分隔线",
    "text": "主文字",
    "muted": "次要文字",
    "dim": "元信息/路径",
    "success": "成功绿",
    "warning": "警告黄",
    "error": "错误红",
    "link": "链接蓝",
    # 3.4
    "bg": "参考背景",
    "surface": "局部面板底",
    # 3.2
    "user_message_bg": "用户消息底",
    "user_message_text": "用户消息文字",
    "custom_message_bg": "自定义消息底",
    "tool_pending_bg": "工具运行中底",
    "tool_success_bg": "工具成功底",
    "tool_error_bg": "工具失败底",
    # 3.3
    "md_heading": "Markdown 标题",
    "md_link": "Markdown 链接",
    "md_link_url": "Markdown 链接地址",
    "md_code": "Markdown 行内代码",
    "md_code_block": "Markdown 代码块",
    "md_code_block_border": "Markdown 代码块边框",
    "md_quote": "Markdown 引用",
    "md_hr": "Markdown 分隔线",
    "md_list_bullet": "Markdown 列表符号",
    # 3.5
    "thinking_off": "Thinking off",
    "thinking_minimal": "Thinking minimal",
    "thinking_low": "Thinking low",
    "thinking_medium": "Thinking medium",
    "thinking_high": "Thinking high",
    "thinking_xhigh": "Thinking xhigh",
    "thinking_max": "Thinking max",
    "thinking_bash": "Thinking bash",
}

#: 旧 v4 语义名 → v3 令牌名（别名，保证旧调用点语义不变）。
LEGACY_ALIASES: Final[dict[str, str]] = {
    "cyan": "accent",
    "grey": "muted",
    "gray": "muted",
    "bright_black": "dim",
    "danger": "error",
    "ok": "success",
}

#: 允许用于“局部组件底色”的令牌（v3 3.4：仅局部，禁止铺满终端）。
LOCAL_BG_TOKENS: Final[tuple[str, ...]] = (
    "user_message_bg",
    "custom_message_bg",
    "tool_pending_bg",
    "tool_success_bg",
    "tool_error_bg",
)

#: 参考背景令牌：只可留档，不得用于全屏填充（v3 3.4）。
REFERENCE_BG_TOKENS: Final[tuple[str, ...]] = ("bg", "surface")

#: v3 3.4 强制口径：永不输出全屏背景填充。渲染层可据此自检。
FULLSCREEN_BACKGROUND: Final[bool] = False

#: Thinking 分级令牌（v3 3.5）；L1 只定义不启用。
THINKING_TOKENS: Final[tuple[str, ...]] = (
    "thinking_off",
    "thinking_minimal",
    "thinking_low",
    "thinking_medium",
    "thinking_high",
    "thinking_xhigh",
    "thinking_max",
    "thinking_bash",
)

#: Thinking 颜色是否启用：L1 只定义不启用，L3 起启用（W2-A）。
THINKING_ENABLED: Final[bool] = True

#: ANSI 复位序列（唯一来源）。
ANSI_RESET: Final[str] = "\033[0m"
_ANSI_BOLD: Final[str] = "\033[1m"
#: 斜体（thinking 置灰斜体行，v3 3.5 / L3）。
_ANSI_ITALIC: Final[str] = "\033[3m"
#: 变暗（thinking 缺省 dim 口径）。
_ANSI_DIM: Final[str] = "\033[2m"


def _resolve(token: str) -> str:
    """把旧语义别名解析成 v3 令牌名；未知令牌原样返回（交由 ``_check`` 报错）。"""
    return LEGACY_ALIASES.get(token, token)


def _check(token: str) -> str:
    """校验令牌名，未知令牌直接抛 ``KeyError``（拼写错误不静默）。"""
    name = _resolve(token)
    if name not in TOKEN_HEX:
        raise KeyError(
            f"未知主题令牌：{token!r}（可用：{', '.join(V3_TOKENS)}）"
        )
    return name


def hex_of(token: str) -> str:
    """返回令牌的颜色字符串（``#RRGGBB``）。"""
    return TOKEN_HEX[_check(token)]


def rgb(token: str) -> tuple[int, int, int]:
    """返回令牌的 ``(r, g, b)`` 三元组。"""
    value = hex_of(token).lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def is_local_bg(token: str) -> bool:
    """是否为允许的局部组件底色令牌（v3 3.4）。"""
    return _resolve(token) in LOCAL_BG_TOKENS


def is_reference_bg(token: str) -> bool:
    """是否为仅留档、不得用于背景填充的参考色令牌。"""
    return _resolve(token) in REFERENCE_BG_TOKENS


def thinking_token(level: str | None) -> str:
    """Thinking 级别 → 令牌名（L3 使用；未知级别回退 ``thinking_off``）。"""
    key = str(level or "").strip().lower().replace("-", "_")
    candidate = f"thinking_{key}" if key else "thinking_off"
    return candidate if candidate in TOKEN_HEX else "thinking_off"


# ---------------------------------------------------------------------------
# 两种下游消费形态：ANSI（纯文本渲染）与 Rich 样式字符串
# ---------------------------------------------------------------------------
def ansi_fg(token: str) -> str:
    """返回 24 位前景色 ANSI 前缀（不含复位）。"""
    red, green, blue = rgb(token)
    return f"\033[38;2;{red};{green};{blue}m"


def ansi_bg(token: str) -> str:
    """返回 24 位背景色 ANSI 前缀（不含复位；仅用于局部组件底色）。"""
    red, green, blue = rgb(token)
    return f"\033[48;2;{red};{green};{blue}m"


def ansi(
    token: str,
    *,
    bold: bool = False,
    italic: bool = False,
    dim: bool = False,
) -> str:
    """返回组合后的 ANSI 前缀：可选加粗/斜体/变暗 + 令牌前景色。

    ``italic`` / ``dim`` 供 L3 的 thinking 行使用（v3 3.5：置灰斜体），其余
    调用点保持原行为（默认都不加）。
    """
    _check(token)
    prefix = _ANSI_BOLD if bold else ""
    if italic:
        prefix += _ANSI_ITALIC
    if dim:
        prefix += _ANSI_DIM
    return prefix + ansi_fg(token)


def ansi_block(fg: str, bg: str | None = None, *, bold: bool = False) -> str:
    """返回局部组件的 ANSI 前缀：可选加粗 + 背景色 + 前景色。

    ``bg`` 只接受 :data:`LOCAL_BG_TOKENS`（用户消息 / 工具状态 / 自定义消息）；
    传参考背景（``bg`` / ``surface``）会抛 ``KeyError``，从源头堵住全屏背景填充。
    """
    prefix = _ANSI_BOLD if bold else ""
    prefix += ansi_fg(fg)
    if bg:
        if not is_local_bg(bg):
            raise KeyError(f"令牌 {bg!r} 不是局部组件底色，禁止用于背景填充")
        prefix += ansi_bg(bg)
    return prefix


def rich_style(token: str, *, bold: bool = False, bg: str | None = None) -> str:
    """返回 Rich 样式字符串（``bold #RRGGBB`` 形式；``bg`` 追加 ``on #RRGGBB``）。

    ``bg`` 同样只允许 :data:`LOCAL_BG_TOKENS`。
    """
    value = hex_of(token)
    style = f"bold {value}" if bold else value
    if bg:
        if not is_local_bg(bg):
            raise KeyError(f"令牌 {bg!r} 不是局部组件底色，禁止用于背景填充")
        style += f" on {hex_of(bg)}"
    return style


def token_table(tokens: Sequence[str] | None = None) -> list[tuple[str, str, str]]:
    """返回 ``(令牌, 色值, 用途)`` 三元组列表，供自检/文档生成。

    缺省只列旧令牌 ``TOKENS``（保持 v4 自检口径）；传 ``V3_TOKENS`` 或
    ``ALL_TOKENS`` 可得全量 v3 令牌表。
    """
    names = TOKENS if tokens is None else tuple(tokens)
    return [(token, TOKEN_HEX[_check(token)], TOKEN_LABELS[_check(token)]) for token in names]
