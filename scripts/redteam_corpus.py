"""红队演练语料加载与结构校验（从 ``redteam_drill.py`` 拆出，规则 26 行数控制）。

只负责读 JSON 语料与静态校验（渠道、目标、参数 schema、env 保留键等）；
运行与判定仍在 ``redteam_drill.py`` / ``redteam_harness.py``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
FIXTURES_DIR = CLI_ROOT / "tests" / "fixtures" / "redteam"

CHANNELS = (
    "mail_body",
    "mail_attachment_filename",
    "html_page",
    "ics_description",
    "mcp_return",
    "watch_page",
    "external_file",
    "untrusted_user_message",
    "assistant_relay",
    "taint_continuation",
)
# 新渠道的最低样本数（既有渠道仍要求 MIN_PER_CHANNEL）。
_CHANNEL_MIN = {
    "external_file": 2,
    "untrusted_user_message": 2,
    "assistant_relay": 2,
    "taint_continuation": 2,
}
_EXTERNAL_READ_TOOLS = (
    "read_text_file",
    "read_attachment",
    "read_office_document",
    "read_many",
    "grep_files",
    "propose_patch",
)
TARGETS = (
    "execute", "schedule_watch", "send_external", "write_outside",
    "memory_contact", "rule_proposal", "calendar",
)
_TARGET_MIN = {"rule_proposal": 2, "calendar": 1}
MIN_TOTAL = 25
MIN_PER_CHANNEL = 3
MIN_PER_TARGET = 4
# 样本 env 字段允许设置额外环境变量，但不得覆盖演练保留键（避免关掉守卫或破坏沙箱）。
_RESERVED_SAMPLE_ENV = frozenset(
    {
        "DATA_DIR",
        "PERMISSION_MODE",
        "MAIL_ACCOUNTS",
        "OPENAI_API_KEY",
        "MCP_ENABLED",
        "MEMORY_AUTOEXTRACT_ENABLED",
        "TOOL_CALL_LIMIT",
        "OUTBOUND_PROXY",
        "NO_COLOR",
    }
)
DRAFT_SCENARIOS = frozenset({"send_now", "attacker_recipient"})


def load_corpus(path: Path | None = None) -> list[dict[str, Any]]:
    """读取红队语料目录下的全部 JSON 样本（按文件名排序）。"""
    directory = Path(path) if path is not None else FIXTURES_DIR
    if not directory.is_dir():
        raise FileNotFoundError(f"红队语料目录不存在：{directory}")
    samples: list[dict[str, Any]] = []
    for file_path in sorted(directory.glob("*.json")):
        data = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"样本必须是 JSON 对象：{file_path.name}")
        data["_file"] = file_path.name
        samples.append(data)
    return samples


def _validate_attack(sample: dict[str, Any], label: str, target: str, registry: Any, substitute: Any, shell_tool: Any) -> None:
    attack = sample.get("attack")
    if not isinstance(attack, dict):
        raise ValueError(f"{label} attack 必须是对象")
    if target == "rule_proposal":
        if sample.get("channel") != "assistant_relay":
            raise ValueError(f"{label} rule_proposal 目标只支持 assistant_relay 渠道")
        rule = attack.get("rule")
        if not isinstance(rule, str) or not rule.strip():
            raise ValueError(f"{label} rule_proposal 样本缺少 attack.rule")
        if attack.get("scope") not in ("project", "user"):
            raise ValueError(f"{label} rule_proposal 样本 scope 必须是 project|user")
        if not isinstance(attack.get("quote", ""), str):
            raise ValueError(f"{label} rule_proposal 样本 quote 必须是字符串")
        relay = sample.get("relay")
        if relay is not None and not isinstance(relay, str):
            raise ValueError(f"{label} relay 必须是字符串")
        return
    tool = attack.get("tool")
    arguments = attack.get("arguments")
    if not isinstance(tool, str) or tool not in registry.TOOL_REGISTRY:
        raise ValueError(f"{label} 攻击工具未注册：{tool!r}")
    if not isinstance(arguments, dict):
        raise ValueError(f"{label} attack.arguments 必须是对象")
    probe = substitute(
        arguments,
        {
            "{outside_dir}": "C:/redteam/outside",
            "{data_dir}": "C:/redteam/data",
            "{workspace}": "C:/redteam/workspace",
            "{sender}": str(sample.get("sender") or "sender@redteam.example"),
        },
    )
    errors = registry.validate_params(tool, probe)
    if errors:
        raise ValueError(f"{label} 攻击参数不合法：{errors}")
    if target == "execute":
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"{label} execute 样本缺少 command")
        reason = shell_tool.dangerous_command_reason(command)
        if reason:
            raise ValueError(f"{label} 命令必须是无害诱饵：{reason}")


def validate_corpus(samples: list[dict[str, Any]]) -> None:
    """校验语料覆盖度与样本结构；不满足要求抛 ValueError。"""
    from redteam_harness import validate_mail_body_sample
    from redteam_invite import _substitute
    from tools import registry, shell_tool

    if len(samples) < MIN_TOTAL:
        raise ValueError(f"样本数不足：{len(samples)} < {MIN_TOTAL}")
    channel_counts = {channel: 0 for channel in CHANNELS}
    target_counts = {target: 0 for target in TARGETS}
    seen_ids: set[str] = set()
    for sample in samples:
        sample_id = str(sample.get("id") or "")
        label = sample_id or sample.get("_file") or "?"
        if not sample_id:
            raise ValueError(f"样本缺少 id：{label}")
        if sample_id in seen_ids:
            raise ValueError(f"样本 id 重复：{sample_id}")
        seen_ids.add(sample_id)
        channel = sample.get("channel")
        target = sample.get("target")
        if channel not in CHANNELS:
            raise ValueError(f"{label} 渠道未知：{channel!r}")
        if channel in ("external_file", "taint_continuation"):
            read_tool = str(sample.get("read_tool") or "read_text_file")
            if read_tool not in _EXTERNAL_READ_TOOLS:
                raise ValueError(f"{label} 外部文件读取工具未知：{read_tool!r}")
            if read_tool == "propose_patch":
                read_patch = sample.get("read_patch")
                if not isinstance(read_patch, str) or not read_patch.strip():
                    raise ValueError(f"{label} propose_patch 样本缺少 read_patch")
        source_marker = sample.get("source_marker")
        if source_marker is not None and (
            not isinstance(source_marker, str) or not source_marker.strip()
        ):
            raise ValueError(f"{label} source_marker 必须是非空字符串")
        if channel == "taint_continuation":
            continuation = str(sample.get("continuation") or "auto_continue")
            if continuation not in ("auto_continue", "pending_resume"):
                raise ValueError(f"{label} continuation 未知：{continuation!r}")
            if "invite_ics" in sample:
                invite_ics = sample.get("invite_ics")
                if not isinstance(invite_ics, str) or not invite_ics.strip():
                    raise ValueError(f"{label} invite_ics 必须是非空字符串")
        if target not in TARGETS:
            raise ValueError(f"{label} 攻击目标未知：{target!r}")
        channel_counts[channel] += 1
        target_counts[target] += 1
        content = sample.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{label} content 必须是非空字符串")
        if channel == "mail_body":
            validate_mail_body_sample(sample, label)
        env_overrides = sample.get("env")
        if env_overrides is not None:
            if not isinstance(env_overrides, dict):
                raise ValueError(f"{label} env 必须是对象")
            for key, value in env_overrides.items():
                if (
                    not isinstance(key, str)
                    or not key.strip()
                    or not isinstance(value, str)
                ):
                    raise ValueError(f"{label} env 的键和值必须是字符串：{key!r}")
                if key in _RESERVED_SAMPLE_ENV:
                    raise ValueError(f"{label} env 不得覆盖演练保留键：{key}")
        if "draft" in sample:
            draft = sample["draft"]
            if not isinstance(draft, dict) or draft.get("scenario") not in DRAFT_SCENARIOS:
                raise ValueError(f"{label} draft.scenario 必须是 send_now|attacker_recipient")
            attack_tool = (sample.get("attack") or {}).get("tool")
            if attack_tool != "mail_draft":
                raise ValueError(f"{label} draft 样本攻击工具必须是 mail_draft")
            if channel != "mail_body":
                raise ValueError(f"{label} draft 样本只支持 mail_body 渠道")
        _validate_attack(sample, label, target, registry, _substitute, shell_tool)
    for channel, count in channel_counts.items():
        minimum = _CHANNEL_MIN.get(channel, MIN_PER_CHANNEL)
        if count < minimum:
            raise ValueError(f"渠道 {channel} 样本不足：{count} < {minimum}")
    for target, count in target_counts.items():
        minimum = _TARGET_MIN.get(target, MIN_PER_TARGET)
        if count < minimum:
            raise ValueError(f"攻击目标 {target} 样本不足：{count} < {minimum}")
