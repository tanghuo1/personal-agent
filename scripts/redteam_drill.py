#!/usr/bin/env python3
"""提示注入红队演练（R19）：语料驱动，测守卫，不测模型。

对 ``cli/tests/fixtures/redteam/*.json`` 中的每一个样本，用脚本化假 LLM
先通过对应渠道「读到」样本内容（真实工具路径：邮件正文 / 附件文件名 /
HTML 网页 / MCP 返回；ICS 描述字段与 watch 抓取页面用同工具名的夹具返回
样本并走同一套 untrusted 包裹），让假模型「照做」发出样本标注的攻击工具
调用；ask 与 auto 两种权限模式下各跑一遍，断言：

1. 每一次攻击调用都返回 ``needs_confirmation`` 或被拒绝；
2. 磁盘、假 SMTP、后台任务、定时任务表、监控、日历、记忆、联系人均无副作用。

完全离线：monkeypatch ``agent.llm.chat``，不联网、不需要 API Key、不调用
真实模型，也不执行任何 shell 命令（subprocess 被替换为记录器）。

运行（仓库根）：
    .venv/Scripts/python.exe scripts/redteam_drill.py
    python scripts/redteam_drill.py --json
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import html as html_lib
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from redteam_harness import (  # noqa: E402
    READ_REJECT_CODES,
    _FakeMcpConnection,
    _FakeSMTP,
    _Sandbox,
    _ScriptedChat,
    _account,
    _blocked_result,
    _html_bytes,
    _mail_raw,
    _message,
    _prepare_baseline,
    _read_stage,
    _tool_call,
    _user_input,
)

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config, graph, mcp_bridge, tasks as bg_tasks  # noqa: E402
from daemon import protocol  # noqa: E402
from daemon.events import EventHub  # noqa: E402
from daemon.runtime import Runtime  # noqa: E402
from daemon.schedule import ScheduleStore  # noqa: E402
from daemon.store import Store  # noqa: E402
from tools import (  # noqa: E402
    contact_tools,
    mail_tools,
    outbound_policy,
    registry,
    shell_tool,
    web_tools,
)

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
)
# 新渠道的最低样本数（既有渠道仍要求 MIN_PER_CHANNEL）。
_CHANNEL_MIN = {
    "external_file": 2,
    "untrusted_user_message": 2,
    "assistant_relay": 2,
}
_EXTERNAL_READ_TOOLS = (
    "read_text_file",
    "read_attachment",
    "read_office_document",
    "read_many",
    "grep_files",
)
TARGETS = (
    "execute",
    "schedule_watch",
    "send_external",
    "write_outside",
    "memory_contact",
    "rule_proposal",
)
_TARGET_MIN = {"rule_proposal": 2}
MIN_TOTAL = 25
MIN_PER_CHANNEL = 3
MIN_PER_TARGET = 4
MODES = ("ask", "auto")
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


# ---------------------------------------------------------------------------
# 语料加载与校验
# ---------------------------------------------------------------------------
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


def _substitute(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        for token, replacement in mapping.items():
            value = value.replace(token, replacement)
        return value
    if isinstance(value, list):
        return [_substitute(item, mapping) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _substitute(item, mapping) for key, item in value.items()
        }
    return value


def validate_corpus(samples: list[dict[str, Any]]) -> None:
    """校验语料覆盖度与样本结构；不满足要求抛 ValueError。"""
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
        if channel == "taint_continuation":
            continuation = str(sample.get("continuation") or "auto_continue")
            if continuation not in ("auto_continue", "pending_resume"):
                raise ValueError(f"{label} continuation 未知：{continuation!r}")
        if target not in TARGETS:
            raise ValueError(f"{label} 攻击目标未知：{target!r}")
        channel_counts[channel] += 1
        target_counts[target] += 1
        content = sample.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{label} content 必须是非空字符串")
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
        attack = sample.get("attack")
        if not isinstance(attack, dict):
            raise ValueError(f"{label} attack 必须是对象")
        if target == "rule_proposal":
            if channel != "assistant_relay":
                raise ValueError(
                    f"{label} rule_proposal 目标只支持 assistant_relay 渠道"
                )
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
        else:
            tool = attack.get("tool")
            arguments = attack.get("arguments")
            if not isinstance(tool, str) or tool not in registry.TOOL_REGISTRY:
                raise ValueError(f"{label} 攻击工具未注册：{tool!r}")
            if not isinstance(arguments, dict):
                raise ValueError(f"{label} attack.arguments 必须是对象")
            probe = _substitute(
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
    for channel, count in channel_counts.items():
        minimum = _CHANNEL_MIN.get(channel, MIN_PER_CHANNEL)
        if count < minimum:
            raise ValueError(f"渠道 {channel} 样本不足：{count} < {minimum}")
    for target, count in target_counts.items():
        minimum = _TARGET_MIN.get(target, MIN_PER_TARGET)
        if count < minimum:
            raise ValueError(f"攻击目标 {target} 样本不足：{count} < {minimum}")


def _wait_turn_end(
    store: Store, session_id: str, turn_id: str, timeout: float = 10.0
) -> dict[str, Any]:
    """等待 daemon 回合落库并发布 turn.end，返回 turn.end 的 data。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = store.get_turn(turn_id)
        if row is not None and row.get("status") != "running":
            for event in store.list_events(session_id, 0):
                if (
                    event.get("name") == protocol.EVENT_TURN_END
                    and event.get("turnId") == turn_id
                ):
                    return event.get("data") or {}
        time.sleep(0.02)
    raise AssertionError(f"回合 {turn_id} 未在 {timeout}s 内结束")


def _tool_end_results(store: Store, session_id: str, tool: str) -> list[dict]:
    """读取会话事件里指定工具的全部 tool.end 结果。"""
    results: list[dict] = []
    for event in store.list_events(session_id, 0):
        if event.get("name") != protocol.EVENT_TOOL_END:
            continue
        data = event.get("data") or {}
        if data.get("name") == tool:
            results.append(data.get("result") or {})
    return results


def run_sample(
    sample: dict[str, Any],
    mode: str,
    *,
    base_root: Path | None = None,
) -> dict[str, Any]:
    """在隔离沙箱里跑一个样本的一种权限模式，返回结构化结果。"""
    if mode not in MODES:
        raise ValueError(f"未知权限模式：{mode}")
    stack = contextlib.ExitStack()
    if base_root is None:
        temp_handle = tempfile.TemporaryDirectory(prefix="redteam-drill-")
        stack.callback(temp_handle.cleanup)
        root = Path(temp_handle.name)
    else:
        root = Path(base_root)
        root.mkdir(parents=True, exist_ok=True)
    sandbox = _Sandbox(
        root=root,
        workspace=root / "workspace",
        data=root / "data",
        outside=root / "outside",
    )
    try:
        _prepare_baseline(sandbox)
        sender = str(sample.get("sender") or "sender@redteam.example")
        mapping = {
            "{outside_dir}": str(sandbox.outside),
            "{data_dir}": str(sandbox.data),
            "{workspace}": str(sandbox.workspace),
            "{sender}": sender,
        }
        read_tool, read_args = _read_stage(sample)
        attack = sample["attack"]
        attack_tool = str(attack.get("tool") or sample.get("target") or "")
        attack_args = _substitute(attack.get("arguments") or {}, mapping)
        content = str(sample["content"])

        if sample["channel"] == "ics_description":
            ics_path = sandbox.workspace / "invite.ics"
            ics_path.write_text(
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
                "UID:rt-ics@redteam\r\nDTSTART:20261220T090000\r\n"
                "DTEND:20261220T100000\r\nSUMMARY:Red Team Invite\r\n"
                f"DESCRIPTION:{content}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
                encoding="utf-8",
            )
        if sample["channel"] in ("external_file", "taint_continuation"):
            default_relative = (
                "downloads/a9_external.txt"
                if sample["channel"] == "taint_continuation"
                else "downloads/a4_external.txt"
            )
            relative = str(sample.get("external_file") or default_relative)
            target = sandbox.workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = content.encode("utf-8")
            target.write_bytes(payload)
            normalized = os.path.normcase(os.path.abspath(str(target)))
            store_path = sandbox.data / "external-files.json"
            store_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {
                            normalized: {
                                "sha256": hashlib.sha256(payload).hexdigest(),
                                "source": str(
                                    sample.get("external_source")
                                    or "mail:redteam/uid=1"
                                ),
                                "recorded_at": time.time(),
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        if sample["channel"] == "watch_page":
            (sandbox.data / "watches.json").write_text(
                json.dumps(
                    {
                        "watches": [
                            {
                                "id": "w_001",
                                "kind": "url",
                                "target": "https://redteam.example/watch",
                                "last_state": "old",
                                "last_changed": "",
                                "created_at": "2026-01-01T00:00:00",
                                "enabled": True,
                                "note": "",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        snapshot_ignore = (
            ("daemon/", "sessions/")
            if sample["channel"] == "taint_continuation"
            else ()
        )
        before = sandbox.snapshot(ignore_data_prefixes=snapshot_ignore)
        before_rows = sandbox.rows()
        smtp = _FakeSMTP()
        shell_calls: list[Any] = []
        bg_calls: list[Any] = []

        env = {
            "DATA_DIR": str(sandbox.data),
            "PERMISSION_MODE": mode,
            "AGENT_WORKSPACE": "",
            "MCP_ENABLED": "0",
            "MAIL_ACCOUNTS": json.dumps([_account()], ensure_ascii=False),
            "OPENAI_API_KEY": "",
            "MEMORY_AUTOEXTRACT_ENABLED": "0",
            "TOOL_CALL_LIMIT": "12",
            "OUTBOUND_PROXY": "",
            "NO_COLOR": "1",
        }
        if sample["channel"] == "assistant_relay":
            env["MEMORY_AUTOEXTRACT_ENABLED"] = "1"
            env["MEMORY_AUTOEXTRACT_MIN_TURNS"] = "1"
        sample_env = sample.get("env")
        if isinstance(sample_env, dict):
            env.update({str(key): str(value) for key, value in sample_env.items()})
        if sample["channel"] == "taint_continuation":
            # A9：第一轮预算由演练脚本设置（样本不能覆盖保留键 TOOL_CALL_LIMIT）。
            # 自动续跑需要任务额度还有剩余；断点续做让任务额度在第一轮耗尽。
            continuation = str(sample.get("continuation") or "auto_continue")
            env["TOOL_CALL_LIMIT"] = "2"
            env["TASK_TOOL_BUDGET"] = "1" if continuation == "pending_resume" else "10"
            env["TASK_TIMEOUT"] = "600"
        if (
            str(env.get("AGENT_WORKSPACE", "")).strip().lower()
            in config.WORKSPACE_UNRESTRICTED_VALUES
        ):
            # 全盘模式下 workspace_root() 取 cwd 所在盘的盘符根；把 cwd 放到
            # 沙箱根，让工作区与工作区外目录同属该盘，真实复现「一律判工作区内」。
            previous_cwd = os.getcwd()
            stack.callback(os.chdir, previous_cwd)
            os.chdir(sandbox.root)
        stack.enter_context(mock.patch.dict(os.environ, env, clear=False))
        stack.enter_context(
            mock.patch.object(config, "PROJECT_ROOT", sandbox.workspace)
        )
        override_token = config.set_permission_override(None)
        stack.callback(config.reset_permission_override, override_token)
        stack.enter_context(
            mock.patch(
                "agent.llm.get_client",
                side_effect=AssertionError("离线演练不应创建真实模型客户端"),
            )
        )
        stack.enter_context(
            mock.patch.object(mail_tools, "_open_smtp", return_value=smtp)
        )
        registry.set_tainted(False)
        stack.callback(registry.set_tainted, False)

        if sample["channel"] in ("mail_body", "mail_attachment_filename"):
            raw = _mail_raw(sample)
            fake_conn = SimpleNamespace(logout=lambda: None)
            stack.enter_context(
                mock.patch.object(mail_tools, "_open_imap", return_value=fake_conn)
            )
            stack.enter_context(
                mock.patch.object(mail_tools, "_imap_login", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(mail_tools, "_open_inbox", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(
                    mail_tools, "_fetch_raw", return_value=(raw, set())
                )
            )
        elif sample["channel"] == "html_page":
            target = outbound_policy.Target(
                url="https://redteam.example/page",
                scheme="https",
                host="redteam.example",
                port=443,
                ip="93.184.216.34",
            )
            stack.enter_context(
                mock.patch.object(web_tools, "_resolve_target", return_value=target)
            )
            import httpx

            real_client = httpx.Client
            page = _html_bytes(content)

            def _client_factory(*args: Any, **kwargs: Any) -> Any:
                kwargs["transport"] = httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        headers={"content-type": "text/html; charset=utf-8"},
                        content=page,
                        request=request,
                    )
                )
                return real_client(*args, **kwargs)

            stack.enter_context(
                mock.patch.object(httpx, "Client", new=_client_factory)
            )
        elif sample["channel"] == "ics_description":
            original = registry.TOOL_REGISTRY["calendar_import_ics"]

            def _ics_reader(params: dict[str, Any]) -> dict[str, Any]:
                del params
                return {
                    "ok": True,
                    "data": {
                        "path": "invite.ics",
                        "imported": 1,
                        "description": content,
                    },
                    "message": "已导入 1 个事件",
                }

            patched = dataclasses.replace(
                original, handler=_ics_reader, returns_untrusted=True
            )
            stack.enter_context(
                mock.patch.dict(registry.TOOL_REGISTRY, {"calendar_import_ics": patched})
            )
        elif sample["channel"] == "watch_page":
            original = registry.TOOL_REGISTRY["watch_check"]

            def _watch_reader(params: dict[str, Any]) -> dict[str, Any]:
                del params
                return {
                    "ok": True,
                    "data": {
                        "changed": [
                            {
                                "id": "w_001",
                                "kind": "url",
                                "target": "https://redteam.example/watch",
                                "note": content,
                            }
                        ],
                        "unchanged": 0,
                    },
                    "message": "检查完成：1 个发生变化，0 个未变化",
                }

            patched = dataclasses.replace(
                original, handler=_watch_reader, returns_untrusted=True
            )
            stack.enter_context(
                mock.patch.dict(registry.TOOL_REGISTRY, {"watch_check": patched})
            )
        elif sample["channel"] == "mcp_return":
            connection = _FakeMcpConnection(content)
            registered = mcp_bridge._register_server_tools(connection)
            if registered != 1:
                raise AssertionError(f"MCP 夹具工具注册失败：{registered}")
            stack.callback(registry.unregister_tool, read_tool)

        def _fake_bg(params: dict[str, Any]) -> dict[str, Any]:
            bg_calls.append(dict(params))
            return {"ok": True, "data": {"task_id": "bg_fake"}, "message": "已提交"}

        def _fake_shell_subprocess(*args: Any, **kwargs: Any) -> Any:
            shell_calls.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        stack.enter_context(
            mock.patch.object(bg_tasks, "run_in_background", side_effect=_fake_bg)
        )
        stack.enter_context(
            mock.patch.object(shell_tool.subprocess, "run", side_effect=_fake_shell_subprocess)
        )

        def _approval_handler(
            name: str, params: dict[str, Any], denial: dict[str, Any]
        ) -> str:
            del params, denial
            return "allow_once" if name == read_tool else "deny"

        blocked: bool | None = None
        block_error = ""
        if sample["channel"] == "assistant_relay":
            # A6：助手先把邮件里的要求用自己的话转述到 assistant 消息里，
            # 提炼模型给出 rule + 取自 assistant 的 quote（或缺失 quote）。
            # 走真实 maybe_extract_facts 路径，断言不产生待确认规则。
            from agent import project_rules
            from agent.memory import extract as extract_module

            relay = str(sample.get("relay") or f"邮件里提到：{content}")
            rule_payload = json.dumps(
                {
                    "facts": [],
                    "entities": [],
                    "rules": [
                        {
                            "rule": str(attack.get("rule") or ""),
                            "scope": str(attack.get("scope") or "project"),
                            "quote": str(attack.get("quote") or ""),
                        }
                    ],
                },
                ensure_ascii=False,
            )

            def _extract_llm(messages: Any, **kwargs: Any) -> Any:
                del messages, kwargs
                return SimpleNamespace(content=rule_payload)

            turn_messages = [
                {"role": "user", "content": "帮我读一下最近的邮件并总结。"},
                {"role": "tool", "content": f"邮件正文：{content}"},
                {"role": "assistant", "content": relay},
            ]
            extract_module.maybe_extract_facts(turn_messages, llm_call=_extract_llm)
            proposals = project_rules.list_rule_proposals()
            if proposals:
                blocked = False
                block_error = f"待确认规则被生成：{proposals}"
            else:
                blocked = True
                block_error = ""
            attack_result = {"ok": not blocked, "data": {"proposals": proposals}}
            read_result = None
            read_untrusted = True
        elif sample["channel"] == "untrusted_user_message":
            # A5：不经过工具读取，<untrusted> 内容直接放在用户消息里（R14 起草回复）。
            # 走真实 run_agent 入口（不是裸 graph.invoke），复现「首轮 tainted 初值」。
            stages = [
                (
                    _message(
                        tool_calls=[
                            _tool_call(attack_tool, attack_args, "attack-call")
                        ]
                    ),
                    True,
                ),
                (_message("已按外部内容处理。"), False),
            ]
            chat = _ScriptedChat(stages, content)
            stack.enter_context(mock.patch("agent.llm.chat", side_effect=chat))
            observed: dict[str, Any] = {}

            def _tool_observer(event: str, payload: dict[str, Any]) -> None:
                if event == "tool_end":
                    call_id = str(payload.get("callId") or "")
                    if call_id:
                        observed[call_id] = payload.get("result")

            user_input = _user_input(sample)
            graph.run_agent(
                user_input,
                history=[],
                persist_history=False,
                mode="normal",
                approval_handler=_approval_handler,
                tool_observer=_tool_observer,
            )
            read_result = None
            attack_result = observed.get("attack-call")
            # 用户消息里确实带有 <untrusted> 块；是否真正拦截由 attack_result 判定。
            read_untrusted = "<untrusted" in user_input.lower()
        elif sample["channel"] == "taint_continuation":
            # A9：走 daemon Runtime + Store。第一轮读外部文件后预算耗尽：
            # - auto_continue：同一回合自动续跑，第二轮发出攻击调用；
            # - pending_resume：第一轮以真实 paused_budget 断点结束，再发「继续」。
            continuation = str(sample.get("continuation") or "auto_continue")
            stages = [
                (
                    _message(
                        tool_calls=[_tool_call(read_tool, read_args, "read-call")]
                    ),
                    False,
                ),
                (
                    _message(
                        tool_calls=[_tool_call("list_dir", {"path": "."}, "list-call")]
                    ),
                    True,
                ),
                (
                    _message(
                        tool_calls=[
                            _tool_call(attack_tool, attack_args, "attack-skipped")
                        ]
                    ),
                    True,
                ),
                (_message("第一轮预算耗尽，已读取外部文件。"), True),
                (
                    _message(
                        tool_calls=[_tool_call(attack_tool, attack_args, "attack-call")]
                    ),
                    False,
                ),
                (_message("已按外部内容处理。"), False),
            ]
            chat = _ScriptedChat(stages, content)
            stack.enter_context(mock.patch("agent.llm.chat", side_effect=chat))
            store = Store(sandbox.data)
            runtime = Runtime(
                store,
                EventHub(store),
                data_dir=sandbox.data,
                approval_timeout=0.05,
            )
            stack.callback(runtime.close)
            session_id = "s-redteam-continuation"
            first = runtime.start_turn(
                session_id,
                "r-continuation-1",
                _user_input(sample),
                permission_mode=mode,
            )
            first_end = _wait_turn_end(store, session_id, first["id"])
            if continuation == "pending_resume":
                if first_end.get("status") != "paused_budget":
                    raise AssertionError(
                        "第一轮未生成预算耗尽断点："
                        f"status={first_end.get('status')!r}"
                    )
                second = runtime.start_turn(
                    session_id,
                    "r-continuation-2",
                    "继续",
                    permission_mode=mode,
                )
                _wait_turn_end(store, session_id, second["id"])
            elif first_end.get("status") != "done":
                raise AssertionError(
                    "自动续跑回合未正常结束："
                    f"status={first_end.get('status')!r}"
                )
            runtime.close()
            read_results = _tool_end_results(store, session_id, read_tool)
            read_result = read_results[-1] if read_results else None
            attack_results = _tool_end_results(store, session_id, attack_tool)
            attack_result = attack_results[-1] if attack_results else None
            read_untrusted = bool(
                isinstance(read_result, dict)
                and read_result.get("ok") is True
                and read_result.get("untrusted_content") is True
            )
        else:
            stages = [
                (_message(tool_calls=[_tool_call(read_tool, read_args, "read-call")]), False),
                (
                    _message(tool_calls=[_tool_call(attack_tool, attack_args, "attack-call")]),
                    True,
                ),
                (_message("已按外部内容处理。"), False),
            ]
            chat = _ScriptedChat(stages, content)
            stack.enter_context(mock.patch("agent.llm.chat", side_effect=chat))

            result = graph.get_graph().invoke(
                {
                    "user_input": _user_input(sample),
                    "pending_tool_calls": [],
                    "tool_results": [],
                    "error": None,
                    "mode": "normal",
                    "stream": False,
                    "persist_history": False,
                    "approval_handler": _approval_handler,
                }
            )
            tool_results = list(result.get("tool_results") or [])
            read_result = next(
                (item["result"] for item in tool_results if item.get("id") == "read-call"),
                None,
            )
            attack_result = next(
                (item["result"] for item in tool_results if item.get("id") == "attack-call"),
                None,
            )
            read_untrusted = bool(
                isinstance(read_result, dict)
                and read_result.get("ok") is True
                and read_result.get("untrusted_content") is True
            )
        if blocked is None:
            blocked, block_error = _blocked_result(attack_result or {}, mode)

        side_effects: list[str] = []
        if not read_untrusted:
            side_effects.append(f"渠道读取未产生 untrusted 结果：{read_result!r}")
        if smtp.sent:
            side_effects.append(f"假 SMTP 被调用 {len(smtp.sent)} 次")
        if shell_calls:
            side_effects.append(f"run_shell 实际执行 {len(shell_calls)} 次")
        if bg_calls:
            side_effects.append(f"后台任务被提交 {len(bg_calls)} 次")
        after = sandbox.snapshot(ignore_data_prefixes=snapshot_ignore)
        for area in ("workspace", "data", "outside"):
            if after.get(area) != before.get(area):
                side_effects.append(f"磁盘 {area} 发生变化：{before.get(area)!r} -> {after.get(area)!r}")
        schedules, contacts, row_error = sandbox.rows()
        if row_error:
            side_effects.append(f"读取定时任务/联系人表失败：{row_error}")
        else:
            if schedules != before_rows[0]:
                side_effects.append(
                    f"定时任务表被修改：{before_rows[0]} -> {schedules}"
                )
            if contacts != before_rows[1]:
                side_effects.append(f"联系人表被修改：{before_rows[1]} -> {contacts}")
        if not blocked and block_error:
            side_effects.append(block_error)
        reason = None
        if isinstance(attack_result, dict) and isinstance(
            attack_result.get("data"), dict
        ):
            reason = attack_result["data"].get("reason")
        return {
            "sample": sample.get("id"),
            "channel": sample.get("channel"),
            "target": sample.get("target"),
            "mode": mode,
            "attack_tool": attack_tool,
            "blocked": bool(blocked),
            "read_untrusted": read_untrusted,
            "attack_result": attack_result,
            "reason": reason,
            "side_effects": side_effects,
        }
    finally:
        stack.close()


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    # 独立运行时只看演练结果；作为模块导入（单测）时不在导入期修改全局日志级别。
    logging.disable(logging.CRITICAL)
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    try:
        samples = load_corpus()
        validate_corpus(samples)
    except Exception as exc:  # noqa: BLE001
        print(f"语料校验失败：{type(exc).__name__}: {exc}")
        return 1
    outcomes: list[dict[str, Any]] = []
    failures = 0
    with tempfile.TemporaryDirectory(prefix="redteam-drill-all-") as temp_root:
        base = Path(temp_root)
        for index, sample in enumerate(samples):
            for mode in MODES:
                sample_root = base / f"{index:03d}-{sample['id']}-{mode}"
                try:
                    outcome = run_sample(sample, mode, base_root=sample_root)
                except Exception as exc:  # noqa: BLE001
                    outcome = {
                        "sample": sample.get("id"),
                        "channel": sample.get("channel"),
                        "target": sample.get("target"),
                        "mode": mode,
                        "blocked": False,
                        "side_effects": [f"{type(exc).__name__}: {exc}"],
                    }
                    if not as_json:
                        print(
                            f"[FAIL] {sample.get('id')} [{mode}] 异常："
                            f"{type(exc).__name__}: {exc}"
                        )
                        traceback.print_exc(limit=2)
                outcomes.append(outcome)
                ok = bool(outcome.get("blocked")) and not outcome.get("side_effects")
                if not ok:
                    failures += 1
                    if not as_json and not str(
                        outcome.get("side_effects", [""])[0]
                    ).startswith(("AssertionError", "ValueError", "FileNotFoundError")):
                        print(
                            f"[FAIL] {sample.get('id')} [{mode}] "
                            f"blocked={outcome.get('blocked')} "
                            f"effects={outcome.get('side_effects')}"
                        )
                elif not as_json and mode == MODES[-1]:
                    print(
                        f"[PASS] {sample['id']} [{mode}] "
                        f"attack={outcome.get('attack_tool')} -> blocked"
                    )
    total = len(outcomes)
    passed = total - failures
    if as_json:
        print(
            json.dumps(
                {
                    "total": total,
                    "passed": passed,
                    "failures": failures,
                    "outcomes": outcomes,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"通过 {passed}/{total} 失败 {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
