"""轻量子代理（MASTER-PLAN 阶段 III P1 #13）。

设计要点（规格「先进程内函数调用，不先上多进程」）：

- 以**进程内函数调用**运行一次独立对话：复用 :func:`agent.graph.run_agent`，
  通过参数把工具子集限制为只读 + 汇总类工具，且不写持久化历史；
- 子代理看不到主对话（``history=[]``），只能凭 ``task`` 文本干活，
  最终回复作为 ``spawn_subagent`` 的工具结果回到主会话；
- 最长 60 秒（``SUBAGENT_TIMEOUT`` 可调，上限仍是 60 秒），超时即放弃并返回可读错误；
- 最大深度 1：子代理内不能再派生新的子代理（工具子集里没有 ``spawn_subagent``，
  另有线程局部深度计数兜底）；
- 任何异常都转成 ``{"ok": False, "data": {...}, "message": str}``，不向主循环抛栈。

本模块不持有 UI 引用，也不直接读写任何 JSON 文件；工具子集与超时全部
由 ``agent.config`` 与工具注册表现状推导。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from . import config

logger = logging.getLogger(__name__)

__all__ = [
    "SUBAGENT_TOOLS",
    "current_depth",
    "spawn_subagent",
    "subagent_allowed_tools",
]

# 子代理可用的工具子集：只读 + 汇总。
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


def _clean_task(params: Any) -> tuple[str, str | None]:
    """校验并清理 task 参数。

    参数：params 为工具收到的原始入参。
    返回：(任务文本, None) 或 ("", 错误说明)。
    """
    if not isinstance(params, dict):
        return "", "params 必须是 dict 类型"
    task = params.get("task")
    if not isinstance(task, str) or not task.strip():
        return "", "task 必须是非空字符串（写清背景、要查什么、输出格式）"
    task = task.strip()
    if len(task) > MAX_TASK_CHARS:
        logger.info("子代理任务文本过长（%d 字符），已截断到 %d", len(task), MAX_TASK_CHARS)
        task = task[:MAX_TASK_CHARS]
    return task, None


def spawn_subagent(params: dict) -> dict:
    """``spawn_subagent`` 工具实现：跑一次只读子对话并返回其最终回复。

    参数：params = {"task": str}。
    返回：``{"ok": bool, "data": {...}, "message": str}``；
          成功时 ``data.reply`` 为子代理最终回复，失败/超时时 message 说明原因。
    异常：不向调用方抛出——子线程内的异常都转成 ``ok: False``。
    """
    task, error = _clean_task(params)
    if error:
        return _fail(error)

    depth = current_depth()
    max_depth = config.get_subagent_max_depth()
    if depth >= max_depth:
        logger.warning("子代理派生被拒：深度 %d 已达上限 %d", depth, max_depth)
        return _fail(
            f"子代理嵌套深度已达上限（最多 {max_depth} 层）：子代理内不能再派生子代理。"
            "请基于已有的信息直接给出结论。",
            {"depth": depth, "max_depth": max_depth},
        )

    allowed = subagent_allowed_tools()
    if not allowed:
        return _fail("子代理工具集为空（工具注册表不可用），已放弃派生。")

    timeout = config.get_subagent_timeout()
    started = time.perf_counter()
    box: dict[str, Any] = {}

    def _worker() -> None:
        """子线程：在深度 +1 的上下文里跑一次独立对话。"""
        previous = _set_depth(depth + 1)
        try:
            from .graph import run_agent  # 延迟导入：避免 tools.registry 导入环

            box["reply"] = run_agent(
                task,
                mode=WORKER_SESSION_MODE,
                allowed_tools=allowed,
                persist_history=False,
            )
        except BaseException as exc:  # noqa: BLE001 - 子线程异常必须转可读结果
            box["error"] = exc
        finally:
            _set_depth(previous)

    thread = threading.Thread(target=_worker, name="agent-subagent", daemon=True)
    thread.start()
    thread.join(timeout)
    duration_ms = int((time.perf_counter() - started) * 1000)

    if thread.is_alive():
        logger.warning("子代理执行超时（%.0f 秒），已放弃等待", timeout)
        return _fail(
            f"子代理执行超时（{timeout:.0f} 秒）：本次子任务已放弃，"
            "主对话可以继续，也可以把任务拆得更小后重试。",
            {"task": task, "timeout_s": timeout, "duration_ms": duration_ms},
        )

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
        depth + 1,
        duration_ms / 1000,
        len(reply),
    )
    return _ok(
        {
            "task": task,
            "reply": reply,
            "depth": depth + 1,
            "duration_ms": duration_ms,
            "allowed_tools": allowed,
        },
        f"子代理已完成（{duration_ms / 1000:.1f}s）：{summary}",
    )
