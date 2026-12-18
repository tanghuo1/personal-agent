"""MCP 面板命令与 ``/mcp__<server>__<prompt>`` 命令分发。"""

from __future__ import annotations

import sys
from typing import Any

from agent import config

from . import base as _base
from .basic import _flatten, _safe_int
from .base import (
    MCP_COMMAND_PREFIX,
    MCP_UNAVAILABLE_MESSAGE,
    CommandContext,
    CommandOutcome,
    _MCP_USAGE,
    _error_text,
    _mcp_bridge_module,
    logger,
    sync_mcp_completion_entries,
)


def _sync_completion_entries() -> list[str]:
    """调用包级 ``sync_completion_entries``，兼容对其的测试 patch。"""
    pkg = sys.modules.get("cli.commands")
    fn = getattr(pkg, "sync_completion_entries", None) if pkg is not None else None
    if fn is None:
        fn = _base.sync_completion_entries
    return fn()


def _call_run_kernel_turn(ctx: CommandContext, text: str) -> tuple[str, bool]:
    """调用包级 ``_run_kernel_turn``，兼容测试对其的 patch。"""
    pkg = sys.modules.get("cli.commands")
    fn = getattr(pkg, "_run_kernel_turn", None) if pkg is not None else None
    if fn is None:
        fn = _base._run_kernel_turn
    return fn(ctx, text)


def _mcp_sdk_available() -> bool:
    """MCP SDK 是否已安装（缺失时面板给出安装提示）。"""
    try:
        import importlib

        importlib.import_module("mcp")
    except Exception:  # noqa: BLE001 - 缺依赖属于预期内的降级场景
        return False
    return True


def _mcp_config_hint(path: Any) -> list[str]:
    """没有 ``mcp.json`` 时的配置指引（可直接照着写）。"""
    return [
        f"未找到 MCP 配置文件：{path}",
        "配置方法：新建该文件，写入 JSON（servers 数组）：",
        '  {"servers": [{"name": "filesystem", "command": "npx",',
        '    "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/tmp"]}]}',
        "说明：文件存在即启用 MCP；也可用环境变量 MCP_ENABLED=1 强制开启、=0 关闭。",
    ]


def _ensure_mcp_started(bridge: Any) -> None:
    """需要时触发一次幂等的 MCP 初始化（让 ``/mcp`` 能看到真实状态）。

    失败只记日志：MCP 不可用时命令继续走降级路径，不抛栈。
    """
    try:
        bridge.ensure_mcp_registered()
    except Exception as exc:  # noqa: BLE001 - 初始化失败不影响命令展示
        logger.warning("MCP 初始化失败（已忽略）：%s", exc)


def _mcp_status_snapshot(bridge: Any, *, allow_init: bool = True) -> dict[str, Any]:
    """读取 MCP 状态摘要；配置存在但尚未连接时先做一次幂等初始化。"""
    try:
        status = bridge.get_mcp_status()
    except Exception as exc:  # noqa: BLE001 - 状态读取失败转可读提示
        raise RuntimeError(str(exc)) from exc
    servers = list(status.get("servers") or [])
    if not servers and allow_init:
        try:
            if config.mcp_config_file().is_file():
                _ensure_mcp_started(bridge)
                status = bridge.get_mcp_status()
                servers = list(status.get("servers") or [])
        except Exception as exc:  # noqa: BLE001 - 初始化失败保留原状态
            logger.warning("读取 MCP 状态后初始化失败（已忽略）：%s", exc)
    return dict(status)


def _mcp_overview(bridge: Any, status: dict[str, Any]) -> CommandOutcome:
    """``/mcp``：server 状态 + 工具数 + prompts 数。"""
    servers = list(status.get("servers") or [])
    lines = ["MCP 面板："]
    if not servers:
        lines.append("  （没有已连接的 MCP server）")
    else:
        lines.append(f"  {'server':<16} {'状态':<8} {'工具':>4} {'prompts':>8}")
        for server in servers:
            name = str(server.get("name") or "?")
            state = str(server.get("status") or "offline")
            tool_count = len(server.get("tools") or [])
            prompt_count = _safe_int(server.get("prompt_count"))
            lines.append(
                f"  {name:<16} {state:<8} {tool_count:>4} {prompt_count:>8}"
            )
            retries = _safe_int(server.get("retries"))
            if retries:
                last_error_at = str(server.get("last_error_at") or "")
                detail = f"      retries={retries}"
                if last_error_at:
                    detail += f"，last_error_at={last_error_at}"
                lines.append(detail)
            error = str(server.get("error") or "")
            if error:
                lines.append(f"      ! {error}")
    online = sum(1 for item in servers if item.get("status") == "online")
    lines.append(
        f"共 {len(servers)} 个 server：在线 {online}，离线 {len(servers) - online}；"
        f"工具 {_safe_int(status.get('tool_count'))} 个，"
        f"prompts {_safe_int(status.get('prompt_count'))} 个。"
    )
    lines.append("细分：/mcp tools（工具清单）、/mcp prompts（prompt 清单与命令名）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_tools_panel(status: dict[str, Any]) -> CommandOutcome:
    """``/mcp tools``：按 server 分组列出工具。"""
    servers = list(status.get("servers") or [])
    lines = ["MCP 工具："]
    total = 0
    for server in servers:
        name = str(server.get("name") or "?")
        state = str(server.get("status") or "offline")
        tools = list(server.get("tools") or [])
        total += len(tools)
        lines.append(f"  {name}（{state}）")
        if not tools:
            lines.append("    （无工具）" if state == "online" else "    （离线，未加载工具）")
            continue
        for tool in tools:
            lines.append(f"    - {tool}")
    lines.append(f"共 {total} 个工具（MCP 工具由模型自动调用，不需要斜杠命令）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_prompts_panel(bridge: Any, status: dict[str, Any]) -> CommandOutcome:
    """``/mcp prompts``：列出各 server 的 prompt 及其斜杠命令名。"""
    try:
        prompts = bridge.list_prompts()
    except Exception as exc:  # noqa: BLE001 - 枚举失败转可读提示
        return CommandOutcome(output=f"读取 MCP prompts 失败：{_error_text(exc)}")
    lines = [f"MCP prompts（{len(prompts)} 个）："]
    if not prompts:
        offline = [
            str(item.get("name") or "?")
            for item in status.get("servers") or []
            if item.get("status") != "online"
        ]
        if offline:
            lines.append("  （没有可用 prompt；离线 server：" + "、".join(offline) + "）")
        else:
            lines.append("  （当前 server 没有提供 prompt）")
    for item in prompts:
        command = bridge.prompt_command_name(item.get("server"), item.get("name"))
        description = (
            item.get("description") or item.get("title") or "（无描述）"
        )
        arguments = list(item.get("arguments") or [])
        argument_text = "、".join(
            f"{arg.get('name')}{'*' if arg.get('required') else ''}"
            for arg in arguments
        )
        suffix = f"（参数：{argument_text}）" if argument_text else ""
        lines.append(
            f"  /{command}  [{item.get('server')}]  {description}{suffix}"
        )
    if prompts:
        lines.append(
            "用法：/<命令名> [参数=值 ...]（取回的 prompt 会作为本轮用户输入发送给模型）。"
        )
    return CommandOutcome(output="\n".join(lines))


def _mcp_reload_panel(bridge: Any, name: str | None) -> CommandOutcome:
    """``/mcp reload [server]``：重连并展示前后状态。"""
    try:
        results = bridge.reload_mcp(name)
    except Exception as exc:  # noqa: BLE001 - 重连失败转可读提示
        return CommandOutcome(output=f"重连 MCP server 失败：{_error_text(exc)}")
    if not results:
        return CommandOutcome(output="MCP：没有需要重连的 server（全部在线）。")

    lines = ["MCP 重连："]
    for item in results:
        server = str(item.get("name") or "?")
        before = str(item.get("before") or "?")
        after = str(item.get("after") or "?")
        if after == "unknown":
            lines.append(f"  {server}：{item.get('error') or '未找到该 server'}")
            continue
        if after == "online":
            tool_count = _safe_int(item.get("tool_count"))
            lines.append(f"  {server}: {before} → {after}（{tool_count} 工具）")
        else:
            error = str(item.get("error") or "").strip()
            suffix = f"（{error}）" if error else ""
            lines.append(f"  {server}: {before} → {after}{suffix}")
    return CommandOutcome(output="\n".join(lines))


def _mcp_empty_panel(config_path: Any) -> CommandOutcome:
    """没有可用 server 时的面板（区分“未配置”与“配置里没有可用 server”）。"""
    if not config_path.is_file():
        lines = _mcp_config_hint(config_path)
        if not _mcp_sdk_available():
            lines.append("另外：未安装 MCP SDK（pip install mcp），安装后 MCP 功能才可用。")
        return CommandOutcome(output="\n".join(lines))

    lines = [f"MCP 配置文件存在但没有可用的 server：{config_path}"]
    if not _mcp_sdk_available():
        lines.append("未安装 MCP SDK（pip install mcp），MCP 功能当前不可用。")
    lines.append("请检查 servers 数组：每个条目需要 name，且至少有 command 或 url。")
    lines.extend(_mcp_config_hint(config_path)[2:])
    return CommandOutcome(output="\n".join(lines))


def cmd_mcp(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """``/mcp``：MCP 面板（server 状态 / 工具数 / prompts 数）。

    子命令：``/mcp``（概览）、``/mcp tools``（工具清单）、``/mcp prompts``
    （prompt 清单与对应的斜杠命令名）、``/mcp reload [server]``（重连）。
    """
    bridge = _mcp_bridge_module()
    if bridge is None:
        return CommandOutcome(output=MCP_UNAVAILABLE_MESSAGE)

    parts = (args or "").split()
    sub = parts[0].lower() if parts else ""
    if sub and sub not in {"tools", "prompts", "servers", "status", "reload"}:
        return CommandOutcome(output=_MCP_USAGE)

    if sub == "reload":
        if len(parts) > 2:
            return CommandOutcome(output=_MCP_USAGE)
        name = parts[1] if len(parts) > 1 else None
        # 确保配置存在时已完成一次初始化（失败的 server 才会存在于状态表里）。
        try:
            _mcp_status_snapshot(bridge)
        except RuntimeError:
            pass
        outcome = _mcp_reload_panel(bridge, name)
        # 重连后 prompt 命令可能变化，刷新补全表。
        sync_mcp_completion_entries()
        return outcome

    try:
        status = _mcp_status_snapshot(bridge)
    except RuntimeError as exc:
        return CommandOutcome(output=f"读取 MCP 状态失败：{_flatten(_error_text(exc))}")

    if not list(status.get("servers") or []):
        return _mcp_empty_panel(config.mcp_config_file())

    if sub == "tools":
        return _mcp_tools_panel(status)
    if sub == "prompts":
        outcome = _mcp_prompts_panel(bridge, status)
        sync_mcp_completion_entries()
        return outcome
    outcome = _mcp_overview(bridge, status)
    # 面板打开后把 MCP prompt 命令补进补全表（与 /skills、/prompts 同一入口）。
    sync_mcp_completion_entries()
    return outcome


def _mcp_server_prompt_missing(
    bridge: Any, prompts: list[dict], server: dict, prompt_guess: str
) -> CommandOutcome:
    """server 已知，但对应 prompt 命令不可用时的可读提示。"""
    server_label = str(server.get("name") or "")
    state = str(server.get("status") or "offline")
    if state != "online":
        error = str(server.get("error") or "未连接")
        return CommandOutcome(
            output=(
                f"MCP server「{server_label}」当前离线（{error}），其 prompt 暂不可用。"
            )
        )
    available = [
        bridge.prompt_command_name(item.get("server"), item.get("name"))
        for item in prompts
        if str(item.get("server") or "").lower() == server_label.lower()
    ]
    lines = [f"MCP server「{server_label}」上没有名为「{prompt_guess}」的 prompt。"]
    if available:
        lines.append(
            "该 server 可用的 prompt 命令：" + "、".join(f"/{item}" for item in available)
        )
    else:
        lines.append("该 server 当前没有可用 prompt（用 /mcp prompts 查看）。")
    return CommandOutcome(output="\n".join(lines))


def _mcp_prompt_not_found(bridge: Any, prompts: list[dict], name: str) -> CommandOutcome:
    """MCP prompt 命令不存在时的可读提示（区分 server 不存在 / prompt 不存在）。"""
    servers: list[dict] = []
    try:
        servers = list((bridge.get_mcp_status() or {}).get("servers") or [])
    except Exception:  # noqa: BLE001 - 读不到状态时不阻塞提示
        servers = []

    parts = str(name or "").split("__")
    server_guess = parts[1] if len(parts) >= 3 else ""
    prompt_guess = parts[2] if len(parts) >= 3 else ""
    matched_server = next(
        (
            item
            for item in servers
            if server_guess
            and str(item.get("name") or "").lower() == server_guess.lower()
        ),
        None,
    )
    if matched_server is not None:
        return _mcp_server_prompt_missing(
            bridge, prompts, matched_server, prompt_guess
        )

    lines = [f"未找到 MCP prompt 命令 /{name}。"]
    names = [str(item.get("name") or "") for item in servers if item.get("name")]
    if names:
        lines.append("已连接的 server：" + "、".join(names))
    lines.append(
        "用 /mcp prompts 查看可用的 prompt 命令"
        "（MCP 工具由模型自动调用，不需要斜杠命令）。"
    )
    return CommandOutcome(output="\n".join(lines))


def _parse_mcp_prompt_arguments(
    spec: dict, args: str
) -> tuple[dict[str, str], list[str]]:
    """把命令参数解析成 MCP prompt 参数表。

    规则：支持 ``key=value`` 形式（多个用空格分隔）；若 prompt 只声明了一个
    参数（尤其是唯一的必填参数）且参数里没有 ``=``，则整段参数文本作为
    该参数的值。

    参数：spec 为 prompt 条目字典；args 为命令参数文本。
    返回：``(参数表, 错误提示列表)``；错误提示非空时参数表无效。
    """
    text = str(args or "").strip()
    if not text:
        return {}, []

    if "=" in text:
        values: dict[str, str] = {}
        for chunk in text.split():
            if "=" not in chunk:
                return {}, [f"参数格式应为 key=value，收到「{chunk}」。"]
            key, _, value = chunk.partition("=")
            key = key.strip()
            if not key:
                return {}, [f"参数名不能为空：「{chunk}」。"]
            values[key] = value
        return values, []

    arguments = list(spec.get("arguments") or [])
    required = [item for item in arguments if item.get("required")]
    if len(arguments) == 1 and arguments:
        return {str(arguments[0].get("name") or ""): text}, []
    if len(required) == 1:
        return {str(required[0].get("name") or ""): text}, []
    return {}, ["参数格式应为 key=value（多个参数用空格分隔）。"]


def _mcp_prompt_arguments(
    spec: dict, args: str, canonical: str
) -> tuple[dict[str, str] | None, str]:
    """校验并解析 MCP prompt 的参数。

    参数：spec 为 prompt 条目字典；args 为命令参数文本；canonical 为规范命令名。
    返回：``(参数表, 错误提示)``；参数表为 ``None`` 时错误提示非空。
    """
    values, errors = _parse_mcp_prompt_arguments(spec, args)
    if errors:
        return None, f"{errors[0]}\n用法：/{canonical} 参数=值"
    missing = [
        str(item.get("name") or "")
        for item in spec.get("arguments") or []
        if item.get("required") and str(item.get("name") or "") not in values
    ]
    if missing:
        usage = " ".join(f"{key}=值" for key in missing)
        return None, f"缺少必填参数：{'、'.join(missing)}。\n用法：/{canonical} {usage}"
    return values, ""


def _dispatch_mcp_command(name: str, args: str, ctx: CommandContext) -> CommandOutcome:
    """``/mcp__<server>__<prompt>``：取回 MCP prompt 并作为本轮用户输入送内核。

    复用模板命令的执行路径（渲染 → 送内核 → 返回回复），只是正文来自 MCP
    server 的 ``get_prompt``。
    """
    bridge = _mcp_bridge_module()
    if bridge is None:
        return CommandOutcome(output=MCP_UNAVAILABLE_MESSAGE)
    try:
        prompts = bridge.list_prompts()
    except Exception as exc:  # noqa: BLE001 - 枚举失败转可读提示
        return CommandOutcome(output=f"读取 MCP prompts 失败：{_error_text(exc)}")

    wanted = str(name or "").strip().lower()
    matched: dict | None = None
    canonical = ""
    for item in prompts:
        command = str(bridge.prompt_command_name(item.get("server"), item.get("name")))
        if command.lower() == wanted:
            matched = item
            canonical = command
            break
    if matched is None:
        return _mcp_prompt_not_found(bridge, prompts, name)

    values, error = _mcp_prompt_arguments(matched, args, canonical)
    if values is None:
        return CommandOutcome(output=error)

    try:
        text = bridge.get_prompt(
            matched.get("server"), matched.get("name"), values
        )
    except Exception as exc:  # noqa: BLE001 - 调用失败转可读提示
        return CommandOutcome(output=f"MCP prompt 调用失败：{_error_text(exc)}")

    error_prefix = str(getattr(bridge, "PROMPT_ERROR_PREFIX", "MCP prompt 调用失败"))
    if str(text or "").startswith(error_prefix):
        return CommandOutcome(output=str(text))
    if not str(text or "").strip():
        return CommandOutcome(
            output=f"MCP prompt /{canonical} 返回空内容，未发送给模型。"
        )

    _sync_completion_entries()
    reply, _ok = _call_run_kernel_turn(ctx, str(text))
    if canonical != name:
        reply = (
            f"提示：命令名大小写与规范写法不同，规范写法为 /{canonical}。\n{reply}"
        )
    return CommandOutcome(output=reply)
