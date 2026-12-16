"""后台任务管理器（W4 阶段 V / MASTER-PLAN P2 #14）。

长命令放到后台线程里跑，主对话不被阻塞；任务完成后由 CLI 插一条 system 消息
（必要时再弹桌面通知）。设计要点：

- **线程池**：最多 ``BG_MAX_TASKS``（默认 3）个任务并发，多出的排队（``queued``）；
  工作线程全部是 daemon，进程退出时不会因为一条长命令卡住（与
  ``ThreadPoolExecutor`` 的 atexit join 行为不同）。
- **超时**：单任务 ``BG_TIMEOUT``（默认 600 秒）；超时任务标 ``error``，
  输出里保留已产生的部分。
- **命令规则与 run_shell 完全一致**：直接复用 ``tools.shell_tool.run_shell``，
  因此 argv 直启（不经 shell 解释器）、白名单 / 权限分级、输出截断规则都只有
  一份实现，不会出现“后台与前台判定不一致”。
- **任务记录**：id / 命令 / 状态 / 开始与结束时间 / 输出尾部 2000 字。
- **完成回调**：注册监听函数即可（CLI 用它在会话里插系统消息 + 弹桌面通知）；
  监听函数异常只记日志，不影响任务状态。

非 TTY / 一次性模式仍然可以提交与查看任务，只是没人监听完成事件
（没有系统消息入口，也不弹通知）。
"""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from agent import config

logger = logging.getLogger(__name__)

# 任务状态：排队 → 运行 → 成功 / 失败（超时、权限拒绝、命令异常都算失败）。
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_OK = "ok"
STATUS_ERROR = "error"

#: 状态的中文短标签（``/tasks`` 与系统消息共用）。
STATUS_LABELS = {
    STATUS_QUEUED: "排队",
    STATUS_RUNNING: "运行中",
    STATUS_OK: "完成",
    STATUS_ERROR: "失败",
}

#: 输出尾部保留的字符数（任务记录只存尾部，避免长命令撑爆内存）。
OUTPUT_TAIL_CHARS = config.BG_OUTPUT_TAIL_CHARS

#: 命令摘要长度（``/tasks`` 列表里单行展示用）。
COMMAND_SUMMARY_CHARS = 60


def _tail(text: str, limit: int = OUTPUT_TAIL_CHARS) -> str:
    """截取文本尾部 ``limit`` 个字符（超限时加前缀标注）。"""
    body = str(text or "")
    if limit <= 0 or len(body) <= limit:
        return body
    return f"[已截断，仅保留尾部 {limit} 字符]\n{body[-limit:]}"


def summarize_command(command: str, limit: int = COMMAND_SUMMARY_CHARS) -> str:
    """单行命令摘要：去掉换行，超长用 ``…`` 截断。"""
    flat = " ".join(str(command or "").split())
    if len(flat) <= limit:
        return flat
    return f"{flat[: max(0, limit - 1)]}…"


@dataclass
class BackgroundTask:
    """一条后台任务的运行记录。"""

    id: str
    command: str
    status: str = STATUS_QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    output: str = ""
    exit_code: int | None = None
    error: str = ""
    timed_out: bool = False
    # 提交时的权限模式与审批结果：工作线程不继承 contextvar，必须显式携带，
    # 否则环境变量在 with patch 退出后变化会让后台任务按错误模式执行。
    permission_mode: str | None = None
    approved: bool = False
    # 提交时是否已处于「读过外部不可信内容」状态（R1）：线程内用 tainted_scope 恢复。
    tainted: bool = False

    @property
    def duration_s(self) -> float | None:
        """耗时（秒）：未开始返回 ``None``；运行中返回已跑时长。"""
        if self.started_at is None:
            return None
        end = self.ended_at if self.ended_at is not None else time.time()
        return max(0.0, end - self.started_at)

    @property
    def finished(self) -> bool:
        """任务是否已经结束（成功或失败）。"""
        return self.status in (STATUS_OK, STATUS_ERROR)

    @property
    def ok(self) -> bool:
        """任务是否成功结束。"""
        return self.status == STATUS_OK

    @property
    def status_label(self) -> str:
        """状态中文标签。"""
        return STATUS_LABELS.get(self.status, self.status)

    def summary(self) -> dict[str, Any]:
        """可 JSON 序列化的任务摘要（不含完整输出，列表展示用）。"""
        return {
            "id": self.id,
            "command": self.command,
            "status": self.status,
            "duration_s": self.duration_s,
            "exit_code": self.exit_code,
            "error": self.error,
        }


class BackgroundTaskManager:
    """后台任务管理器（daemon 线程池 + 完成监听）。

    参数：
        max_tasks 为并发上限，缺省读 ``config.get_bg_max_tasks()``（默认 3）。
        timeout_s 为单任务超时秒数，缺省读 ``config.get_bg_timeout()``（默认 600）。
    """

    def __init__(
        self,
        max_tasks: int | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self.max_tasks = max(
            1,
            int(
                max_tasks
                if max_tasks is not None
                else config.get_bg_max_tasks()
            ),
        )
        self.timeout_s = float(
            timeout_s if timeout_s is not None else config.get_bg_timeout()
        )
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, BackgroundTask] = {}
        self._order: list[str] = []
        self._counter = itertools.count(1)
        self._queue: queue.Queue[BackgroundTask | None] = queue.Queue()
        self._workers: list[threading.Thread] = []
        self._listeners: list[Callable[[BackgroundTask], None]] = []
        self._closed = False

    # -- 任务提交与查询 ---------------------------------------------------
    def submit(
        self,
        command: str,
        *,
        task_id: str | None = None,
        permission_mode: str | None = None,
        approved: bool = False,
        tainted: bool | None = None,
    ) -> BackgroundTask:
        """提交一条命令到后台，立即返回任务记录（状态 ``queued``）。

        参数：command 为命令串；task_id 为可选显式 id（测试用）；
        permission_mode 为提交时的权限模式（工作线程沿用，不读可能已变化的
        进程环境）；approved 表示该命令已在提交前获得真实用户审批。
        返回：新建的 :class:`BackgroundTask`。
        异常：命令为空、或管理器已关闭时抛 ``ValueError`` / ``RuntimeError``。
        """
        body = str(command or "").strip()
        if not body:
            raise ValueError("command 必须是非空字符串")
        with self._lock:
            if self._closed:
                raise RuntimeError("后台任务管理器已关闭")
            self._ensure_workers()
            if task_id is None:
                task_id = f"bg_{next(self._counter)}"
            if tainted is None:
                try:
                    from tools import registry as _registry

                    tainted = _registry.is_tainted()
                except Exception:  # noqa: BLE001 - 注册表不可用时按未污染处理
                    tainted = False
            task = BackgroundTask(
                id=task_id,
                command=body,
                permission_mode=permission_mode,
                approved=approved,
                tainted=bool(tainted),
            )
            self._tasks[task.id] = task
            self._order.append(task.id)
        self._queue.put(task)
        logger.info("已提交后台任务 %s：%s", task.id, body)
        return task

    def get(self, task_id: str) -> BackgroundTask | None:
        """按 id 取任务记录；不存在返回 ``None``。"""
        with self._lock:
            task = self._tasks.get(str(task_id or "").strip())
            return task

    def tasks(self) -> list[BackgroundTask]:
        """按提交顺序返回全部任务记录（副本列表）。"""
        with self._lock:
            return [self._tasks[key] for key in self._order if key in self._tasks]

    @property
    def active_count(self) -> int:
        """当前正在运行的任务数。"""
        with self._lock:
            return sum(1 for task in self._tasks.values() if task.status == STATUS_RUNNING)

    # -- 等待（测试 / 退出前收尾用）--------------------------------------
    def wait(self, task_id: str, timeout: float | None = None) -> BackgroundTask | None:
        """等待单个任务结束；超时返回当前记录（可能仍在跑）。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            task = self._tasks.get(str(task_id or "").strip())
            if task is None:
                return None
            while not task.finished:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return task
                self._cond.wait(remaining if remaining is not None else 0.2)
            return task

    def wait_all(self, timeout: float | None = None) -> bool:
        """等待全部任务结束；全部结束返回 True，超时返回 False。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while any(not task.finished for task in self._tasks.values()):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining if remaining is not None else 0.2)
        return True

    # -- 完成监听 ---------------------------------------------------------
    def add_listener(self, listener: Callable[[BackgroundTask], None]) -> None:
        """注册任务完成回调（在任务结束的工作线程上调用）。"""
        if not callable(listener):
            return
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[BackgroundTask], None]) -> None:
        """撤销任务完成回调（不存在时静默）。"""
        with self._lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    # -- 关闭 -------------------------------------------------------------
    def shutdown(self, timeout: float | None = 1.0) -> None:
        """停止工作线程（不打断正在跑的命令，只在队列里塞结束哨兵）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            workers = list(self._workers)
            self._workers.clear()
        for _ in workers:
            self._queue.put(None)
        for thread in workers:
            thread.join(timeout)
        with self._cond:
            self._cond.notify_all()

    # -- 内部实现 ---------------------------------------------------------
    def _ensure_workers(self) -> None:
        """按需启动 ``max_tasks`` 个 daemon 工作线程（调用方持锁）。"""
        if self._closed:
            raise RuntimeError("后台任务管理器已关闭")
        if self._workers:
            return
        for index in range(self.max_tasks):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"bg-task-{index + 1}",
                daemon=True,
            )
            self._workers.append(thread)
            thread.start()

    def _worker_loop(self) -> None:
        """工作线程主循环：取任务 → 标运行中 → 执行 → 收尾并通知。"""
        while True:
            task = self._queue.get()
            if task is None:
                self._queue.task_done()
                return
            try:
                with self._lock:
                    if task.status != STATUS_QUEUED:
                        continue
                    task.status = STATUS_RUNNING
                    task.started_at = time.time()
                self._execute(task)
            finally:
                self._queue.task_done()

    def _execute(self, task: BackgroundTask) -> None:
        """真正执行一条命令并落状态（异常一律转 ``error``，不向外抛）。"""
        result: dict[str, Any]
        try:
            # 复用受控 shell：argv 直启、权限分级、超时与截断规则完全一致。
            # 工作线程不继承提交方的 contextvar，因此显式恢复提交时的权限模式、
            # tainted 状态与审批结果；工具调用经 registry 分发（含 tainted 守卫），
            # 不再直接调模块函数。confirm 字段不参与授权。
            from tools import registry

            handler = registry.get_handler("run_shell")
            token = (
                config.set_permission_override(task.permission_mode)
                if task.permission_mode is not None
                else None
            )
            try:
                with registry.tainted_scope(bool(task.tainted)):
                    params = {"command": task.command, "timeout": self.timeout_s}
                    if handler is None:
                        result = {"ok": False, "data": {}, "message": "run_shell 未注册"}
                    elif task.approved:
                        with registry.approved_tool_call("run_shell"):
                            result = handler(params)
                    else:
                        result = handler(params)
            finally:
                if token is not None:
                    config.reset_permission_override(token)
        except Exception as exc:  # noqa: BLE001 - 后台任务绝不能把异常抛给线程
            logger.error("后台任务 %s 执行异常：%s", task.id, exc, exc_info=True)
            result = {"ok": False, "data": {}, "message": f"任务执行异常：{exc}"}

        data = result.get("data") if isinstance(result, dict) else None
        data = data if isinstance(data, dict) else {}
        stdout = str(data.get("stdout") or "")
        stderr = str(data.get("stderr") or "")
        combined = stdout
        if stderr:
            combined = f"{combined}\n[stderr]\n{stderr}" if combined else stderr
        timed_out = bool(data.get("timed_out"))
        ok = bool(result.get("ok")) and not timed_out
        exit_code = data.get("exit_code")

        with self._cond:
            task.output = _tail(combined)
            task.exit_code = exit_code if isinstance(exit_code, int) else None
            task.timed_out = timed_out
            if ok:
                task.status = STATUS_OK
                task.error = ""
            else:
                task.status = STATUS_ERROR
                message = str(result.get("message") or "")
                if timed_out:
                    task.error = message or f"任务超时（>{self.timeout_s:.0f} 秒）"
                else:
                    task.error = message or "任务失败"
            task.ended_at = time.time()
            self._cond.notify_all()

        logger.info("后台任务 %s 结束：%s", task.id, task.status)
        self._notify(task)

    def _notify(self, task: BackgroundTask) -> None:
        """调用所有完成回调（逐个兜底异常）。"""
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(task)
            except Exception as exc:  # noqa: BLE001 - 回调异常不影响任务记录
                logger.warning("后台任务完成回调异常：%s", exc)


# ---------------------------------------------------------------------------
# 进程内单例 + 工具入口
# ---------------------------------------------------------------------------
_MANAGER: BackgroundTaskManager | None = None
_MANAGER_LOCK = threading.RLock()


def get_manager() -> BackgroundTaskManager:
    """返回进程内共享的后台任务管理器（首次调用时按配置创建）。"""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = BackgroundTaskManager()
        return _MANAGER


def reset_manager(timeout: float | None = 1.0) -> None:
    """关闭并丢弃单例（测试与 ``/clear`` 之外的收尾用）。"""
    global _MANAGER
    with _MANAGER_LOCK:
        manager, _MANAGER = _MANAGER, None
    if manager is not None:
        manager.shutdown(timeout)


def run_in_background(params: dict) -> dict:
    """工具 ``run_in_background`` 的实现：提交一条后台命令。

    权限口径（与注册表闸门叠加）：

    - ``readonly``：一律拒绝；
    - ``ask``：必须已获真实用户/UI 审批（内核在审批回调返回 allow 后建立
      作用域），否则返回可读拒绝；模型参数里的 ``confirm`` 不是授权来源；
    - ``auto``：直接放行。

    参数：params = {"command": str}。
    返回：``{"ok": True, "data": {"task_id", "status", "command", "max_tasks"},
          "message": ...}``；被拒绝或命令非法时 ``ok: False``。
    """
    from tools import fail, ok
    from tools.registry import is_tool_call_approved, is_tainted

    if not isinstance(params, dict):
        return fail("params 必须是 dict 类型")
    command = params.get("command")
    if not isinstance(command, str) or not command.strip():
        return fail("command 必须是非空字符串")

    # R1：run_in_background 标 execute；tainted 下无论权限模式都要确认，
    # 已获真实审批（approved_tool_call 作用域）时放行。
    if is_tainted() and not is_tool_call_approved("run_in_background"):
        return fail(
            "读过外部内容后，run_in_background 需要用户确认后才能执行（reason=tainted）："
            "请先向用户说明动作、目标与影响，等待用户在终端/界面确认；"
            "不要自行补 confirm 或反复重试。",
            {
                "needs_confirmation": True,
                "reason": "tainted",
                "tool": "run_in_background",
                "action": "run_in_background",
                "command": command.strip(),
                "side_effect_state": "none",
            },
        )

    mode = config.get_permission_mode()
    if mode == config.PERMISSION_MODE_READONLY:
        return fail(
            "当前为只读模式（PERMISSION_MODE=readonly），拒绝提交后台任务；"
            "如需执行请把权限模式切换为 auto"
        )
    if mode == config.PERMISSION_MODE_ASK and not is_tool_call_approved(
        "run_in_background"
    ):
        return fail(
            "后台任务会执行命令，当前权限模式为 ask，必须先由用户在终端/界面审批；"
            "模型不要自行补 confirm，或把权限模式切换为 auto。"
        )

    manager = get_manager()
    try:
        task = manager.submit(
            command,
            permission_mode=mode,
            approved=is_tool_call_approved("run_in_background"),
            tainted=is_tainted(),
        )
    except (RuntimeError, ValueError) as exc:
        return fail(f"提交后台任务失败：{exc}")

    task_id = task.id
    return ok(
        {
            "task_id": task_id,
            "status": task.status,
            "command": task.command,
            "max_tasks": manager.max_tasks,
        },
        f"已提交后台任务 {task_id}（用 /tasks 查看进度，/tasks show {task_id} 看输出尾部）",
    )


def completion_message(task: BackgroundTask) -> str:
    """任务完成时插入会话的系统消息文本（CLI 与测试共用口径）。"""
    status_text = "ok" if task.ok else "失败"
    text = f"后台任务 {task.id} 已完成（{status_text}）"
    if not task.ok and task.error:
        text += f"：{task.error}"
    return text


__all__ = [
    "BackgroundTask",
    "BackgroundTaskManager",
    "COMMAND_SUMMARY_CHARS",
    "OUTPUT_TAIL_CHARS",
    "STATUS_ERROR",
    "STATUS_LABELS",
    "STATUS_OK",
    "STATUS_QUEUED",
    "STATUS_RUNNING",
    "completion_message",
    "get_manager",
    "reset_manager",
    "run_in_background",
    "summarize_command",
]
