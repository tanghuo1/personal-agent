"""A6：规则提议落盘前的关联性过滤（quote/rule 相关、实体核对、未闭合不可信块）。

从 :mod:`agent.memory.extract` 拆出，避免单文件超过 F9 的 800 行上限。
"""

from __future__ import annotations

import re
import unicodedata

# 不可信块的开标签（成对或未闭合）与闭标签。
_UNTRUSTED_OPEN_PATTERN = re.compile(
    r"<untrusted(?:\s[^>]*)?>|<untrusted(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_UNTRUSTED_CLOSE_PATTERN = re.compile(r"</untrusted>", re.IGNORECASE)

# A6：quote 与 rule 至少要共享一个词元。
_ASCII_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]{3,}")
# A6：规则里出现的邮箱/域名/路径必须由用户本人消息提过。
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.UNICODE)
_DOMAIN_PATTERN = re.compile(r"[\w-]+(?:\.[\w-]+)+", re.UNICODE)
_NON_DOMAIN_EXTENSIONS = frozenset(
    {
        "md",
        "txt",
        "json",
        "py",
        "js",
        "ts",
        "pdf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "csv",
        "log",
        "yml",
        "yaml",
        "ini",
        "exe",
        "zip",
        "png",
        "jpg",
    }
)
_PATH_TOKEN_PATTERN = re.compile(
    r"[^\s，。；、！？,;!?\"'“”‘’（）()\[\]【】<>《》]+"
)
_DRIVE_PREFIX_PATTERN = re.compile(r"^[A-Za-z]:")


def split_untrusted(text: str) -> tuple[str, list[str]]:
    """拆出可信文本与不可信片段。

    成对的 ``<untrusted ...>...</untrusted>`` 整块移除；未闭合的 ``<untrusted``
    从该处到消息末尾都算不可信内容。返回 ``(可信文本, 不可信片段列表)``。
    """
    raw = text or ""
    blocks: list[str] = []
    kept: list[str] = []
    pos = 0
    while True:
        match = _UNTRUSTED_OPEN_PATTERN.search(raw, pos)
        if match is None:
            kept.append(raw[pos:])
            break
        kept.append(raw[pos : match.start()])
        close = _UNTRUSTED_CLOSE_PATTERN.search(raw, match.end())
        if close is None:
            blocks.append(raw[match.start() :])
            break
        blocks.append(raw[match.start() : close.end()])
        pos = close.end()
    return "".join(kept), blocks


def _is_cjk(ch: str) -> bool:
    return "一" <= ch <= "鿿"


def rule_tokens(text: str) -> set[str]:
    """提取用于 quote/rule 关联判断的词元。

    英文与数字取 ``[A-Za-z0-9]{3,}`` 的小写整词；中文先去掉空白和标点，
    再取相邻两个汉字组成的二字组。
    """
    raw = str(text or "")
    tokens = {match.group(0).lower() for match in _ASCII_TOKEN_PATTERN.finditer(raw)}
    compact = "".join(
        ch
        for ch in raw
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )
    for index in range(len(compact) - 1):
        pair = compact[index : index + 2]
        if _is_cjk(pair[0]) and _is_cjk(pair[1]):
            tokens.add(pair)
    return tokens


def quote_matches_rule(quote: str, rule_text: str) -> bool:
    """quote 与 rule 是否至少共享一个词元。"""
    quote_tokens = rule_tokens(quote)
    if not quote_tokens:
        return False
    return bool(quote_tokens & rule_tokens(rule_text))


def rule_sensitive_entities(rule_text: str) -> list[str]:
    """提取规则里的邮箱、域名、文件路径（用于反向核对用户是否说过）。"""
    raw = str(rule_text or "")
    entities: list[str] = []
    emails = [match.group(0) for match in _EMAIL_PATTERN.finditer(raw)]
    entities.extend(emails)
    # 域名在去掉邮箱后的文本上找，避免从邮箱地址里拆出残缺片段。
    without_emails = _EMAIL_PATTERN.sub(" ", raw)
    for match in _DOMAIN_PATTERN.finditer(without_emails):
        domain = match.group(0)
        last = domain.rsplit(".", 1)[-1]
        if not re.fullmatch(r"[A-Za-z]{2,}", last):
            continue
        if last.lower() in _NON_DOMAIN_EXTENSIONS:
            continue
        if domain not in entities:
            entities.append(domain)
    for match in _PATH_TOKEN_PATTERN.finditer(raw):
        token = match.group(0)
        if "/" in token or "\\" in token or _DRIVE_PREFIX_PATTERN.match(token):
            if token not in entities:
                entities.append(token)
    return entities


def rule_entities_mentioned_by_user(
    rule_text: str, user_texts: list[str]
) -> bool:
    """规则里的邮箱/域名/路径是否逐字出现在某条用户消息里（不区分大小写）。"""
    entities = rule_sensitive_entities(rule_text)
    if not entities:
        return True
    lowered_messages = [text.lower() for text in user_texts]
    for entity in entities:
        needle = entity.lower()
        if not any(needle in message for message in lowered_messages):
            return False
    return True
