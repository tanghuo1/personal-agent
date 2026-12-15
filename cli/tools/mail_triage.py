"""M5 邮件分拣工具入口：实现位于 :mod:`tools.mail_tools`。

保留本模块便于按功能导入（``from tools.mail_triage import mail_triage``）。
"""
from .mail_tools import (
    TRIAGE_CACHE_SECONDS,
    TRIAGE_CATEGORIES,
    cached_triage_categories,
    mail_triage,
)

__all__ = [
    "TRIAGE_CACHE_SECONDS",
    "TRIAGE_CATEGORIES",
    "cached_triage_categories",
    "mail_triage",
]
