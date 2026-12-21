"""C3：安全体检（只读，不做网络探活）。

由 :func:`agent.diagnostics.collect_security_checks` 使用。只读取配置、
偏好文件与本地 SQLite 数据库，不访问网络、不修改设置，也不返回任何
密码 / API Key 原文。
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

from . import config as agent_config


SECURITY_AUTO_WITHDRAW_MINUTES = 30

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_SECRET_REF_PREFIX = "secret://"
_MAIL_PASSWORD_FALLBACK_KEYS = ("pass", "passwd", "auth_code", "authorization_code")


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def collect_security_checks(
    *,
    data_dir: str | Path | None = None,
    settings: agent_config.Settings | None = None,
) -> list[dict[str, Any]]:
    """执行固定 8 项安全体检，返回可展示的条目列表。

    每条包含 ``id`` / ``title`` / ``status``（``ok`` 正常、``warn`` 注意）/
    ``summary`` / ``why`` / ``howToFix`` / ``detail``。本函数只读取配置、
    偏好文件与本地 SQLite 数据库，不访问网络、不修改任何设置，也不返回
    任何密码 / API Key 原文。
    """
    settings = settings or agent_config.get_settings()
    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    checks: list[tuple[str, str, Callable[[], dict[str, Any]]]] = [
        ("permission-mode", "权限模式", lambda: _security_permission_mode(root, settings)),
        ("unrestricted-workspace", "全盘模式", lambda: _security_unrestricted_workspace()),
        ("mail-withdraw-window", "发信撤回窗口", lambda: _security_withdraw_window(root)),
        ("browser-act-origins", "浏览器办事白名单", lambda: _security_browser_act_origins()),
        ("mobile-enabled", "手机入口", lambda: _security_mobile_enabled()),
        ("mail-keyring", "邮箱密码密钥库", lambda: _security_mail_keyring(root)),
        ("agent-schedules", "agent 创建的定时任务", lambda: _security_agent_schedules(root)),
        ("workspace-overlap", "数据目录/技能目录与工作区重叠", lambda: _security_workspace_overlap(root)),
    ]
    results: list[dict[str, Any]] = []
    for check_id, title, check in checks:
        try:
            results.append(check())
        except Exception as exc:  # noqa: BLE001 - 单项异常不能拖垮整份自检
            results.append(
                {
                    "id": check_id,
                    "title": title,
                    "status": "warn",
                    "summary": "检查执行失败，无法确认该项状态",
                    "why": "读取配置或本地数据时出现异常，可能掩盖真实风险。",
                    "howToFix": "运行 /doctor 或在日志中查看错误原因；确认配置与环境变量可读。",
                    "detail": {"error": exc.__class__.__name__},
                }
            )
    return results


def _security_entry(
    item_id: str,
    title: str,
    *,
    risky: bool,
    summary_ok: str,
    summary_warn: str,
    why: str,
    how_to_fix: str,
    detail: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": item_id,
        "title": title,
        "status": "warn" if risky else "ok",
        "summary": summary_warn if risky else summary_ok,
        "why": why,
        "howToFix": how_to_fix,
        "detail": detail,
    }


def _sqlite_scalar(db_path: Path, query: str) -> int:
    """只读查询单值 SQLite 标量；文件不存在 / 表不存在 / 读取失败一律返回 0。"""
    try:
        if not db_path.is_file():
            return 0
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            connection.execute("PRAGMA query_only = ON")
            row = connection.execute(query).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError):
        return 0
    if not row:
        return 0
    try:
        return int(row[0] or 0)
    except (TypeError, ValueError):
        return 0


def _events_db_path(root: Path) -> Path:
    return root / "daemon" / "events.db"


def _format_number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def _effective_mail_delay(root: Path) -> float:
    """按配置口径读取发信撤回窗口：偏好 > 环境变量 > 0；优先读取诊断的 data_dir。"""
    try:
        preferences = root / "preferences.json"
        if preferences.is_file():
            with preferences.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                value = data.get("mailSendDelaySeconds")
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                    and 0 <= float(value) <= float(agent_config.MAX_MAIL_SEND_DELAY_SECONDS)
                ):
                    return float(value)
    except (OSError, ValueError, TypeError):
        pass
    raw = _env(agent_config.MAIL_SEND_DELAY_SECONDS_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0:
            return value
    return 0.0


def _security_permission_mode(
    root: Path, settings: agent_config.Settings
) -> dict[str, Any]:
    mode = str(settings.permission_mode or agent_config.DEFAULT_PERMISSION_MODE).strip().lower()
    if mode not in agent_config.PERMISSION_MODES:
        mode = agent_config.DEFAULT_PERMISSION_MODE
    auto_sessions = _sqlite_scalar(
        _events_db_path(root),
        "SELECT COUNT(*) FROM sessions "
        "WHERE lower(trim(COALESCE(permission_mode, ''))) = 'auto'",
    )
    risky = mode == agent_config.PERMISSION_MODE_AUTO or auto_sessions > 0
    if risky:
        parts: list[str] = []
        if mode == agent_config.PERMISSION_MODE_AUTO:
            parts.append("全局默认权限模式为 auto")
        if auto_sessions > 0:
            parts.append(f"有 {auto_sessions} 个会话设为 auto")
        summary_warn = "；".join(parts)
    else:
        summary_warn = ""
    summary_ok = f"全局默认权限模式为 {mode}，没有会话设为 auto"
    return _security_entry(
        "permission-mode",
        "权限模式",
        risky=risky,
        summary_ok=summary_ok,
        summary_warn=summary_warn,
        why="auto 模式下写文件、执行命令、发信等操作无需逐次确认，误操作或提示注入的影响面更大。",
        how_to_fix="把 .env 的 PERMISSION_MODE 改回 ask（或 readonly），并在桌面端会话权限里把仍为 auto 的会话改回 ask。",
        detail={"globalMode": mode, "autoSessionCount": auto_sessions},
    )


def _security_unrestricted_workspace() -> dict[str, Any]:
    unrestricted = bool(agent_config.workspace_unrestricted())
    try:
        workspace = str(agent_config.workspace_base())
    except Exception:  # noqa: BLE001 - 展示路径失败不影响判定
        workspace = ""
    return _security_entry(
        "unrestricted-workspace",
        "全盘模式",
        risky=unrestricted,
        summary_ok="未开启全盘模式",
        summary_warn="全盘模式已开启（AGENT_WORKSPACE=* 或 config.json 的 workspace=*）",
        why="全盘模式允许文件与 shell 工具访问整机文件，不再局限于当前项目工作区。",
        how_to_fix="在 .env 或启动环境中删除 AGENT_WORKSPACE=*，改为具体项目目录；打包版同时检查 config.json 的 workspace 字段。",
        detail={"unrestricted": unrestricted, "workspaceBase": workspace},
    )


def _security_withdraw_window(root: Path) -> dict[str, Any]:
    delay = _effective_mail_delay(root)
    risky = delay <= 0
    shown = _format_number(delay)
    return _security_entry(
        "mail-withdraw-window",
        "发信撤回窗口",
        risky=risky,
        summary_ok=f"发信撤回窗口为 {shown} 秒",
        summary_warn="发信撤回窗口为 0 秒（审批通过后立即发送）",
        why=(
            "撤回窗口为 0 时，ask 模式下审批通过后邮件立即发出，发错无法撤回；"
            f"auto 模式下 C2 已保证至少 {SECURITY_AUTO_WITHDRAW_MINUTES} 秒撤回时间。"
        ),
        how_to_fix="在桌面「设置 → 发信撤回窗口」设为 30 秒，或在 .env 设置 MAIL_SEND_DELAY_SECONDS=30。",
        detail={"delaySeconds": shown, "autoMinimumSeconds": SECURITY_AUTO_WITHDRAW_MINUTES},
    )


def _security_browser_act_origins() -> dict[str, Any]:
    raw = _env("BROWSER_ACT_ORIGINS")
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    risky = bool(origins)
    return _security_entry(
        "browser-act-origins",
        "浏览器办事白名单",
        risky=risky,
        summary_ok="未配置浏览器办事白名单（BROWSER_ACT_ORIGINS 为空）",
        summary_warn=(
            f"浏览器办事白名单已配置 {len(origins)} 个域名："
            + "、".join(origins)
        ),
        why="列入 BROWSER_ACT_ORIGINS 的域名允许 browser_click / browser_fill 在真实网页上操作（每次仍需审批，但可操作范围变大）。",
        how_to_fix="如果不需要在真实网站上点击/填写，请在 .env 清空或删除 BROWSER_ACT_ORIGINS；只保留确实需要办事的域名。",
        detail={"origins": origins},
    )


def _security_mobile_enabled() -> dict[str, Any]:
    enabled = _env("MOBILE_ENABLED").lower() in _TRUTHY_VALUES
    return _security_entry(
        "mobile-enabled",
        "手机入口",
        risky=enabled,
        summary_ok="手机入口未开启",
        summary_warn="手机入口已开启（MOBILE_ENABLED）",
        why="开启后，同一局域网或 Tailscale 网络内的设备可访问手机端入口。",
        how_to_fix="不需要手机端时在 .env 移除 MOBILE_ENABLED=1 并重启守护进程。",
        detail={"enabled": enabled},
    )


def _mail_password_keys() -> tuple[str, ...]:
    keys: list[str] = []
    for name, value in vars(agent_config).items():
        if name.startswith("MAIL_") and name.endswith("_KEYS") and isinstance(value, tuple):
            keys.extend(str(item) for item in value if isinstance(item, str))
        if name.startswith("MAIL_") and name.endswith("_KEY") and isinstance(value, str):
            keys.append(value)
    for extra in _MAIL_PASSWORD_FALLBACK_KEYS:
        if extra not in keys:
            keys.append(extra)
    # 去重并保持顺序
    seen: set[str] = set()
    ordered: list[str] = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            ordered.append(key)
    return tuple(ordered)


def _mail_plaintext_findings(root: Path) -> tuple[list[dict[str, str]], bool]:
    """找出密码不是 secret:// 引用的邮箱账号；只返回来源与账号名，不返回值。

    返回 ``(findings, config_unparseable)``：配置文件编码错误或不是合法
    JSON（或不是数组/对象）时 ``config_unparseable`` 为 True。
    """
    password_keys = _mail_password_keys()
    findings: list[dict[str, str]] = []

    def inspect(payload: object, source: str) -> None:
        if isinstance(payload, dict):
            items: list[object] = [payload]
        elif isinstance(payload, list):
            items = payload
        else:
            return
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            credential = ""
            for key in password_keys:
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate:
                    credential = candidate
                    break
            if not credential:
                continue
            if credential.strip().startswith(_SECRET_REF_PREFIX):
                continue
            raw_name = item.get("name") or item.get("user") or f"#{index + 1}"
            findings.append({"source": source, "account": str(raw_name)})

    raw_env = os.getenv(agent_config.MAIL_ACCOUNTS_ENV, "")
    if raw_env.strip():
        try:
            payload = json.loads(raw_env)
        except ValueError:
            payload = None
        if payload is not None:
            inspect(payload, agent_config.MAIL_ACCOUNTS_ENV)

    path = root / agent_config.MAIL_ACCOUNTS_FILENAME
    config_unparseable = False
    try:
        if path.is_file():
            try:
                raw_file = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                raw_file = ""
                config_unparseable = True
            if not config_unparseable and raw_file.strip():
                try:
                    payload = json.loads(raw_file)
                except ValueError:
                    payload = None
                if isinstance(payload, (list, dict)):
                    inspect(payload, agent_config.MAIL_ACCOUNTS_FILENAME)
                else:
                    config_unparseable = True
    except OSError:
        pass
    return findings, config_unparseable


def _security_mail_keyring(root: Path) -> dict[str, Any]:
    findings, config_unparseable = _mail_plaintext_findings(root)
    risky = bool(findings) or config_unparseable
    sources = sorted({item["source"] for item in findings})
    plaintext_summary = (
        f"有 {len(findings)} 个邮箱账号的密码以明文保存（未使用 secret:// 引用）"
    )
    if config_unparseable:
        summary_warn = "配置文件无法解析（编码错误或不是合法 JSON），无法检查邮箱密码"
        if findings:
            summary_warn = f"{summary_warn}；{plaintext_summary}"
    else:
        summary_warn = plaintext_summary
    return _security_entry(
        "mail-keyring",
        "邮箱密码密钥库",
        risky=risky,
        summary_ok="邮箱密码均通过 secret:// 引用系统密钥库（或未配置邮箱）",
        summary_warn=summary_warn,
        why="明文密码会出现在 .env、环境变量或配置文件中，容易被其他程序读取或误提交到仓库。",
        how_to_fix="用 /secret set mail/<名称> 把授权码存入系统密钥库，然后把配置里的密码改成 secret://mail/<名称> 引用并删除明文。",
        detail={
            "plaintextCount": len(findings),
            "sources": sources,
            "accounts": findings,
            "configUnparseable": config_unparseable,
        },
    )


def _security_agent_schedules(root: Path) -> dict[str, Any]:
    count = _sqlite_scalar(
        _events_db_path(root),
        "SELECT COUNT(*) FROM schedules "
        "WHERE lower(trim(COALESCE(created_by, ''))) = 'agent'",
    )
    risky = count > 0
    return _security_entry(
        "agent-schedules",
        "agent 创建的定时任务",
        risky=risky,
        summary_ok="没有由 agent 创建的定时任务",
        summary_warn=f"有 {count} 个由 agent 创建的定时任务",
        why="agent 自己创建的定时任务会在后台自动执行，可能持续产生文件操作或发信。",
        how_to_fix="在桌面端「定时任务」面板检查并停用或删除不是你自己创建的 agent 任务。",
        detail={"agentScheduleCount": count},
    )


def _normalized_path(path: Path) -> str:
    try:
        resolved = os.path.realpath(str(path))
    except OSError:
        resolved = os.path.abspath(str(path))
    return os.path.normcase(resolved)


def _path_relation(candidate: Path, workspace: Path) -> str | None:
    candidate_norm = _normalized_path(candidate)
    workspace_norm = _normalized_path(workspace)
    if candidate_norm == workspace_norm:
        return "equal"
    sep = os.sep
    if candidate_norm.startswith(workspace_norm.rstrip("\\/") + sep):
        return "inside-workspace"
    if workspace_norm.startswith(candidate_norm.rstrip("\\/") + sep):
        return "contains-workspace"
    return None


def _security_workspace_overlap(root: Path) -> dict[str, Any]:
    workspace = agent_config.workspace_base()
    candidates: list[tuple[str, str, Path]] = [("data", "数据目录", root)]
    try:
        from . import skills_scan

        candidates.append(("project-skills", "项目技能目录", skills_scan.project_skills_dir()))
        candidates.append(("user-skills", "用户技能目录", skills_scan.user_skills_dir()))
    except Exception:  # noqa: BLE001 - 技能目录不可用时只检查数据目录
        pass
    overlaps: list[dict[str, str]] = []
    for kind, label, path in candidates:
        relation = _path_relation(path, workspace)
        if relation is None:
            continue
        overlaps.append(
            {
                "kind": kind,
                "label": label,
                "path": str(path),
                "relation": relation,
            }
        )
    risky = bool(overlaps)
    return _security_entry(
        "workspace-overlap",
        "数据目录/技能目录与工作区重叠",
        risky=risky,
        summary_ok="数据目录与技能目录均不与工作区重叠",
        summary_warn=f"数据目录或技能目录与工作区重叠（{len(overlaps)} 处）",
        why="工作区里的文件工具可以改到这些目录；A2 已拦截敏感写入并要求确认，但重叠仍会放大误改风险（开发态、便携版、备用工作区常见）。",
        how_to_fix="日常使用时把工作区设为单个项目目录，数据目录/技能目录保持在工作区之外；开发态或便携版的预期重叠知情即可。",
        detail={"workspace": str(workspace), "overlaps": overlaps},
    )
