"""IMAP 修改版 UTF-7（RFC 3501 §5.1.3）编解码。

规则：
- 可打印 ASCII（0x20–0x7e，``&`` 除外）按原样输出；
- ``&`` 字符编码为 ``&-``；
- 其它字符先转 UTF-16BE，再做 modified base64（标准 base64 字母表，
  ``/`` 换成 ``,``，去掉末尾 ``=`` 填充），整体用 ``&...-`` 包裹；
- 解码时遇到 ``&``，若紧跟 ``-`` 则为字面量 ``&``，否则读到下一个 ``-``
  作为 modified base64 段解码回 UTF-16BE。

不依赖任何第三方库。
"""
from __future__ import annotations

import base64
import binascii

__all__ = ["decode_utf7", "encode_utf7"]


def encode_utf7(text: str) -> str:
    """把 Unicode 字符串编码为 IMAP modified UTF-7（用于文件夹名）。"""
    if not text:
        return ""
    output: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        raw = "".join(buffer).encode("utf-16-be")
        encoded = base64.b64encode(raw).decode("ascii").rstrip("=")
        encoded = encoded.replace("/", ",")
        output.append("&")
        output.append(encoded)
        output.append("-")
        buffer.clear()

    for ch in str(text):
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            if ch == "&":
                output.append("&-")
            else:
                output.append(ch)
        else:
            buffer.append(ch)
    flush()
    return "".join(output)


def decode_utf7(text: str) -> str:
    """把 IMAP modified UTF-7 解码为 Unicode 字符串；畸形段按原文保留。"""
    if not text:
        return ""
    source = str(text)
    output: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        ch = source[index]
        if ch != "&":
            output.append(ch)
            index += 1
            continue
        dash = source.find("-", index + 1)
        if dash == -1:
            # 没有结束符的 & 按字面量处理，避免吞掉后续内容。
            output.append(source[index:])
            break
        if dash == index + 1:
            output.append("&")
            index = dash + 1
            continue
        chunk = source[index + 1 : dash].replace(",", "/")
        padding = (-len(chunk)) % 4
        try:
            raw = base64.b64decode(chunk + ("=" * padding), validate=True)
            output.append(raw.decode("utf-16-be"))
        except (binascii.Error, UnicodeDecodeError, ValueError):
            output.append(source[index : dash + 1])
        index = dash + 1
    return "".join(output)
