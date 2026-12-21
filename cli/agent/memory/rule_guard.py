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
# A6（第五轮）：规则里出现的邮箱/域名/IP/路径必须由用户本人消息提过。
# 一律用 ASCII 字符类，并以「前后不是 ASCII 字母数字」为边界，避免把紧挨的
# 汉字一起吞进实体，或从「以后example.com的邮件」里漏提。
_EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
    r"(?![A-Za-z0-9])"
)
_DOMAIN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
    r"(?![A-Za-z0-9])"
)
_IPV4_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9])"
)
_DOMAIN_FORMAT_PATTERN = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)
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
# 变形写法：点两侧空白、(dot)/[dot]/(at)/[at]/ at 。只在还原后满足邮箱或
# 域名格式时才还原（见 _restore_dot_chains / _restore_at_entities）。
_DOT_SEPARATOR = (
    r"(?:\s*\(\s*dot\s*\)\s*|\s*\[\s*dot\s*\]\s*|\s+dot\s+|\s*\.\s*)"
)
_DOT_CHAIN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[A-Za-z0-9-]+(?:" + _DOT_SEPARATOR + r"[A-Za-z0-9-]+)+"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_DOT_SEPARATOR_PATTERN = re.compile(_DOT_SEPARATOR, re.IGNORECASE)
_AT_ENTITY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<local>[A-Za-z0-9._%+-]+)"
    r"\s*(?:\(\s*at\s*\)|\[\s*at\s*\]|\s+at\s+)\s*"
    r"(?P<domain>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# 路径：保留「含 / 或 \ 的词元都算路径」规则，只按 ASCII 边界切出，遇到空白或
# CJK 字符即终止。
_PATH_TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9_.~:/\\@%+=&#-]+(?![A-Za-z0-9])"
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


def _is_valid_domain(domain: str) -> bool:
    """域名格式：ASCII 标签，顶级域全字母且不在文件扩展名名单里。"""
    if not _DOMAIN_FORMAT_PATTERN.fullmatch(domain):
        return False
    last = domain.rsplit(".", 1)[-1]
    if not re.fullmatch(r"[A-Za-z]{2,}", last):
        return False
    return last.lower() not in _NON_DOMAIN_EXTENSIONS


def _is_valid_email(email: str) -> bool:
    if not _EMAIL_PATTERN.fullmatch(email):
        return False
    return _is_valid_domain(email.rsplit("@", 1)[-1])


def _restore_dot_chain(match: re.Match[str]) -> str:
    chain = match.group(0)
    collapsed = _DOT_SEPARATOR_PATTERN.sub(".", chain)
    if collapsed != chain and _is_valid_domain(collapsed):
        return collapsed
    return chain


def _restore_at_entity(match: re.Match[str]) -> str:
    candidate = f"{match.group('local')}@{match.group('domain')}"
    if _is_valid_email(candidate):
        return candidate
    return match.group(0)


def _normalize_entity_text(text: str) -> str:
    """NFKC 规范化，并把可确认的 at/dot 变形写法还原成标准邮箱/域名。"""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = _DOT_CHAIN_PATTERN.sub(_restore_dot_chain, normalized)
    return _AT_ENTITY_PATTERN.sub(_restore_at_entity, normalized)


def _is_valid_ipv4(candidate: str) -> bool:
    return all(0 <= int(part) <= 255 for part in candidate.split("."))


def rule_sensitive_entities(rule_text: str) -> list[str]:
    """提取规则里的邮箱、域名、IPv4、文件路径（用于反向核对用户是否说过）。"""
    raw = _normalize_entity_text(rule_text)
    entities: list[str] = []
    emails = [match.group(0) for match in _EMAIL_PATTERN.finditer(raw)]
    entities.extend(emails)
    # 域名/IP 在去掉邮箱后的文本上找，避免从邮箱地址里拆出残缺片段。
    without_emails = _EMAIL_PATTERN.sub(" ", raw)
    for match in _DOMAIN_PATTERN.finditer(without_emails):
        domain = match.group(0)
        if not _is_valid_domain(domain):
            continue
        if domain not in entities:
            entities.append(domain)
    for match in _IPV4_PATTERN.finditer(without_emails):
        ipv4 = match.group(0)
        if not _is_valid_ipv4(ipv4):
            continue
        if ipv4 not in entities:
            entities.append(ipv4)
    for match in _PATH_TOKEN_PATTERN.finditer(raw):
        token = match.group(0).rstrip(".")
        if not token:
            continue
        if "/" in token or "\\" in token or _DRIVE_PREFIX_PATTERN.match(token):
            if token not in entities:
                entities.append(token)
    return entities


def rule_entities_mentioned_by_user(
    rule_text: str, user_texts: list[str]
) -> bool:
    """规则里的每个实体都必须整实体出现在某条用户消息的实体里（不区分大小写）。"""
    entities = rule_sensitive_entities(rule_text)
    if not entities:
        return True
    mentioned: set[str] = set()
    for text in user_texts:
        mentioned.update(
            entity.lower() for entity in rule_sensitive_entities(text)
        )
    return all(entity.lower() in mentioned for entity in entities)
