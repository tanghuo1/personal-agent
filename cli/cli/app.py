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

logger = get_logger("cli")

# 交互输入模式开关：PERSONAL_AGENT_INPUT=plain 强制裸 input()，
# =prompt 强制 prompt_toolkit（用于手工验证补全）。默认按 TTY 自动判断。
INPUT_MODE_ENV = "PERSONAL_AGENT_INPUT"
_INPUT_TRUE_VALUES = {
    "1",
    "on",
    "true",
    "yes",
    "prompt",
    "prompt-toolkit",
    "prompt_toolkit",
}
_INPUT_FALSE_VALUES = {"0", "off", "false", "no", "plain", "input", "basic"}

# ---------------------------------------------------------------------------
# 渲染层签名兼容（并行开发期）
# ---------------------------------------------------------------------------
# 渲染层（cli/render.py）由同事并行改造，函数签名可能先变后合。本模块只按
# “容器签名约定”调用：
#   render_sections(sections)、render_warning_tree(warnings)、
#   render_footer_bar(...) 新参数。
# L2.6 起独立性能条不再调用（render_perf_strip 仅保留给 L1 快照/单测）。
# 为了在合并前后都能跑，下面统一用 :func:`_call_render` 按实际签名过滤参数，
# 签名不匹配时逐级降级重试，而不是直接报错。
_SIGNATURE_HINTS = (
    "unexpected keyword argument",
    "required positional",
    "required keyword",
    "positional argument",
    "multiple values for",
    "takes no arguments",
)


def _accepted_kwargs(func: Any, kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """按 ``func`` 的实际签名过滤关键字参数；签名取不到时返回 ``None``。"""
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):  # pragma: no cover - 内建/不可 introspect
        return None
    parameters = signature.parameters
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        return dict(kwargs)
    return {name: value for name, value in kwargs.items() if name in parameters}


def _call_render(func: Any, /, *args: Any, **kwargs: Any) -> Any:
    """调用渲染层函数，容忍签名差异。

    依次尝试：按签名过滤后的参数 → 全部参数 → 最小参数集。
    只有“签名不匹配”类异常才会触发降级；函数内部的 ``TypeError`` 原样抛出。
    """
    attempts: list[dict[str, Any]] = []
    filtered = _accepted_kwargs(func, kwargs)
    if filtered is not None:
        attempts.append(filtered)
    attempts.append(dict(kwargs))
    essential = {
        name: kwargs[name]
        for name in ("model", "cwd", "pending_todos", "style")
        if name in kwargs
    }
    if essential and essential not in attempts:
        attempts.append(essential)

    last_error: TypeError | None = None
    for attempt in attempts:
        try:
            return func(*args, **attempt)
        except TypeError as exc:
            message = str(exc)
            if not any(hint in message for hint in _SIGNATURE_HINTS):
                raise
            last_error = exc
    raise last_error or TypeError("渲染函数调用失败")


def _interactive_input_enabled() -> bool:
    """是否启用 prompt_toolkit 输入（阶段 I-A，规格 6.5 第 3 步）。

    只有真正的交互终端才启用；管道、重定向、一次性模式一律退回裸 ``input()``，
    保证离线单测与 E2E 脚本行为不变。
    """
    override = os.environ.get(INPUT_MODE_ENV, "").strip().lower()
    if override in _INPUT_FALSE_VALUES:
        return False
    if override in _INPUT_TRUE_VALUES:
        return True
    # 现有单测 patch builtins.input 后直接调用 _run_repl，而它们的 stdin 可能仍是
    # TTY；显式识别测试运行器，避免补全把离线回归带离裸 input() 路径。
    if (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.environ.get("PYTEST_CURRENT_TEST")
    ):
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - 非常规流（已被关闭/重定向）
        return False


class _LineReader:
    """REPL 行读取器：TTY 下走 prompt_toolkit 输入控件，其余情况退回裸 ``input()``。

    TTY 下输入框本身就是真实控件（圆角框 + 贴边补全菜单 + 底部工具栏，见
    :func:`cli.completion.build_prompt_application`），不再“先打印静态框、再画
    真实输入行”。非 TTY / 管道 / 一次性模式仍走裸 ``input()``，也不画框。

    prompt_toolkit 初始化或运行失败（Windows 控制台兼容问题等）时打 WARNING 并
    永久降级到 ``input()``，不打断 REPL。
    """

    def __init__(self) -> None:
        self._app: Any = None
        self.prompt_toolkit_active = False
        if _interactive_input_enabled():
            self._enable_prompt_toolkit()

    def _enable_prompt_toolkit(self) -> None:
        try:
            from .completion import build_prompt_application

            self._app = build_prompt_application(placeholder=EDITOR_PLACEHOLDER)
        except Exception as exc:  # noqa: BLE001 - 任何初始化失败都降级而非崩溃
            logger.warning("prompt_toolkit 初始化失败，已降级为裸 input()：%s", exc)
            self._app = None
            self.prompt_toolkit_active = False
            return
        self.prompt_toolkit_active = True
        logger.debug("REPL 输入使用 prompt_toolkit 输入控件（圆角框 + 贴边补全菜单）")

    def read(self, prompt_text: str = "你：") -> str:
        """读取一行输入；异常语义与 ``input()`` 一致（EOFError / KeyboardInterrupt）。"""
        if self._app is not None:
            try:
                buffer = getattr(self._app, "current_buffer", None)
                if buffer is not None:
                    # 上一轮的输入不带到下一轮。
                    buffer.reset()
                return str(self._app.run() or "")
            except (EOFError, KeyboardInterrupt):
                raise
            except Exception as exc:  # noqa: BLE001 - 读取失败降级，不打断循环
                logger.warning("prompt_toolkit 读取输入失败，已降级为裸 input()：%s", exc)
                self._app = None
                self.prompt_toolkit_active = False
        return input(prompt_text)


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


# ask 模式下的终端审批：只认用户在当前终端的真实输入。
# 非 TTY、EOF、Ctrl+C、超时或任何读取异常一律按拒绝处理，绝不自动放行。
APPROVAL_ALLOW_WORDS = frozenset({"y", "yes", "是", "同意", "允许", "ok", "allow"})
APPROVAL_TIMEOUT_ENV = "PERSONAL_AGENT_APPROVAL_TIMEOUT"


def _approval_timeout() -> float:
    """读取可选的终端审批超时秒数；未配置或非法时返回 0（一直等待）。"""
    raw = os.environ.get(APPROVAL_TIMEOUT_ENV, "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value if value > 0 else 0.0


def _approval_target(params: dict[str, Any]) -> str:
    """从工具参数里提取给用户看的审批目标（路径/命令/任务描述）。"""
    for key in ("path", "command", "task", "query", "url"):
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _terminal_approval_preview(
    name: str, params: dict[str, Any], denial: dict[str, Any]
) -> dict[str, Any] | None:
    """取审批预览：apply_patch 必须现算并登记绑定，其他工具用上层附带的。"""
    if name == "apply_patch" and isinstance(params, dict):
        try:
            from tools import patch_tool

            return patch_tool.approval_preview(params)
        except Exception:  # noqa: BLE001 - 预览失败不能阻断终端审批
            logger.warning("生成 apply_patch 终端预览失败", exc_info=True)
            return None
    if name in ("browser_click", "browser_fill") and isinstance(params, dict):
        try:
            from tools import browser_tool

            return browser_tool.approval_preview(name, params)
        except Exception:  # noqa: BLE001 - 预览失败不能阻断终端审批
            logger.warning("生成浏览器操作终端预览失败", exc_info=True)
            return None
    if isinstance(denial, dict):
        supplied = denial.get("preview")
        if isinstance(supplied, dict):
            return supplied
    return None


def _print_approval_preview(preview: dict[str, Any]) -> None:
    """在终端打印规范化审批预览：补丁字段或浏览器操作字段。"""
    if preview.get("kind") == "browser_act":
        print("浏览器操作审批预览：")
        print(f"页面 URL：{preview.get('url') or '（未知）'}")
        if preview.get("selector"):
            print(f"目标选择器：{preview.get('selector')}")
        if preview.get("elementText"):
            print(f"目标元素文本：{preview.get('elementText')}")
        if "value" in preview:
            print(f"要填的值：{preview.get('value')}")
        return
    files = preview.get("files")
    if isinstance(files, list) and files:
        print("补丁审批预览（未写入）：")
        for item in files:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            additions = item.get("additions", 0)
            deletions = item.get("deletions", 0)
            print(f"文件：{path}  +{additions} -{deletions}")
            before = item.get("beforeSha256")
            after = item.get("afterSha256")
            if isinstance(before, str):
                print(f"  before sha256: {before}")
            if isinstance(after, str):
                print(f"  after  sha256: {after}")
    diff = preview.get("diff")
    if isinstance(diff, str) and diff:
        print("diff:")
        print(diff.rstrip("\n"))
    if preview.get("diffTruncated"):
        print("（diff 已截断，仅显示前部分）")


def _print_approval_fallback(name: str, params: dict[str, Any]) -> None:
    """预览不可用时打印有界回退信息，并明确说明已拒绝、不写文件。"""
    info: dict[str, Any] = {}
    try:
        from tools import patch_tool

        info = patch_tool.approval_fallback(params)
    except Exception:  # noqa: BLE001 - 回退信息失败也必须保持拒绝
        logger.warning("生成审批回退信息失败", exc_info=True)
    print("")
    print(f"需要确认：{name}")
    print("预览不可用，已拒绝")
    digest = info.get("patchSha256")
    if isinstance(digest, str) and digest:
        print(f"补丁 sha256：{digest}")
    size = info.get("patchBytes")
    if isinstance(size, int):
        print(f"补丁长度：{size} 字节")
    paths = info.get("paths")
    if isinstance(paths, list) and paths:
        safe_paths = [str(item) for item in paths[:8]]
        print("涉及路径：" + "、".join(safe_paths))
    print("未生成可核对预览，无法安全审批；未执行任何写入。")


def _terminal_approval_handler(
    name: str, params: dict[str, Any], denial: dict[str, Any]
) -> str | dict[str, Any]:
    """在终端向用户展示工具调用并读取 y/n 决定。

    参数：name 为工具名，params 为模型给的参数，denial 为权限闸门的拒绝结果。
    返回：``deny``；允许时返回 ``allow_once``，若预览带一次性审批令牌则返回
    ``{"decision": "allow_once", "approvalToken": ...}`` 交给内核写入受信审批
    上下文（令牌不打印、不进入模型参数）。没有可交互终端时返回 ``deny``。
    """
    stream = getattr(sys, "stdin", None)
    try:
        interactive = bool(stream is not None and stream.isatty())
    except Exception:  # noqa: BLE001 - 判定失败按非交互处理
        interactive = False
    if not interactive:
        logger.warning("无交互终端，工具审批按拒绝处理：%s", name)
        return "deny"

    target = _approval_target(params if isinstance(params, dict) else {})
    preview = _terminal_approval_preview(
        name,
        params if isinstance(params, dict) else {},
        denial if isinstance(denial, dict) else {},
    )
    if name == "apply_patch" and preview is None:
        _print_approval_fallback(
            name, params if isinstance(params, dict) else {}
        )
        return "deny"
    print("")
    print(f"需要确认：{name}")
    if target:
        print(f"目标：{target}")
    if preview is not None:
        _print_approval_preview(preview)
    print("允许本次操作？[y/N] ", end="", flush=True)

    timeout = _approval_timeout()
    answer: str | None = None
    if timeout <= 0:
        try:
            answer = input()
        except (EOFError, KeyboardInterrupt):
            answer = None
        except Exception as exc:  # noqa: BLE001 - 读取失败按拒绝处理
            logger.warning("读取工具审批输入失败：%s", exc)
            answer = None
    else:
        box: dict[str, str | None] = {"value": None}

        def _read() -> None:
            try:
                box["value"] = input()
            except Exception:  # noqa: BLE001 - 后台读取失败按拒绝处理
                box["value"] = None

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(timeout)
        if reader.is_alive():
            logger.warning("工具审批超时，按拒绝处理：%s", name)
            print("")
            return "deny"
        answer = box.get("value")

    if answer is not None and answer.strip().lower() in APPROVAL_ALLOW_WORDS:
        token = (
            preview.get("approvalToken") if isinstance(preview, dict) else None
        )
        if isinstance(token, str) and token:
            # 令牌只回传给内核的受信审批上下文；不打印、不进模型参数。
            return {"decision": "allow_once", "approvalToken": token}
        return "allow_once"
    return "deny"


# 退出命令（忽略大小写；中文命令不受大小写影响）。
EXIT_COMMANDS = {"exit", "quit", "退出"}

# CLI v2 的配置说明：网关优先走 Magpie，模型 id 必须显式给出。
CONFIG_HELP = """\
未检测到模型配置，程序无法调用模型。
请按以下步骤配置后重试：
  1. 在项目根目录复制 .env.example 为 .env；
  2. 在 .env 中填写 MAGPIE_BASE_URL（默认 http://127.0.0.1:3425/v1，本机网关）；
  3. 在 .env 中填写 MAGPIE_API_KEY（本机网关不校验，填占位值即可）；
  4. 在 .env 中填写 DEFAULT_MODEL（网关中的模型 id，例如 pdd/deepseek-v4.1-flash-1017）；
  5. 也可直接用环境变量：
     MAGPIE_BASE_URL=... MAGPIE_API_KEY=... DEFAULT_MODEL=... python main.py "你好"
程序已安全退出，不会发起任何模型请求。
"""

USAGE = """\
用法：
  personal-agent                进入交互模式（REPL）
  personal-agent "内容"         一次性处理该内容并退出
  personal-agent /help          查看可用命令（交互模式内输入 /help 亦可）

退出方式：输入 /exit、exit、quit、退出，或按 Ctrl+D / Ctrl+C。
"""


class Session:
    """当前 CLI 进程内的会话上下文。

    只保存在内存里：``/clear`` 清空这里的对话消息，
    ``data/history.json`` 不会被删除或改写。

    W4 阶段 V（多会话）：``session_id`` / ``session_name`` 标识当前会话；
    数据目录、历史文件与会话模型由 :mod:`cli.sessions` 管理，本类只持标识。
    """

    def __init__(
        self,
        history_limit: int,
        *,
        session_id: str = sessions_module.DEFAULT_SESSION_ID,
        session_name: str = sessions_module.DEFAULT_SESSION_NAME,
    ) -> None:
        self.history_limit = max(1, int(history_limit))
        self.messages: list[dict[str, Any]] = []
        self.cleared = False
        # 已完成的对话轮数（F3 面板展示用；不持久化）。
        self.turns = 0
        # 阶段 III（P1 #11）：会话模式，``normal`` 或 ``plan``（/plan、/apply 切换）。
        # 只在进程内存在，下一轮对话通过 ``run_agent(mode=...)`` 写进 graph state。
        self.mode = "normal"
        # W4 阶段 V：当前会话标识（Footer/命令展示与切换用）。
        self.session_id = session_id
        self.session_name = session_name

    def clear(self) -> None:
        """清空当前会话上下文（内存中的对话消息）。"""
        self.messages = []
        self.cleared = True

    def apply_chat_session(self, chat: Any) -> None:
        """切换到另一个会话（``/session new|switch``）：重置本会话的内存上下文。

        非默认会话的历史由 ``cli.sessions`` 写到各自的 ``history.json``，
        内核下一轮会从那里读；因此这里只清掉内存覆盖标记与消息。
        """
        self.session_id = str(getattr(chat, "id", "") or sessions_module.DEFAULT_SESSION_ID)
        self.session_name = str(
            getattr(chat, "label", "") or sessions_module.DEFAULT_SESSION_NAME
        )
        self.messages = []
        self.cleared = False
        self.turns = 0

    def record(self, role: str, content: str) -> None:
        """记录一条会话消息。"""
        self.messages.append({"role": role, "content": content})

    def record_turn(self, user_input: str, reply: str) -> None:
        """记录一轮对话（用户输入 + 助理回复）。"""
        self.record("user", user_input)
        self.record("assistant", reply)
        self.turns += 1

    def history_override(self) -> list[dict[str, Any]] | None:
        """返回要传给内核的会话消息。

        未执行过 ``/clear`` 时返回 ``None``：内核继续按配置从历史文件读取上下文，
        行为与旧版一致。执行过 ``/clear`` 后返回内存中的会话消息，
        使下一轮不再带上被清掉的上下文。
        """
        if not self.cleared:
            return None
        return list(self.messages[-self.history_limit :])


# ---------------------------------------------------------------------------
# 状态数据（规格 3.2）
# ---------------------------------------------------------------------------
def _current_model() -> str:
    """当前模型名：会话模型 → 默认模型 → 配置兜底。"""
    try:
        from agent import provider

        active = provider.get_active_model()
        if active:
            return active
        return provider.resolve_model()
    except Exception as exc:  # noqa: BLE001 - 未配置模型时用配置兜底
        logger.warning("解析当前模型失败，使用配置兜底：%s", exc)
        return config.get_settings().model


def _thinking_level() -> str | None:
    """当前推理档位（``Settings.thinking_level``）。

    W2-B 的配置口径：``THINKING_LEVEL`` 取值 ``off``/``minimal``/``low``/
    ``medium``/``high``/``xhigh``/``max``，未设置/非法时是空串（未知）。
    空串（或读配置失败）一律归一成 ``None``：渲染端就不会去猜级别色，
    也不会把“未知”当成 ``off`` 而隐藏原文。

    参数：无。
    返回：合法档位字符串，或 ``None``（未知）。
    """
    try:
        level = str(getattr(config.get_settings(), "thinking_level", "") or "")
    except Exception as exc:  # noqa: BLE001 - 配置不可读时按未知处理
        logger.warning("读取 thinking_level 失败，按未知处理：%s", exc)
        return None
    cleaned = level.strip().lower()
    return cleaned or None


def _pending_todo_count() -> int:
    """待办中 pending 状态的条目数（经记忆层读取，不直接操作 JSON）。"""
    try:
        from agent import memory

        return sum(
            1
            for item in memory.load_todos()
            if isinstance(item, dict) and item.get("status") == "pending"
        )
    except Exception as exc:  # noqa: BLE001 - 计数失败不影响主流程
        logger.warning("统计待办数量失败：%s", exc)
        return 0


def _usage_snapshot() -> dict[str, int]:
    """读取 llm 的会话累计 usage 快照；不可用时返回空 dict。"""
    try:
        from agent import llm

        return dict(llm.get_session_usage() or {})
    except Exception:  # noqa: BLE001 - 用量不可用不影响对话
        return {}


def _usage_pair(
    before: dict[str, int], after: dict[str, int]
) -> tuple[int | None, int | None]:
    """本轮的 (输入, 输出) token 增量；非正增量返回 ``None``（不展示、不伪造）。"""
    deltas: list[int | None] = []
    for key in ("input", "output"):
        try:
            delta = int(after.get(key) or 0) - int(before.get(key) or 0)
        except (TypeError, ValueError):
            deltas.append(None)
            continue
        deltas.append(delta if delta > 0 else None)
    return deltas[0], deltas[1]


def _session_total(after: dict[str, int]) -> int | None:
    """会话累计 token（网关返回过 usage 才有值）。"""
    try:
        total = int(after.get("total") or 0)
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


# ---------------------------------------------------------------------------
# W5：模型元数据接线（上下文窗口 + 单价）
#
# 数据源是 ``agent.provider`` 的模型元数据（网关 ``GET /v1/models``）：
# ``get_model_info(模型)`` 返回上下文窗口与输入/输出单价，缺失字段为 None。
# 这里的口径：
# - 上下文上限：元数据 → ``CONTEXT_WINDOW`` 配置 → None（未知）；
# - 费用：按网关价目**估算**（不是 Magpie 账单），单价缺失就不显示费用；
# - 任何取数失败都降级为“未知”，不编造数字。
# ---------------------------------------------------------------------------
def _provider_module() -> Any:
    """``agent.provider`` 模块（懒加载）；不可用时返回 ``None``。"""
    try:
        from agent import provider

        return provider
    except Exception as exc:  # noqa: BLE001 - provider 缺失时降级为未知
        logger.debug("provider 模块不可用：%s", exc)
        return None


def _model_meta(model: str | None = None) -> dict[str, Any] | None:
    """当前（或指定）模型的元数据；取不到返回 ``None``。

    元数据来自 ``agent.provider.get_model_info()``（内部带 60s 缓存）；
    网关不可用 / 模型未知时返回 None，不抛异常、不编造默认值。

    参数：model 为模型 id；None 表示用当前会话模型。
    返回：归一化后的元数据 dict，或 ``None``（未知）。
    """
    name = str(model or "").strip() or _current_model()
    if not name:
        return None
    provider_module = _provider_module()
    if provider_module is None:
        return None
    try:
        info = provider_module.get_model_info(name)
    except Exception as exc:  # noqa: BLE001 - 取数失败按未知处理
        logger.debug("读取模型元数据失败（按未知处理）：%s", exc)
        return None
    return info if isinstance(info, dict) else None


def _price_of(info: dict[str, Any] | None, key: str) -> float | None:
    """元数据里的单价；缺失 / 非正数 / 不可解析返回 ``None``（不写 0）。"""
    if not isinstance(info, dict):
        return None
    value = info.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _estimate_round_cost(
    input_tokens: int | None, output_tokens: int | None
) -> float | None:
    """按模型单价估算本轮费用；单价缺失返回 ``None``（不写 $0.00）。

    这是按网关价目（``prompt_price`` / ``completion_price``）的**估算**，
    不是 Magpie 账单；网关未提供单价时不显示费用，也不累加。

    参数：input_tokens / output_tokens 为本轮输入 / 输出 token。
    返回：本轮估算费用（美元）；单价或元数据缺失时返回 ``None``。
    """
    info = _model_meta()
    if not info:
        return None
    prompt_price = _price_of(info, "prompt_price")
    completion_price = _price_of(info, "completion_price")
    if prompt_price is None and completion_price is None:
        return None
    if input_tokens is None and output_tokens is None:
        # 网关没给本轮 usage：费用未知（不写 $0.0000 顶替）。
        return None
    total = 0.0
    try:
        if input_tokens and prompt_price is not None:
            total += int(input_tokens) * prompt_price
        if output_tokens and completion_price is not None:
            total += int(output_tokens) * completion_price
    except (TypeError, ValueError):
        return None
    return total


def _add_cost(current: float | None, round_cost: float | None) -> float | None:
    """累计会话费用；本轮没有费用数据时保持原值（None 仍是 None）。"""
    if round_cost is None:
        return current
    try:
        return float(current or 0.0) + float(round_cost)
    except (TypeError, ValueError):
        return current


def _context_limit() -> int | None:
    """上下文窗口上限（token）（规格 UI-replica-v3 9.3）。

    优先级（W5）：模型元数据 ``get_model_info(当前模型).context_window``
    → 显式配置（环境变量 ``CONTEXT_WINDOW``）→ ``None``（未知）。

    元数据来自网关 ``GET /v1/models``（内部 60s 缓存）；取不到时回落到配置层：
    ``Settings.context_window``，并兼容 ``context_limit`` /
    ``context_window`` / ``max_context_tokens`` 三个旧字段名。

    上限未知时返回 ``None``：状态栏只显示已用 token，不显示百分比与
    ``used/limit``，也不反推假上限。
    """
    info = _model_meta()
    if info:
        value = info.get("context_window")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value

    settings = config.get_settings()
    for name in (
        "context_window",
        "context_limit",
        "max_context_tokens",
    ):
        value = getattr(settings, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _model_line() -> str:
    """模型行（7.3 #22）：``⌁ <provider> · <model>``；无 provider 省略。"""
    model = _current_model()
    if not model:
        return ""
    provider_name, _, model_name = str(model).partition("/")
    if model_name:
        return f"⌁ {provider_name} · {model_name}"
    return f"⌁ {model}"


_MODE_LABELS = {"readonly": "只读", "ask": "确认", "auto": "自动"}


def _session_mode(session: Any) -> str:
    """会话模式（``normal`` / ``plan``）：缺字段或非法值时按 ``normal``。"""
    mode = str(getattr(session, "mode", "") or "").strip().lower()
    return mode if mode in {"normal", "plan"} else "normal"


def _mode_label() -> str:
    """权限/运行模式标签；配置层未提供时返回空串（标题行省略）。"""
    mode = str(getattr(config.get_settings(), "permission_mode", "") or "").strip()
    if not mode:
        return ""
    return _MODE_LABELS.get(mode.lower(), mode)


def _packaging_label() -> str:
    """打包态：源码运行 / 已安装（最底环境行用）。"""
    root = Path(__file__).resolve().parents[1]
    return "源码" if (root / "pyproject.toml").is_file() else "已安装"


def _env_line(mode: str | None = None) -> str:
    """最底环境行（7.3 #23）：运行模式、会话模式、权限、打包态；无内容整行隐藏。

    ``mode`` 为会话模式：计划模式下显示「计划模式」（/plan 进入、/apply 退出），
    普通模式不额外出词，保持旧环境行不变。
    """
    parts = ["运行模式 交互"]
    if str(mode or "").strip().lower() == "plan":
        parts.append("计划模式")
    mode_label = _mode_label()
    if mode_label:
        parts.append(f"权限 {mode_label}")
    parts.append(_packaging_label())
    return " · ".join(part for part in parts if part)


def _session_line(session: Session, pending: int) -> str:
    """Hero 会话状态行（规格 4.4：待办数、轮次、会话状态不进 Hero）。

    待办数已移入 footer（``render_footer_bar`` 的 ``pending_todos``）；
    这里只保留轮次作为会话上下文提示，渲染层若不再支持该参数会自行忽略。
    """
    return f"轮次 {max(0, int(session.turns))}"


def _hero(style: Style, session: Session, pending: int) -> str:
    """Hero 面板：Logo / 标语 / 模型行 / 目录行 + Welcome 命令卡片（旧版首屏）。

    仅在渲染层还没有 ``render_header`` 时作为兼容回退使用。
    """
    return render_hero(
        tagline=SPLASH_TAGLINE,
        model_line=_model_line(),
        cwd=_workspace_root(),
        welcome_commands=command_module.COMMAND_HELP,
        session_line=_session_line(session, pending),
        style=style,
    )


def _header_block(
    style: Style,
    session: Session,
    pending: int,
    *,
    width: int | None = None,
) -> str:
    """首屏 Header（规格 UI-replica-v3 4 / 12）。

    优先调用渲染层的 ``render_header(version, name=..., tagline=..., model_line=...,
    cwd=..., welcome_commands=[(命令名, 描述), ...])``：

    - 12 行框体（顶边框 + 内容 10 行 + 底边框），>=100 列左右双列、70–99 堆叠、
      <70 纯文本（渲染层按 10.2 分级）；
    - Welcome 卡片只列命令名（最多 4 条），描述不进入卡片；
    - 标题位自带品牌名 + 版本号，因此**不再**单独调用 ``render_title_row``，
      避免重复画标题。

    渲染层还没有 ``render_header``（旧环境）时回退 :func:`_hero`。
    """
    renderer: Any = getattr(render_module, "render_header", None)
    if callable(renderer):
        return _call_render(
            renderer,
            read_version(),
            name=ASSISTANT_NAME,
            tagline=SPLASH_TAGLINE,
            model_line=_model_line(),
            cwd=_workspace_root(),
            welcome_commands=list(command_module.COMMAND_HELP),
            width=width,
            style=style,
        )
    return _hero(style, session, pending)


def _builtin_command_names() -> set[str]:
    """内置斜杠命令名集合（同名提示词模板不覆盖内置命令，规格 5.2）。"""
    names: set[str] = set()
    try:
        for name, _description in command_module.COMMAND_HELP:
            names.add(str(name).strip().lower())
    except Exception:  # noqa: BLE001 - 命令表不可用时按空集处理
        pass
    handlers = getattr(command_module, "_HANDLERS", {})
    try:
        names |= {str(key).strip().lower() for key in handlers}
    except Exception:  # noqa: BLE001 - 内部结构变化时忽略
        pass
    return names


def _scan_skills() -> tuple[list[str], list[str]]:
    """扫描技能：返回 ``(技能名列表, 警告列表)``（规格 5.2 / 5.3）。

    数据源：``agent.skills.scan_skills()``；技能名取 ``name``，冲突与坏文件
    等提示取 ``warnings``。扫描失败时返回空列表（整区隐藏），不打断启动。
    """
    try:
        from agent import skills

        scan = skills.scan_skills()
    except Exception as exc:  # noqa: BLE001 - 技能目录不可用不影响启动
        logger.warning("扫描技能目录失败（分区留空）：%s", exc)
        return [], []
    names: list[str] = []
    warnings: list[str] = []
    for skill in getattr(scan, "skills", []) or []:
        name = str(getattr(skill, "name", "") or "").strip()
        if name:
            names.append(name)
    for warning in getattr(scan, "warnings", []) or []:
        text = str(warning or "").strip()
        if text:
            warnings.append(text)
    return names, warnings


def _scan_prompts() -> tuple[list[str], list[str]]:
    """扫描提示词模板：返回 ``(/模板名列表, 警告列表)``（规格 5.2）。

    模板名映射为 ``/<name>``；与内置命令同名的模板不展示（内置命令优先）。
    """
    try:
        from agent import skills

        scan = skills.scan_prompts()
    except Exception as exc:  # noqa: BLE001 - 模板目录不可用不影响启动
        logger.warning("扫描提示词模板失败（分区留空）：%s", exc)
        return [], []
    builtin = _builtin_command_names()
    names: list[str] = []
    warnings: list[str] = []
    for template in getattr(scan, "templates", []) or []:
        name = str(getattr(template, "name", "") or "").strip()
        if not name or name.lower() in builtin:
            continue
        names.append(f"/{name}")
    for warning in getattr(scan, "warnings", []) or []:
        text = str(warning or "").strip()
        if text:
            warnings.append(text)
    return names, warnings


def _mcp_extensions() -> list[str]:
    """MCP 扩展分区数据：``name (online|offline)``（规格 5.2）。

    数据源：``agent.mcp_bridge.list_mcp_servers()``；没有启用的 server 时返回
    空列表（渲染层整区隐藏）。
    """
    try:
        from agent import mcp_bridge

        servers = mcp_bridge.list_mcp_servers()
    except Exception as exc:  # noqa: BLE001 - MCP 不可用不影响启动
        logger.warning("读取 MCP server 列表失败（分区留空）：%s", exc)
        return []
    items: list[str] = []
    for server in servers or []:
        if not isinstance(server, dict):
            continue
        name = str(server.get("name") or "").strip()
        if not name:
            continue
        status = str(server.get("status") or "").strip().lower()
        if not status:
            status = "offline" if server.get("error") else "online"
        items.append(f"{name} ({status})")
    return items


def _meta_sections() -> list[Section]:
    """元信息分区数据源（规格 5.2）。

    - Skills ← ``agent.skills.scan_skills()``（技能名）
    - Prompts ← ``agent.skills.scan_prompts()``（``/<模板名>``）
    - Extensions ← ``agent.mcp_bridge.list_mcp_servers()``（name + 在线状态）

    空注册表由 :func:`cli.render.render_sections` 整区隐藏，这里不做隐藏逻辑。
    """
    skill_names, _skill_warnings = _scan_skills()
    prompt_names, _prompt_warnings = _scan_prompts()
    return [
        Section("Skills", skill_names),
        Section("Prompts", prompt_names),
        Section("Extensions", _mcp_extensions()),
    ]


# 同名技能 / 模板冲突的 warning 文本（来自 agent/skills.py）：
#   "技能 <name> 在<来源>目录与<来源>目录均存在；按项目优先使用 <path>，已忽略 <path>"
_CONFLICT_PATTERN = re.compile(
    r"^(?:技能|提示词模板)\s+(?P<name>\S+)\s+"
    r"在(?P<src_a>[^，,]+?)目录与(?P<src_b>[^，,]+?)目录均存在；"
    r"按项目优先使用\s+(?P<keep>.+?)，已忽略\s+(?P<drop>.+)$"
)


def _warning_entry(message: str) -> dict[str, Any]:
    """把一条扫描 warning 转成渲染层可消费的结构化条目。

    结构：``{"name", "entries": [{"path", "selected", "note"}], "message"}``；
    ``message`` 保留原始文本，便于渲染层直接展示汇总行。
    """
    text = str(message or "").strip()
    conflict = _CONFLICT_PATTERN.match(text)
    if conflict:
        return {
            "name": conflict.group("name"),
            "entries": [
                {
                    "path": conflict.group("keep").strip(),
                    "selected": True,
                    "note": f"{conflict.group('src_a').strip()}目录",
                },
                {
                    "path": conflict.group("drop").strip(),
                    "selected": False,
                    "note": f"{conflict.group('src_b').strip()}目录",
                },
            ],
            "message": text,
        }
    label, _, rest = text.partition("：")
    path = rest.split("（")[0].strip() if rest else ""
    return {
        "name": label.strip() or "warnings",
        "entries": (
            [{"path": path, "selected": False, "note": "skipped"}] if path else []
        ),
        "message": text,
    }


def _skill_warnings() -> list[dict[str, Any]]:
    """同名技能 / 模板冲突树数据源（规格 5.3 / 5.4）。

    数据来自 ``scan_skills()`` 与 ``scan_prompts()`` 的 ``warnings``；无冲突时
    返回空列表（渲染层整区隐藏）。
    """
    _skill_names, skill_warnings = _scan_skills()
    _prompt_names, prompt_warnings = _scan_prompts()
    return [_warning_entry(text) for text in (*skill_warnings, *prompt_warnings)]


def _workspace_root() -> Path:
    """显示/探测用的工作区根（REVIEW R6）。

    ``agent.config.workspace_root()`` 开发态固定为仓库根、打包态按
    ``AGENT_WORKSPACE`` → 当前目录 → 安装目录兜底；禁止再用 ``Path.cwd()``
    作为显示目录（从 ``.venv/Scripts`` 启动时会把 Scripts 画进 Header/Footer）。
    任何异常都回退 ``Path.cwd()``，保证界面不断。
    """
    try:
        root = config.workspace_base()
        return root if isinstance(root, Path) else Path(root)
    except Exception:  # noqa: BLE001 - 配置不可用时只影响显示目录
        return Path.cwd()


def _git_branch() -> str:
    """工作区根的 git 分支名；探测不到时返回空串（不报错）。"""
    try:
        return render_module.detect_git_branch(_workspace_root()) or ""
    except Exception:  # noqa: BLE001 - git 不可用时按无分支处理
        return ""


def _session_breadcrumb() -> str:
    """Footer 面包屑：非默认会话追加会话名（W4 阶段 V）。

    默认会话不加后缀，因此未切换多会话时 Footer 逐字不变。
    """
    label = _session_label()
    return f"{ASSISTANT_NAME} · {label}" if label else ASSISTANT_NAME


def _session_label() -> str:
    """当前会话名（默认会话/读取失败返回空串）。"""
    try:
        return sessions_module.current_label()
    except Exception as exc:  # noqa: BLE001 - 会话模块不可用时不标注
        logger.debug("读取当前会话名失败：%s", exc)
        return ""


def _session_chat(manager: Any, session: Any) -> Any:
    """CLI 会话对象对应的 :class:`cli.sessions.ChatSession`。

    会话对象没有 ``session_id``（旧用例/裸构造）或 id 找不到时回退默认会话，
    因此未使用多会话时行为与之前完全一致。
    """
    session_id = str(
        getattr(session, "session_id", "") or sessions_module.DEFAULT_SESSION_ID
    )
    chat = manager.get(session_id)
    if chat is not None:
        return chat
    return sessions_module.ChatSession(root=manager.root)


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


# ---------------------------------------------------------------------------
# 输入框（规格 UI-replica-v3 8.1）
# ---------------------------------------------------------------------------
# TTY 下输入框由 prompt_toolkit 真实控件绘制（见 cli/completion.py 的
# build_prompt_application）：圆角边框里就是输入行，补全菜单贴在输入框下方，
# 底部工具栏与输入框属于同一个 Application。这里不再预打印静态框。
EDITOR_PLACEHOLDER = "输入消息，/help 查看命令"


def _last_metrics() -> dict[str, Any]:
    """最近一次模型请求的指标（TTFT / TPS / 耗时）；不可用时返回空 dict。"""
    try:
        from agent import llm

        getter: Any = getattr(llm, "get_last_metrics", None)
        if callable(getter):
            raw: Any = getter() or {}
            return dict(raw)
    except Exception:  # noqa: BLE001 - 指标不可用不影响对话
        return {}
    return {}


def _reset_metrics() -> None:
    """清空 llm 指标快照（``/clear`` 后调用；没有该函数时忽略）。"""
    try:
        from agent import llm

        reset: Any = getattr(llm, "reset_metrics", None)
        if callable(reset):
            reset()
    except Exception:  # noqa: BLE001 - 指标清理失败不影响对话
        return


def _probe_gateway(settings: config.Settings) -> bool | None:
    """探测网关连通性：``True`` 可连、``False`` 明确未连、``None`` 未知。

    仅做一次瞬时 TCP 连接（0.4s 超时）。远端超时/无法判定时返回 ``None``，
    不臆断离线，交由具体命令在失败时给出可读提示。
    """
    base = settings.magpie_base_url
    try:
        parsed = urlparse(base)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except Exception:  # noqa: BLE001 - 地址不合法时交给具体命令处理
        return None
    if not host:
        return None
    # 本机网关应瞬时连通或被拒绕；Windows 下关闭端口可能抛 TimeoutError，
    # 因此本机地址的任何连接失败都判为未连接；远端仅在明确拒绝时判为离线。
    is_local = host.lower() in {"127.0.0.1", "localhost", "::1"}
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError as exc:  # 含 ConnectionRefusedError / TimeoutError
        if is_local or isinstance(exc, ConnectionRefusedError):
            return False
        return None


def _gateway_notice(settings: config.Settings) -> str | None:
    """网关未连接时返回可读提示；正常/不确定时返回 ``None``。"""
    if _probe_gateway(settings) is False:
        return f"网关 {settings.magpie_base_url} 未连接，请先启动 Magpie；其余命令仍可使用。"
    return None


def _online_state() -> bool | None:
    """标题行右上的在线状态（7.3 #1）：可连 / 明确未连 / 未知。"""
    try:
        return _probe_gateway(config.get_settings())
    except Exception:  # noqa: BLE001 - 探测失败按未知处理，不影响启动
        return None


def _startup_notice(online: bool | None = None) -> str | None:
    """F3：启动横幅的可读提示（网关未连接 / 模型未解析）。

    ``online`` 由调用方传入时复用已探测结果，避免重复建连；
    任何异常都转成提示文字，不向上抛堆栈。无问题时返回 ``None``。
    """
    settings = config.get_settings()
    state = _online_state() if online is None else online
    if state is False:
        return f"网关 {settings.magpie_base_url} 未连接，请先启动 Magpie；其余命令仍可使用。"
    if not settings.default_model:
        return (
            "尚未设置 DEFAULT_MODEL，当前用兼容默认模型；"
            "可先 /models 查看，再用 /model <id> 切换。"
        )
    try:
        from agent import provider

        provider.resolve_model()
    except Exception as exc:  # noqa: BLE001 - 解析失败以提示展示
        return f"模型未解析：{exc}"
    return None


def _is_configured() -> bool:
    """判断是否具备可用配置（规格 CLI v3 P2-4）。

    优先使用 ``Settings.is_configured``（合并后为“base_url + api_key 齐备即 true”）；
    该方法缺失或返回旧版结果时，回退现有判断逻辑（OPENAI_API_KEY / DEFAULT_MODEL /
    AGENT_MODEL 显式改动 / 会话内 /model），保证合并前行为不回归。
    """
    settings = config.get_settings()
    is_configured = getattr(settings, "is_configured", None)
    if is_configured:
        return True

    if settings.api_key:
        return True
    if settings.default_model:
        return True
    if settings.model and settings.model != config.DEFAULT_MODEL:
        return True
    try:
        from agent import provider

        if provider.get_active_model():
            return True
    except Exception:  # noqa: BLE001 - provider 不可用时按未配置处理
        return False
    return False


# ---------------------------------------------------------------------------
# 内核调用
# ---------------------------------------------------------------------------
def _tool_observer(style: Style) -> Any:
    """工具事件回调：调用前显示工具名，完成后显示业务摘要。"""

    def observer(event: str, payload: dict[str, Any]) -> None:
        name = str(payload.get("name") or "")
        if event == "tool_start":
            print(tool_call_line(name, style))
            return
        if event == "tool_end":
            result = payload.get("result")
            if isinstance(result, dict):
                print(tool_result_line(name, result, style))
                if debug_enabled():
                    print(tool_debug_json(result))
            return

    return observer


def _run_round(
    text: str,
    session: Session,
    style: Style,
    *,
    observer: Any = None,
    callbacks: Any = None,
    approval_handler: Any = None,
) -> str:
    """调用内核处理一轮输入，返回回复文本。

    工具调用过程通过内核的观察者回调实时展示；``observer`` 缺省用打印版
    （L1 滚动区），全屏界面传自己的观察者把工具事件写进消息模型。
    ``callbacks`` 非空时内核自动走流式（契约见 ``docs/l2-stream-backend-report.md``）。
    ``approval_handler`` 非空时传入内核，用于 ask 模式的真实用户审批；
    为 None 时保持旧调用形态（测试/离线脚本按原参数断言）。
    ``session.mode`` 为 ``plan`` 时把计划模式写进内核（普通模式保持旧调用形态）。
    """
    from agent.graph import set_tool_observer

    previous = set_tool_observer(observer if observer is not None else _tool_observer(style))
    # 计划模式才需要多传一个参数：普通模式严格保持旧的 run_agent(text) 调用形态，
    # 一次性模式与既有用例（断言调用参数）因此不受影响。
    extra: dict[str, Any] = {}
    if _session_mode(session) == "plan":
        extra["mode"] = "plan"
    if approval_handler is not None:
        extra["approval_handler"] = approval_handler
    try:
        override = session.history_override()
        # F13：把本轮的写文件历史归属到当前 CLI 会话（内核生成每轮唯一 turn_id）。
        try:
            from agent import file_history

            history_scope = file_history.turn_scope(
                session_id=getattr(session, "session_id", None)
            )
        except Exception:  # noqa: BLE001 - 文件历史模块不可用时保持旧调用形态
            import contextlib

            history_scope = contextlib.nullcontext()
        with history_scope:
            # 非流式（callbacks=None）时保持旧调用形式逐字不变：旧用例/探针会断言
            # 调用参数，也保证一次性模式与打印路径不受 L2.4 影响。
            if callbacks is None:
                if override is None:
                    reply = run_agent(text, **extra)
                else:
                    reply = run_agent(text, history=override, **extra)
            else:
                # 只有 /clear 过才需要覆盖会话上下文；有回调就由内核自动走流式。
                if override is None:
                    reply = run_agent(text, callbacks=callbacks, **extra)
                else:
                    reply = run_agent(
                        text, history=override, callbacks=callbacks, **extra
                    )
    finally:
        set_tool_observer(previous)

    session.record_turn(text, reply)
    return reply


def _is_failure_reply(reply: str) -> bool:
    """判断回复是否为内核兜底出来的失败提示（用于一次性模式的退出码）。"""
    body = (reply or "").strip()
    if not body:
        return True
    try:
        from agent import llm

        markers = {
            llm.AUTH_ERROR_MESSAGE,
            llm.TIMEOUT_ERROR_MESSAGE,
            llm.GATEWAY_ERROR_MESSAGE,
            llm.GENERIC_ERROR_MESSAGE,
        }
    except Exception:  # noqa: BLE001 - 兜底模块不可用时只按空回复判断
        return False
    return body in markers


# ---------------------------------------------------------------------------
# 两种运行模式（规格 3.1）
# ---------------------------------------------------------------------------
def _run_once(text: str, style: Style) -> int:
    """一次性命令模式：处理单条输入，打印回复后退出。"""
    if not _is_configured():
        print(command_module.first_run_hint() or CONFIG_HELP)
        return 0

    # L7：用量达到上限时在对话入口返回可读提示，不发起模型请求。
    try:
        from agent import usage_limits

        blocked = usage_limits.check_before_chat()
    except Exception:  # noqa: BLE001 - 用量检查失败不阻断入口
        blocked = None
    if blocked:
        print(blocked)
        return 1

    # 一次性模式不打印 splash，也不打印 footer：只处理输入并输出回复。
    session = Session(config.get_settings().history_limit)

    try:
        reply = _run_round(
            text, session, style, approval_handler=_terminal_approval_handler
        )
    except ImportError as exc:
        logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
        print(error_line("内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。"))
        return 1
    except KeyboardInterrupt:
        print("\n已取消。")
        return 1
    except Exception as exc:  # noqa: BLE001 - 单轮失败退出码为 1
        logger.error("单轮处理异常：%s", exc, exc_info=True)
        print(error_line(f"处理失败：{exc}"))
        return 1

    print(reply_line(reply, style))
    for hint_line in command_module.rule_proposal_hint_lines():
        print(hint_line)
    return 1 if _is_failure_reply(reply) else 0


# ---------------------------------------------------------------------------
# L2.2：全屏 REPL 驱动（四段布局 + 消息模型，暂不流式）
# ---------------------------------------------------------------------------
#: Footer 环境数据的刷新间隔（秒）：扫描 skills/prompts、MCP 列表、网关探测
#: 都是 IO，一律在工作线程上节流重算，渲染线程只读快照。
_FOOTER_ENV_TTL = 2.0


def _current_event_loop() -> Any:
    """当前 prompt_toolkit Application 的 asyncio 事件循环；不在应用内时返回 ``None``。

    工作线程靠它把 ``invalidate`` 排回主线程（``call_soon_threadsafe``）。
    """
    try:
        from prompt_toolkit.application import (  # pyright: ignore[reportMissingImports]
            get_app,
        )

        app = get_app()
        return getattr(app, "loop", None)
    except Exception:  # noqa: BLE001 - 不在 Application 内 / PT 未安装
        return None


class _ScreenRepl:
    """全屏 REPL 的驱动与状态（L2.2 同步执行；L2.3 再挪到工作线程）。

    职责：
    - 持有消息模型（:class:`cli.messages.Transcript`）与 Footer 状态快照；
    - 作为 Chat/Header/Footer 三类内容的唯一数据源（渲染只读快照）；
    - 处理一次提交（``on_submit``）：追加用户消息 → 跑一轮 → 追加工具/助手消息。

    线程模型（L2.2）：整个提交在主线程（Application 的 accept 回调）里同步跑完；
    L2.3 把这一轮挪到工作线程，让工作线程只改本对象的锁保护状态。
    """

    def __init__(
        self,
        style: Style,
        session: Session,
        ctx: Any,
        transcript: Any = None,
        *,
        threaded: bool = False,
    ) -> None:
        from .messages import Transcript, welcome_messages

        self.style = style
        self.session = session
        self.ctx = ctx
        # W4 阶段 V：多会话——每个会话一个 Transcript，切换时整块换掉。
        # 启动时总是新建当前界面的 Transcript 并登记到会话缓存：重复进入 REPL
        # （以及同进程内的多个界面/测试）不会复用上一次的消息。
        self.manager = sessions_module.get_manager()
        chat = _session_chat(self.manager, session)
        if transcript is not None:
            self.transcript = transcript
        else:
            self.transcript = Transcript(welcome_messages())
        self.manager.register_transcript(chat, self.transcript)
        # 命令层靠这个回调换 Transcript / Footer（CommandContext 是共享对象）。
        if ctx is not None:
            try:
                ctx.on_session_switch = self._on_session_switch
                ctx.session_manager = self.manager
            except Exception as exc:  # noqa: BLE001 - 上下文不可写时只记日志
                logger.debug("绑定会话切换回调失败：%s", exc)
        # Footer 快照（每轮更新；渲染每帧读，不在这里做 IO）。
        # 工作线程写这几个字段，主线程渲染读，所以统一过 _state_lock。
        self._state_lock = threading.RLock()
        self._state: dict[str, Any] = {
            "pending": 0,
            "state": None,
            "elapsed_s": None,
            "input_tokens": None,
            "output_tokens": None,
            "session_total": None,
            # W5：会话累计费用（按网关价目估算；None = 未知/无单价）。
            "session_cost": None,
            "busy": False,
        }
        self._state["pending"] = _pending_todo_count()
        # 工作线程模型（L2.3）：threaded=True 时一轮对话在后台线程跑；
        # 主线程只负责读快照与重绘（刷新走 call_soon_threadsafe）。
        self.threaded = bool(threaded)
        self._turn_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._handle: Any = None
        self._main_thread: threading.Thread | None = None
        self._loop: Any = None
        # W4 阶段 V：全屏界面对象（切换会话时要换它读的 Transcript）。
        self.screen: Any = None
        # 流式状态（L2.4）：chunk 累积、TTFT、工具行 id 映射。
        self._stream_lock = threading.Lock()
        self._stream_text = ""
        # W2-A：推理增量累积（on_reasoning → Message.thinking）。
        self._reasoning_text = ""
        self._ttft_s: float | None = None
        self._request_started = 0.0
        self._tool_rows: dict[str, str] = {}
        # Footer 环境数据快照（L2.5）：工作线程刷新，渲染线程只读。
        self._footer_lock = threading.RLock()
        self._footer_env: dict[str, Any] = {}
        self._footer_env_at = 0.0
        self._footer_cache: dict[tuple[Any, ...], list[str]] = {}
        self._refresh_footer_env(force=True)

    # -- 状态快照（锁保护，工作线程写、主线程读）----------------------------
    @property
    def pending(self) -> int:
        """Footer 待办数（快照）。"""
        with self._state_lock:
            return int(self._state["pending"] or 0)

    @pending.setter
    def pending(self, value: int) -> None:
        with self._state_lock:
            self._state["pending"] = int(value or 0)

    @property
    def state(self) -> str | None:
        """Footer 状态行（idle 为 ``None``）。"""
        with self._state_lock:
            return self._state["state"]

    @state.setter
    def state(self, value: str | None) -> None:
        with self._state_lock:
            self._state["state"] = value

    @property
    def elapsed_s(self) -> float | None:
        """上轮耗时（秒）。"""
        with self._state_lock:
            return self._state["elapsed_s"]

    @elapsed_s.setter
    def elapsed_s(self, value: float | None) -> None:
        with self._state_lock:
            self._state["elapsed_s"] = value

    @property
    def input_tokens(self) -> int | None:
        """上轮输入 token。"""
        with self._state_lock:
            return self._state["input_tokens"]

    @input_tokens.setter
    def input_tokens(self, value: int | None) -> None:
        with self._state_lock:
            self._state["input_tokens"] = value

    @property
    def output_tokens(self) -> int | None:
        """上轮输出 token。"""
        with self._state_lock:
            return self._state["output_tokens"]

    @output_tokens.setter
    def output_tokens(self, value: int | None) -> None:
        with self._state_lock:
            self._state["output_tokens"] = value

    @property
    def session_total(self) -> int | None:
        """进程内累计 token。"""
        with self._state_lock:
            return self._state["session_total"]

    @session_total.setter
    def session_total(self, value: int | None) -> None:
        with self._state_lock:
            self._state["session_total"] = value

    @property
    def session_cost(self) -> float | None:
        """会话累计费用（美元，按网关价目估算）；未知时为 ``None``。"""
        with self._state_lock:
            return self._state.get("session_cost")

    @session_cost.setter
    def session_cost(self, value: float | None) -> None:
        with self._state_lock:
            self._state["session_cost"] = value

    @property
    def busy(self) -> bool:
        """本轮是否在跑（流式期间为 True：Editor 上边框 spinner / Footer working）。"""
        with self._state_lock:
            return bool(self._state["busy"])

    @busy.setter
    def busy(self, value: bool) -> None:
        with self._state_lock:
            self._state["busy"] = bool(value)

    def footer_state(self) -> dict[str, Any]:
        """Footer 渲染用的一致性快照（一次锁内取完，不与写入交错）。"""
        with self._state_lock:
            return dict(self._state)

    # -- 内容来源（每帧调用，只读快照）-------------------------------------
    def header(self, width: int) -> str:
        """Header 文本（宽度由布局层统一给出）。"""
        return _header_block(self.style, self.session, self.pending, width=width)

    def footer(self, width: int) -> str:
        """Footer 三段（L2.5）：状态行每帧重算，环境行按签名缓存。

        - 第 1 行：面包屑/版本/分支/待办/状态耗时 + 上下文占用 + 本轮 token；
        - 第 2 行：provider · model；
        - 第 3 行：权限 / MCP 在线数 / 网关 / skills·prompts 计数 / 打包态。

        ``_footer_env_signature`` 不变时只重算状态行（环境行直接复用缓存），
        即 L1 的 footer 去重语义迁入固定 Footer；环境变化（模型/cwd/分支/上限/
        宽度）或 TTL 到期才重算第 2–3 行。
        """
        snapshot = self.footer_state()
        branch = _git_branch()
        with self._footer_lock:
            env = dict(self._footer_env)
        status = _footer_bar(
            self.style,
            pending=snapshot["pending"],
            state=snapshot["state"],
            elapsed_s=snapshot["elapsed_s"],
            used_tokens=snapshot["session_total"],
            input_tokens=snapshot["input_tokens"],
            output_tokens=snapshot["output_tokens"],
            branch=branch,
            with_context=False,
            width=width,
            # 状态行左侧需要版本号；环境类字段（skills/MCP/网关）不用。
            env={"version": env.get("version")},
            # W5：会话累计费用（未知时 None，渲染层整段省略）。
            cost_usd=snapshot.get("session_cost"),
        )
        tail = self._footer_tail(width, branch)
        return "\n".join([status, *tail])

    def _footer_env_data(self) -> dict[str, Any]:
        """采集真实环境字段（只在工作线程/构造时调，不在渲染帧里跑）。

        权限模式/打包态/运行模式已由 ``_env_line()`` 提供，这里不再重复传，
        避免 Footer 第 3 行出现 ``权限 确认 · … · 权限 确认``。
        """
        model = _current_model()
        provider, _, model_name = str(model or "").partition("/")
        skills, _warnings = _scan_skills()
        prompts, _prompt_warnings = _scan_prompts()
        mcp_online = sum(
            1 for item in _mcp_extensions() if "(online)" in str(item).lower()
        )
        return {
            "version": read_version(),
            "provider": provider if model_name else None,
            "skills": len(skills),
            "prompts": len(prompts),
            "mcp_online": mcp_online,
            "gateway_online": _online_state(),
        }

    def _refresh_footer_env(self, *, force: bool = False) -> None:
        """重算 Footer 环境快照（带 TTL 节流）并清空环境行缓存。"""
        now = time.monotonic()
        with self._footer_lock:
            if not force and (now - self._footer_env_at) < _FOOTER_ENV_TTL:
                return
        data = self._footer_env_data()
        with self._footer_lock:
            self._footer_env = data
            self._footer_env_at = now
            self._footer_cache.clear()

    def _footer_tail(self, width: int, branch: str) -> list[str]:
        """Footer 第 2–3 行（模型行 + 环境行），按环境签名缓存。"""
        mode = _session_mode(self.session)
        signature = _footer_env_signature(branch, width, mode)
        with self._footer_lock:
            cached = self._footer_cache.get(signature)
            if cached is not None:
                return list(cached)
            env = dict(self._footer_env)
        block = _footer_bar(
            self.style,
            pending=0,
            state=None,
            elapsed_s=None,
            used_tokens=None,
            input_tokens=None,
            output_tokens=None,
            branch=branch,
            with_context=True,
            width=width,
            env=env,
            mode=mode,
            # 固定 Footer 只有 3 行（状态 / 模型 / 环境）：cwd 已在 Header，
            # 这里不重复占一行，否则环境行会被裁掉。
            cwd="",
        )
        lines = block.splitlines()
        tail = lines[1:] if lines else []
        with self._footer_lock:
            self._footer_cache = {signature: tail}
        return list(tail)

    # -- 重绘 -------------------------------------------------------------
    @property
    def handle(self) -> Any:
        """绑定的 Application 句柄（主线程用）。"""
        return self._handle

    def attach(self, handle: Any, loop: Any = None) -> None:
        """绑定 Application 句柄与事件循环（在 Application 内调时抓 loop）。"""
        self._handle = handle
        self._main_thread = threading.current_thread()
        if loop is not None:
            self._loop = loop

    def refresh(self) -> None:
        """请求重绘。

        主线程直接 ``invalidate``；工作线程必须走
        ``loop.call_soon_threadsafe(invalidate)``（SPEC 3.5 / REVIEW 7.5：
        工作线程不得直接改 PT 控件或直接调 ``app.invalidate()``）。
        """
        handle = self._handle
        if handle is None:
            return
        main = self._main_thread
        loop = self._loop
        if (
            loop is not None
            and main is not None
            and threading.current_thread() is not main
        ):
            try:
                loop.call_soon_threadsafe(handle.invalidate)
                return
            except RuntimeError:  # 事件循环已关闭：退化为直接重绘（收尾阶段）
                logger.debug("事件循环已关闭，直接重绘一次")
        handle.invalidate()

    # -- 提交处理 ---------------------------------------------------------
    def on_submit(self, text: str, handle: Any = None) -> None:
        """Application 的 Enter 回调：一条输入 → 命令或一轮对话。"""
        if handle is not None:
            self.attach(handle, _current_event_loop())
        body = (text or "").strip()
        if not body:
            self.refresh()
            return
        if body.lower() in EXIT_COMMANDS:
            self.exit()
            return
        parsed = command_module.parse_command(body)
        if parsed is not None:
            name, args = parsed
            self.run_command(name, args)
            return
        if self.threaded:
            self.start_turn(body)
        else:
            self.run_turn(body)

    def exit(self) -> None:
        """退出 Application（``/exit``、Ctrl+D 语义）。"""
        self.close_background_listener()
        handle = self._handle
        if handle is not None:
            handle.exit()

    # -- W4 阶段 V：多会话切换 / 后台任务完成回调 --------------------------
    def _on_session_switch(self, chat: Any) -> None:
        """``/session new|switch`` 后换成该会话的 Transcript 并重算 Footer。"""
        try:
            self.transcript = self.manager.transcript_for(chat)
        except Exception as exc:  # noqa: BLE001 - 换 Transcript 失败时保留原消息
            logger.warning("切换会话 Transcript 失败：%s", exc)
        screen = self.screen
        if screen is not None:
            # 全屏渲染层持有 Transcript 引用，换会话必须同步，否则 Chat 不刷新。
            try:
                screen.transcript = self.transcript
                if hasattr(screen, "_rows_key"):
                    screen._rows_key = None  # noqa: SLF001 - 作废行缓存
            except Exception as exc:  # noqa: BLE001 - 渲染层不可写时只记日志
                logger.debug("同步渲染层 Transcript 失败：%s", exc)
        self.pending = _pending_todo_count()
        self._refresh_footer_env(force=True)
        self.refresh()

    def _on_background_task(self, task: Any) -> None:
        """后台任务完成：会话里插一条 system 消息 + 弹桌面通知（工作线程上调用）。"""
        from .messages import Message

        text = _task_completion_text(task)
        try:
            self.transcript.append(Message(role="system", text=text))
        except Exception as exc:  # noqa: BLE001 - 消息插入失败不影响任务
            logger.warning("插入后台任务完成消息失败：%s", exc)
        _notify_task_done(task)
        self.refresh()

    def attach_background_listener(self) -> Any:
        """把本界面的完成回调挂到后台任务管理器（幂等）。"""
        manager = _tasks_manager()
        if manager is None:
            return None
        manager.add_listener(self._on_background_task)
        return manager

    def close_background_listener(self) -> None:
        """摘掉本界面的完成回调（退出前调用，避免回调打到已销毁的控件）。"""
        manager = _tasks_manager()
        if manager is None:
            return
        manager.remove_listener(self._on_background_task)

    # -- 线程入口（L2.3）--------------------------------------------------
    def start_turn(self, text: str) -> threading.Thread:
        """把一轮对话交给工作线程（不阻塞输入；并发请求串行化在 _turn_lock）。"""
        thread = threading.Thread(
            target=self.run_turn,
            args=(text,),
            name="l2-turn",
            daemon=True,
        )
        self._threads.append(thread)
        thread.start()
        return thread

    def wait_for_turns(self, timeout: float | None = 30.0) -> None:
        """等所有工作线程结束（测试与退出前收尾）。"""
        for thread in list(self._threads):
            thread.join(timeout)
        self._threads = [thread for thread in self._threads if thread.is_alive()]

    def run_command(self, name: str, args: Any) -> Any:
        """执行斜杠命令：输出进 Chat，``/clear`` 重置消息与指标。"""
        from .messages import Message, welcome_messages

        outcome = command_module.dispatch(name, args, self.ctx)
        if outcome.session_cleared:
            self.transcript.clear()
            self.transcript.extend(welcome_messages())
            self.input_tokens = None
            self.output_tokens = None
            self.session_total = None
            # W5：/clear 重置会话，费用累计也清零。
            self.session_cost = None
            self.state = None
            self.elapsed_s = None
            _reset_metrics()
        output = getattr(outcome, "output", "") or ""
        if output:
            self.transcript.append(Message(role="system", text=str(output)))
        self.pending = _pending_todo_count()
        # 命令可能改模型/权限/待办：重算 Footer 环境段（/model、/clear 等）。
        self._refresh_footer_env(force=True)
        self.refresh()
        if outcome.exit_requested:
            self.exit()
        return outcome

    def run_turn(self, text: str) -> str | None:
        """跑一轮对话：用户消息 → 流式助手消息 → 工具消息（L2.4）。

        并发保护：整轮串行在 ``_turn_lock`` 内 —— 内核的工具观察者是进程级全局
        （``agent.graph.set_tool_observer``），同时跑两轮会互相覆盖；串行也是
        UI 上“先来先答”的语义。锁在外层，保证消息顺序稳定。
        """
        # L7：达到用量上限时在对话入口返回可读提示，不发起模型请求。
        try:
            from agent import usage_limits

            blocked = usage_limits.check_before_chat()
        except Exception:  # noqa: BLE001 - 用量检查失败不阻断入口
            blocked = None
        if blocked:
            from .messages import Message

            self.transcript.append(Message(role="system", text=blocked))
            self.refresh()
            return blocked
        with self._turn_lock:
            return self._run_turn_locked(text)

    def _run_turn_locked(self, text: str) -> str | None:
        """已拿锁的一轮实现（工作线程执行；流式回调也在这个线程上）。"""
        from .messages import Message

        model = _current_model()
        provider, _, model_name = str(model or "").partition("/")
        self.transcript.append(
            Message(
                role="user",
                text=text,
                copy_text=text,
                model=model_name or model,
                provider=provider if model_name else "",
            )
        )
        # 流式占位：先建空助手消息，chunk 到达时在它身上追加（state=pending）。
        # ``thinking_level`` 来自 Settings（空串 → None）：渲染端据此选级别色，
        # ``off``/``SHOW_THINKING=0`` 只留「…thinking…」摘要。
        assistant = Message(
            role="assistant",
            text="",
            state="pending",
            streaming=True,
            model=model_name or model,
            provider=provider if model_name else "",
            thinking_level=_thinking_level(),
        )
        self.transcript.append(assistant)
        self._stream_lock = threading.Lock()
        self._stream_text = ""
        self._reasoning_text = ""
        self._ttft_s: float | None = None
        self._tool_rows.clear()
        self._request_started = time.perf_counter()
        self.state = "⠋ working"
        self.busy = True
        self.elapsed_s = None
        self.refresh()

        before = _usage_snapshot()
        started = time.monotonic()
        try:
            reply = _run_round(
                text,
                self.session,
                self.style,
                observer=self._tool_observer(),
                callbacks=self._stream_callbacks(assistant.id),
                approval_handler=_terminal_approval_handler,
            )
        except ImportError as exc:
            logger.error("内核加载失败（缺少依赖）：%s", exc, exc_info=True)
            self._fail(
                "内核加载失败：缺少依赖，请先执行 pip install -r requirements.txt。",
                discard=assistant.id,
            )
            return None
        except KeyboardInterrupt:
            # Ctrl+C（全屏里是退出 Application）：收尾 busy 后原样向上抛。
            self._converge_stream(assistant.id, "已中断。")
            raise
        except Exception as exc:  # noqa: BLE001 - 单轮异常不拆掉界面
            logger.error("单轮处理异常：%s", exc, exc_info=True)
            self._fail("这一轮处理失败，已跳过，可以继续输入。", discard=assistant.id)
            return None
        finally:
            self.busy = False

        elapsed = max(0.0, time.monotonic() - started)
        after = _usage_snapshot()
        input_tokens, output_tokens = _usage_pair(before, after)
        self.input_tokens, self.output_tokens = input_tokens, output_tokens
        self.session_total = _session_total(after)
        # W5：按模型单价估算本轮费用并累计到会话（估算，非 Magpie 账单）。
        self.session_cost = _add_cost(
            self.session_cost, _estimate_round_cost(input_tokens, output_tokens)
        )
        self.elapsed_s = elapsed
        failed = _is_failure_reply(reply)
        self.state = "✗ error" if failed else "✓ done"
        usage = {
            "input": input_tokens,
            "output": output_tokens,
            "duration_s": elapsed,
        }
        metrics = _last_metrics()
        if isinstance(metrics.get("tps"), (int, float)):
            usage["tps"] = metrics.get("tps")
        # TTFT 只采信真实首块时刻（流式）；非流式/整段兜底留空，不伪造。
        if self._ttft_s is not None:
            usage["ttft_s"] = self._ttft_s
        elif isinstance(metrics.get("ttft_s"), (int, float)):
            usage["ttft_s"] = metrics.get("ttft_s")
        # 用最终回复覆盖 chunk 累积（backend 契约：join(chunks) == message.content，
        # 覆盖而不是再追加一份，避免重复渲染）。
        self.transcript.update(
            assistant.id,
            text=reply,
            copy_text=reply,
            state="error" if failed else "done",
            streaming=False,
            usage=usage,
            error=None if not failed else reply,
        )
        self._close_tool_rows()
        self.pending = _pending_todo_count()
        # L2.5：一轮结束后重算 Footer 环境快照（带 TTL，扫描/探测不在渲染帧里跑）。
        self._refresh_footer_env()
        self.refresh()
        return reply

    # -- 流式回调（L2.4）---------------------------------------------------
    def _stream_callbacks(self, message_id: str) -> Any:
        """构造 ``llm.StreamCallbacks``：chunk / 首块 / 工具状态 / 推理 → 消息模型。

        回调在工作线程上触发，只改锁保护的 Transcript / 状态快照，
        刷新统一走 :meth:`refresh`（内部转 ``call_soon_threadsafe``）。
        ``on_reasoning`` 是 W2-B 新增的推理增量回调：文本累加进
        ``Message.thinking``，是否展示原文由渲染端按
        ``SHOW_THINKING``/``thinking_level`` 决定（这里只负责存）。
        """
        from agent import llm

        def on_chunk(text: str) -> None:
            chunk = str(text or "")
            if not chunk:
                return
            with self._stream_lock:
                self._stream_text += chunk
                current = self._stream_text
            self.transcript.update(message_id, text=current, streaming=True)
            self.refresh()

        def on_reasoning(text: str) -> None:
            """推理增量：拼进 ``Message.thinking``（无数据时消息上保持空串）。"""
            chunk = str(text or "")
            if not chunk:
                return
            with self._stream_lock:
                self._reasoning_text += chunk
                current = self._reasoning_text
            self.transcript.update(message_id, thinking=current)
            self.refresh()

        def on_first_content(ts: float) -> None:
            # 只认第一次（工具后的第二轮请求会再次触发，TTFT 不重置）。
            if self._ttft_s is not None:
                return
            try:
                self._ttft_s = max(0.0, float(ts) - self._request_started)
            except (TypeError, ValueError):  # pragma: no cover - 后端契约外输入
                return

        def on_tool_state(name: str, state: str) -> None:
            self._tool_state(str(name or ""), str(state or ""))

        return llm.StreamCallbacks(
            on_chunk=on_chunk,
            on_first_content=on_first_content,
            on_tool_state=on_tool_state,
            on_reasoning=on_reasoning,
        )

    def _tool_state(self, name: str, state: str) -> None:
        """工具状态迁移：requested→pending 行，ok/error→终态，end→收尾。"""
        from .messages import Message

        if not name:
            return
        message_id = self._tool_rows.get(name)
        if state == "requested":
            if message_id is not None:
                current = self._find(message_id)
                if current is not None and current.state == "pending":
                    return
            message = Message(
                role="tool",
                tool_name=name,
                state="pending",
                tool_calls=[{"name": name, "state": "pending"}],
            )
            self.transcript.append(message)
            self._tool_rows[name] = message.id
            self.refresh()
            return
        if message_id is None:
            # 只收到 start/ok/end（没经过 requested）：补一行，避免丢事件。
            message = Message(
                role="tool",
                tool_name=name,
                state="pending",
                tool_calls=[{"name": name, "state": "pending"}],
            )
            self.transcript.append(message)
            message_id = message.id
            self._tool_rows[name] = message_id
        if state == "start":
            self.refresh()
            return
        if state in ("ok", "error"):
            self.transcript.update(
                message_id,
                state="done" if state == "ok" else "error",
            )
            self.refresh()
            return
        if state == "end":
            # 兜底收敛：只收到 requested 没等到 start/ok/error 时也要关掉这一行。
            current = self._find(message_id)
            if current is not None and current.state == "pending":
                self.transcript.update(message_id, state="done")
            self._tool_rows.pop(name, None)
            self.refresh()

    def _close_tool_rows(self) -> None:
        """整轮收尾：把还挂着的工具行收敛（异常/截断时不会永远转圈）。"""
        for name, message_id in list(self._tool_rows.items()):
            current = self._find(message_id)
            if current is not None and current.state == "pending":
                self.transcript.update(message_id, state="done")
            self._tool_rows.pop(name, None)

    def _find(self, message_id: str) -> Any:
        """按 id 从快照里找消息（只读，不持有写句柄）。"""
        for message in self.transcript.snapshot():
            if message.id == message_id:
                return message
        return None

    def _converge_stream(self, message_id: str, note: str) -> None:
        """中途中断：把助手消息的流式占位收敛掉（不再転圈）。"""
        with self._stream_lock:
            current = self._stream_text
        self.transcript.update(
            message_id,
            text=(current + ("\n" if current else "") + note),
            streaming=False,
            state="error",
            error=note,
        )
        self._close_tool_rows()
        self.refresh()

    # -- 内部 -------------------------------------------------------------
    def _fail(
        self,
        message: str,
        *,
        discard: str | None = None,
    ) -> None:
        """把失败信息作为错误态助手消息呈现（不抛、不退出）。

        ``discard`` 用于去掉流式占位消息，避免空助手消息留在对话里。
        """
        from .messages import Message

        self.busy = False
        self.state = "✗ error"
        if discard is not None:
            self.transcript.remove(discard)
        self.transcript.append(
            Message(role="assistant", text=message, state="error", error=message)
        )
        self._close_tool_rows()
        self.refresh()

    def _tool_observer(self) -> Any:
        """工具事件 → 追加/更新工具消息（单行摘要，不打断消息层级）。

        与 ``on_tool_state`` 共用 ``_tool_rows`` 映射：``requested`` 先建行，
        ``tool_start`` 只补参数（复用同一行），``tool_end`` 写结果与终态，
        确保一次工具调用只占一行。
        """
        from .messages import Message

        def observer(event: str, payload: dict[str, Any]) -> None:
            name = str(payload.get("name") or "")
            if event == "tool_start":
                call = {
                    "name": name,
                    "state": "pending",
                    "params": payload.get("params"),
                }
                message_id = self._tool_rows.get(name)
                if message_id is not None and self.transcript.update(
                    message_id, state="pending", tool_calls=[call]
                ) is not None:
                    self.refresh()
                    return
                message = Message(
                    role="tool", tool_name=name, state="pending", tool_calls=[call]
                )
                self.transcript.append(message)
                self._tool_rows[name] = message.id
                self.refresh()
                return
            if event != "tool_end":
                return
            result = payload.get("result")
            state = "done"
            if isinstance(result, dict) and not result.get("ok", True):
                state = "error"
            call = {"name": name, "state": state, "result": result}
            message_id = self._tool_rows.get(name)
            if message_id is not None and self.transcript.update(
                message_id, state=state, tool_calls=[call]
            ) is not None:
                self.refresh()
                return
            self.transcript.append(
                Message(role="tool", tool_name=name, state=state, tool_calls=[call])
            )
            self.refresh()

        return observer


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
        # L2.6：独立性能条已移除（TTFT/TPS/耗时不再单独打印一行）。
        # 性能字段归入固定 Footer（L2.5：状态行有本轮耗时与 token，上下文占用
        # 带进度块与百分比）；TTFT/TPS 仅保留在消息模型的 usage 里（不落屏），
        # 需要时由后续 UI 步骤决定是否展示。旧 render_perf_strip() 保留给
        # L1 快照/单价，交互路径无引用、不再调用。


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
