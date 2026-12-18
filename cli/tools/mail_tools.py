"""邮箱接入（阶段 D′ D1）：IMAP 只读列信 / 读信 + SMTP 受控发信。

账号来自环境变量 ``MAIL_ACCOUNTS``（解析见 :func:`agent.config.get_mail_accounts`）。
只使用标准库 ``imaplib`` / ``smtplib`` / ``email``，不引入新依赖。

安全约定：
- 密码只用于 ``login()``，绝不写日志、绝不放进任何工具返回值；
- 列信 / 读信统一用 ``BODY.PEEK[]``，不会把邮件标记为已读；
- 所有网络错误都转成可读的 ``fail()`` 结果，不向调用方抛异常。
"""
from __future__ import annotations

from . import _mail_base, _mail_core, _mail_send, _mail_attach, _mail_folders, _mail_search, _mail_organize, _mail_triage
from ._reexport import split_facade


__all__ = [
    "MAIL_PROVIDER_PRESETS",
    "cached_triage_categories",
    "mail_triage",
    "mail_accounts",
    "mail_archive",
    "mail_list",
    "mail_list_folders",
    "mail_mark",
    "mail_move",
    "mail_read",
    "mail_search",
    "mail_send",
    "mail_test",
    "LOCAL_FETCH_LIMIT",
    "MAIL_INDEX_FILENAME",
    "MAX_BODY_CHARS",
    "MAX_HEADER_CHARS",
    "MAX_LIST_LIMIT",
]


split_facade(globals(), _mail_base, _mail_core, _mail_send, _mail_attach, _mail_folders, _mail_search, _mail_organize, _mail_triage)
