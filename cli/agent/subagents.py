"""轻量子代理（MASTER-PLAN 阶段 III P1 #13；M14 增强）。

设计要点（规格「先进程内函数调用，不先上多进程」）：

- 以**进程内函数调用**运行一次独立对话：复用 :func:`agent.graph.run_agent`，
  通过参数把工具子集限制为只读 + 汇总类工具（含只读联网工具 web_search /
  fetch_url），且不写持久化历史；
- 子代理看不到主对话（``history=[]``），只能凭 ``task`` 文本干活，
  最终回复作为 ``spawn_subagent`` 的工具结果回到主会话；
- 最长 ``SUBAGENT_TIMEOUT`` 秒（默认 60，可配上限 300，从 ``agent.config`` 读），
  超时即放弃并返回可读错误；
- M14：支持一次派多个任务并行执行（``params["tasks"]``），线程池并发上限 3；
- M14：子代理返回内容按不可信外部数据处理，统一用
  :func:`tools.untrusted.wrap_untrusted` 包裹正文（``<untrusted source="subagent">``）；
- 最大深度 1：子代理内不能再派生新的子代理（工具子集里没有 ``spawn_subagent``，
  另有线程局部深度计数兜底）；
- 任何异常都转成 ``{"ok": False, "data": {...}, "message": str}``，不向主循环抛栈。

本模块不持有 UI 引用，也不直接读写任何 JSON 文件；工具子集与超时全部
由 ``agent.config`` 与工具注册表现状推导。
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from typing import Any

from . import config

logger = logging.getLogger(__name__)

__all__ = [
    "SUBAGENT_MAX_CONCURRENCY",
    "SUBAGENT_TOOLS",
    "current_depth",
    "spawn_subagent",
    "subagent_allowed_tools",
]

# 子代理可用的工具子集：只读 + 汇总 + 只读联网。
# 故意不含 write_file/edit_file/run_shell/add_todo/complete_todo（mutating），
# 也不含 spawn_subagent 自身（防递归）与 hidden 示例工具。
SUBAGENT_TOOLS: tuple[str, ...] = (
    "read_text_file",
    "list_dir",
    "list_todos",
    "web_search",
    "fetch_url",
    "summarize_items",
    "load_skill",
)

# 子代理对话的会话模式：普通模式（只靠工具子集而非计划模式来限制写操作）。
WORKER_SESSION_MODE = "normal"

# 任务文本上限（与注册表 schema 的 maxLength 同口径，直接调用时兜底截断）。
MAX_TASK_CHARS = 4000

# M14：一次并行派发的任务数上限与并发上限。
MAX_PARALLEL_TASKS = 10
SUBAGENT_MAX_CONCURRENCY = 3

# untrusted 包裹的来源标识。
UNTRUSTED_SOURCE = "subagent"

# 递归深度用线程局部变量记录：子代理在自己的工作线程里跑，
# 主线程与其它线程的深度互不影响。工具结果里不暴露该变量。
_DEPTH = threading.local()


def current_depth() -> int:
    """当前线程的子代理嵌套深度（主线程为 0）。

    参数：无。
    返回：非负整数；线程局部变量异常时按 0 处理。
    """
    try:
        return max(0, int(getattr(_DEPTH, "depth", 0)))
    except (TypeError, ValueError):
        return 0


def _set_depth(value: int) -> int:
    """设置当前线程的嵌套深度，返回原深度（便于 finally 复原）。"""
    previous = current_depth()
    _DEPTH.depth = max(0, int(value))
    return previous


def subagent_allowed_tools() -> list[str]:
    """子代理实际可用的工具名列表。

    以 :data:`SUBAGENT_TOOLS` 为准，再按注册表现状过滤：注册表缺失、
    工具被撤销或被标记为 ``mutating`` 的一律排除。

    参数：无。
    返回：工具名列表；注册表不可用时为空列表。
    """
    try:
        from tools.registry import readonly_tool_names

        readonly = set(readonly_tool_names(exclude={"spawn_subagent"}))
    except Exception as exc:  # noqa: BLE001 - 注册表缺失时降级为空集合
        logger.warning("子代理读取工具注册表失败：%s", exc)
        return []
    return [name for name in SUBAGENT_TOOLS if name in readonly]


def _ok(data: dict[str, Any], message: str) -> dict[str, Any]:
    """构造子代理成功结果（与工具层同结构）。"""
    return {"ok": True, "data": data, "message": message}


def _fail(message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造子代理失败结果（与工具层同结构）。"""
    return {"ok": False, "data": dict(data or {}), "message": message}


def _wrap_untrusted_result(result: dict[str, Any]) -> dict[str, Any]:
    """M14：把子代理结果按不可信外部内容包裹（失败时原样返回）。"""
    try:
        from tools.untrusted import wrap_untrusted
    except Exception as exc:  # noqa: BLE001 - 极简部署缺工具层时不阻塞子代理
        logger.warning("加载 untrusted 包裹器失败：%s", exc)
        return result
    return wrap_untrusted(result, UNTRUSTED_SOURCE)


def _clean_task_text(value: Any) -> tuple[str, str | None]:
    """校验并清理单条任务文本。"""
    if not isinstance(value, str) or not value.strip():
        return "", "task 必须是非空字符串（写清背景、要查什么、输出格式）"
    task = value.strip()
    if len(task) > MAX_TASK_CHARS:
        logger.info("子代理任务文本过长（%d 字符），已截断到 %d", len(task), MAX_TASK_CHARS)
        task = task[:MAX_TASK_CHARS]
    return task, None


def _clean_task(params: Any) -> tuple[str, str | None]:
    """校验并清理 task 参数。

    参数：params 为工具收到的原始入参。
    返回：(任务文本, None) 或 ("", 错误说明)。
    """
    if not isinstance(params, dict):
        return "", "params 必须是 dict 类型"
    return _clean_task_text(params.get("task"))


def _clean_tasks(params: Any) -> tuple[list[str], str | None]:
    """校验入参并返回任务列表：支持单任务 ``task`` 与并行 ``tasks``。

    参数：params 为工具收到的原始入参。
    返回：(任务文本列表, None) 或 ([], 错误说明)。
    """
    if not isinstance(params, dict):
        return [], "params 必须是 dict 类型"
    if "tasks" in params and params.get("tasks") is not None:
        raw_tasks = params.get("tasks")
        if not isinstance(raw_tasks, list):
            return [], "tasks 必须是字符串数组"
        if not raw_tasks:
            return [], "tasks 不能为空数组（写清每个子任务要做什么）"
        if len(raw_tasks) > MAX_PARALLEL_TASKS:
            logger.info(
                "子代理并行任务数 %d 超过上限 %d，仅执行前 %d 个",
                len(raw_tasks),
                MAX_PARALLEL_TASKS,
                MAX_PARALLEL_TASKS,
            )
            raw_tasks = raw_tasks[:MAX_PARALLEL_TASKS]
        tasks: list[str] = []
        for item in raw_tasks:
            if not isinstance(item, str) or not item.strip():
                return [], "tasks 中每一项必须是非空字符串"
            task, _ = _clean_task_text(item)
            tasks.append(task)
        return tasks, None
    task, error = _clean_task(params)
    if error:
        return [], error
    return [task], None


def _timeout_failure(task: str, timeout: float, duration_ms: int) -> dict[str, Any]:
    """构造超时可读失败结果。"""
    return _fail(
        f"子代理执行超时（{timeout:.0f} 秒）：本次子任务已放弃，"
        "主对话可以继续，也可以把任务拆得更小后重试。",
        {"task": task, "timeout_s": timeout, "duration_ms": duration_ms},
    )


def _run_agent_in_thread(
    task: str,
    depth: int,
    allowed: list[str],
    box: dict[str, Any],
    *,
    tainted: bool = False,
    permission_mode: str | None = None,
) -> None:
    """在当前线程以深度 +1 跑一次独立子对话，结果/异常写入 box。

    R1：子线程不继承父线程的 contextvar，显式恢复父会话的 tainted 与权限模式。
    """
    previous = _set_depth(depth + 1)
    try:
        from .context import TurnContext
        from .graph import run_agent  # 延迟导入：避免 tools.registry 导入环

        context = TurnContext(
            session_id="subagent",
            permission_mode=permission_mode,
        )
        box["reply"] = run_agent(
            task,
            mode=WORKER_SESSION_MODE,
            allowed_tools=allowed,
            persist_history=False,
            context=context,
            tainted=bool(tainted),
        )
    except BaseException as exc:  # noqa: BLE001 - 子线程异常必须转可读结果
        box["error"] = exc
    finally:
        _set_depth(previous)


def _result_from_box(
    task: str,
    depth: int,
    allowed: list[str],
    box: dict[str, Any],
    duration_ms: int,
) -> dict[str, Any]:
    """把单次执行结果规整为统一的成功/失败结构（未包裹 untrusted）。"""
    failure = box.get("error")
    if failure is not None:
        logger.error("子代理执行失败：%s", failure, exc_info=False)
        return _fail(
            f"子代理执行失败：{failure}",
            {"task": task, "duration_ms": duration_ms},
        )

    reply = str(box.get("reply") or "").strip()
    if not reply:
        return _fail(
            "子代理没有返回任何内容（模型未给出回复）。",
            {"task": task, "duration_ms": duration_ms},
        )

    summary = reply if len(reply) <= 120 else reply[:120] + "…"
    logger.info(
        "子代理完成：depth=%d duration=%.3fs reply_len=%d",
        depth,
        duration_ms / 1000,
        len(reply),
    )
    return _ok(
        {
            "task": task,
            "reply": reply,
            "depth": depth,
            "duration_ms": duration_ms,
            "allowed_tools": allowed,
        },
        f"子代理已完成（{duration_ms / 1000:.1f}s）：{summary}",
    )


def _run_single(
    task: str,
    depth: int,
    allowed: list[str],
    timeout: float,
    *,
    tainted: bool = False,
    permission_mode: str | None = None,
) -> dict[str, Any]:
    """跑单个子任务（保持原有线程 + join 超时行为）。"""
    started = time.perf_counter()
    box: dict[str, Any] = {}
    thread = threading.Thread(
        target=_run_agent_in_thread,
        args=(task, depth, allowed, box),
        kwargs={"tainted": tainted, "permission_mode": permission_mode},
        name="agent-subagent",
        daemon=True,
    )
    thread.start()
    thread.join(timeout)
    duration_ms = int((time.perf_counter() - started) * 1000)

    if thread.is_alive():
        logger.warning("子代理执行超时（%.0f 秒），已放弃等待", timeout)
        return _timeout_failure(task, timeout, duration_ms)
    return _result_from_box(task, depth + 1, allowed, box, duration_ms)


def _run_parallel(
    tasks: list[str],
    depth: int,
    allowed: list[str],
    timeout: float,
    *,
    tainted: bool = False,
    permission_mode: str | None = None,
) -> dict[str, Any]:
    """M14：并发执行多个子任务（并发上限 3），每个任务独立超时。"""
    total = len(tasks)
    started = time.perf_counter()
    work: queue.Queue[tuple[int, str]] = queue.Queue()
    for index, task in enumerate(tasks):
        work.put((index, task))

    lock = threading.Lock()
    boxes: list[dict[str, Any] | None] = [None] * total
    starts: dict[int, float] = {}
    timed_out: set[int] = set()

    def _worker() -> None:
        while True:
            try:
                index, task = work.get_nowait()
            except queue.Empty:
                return
            with lock:
                if index in timed_out:
                    continue
                starts[index] = time.perf_counter()
            item_started = time.perf_counter()
            box: dict[str, Any] = {}
            _run_agent_in_thread(
                task,
                depth,
                allowed,
                box,
                tainted=tainted,
                permission_mode=permission_mode,
            )
            duration_ms = int((time.perf_counter() - item_started) * 1000)
            item = _result_from_box(task, depth + 1, allowed, box, duration_ms)
            with lock:
                if index not in timed_out:
                    boxes[index] = item

    worker_count = max(1, min(SUBAGENT_MAX_CONCURRENCY, total))
    workers = [
        threading.Thread(target=_worker, name=f"agent-subagent-{i}", daemon=True)
        for i in range(worker_count)
    ]
    for worker in workers:
        worker.start()

    # 每个任务从开始执行起最多等待 timeout；排队批次总兜底避免异常挂死。
    batches = math.ceil(total / SUBAGENT_MAX_CONCURRENCY)
    hard_deadline = started + timeout * batches + 1.0
    while True:
        with lock:
            now = time.perf_counter()
            for index in range(total):
                if boxes[index] is not None or index in timed_out:
                    continue
                task_started = starts.get(index)
                if task_started is not None and now - task_started >= timeout:
                    timed_out.add(index)
                    boxes[index] = _timeout_failure(
                        tasks[index],
                        timeout,
                        int((now - task_started) * 1000),
                    )
        if all(box is not None for box in boxes):
            break
        if time.perf_counter() >= hard_deadline:
            with lock:
                for index in range(total):
                    if boxes[index] is None:
                        timed_out.add(index)
                        boxes[index] = _timeout_failure(tasks[index], timeout, int(timeout * 1000))
            break
        time.sleep(0.01)

    duration_ms = int((time.perf_counter() - started) * 1000)
    results: list[dict[str, Any]] = []
    succeeded = 0
    for index, task in enumerate(tasks):
        boxed = boxes[index]
        if boxed is None:  # 理论上不会出现，兜底成可读失败
            boxed = _fail("子代理未返回结果。", {"task": task})
        inner = boxed.get("data") if isinstance(boxed.get("data"), dict) else {}
        ok = bool(boxed.get("ok"))
        if ok:
            succeeded += 1
        results.append(
            {
                "ok": ok,
                "task": task,
                "reply": str(inner.get("reply") or ""),
                "message": str(boxed.get("message") or ""),
                "duration_ms": inner.get("duration_ms", 0),
                "depth": depth + 1,
            }
        )

    all_ok = succeeded == total
    logger.info(
        "并行子代理完成：%d/%d 成功，总耗时 %.3fs",
        succeeded,
        total,
        duration_ms / 1000,
    )
    return {
        "ok": all_ok,
        "data": {
            "results": results,
            "count": total,
            "succeeded": succeeded,
            "duration_ms": duration_ms,
            "allowed_tools": allowed,
        },
        "message": (
            f"并行子代理完成（{succeeded}/{total} 成功，{duration_ms / 1000:.1f}s）"
        ),
    }


def spawn_subagent(params: dict) -> dict:
    """``spawn_subagent`` 工具实现：跑只读子对话并返回其最终回复。

    参数：params = {"task": str} 或 {"tasks": [str, ...]}。
    返回：``{"ok": bool, "data": {...}, "message": str}``；
          成功时 ``data.reply`` 为子代理最终回复，失败/超时时 message 说明原因；
          并行时 ``data.results`` 按任务顺序给出每项结果。
          所有结果都经 :func:`wrap_untrusted` 标注不可信并包裹正文。
    异常：不向调用方抛出——子线程内的异常都转成 ``ok: False``。
    """
    tasks, error = _clean_tasks(params)
    if error:
        return _wrap_untrusted_result(_fail(error))

    depth = current_depth()
    max_depth = config.get_subagent_max_depth()
    if depth >= max_depth:
        logger.warning("子代理派生被拒：深度 %d 已达上限 %d", depth, max_depth)
        return _wrap_untrusted_result(
            _fail(
                f"子代理嵌套深度已达上限（最多 {max_depth} 层）：子代理内不能再派生子代理。"
                "请基于已有的信息直接给出结论。",
                {"depth": depth, "max_depth": max_depth},
            )
        )

    allowed = subagent_allowed_tools()
    if not allowed:
        return _wrap_untrusted_result(
            _fail("子代理工具集为空（工具注册表不可用），已放弃派生。")
        )

    # R1：子代理继承父会话的 tainted 与权限模式。
    try:
        from tools import registry as _registry

        parent_tainted = bool(_registry.is_tainted())
    except Exception:  # noqa: BLE001 - 注册表不可用时按未污染处理
        parent_tainted = False
    parent_permission_mode = config.get_permission_mode()

    timeout = config.get_subagent_timeout()
    if len(tasks) == 1:
        result = _run_single(
            tasks[0],
            depth,
            allowed,
            timeout,
            tainted=parent_tainted,
            permission_mode=parent_permission_mode,
        )
    else:
        result = _run_parallel(
            tasks,
            depth,
            allowed,
            timeout,
            tainted=parent_tainted,
            permission_mode=parent_permission_mode,
        )
    return _wrap_untrusted_result(result)
