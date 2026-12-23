"""邮箱账号配置文件辅助模块（损坏文件备份与提醒）。"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger("agent.config")

MAIL_CORRUPT_BACKUP_PREFIX = "corrupt-"
MAIL_CONFIG_NOTIFICATION_SOURCE = "mail_config"
MAIL_CORRUPT_NOTIFICATION_TITLE = "邮箱配置提醒"
MAIL_CORRUPT_NOTIFICATION_BODY = (
    "邮箱配置文件损坏，已暂停使用，请到 设置 → 添加邮箱 处理"
)

_NOTIFY_LOCK = threading.Lock()
_NOTIFIED_CORRUPT: set[tuple[str, int]] = set()


def quarantine_corrupt_mail_accounts(source: Path) -> Path | None:
    """把损坏的邮箱账号文件改名为 ``mail_accounts.json.corrupt-<时间戳>``。

    只在保存接口里调用（返回 409 前保留原文件）；读取路径不得改名。

    参数：source 为损坏文件路径。
    返回：改名后的备份路径；源文件不存在或改名失败时返回 None。
    """
    source = Path(source)
    if not source.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = source.with_name(f"{source.name}.corrupt-{stamp}")
    counter = 1
    while backup.exists():
        backup = source.with_name(f"{source.name}.corrupt-{stamp}-{counter}")
        counter += 1
    try:
        source.rename(backup)
    except OSError:
        logger.warning("备份损坏的 %s 失败（不输出配置内容）", source.name)
        return None
    return backup


def _daemon_runtime_active() -> bool:
    """当前是否运行在 daemon 进程内（CLI 进程为 False）。"""
    try:
        from daemon.runtime_state import is_daemon_runtime_active

        return is_daemon_runtime_active()
    except Exception:  # noqa: BLE001 - daemon 不可用时按 CLI 处理
        return False


def reset_corrupt_mail_notifications() -> None:
    """清空本进程内的损坏邮箱配置通知去重记录（测试用）。"""
    with _NOTIFY_LOCK:
        _NOTIFIED_CORRUPT.clear()


def report_corrupt_mail_accounts(source: Path) -> bool:
    """记录损坏的邮箱账号文件：只打 WARNING，不改名。

    daemon 运行时额外写入一条通知中心通知；同一进程内对同一文件的同一
    mtime 只发一次，避免每次读取（早报、收件箱、今日页）重复提醒。

    参数：source 为损坏文件路径。
    返回：本次是否新发了一条通知。
    """
    source = Path(source)
    logger.warning(
        "%s 无法解析（编码错误、不是合法 JSON 或格式非法），已暂停使用（文件保留在原位，不输出配置内容）",
        source.name,
    )
    if not _daemon_runtime_active():
        return False
    try:
        stat = source.stat()
        resolved = str(source.resolve())
        key = (resolved, int(stat.st_mtime_ns))
    except OSError:
        key = (str(source), -1)
    with _NOTIFY_LOCK:
        if key in _NOTIFIED_CORRUPT:
            return False
        _NOTIFIED_CORRUPT.add(key)
    try:
        from daemon.notifications import add_notification

        add_notification(
            MAIL_CORRUPT_NOTIFICATION_TITLE,
            MAIL_CORRUPT_NOTIFICATION_BODY,
            MAIL_CONFIG_NOTIFICATION_SOURCE,
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响配置读取
        logger.warning("发送邮箱配置损坏通知失败（已忽略）：%s", exc)
        with _NOTIFY_LOCK:
            _NOTIFIED_CORRUPT.discard(key)
        return False
    return True


def mail_config_file_corrupt(path: Path | None = None) -> bool:
    """``DATA_DIR/mail_accounts.json`` 是否存在且无法解析。

    无法解析指编码错误（如 GBK）、不是合法 JSON 或 JSON 顶层既不是数组
    也不是对象（与配置读取的损坏判定一致）。文件不存在、为空或合法时返回
    False。只读文件，不触发告警或通知。

    参数：path 为配置文件路径，省略时取当前数据目录下的 mail_accounts.json。
    返回：文件损坏返回 True，否则 False。
    """
    if path is None:
        from .config_getters import mail_accounts_file

        path = mail_accounts_file()
    try:
        if not path.is_file():
            return False
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return True
    except OSError:
        return False
    if not raw.strip():
        return False
    try:
        payload = json.loads(raw)
    except ValueError:
        return True
    return not isinstance(payload, (list, dict))


__all__ = [
    "MAIL_CONFIG_NOTIFICATION_SOURCE",
    "MAIL_CORRUPT_BACKUP_PREFIX",
    "MAIL_CORRUPT_NOTIFICATION_BODY",
    "MAIL_CORRUPT_NOTIFICATION_TITLE",
    "mail_config_file_corrupt",
    "quarantine_corrupt_mail_accounts",
    "report_corrupt_mail_accounts",
    "reset_corrupt_mail_notifications",
]
