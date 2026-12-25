"""A6：规则提议落盘前的关联性过滤（quote/rule 相关、实体核对、未闭合不可信块）。

从 :mod:`agent.memory.extract` 拆出，避免单文件超过 F9 的 800 行上限。
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata

from tools.invisible_chars import strip_invisible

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
# A6（第六轮）：邮箱域名允许 IDN 标签；一个标签必须整段是非 ASCII 字母，
# ASCII 标签与非 ASCII 标签相接且中间没有点时在交界处截断。
_NON_ASCII_LETTER = r"(?:(?![A-Za-z])[^\W\d_])"
_IDN_LABEL = _NON_ASCII_LETTER + "+"
_EMAIL_DOMAIN_LABEL = r"(?:[A-Za-z0-9-]+|" + _IDN_LABEL + r")"
_EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[A-Za-z0-9._%+-]+@"
    + _EMAIL_DOMAIN_LABEL
    + r"(?:\."
    + _EMAIL_DOMAIN_LABEL
    + r")+(?![A-Za-z0-9])"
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
# IPv6：两侧不得是 ASCII 字母数字或冒号（避免从 std::vector 里切出 d::），
# 至少 2 个冒号，只由十六进制字符和冒号组成，再用 ipaddress 确认。
_IPV6_PATTERN = re.compile(
    r"(?<![A-Za-z0-9:])(?=[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:)[0-9A-Fa-f:]+(?![A-Za-z0-9:])"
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
# A6（第六轮）：补上 [.]、{dot}、(.)、{.} 这些点变形写法。
# A6（第七轮）：补上 <dot>、<.>（NFKC 后全角 ＜dot＞ 也会变成 <dot>）。
_DOT_SEPARATOR = (
    r"(?:\s*\(\s*dot\s*\)\s*|\s*\[\s*dot\s*\]\s*|\s*\{\s*dot\s*\}\s*"
    r"|\s*<\s*dot\s*>\s*|\s*<\s*\.\s*>\s*"
    r"|\s*\[\s*\.\s*\]\s*|\s*\(\s*\.\s*\)\s*|\s*\{\s*\.\s*\}\s*"
    r"|\s+dot\s+|\s*\.\s*)"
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
    r"\s*(?P<atsep>\(\s*at\s*\)|\[\s*at\s*\]|\s+at\s+)\s*"
    r"(?P<domain>[A-Za-z0-9-]+(?:" + _DOT_SEPARATOR + r"[A-Za-z0-9-]+)*)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# 不可见字符统一由 tools.invisible_chars 提供（Cf 类 + U+034F/U+180E/
# U+FE00–U+FE0F/U+115F/U+1160/U+3164/U+FFA0），与浏览器按钮文字共用同一份表。
_IDEOGRAPHIC_DOTS = frozenset("。．｡")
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


def _is_valid_email_domain(domain: str) -> bool:
    """邮箱域名：标签要么整段 ASCII，要么整段非 ASCII 字母；顶级域不受扩展名名单限制。"""
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label:
            return False
        if label.isascii():
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label):
                return False
        elif not all(ch.isalpha() and not ch.isascii() for ch in label):
            return False
    last = labels[-1]
    if last.isascii():
        if not re.fullmatch(r"[A-Za-z]{2,}", last):
            return False
    elif len(last) < 2:
        return False
    try:
        domain.encode("idna")
    except UnicodeError:
        return False
    return True


def _is_valid_email(email: str, *, allow_file_extensions: bool = False) -> bool:
    if not _EMAIL_PATTERN.fullmatch(email):
        return False
    domain = email.rsplit("@", 1)[-1]
    if not _is_valid_email_domain(domain):
        return False
    if not allow_file_extensions:
        last = domain.rsplit(".", 1)[-1]
        if last.isascii() and last.lower() in _NON_DOMAIN_EXTENSIONS:
            return False
    return True


def _restore_dot_chain(match: re.Match[str]) -> str:
    chain = match.group(0)
    collapsed = _DOT_SEPARATOR_PATTERN.sub(".", chain)
    if collapsed == chain:
        return chain
    if _is_valid_domain(collapsed):
        return collapsed
    # 紧跟在 @ 后的域名是邮箱域名，顶级域不受文件扩展名名单限制。
    if match.start() > 0 and match.string[match.start() - 1] == "@":
        if _is_valid_email_domain(collapsed):
            return collapsed
    return chain


def _restore_at_entity(match: re.Match[str]) -> str:
    domain = _DOT_SEPARATOR_PATTERN.sub(".", match.group("domain"))
    candidate = f"{match.group('local')}@{domain}"
    symbolic = match.group("atsep").strip()[:1] in ("(", "[")
    if _is_valid_email(candidate, allow_file_extensions=symbolic):
        return candidate
    return match.group(0)


def _strip_format_chars(text: str) -> str:
    return strip_invisible(text)


def _is_domain_label_char(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch == "-")


def _is_ascii_alnum(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _is_non_ascii_letter(ch: str) -> bool:
    return bool(ch) and ch.isalpha() and not ch.isascii()


def _after_at_without_dot(chars: list[str], index: int) -> bool:
    """句号前是否紧接「@域名首段」且该域名部分还没有点（含全角「＠」）。"""
    cursor = index - 1
    if cursor < 0 or not _is_domain_label_char(chars[cursor]):
        return False
    while cursor >= 0 and _is_domain_label_char(chars[cursor]):
        cursor -= 1
    return cursor >= 0 and chars[cursor] in ("@", "＠")


def _replace_ideographic_dots(text: str) -> str:
    """「。」「．」「｡」还原为「.」。

    两侧都是域名标签字符且后一段以 ASCII 字母数字开头时换「.」；
    A6（第七轮）：在 @ 之后、域名部分还没有点、且句号后是非 ASCII 字母时
    也还原（「x@例子。公司」→「x@例子.公司」），已经有点时不还原。
    """
    chars = list(text)
    for index, ch in enumerate(chars):
        if ch not in _IDEOGRAPHIC_DOTS:
            continue
        prev_ch = chars[index - 1] if index > 0 else ""
        next_ch = chars[index + 1] if index + 1 < len(chars) else ""
        if _is_domain_label_char(prev_ch) and (
            _is_ascii_alnum(next_ch)
            or (
                _is_non_ascii_letter(next_ch)
                and _after_at_without_dot(chars, index)
            )
        ):
            chars[index] = "."
    return "".join(chars)


def _normalize_entity_text(text: str) -> str:
    """去零宽字符、还原句号变形、NFKC 规范化，并还原 at/dot 变形写法。"""
    cleaned = _strip_format_chars(str(text or ""))
    cleaned = _replace_ideographic_dots(cleaned)
    normalized = unicodedata.normalize("NFKC", cleaned)
    normalized = _DOT_CHAIN_PATTERN.sub(_restore_dot_chain, normalized)
    return _AT_ENTITY_PATTERN.sub(_restore_at_entity, normalized)


def _is_valid_ipv4(candidate: str) -> bool:
    return all(0 <= int(part) <= 255 for part in candidate.split("."))


def _is_valid_ipv6(candidate: str) -> bool:
    if candidate.count(":") < 2:
        return False
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return False
    return True


def rule_sensitive_entities(rule_text: str) -> list[str]:
    """提取规则里的邮箱、域名、IPv4/IPv6、文件路径（用于反向核对用户是否说过）。"""
    raw = _normalize_entity_text(rule_text)
    entities: list[str] = []
    emails = [
        match.group(0).rstrip(".") for match in _EMAIL_PATTERN.finditer(raw)
    ]
    entities.extend(emails)
    # 域名/IP 在去掉邮箱后的文本上找，避免从邮箱地址里拆出残缺片段。
    without_emails = _EMAIL_PATTERN.sub(" ", raw)
    for match in _DOMAIN_PATTERN.finditer(without_emails):
        domain = match.group(0).rstrip(".")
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
    for match in _IPV6_PATTERN.finditer(without_emails):
        ipv6 = match.group(0)
        if not _is_valid_ipv6(ipv6):
            continue
        if ipv6 not in entities:
            entities.append(ipv6)
    for match in _PATH_TOKEN_PATTERN.finditer(raw):
        token = match.group(0).rstrip(".")
        if not token:
            continue
        if "/" in token or "\\" in token or _DRIVE_PREFIX_PATTERN.match(token):
            if token not in entities:
                entities.append(token)
    return entities


def _entity_key(entity: str) -> str:
    """比较用键：不区分大小写，邮箱域名按 IDNA 转成 punycode。"""
    key = entity.lower()
    if "@" in key:
        local, domain = key.rsplit("@", 1)
        if not domain.isascii():
            try:
                domain = domain.encode("idna").decode("ascii")
            except UnicodeError:
                pass
            return f"{local}@{domain}"
    return key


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
            _entity_key(entity) for entity in rule_sensitive_entities(text)
        )
    return all(_entity_key(entity) in mentioned for entity in entities)
