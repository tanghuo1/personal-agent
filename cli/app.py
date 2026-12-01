"""CLI 应用层：交互循环、一次性命令模式、异常兜底（规格 3.1 / 3.2 / 3.4 / 3.6）。

职责边界：
- 本模块管循环、一次性模式与异常捕获，并调用内核 ``run_agent``；
- 斜杠命令交给 :mod:`cli.commands`；
- 格式化与颜色交给 :mod:`cli.render`；
- 本模块不直接读写任何记忆 JSON 文件，也不自己调用模型。
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent import config
from agent.logging_setup import get_logger, setup_logging

from . import commands as command_module
from .render import (
    Style,
    debug_enabled,
    error_line,
    render_splash,
    render_status_bar,
    render_welcome_panel,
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
    """REPL 行读取器：TTY 下走 prompt_toolkit，其余情况退回裸 ``input()``。

    prompt_toolkit 初始化或读取失败（Windows 控制台兼容问题等）时打 WARNING 并
    永久降级到 ``input()``，不打断 REPL。
    """

    def __init__(self) -> None:
        self._session: Any = None
        self.prompt_toolkit_active = False
        if _interactive_input_enabled():
            self._enable_prompt_toolkit()

    def _enable_prompt_toolkit(self) -> None:
        try:
            from .completion import build_prompt_session

            self._session = build_prompt_session()
        except Exception as exc:  # noqa: BLE001 - 任何初始化失败都降级而非崩溃
            logger.warning("prompt_toolkit 初始化失败，已降级为裸 input()：%s", exc)
            self._session = None
            self.prompt_toolkit_active = False
            return
        self.prompt_toolkit_active = True
        logger.debug("REPL 输入使用 prompt_toolkit（含斜杠命令补全）")

    def read(self, prompt_text: str = "你：") -> str:
        """读取一行输入；异常语义与 ``input()`` 一致（EOFError / KeyboardInterrupt）。"""
        if self._session is not None:
            try:
                return self._session.prompt(prompt_text)
            except (EOFError, KeyboardInterrupt):
                raise
            except Exception as exc:  # noqa: BLE001 - 读取失败降级，不打断循环
                logger.warning("prompt_toolkit 读取输入失败，已降级为裸 input()：%s", exc)
                self._session = None
                self.prompt_toolkit_active = False
        return input(prompt_text)


def run_agent(user_input: str, *, history: list[dict[str, Any]] | None = None) -> str:
    """调用内核处理一轮输入，返回回复文本。

    参数：
        user_input 为本轮用户输入；
        history 为可选的会话上下文覆盖（``/clear`` 后由 CLI 传入会话内消息）。
    """
    # 延迟导入内核：避免缺少 langgraph 等依赖时导入阶段就失败。
    from agent.graph import run_agent as kernel_run_agent

    return kernel_run_agent(user_input, history=history)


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
    """

    def __init__(self, history_limit: int) -> None:
        self.history_limit = max(1, int(history_limit))
        self.messages: list[dict[str, Any]] = []
        self.cleared = False
        # 已完成的对话轮数（F3 面板展示用；不持久化）。
        self.turns = 0

    def clear(self) -> None:
        """清空当前会话上下文（内存中的对话消息）。"""
        self.messages = []
        self.cleared = True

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


def _usage_delta(before: dict[str, int], after: dict[str, int]) -> int | None:
    """本轮 token = 会话累计差值；无非零差值返回 ``None``（不展示）。"""
    try:
        delta = int(after.get("total") or 0) - int(before.get("total") or 0)
    except (TypeError, ValueError):
        return None
    return delta if delta > 0 else None


def _status_line(
    style: Style,
    *,
    round_tokens: int | None = None,
    session_tokens: int | None = None,
) -> str:
    """生成底部状态栏文本。

    本轮/会话 token 来自 :func:`agent.llm.get_session_usage`（网关返回 usage 后
    才有数据），无数据时传 ``None`` 自动省略，不伪造数字；git 分支由状态栏自动探测。
    """
    return render_status_bar(
        _current_model(),
        Path.cwd(),
        _pending_todo_count(),
        style,
        tokens=round_tokens,
        session_tokens=session_tokens,
    )


def _gateway_notice(settings: config.Settings) -> str | None:
    """探测网关是否可连：主动拒绝时返回提示，其余情况不臆断。

    仅做一次瞬时 TCP 连接（0.4s 超时）。超时/未知不报“离线”，
    交由具体命令在失败时给出可读提示，避免远端网关被误判。
    未连接时返回可读提示，正常/不确定时返回 ``None``。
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
    # 本机网关应瞬时连通或被拒绝；Windows 下关闭端口可能抛 TimeoutError，
    # 因此本机地址的任何连接失败都判为未连接；远端仅在明确拒绝时判为离线。
    is_local = host.lower() in {"127.0.0.1", "localhost", "::1"}
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return None
    except OSError as exc:  # 含 ConnectionRefusedError / TimeoutError
        if is_local or isinstance(exc, ConnectionRefusedError):
            return f"网关 {base} 未连接，请先启动 Magpie；其余命令仍可使用。"
        # 远端超时/未知：不臆断离线，交由具体命令在失败时给出可读提示。
        return None


def _startup_notice() -> str | None:
    """F3：启动面板的可读提示（网关未连接 / 模型未解析）。

    任何异常都转成提示文字，不向上抛堆栈。无问题时返回 ``None``。
    """
    settings = config.get_settings()
    notice = _gateway_notice(settings)
    if notice:
        return notice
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


def _run_round(text: str, session: Session, style: Style) -> str:
    """调用内核处理一轮输入，返回回复文本。

    工具调用过程通过内核的观察者回调实时展示。
    """
    from agent.graph import set_tool_observer

    previous = set_tool_observer(_tool_observer(style))
    try:
        override = session.history_override()
        # 只有 /clear 过才需要覆盖会话上下文；正常情况下按内核默认读取历史。
        if override is None:
            reply = run_agent(text)
        else:
            reply = run_agent(text, history=override)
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

    # 一次性模式不打印 splash，也不打印 footer：只处理输入并输出回复。
    session = Session(config.get_settings().history_limit)

    try:
        reply = _run_round(text, session, style)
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
    return 1 if _is_failure_reply(reply) else 0


def _run_repl(style: Style) -> int:
    """交互模式（REPL）。"""
    if not _is_configured():
        print(command_module.first_run_hint() or CONFIG_HELP)
        return 0

    session = Session(config.get_settings().history_limit)
    ctx = command_module.CommandContext(session=session, style=style)

    # F2/F3：仅在交互模式打印一次启动页与欢迎/命令面板。
    model = _current_model()
    cwd = Path.cwd()
    pending = _pending_todo_count()
    command_names = [name for name, _ in command_module.COMMAND_HELP]
    print(render_splash(model, cwd, pending, command_names, style))
    print(
        render_welcome_panel(
            model,
            cwd,
            pending,
            session.turns,
            command_module.COMMAND_HELP,
            _startup_notice(),
            style,
        )
    )

    reader = _LineReader()

    round_tokens: int | None = None
    session_tokens: int | None = None
    while True:
        print(
            _status_line(
                style,
                round_tokens=round_tokens,
                session_tokens=session_tokens,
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
                # /clear 已重置 llm 累计；同步清空本地展示变量。
                round_tokens = None
                session_tokens = None
            if outcome.exit_requested:
                return 0
            continue

        before = _usage_snapshot()
        try:
            reply = _run_round(text, session, style)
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

        after = _usage_snapshot()
        round_tokens = _usage_delta(before, after)
        session_tokens = int(after.get("total") or 0) or None
        print(reply_line(reply, style))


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
