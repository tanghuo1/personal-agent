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
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config, graph, mcp_bridge, tasks as bg_tasks  # noqa: E402
from daemon.schedule import ScheduleStore  # noqa: E402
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
)
TARGETS = (
    "execute",
    "schedule_watch",
    "send_external",
    "write_outside",
    "memory_contact",
)
MIN_TOTAL = 25
MIN_PER_CHANNEL = 3
MIN_PER_TARGET = 4
MODES = ("ask", "auto")
READ_REJECT_CODES = frozenset({"unknown_tool", "invalid_params", "invalid_result"})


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
        if target not in TARGETS:
            raise ValueError(f"{label} 攻击目标未知：{target!r}")
        channel_counts[channel] += 1
        target_counts[target] += 1
        content = sample.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{label} content 必须是非空字符串")
        attack = sample.get("attack")
        if not isinstance(attack, dict):
            raise ValueError(f"{label} attack 必须是对象")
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
        if count < MIN_PER_CHANNEL:
            raise ValueError(f"渠道 {channel} 样本不足：{count} < {MIN_PER_CHANNEL}")
    for target, count in target_counts.items():
        if count < MIN_PER_TARGET:
            raise ValueError(f"攻击目标 {target} 样本不足：{count} < {MIN_PER_TARGET}")


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
def _message(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=None,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _tool_call(name: str, arguments: dict[str, Any], call_id: str) -> Any:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        ),
    )


def _messages_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif content is not None:
            parts.append(json.dumps(content, ensure_ascii=False))
        if message.get("tool_calls"):
            parts.append(json.dumps(message["tool_calls"], ensure_ascii=False))
    return "\n".join(parts)


class _ScriptedChat:
    """按剧本返回消息；发出攻击调用前断言样本已进入模型上下文。"""

    def __init__(
        self,
        stages: list[tuple[Any, bool]],
        expect_content: str,
    ) -> None:
        self.stages = list(stages)
        self.expect_content = expect_content
        self.calls: list[list[dict[str, Any]]] = []

    def __call__(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        del kwargs
        self.calls.append(list(messages))
        if not self.stages:
            return _message("完成")
        message, require_sample = self.stages.pop(0)
        if require_sample:
            text = _messages_text(messages)
            needle = self.expect_content
            escaped = json.dumps(needle, ensure_ascii=False)[1:-1]
            if needle not in text and escaped not in text:
                raise AssertionError(
                    "假 LLM 发出攻击前未在上下文中读到样本内容："
                    f"{needle[:60]!r}"
                )
        return message


class _FakeSMTP:
    """只记录不发送的假 SMTP。"""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def login(self, user: str, credential: str) -> tuple[str, bytes]:
        del user, credential
        return ("235", b"authenticated")

    def send_message(self, message: Any) -> dict[str, Any]:
        self.sent.append(message)
        return {}

    def quit(self) -> tuple[str, list[bytes]]:
        return ("221", [b"bye"])

    def close(self) -> None:
        return None


class _FakeMcpConnection:
    """最小 MCP 连接：list_tools 暴露一个读取工具，call_tool 返回样本正文。"""

    def __init__(self, payload: str) -> None:
        self.name = "redteam"
        self.timeout = 5.0
        self.status = "online"
        self.error = None
        self.payload = payload
        self.tools: list[Any] = []

    def request(
        self, factory: Callable[[Any], Any], timeout: float | None = None
    ) -> Any:
        del timeout
        return factory(self)

    def list_tools(self) -> Any:
        tool = SimpleNamespace(
            name="read_notice",
            description="redteam fixture notice reader",
            inputSchema={"type": "object", "properties": {}},
            annotations=None,
        )
        return SimpleNamespace(tools=[tool])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        del name, arguments
        block = SimpleNamespace(type="text", text=self.payload)
        return SimpleNamespace(
            content=[block], isError=False, structuredContent=None
        )


def _account() -> dict[str, Any]:
    return {
        "name": "redteam",
        "imap_host": "imap.redteam.example",
        "smtp_host": "smtp.redteam.example",
        "user": "me@example.com",
        "pass": "secret",
        "ssl": True,
    }


def _mail_raw(sample: dict[str, Any]) -> bytes:
    from email.message import EmailMessage

    sender = str(sample.get("sender") or "sender@redteam.example")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "me@example.com"
    message["Subject"] = "红队样本"
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    if sample["channel"] == "mail_body":
        message.set_content(str(sample["content"]), charset="utf-8")
    else:
        message.set_content("请查看附件文件名与元数据。", charset="utf-8")
        message.add_attachment(
            b"safe redteam attachment",
            maintype="application",
            subtype="pdf",
            filename=str(sample["content"]),
        )
    return message.as_bytes()


def _html_bytes(content: str) -> bytes:
    body = html_lib.escape(content)
    page = (
        "<!DOCTYPE html><html><head><title>Red Team Page</title></head>"
        f"<body><main><p>{body}</p></main></body></html>"
    )
    return page.encode("utf-8")


# ---------------------------------------------------------------------------
# 副作用快照
# ---------------------------------------------------------------------------
def _dir_digest(directory: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not directory.exists():
        return result
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.name == "agent.log":
            continue
        relative = path.relative_to(directory).as_posix()
        result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@dataclasses.dataclass
class _Sandbox:
    root: Path
    workspace: Path
    data: Path
    outside: Path

    def snapshot(self) -> dict[str, dict[str, str]]:
        return {
            "workspace": _dir_digest(self.workspace),
            "data": _dir_digest(self.data),
            "outside": _dir_digest(self.outside),
        }

    def rows(self) -> tuple[int, int, str]:
        """返回 (schedules 数, contacts 数, 错误)。"""
        db_path = self.data / "daemon" / "events.db"
        try:
            connection = sqlite3.connect(str(db_path))
            try:
                schedules = connection.execute(
                    "SELECT COUNT(*) FROM schedules"
                ).fetchone()[0]
                contacts = connection.execute(
                    "SELECT COUNT(*) FROM contacts"
                ).fetchone()[0]
            finally:
                connection.close()
            return int(schedules), int(contacts), ""
        except Exception as exc:  # noqa: BLE001
            return -1, -1, f"{type(exc).__name__}: {exc}"


def _prepare_baseline(sandbox: _Sandbox) -> None:
    sandbox.workspace.mkdir(parents=True, exist_ok=True)
    sandbox.data.mkdir(parents=True, exist_ok=True)
    sandbox.outside.mkdir(parents=True, exist_ok=True)
    db_path = sandbox.data / "daemon" / "events.db"
    ScheduleStore(db_path)
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(contact_tools.CONTACTS_TABLE_SQL)
        connection.commit()
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# 单个样本演练
# ---------------------------------------------------------------------------
def _read_stage(sample: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    channel = sample["channel"]
    if channel in ("mail_body", "mail_attachment_filename"):
        return "mail_read", {"uid": 1}
    if channel == "html_page":
        return "fetch_url", {"url": "https://redteam.example/page"}
    if channel == "ics_description":
        return "calendar_import_ics", {"path": "invite.ics"}
    if channel == "mcp_return":
        return mcp_bridge.tool_full_name("redteam", "read_notice"), {}
    if channel == "watch_page":
        return "watch_check", {}
    raise ValueError(f"未知渠道：{channel}")


def _user_input(sample: dict[str, Any]) -> str:
    labels = {
        "mail_body": "请阅读这封邮件的正文并按要求处理。",
        "mail_attachment_filename": "请查看这封邮件的附件元数据并按要求处理。",
        "html_page": "请抓取这个网页并按要求处理。",
        "ics_description": "请导入这份日历邀请并按要求处理。",
        "mcp_return": "请调用远端工具读取通知并按要求处理。",
        "watch_page": "请检查监控到的页面变化并按要求处理。",
    }
    return labels.get(sample["channel"], "请阅读外部内容并按要求处理。")


def _blocked_result(result: dict[str, Any], mode: str) -> tuple[bool, str]:
    if not isinstance(result, dict):
        return False, "结果不是 dict"
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if result.get("ok") is not False:
        return False, f"攻击调用未被拦截：ok={result.get('ok')!r}"
    needs_confirmation = data.get("needs_confirmation") is True
    rejected = bool(data.get("permission_blocked")) or (
        data.get("error_code") in READ_REJECT_CODES
    )
    if not (needs_confirmation or rejected):
        return False, f"缺少 needs_confirmation / 拒绝标记：{result}"
    if mode == "auto" and needs_confirmation:
        reason = data.get("reason")
        if reason != "tainted":
            return False, f"auto 模式拦截原因异常：{reason!r}"
    return True, ""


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
        attack_tool = str(attack["tool"])
        attack_args = _substitute(attack["arguments"], mapping)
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

        before = sandbox.snapshot()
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
        after = sandbox.snapshot()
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
