"""CLI 控制台辅助：输入模式、渲染签名兼容、行读取器与常量（从 app 拆出）。"""

from __future__ import annotations

import inspect
import os
import sys
from typing import Any

from agent.logging_setup import get_logger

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

# ---------------------------------------------------------------------------
# 输入框（规格 UI-replica-v3 8.1）
# ---------------------------------------------------------------------------
# TTY 下输入框由 prompt_toolkit 真实控件绘制（见 cli/completion.py 的
# build_prompt_application）：圆角边框里就是输入行，补全菜单贴在输入框下方，
# 底部工具栏与输入框属于同一个 Application。这里不再预打印静态框。
EDITOR_PLACEHOLDER = "输入消息，/help 查看命令"

