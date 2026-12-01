"""斜杠命令实现（规格 3.3）。

每个命令一个处理函数，统一返回 :class:`CommandOutcome`：
- ``output``：需要打印的文本（多行用换行分隔）；
- ``exit_requested``：是否请求退出 CLI；
- ``session_cleared``：是否已清空当前会话上下文。

约定：
- 命令名小写匹配，参数取命令后的剩余文本并去除首尾空白；
- 记忆读写一律通过 ``agent.memory``，模型状态一律通过 ``agent.provider``，
  本模块不直接读写任何 JSON 文件；
- 网关不可用、模型列表拉取失败等异常一律转成可读提示，不向上抛出。
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any

from agent import config
from agent.logging_setup import get_logger

# v4 P1 #9/#10：技能目录与提示词模板。缺失时命令降级为可读提示，不崩启动。
try:
    from agent import skills
except Exception:  # noqa: BLE001 - 技能模块异常不应影响其它命令
    skills = None  # type: ignore[assignment]

try:  # provider 由 pi 并行提供；缺失时降级为可读提示，不崩溃。
    from agent import provider
except Exception:  # noqa: BLE001 - 缺少网关模块属于预期内的降级场景
    provider = None  # type: ignore[assignment]

logger = get_logger("cli.commands")


# 命令说明表：/help 直接展示，也用于校验命令名是否合法。
COMMAND_HELP: list[tuple[str, str]] = [
    ("help", "显示本帮助与全部命令列表"),
    ("models", "拉取并列出网关当前可用的模型 id"),
    ("model", "不带参数显示当前模型；带参数切换当前会话模型"),
    ("usage", "查看 token 用量汇总；/usage requests [n] 查看最近请求"),
    ("todos", "列出待办条目（id、内容、状态）"),
    ("memory", "查看偏好与记忆计数；/memory add|list|forget 管理事实记忆"),
    ("chat", "会话快照：/chat save <标签> 保存当前会话，/chat list 列出"),
    ("resume", "恢复会话快照：/resume <标签> 写回历史、待办与模型"),
    ("config", "展示网关、模型、日志级别、数据目录等运行配置"),
    ("skills", "列出可用技能；/skill:<名称> 载入该技能指令（一次性）"),
    ("prompts", "列出提示词模板（prompts/*.md 映射为 /模板名）"),
    ("clear", "清空当前会话上下文（保留 data/history.json）"),
    ("exit", "退出 CLI"),
]

UNKNOWN_COMMAND_MESSAGE = "未识别的命令，输入 /help 查看列表。"
PROVIDER_UNAVAILABLE_MESSAGE = "模型网关模块暂不可用，无法执行该命令。"
SKILLS_UNAVAILABLE_MESSAGE = "技能模块暂不可用，无法执行该命令。"

# 技能命令前缀：``/skill:<name>``；模板命令直接用文件名。
SKILL_COMMAND_PREFIX = "skill:"

# 统计历史条目数量时使用的上限（load_history 按 limit 截断）。
_HISTORY_COUNT_LIMIT = 1_000_000

# 子命令用法提示（非法/缺失参数时展示）。
_MEMORY_USAGE = "用法：/memory | /memory add <内容> | /memory list | /memory forget <id>"
_CHAT_USAGE = "用法：/chat save <标签> | /chat list（标签限字母、数字、下划线、短横线，1-32 位）"
_RESUME_USAGE = "用法：/resume <标签>（标签见 /chat list）"


@dataclass
class CommandOutcome:
    """命令执行结果。"""

    output: str = ""
    exit_requested: bool = False
    session_cleared: bool = False


@dataclass
class CommandContext:
    """命令执行上下文。

    ``session`` 为当前会话对象（需提供 ``clear()``），``style`` 为渲染样式对象。
    """

    session: Any = None
    style: Any = None


def parse_command(text: str) -> tuple[str, str] | None:
    """解析斜杠命令。

    参数：text 为用户输入的原始行。
    返回：``(命令名小写, 参数文本)``；不是斜杠命令时返回 ``None``。

    副作用：每行输入先结算上一轮的一次性技能（``/skill:<名称>`` 注入后清空）。
    REPL 每读一行都会调用本函数，因此这里就是“上一轮结束”的可靠落点。
    """
    # 每读一行先结算上一轮的一次性技能（“注入后清空”的落点）。
    if skills is not None:
        try:
            skills.begin_input_line()
        except Exception as exc:  # noqa: BLE001 - 结算失败不影响命令解析
            logger.warning("结算一次性技能失败：%s", exc)

    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return None
    body = stripped[1:].strip()
    if not body:
        return "", ""
    parts = body.split(None, 1)
    name = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return name, args


def _error_text(exc: Exception) -> str:
    """把异常转换为可读中文提示。"""
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


def mask_key(value: str | None) -> str:
    """掩码展示密钥，敏感值不全文出现（/config 用）。

    规则：首 4 位 + ``****`` + 末 6 位；过短时只显示 ``***``。
    """
    if not value:
        return "<未配置>"
    if len(value) <= 10:
        return "***"
    return f"{value[:4]}****{value[-6:]}"


def first_run_hint() -> str | None:
    """首启检测：配置不全时返回一行提示，配置齐备返回 ``None``。

    ``DEFAULT_MODEL`` 留空是设计允许的（由 ``data/config.json`` 或 Magpie Agents
    页决定实际模型），所以只有真的缺 ``MAGPIE_BASE_URL`` 时才是“需要配置”；
    仅模型为空时只给一句语气中性的提示，不说“缺少/请补全”。

    判定依据是环境变量（.env 加载后也在其中）：
    - 缺 ``MAGPIE_BASE_URL`` → 提示配置网关地址（默认值取自 ``agent.config``）；
    - 仅 ``DEFAULT_MODEL`` 为空 → 提示可由 config.json / Magpie 决定；
    - 两者都有 → ``None``（不提示）。
    """
    base_url = os.environ.get("MAGPIE_BASE_URL", "").strip()
    default_model = os.environ.get("DEFAULT_MODEL", "").strip()
    if not base_url:
        return (
            "提示：请配置 MAGPIE_BASE_URL"
            f"（默认 {config.DEFAULT_MAGPIE_BASE_URL}）。"
        )
    if not default_model:
        return (
            "提示：DEFAULT_MODEL 未设置（留空时由 data/config.json 或 Magpie 选择"
            "决定；也可在此填写固定模型）。"
        )
    return None


# ---------------------------------------------------------------------------
# 各命令处理函数
# ---------------------------------------------------------------------------
def sync_completion_entries() -> list[str]:
    """把技能与模板命令注入补全表（``cli.completion.register_commands``）。

    命令表与补全同源：新增命令都经 ``register_commands`` 写入“默认候选表”，
    REPL 的下拉因而与 ``/skills``、``/prompts`` 一致。``cli.completion`` 或
    prompt_toolkit 不可用（非 TTY 环境、依赖缺失）时静默降级，返回空列表，
    不影响命令本身执行。
    返回：本次注入的命令名列表（带 ``skill:`` 前缀的也在其中）。
    """
    if skills is None:
        return []
    try:
        from .completion import register_commands
    except Exception as exc:  # noqa: BLE001 - 补全模块/依赖缺失：降级
        logger.debug("补全模块不可用，跳过命令注入：%s", exc)
        return []

    entries: list[tuple[str, str, str]] = []
    try:
        entries.extend(skills.skill_command_entries())
        entries.extend(skills.prompt_command_entries())
    except Exception as exc:  # noqa: BLE001 - 扫描异常不影响已知候选
        logger.warning("生成技能/模板命令候选项失败：%s", exc)
    if not entries:
        return []
    try:
        added = register_commands(entries)
    except Exception as exc:  # noqa: BLE001 - 注册异常不影响命令执行
        logger.warning("注入技能/模板命令到补全表失败：%s", exc)
        return []
    return [entry.name for entry in added]


def cmd_help(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/help：列出全部斜杠命令及说明。"""
    lines = ["可用命令："]
    for name, description in COMMAND_HELP:
        lines.append(f"  /{name:<7} {description}")
    return CommandOutcome(output="\n".join(lines))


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
    if provider is None:
        return CommandOutcome(output=PROVIDER_UNAVAILABLE_MESSAGE)

    if not args:
        try:
            active = provider.get_active_model()
        except Exception:  # noqa: BLE001 - 读取失败按“未设置”处理
            active = None
        try:
            current = provider.resolve_model()
        except Exception as exc:  # noqa: BLE001 - 未配置模型时给可读提示
            return CommandOutcome(output=f"尚未配置模型：{_error_text(exc)}")
        source = "会话切换" if active else "默认配置"
        return CommandOutcome(output=f"当前模型：{current}（来源：{source}）")

    try:
        provider.set_active_model(args)
    except Exception as exc:  # noqa: BLE001 - 非法模型名转可读提示
        return CommandOutcome(output=f"切换模型失败：{_error_text(exc)}")

    # 规格 4.4：允许切换到列表外的模型，但给出提示。
    hint = ""
    try:
        models = provider.list_models()
    except Exception:  # noqa: BLE001 - 列表拉取失败不影响切换结果
        models = None
    if models is not None and args not in models:
        hint = "\n提示：该模型名未出现在当前列表中，仍已切换；网关若不支持会返回错误。"

    return CommandOutcome(output=f"已切换当前会话模型为：{args}{hint}")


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

    lines = [
        "运行配置：",
        f"  网关地址：{settings.magpie_base_url}",
        f"  API Key：{mask_key(settings.magpie_api_key)}",
        f"  当前会话模型：{session_model}",
        f"  默认模型：{default_model}",
        f"  日志级别：{settings.log_level}",
        f"  数据目录：{settings.data_dir}",
        f"  历史上限：{settings.history_limit}",
    ]
    hint = first_run_hint()
    if hint:
        lines.append(hint)
    return CommandOutcome(output="\n".join(lines))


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


def cmd_skills(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/skills：列出可用技能（项目 skills/ 优先，其次用户目录）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_skills()
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描技能失败：{_error_text(exc)}")

    sync_completion_entries()

    if not scan.skills:
        lines = [
            "当前没有可用技能。",
            f"放置方式：{skills.project_skills_dir()}\\<名称>\\SKILL.md"
            f"（用户目录：{skills.user_skills_dir()}）",
        ]
    else:
        lines = [f"可用技能（{len(scan.skills)} 个）："]
        width = max(len(skill.name) for skill in scan.skills)
        for skill in scan.skills:
            lines.append(
                f"  {skill.name:<{width}}  [{skill.source_label}]  "
                f"{skill.description or '（无描述）'}"
            )
        lines.append("用 /skill:<名称> 载入该技能完整指令（一次性，本轮生效）。")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


def cmd_prompts(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/prompts：列出提示词模板（``prompts/*.md`` → ``/文件名``）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        scan = skills.scan_prompts()
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"扫描提示词模板失败：{_error_text(exc)}")

    sync_completion_entries()

    if not scan.templates:
        lines = [
            "当前没有提示词模板。",
            f"放置方式：{skills.project_prompts_dir()}\\<名称>.md"
            f"（用户目录：{skills.user_prompts_dir()}）",
        ]
    else:
        lines = [f"提示词模板（{len(scan.templates)} 个）："]
        width = max(len(template.name) for template in scan.templates)
        for template in scan.templates:
            lines.append(
                f"  /{template.name:<{width}}  [{template.source_label}]  "
                f"{template.description or '（无描述）'}"
            )
        lines.append("用法：/<模板名> <参数>（模板中的 $ARGUMENTS 替换为参数；无占位符时追加到末尾）。")

    if scan.warnings:
        lines.append(f"警告（{len(scan.warnings)} 条）：")
        lines.extend(f"  ! {message}" for message in scan.warnings)
    return CommandOutcome(output="\n".join(lines))


def cmd_todos(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/todos：列出待办条目（id、内容、状态）。"""
    from agent import memory

    try:
        todos = memory.load_todos()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取待办失败：{exc}")

    if not todos:
        return CommandOutcome(output="当前没有待办条目。")

    pending = sum(1 for item in todos if item.get("status") == "pending")
    done = len(todos) - pending
    lines = [f"待办（{len(todos)} 条：待完成 {pending}，已完成 {done}）："]
    for item in todos:
        todo_id = str(item.get("id") or "?")
        text = str(item.get("text") or "").strip()
        status = str(item.get("status") or "unknown")
        lines.append(f"  {todo_id}  [{status}]  {text}")
    return CommandOutcome(output="\n".join(lines))


def cmd_memory(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/memory：记忆概览，或 add/list/forget 管理事实记忆（P0 #6）。

    子命令：
    - ``/memory``：偏好 + 各类记忆条目计数（旧行为）；
    - ``/memory add <内容>``：新增一条事实；
    - ``/memory list``：列出全部事实（id + 时间 + 正文）；
    - ``/memory forget <id>``：按 id 删除一条事实。
    """
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "add":
        return _memory_add(rest)
    if sub == "list":
        return _memory_list()
    if sub == "forget":
        return _memory_forget(rest)
    if sub:
        return CommandOutcome(output=_MEMORY_USAGE)

    try:
        preferences = memory.load_preferences()
    except Exception as exc:  # noqa: BLE001 - 记忆层异常转可读提示
        return CommandOutcome(output=f"读取偏好失败：{exc}")

    try:
        todos_count = len(memory.load_todos())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        todos_count = -1
    try:
        history_count = len(memory.load_history(_HISTORY_COUNT_LIMIT))
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        history_count = -1
    try:
        facts_count = len(memory.list_facts())
    except Exception:  # noqa: BLE001 - 计数失败不影响其它信息
        facts_count = -1

    def _count(value: int) -> str:
        return str(value) if value >= 0 else "读取失败"

    lines = [
        "当前偏好：",
        f"  称呼：{preferences.get('name') or '未设置'}",
        f"  人设：{preferences.get('persona') or '未设置'}",
        f"  语气：{preferences.get('tone') or '未设置'}",
        f"  回复长度：{preferences.get('reply_length') or '未设置'}",
        f"  回复结构：{preferences.get('structure') or '未设置'}",
        "记忆条目计数：",
        f"  偏好：{len(preferences)} 项",
        f"  待办：{_count(todos_count)} 条",
        f"  历史：{_count(history_count)} 条",
        f"  事实：{_count(facts_count)} 条",
        "用 /memory list 查看事实，/memory add <内容> 新增，/memory forget <id> 删除。",
    ]
    return CommandOutcome(output="\n".join(lines))


def _memory_add(text: str) -> CommandOutcome:
    """/memory add <内容>：新增一条事实记忆。"""
    from agent import memory

    if not text.strip():
        return CommandOutcome(output="用法：/memory add <内容>（内容不能为空）。")
    try:
        entry = memory.add_fact(text)
    except ValueError as exc:
        return CommandOutcome(output=f"新增事实失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"新增事实失败：{_error_text(exc)}")
    return CommandOutcome(
        output=(
            f"已记住（{entry.get('id')}）：{entry.get('text')}\n"
            f"时间：{_fmt_time(entry.get('created_at'))}"
        )
    )


def _memory_list() -> CommandOutcome:
    """/memory list：列出全部事实条目。"""
    from agent import memory

    try:
        facts = memory.list_facts()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取事实失败：{_error_text(exc)}")
    if not facts:
        return CommandOutcome(
            output="当前没有事实记忆条目。用 /memory add <内容> 新增。"
        )
    lines = [f"事实记忆（{len(facts)} 条）："]
    for item in facts:
        lines.append(
            f"  {item.get('id')}  [{_fmt_time(item.get('created_at'))}]  {item.get('text')}"
        )
    return CommandOutcome(output="\n".join(lines))


def _memory_forget(fact_id: str) -> CommandOutcome:
    """/memory forget <id>：按 id 删除一条事实。"""
    from agent import memory

    target = (fact_id or "").strip()
    if not target:
        return CommandOutcome(output="用法：/memory forget <id>（id 见 /memory list）。")
    try:
        removed = memory.forget_fact(target)
    except Exception as exc:  # noqa: BLE001 - 删除失败转可读提示
        return CommandOutcome(output=f"删除事实失败：{_error_text(exc)}")
    if not removed:
        return CommandOutcome(
            output=f"未找到事实 {target}（用 /memory list 查看现有 id）。"
        )
    return CommandOutcome(output=f"已忘记：{target}")


def cmd_chat(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/chat save <标签> | /chat list：会话快照（P0 #7）。"""
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "save":
        return _chat_save(rest)
    if sub == "list":
        return _chat_list()
    return CommandOutcome(output=_CHAT_USAGE)


def _chat_save(tag: str) -> CommandOutcome:
    """/chat save <标签>：保存当前历史 + 待办 + 模型到快照。"""
    from agent import memory

    if not tag:
        return CommandOutcome(output="用法：/chat save <标签>（标签见下）\n" "/chat save work-20261201")
    try:
        summary = memory.save_session(tag)
    except ValueError as exc:  # 非法标签：直接拒绝，不写文件
        return CommandOutcome(output=f"拒绝保存：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")

    model = summary.get("model") or "(未设置)"
    return CommandOutcome(
        output=(
            f"已保存会话快照「{summary.get('tag')}」（{_fmt_time(summary.get('saved_at'))}）：\n"
            f"  历史：{summary.get('history_count')} 条 · "
            f"待办：{summary.get('todos_count')} 条 · 模型：{model}\n"
            f"  文件：{summary.get('path')}"
        )
    )


def _chat_list() -> CommandOutcome:
    """/chat list：列出全部会话快照。"""
    from agent import memory

    try:
        items = memory.list_sessions()
        directory = memory.sessions_dir()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取会话快照失败：{_error_text(exc)}")
    if not items:
        return CommandOutcome(
            output=f"还没有会话快照（目录：{directory}）。用 /chat save <标签> 保存当前会话。"
        )

    lines = [f"会话快照（{len(items)} 个，目录：{directory}）："]
    for item in items:
        broken = "  [文件损坏]" if not item.get("valid", True) else ""
        model = item.get("model") or "(未设置)"
        lines.append(
            f"  {item.get('tag'):<20} {_fmt_time(item.get('saved_at'))}  "
            f"历史 {item.get('history_count')} 条 · 待办 {item.get('todos_count')} 条 · "
            f"模型 {model}{broken}"
        )
    return CommandOutcome(output="\n".join(lines))


def cmd_resume(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/resume <标签>：把快照的历史/待办写回数据目录，并把模型写回当前会话。"""
    from agent import memory

    tag = (args or "").strip()
    if not tag:
        return CommandOutcome(output=f"{_RESUME_USAGE}\n{_available_tags()}")

    try:
        summary = memory.restore_session(tag)
    except ValueError as exc:  # 非法标签或快照损坏
        return CommandOutcome(output=f"拒绝恢复：{exc}")
    except FileNotFoundError as exc:
        return CommandOutcome(output=f"恢复失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 恢复失败转可读提示
        return CommandOutcome(output=f"恢复会话快照失败：{_error_text(exc)}")

    _sync_session_after_resume(ctx)

    model = summary.get("model") or ""
    if not model:
        model_text = "快照未记录模型，当前会话模型保持不变"
    elif summary.get("model_applied"):
        model_text = f"{model}（已写入当前会话，未改动配置文件）"
    else:
        model_text = f"{model}（写回当前会话失败，沿用原模型）"

    lines = [
        f"已恢复会话快照「{summary.get('tag')}」（保存于 {_fmt_time(summary.get('saved_at'))}）：",
        f"  历史：{summary.get('history_count')} 条 · 待办：{summary.get('todos_count')} 条",
        f"  模型：{model_text}",
    ]
    backups = summary.get("backups") or []
    if backups:
        lines.append("  覆盖前备份：" + "、".join(str(item) for item in backups))
    else:
        lines.append("  覆盖前备份：无（原数据文件不存在）")
    lines.append("  后续对话将按恢复后的历史与待办进行。")
    return CommandOutcome(output="\n".join(lines))


def _available_tags() -> str:
    """列出可用快照标签（/resume 无参时提示用）。"""
    from agent import memory

    try:
        items = memory.list_sessions()
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        return ""
    if not items:
        return "当前没有可用快照（先用 /chat save <标签> 保存）。"
    tags = ", ".join(str(item.get("tag")) for item in items[:20])
    return f"可用快照：{tags}"


def _sync_session_after_resume(ctx: CommandContext) -> None:
    """恢复后清空会话内存消息，让后续轮次直接读恢复后的 history.json。

    ``cli.app`` 的 ``Session`` 在 ``/clear`` 后会用内存消息覆盖文件历史；
    恢复快照时要反过来，把覆盖标记和内存消息一并清掉。
    """
    session = getattr(ctx, "session", None)
    if session is None:
        return
    try:
        if hasattr(session, "clear"):
            session.clear()
        if hasattr(session, "cleared"):
            session.cleared = False
        if hasattr(session, "messages"):
            session.messages = []
    except Exception as exc:  # noqa: BLE001 - 会话同步失败不影响已恢复的数据
        from agent.logging_setup import get_logger

        get_logger("cli").warning("恢复后同步会话上下文失败：%s", exc)


def cmd_clear(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/clear：清空当前会话上下文，不删除已持久化的历史 JSON。"""
    if ctx.session is None or not hasattr(ctx.session, "clear"):
        return CommandOutcome(output="当前没有可清空的会话上下文。")
    ctx.session.clear()
    # F4：/clear 同时重置会话累计用量（不影响持久化文件）。
    try:
        from agent import llm

        llm.reset_usage()
    except Exception:  # noqa: BLE001 - 用量模块不可用不影响清空会话
        pass
    return CommandOutcome(
        output="已清空当前会话上下文（data/history.json 保留，未删除）。",
        session_cleared=True,
    )


def cmd_exit(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/exit：退出 CLI。"""
    return CommandOutcome(output="再见。", exit_requested=True)


# 命令名 → 处理函数
_HANDLERS = {
    "help": cmd_help,
    "models": cmd_models,
    "model": cmd_model,
    "usage": cmd_usage,
    "config": cmd_config,
    "todos": cmd_todos,
    "memory": cmd_memory,
    "skills": cmd_skills,
    "prompts": cmd_prompts,
    "chat": cmd_chat,
    "resume": cmd_resume,
    "clear": cmd_clear,
    "exit": cmd_exit,
}


# ---------------------------------------------------------------------------
# 技能 / 提示词模板命令
# ---------------------------------------------------------------------------
def _dispatch_skill(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """``/skill:<名称>``：把该技能正文安排到下一轮系统提示（一次性）。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    skill_name = name[len(SKILL_COMMAND_PREFIX) :].strip()
    if not skill_name:
        return CommandOutcome(output="用法：/skill:<名称>（名称见 /skills）")
    try:
        skill = skills.find_skill(skill_name)
    except Exception as exc:  # noqa: BLE001 - 扫描异常转可读提示
        return CommandOutcome(output=f"读取技能失败：{_error_text(exc)}")
    if skill is None:
        return CommandOutcome(
            output=f"未找到技能 {skill_name}。用 /skills 查看已有技能。"
        )
    try:
        skills.stage_skill(skill)
    except Exception as exc:  # noqa: BLE001 - 注入异常转可读提示
        return CommandOutcome(output=f"加载技能失败：{_error_text(exc)}")
    sync_completion_entries()
    logger.info("已安排技能注入：%s（%s）", skill.name, skill.path)
    lines = [
        f"已加载技能 {skill.name}（{skill.source_label}：{skill.path}）。",
        "该技能正文会附在本轮系统提示末尾，本轮结束后自动清空。",
    ]
    if skill.description:
        lines.insert(1, f"描述：{skill.description}")
    return CommandOutcome(output="\n".join(lines))


def _dispatch_prompt(template: Any, args: str, ctx: CommandContext) -> CommandOutcome:
    """模板命令（``/<文件名>``）：渲染模板并作为本轮用户输入送内核。"""
    if skills is None:
        return CommandOutcome(output=SKILLS_UNAVAILABLE_MESSAGE)
    try:
        text = skills.render_prompt(template, args)
    except Exception as exc:  # noqa: BLE001 - 渲染异常转可读提示
        return CommandOutcome(output=f"渲染模板 {template.name} 失败：{_error_text(exc)}")
    if not text.strip():
        return CommandOutcome(
            output=f"模板 {template.name} 渲染后为空，未发送。用法：/{template.name} <参数>"
        )

    sync_completion_entries()
    reply, ok = _run_kernel_turn(ctx, text)
    if not ok:
        return CommandOutcome(output=reply)
    return CommandOutcome(output=reply)


def _run_kernel_turn(ctx: CommandContext, text: str) -> tuple[str, bool]:
    """把文本作为本轮用户输入送内核，返回 ``(可展示文本, 是否成功)``。

    优先复用 CLI 的轮次处理（带工具过程展示与轮次记录）；不可用时直接调内核。
    """
    from . import app as app_module

    session = getattr(ctx, "session", None)
    style = getattr(ctx, "style", None)
    run_round = getattr(app_module, "_run_round", None)
    if callable(run_round) and session is not None:
        try:
            return str(run_round(text, session, style)), True
        except Exception as exc:  # noqa: BLE001 - 单轮失败转可读提示
            logger.error("执行提示词模板失败：%s", exc, exc_info=True)
            return f"模板执行失败：{_error_text(exc)}", False

    try:
        from agent.graph import run_agent as kernel_run_agent
    except Exception as exc:  # noqa: BLE001 - 内核不可用转可读提示
        return f"内核加载失败：{_error_text(exc)}", False
    try:
        return str(kernel_run_agent(text) or ""), True
    except Exception as exc:  # noqa: BLE001 - 内核异常转可读提示
        logger.error("执行提示词模板失败：%s", exc, exc_info=True)
        return f"模板执行失败：{_error_text(exc)}", False


def dispatch(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """分发斜杠命令。

    参数：name 为命令名（已小写），args 为参数文本，ctx 为执行上下文。
    返回：:class:`CommandOutcome`；未知命令返回可读提示。

    优先级：内置命令（``_HANDLERS``）→ ``/skill:<名称>`` → ``prompts/*.md`` 模板。
    同名时内置命令优先，避免模板文件盖掉内置命令。
    """
    handler = _HANDLERS.get(name)
    try:
        if handler is not None:
            return handler(ctx, args)
        if skills is not None and name.startswith(SKILL_COMMAND_PREFIX):
            return _dispatch_skill(name, args, ctx)
        if skills is not None:
            template = skills.find_prompt(name)
            if template is not None:
                return _dispatch_prompt(template, args, ctx)
    except Exception as exc:  # noqa: BLE001 - 单条命令异常不中断 CLI
        return CommandOutcome(output=f"命令执行失败：{exc}")
    return CommandOutcome(output=UNKNOWN_COMMAND_MESSAGE)


def dispatch_command(text: str, ctx: CommandContext | None = None) -> str:
    """按整行输入执行斜杠命令，返回可直接展示的文本。

    参数：text 为用户输入的原始行；ctx 为执行上下文（可为 None）。
    返回：命令输出文本；不是斜杠命令时返回空串。
    """
    parsed = parse_command(text)
    if parsed is None:
        return ""
    name, args = parsed
    return dispatch(name, args, ctx or CommandContext()).output


__all__ = [
    "COMMAND_HELP",
    "UNKNOWN_COMMAND_MESSAGE",
    "CommandContext",
    "CommandOutcome",
    "cmd_skills",
    "cmd_prompts",
    "cmd_clear",
    "cmd_exit",
    "cmd_help",
    "cmd_memory",
    "cmd_chat",
    "cmd_resume",
    "cmd_model",
    "cmd_config",
    "cmd_usage",
    "cmd_models",
    "cmd_todos",
    "dispatch",
    "dispatch_command",
    "first_run_hint",
    "mask_key",
    "parse_command",
    "sync_completion_entries",
]
