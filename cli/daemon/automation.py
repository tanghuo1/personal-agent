"""本地自动化循环：早报 / 监控巡检 / 网关巡检定时执行（纯本地，不调模型）。

由 daemon 的 lifespan 启动，和 ``run_schedule_loop`` 并列运行：

- 所有任务都在进程内**直接调用同步函数**（不启动子进程），用
  ``asyncio.to_thread`` 包一层避免阻塞事件循环；
- cron 解析与下次触发时间复用 :mod:`daemon.schedule` 的
  ``parse_cron`` / ``next_run``（cron 精度到分钟，本地时区）；
- 每个任务独立 try/except：某个任务抛异常只记日志，不影响其它任务和主循环；
- 事件通过注入的 ``on_event(kind, payload)`` 回调发出（由 server 注入，
  实际做桌面通知 + 日志）。

三条内置任务：
1. ``briefing``      —— :func:`tools.briefing_tools.daily_briefing`；
2. ``watch_check``   —— :func:`tools.watch_tools.watch_check`，只有 ``changed``
   非空时才发事件；没有配置任何启用的监控项时直接跳过；
3. ``gateway_check`` —— :func:`tools.gateway_health_tools.gateway_health`，
   只在 ``best`` 发生变化或出现新增失败模型时才发事件。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent import config as agent_config
from agent import provider as agent_provider

from .notifications import add_notification
from .schedule import next_run, parse_cron
from tools.briefing_tools import daily_briefing
from tools.gateway_health_tools import gateway_health
from tools.watch_tools import watch_check

logger = logging.getLogger(__name__)

WATCHES_FILENAME = "watches.json"

# 任务 kind 常量（同时也是 on_event 的 kind 参数）。
KIND_BRIEFING = "briefing"
KIND_WATCH_CHECK = "watch_check"
KIND_GATEWAY_CHECK = "gateway_check"

# H6：主模型连续探测失败多少次后自动切到 FALLBACK_MODELS。
GATEWAY_FAILURE_THRESHOLD = 3


@dataclass
class _Task:
    """一个内置自动化任务的运行状态。"""

    kind: str
    cron: str
    runner: Callable[[], tuple[str, dict[str, Any]] | None]
    spec: Any = None
    last_run: float | None = None
    next_run: float | None = None


class AutomationRunner:
    """按 cron 驱动三条本地任务的异步循环。

    参数（全部为关键字参数）：
        cron_parser: 解析 cron 表达式的可调用对象（默认 ``daemon.schedule.parse_cron``）。
        now_fn: 返回当前时间戳（秒）的可调用对象（默认 ``time.time``）。
        on_event: 事件回调 ``(kind: str, payload: dict) -> None``。
        data_dir: 数据目录，用于判断是否配置了 watches。
    """

    def __init__(
        self,
        *,
        cron_parser: Callable[[str], Any] | None = None,
        now_fn: Callable[[], float] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        data_dir: str | Path | None = None,
        tick_seconds: float | None = None,
        briefing_cron: str | None = None,
        watch_check_cron: str | None = None,
        gateway_check_cron: str | None = None,
    ) -> None:
        import time as _time

        self._cron_parser = cron_parser or parse_cron
        self._now_fn = now_fn or _time.time
        self._on_event = on_event or (lambda kind, payload: None)
        self._data_dir = Path(data_dir) if data_dir is not None else Path(
            agent_config.get_settings().data_dir
        )
        self._tick_seconds = (
            float(tick_seconds)
            if tick_seconds is not None
            else float(agent_config.get_automation_tick_seconds())
        )

        # 网关巡检的上一次结果（用于判断 best 变化 / 新增失败）。
        self._gateway_best: str | None = None
        self._gateway_failed: set[str] = set()
        self._gateway_seen = False
        # H6：自愈切换状态。
        self._gateway_primary_model: str | None = None
        self._gateway_fail_streak = 0
        self._gateway_switched_to: str | None = None
        self._gateway_previous_active: str | None = None

        briefing_expr = briefing_cron or agent_config.get_briefing_cron()
        watch_expr = watch_check_cron or agent_config.get_watch_check_cron()
        gateway_expr = gateway_check_cron or agent_config.get_gateway_check_cron()

        self._tasks: list[_Task] = [
            _Task(KIND_BRIEFING, briefing_expr, self._run_briefing),
            _Task(KIND_WATCH_CHECK, watch_expr, self._run_watch_check),
            _Task(KIND_GATEWAY_CHECK, gateway_expr, self._run_gateway_check),
        ]
        now = float(self._now_fn())
        for task in self._tasks:
            try:
                task.spec = self._cron_parser(task.cron)
                task.next_run = next_run(task.spec, now)
            except Exception as exc:  # noqa: BLE001 - 单条坏 cron 不拖垮其它任务
                logger.warning(
                    "本地自动化任务 %s 的 cron 非法（%r）：%s",
                    task.kind,
                    task.cron,
                    exc,
                )
                task.spec = None
                task.next_run = None

    # ------------------------------------------------------------------
    # 各任务的同步执行函数（返回 (kind, payload) 或 None 表示不发事件）
    # ------------------------------------------------------------------
    def _run_briefing(self) -> tuple[str, dict[str, Any]] | None:
        result = daily_briefing({})
        if not isinstance(result, dict) or not result.get("ok"):
            logger.warning(
                "早报生成失败：%s",
                (result or {}).get("message") if isinstance(result, dict) else result,
            )
            return None
        data = result.get("data") or {}
        payload = {
            "text": str(data.get("text") or ""),
            "date": str(data.get("date") or ""),
            "counts": data.get("counts") or {},
            "message": str(result.get("message") or ""),
        }
        return KIND_BRIEFING, payload

    def _has_enabled_watches(self) -> bool:
        """检查 ``data_dir/watches.json`` 是否存在至少一个启用的监控项。"""
        path = self._data_dir / WATCHES_FILENAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as exc:
            logger.warning("读取监控配置失败（%s）：%s", path, exc)
            return False
        if isinstance(raw, dict):
            items = raw.get("watches")
        elif isinstance(raw, list):
            items = raw
        else:
            items = None
        if not isinstance(items, list):
            return False
        return any(
            isinstance(item, dict) and bool(item.get("enabled", True))
            for item in items
        )

    def _run_watch_check(self) -> tuple[str, dict[str, Any]] | None:
        if not self._has_enabled_watches():
            logger.debug("未配置监控项，跳过 watch_check")
            return None
        result = watch_check({})
        if not isinstance(result, dict) or not result.get("ok"):
            logger.warning(
                "监控巡检失败：%s",
                (result or {}).get("message") if isinstance(result, dict) else result,
            )
            return None
        data = result.get("data") or {}
        changed = data.get("changed") or []
        if not changed:
            return None
        return KIND_WATCH_CHECK, {
            "changed": changed,
            "count": len(changed),
            "unchanged": int(data.get("unchanged") or 0),
            "message": str(result.get("message") or ""),
        }

    def _resolve_gateway_primary(self) -> str | None:
        """解析并缓存主模型名（不随自愈切换变化）。"""
        if self._gateway_primary_model:
            return self._gateway_primary_model
        try:
            model = agent_provider.resolve_model()
        except Exception:  # noqa: BLE001 - 未配置模型时不启用自愈
            return None
        if isinstance(model, str) and model.strip():
            self._gateway_primary_model = model.strip()
            return self._gateway_primary_model
        return None

    def _notify_gateway_fallback(self, title: str, body: str) -> None:
        """写入通知中心（H3 会按配置触发外部推送）；失败不影响巡检。"""
        try:
            add_notification(title, body, "gateway_fallback")
        except Exception:  # noqa: BLE001 - 通知失败不拖垮自动化
            logger.exception("写入模型自愈通知失败")

    def _handle_gateway_fallback(
        self, ok_names: set[str], failed_names: set[str]
    ) -> dict[str, Any]:
        """主模型连续 3 次探测失败时切到 FALLBACK_MODELS 的第一个可用模型，恢复后切回。"""
        info: dict[str, Any] = {"switched_to": self._gateway_switched_to, "restored": False}
        primary = self._resolve_gateway_primary()
        if not primary:
            return info
        fallbacks = agent_config.get_fallback_models()

        if self._gateway_switched_to:
            if primary in ok_names:
                previous = self._gateway_previous_active
                try:
                    if previous:
                        agent_provider.set_active_model(previous)
                    else:
                        agent_provider.clear_active_model()
                except Exception:  # noqa: BLE001
                    logger.exception("切回主模型失败：%s", primary)
                    return info
                from_model = self._gateway_switched_to
                self._gateway_switched_to = None
                self._gateway_previous_active = None
                self._gateway_fail_streak = 0
                info["switched_to"] = None
                info["restored"] = True
                self._notify_gateway_fallback(
                    "模型已恢复",
                    f"主模型 {primary} 已恢复可用，已从备用模型 {from_model} 切回",
                )
            return info

        if primary in failed_names:
            self._gateway_fail_streak += 1
        elif primary in ok_names:
            self._gateway_fail_streak = 0
            return info
        else:
            return info

        if self._gateway_fail_streak < GATEWAY_FAILURE_THRESHOLD:
            return info
        if not fallbacks:
            return info
        fallback = next(
            (name for name in fallbacks if name in ok_names and name != primary),
            None,
        )
        if fallback is None:
            logger.warning(
                "主模型 %s 连续 %d 次探测失败，但 FALLBACK_MODELS 中没有可用模型",
                primary,
                self._gateway_fail_streak,
            )
            return info
        self._gateway_previous_active = agent_provider.get_active_model()
        try:
            agent_provider.set_active_model(fallback)
        except Exception:  # noqa: BLE001
            logger.exception("切换到备用模型失败：%s", fallback)
            return info
        self._gateway_switched_to = fallback
        info["switched_to"] = fallback
        self._notify_gateway_fallback(
            "模型已自动切换",
            f"主模型 {primary} 连续 {GATEWAY_FAILURE_THRESHOLD} 次探测失败，"
            f"已切换到备用模型 {fallback}",
        )
        return info

    def _run_gateway_check(self) -> tuple[str, dict[str, Any]] | None:
        result = gateway_health({})
        if not isinstance(result, dict) or not result.get("ok"):
            logger.warning(
                "网关巡检失败：%s",
                (result or {}).get("message") if isinstance(result, dict) else result,
            )
            return None
        data = result.get("data") or {}
        available = [
            item for item in (data.get("ok") or []) if isinstance(item, dict)
        ]
        failed = [item for item in (data.get("failed") or []) if isinstance(item, dict)]
        best = data.get("best")
        best = str(best) if isinstance(best, str) and best else None
        failed_names = {str(item.get("model") or "") for item in failed}
        failed_names.discard("")
        ok_names = {str(item.get("model") or "") for item in available}
        ok_names.discard("")

        new_failures = failed_names - self._gateway_failed
        best_changed = self._gateway_seen and best != self._gateway_best
        self._gateway_seen = True
        self._gateway_best = best
        self._gateway_failed = failed_names

        fallback_info = self._handle_gateway_fallback(ok_names, failed_names)

        if not best_changed and not new_failures:
            return None
        return KIND_GATEWAY_CHECK, {
            "best": best,
            "ok": available,
            "failed": failed,
            "new_failures": sorted(new_failures),
            "fallback_model": fallback_info.get("switched_to"),
            "restored": bool(fallback_info.get("restored")),
            "message": str(result.get("message") or ""),
        }

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------
    def _next_after(self, task: _Task, now: float) -> float | None:
        try:
            if task.spec is not None:
                return next_run(task.spec, now)
            return next_run(task.cron, now)
        except Exception:  # noqa: BLE001 - 计算失败时停用本任务
            logger.exception("计算下一次触发时间失败：%s", task.kind)
            return None

    async def tick(self) -> int:
        """检查三个任务是否到点；到点则用 to_thread 执行对应同步函数。

        返回本轮实际执行的任务数（未配置监控项而被跳过的 watch_check 不计）。
        单个任务异常只记日志，不影响其它任务。
        """
        now = float(self._now_fn())
        fired = 0
        for task in self._tasks:
            if task.next_run is None or now < task.next_run:
                continue
            task.last_run = now
            task.next_run = self._next_after(task, now)
            try:
                event = await asyncio.to_thread(task.runner)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单任务失败不影响其它任务
                logger.exception("本地自动化任务执行失败：%s", task.kind)
                continue
            if event is None:
                continue
            fired += 1
            kind, payload = event
            try:
                self._on_event(kind, payload)
            except Exception:  # noqa: BLE001 - 回调失败也不影响主循环
                logger.exception("本地自动化事件回调失败：%s", kind)
        return fired

    async def run(self) -> None:
        """后台循环：``await sleep(tick_seconds)`` 后 ``await tick()``，可 cancel。"""
        interval = max(0.05, float(self._tick_seconds or 60.0))
        while True:
            try:
                await asyncio.sleep(interval)
                fired = await self.tick()
                if fired:
                    logger.info("本地自动化本轮执行 %d 项", fired)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 循环必须能承受坏 tick
                logger.exception("本地自动化 tick 失败（已忽略）")


__all__ = [
    "AutomationRunner",
    "KIND_BRIEFING",
    "KIND_GATEWAY_CHECK",
    "KIND_WATCH_CHECK",
    "WATCHES_FILENAME",
]
