"""daemon 进程内状态：配置与 ``Daemon`` 生命周期/调度循环。"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent import config as agent_config
from agent import provider
from agent.config import get_settings

from . import actions as actions_store
from . import briefing_preset as briefing_preset_store
from . import mail_queue as mail_queue_store
from . import notifications as notifications_store
from . import parked as parked_store
from . import protocol
from .approvals import ApprovalRegistry
from .events import EventHub
from .runtime import BusyError, Runtime
from .schedule import ScheduleStore
from .store import Store

logger = logging.getLogger("daemon.server")


def _load_or_create_token(daemon_dir: Path, supplied: str | None) -> str:
    """委托给 ``daemon.server``，保证测试对 server 模块属性的 patch 生效。"""
    from . import server as server_module

    return server_module._load_or_create_token(daemon_dir, supplied)


@dataclass(slots=True)
class DaemonConfig:
    data_dir: Path
    web_dir: Path | None = None
    token: str | None = None
    approval_timeout: float = 60.0
    schedule_tick_seconds: float = 30.0
    mail_queue_tick_seconds: float = 1.0


def _config(value: DaemonConfig | str | Path | dict[str, Any] | None) -> DaemonConfig:
    if isinstance(value, DaemonConfig):
        value.data_dir = Path(value.data_dir)
        if value.web_dir is not None:
            value.web_dir = Path(value.web_dir)
        return value
    if isinstance(value, (str, Path)):
        return DaemonConfig(Path(value))
    if isinstance(value, dict):
        values = dict(value)
        if "data_dir" not in values:
            values["data_dir"] = get_settings().data_dir
        values["data_dir"] = Path(values["data_dir"])
        if values.get("web_dir") is not None:
            values["web_dir"] = Path(values["web_dir"])
        return DaemonConfig(**values)
    return DaemonConfig(get_settings().data_dir)


class Daemon:
    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.daemon_dir = config.data_dir / "daemon"
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.token = _load_or_create_token(self.daemon_dir, config.token)
        (self.daemon_dir / "token").chmod(0o600)
        self.runtime_id = uuid.uuid4().hex
        self.epoch = int(time.time())
        self.store = Store(config.data_dir)
        self.schedules = ScheduleStore(self.store.db_path)
        # C2：老用户的预置早报任务只更新过时的提示词（不动 enabled/cron，幂等）。
        try:
            migrated = briefing_preset_store.migrate_preset_prompts(self.schedules)
            if migrated:
                logger.info("已更新 %d 条旧版每日早报提示词", migrated)
        except Exception as exc:  # noqa: BLE001 - 迁移失败不阻止 daemon 启动
            logger.warning("更新旧版每日早报提示词失败：%s", exc)
        # F12：启动时恢复延迟发信队列（已过点的标记为重启补发）。
        try:
            overdue = mail_queue_store.recover_on_startup(
                db_path=self.store.db_path
            )
            if overdue:
                logger.info("重启恢复：%d 封延迟邮件已过发送时间，将立即发出", overdue)
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻止 daemon 启动
            logger.warning("启动恢复发信队列失败：%s", exc)
        # C1：启动时把停在 approved 的行标 failed（绝不自动重跑），并清理过期。
        try:
            crashed = parked_store.recover_on_startup(db_path=self.store.db_path)
            if crashed:
                logger.warning(
                    "启动恢复：%d 条待批准操作批准后执行中断，已标记 failed", crashed
                )
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻止 daemon 启动
            logger.warning("启动恢复待批准操作失败：%s", exc)
        # F11：启动时清理超过 90 天的操作记录。
        try:
            actions_store.purge_expired()
        except Exception as exc:  # noqa: BLE001 - 清理失败不阻止 daemon 启动
            logger.warning("启动清理过期操作记录失败：%s", exc)
        # F13：旧数据目录的文件历史在启动时迁移（迁移前自行备份，幂等）。
        try:
            from agent import file_history

            file_history.ensure_history_schema(config.data_dir)
        except Exception as exc:  # noqa: BLE001 - 迁移失败不阻止 daemon 启动
            logger.warning("启动迁移文件历史失败：%s", exc)
        # Turns left "running" belong to a process that died: close them
        # before anything looks at the session, or the session looks busy
        # forever.
        self.recovered_turns = self.store.recover_running_turns()
        if self.recovered_turns:
            logger.warning(
                "Recovered %d turn(s) left running by a previous daemon",
                self.recovered_turns,
            )
            # F7：为每个被恢复的会话写一条通知，提示用户说「继续」接手。
            latest_pending: dict[str, dict[str, Any]] = {}
            for item in self.store.recovered_checkpoints:
                latest_pending[str(item["session_id"])] = item["pending"]
            for session_id, pending in latest_pending.items():
                blocked = str(pending.get("blockedAt") or "未知步骤")
                try:
                    notifications_store.add_notification(
                        "上次任务被中断",
                        f"上次中断在 {blocked}，说『继续』即可接着做",
                        "recovery",
                        session_id,
                        db_path=self.store.db_path,
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败不阻止启动
                    logger.warning(
                        "写入崩溃恢复通知失败（session=%s）：%s", session_id, exc
                    )
        self.events = EventHub(self.store)
        self.approvals = ApprovalRegistry()
        self._models_lock = threading.Lock()
        self._models_cache: list[dict[str, Any]] | None = None
        self._models_expires = 0.0
        # 定时任务通知线程：close() 时等它们写完再返回，避免关闭后仍持
        # SQLite 连接（Windows 上临时目录清理会报 WinError 32）。
        self._notify_lock = threading.Lock()
        self._notify_threads: list[threading.Thread] = []
        self.runtime = Runtime(
            self.store,
            self.events,
            self.approvals,
            data_dir=config.data_dir,
            approval_timeout=config.approval_timeout,
        )
        # L5：每天首次启动把 DATA_DIR 打包到 backups/YYYY-MM-DD.zip（保留 7 份）。
        try:
            from .backups import create_daily_backup

            self.backup_path = create_daily_backup(config.data_dir)
        except Exception as exc:  # noqa: BLE001 - 备份失败不能阻止 daemon 启动
            self.backup_path = None
            logger.warning("每日备份启动钩子失败（已忽略）：%s", exc)

    def model_catalog(self) -> list[dict[str, Any]]:
        """P1: normalized Magpie catalog, cached for 60 seconds."""
        now = time.monotonic()
        with self._models_lock:
            if self._models_cache is not None and now < self._models_expires:
                return [dict(item) for item in self._models_cache]
            details = provider.list_model_details()
            models = [
                {
                    "id": detail["id"],
                    "displayName": detail.get("display_name") or detail["id"],
                    "contextWindow": detail.get("context_window"),
                    "maxOutputTokens": detail.get("max_output"),
                    "reasoning": None,
                    "toolCall": None,
                }
                for detail in details
            ]
            self._models_cache = models
            self._models_expires = now + 60.0
            return [dict(item) for item in models]

    async def tick_schedules(self, now: float | None = None) -> int:
        """Fire due schedules once; busy sessions are deferred, never queued."""
        current = float(now if now is not None else time.time())
        # C1：顺带清理 7 天未处理的待批准操作（不另起线程）。
        try:
            await asyncio.to_thread(
                parked_store.expire_pending, now=current, db_path=self.store.db_path
            )
        except Exception:  # noqa: BLE001 - 清理失败不阻断调度循环
            logger.exception("清理过期待批准操作失败（已忽略）")
        due = await asyncio.to_thread(self.schedules.due, current)
        fired = 0
        for item in due:
            schedule_id = str(item["id"])
            session_id = str(item["session_id"])
            if self.runtime.is_streaming(session_id):
                # 会话已有回合在跑：跳过本轮，推进到下一个 cron 时刻，
                # 不等待、不排队，避免堆积。
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                logger.info(
                    "定时任务跳过（会话正在运行）：schedule=%s session=%s",
                    schedule_id,
                    session_id,
                )
                continue
            request_id = f"sched-{schedule_id}-{int(current)}"
            agent_schedule = (
                str(item.get("created_by") or "user") == "agent"
            )
            try:
                last_seq = await asyncio.to_thread(
                    self.events.last_seq, session_id
                )
                turn = await asyncio.to_thread(
                    self.runtime.start_turn,
                    session_id,
                    request_id,
                    str(item["prompt"]),
                    permission_mode=(
                        agent_config.PERMISSION_MODE_ASK
                        if agent_schedule
                        else None
                    ),
                    schedule_id=schedule_id,
                    agent_schedule=agent_schedule,
                    persist_permission=not agent_schedule,
                )
            except BusyError:
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                logger.info(
                    "定时任务跳过（start_turn 忙）：schedule=%s session=%s",
                    schedule_id,
                    session_id,
                )
                continue
            except Exception as exc:  # noqa: BLE001 - scheduler must keep running
                logger.warning(
                    "定时任务触发失败（schedule=%s）：%s", schedule_id, exc
                )
                await asyncio.to_thread(self.schedules.defer, schedule_id, current)
                continue

            try:
                await asyncio.to_thread(
                    self.schedules.mark_fired, schedule_id, current
                )
            except Exception:  # noqa: BLE001 - bookkeeping must not stop the tick
                logger.exception(
                    "定时任务推进 next_run 失败（schedule=%s）", schedule_id
                )

            turn_id = str(turn.get("id") or turn.get("turnId") or "")
            if turn_id:
                try:
                    self.events.publish(
                        session_id,
                        turn_id,
                        protocol.EVENT_SCHEDULE_FIRED,
                        {
                            "scheduleId": schedule_id,
                            "turnId": turn_id,
                            "sessionId": session_id,
                        },
                    )
                except Exception:  # noqa: BLE001 - event failure must not stop the tick
                    logger.exception(
                        "发布 schedule.fired 失败（schedule=%s）", schedule_id
                    )
                self._watch_schedule_turn(
                    session_id,
                    turn_id,
                    self._schedule_notification_title(item),
                    last_seq,
                    schedule_id=schedule_id,
                    source=str(item.get("source") or ""),
                )
            fired += 1
        return fired

    @staticmethod
    def _schedule_notification_title(item: dict[str, Any]) -> str:
        """通知标题：优先任务名，否则回退到提示词摘要。"""
        name = str(item.get("name") or "").strip()
        if name:
            return name
        prompt = str(item.get("prompt") or "").strip()
        if prompt:
            return prompt[:80]
        return "定时任务"

    def _watch_schedule_turn(
        self,
        session_id: str,
        turn_id: str,
        title: str,
        after_seq: int,
        schedule_id: str | None = None,
        source: str = "",
    ) -> None:
        """等该定时回合的终态事件（turn.end）后写一条通知。

        用 ``subscribe_replay`` 从启动前的游标补发，避免回合在订阅前就
        结束导致漏掉通知；写入通知失败只记日志，不影响调度。
        预置早报（``preset:briefing``）判定「今日无事」时只写通知中心，
        标记 ``silent`` 不弹系统通知。
        """
        state: dict[str, Any] = {
            "done": False,
            "lock": threading.Lock(),
            "unsubscribe": None,
        }

        def deliver(event_data: dict[str, Any]) -> None:
            summary = str(event_data.get("reply") or "").strip()
            if not summary:
                summary = str(event_data.get("message") or "").strip()
            if not summary:
                status = str(event_data.get("status") or "").strip()
                summary = f"状态：{status}" if status else ""
            body = summary[:200]
            silent = False
            if (
                source == briefing_preset_store.PRESET_SOURCE
                and briefing_preset_store.is_briefing_quiet(summary)
            ):
                # C2：有待批准操作时即使模型回「今日无事」也不静默（只读查询）。
                silent = (
                    parked_store.count_pending_readonly(
                        db_path=self.store.db_path
                    )
                    == 0
                )

            def _record() -> None:
                try:
                    notifications_store.add_notification(
                        title,
                        body,
                        "schedule",
                        session_id,
                        schedule_id=schedule_id,
                        silent=silent,
                    )
                except Exception as exc:  # noqa: BLE001 - 通知失败只记日志
                    logger.warning(
                        "定时任务通知写入失败（session=%s turn=%s）：%s",
                        session_id,
                        turn_id,
                        exc,
                    )

            thread = threading.Thread(
                target=_record,
                name=f"schedule-notify-{turn_id[:8]}",
                daemon=True,
            )
            with self._notify_lock:
                self._notify_threads = [
                    item for item in self._notify_threads if item.is_alive()
                ]
                self._notify_threads.append(thread)
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001 - 线程启动失败只记日志
                with self._notify_lock:
                    if thread in self._notify_threads:
                        self._notify_threads.remove(thread)
                logger.warning("定时任务通知线程启动失败：%s", exc)

        def on_event(event: dict[str, Any]) -> None:
            if event.get("name") != protocol.EVENT_TURN_END:
                return
            if str(event.get("turnId") or "") != turn_id:
                return
            with state["lock"]:
                if state["done"]:
                    return
                state["done"] = True
            unsubscribe = state.get("unsubscribe")
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:  # noqa: BLE001
                    pass
            data = event.get("data")
            deliver(data if isinstance(data, dict) else {})

        try:
            backlog, unsubscribe = self.events.subscribe_replay(
                session_id, after_seq, on_event
            )
        except Exception as exc:  # noqa: BLE001 - 订阅失败只记日志
            logger.warning(
                "定时任务通知订阅失败（session=%s turn=%s）：%s",
                session_id,
                turn_id,
                exc,
            )
            return
        state["unsubscribe"] = unsubscribe
        for event in backlog:
            on_event(event)
        if state["done"]:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                pass

    async def run_schedule_loop(self) -> None:
        """Background loop started by the app lifespan; cancellable on shutdown."""
        interval = max(
            0.05, float(self.config.schedule_tick_seconds or 30.0)
        )
        # 先等一个间隔再扫：刚启动时不要和临时目录初始化/测试清理争用
        # SQLite 文件句柄；之后每 interval 扫一次。
        await asyncio.sleep(interval)
        while True:
            try:
                fired = await self.tick_schedules()
                if fired:
                    logger.info("定时任务本轮触发 %d 条", fired)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - scheduler must survive a bad tick
                logger.exception("定时任务 tick 失败（已忽略）")
            await asyncio.sleep(interval)

    async def tick_mail_queue(self, now: float | None = None) -> list[dict[str, Any]]:
        """F12：发送所有已到点的延迟邮件（单封失败不影响后续项）。"""
        # C1：顺带清理 7 天未处理的待批准操作（不另起线程）。
        try:
            await asyncio.to_thread(
                parked_store.expire_pending, now=now, db_path=self.store.db_path
            )
        except Exception:  # noqa: BLE001 - 清理失败不阻断发信循环
            logger.exception("清理过期待批准操作失败（已忽略）")
        return await asyncio.to_thread(mail_queue_store.process_due, now)

    async def run_mail_queue_loop(self) -> None:
        """F12 延迟发信循环：启动立即扫一次（恢复已过点项），之后按间隔轮询。"""
        interval = max(
            0.05, float(self.config.mail_queue_tick_seconds or 1.0)
        )
        while True:
            try:
                sent = await self.tick_mail_queue()
                if sent:
                    logger.info("延迟发信队列本轮处理 %d 封", len(sent))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 队列循环必须存活
                logger.exception("延迟发信 tick 失败（已忽略）")
            await asyncio.sleep(interval)

    def close(self) -> None:
        self.runtime.close()
        # 回合线程已停；再等已排队的通知线程写完并关闭 SQLite 连接。
        current = threading.current_thread()
        while True:
            with self._notify_lock:
                pending = [
                    item
                    for item in self._notify_threads
                    if item.is_alive() and item is not current
                ]
                self._notify_threads = [
                    item for item in self._notify_threads if item.is_alive()
                ]
            if not pending:
                return
            for item in pending:
                item.join(timeout=10.0)
