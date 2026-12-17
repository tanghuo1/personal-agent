"""L7 本地 token 用量上限：日/月预算、80% 通知一次、100% 对话入口提示。

- 配置：``USAGE_DAILY_LIMIT`` / ``USAGE_MONTHLY_LIMIT``（token 数，默认空 = 不限）；
- 台账：``<DATA_DIR>/usage.json``，按日期（``YYYY-MM-DD``）与月份（``YYYY-MM``）累计
  每次模型响应的 token 用量；
- 达到 80%：每个周期通过 H3 ``daemon.notifications.add_notification`` 通知一次；
- 达到 100%：:func:`check_before_chat` 返回可读中文提示，由对话入口展示并阻止新对话。

所有异常都只记日志，不影响正常对话。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger(__name__)

USAGE_FILENAME = "usage.json"
USAGE_DAILY_LIMIT_ENV = "USAGE_DAILY_LIMIT"
USAGE_MONTHLY_LIMIT_ENV = "USAGE_MONTHLY_LIMIT"
NOTIFY_THRESHOLD_PERCENT = 80
NOTIFICATION_SOURCE = "usage_limit"

_LOCK = threading.RLock()


def usage_file() -> Path:
    """本地用量台账路径：``<DATA_DIR>/usage.json``。"""
    return Path(config.get_settings().data_dir) / USAGE_FILENAME


def _coerce_day(now: date | datetime | str | None) -> date:
    if now is None:
        return date.today()
    if isinstance(now, datetime):
        return now.date()
    if isinstance(now, date):
        return now
    if isinstance(now, str):
        return date.fromisoformat(now.strip()[:10])
    raise TypeError(f"不支持的日期类型：{type(now).__name__}")


def _period_keys(day: date) -> tuple[str, str]:
    return day.isoformat(), day.strftime("%Y-%m")


def get_limits() -> tuple[int | None, int | None]:
    """返回 ``(daily_limit, monthly_limit)``；未配置/非法为 ``None``。"""
    settings = config.get_settings()
    daily = getattr(settings, "usage_daily_limit", None)
    monthly = getattr(settings, "usage_monthly_limit", None)
    return (
        int(daily) if isinstance(daily, int) and daily > 0 else None,
        int(monthly) if isinstance(monthly, int) and monthly > 0 else None,
    )


MODEL_UNKNOWN = "unknown"


def _empty_ledger() -> dict[str, Any]:
    return {"daily": {}, "monthly": {}, "models": {}, "notified": {}}


def _load_ledger(path: Path | None = None) -> dict[str, Any]:
    target = path or usage_file()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_ledger()
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("读取用量台账失败，按空台账处理：%s（%s）", target, exc)
        return _empty_ledger()
    if not isinstance(raw, dict):
        return _empty_ledger()
    ledger = _empty_ledger()
    for key in ("daily", "monthly"):
        section = raw.get(key)
        if isinstance(section, dict):
            ledger[key] = {
                str(name): int(value)
                for name, value in section.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
    models = raw.get("models")
    if isinstance(models, dict):
        for day_key, section in models.items():
            if not isinstance(section, dict):
                continue
            ledger["models"][str(day_key)] = {
                str(name): int(value)
                for name, value in section.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
    notified = raw.get("notified")
    if isinstance(notified, dict):
        ledger["notified"] = {str(key): True for key in notified.keys()}
    return ledger


def _save_ledger(ledger: dict[str, Any]) -> None:
    target = usage_file()
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(ledger, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        logger.warning("写入用量台账失败（已忽略）：%s（%s）", target, exc)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _prune_ledger(ledger: dict[str, Any], day: date) -> None:
    """只保留最近 35 天 / 13 个月的台账与通知标记，避免文件无限增长。"""
    daily_key, monthly_key = _period_keys(day)
    daily_keys = sorted(
        key for key in ledger["daily"].keys() if key <= daily_key
    )
    for key in daily_keys[:-35]:
        ledger["daily"].pop(key, None)
    monthly_keys = sorted(
        key for key in ledger["monthly"].keys() if key <= monthly_key
    )
    for key in monthly_keys[:-13]:
        ledger["monthly"].pop(key, None)
    model_keys = sorted(
        key for key in ledger["models"].keys() if key <= daily_key
    )
    for key in model_keys[:-35]:
        ledger["models"].pop(key, None)
    notified = ledger.get("notified") or {}
    if isinstance(notified, dict):
        # 通知标记只保留当前周期及之后的（旧的按 key 排序裁剪）。
        for key in list(notified.keys()):
            if key.startswith("daily:") and key[6:6 + 10] < daily_key:
                notified.pop(key, None)
            elif key.startswith("monthly:") and key[8:] < monthly_key:
                notified.pop(key, None)


def _compute_status(
    ledger: dict[str, Any],
    day: date,
    limits: tuple[int | None, int | None],
) -> dict[str, Any]:
    daily_key, monthly_key = _period_keys(day)
    daily_limit, monthly_limit = limits
    daily_used = int(ledger["daily"].get(daily_key, 0))
    monthly_used = int(ledger["monthly"].get(monthly_key, 0))
    daily_models: dict[str, int] = {}
    monthly_models: dict[str, int] = {}
    for key, section in (ledger.get("models") or {}).items():
        if not isinstance(section, dict) or not key.startswith(monthly_key):
            continue
        for name, value in section.items():
            try:
                amount = int(value)
            except (TypeError, ValueError):
                continue
            monthly_models[name] = monthly_models.get(name, 0) + amount
            if key == daily_key:
                daily_models[name] = daily_models.get(name, 0) + amount
    model_names = sorted(
        set(daily_models) | set(monthly_models),
        key=lambda name: (-monthly_models.get(name, 0), -daily_models.get(name, 0), name),
    )
    return {
        "date": daily_key,
        "month": monthly_key,
        "daily_used": daily_used,
        "daily_limit": daily_limit,
        "monthly_used": monthly_used,
        "monthly_limit": monthly_limit,
        "daily_ratio": (daily_used / daily_limit) if daily_limit else None,
        "monthly_ratio": (monthly_used / monthly_limit) if monthly_limit else None,
        "models": [
            {
                "model": name,
                "daily_used": daily_models.get(name, 0),
                "monthly_used": monthly_models.get(name, 0),
            }
            for name in model_names
        ],
    }


def _reached_80(used: int, limit: int | None) -> bool:
    return bool(limit) and used * 100 >= limit * NOTIFY_THRESHOLD_PERCENT


def _mark_and_notify(
    ledger: dict[str, Any], day: date, status: dict[str, Any]
) -> bool:
    """检查 80% 阈值；首次达到时标记并发送一次通知，返回是否发送。"""
    daily_key, monthly_key = _period_keys(day)
    notified = ledger.setdefault("notified", {})
    reached: list[str] = []
    if _reached_80(status["daily_used"], status["daily_limit"]):
        key = f"daily:{daily_key}"
        if not notified.get(key):
            notified[key] = True
            reached.append("daily")
    if _reached_80(status["monthly_used"], status["monthly_limit"]):
        key = f"monthly:{monthly_key}"
        if not notified.get(key):
            notified[key] = True
            reached.append("monthly")
    if not reached:
        return False

    parts: list[str] = []
    if "daily" in reached:
        used, limit = status["daily_used"], status["daily_limit"] or 1
        parts.append(f"今日用量 {used}/{limit} tokens（{round(used * 100 / limit)}%）")
    if "monthly" in reached:
        used, limit = status["monthly_used"], status["monthly_limit"] or 1
        parts.append(f"本月用量 {used}/{limit} tokens（{round(used * 100 / limit)}%）")
    title = "用量提醒：已达 80%"
    body = "；".join(parts) + "。可在 .env 调高 USAGE_DAILY_LIMIT / USAGE_MONTHLY_LIMIT。"
    try:
        from daemon.notifications import add_notification

        add_notification(title, body, NOTIFICATION_SOURCE)
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响用量记录
        logger.warning("发送用量提醒通知失败（已忽略）：%s", exc)
    return True


def get_status(now: date | datetime | str | None = None) -> dict[str, Any]:
    """返回当前周期用量与上限快照（不写文件、不发通知）。"""
    day = _coerce_day(now)
    with _LOCK:
        ledger = _load_ledger()
        return _compute_status(ledger, day, get_limits())


def record_usage(
    tokens: int,
    *,
    now: date | datetime | str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """把一次响应的 token 数累加到台账（含按模型拆分）；首次达到 80% 时发一次通知。"""
    day = _coerce_day(now)
    try:
        amount = max(0, int(tokens or 0))
    except (TypeError, ValueError):
        amount = 0
    with _LOCK:
        limits = get_limits()
        ledger = _load_ledger()
        status = _compute_status(ledger, day, limits)
        if limits == (None, None):
            # 默认不限：不落盘，不产生额外副作用。
            return status
        daily_key, monthly_key = _period_keys(day)
        ledger["daily"][daily_key] = int(ledger["daily"].get(daily_key, 0)) + amount
        ledger["monthly"][monthly_key] = int(ledger["monthly"].get(monthly_key, 0)) + amount
        model_name = str(model).strip() if model is not None else ""
        if not model_name:
            model_name = MODEL_UNKNOWN
        day_models = ledger["models"].setdefault(daily_key, {})
        day_models[model_name] = int(day_models.get(model_name, 0)) + amount
        _prune_ledger(ledger, day)
        status = _compute_status(ledger, day, limits)
        _mark_and_notify(ledger, day, status)
        _save_ledger(ledger)
        return status


def get_report(
    now: date | datetime | str | None = None, *, notify: bool = True
) -> dict[str, Any]:
    """用量面板数据（含按模型拆分）；有上限且首次达到 80% 时补发一次通知。"""
    day = _coerce_day(now)
    with _LOCK:
        limits = get_limits()
        ledger = _load_ledger()
        status = _compute_status(ledger, day, limits)
        if notify and limits != (None, None) and _mark_and_notify(ledger, day, status):
            _prune_ledger(ledger, day)
            _save_ledger(ledger)
        return status


def _limit_messages(status: dict[str, Any]) -> list[str]:
    messages: list[str] = []
    daily_limit = status.get("daily_limit")
    if daily_limit and status["daily_used"] >= daily_limit:
        messages.append(
            f"今日用量已达上限（{status['daily_used']}/{daily_limit} tokens），"
            "请等待次日重置或调高 USAGE_DAILY_LIMIT"
        )
    monthly_limit = status.get("monthly_limit")
    if monthly_limit and status["monthly_used"] >= monthly_limit:
        messages.append(
            f"本月用量已达上限（{status['monthly_used']}/{monthly_limit} tokens），"
            "请等待下月重置或调高 USAGE_MONTHLY_LIMIT"
        )
    return messages


def check_before_chat(now: date | datetime | str | None = None) -> str | None:
    """对话入口调用：达到 100% 返回可读提示文本，否则返回 ``None``。

    同时补发一次 80% 通知（用于跨进程/手工写入台账后的首次对话）。
    """
    day = _coerce_day(now)
    with _LOCK:
        limits = get_limits()
        if limits == (None, None):
            return None
        ledger = _load_ledger()
        status = _compute_status(ledger, day, limits)
        if _mark_and_notify(ledger, day, status):
            _save_ledger(ledger)
        messages = _limit_messages(status)
    if not messages:
        return None
    return "已达用量上限，暂时无法开始新对话：" + "；".join(messages) + "。"


# 兼容别名：对话入口按“生成对话提示”的语义调用时使用。
before_chat_hint = check_before_chat
check_usage_limits = check_before_chat


__all__ = [
    "NOTIFICATION_SOURCE",
    "NOTIFY_THRESHOLD_PERCENT",
    "USAGE_DAILY_LIMIT_ENV",
    "USAGE_FILENAME",
    "USAGE_MONTHLY_LIMIT_ENV",
    "MODEL_UNKNOWN",
    "before_chat_hint",
    "check_before_chat",
    "check_usage_limits",
    "get_limits",
    "get_report",
    "get_status",
    "record_usage",
    "usage_file",
]
