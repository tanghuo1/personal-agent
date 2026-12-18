"""邮箱账号配置文件辅助模块（损坏文件备份）。"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger("agent.config")

MAIL_CORRUPT_BACKUP_PREFIX = "corrupt-"


def quarantine_corrupt_mail_accounts(source: Path) -> Path | None:
    """把损坏的邮箱账号文件改名为 ``mail_accounts.json.corrupt-<时间戳>``。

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
