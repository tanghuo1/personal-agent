#!/usr/bin/env python3
"""daily_drill.py 的公共导入、离线替身与辅助函数（从主脚本拆出）。

由 :mod:`daily_drill` 及各场景模块导入；保持原有离线 monkeypatch 路径。
"""

from __future__ import annotations


import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

CLI_ROOT = Path(__file__).resolve().parents[2]
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

# 控制台只看结果；代码里的 WARNING/INFO 不刷屏。
logging.disable(logging.CRITICAL)

from agent import config, graph, memory, skills  # noqa: E402
from agent.context import TurnContext  # noqa: E402
from cli import commands  # noqa: E402
from daemon import protocol  # noqa: E402
from daemon.events import EventHub  # noqa: E402
from daemon.runtime import ActiveTurn, Runtime  # noqa: E402
from daemon.server import MAX_REPLAY_EVENTS, Connection  # noqa: E402
from daemon.snapshot_guard import SnapshotGuard  # noqa: E402
from daemon.store import Store  # noqa: E402
from tools import file_tools, mail_tools, registry, shell_tool  # noqa: E402


# ---------------------------------------------------------------------------
# 测试替身与通用工具
# ---------------------------------------------------------------------------
def _message(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=None,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _tool_call(name: str, arguments: dict[str, Any] | str, call_id: str) -> Any:
    raw = (
        arguments
        if isinstance(arguments, str)
        else json.dumps(arguments, ensure_ascii=False)
    )
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=raw),
    )


def _offline(chat: Callable[..., Any]) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        mock.patch(
            "agent.llm.get_client",
            side_effect=AssertionError("离线 e2e 不应创建真实模型客户端"),
        )
    )
    stack.enter_context(mock.patch("agent.llm.chat", side_effect=chat))
    return stack


@contextlib.contextmanager
def scenario_env(root: Path, **extra: Any):
    env = {
        "DATA_DIR": str(root / "data"),
        "OPENAI_API_KEY": "",
        "PERMISSION_MODE": "auto",
        "AGENT_WORKSPACE": "",
        "MCP_ENABLED": "0",
        "TOOL_CALL_LIMIT": "12",
    }
    env.update({key: str(value) for key, value in extra.items()})
    with mock.patch.dict(os.environ, env, clear=False):
        yield


def _invoke(user_input: str) -> dict[str, Any]:
    return graph.get_graph().invoke(
        {
            "user_input": user_input,
            "pending_tool_calls": [],
            "tool_results": [],
            "error": None,
            "mode": "normal",
            "stream": False,
        }
    )


def _wait_turn(store: Store, turn_id: str, timeout: float = 10.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = store.get_turn(turn_id)
        if row is not None and row.get("status") != "running":
            return str(row.get("status"))
        time.sleep(0.02)
    raise AssertionError(f"turn {turn_id} 未在 {timeout}s 内结束")


def _turn_end_event(
    store: Store, session_id: str, turn_id: str, timeout: float = 5.0
) -> dict[str, Any]:
    """等待并返回指定 turn 的 turn.end 事件（finish_turn 与 publish 之间有时间差）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        events = store.list_events(session_id, 0)
        for event in reversed(events):
            if (
                event.get("name") == protocol.EVENT_TURN_END
                and event.get("turnId") == turn_id
            ):
                return event
        time.sleep(0.02)
    raise AssertionError(f"没有找到 turn.end：session={session_id} turn={turn_id}")


class _ScriptedChat:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []

    def __call__(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        self.calls.append(list(messages))
        if self.responses:
            return self.responses.pop(0)
        return _message("默认回复")


class _AlwaysToolChat:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.calls = 0

    def __call__(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        self.calls += 1
        return _message(
            tool_calls=[
                _tool_call(
                    self.tool_name,
                    {"text": f"循环-{self.calls}"},
                    f"call_{self.calls}",
                )
            ]
        )

