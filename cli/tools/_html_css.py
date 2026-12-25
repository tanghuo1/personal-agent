"""A3：线性扫描 CSS 资源地址与 content 字符串（替代会回溯的正则）。

只做线性扫描：先解码 CSS 转义（``\\75 rl(`` → ``url(``），再逐字符找
``url(`` / ``@import`` / ``image-set(``，自己匹配括号或引号；找不到闭合时
把剩余部分当成一个地址，保证「找不完」时最坏也是 O(n) 而不是 O(n²)。
"""

from __future__ import annotations

import re
import time

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)
_URL_TOKEN = "url("
_IMPORT_TOKEN = "@import"
_IMAGE_SET_TOKEN = "image-set("
_IMPORT_END_CHARS = frozenset(";\n\r\f}/*")
_IMPORT_TRIM_CHARS = " \t\r\n\f"


def _tick(counter: list[int], deadline: float | None) -> None:
    counter[0] += 1
    if deadline is not None and counter[0] % 500 == 0:
        if time.monotonic() > deadline:
            raise TimeoutError("css scan budget exceeded")


def _decode_css_escapes(text: str) -> str:
    """解码 CSS 反斜杠转义：``\\HHH``（可带一个空白）与 ``\\c``。"""
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        if text[i] in "\n\r\f":
            # 反斜杠换行是续行，不产生字符。
            if text[i] == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 1
            i += 1
            continue
        if text[i] in _HEX_DIGITS:
            j = i
            while j < min(i + 6, n) and text[j] in _HEX_DIGITS:
                j += 1
            code = int(text[i:j], 16)
            i = j
            if i < n and text[i] in " \t\r\n\f":
                i += 1
            if code == 0 or code > 0x10FFFF:
                out.append("�")
            else:
                out.append(chr(code))
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in " \t\r\n\f":
        pos += 1
    return pos


def _find_unquoted_url_end(css: str, pos: int) -> int:
    n = len(css)
    while pos < n:
        ch = css[pos]
        if ch == ")":
            return pos
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        pos += 1
    return n


def _find_quoted_end(css: str, pos: int, quote: str) -> int:
    n = len(css)
    while pos < n:
        ch = css[pos]
        if ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == quote:
            return pos + 1
        pos += 1
    return n


def _skip_comment(css: str, pos: int) -> int:
    end = css.find("*/", pos + 2)
    return len(css) if end < 0 else end + 2


def _read_paren_argument(
    css: str, open_pos: int
) -> tuple[str, int, bool]:
    """从 ``(`` 的位置读取括号参数，返回 ``(内容, 下一个位置, 是否闭合)``。"""
    n = len(css)
    pos = _skip_ws(css, open_pos + 1)
    if pos < n and css[pos] in ("\"", "'"):
        quote = css[pos]
        end = _find_quoted_end(css, pos + 1, quote)
        quote_closed = end <= n and end > pos + 1 and css[end - 1] == quote
        value = css[pos + 1 : end - 1] if quote_closed else css[pos + 1 : end]
        close_pos = css.find(")", end)
        if close_pos < 0:
            return value, n, False
        return value, close_pos + 1, quote_closed
    end = _find_unquoted_url_end(css, pos)
    value = css[pos:end]
    if end < n and css[end] == ")":
        return value, end + 1, True
    return value, n, False


def _parse_import(css: str, start: int) -> tuple[str, int] | None:
    """解析 ``@import`` 后的地址（``url(...)`` 或直接引号字符串）。"""
    n = len(css)
    pos = _skip_ws(css, start)
    if pos < n and css[pos : pos + 4].lower() == "url(":
        value, end, _closed = _read_paren_argument(css, pos + 3)
        return value, end
    if pos < n and css[pos] in ("\"", "'"):
        quote = css[pos]
        end = _find_quoted_end(css, pos + 1, quote)
        value = css[pos + 1 : end - 1] if css[end - 1] == quote and end > pos + 1 else css[pos + 1 : end]
        return value, end
    return None


def _parse_image_set(
    css: str, open_pos: int, counter: list[int], deadline: float | None
) -> tuple[list[str], int]:
    """解析 ``image-set(...)`` 内的每个地址（引号串或 url(...)）。"""
    n = len(css)
    urls: list[str] = []
    pos = open_pos + 1
    depth = 1
    while pos < n and depth > 0:
        _tick(counter, deadline)
        ch = css[pos]
        if ch == "/" and pos + 1 < n and css[pos + 1] == "*":
            pos = _skip_comment(css, pos)
            continue
        if ch == "(":
            # 可能是 url(...) 或 type(...) 等函数。
            word_start = pos
            while word_start > 0 and css[word_start - 1] in _IDENT_CHARS:
                word_start -= 1
            fname = css[word_start:pos].lower()
            if fname == "url":
                value, pos, _closed = _read_paren_argument(css, pos)
                if value.strip():
                    urls.append(value.strip())
                continue
            depth += 1
            pos += 1
            continue
        if ch == ")":
            depth -= 1
            pos += 1
            continue
        if ch in ("\"", "'"):
            end = _find_quoted_end(css, pos + 1, ch)
            value = css[pos + 1 : end - 1] if end <= n and css[end - 1] == ch and end > pos + 1 else css[pos + 1 : end]
            if value.strip():
                urls.append(value.strip())
            pos = end
            continue
        if ch not in " \t\r\n\f,":
            tok_end = pos
            while tok_end < n and css[tok_end] not in " \t\r\n\f,()\"'":
                tok_end += 1
            token = css[pos:tok_end]
            if "://" in token or token.startswith(("/", "./", "../")):
                urls.append(token)
            pos = tok_end
            continue
        pos += 1
    return urls, pos


def _word_before(text: str, pos: int, token: str) -> bool:
    """确认 token 前不是标识符字符（避免把 ``myurl(`` 当成 ``url(``）。"""
    return pos == 0 or text[pos - 1] not in _IDENT_CHARS


def scan_css_urls(
    css: str, *, deadline: float | None = None, counter: list[int] | None = None
) -> list[str]:
    """线性扫描 CSS 中的 url( / @import / image-set( 地址（按出现顺序去重）。"""
    if not css:
        return []
    decoded = _decode_css_escapes(css)
    ticks = counter if counter is not None else [0]
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        value = raw.strip(_IMPORT_TRIM_CHARS)
        # url(...) 未闭合时可能把后面的 ';' 或 '}' 一起带进来，去掉尾部明显分隔符。
        value = value.strip()
        if value and value not in seen:
            seen.add(value)
            found.append(value)

    n = len(decoded)
    pos = 0
    lower = decoded.lower()
    while pos < n:
        _tick(ticks, deadline)
        ch = decoded[pos]
        if ch == "/" and pos + 1 < n and decoded[pos + 1] == "*":
            pos = _skip_comment(decoded, pos)
            continue
        if ch in ("\"", "'"):
            pos = _find_quoted_end(decoded, pos + 1, ch)
            continue
        if ch == "(":
            pos += 1
            continue
        if ch == "@" and lower.startswith(_IMPORT_TOKEN, pos):
            after = pos + len(_IMPORT_TOKEN)
            if after < n and decoded[after] in _IDENT_CHARS:
                pos = after
                continue
            parsed = _parse_import(decoded, after)
            if parsed is not None:
                value, end = parsed
                add(value)
                pos = end
                continue
            # 没有引号/url(：若剩余部分有分号则取到分号前的非空串。
            tail_end = after
            while tail_end < n and decoded[tail_end] not in _IMPORT_END_CHARS:
                tail_end += 1
            tail = decoded[after:tail_end].strip(_IMPORT_TRIM_CHARS)
            if tail and tail.lower().startswith("url"):
                pos = after
                continue
            if tail:
                add(tail)
            pos = tail_end
            continue
        if ch in ("u", "U") and lower.startswith(_URL_TOKEN, pos):
            if _word_before(decoded, pos, _URL_TOKEN):
                value, end, closed = _read_paren_argument(decoded, pos + 3)
                if closed:
                    add(value)
                else:
                    add(_clean_unclosed_tail(value))
                pos = end
                continue
        if ch in ("i", "I") and lower.startswith(_IMAGE_SET_TOKEN, pos):
            if _word_before(decoded, pos, _IMAGE_SET_TOKEN):
                urls, end = _parse_image_set(decoded, pos, ticks, deadline)
                for url in urls:
                    add(url)
                pos = end
                continue
        pos += 1
    return found


def _clean_unclosed_tail(value: str) -> str:
    """未闭合 ``url(`` 的剩余内容：截到空白、引号、分号或右花括号之前。"""
    for sep in (";", "}", "'", '"'):
        idx = value.find(sep)
        if idx >= 0:
            value = value[:idx]
    return value.strip()


def _scan_strings_in_range(css: str, start: int, end: int) -> list[str]:
    strings: list[str] = []
    pos = start
    while pos < end:
        ch = css[pos]
        if ch == "\\" and pos + 1 < end:
            pos += 2
            continue
        if ch in ("\"", "'"):
            quote = ch
            j = pos + 1
            buf: list[str] = []
            closed = False
            while j < end:
                cj = css[j]
                if cj == "\\" and j + 1 < end:
                    buf.append(css[j + 1])
                    j += 2
                    continue
                if cj == quote:
                    closed = True
                    j += 1
                    break
                buf.append(cj)
                j += 1
            if closed:
                strings.append("".join(buf))
            pos = j
            continue
        pos += 1
    return strings


def scan_css_content_texts(
    css: str, *, deadline: float | None = None, counter: list[int] | None = None
) -> list[str]:
    """线性扫描 CSS ``content:`` 属性里的字符串字面量（供隐藏文字展示）。"""
    if "content" not in css.lower():
        return []
    decoded = _decode_css_escapes(css)
    ticks = counter if counter is not None else [0]
    lower = decoded.lower()
    n = len(decoded)
    out: list[str] = []
    pos = 0
    while pos < n:
        _tick(ticks, deadline)
        ch = decoded[pos]
        if ch == "/" and pos + 1 < n and decoded[pos + 1] == "*":
            pos = _skip_comment(decoded, pos)
            continue
        if ch in ("\"", "'"):
            pos = _find_quoted_end(decoded, pos + 1, ch)
            continue
        if lower.startswith("content", pos) and _word_before(decoded, pos, "content"):
            after = _skip_ws(decoded, pos + 7)
            if after < n and decoded[after] == ":":
                qpos = _skip_ws(decoded, after + 1)
                if qpos < n and decoded[qpos] in ("\"", "'"):
                    end = qpos
                    # 收集紧邻的连续字符串字面量。
                    while True:
                        end = _skip_ws(decoded, end)
                        if end < n and decoded[end] in ("\"", "'"):
                            end = _find_quoted_end(decoded, end + 1, decoded[end])
                        else:
                            break
                    out.extend(_scan_strings_in_range(decoded, qpos, end))
                    pos = end
                    continue
        pos += 1
    return out
