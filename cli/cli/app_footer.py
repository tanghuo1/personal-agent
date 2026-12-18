"""CLI Footer：状态行/环境签名与后台任务通知（从 app 拆出）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent.logging_setup import get_logger

from . import render as render_module
from ._module_ref import delegated
from .app_console import _call_render
from .app_meta import _session_breadcrumb, _workspace_root
from .app_state import _env_line, _model_line
from .render import Style

logger = get_logger("cli")
_current_model = delegated("cli.app", "_current_model")
_context_limit = delegated("cli.app", "_context_limit")
_git_branch = delegated("cli.app", "_git_branch")


# ---------------------------------------------------------------------------
# W4 阶段 V：后台任务（完成消息 + 桌面通知）
# ---------------------------------------------------------------------------
def _tasks_manager() -> Any:
    """后台任务管理器；任务模块不可用时返回 ``None``（功能降级）。"""
    try:
        from agent import tasks as tasks_module

        return tasks_module.get_manager()
    except Exception as exc:  # noqa: BLE001 - 模块不可用时不影响主流程
        logger.debug("后台任务管理器不可用：%s", exc)
        return None


def _task_completion_text(task: Any) -> str:
    """后台任务完成时插进会话的 system 消息文本。"""
    try:
        from agent import tasks as tasks_module

        return tasks_module.completion_message(task)
    except Exception:  # noqa: BLE001 - 模块/字段异常时退化为最小文本
        task_id = str(getattr(task, "id", "?"))
        return f"后台任务 {task_id} 已完成"


def _notify_task_done(task: Any) -> None:
    """后台任务完成时弹桌面通知（``NOTIFY_DESKTOP=0`` 时 notify 内部自动跳过）。"""
    try:
        from . import notify as notify_module

        task_id = str(getattr(task, "id", "?"))
        label = str(getattr(task, "status_label", "") or getattr(task, "status", ""))
        command = " ".join(str(getattr(task, "command", "")).split())[:60]
        notify_module.notify(
            "私人助理 · 后台任务完成",
            f"{task_id} {label}：{command}",
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响任务/会话
        logger.debug("后台任务桌面通知失败：%s", exc)


_PLAIN_TASK_LISTENER: Any = None
"""L1 模式当前挂着的后台任务完成回调（重复进入 REPL 时先摘掉旧的）。"""


def _install_plain_task_listener(notify_desktop: bool) -> Any:
    """L1（逐行打印）模式的后台任务监听：完成后打印一行并（可选）通知。

    重复调用会先摘掉上一次装的监听，避免同一进程内多次进入 REPL 时叠加重启。
    """
    global _PLAIN_TASK_LISTENER
    manager = _tasks_manager()
    if manager is None:
        return None
    if _PLAIN_TASK_LISTENER is not None:
        manager.remove_listener(_PLAIN_TASK_LISTENER)
        _PLAIN_TASK_LISTENER = None

    def listener(task: Any) -> None:
        print(_task_completion_text(task))
        if notify_desktop:
            _notify_task_done(task)

    manager.add_listener(listener)
    _PLAIN_TASK_LISTENER = listener
    return listener


def _footer_kwargs(
    *,
    style: Style,
    pending: int,
    state: str | None,
    elapsed_s: float | None,
    used_tokens: int | None,
    input_tokens: int | None,
    output_tokens: int | None,
    branch: str,
    with_context: bool,
    width: int | None = None,
    env: dict[str, Any] | None = None,
    cwd: Path | str | None = None,
    mode: str | None = None,
    cost_usd: float | None = None,
) -> dict[str, Any]:
    """footer 入参（状态行必填，环境行可选）。

    ``with_context=False`` 时不传 cwd / 模型行 / 环境行，只保留状态行，
    用于“环境未变化时不再重复整块 footer”（规格 7.1）。

    ``env`` 为 L2.5 的真实环境数据快照（版本/provider/skills/prompts/MCP 在线数/
    网关/权限/打包态）；缺字段就不传，渲染层会自行省略（不填假数据）。
    """
    limit = _context_limit()
    todo_count = max(0, int(pending))
    extras = dict(env or {})
    show_cwd = _workspace_root() if cwd is None else cwd
    return {
        "model": _current_model(),
        "cwd": show_cwd if with_context else "",
        "pending_todos": todo_count,
        "pending": todo_count,
        "todo_count": todo_count,
        "todos": todo_count,
        "style": style,
        "branch": branch,
        "git_branch": branch,
        "state": state,
        "status": state,
        "elapsed_s": elapsed_s,
        "duration_s": elapsed_s,
        "used_tokens": used_tokens,
        "context_used": used_tokens,
        "context_used_tokens": used_tokens,
        "used": used_tokens,
        "limit_tokens": limit,
        "context_limit": limit,
        "context_window": limit,
        "max_context_tokens": limit,
        "limit": limit,
        "input_tokens": input_tokens,
        "input": input_tokens,
        "output_tokens": output_tokens,
        "output": output_tokens,
        # W5：会话累计费用（按网关价目估算）；None 时渲染层整段省略。
        "cost_usd": cost_usd,
        "model_line": _model_line() if with_context else "",
        "env_line": _env_line(mode) if with_context else "",
        "width": width,
        # L2.5：真实环境字段（无数据源的一律 None，渲染层省略）。
        "version": extras.get("version"),
        "provider": extras.get("provider"),
        "skills": extras.get("skills"),
        "prompts": extras.get("prompts"),
        "mcp_online": extras.get("mcp_online"),
        "gateway_online": extras.get("gateway_online"),
        "permission": extras.get("permission"),
        "packaged": extras.get("packaged"),
        # W4 阶段 V：多会话——非默认会话时面包屑带会话名（默认会话不带）。
        "breadcrumb": _session_breadcrumb(),
    }


def _footer_bar(
    style: Style,
    *,
    pending: int,
    state: str | None = None,
    elapsed_s: float | None = None,
    used_tokens: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    branch: str | None = None,
    with_context: bool = True,
    width: int | None = None,
    env: dict[str, Any] | None = None,
    cwd: Path | str | None = None,
    mode: str | None = None,
    cost_usd: float | None = None,
) -> str:
    """底部状态栏（规格 7.1 / 7.3）。

    ``with_context=True``  → 整块 footer（状态行 + cwd 行 + 模型行 + 环境行）；
    ``with_context=False`` → 只保留状态行（环境未变化时不重复整块）。
    ``width`` 为显式宽度（四段共享同一宽度，禁止渲染层再自算）。
    ``env`` 为 L2.5 的环境数据快照（版本/计数/MCP/网关/权限/打包态）。
    ``mode`` 为会话模式（``plan`` 时环境行显示「计划模式」）。
    ``cost_usd`` 为会话累计费用（按网关价目估算）；None 时不显示费用。
    """
    kwargs = _footer_kwargs(
        style=style,
        pending=pending,
        state=state,
        elapsed_s=elapsed_s,
        used_tokens=used_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        branch=branch if branch is not None else _git_branch(),
        with_context=with_context,
        width=width,
        env=env,
        cwd=cwd,
        mode=mode,
        cost_usd=cost_usd,
    )
    return _call_render(render_module.render_footer_bar, **kwargs)


def _footer_signature(**kwargs: Any) -> tuple[Any, ...]:
    """footer 环境签名（字段组合的元组，变化时才重印整块 footer）。

    只包含“环境类”字段（cwd / 模型行 / 环境行 / 分支 / 上限）：

    - 环境类字段变化 → 整块 footer（状态行 + cwd / 模型 / 环境行）必须重印；
    - **不包含** state / 耗时 / token：它们每轮都在变，纳入签名会让整块 footer
      每轮重复打印（规格 7.1）。轮次状态变化只刷新首行状态行。
    """
    return (
        str(kwargs.get("cwd") or ""),
        str(kwargs.get("model_line") or ""),
        str(kwargs.get("env_line") or ""),
        str(kwargs.get("branch") or ""),
        kwargs.get("limit_tokens"),
        str(kwargs.get("breadcrumb") or ""),
    )


def _footer_env_signature(
    branch: str,
    width: int | None = None,
    mode: str | None = None,
) -> tuple[Any, ...]:
    """当前 footer 的环境签名（与 :func:`_footer_signature` 同口径）。

    L2.5 把 ``width`` 一并纳入：同一环境在不同宽度下换行/截断不同，
    缓存的环境行不能跨宽度复用。``mode`` 同理：计划模式切换时环境行要变。
    """
    return _footer_signature(
        cwd=str(_workspace_root()),
        model_line=_model_line(),
        env_line=_env_line(mode),
        branch=branch,
        limit_tokens=_context_limit(),
        breadcrumb=_session_breadcrumb(),
    ) + (width,)

