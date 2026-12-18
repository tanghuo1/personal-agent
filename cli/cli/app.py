"""CLI 应用层：交互循环、一次性命令模式、异常兜底（规格 3.1 / 3.2 / 3.4 / 3.6）。

职责边界：
- 本模块管循环、一次性模式与异常捕获，并调用内核 ``run_agent``；
- 斜杠命令交给 :mod:`cli.commands`；
- 格式化与颜色交给 :mod:`cli.render`；
- 本模块不直接读写任何记忆 JSON 文件，也不自己调用模型。
"""

from __future__ import annotations

import inspect
import math
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent import config
from agent.logging_setup import get_logger, setup_logging

from . import commands as command_module
from . import render as render_module
from . import sessions as sessions_module
from .render import (
    ASSISTANT_NAME,
    SPLASH_TAGLINE,
    Section,
    Style,
    debug_enabled,
    error_line,
    read_version,
    render_assistant_message,
    render_banner,
    render_footer_bar,
    render_hero,
    render_sections,
    render_user_message,
    render_warning_tree,
    reply_line,
    tool_call_line,
    tool_debug_json,
    tool_result_line,
)

from ._module_ref import delegated as _app_delegated  # noqa: F401
from .app_approval import (
    APPROVAL_ALLOW_WORDS,
    APPROVAL_TIMEOUT_ENV,
    _approval_target,
    _approval_timeout,
    _print_approval_fallback,
    _print_approval_preview,
    _terminal_approval_handler,
    _terminal_approval_preview,
)
from .app_console import (
    CONFIG_HELP,
    EDITOR_PLACEHOLDER,
    EXIT_COMMANDS,
    INPUT_MODE_ENV,
    USAGE,
    _INPUT_FALSE_VALUES,
    _INPUT_TRUE_VALUES,
    _LineReader,
    _SIGNATURE_HINTS,
    _accepted_kwargs,
    _call_render,
    _interactive_input_enabled,
)
from .app_footer import (
    _PLAIN_TASK_LISTENER,
    _footer_bar,
    _footer_env_signature,
    _footer_kwargs,
    _footer_signature,
    _install_plain_task_listener,
    _notify_task_done,
    _task_completion_text,
    _tasks_manager,
)
from .app_meta import (
    _CONFLICT_PATTERN,
    _builtin_command_names,
    _git_branch,
    _mcp_extensions_impl as _mcp_extensions,
    _meta_sections,
    _scan_prompts_impl as _scan_prompts,
    _scan_skills_impl as _scan_skills,
    _session_breadcrumb,
    _session_chat,
    _session_label,
    _skill_warnings,
    _warning_entry,
    _workspace_root,
)
from .app_runtime import (
    _gateway_notice,
    _is_configured_impl as _is_configured,
    _is_failure_reply,
    _last_metrics,
    _online_state_impl as _online_state,
    _probe_gateway,
    _reset_metrics,
    _run_once,
    _run_round_impl as _run_round,
    _startup_notice,
    _tool_observer,
)
from .app_screen import _ScreenRepl
from .app_screen_base import _FOOTER_ENV_TTL, _current_event_loop
from .app_state import (
    _MODE_LABELS,
    Session,
    _add_cost,
    _context_limit,
    _current_model_impl as _current_model,
    _env_line,
    _estimate_round_cost,
    _header_block,
    _hero,
    _mode_label,
    _model_line,
    _model_meta,
    _packaging_label,
    _pending_todo_count,
    _price_of,
    _provider_module,
    _session_line,
    _session_mode,
    _session_total,
    _thinking_level,
    _usage_pair,
    _usage_snapshot,
)

logger = get_logger("cli")


def run_agent(
    user_input: str,
    *,
    history: list[dict[str, Any]] | None = None,
    callbacks: Any = None,
    approval_handler: Any = None,
) -> str:
    """调用内核处理一轮输入，返回回复文本。

    参数：
        user_input 为本轮用户输入；
        history 为可选的会话上下文覆盖（``/clear`` 后由 CLI 传入会话内消息）；
        callbacks 为可选的流式回调注册表（``llm.StreamCallbacks``）；
            传了就由内核自动走流式，不传则保持非流式（旧行为逐字不变）。
        approval_handler 为可选的用户审批回调；传了才写入内核，
            不传时保持旧调用形态（测试与离线脚本因此不受影响）。
    """
    # 延迟导入内核：避免缺少 langgraph 等依赖时导入阶段就失败。
    from agent.graph import run_agent as kernel_run_agent

    extra: dict[str, Any] = {}
    if approval_handler is not None:
        extra["approval_handler"] = approval_handler
    if callbacks is None:
        return kernel_run_agent(user_input, history=history, **extra)
    return kernel_run_agent(
        user_input, history=history, callbacks=callbacks, **extra
    )


def _run_repl_screen(style: Style, session: Session, ctx: Any) -> int | None:
    """全屏 REPL（L2.1/L2.2/L2.3）：四段布局 + 消息模型 + 常驻 Application。

    返回退出码；构建失败（含 prompt_toolkit 缺失）返回 ``None``，由 ``_run_repl``
    退回 L1 行内/打印路径（任何初始化问题都不应该把用户挡在外面）。
    """
    driver = _ScreenRepl(style, session, ctx, threaded=True)
    # W4 阶段 V：任务完成时插系统消息 +（可配）桌面通知（仅交互模式下监听）。
    driver.attach_background_listener()
    online = _online_state()
    notice = _startup_notice(online)
    if notice:
        from .messages import Message

        level = "warning" if online is False else "info"
        driver.transcript.append(Message(role="system", text=f"{level}: {notice}"))
    try:
        from .completion import build_prompt_application
        from .messages import MessageScreen

        screen = MessageScreen(
            driver.transcript,
            style,
            header=driver.header,
            footer=driver.footer,
        )
        # 切换会话时驱动层要能换掉渲染层持有的 Transcript 引用。
        driver.screen = screen
        app = build_prompt_application(
            full_screen=True,
            screen=screen,
            on_submit=driver.on_submit,
            placeholder=EDITOR_PLACEHOLDER,
            # L2.4：流式/工具执行期间 Editor 顶边框显示 ⠋ working，结束自动清除。
            busy=lambda: driver.busy,
        )
    except Exception as exc:  # noqa: BLE001 - 全屏不可用时回退旧路径（含 PT 缺失）
        logger.warning("全屏界面初始化失败，已退回行内输入：%s", exc)
        return None
    try:
        app.run()
    except (EOFError, KeyboardInterrupt):  # Ctrl+D / Ctrl+C：正常退出
        return 0
    except Exception as exc:  # noqa: BLE001 - 退出路径异常不抛给用户
        logger.error("全屏界面异常退出：%s", exc, exc_info=True)
        return 1
    finally:
        # 退出前收尾在跑的工作线程，避免它在控件销毁后再请求重绘。
        driver.wait_for_turns(5.0)
        driver.close_background_listener()
    return 0


def _run_repl(style: Style) -> int:
    """交互模式（REPL）：全屏四段布局（TTY）或 L1 打印路径（非 TTY/一次性）。"""
    if not _is_configured():
        print(command_module.first_run_hint() or CONFIG_HELP)
        return 0

    # W4 阶段 V：按 current_session.json 恢复上次会话（历史文件 + 会话模型）；
    # 没有切换过多会话时指针就是默认会话，行为与之前完全一致。
    manager = sessions_module.get_manager()
    try:
        chat = manager.restore()
    except Exception as exc:  # noqa: BLE001 - 恢复失败时退回默认会话
        logger.warning("恢复上次会话失败，使用默认会话：%s", exc)
        chat = manager.current()
    session = Session(config.get_settings().history_limit)
    session.apply_chat_session(chat)
    ctx = command_module.CommandContext(
        session=session, style=style, session_manager=manager
    )

    # L2：真正的交互终端才走四段全屏布局；管道/重定向/一次性模式保持 L1 行为。
    if _interactive_input_enabled():
        code = _run_repl_screen(style, session, ctx)
        if code is not None:
            return code

    # 首屏（规格 4）：Header（自带标题位，不再单独画标题行）→ 元信息分区 →
    # 警告树 → 横幅。
    pending = _pending_todo_count()
    online = _online_state()
    notice = _startup_notice(online)
    header = _header_block(style, session, pending)
    if header:
        print(header)
    sections = _call_render(render_sections, _meta_sections(), style=style)
    if sections:
        print(sections)
    warnings = _call_render(render_warning_tree, _skill_warnings(), style=style)
    if warnings:
        print(warnings)
    if notice:
        level = "warning" if online is False else "info"
        print(render_banner(level, notice, title=ASSISTANT_NAME, style=style))

    reader = _LineReader()

    # W4 阶段 V：L1（非全屏 TTY）也要能收到后台任务完成消息；
    # 非 TTY（管道/一次性）不装监听：任务照常跑，但没有系统消息入口也不弹通知。
    if _interactive_input_enabled():
        _install_plain_task_listener(notify_desktop=True)

    input_tokens: int | None = None
    output_tokens: int | None = None
    session_total: int | None = None
    # W5：会话累计费用（按网关价目估算；None = 未知/无单价）。
    session_cost: float | None = None
    state: str | None = None
    elapsed_s: float | None = None
    # footer 去重（规格 7.1）：记录上次打印时的环境签名，
    # 签名不变就只刷新状态行，不重复 cwd / 模型 / 环境行。
    footer_signature: tuple[Any, ...] | None = None
    while True:
        branch = _git_branch()
        signature = _footer_env_signature(branch, mode=_session_mode(session))
        if footer_signature != signature:
            # 环境有变化（首轮也走这里）：打印整块 footer。
            print(
                _footer_bar(
                    style,
                    pending=_pending_todo_count(),
                    state=state,
                    elapsed_s=elapsed_s,
                    used_tokens=session_total,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    branch=branch,
                    with_context=True,
                    mode=_session_mode(session),
                    cost_usd=session_cost,
                )
            )
            footer_signature = signature
        else:
            # 环境未变化：只刷新状态行，不重复 cwd / 模型 / 环境行。
            print(
                _footer_bar(
                    style,
                    pending=_pending_todo_count(),
                    state=state,
                    elapsed_s=elapsed_s,
                    used_tokens=session_total,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    branch=branch,
                    with_context=False,
                    cost_usd=session_cost,
                )
            )
        try:
            raw = reader.read("你：")
        except EOFError:  # Ctrl+D
            print("\n再见。")
            return 0
        except KeyboardInterrupt:  # Ctrl+C
            print("\n再见。")
            return 0
        except Exception as exc:  # noqa: BLE001 - 输入异常不退出循环
            logger.error("读取输入失败：%s", exc, exc_info=True)
            print(error_line("读取输入失败，请重试。"))
            continue

        text = raw.strip()
        if not text:
            continue

        if text.lower() in EXIT_COMMANDS:
            print("再见。")
            return 0

        parsed = command_module.parse_command(text)
        if parsed is not None:
            name, args = parsed
            outcome = command_module.dispatch(name, args, ctx)
            if outcome.output:
                print(outcome.output)
            if outcome.session_cleared:
                # /clear 已重置 llm 累计；同步清空本地展示变量与指标快照。
                input_tokens = None
                output_tokens = None
                session_total = None
                # W5：/clear 重置会话，费用累计也清零。
                session_cost = None
                state = None
                elapsed_s = None
                _reset_metrics()
            if outcome.exit_requested:
                return 0
            continue

        # L7：用量达到上限时在对话入口返回可读提示，不发起模型请求。
        try:
            from agent import usage_limits

            blocked = usage_limits.check_before_chat()
        except Exception:  # noqa: BLE001 - 用量检查失败不阻断入口
            blocked = None
        if blocked:
            print(blocked)
            continue

        # 用户消息靠右 + [Copy]（7.4）；助手回复靠左，性能条跟在其下。
        print(render_user_message(text, style=style))
        before = _usage_snapshot()
        started = time.monotonic()
        try:
            reply = _run_round(
                text, session, style, approval_handler=_terminal_approval_handler
            )
        except ImportError as exc:
            logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
            print(error_line("内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。"))
            continue
        except KeyboardInterrupt:
            print("\n再见。")
            return 0
        except Exception as exc:  # noqa: BLE001 - 单轮异常不中断循环
            logger.error("单轮处理异常：%s", exc, exc_info=True)
            print(error_line("这一轮处理失败，已跳过，可以继续输入。"))
            continue

        elapsed_s = max(0.0, time.monotonic() - started)
        after = _usage_snapshot()
        input_tokens, output_tokens = _usage_pair(before, after)
        session_total = _session_total(after)
        # W5：按模型单价估算本轮费用并累计到会话（估算，非 Magpie 账单）。
        session_cost = _add_cost(
            session_cost, _estimate_round_cost(input_tokens, output_tokens)
        )
        state = "✓ done"
        print(render_assistant_message(reply, style=style))
        for hint_line in command_module.rule_proposal_hint_lines():
            print(hint_line)



# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def _configure_stdio() -> None:
    """把标准输入/输出/错误切到 UTF-8。

    - 输出：Windows 控制台默认按 GBK 输出中文会乱码；
    - 输入：``input()`` 默认按本地代码页解码，管道传入的 UTF-8 文本会被解成
      乱码甚至孤立代理字符（surrogate），导致请求体编码失败。

    失败时静默忽略：某些环境（如被重定向的流）不允许重新配置编码。
    """
    for stream, kwargs in (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        # 行缓冲：输出被重定向到文件时，工具过程提示也要按发生顺序落盘。
        (sys.stdout, {"encoding": "utf-8", "errors": "replace", "line_buffering": True}),
        (sys.stderr, {"encoding": "utf-8", "errors": "replace"}),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(**kwargs)
        except Exception:  # noqa: BLE001 - 编码不可改时按原样处理
            pass


def run(argv: list[str] | None = None) -> int:
    """CLI 入口：返回进程退出码。

    参数：argv 为命令行参数（默认取 ``sys.argv[1:]``）。
    返回：0 正常结束；1 处理失败。
    """
    _configure_stdio()
    setup_logging()
    style = Style()

    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        if args[0] in {"-h", "--help"}:
            print(USAGE)
            return 0
        if args[0] in {"-v", "--version"}:
            from agent import __version__

            print(f"personal-agent {__version__}")
            return 0
        content = " ".join(args).strip()
        if content:
            return _run_once(content, style)

    return _run_repl(style)


def main(argv: list[str] | None = None) -> int:
    """兼容入口：等价于 :func:`run`。"""
    return run(argv)



if __name__ == "__main__":
    sys.exit(main())
