"""A6（第七轮）：不可见字符唯一表（规则实体与按钮文字共用）。

只依赖标准库，避免 ``agent.memory.rule_guard`` 与 ``tools._browser_policy``
互相导入形成环。表包含 Unicode Cf 类字符以及需额外去除的不可见字符：
U+034F（组合字素连接符）、U+180E（蒙古文元音分隔符）、U+FE00–U+FE0F
（变体选择符）、U+115F/U+1160/U+3164/U+FFA0（韩文填充符及半角形式），
以及第八轮 A5 补充的 U+180B–U+180D、U+180F（蒙古文变体选择符）、
U+E0100–U+E01EF（增补变体选择符）、U+17B4/U+17B5（高棉文不可见拼写符）、
U+2800（盲文空白符）。
"""

from __future__ import annotations

import unicodedata

# Cf 之外需要一并去除的不可见字符区间（闭区间）。
INVISIBLE_EXTRA_RANGES: tuple[tuple[int, int], ...] = (
    (0x034F, 0x034F),
    (0x115F, 0x115F),
    (0x1160, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180D),
    (0x180E, 0x180E),
    (0x180F, 0x180F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0xE0100, 0xE01EF),
)
INVISIBLE_EXTRA_CHARS: frozenset[str] = frozenset(
    chr(code)
    for start, end in INVISIBLE_EXTRA_RANGES
    for code in range(start, end + 1)
)
_JS_CATEGORY_CF = r"\p{Cf}"


def is_invisible_char(ch: str) -> bool:
    """单个字符是否属于不可见字符表。"""
    if not ch:
        return False
    return unicodedata.category(ch) == "Cf" or ch in INVISIBLE_EXTRA_CHARS


def strip_invisible(text: str) -> str:
    """去除文本中所有不可见字符（Cf 类 + 额外表）。"""
    raw = str(text or "")
    if not raw:
        return raw
    return "".join(ch for ch in raw if not is_invisible_char(ch))


def _js_escape(code: int) -> str:
    # 大于 0xFFFF 必须用 \\u{…}（正则带 u 标志）；写成 \\uE0100 会被 JS
    # 解析成 \\uE010 加字面量 0，把整个字符类解析坏。
    return f"\\u{{{code:X}}}" if code > 0xFFFF else f"\\u{code:04X}"


def js_invisible_char_class() -> str:
    """生成 JS 正则字符类（配合 u 标志），与 ``is_invisible_char`` 同一份表。"""
    parts = [_JS_CATEGORY_CF]
    for start, end in INVISIBLE_EXTRA_RANGES:
        if start == end:
            parts.append(_js_escape(start))
        else:
            parts.append(f"{_js_escape(start)}-{_js_escape(end)}")
    return "[" + "".join(parts) + "]"


def js_invisible_regex() -> str:
    """生成 JS 正则字面量（全局 + u 标志），供浏览器脚本去除不可见字符。"""
    return f"/{js_invisible_char_class()}/gu"
