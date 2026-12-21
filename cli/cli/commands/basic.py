"""基础命令：帮助、计划模式、模型、配置、凭据与用量。"""

from __future__ import annotations

import getpass
import math
from typing import Any

from agent import config
from agent import secrets as secret_store

from .base import (
    COMMAND_HELP,
    DESKTOP_SECRET_DELETE_MESSAGE,
    DESKTOP_SECRET_SET_MESSAGE,
    PLAN_APPLY_MESSAGE,
    PLAN_ENTERED_MESSAGE,
    PROVIDER_UNAVAILABLE_MESSAGE,
    SESSION_MODES,
    SESSION_MODE_NORMAL,
    SESSION_MODE_PLAN,
    _FALLBACK_MODE,
    CommandContext,
    CommandOutcome,
    _error_text,
    _SECRET_USAGE,
    first_run_hint,
    logger,
    mask_key,
    provider,
)


def cmd_help(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/help：列出全部斜杠命令及说明。"""
    lines = ["可用命令："]
    for name, description in COMMAND_HELP:
        lines.append(f"  /{name:<7} {description}")
    return CommandOutcome(output="\n".join(lines))


def current_session_mode(ctx: CommandContext | None = None) -> str:
    """返回当前会话模式：``normal`` 或 ``plan``。

    优先读 ``ctx.session.mode``（REPL 会话级状态）；没有可用 Session 时
    退回进程级记录（一次性命令 / 自检脚本）。非法值按 ``normal`` 处理。

    参数：ctx 为命令上下文（可为 None）。
    返回：``normal`` 或 ``plan``。
    """
    session = getattr(ctx, "session", None)
    mode = getattr(session, "mode", None)
    if isinstance(mode, str) and mode.strip().lower() in SESSION_MODES:
        return mode.strip().lower()
    return _FALLBACK_MODE


def _write_session_mode(ctx: CommandContext | None, mode: str) -> str:
    """写入会话模式（同时更新进程级回退值），返回归一化后的模式。"""
    global _FALLBACK_MODE
    value = mode if mode in SESSION_MODES else SESSION_MODE_NORMAL
    _FALLBACK_MODE = value
    session = getattr(ctx, "session", None)
    if session is not None:
        try:
            session.mode = value
        except Exception as exc:  # noqa: BLE001 - 只读/自定义 Session 降级到回退值
            logger.debug("会话不支持设置 mode，已使用进程级回退值：%s", exc)
    return value


def cmd_plan(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/plan：进入计划模式（只读规划，写文件与执行命令被禁用）。"""
    _write_session_mode(ctx, SESSION_MODE_PLAN)
    return CommandOutcome(output=PLAN_ENTERED_MESSAGE)


def cmd_apply(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/apply：退出计划模式，恢复写文件与执行命令（仍受权限模式约束）。"""
    if current_session_mode(ctx) == SESSION_MODE_NORMAL:
        # 本来就在普通模式：不报错，只回显当前状态。
        return CommandOutcome(output="当前不在计划模式，无需 /apply。")
    _write_session_mode(ctx, SESSION_MODE_NORMAL)
    return CommandOutcome(output=PLAN_APPLY_MESSAGE)


def cmd_models(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/models：拉取网关模型列表并展示。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    try:
        models = provider.list_models()
    except Exception as exc:  # noqa: BLE001 - 网关异常转可读提示
        return CommandOutcome(output=f"模型网关暂不可用：{_error_text(exc)}")
    if not models:
        return CommandOutcome(output="网关当前没有返回可用模型。")
    lines = [f"可用模型（{len(models)} 个）："]
    lines.extend(f"  {name}" for name in models)
    return CommandOutcome(output="\n".join(lines))


def cmd_model(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/model [模型名]：显示当前模型，或切换当前会话模型。"""
    session = getattr(ctx, "session", None)
    get_session_model = getattr(session, "current_model", None)
    set_session_model = getattr(session, "set_model", None)
    get_session_model = get_session_model if callable(get_session_model) else None
    set_session_model = set_session_model if callable(set_session_model) else None
    if provider is None and set_session_model is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)

    if not args:
        if get_session_model is not None:
            try:
                active = get_session_model()
            except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
                active = None
            active = str(active or "").strip() or None
        elif provider is not None:
            try:
                active = provider.get_active_model()
            except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
                active = None
        else:
            active = None
        if active:
            return CommandOutcome(output=f"当前模型：{active}（来源：会话切换）")
        if provider is None:
            return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
        try:
            current = provider.resolve_model()
        except Exception as exc:  # noqa: BLE001 - 未配置模型时给可读提示
            return CommandOutcome(output=f"尚未配置模型：{_error_text(exc)}")
        return CommandOutcome(output=f"当前模型：{current}（来源：默认配置）")

    if set_session_model is not None:
        # R11：桌面端会话模型写回 daemon 的会话记录，不动进程级 active_model。
        try:
            set_session_model(args)
        except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
            return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")
    else:
        if provider is None:
            return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
        try:
            provider.set_active_model(args)
        except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
            return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")

        # W4 阶段 V：会话模型属于当前会话，切走再切回来要还在（非默认会话落盘）。
        try:
            from .. import sessions as sessions_module

            sessions_module.get_manager().save_active_model(args)
        except Exception as exc:  # noqa: BLE001 - 同步失败不影响切换结果
            logger.debug("同步会话模型失败：%s", exc)

    # 规格 4.4：允许切换到列表外的模型，但给出提示。
    hint = ""
    if provider is not None:
        try:
            models = provider.list_models()
        except Exception:  # noqa: BLE001 - 列表拉取失败不影响切换结果
            models = None
        if models is not None and args not in models:
            hint = "\n提示：该模型名未出现在当前列表中，仍已切换；网关若不支持会返回错误。"

    return CommandOutcome(output=f"已切换当前会话模型为：{args}{hint}")


def _meta_price(value: object) -> float | None:
    """模型单价：非数值 / 非正数返回 ``None``（不写 0，不编造默认值）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _price_text(price: float) -> str:
    """单价文本：``$0.66 / 1M tokens（$0.00000066 / token）``。"""
    per_token = f"{price:.10f}".rstrip("0")
    if not per_token or per_token == "0":
        per_token = "0"
    return f"${price * 1_000_000:.2f} / 1M tokens（${per_token} / token）"


def _model_meta_lines(model: str) -> list[str]:
    """``/config`` 的模型元数据行：上下文窗口 + 单价（取不到显示「未知」）。

    元数据来自 ``agent.provider.get_model_info()``（网关 ``GET /v1/models``）：
    上下文窗口与单价都可能缺失，缺失一律显示「未知」，不编造数字。
    惰性导入 + 函数内 try/except：网关不可用时只降级这两行，不影响命令本身。

    参数：model 为当前会话模型 / 默认模型名。
    返回：两行展示文本（``模型上下文窗口`` 与 ``模型单价``）。
    """
    name = str(model or "").strip()
    info: Any = None
    if name:
        try:
            from agent.provider import get_model_info

            info = get_model_info(name)
        except Exception as exc:  # noqa: BLE001 - 元数据取不到按未知处理
            logger.debug("读取模型元数据失败（按未知处理）：%s", exc)
            info = None

    if not isinstance(info, dict):
        return ["  模型上下文窗口：未知", "  模型单价：未知"]

    window = info.get("context_window")
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        window_text = f"{window:,} tokens"
    else:
        window_text = "未知"

    prompt_price = _meta_price(info.get("prompt_price"))
    completion_price = _meta_price(info.get("completion_price"))
    if prompt_price is None and completion_price is None:
        price_text = "未知"
    else:
        parts: list[str] = []
        if prompt_price is not None:
            parts.append(f"输入 {_price_text(prompt_price)}")
        if completion_price is not None:
            parts.append(f"输出 {_price_text(completion_price)}")
        price_text = " · ".join(parts)

    return [
        f"  模型上下文窗口：{window_text}",
        f"  模型单价：{price_text}",
    ]


def cmd_config(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/config：展示运行配置（敏感值掩码）。"""
    settings = config.get_settings()

    active = None
    if provider is not None:
        try:
            active = provider.get_active_model()
        except Exception:  # noqa: BLE001 - 读取失败按未切换处理
            active = None

    default_model = settings.default_model or settings.model or "未配置"
    if active:
        session_model = f"{active}（会话切换）"
    else:
        session_model = f"{default_model}（默认）"

    # W5：当前模型的上下文窗口与单价（网关元数据；取不到显示「未知」）。
    meta_lines = _model_meta_lines(
        active or (settings.default_model or settings.model or "")
    )

    lines = [
        "运行配置：",
        f"  网关地址：{settings.magpie_base_url}",
        f"  API Key：{mask_key(settings.magpie_api_key)}",
        f"  当前会话模型：{session_model}",
        f"  默认模型：{default_model}",
        *meta_lines,
        f"  日志级别：{settings.log_level}",
        f"  数据目录：{settings.data_dir}",
        f"  历史上限：{settings.history_limit}",
    ]
    hint = first_run_hint()
    if hint:
        lines.append(hint)
    return CommandOutcome(output="\n".join(lines))


def _safe_int(value: object) -> int:
    """安全取整数：非数值/异常一律按 0 处理（面板计数不因脏数据报错）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _flatten(text: object) -> str:
    """把异常/多行文本压成单行，保证错误提示一行可读。"""
    return " ".join(str(text).split())


def _fmt_count(value: object) -> str:
    """整数千分位；None 或非数值返回 ``-``（不编造数字）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    return f"{int(value):,}"


def _fmt_cost(value: object) -> str:
    """费用格式化：去除多余零；无法解析返回空串（调用方据此省略）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return ""
    text = f"{number:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _fmt_time(value: object) -> str:
    """ISO 时间 → ``YYYY-MM-DD HH:MM:SS``；缺失返回 ``-``。"""
    text = str(value or "").strip()
    if not text:
        return "-"
    if "T" in text:
        date, _, rest = text.partition("T")
        return f"{date} {rest[:8]}".strip()
    return text


def _fmt_duration(value: object) -> str:
    """耗时毫秒 → ``x.xs`` / ``Nms``；缺失返回 ``-``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    ms = int(value)
    return f"{ms / 1000:.1f}s" if ms >= 1000 else f"{ms}ms"


def _usage_summary(period: str) -> CommandOutcome:
    """拉取并格式化用量汇总（费用有值才显示，None 省略）。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    try:
        summary = provider.get_usage_summary(period)
    except Exception as exc:  # noqa: BLE001 - 网关异常转单行提示
        return CommandOutcome(output=f"/usage 失败：{_flatten(_error_text(exc))}")

    agent = summary.get("agent") or "(未配置)"
    used_period = summary.get("period") or period
    header = f"用量汇总（period={used_period} · agent={agent}）："

    fields = ("calls", "input", "output", "cache_read", "cache_write", "cost", "errors")
    if not any(summary.get(name) is not None for name in fields):
        return CommandOutcome(output=f"{header}\n  暂无用量数据（网关未返回数值）。")

    lines = [header]
    field_lines = (
        ("请求次数", "calls"),
        ("输入 token", "input"),
        ("输出 token", "output"),
        ("缓存读 token", "cache_read"),
        ("缓存写 token", "cache_write"),
        ("错误", "errors"),
    )
    for label, key in field_lines:
        value = summary.get(key)
        if value is not None:
            lines.append(f"  {label}：{_fmt_count(value)}")
    cost = _fmt_cost(summary.get("cost"))
    if cost:
        lines.append(f"  费用：{cost}")
    if summary.get("since"):
        lines.append(f"  统计起点：{_fmt_time(summary['since'])}")
    if summary.get("scope") == "gateway":
        lines.append("  注意：网关未提供按 Agent 分项，以上为全网关汇总。")
    return CommandOutcome(output="\n".join(lines))


def _usage_requests(tokens_list: list[str]) -> CommandOutcome:
    """拉取并格式化最近 n 条请求记录（默认 5，上限 200）。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    limit = 5
    if tokens_list:
        raw = tokens_list[0]
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            return CommandOutcome(output=f"/usage requests 的参数必须是数字：{raw}")
        limit = max(1, min(200, limit))

    try:
        data = provider.get_usage_requests(limit=limit)
    except Exception as exc:  # noqa: BLE001 - 网关异常转单行提示
        return CommandOutcome(output=f"/usage requests 失败：{_flatten(_error_text(exc))}")

    records = data.get("records") or []
    agent = data.get("agent") or "(未配置)"
    used_period = data.get("period") or "30d"
    total = data.get("total")
    if not records:
        return CommandOutcome(
            output=f"最近请求（period={used_period} · agent={agent}）：暂无记录。"
        )

    total_text = _fmt_count(total) if total is not None else "?"
    lines = [
        f"最近请求（period={used_period} · agent={agent} · 共 {total_text} 条）：",
        "  时间                模型                            状态  输入/输出      耗时",
    ]
    for row in records:
        ts = _fmt_time(row.get("time"))
        model = str(row.get("model") or "-")[:30]
        status = row.get("status")
        status_text = str(status) if status is not None else "-"
        io_text = f"{_fmt_count(row.get('input'))}/{_fmt_count(row.get('output'))}"
        duration = _fmt_duration(row.get("duration_ms"))
        lines.append(f"  {ts:<19} {model:<30} {status_text:<5} {io_text:<13} {duration}")
    return CommandOutcome(output="\n".join(lines))


def cmd_secret(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/secret：系统凭据库管理（set / list / delete）。

    - ``/secret set <名称>``：用 getpass 不回显读取凭据值并存入 keyring；
    - ``/secret list``：只列出已保存的名称，不输出任何凭据值；
    - ``/secret delete <名称>``：二次确认后删除。
    """
    parts = (args or "").strip().split(maxsplit=1)
    if not parts:
        return CommandOutcome(output=_SECRET_USAGE)
    sub = parts[0].lower()
    name = parts[1].strip() if len(parts) > 1 else ""

    if sub == "list":
        names = secret_store.list_secret_names()
        if not names:
            return CommandOutcome(output="凭据库中暂无已保存的凭据名称。")
        lines = ["已保存的凭据（仅名称）："] + [f"  {item}" for item in names]
        return CommandOutcome(output="\n".join(lines))

    if sub == "set":
        if not name:
            return CommandOutcome(output=_SECRET_USAGE)
        if getattr(ctx, "surface", "cli") != "cli":
            # R11：桌面端绝不在 daemon 进程里调用 getpass（无控制台会挂起）。
            return CommandOutcome(output=DESKTOP_SECRET_SET_MESSAGE)
        try:
            value = getpass.getpass(f"请输入 {name} 的凭据值（不回显）：")
        except (EOFError, KeyboardInterrupt):
            return CommandOutcome(output="已取消。")
        if not value:
            return CommandOutcome(output="凭据值不能为空，未保存。")
        if not secret_store.set_secret(name, value):
            return CommandOutcome(output="保存失败：系统凭据库不可用。")
        return CommandOutcome(
            output=f"已保存凭据：{name}（值不会显示；在 .env 中用 secret://{name} 引用）"
        )

    if sub == "delete":
        if not name:
            return CommandOutcome(output=_SECRET_USAGE)
        if getattr(ctx, "surface", "cli") != "cli":
            return CommandOutcome(output=DESKTOP_SECRET_DELETE_MESSAGE)
        try:
            answer = input(f"确认删除凭据 {name}？[y/N] ")
        except (EOFError, KeyboardInterrupt):
            return CommandOutcome(output="已取消。")
        if answer.strip().lower() not in {"y", "yes", "是", "确认"}:
            return CommandOutcome(output="已取消，未删除。")
        if not secret_store.delete_secret(name):
            return CommandOutcome(output="删除失败：凭据不存在或系统凭据库不可用。")
        return CommandOutcome(output=f"已删除凭据：{name}")

    return CommandOutcome(output=_SECRET_USAGE)


def cmd_doctor(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/doctor：只读安全体检，打印 security 一节（状态、为什么、怎么改）。"""
    from agent import diagnostics as agent_diagnostics

    settings = config.get_settings()
    data_dir = getattr(ctx, "data_dir", None) or settings.data_dir
    items = agent_diagnostics.collect_security_checks(
        data_dir=data_dir,
        settings=settings,
    )
    warn_count = sum(1 for item in items if item.get("status") == "warn")
    lines = ["安全体检（只读，不会修改任何设置）："]
    for item in items:
        label = "注意" if item.get("status") == "warn" else "正常"
        title = item.get("title") or item.get("id") or ""
        lines.append(f"[{label}] {title}：{item.get('summary', '')}")
        lines.append(f"  为什么：{item.get('why', '')}")
        lines.append(f"  怎么改：{item.get('howToFix', '')}")
    lines.append(f"共 {len(items)} 项，其中 {warn_count} 项注意。")
    return CommandOutcome(output="\n".join(lines))


def cmd_usage(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """`/usage [period]` 或 `/usage requests [n]`：读取本 Agent 的用量。"""
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)
    parts = (args or "").split()
    if parts and parts[0].lower() == "requests":
        return _usage_requests(parts[1:])
    default_period = getattr(provider, "DEFAULT_USAGE_PERIOD", "30d")
    period = parts[0] if parts else default_period
    return _usage_summary(period)
