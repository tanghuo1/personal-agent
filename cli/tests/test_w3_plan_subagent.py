"""W3 阶段 III 验收：Plan 模式 / 全局权限分级 / 轻量子代理。

覆盖 ``MASTER-PLAN-2026-12-01.md`` 阶段 III 的三项 P1：

- #11 Plan 模式：``/plan`` 进入只读规划态（mutating 工具 schema 不下发且调用被拒、
  系统提示追加规划约束），``/apply`` 恢复；Footer 显示「计划模式」；
- #12 权限分级：``ToolSpec.mutating`` / ``confirm_required`` 标注 +
  ``check_tool_permission`` 统一分发前拦截（readonly / ask / auto × 写文件 / shell / 待办）；
- #13 轻量子代理：``spawn_subagent`` 在进程内以只读工具子集跑一次独立对话，
  最长 60s、最大深度 1，异常/超时降级为可读 ``ok: false``。

隔离方式：``DATA_DIR`` 与 ``config.PROJECT_ROOT`` 都指向临时目录，
模型层用 ``agent.llm.chat`` 假实现（离线、不联网、不写仓库文件）。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from agent import graph as graph_module
from agent import subagents
from cli import commands as command_module
from cli import render
from tools import registry


def make_tool_call(name: str, arguments: str, call_id: str) -> dict:
    """构造与 OpenAI chat.completions tool_call 一致的消息片段。"""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def initial_state(user_input: str, **extra: object) -> dict:
    """构造一次对话图运行的初始状态（可附加 mode / allowed_tools 等）。"""
    state = {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }
    state.update(extra)
    return state


class TempWorkspaceCase(unittest.TestCase):
    """公共装置：临时 DATA_DIR / PROJECT_ROOT，避免触碰仓库文件。"""

    def setUp(self) -> None:
        from agent import config

        self.config = config
        self.root = Path(tempfile.mkdtemp(prefix="agent-w3-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root / "data"), "NO_COLOR": "1"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        root_patch = patch.object(config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)


# ---------------------------------------------------------------------------
# 1）全局权限分级：工具标注 + 分发前闸门矩阵
# ---------------------------------------------------------------------------
class ToolSpecPermissionTests(TempWorkspaceCase):
    """``ToolSpec`` 的 mutating / confirm_required 标注。"""

    WRITE_TOOLS = ("write_file", "edit_file", "run_shell")
    TODO_TOOLS = ("add_todo", "complete_todo")
    READONLY_TOOLS = (
        "read_text_file",
        "list_dir",
        "list_todos",
        "summarize_items",
        "load_skill",
    )

    def test_mutating_flags_match_design(self) -> None:
        """写文件 / shell / 待办写标 mutating；只读工具不标。"""
        for name in (*self.WRITE_TOOLS, *self.TODO_TOOLS):
            with self.subTest(tool=name):
                self.assertIs(registry.TOOL_REGISTRY[name].mutating, True)
        for name in self.READONLY_TOOLS:
            with self.subTest(tool=name):
                self.assertIs(registry.TOOL_REGISTRY[name].mutating, False)

    def test_confirm_required_only_for_high_risk_writes(self) -> None:
        """ask 模式需要确认的只有写文件与 shell；待办类低风险写不需要。"""
        for name in self.WRITE_TOOLS:
            with self.subTest(tool=name):
                self.assertIs(registry.TOOL_REGISTRY[name].confirm_required, True)
        for name in self.TODO_TOOLS:
            with self.subTest(tool=name):
                self.assertIs(registry.TOOL_REGISTRY[name].confirm_required, False)

    def test_spawn_subagent_is_registered_and_not_mutating(self) -> None:
        """子代理工具对模型可见，但不算 mutating（只跑只读子对话）。"""
        spec = registry.TOOL_REGISTRY["spawn_subagent"]
        self.assertIs(spec.mutating, False)
        names = {item["function"]["name"] for item in registry.get_tool_schemas()}
        self.assertIn("spawn_subagent", names)


class PermissionGateTests(TempWorkspaceCase):
    """``check_tool_permission``：readonly / ask / auto × 写文件 / shell / 待办。"""

    def gate(self, name: str, params: dict, **kwargs: Any) -> dict | None:
        return registry.check_tool_permission(name, params, **kwargs)

    def assert_denied(
        self, result: dict | None, *, text: str, blocked: str | None = None
    ) -> None:
        self.assertIsNotNone(result, "权限闸门竟然放行了")
        assert result is not None
        self.assertIs(result["ok"], False)
        self.assertIn(text, result["message"])
        if blocked is not None:
            self.assertEqual(result["data"].get("permission_blocked"), blocked)

    def test_readonly_rejects_write_file_shell_and_todo(self) -> None:
        """readonly：mutating 工具一律拒绝（含低风险待办写）。"""
        cases = (
            ("write_file", {"path": "x.txt", "content": "x"}),
            ("edit_file", {"path": "x.txt", "old": "a", "new": "b"}),
            ("run_shell", {"command": "echo hi"}),
            ("add_todo", {"text": "待办"}),
            ("complete_todo", {"id": "todo_1"}),
        )
        for name, params in cases:
            with self.subTest(tool=name):
                result = self.gate(name, params, permission_mode="readonly")
                self.assert_denied(result, text="只读模式", blocked="readonly")

    def test_readonly_allows_readonly_tools(self) -> None:
        """readonly：只读工具不受影响。"""
        for name, params in (
            ("read_text_file", {"path": "README.md"}),
            ("list_dir", {}),
            ("list_todos", {}),
            ("summarize_items", {"items": ["a"]}),
        ):
            with self.subTest(tool=name):
                self.assertIsNone(self.gate(name, params, permission_mode="readonly"))

    def test_ask_requires_confirm_for_write_file(self) -> None:
        """ask：写文件需真实审批；模型自带 confirm=true 不放行。"""
        params = {"path": "ask.txt", "content": "x"}
        result = self.gate("write_file", params, permission_mode="ask")
        self.assert_denied(result, text="需要用户确认")
        assert result is not None
        self.assertIs(result["data"].get("needs_confirmation"), True)
        self.assertEqual(result["data"].get("action"), "write_file")
        self.assertEqual(result["data"].get("path"), "ask.txt")

        # 真实审批通过后才放行。
        self.assertIsNone(
            self.gate("write_file", params, permission_mode="ask", approved=True)
        )
        # 模型自带的 confirm 不能替代审批。
        self.assertIsNotNone(
            self.gate(
                "write_file", {**params, "confirm": True}, permission_mode="ask"
            )
        )
        # confirm=false 与省略等价。
        self.assertIsNotNone(
            self.gate(
                "write_file", {**params, "confirm": False}, permission_mode="ask"
            )
        )

    def test_ask_does_not_require_confirm_for_todo_writes(self) -> None:
        """ask：待办类低风险写不要求确认。"""
        self.assertIsNone(self.gate("add_todo", {"text": "x"}, permission_mode="ask"))
        self.assertIsNone(
            self.gate("complete_todo", {"id": "todo_1"}, permission_mode="ask")
        )

    def test_ask_shell_whitelist_needs_no_confirm_others_do(self) -> None:
        """ask：shell 白名单内免审批，白名单外需真实审批。"""
        self.assertIsNone(
            self.gate("run_shell", {"command": "git status"}, permission_mode="ask")
        )
        self.assertIsNone(
            self.gate("run_shell", {"command": "echo hi"}, permission_mode="ask")
        )
        result = self.gate(
            "run_shell", {"command": "python -c \"print(1)\""}, permission_mode="ask"
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIs(result["data"].get("needs_confirmation"), True)
        self.assertEqual(result["data"].get("command"), "python -c \"print(1)\"")
        self.assertIsNone(
            self.gate(
                "run_shell",
                {"command": "python -c \"print(1)\""},
                permission_mode="ask",
                approved=True,
            )
        )
        # 模型自带的 confirm 不放行。
        self.assertIsNotNone(
            self.gate(
                "run_shell",
                {"command": "python -c \"print(1)\"", "confirm": True},
                permission_mode="ask",
            )
        )

    def test_auto_requires_nothing(self) -> None:
        """auto：写文件 / shell 都不要求确认。"""
        self.assertIsNone(
            self.gate("write_file", {"path": "a.txt", "content": "x"}, permission_mode="auto")
        )
        self.assertIsNone(
            self.gate(
                "run_shell", {"command": "python -c \"print(1)\""}, permission_mode="auto"
            )
        )

    def test_plan_mode_blocks_mutating_but_not_readonly(self) -> None:
        """plan：mutating 工具被拒（即使权限是 auto），只读工具放行。"""
        result = self.gate(
            "write_file",
            {"path": "p.txt", "content": "x", "confirm": True},
            permission_mode="auto",
            plan_mode=True,
        )
        self.assert_denied(result, text="计划模式", blocked="plan")
        self.assertIsNone(
            self.gate(
                "read_text_file",
                {"path": "README.md"},
                permission_mode="auto",
                plan_mode=True,
            )
        )

    def test_allowed_tools_restriction_blocks_other_tools(self) -> None:
        """子代理工具子集：名单外的工具（例如 shell）被拒。"""
        result = self.gate(
            "run_shell",
            {"command": "echo hi", "confirm": True},
            permission_mode="auto",
            allowed_tools=["read_text_file", "summarize_items"],
        )
        self.assert_denied(result, text="只读工具子集", blocked="allowed_tools")
        self.assertIsNone(
            self.gate(
                "read_text_file",
                {"path": "README.md"},
                permission_mode="auto",
                allowed_tools=["read_text_file"],
            )
        )

    def test_allowed_tools_rejects_non_mutating_tools_too(self) -> None:
        """白名单先于只读放行：子代理名单外的 spawn_subagent 也必须被拒。"""
        allowed = subagents.subagent_allowed_tools()
        self.assertNotIn("spawn_subagent", allowed, "子代理名单不能包含 spawn_subagent")
        result = self.gate(
            "spawn_subagent",
            {"task": "伪造的嵌套子代理"},
            permission_mode="normal",
            allowed_tools=allowed,
        )
        self.assert_denied(result, text="只读工具子集", blocked="allowed_tools")

    def test_forged_subagent_tool_call_never_reaches_handler(self) -> None:
        """子代理被伪造调用名单外工具：分发前拒绝，handler 调用次数为 0。"""
        handler = MagicMock(return_value={"ok": True, "data": {}, "message": "不应执行"})
        with patch.object(graph_module, "_resolve_handler", return_value=handler):
            result = graph_module._execute_tool(
                "spawn_subagent",
                {"task": "伪造的嵌套子代理"},
                permission_mode="normal",
                allowed_tools=subagents.subagent_allowed_tools(),
            )
        self.assertIs(result.get("ok"), False)
        self.assertEqual(result.get("data", {}).get("permission_blocked"), "allowed_tools")
        handler.assert_not_called()

    def test_allowed_tools_do_not_bypass_readonly_or_plan(self) -> None:
        """白名单只缩窄范围，不放宽 readonly / 计划模式的拦截。"""
        allowed = ["write_file"]
        readonly = self.gate(
            "write_file",
            {"path": "ro.txt", "content": "x"},
            permission_mode="readonly",
            allowed_tools=allowed,
        )
        self.assert_denied(readonly, text="只读模式", blocked="readonly")
        plan = self.gate(
            "write_file",
            {"path": "plan.txt", "content": "x"},
            permission_mode="auto",
            plan_mode=True,
            allowed_tools=allowed,
        )
        self.assert_denied(plan, text="计划模式", blocked="plan")


class SchemaFilterTests(TempWorkspaceCase):
    """``get_tool_schemas(mode=.../allowed=...)`` 过滤。"""

    MUTATING = frozenset({"write_file", "edit_file", "run_shell", "add_todo", "complete_todo"})

    def test_plan_mode_hides_mutating_tools(self) -> None:
        """计划模式：mutating 工具 schema 不下发，只读工具仍在。"""
        names = {
            item["function"]["name"]
            for item in registry.get_tool_schemas(mode="plan")
        }
        self.assertFalse(
            names & self.MUTATING, f"计划模式仍下发了写类工具：{names & self.MUTATING}"
        )
        self.assertTrue({"read_text_file", "list_dir", "summarize_items"} <= names)

    def test_normal_mode_keeps_mutating_tools(self) -> None:
        """普通模式：写类工具照常下发。"""
        names = {
            item["function"]["name"] for item in registry.get_tool_schemas(mode="normal")
        }
        self.assertTrue(self.MUTATING <= names)
        # 不传 mode 与 normal 等价（既有调用方零改动）。
        self.assertEqual(
            [item["function"]["name"] for item in registry.get_tool_schemas()],
            [item["function"]["name"] for item in registry.get_tool_schemas(mode="normal")],
        )

    def test_allowed_tools_filter(self) -> None:
        """allowed 非 None 时只下发名单内的工具（子代理）。"""
        names = [
            item["function"]["name"]
            for item in registry.get_tool_schemas(allowed=["read_text_file", "list_dir"])
        ]
        self.assertEqual(sorted(names), ["list_dir", "read_text_file"])


# ---------------------------------------------------------------------------
# 2）Plan 模式：命令 / 系统提示 / 图内拦截 / Footer
# ---------------------------------------------------------------------------
class PlanModeGraphTests(TempWorkspaceCase):
    """图内核侧：系统提示、tool_calls 拦截、schema 不下发。"""

    def test_system_prompt_mentions_plan_only_in_plan_mode(self) -> None:
        """计划模式系统提示追加「先给计划、不要执行改动」。"""
        preferences = {"name": "测试"}
        plan_prompt = graph_module._build_system_prompt(preferences, [], [], mode="plan")
        normal_prompt = graph_module._build_system_prompt(
            preferences, [], [], mode="normal"
        )
        self.assertIn("计划模式", plan_prompt)
        self.assertIn("先给计划", plan_prompt)
        self.assertIn("不要执行改动", plan_prompt)
        self.assertNotIn("计划模式", normal_prompt)

    def test_plan_mode_does_not_send_mutating_schemas(self) -> None:
        """计划模式：下发给模型的 tools 里没有 write_file / run_shell，提示含计划约束。"""
        sent: list[list[str]] = []
        prompts: list[str] = []

        def fake_chat(messages, **kwargs):
            tools = kwargs.get("tools") or []
            sent.append([item["function"]["name"] for item in tools])
            prompts.append(str(messages[0].get("content") or ""))
            return SimpleNamespace(content="计划：先读 diff，再改 config。", tool_calls=None)

        with patch("agent.llm.chat", side_effect=fake_chat):
            reply = graph_module.run_agent("给我一个改造计划", mode="plan")

        self.assertIn("计划", reply)
        self.assertTrue(sent)
        self.assertNotIn("write_file", sent[0])
        self.assertNotIn("run_shell", sent[0])
        self.assertIn("read_text_file", sent[0])
        self.assertIn("计划模式", prompts[0])

    def test_plan_mode_rejects_mutating_tool_call(self) -> None:
        """计划模式：即使模型硬要调 write_file，也被闸门拒绝（不落盘）。"""
        target = self.root / "plan-blocked.txt"
        call = make_tool_call(
            "write_file",
            json.dumps({"path": "plan-blocked.txt", "content": "x"}, ensure_ascii=False),
            "plan-write",
        )
        with patch(
            "agent.llm.chat",
            side_effect=[
                SimpleNamespace(content=None, tool_calls=[call]),
                SimpleNamespace(content="按计划先不改文件。", tool_calls=None),
            ],
        ):
            result = graph_module.build_graph().invoke(
                initial_state("直接改文件", mode="plan")
            )

        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertIn("计划模式", tool_result["message"])
        self.assertFalse(target.exists(), "计划模式竟然写入了文件")

    def test_readonly_mode_rejects_write_through_graph(self) -> None:
        """readonly 权限：图内分发前就拒绝写文件（不进入 handler）。"""
        call = make_tool_call(
            "write_file",
            json.dumps({"path": "ro.txt", "content": "x", "confirm": True}),
            "ro-write",
        )
        with patch.dict(os.environ, {"PERMISSION_MODE": "readonly"}):
            with patch(
                "agent.llm.chat",
                side_effect=[
                    SimpleNamespace(content=None, tool_calls=[call]),
                    SimpleNamespace(content="只读模式下不能写。", tool_calls=None),
                ],
            ):
                result = graph_module.build_graph().invoke(initial_state("写个文件"))

        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertIn("只读模式", tool_result["message"])
        self.assertFalse((self.root / "ro.txt").exists())

    def test_ask_mode_write_through_graph_needs_confirmation(self) -> None:
        """ask 权限：未带 confirm 的写文件在分发前返回 needs_confirmation。"""
        call = make_tool_call(
            "write_file",
            json.dumps({"path": "ask-graph.txt", "content": "x"}),
            "ask-write",
        )
        with patch.dict(os.environ, {"PERMISSION_MODE": "ask"}):
            with patch(
                "agent.llm.chat",
                side_effect=[
                    SimpleNamespace(content=None, tool_calls=[call]),
                    SimpleNamespace(content="需要你确认。", tool_calls=None),
                ],
            ):
                result = graph_module.build_graph().invoke(initial_state("写个文件"))

        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertIs(tool_result["data"].get("needs_confirmation"), True)
        self.assertFalse((self.root / "ask-graph.txt").exists())


class PlanModeCommandTests(TempWorkspaceCase):
    """/plan、/apply 命令与 Footer 模式显示。"""

    def setUp(self) -> None:
        super().setUp()
        from cli import app as app_module

        self.app_module = app_module
        self.style = render.Style(enabled=False)
        self.session = app_module.Session(10)
        self.ctx = command_module.CommandContext(session=self.session, style=self.style)

    def test_plan_command_enters_plan_mode(self) -> None:
        """/plan：回显固定文案并把会话模式切到 plan。"""
        outcome = command_module.dispatch("plan", "", self.ctx)
        self.assertIn("已进入计划模式", outcome.output)
        self.assertIn("/apply 退出", outcome.output)
        self.assertIn("写文件/执行命令被禁用", outcome.output)
        self.assertEqual(self.session.mode, "plan")
        self.assertEqual(command_module.current_session_mode(self.ctx), "plan")

    def test_apply_command_restores_normal_mode(self) -> None:
        """/apply：退出计划模式回到 normal。"""
        command_module.dispatch("plan", "", self.ctx)
        outcome = command_module.dispatch("apply", "", self.ctx)
        self.assertIn("已退出计划模式", outcome.output)
        self.assertEqual(self.session.mode, "normal")
        # 本来不在计划模式：不报错，只回显状态。
        again = command_module.dispatch("apply", "", self.ctx)
        self.assertIn("当前不在计划模式", again.output)

    def test_plan_and_apply_are_listed_in_help(self) -> None:
        """两个命令出现在 /help 表（补全同源）。"""
        names = [name for name, _ in command_module.COMMAND_HELP]
        self.assertIn("plan", names)
        self.assertIn("apply", names)

    def test_run_round_passes_plan_mode_to_kernel(self) -> None:
        """计划模式下 _run_round 把 mode="plan" 写进内核；普通模式保持旧调用形态。"""
        with patch.object(self.app_module, "run_agent", return_value="ok") as fake:
            self.app_module._run_round(
                "看看文件", self.session, self.style, observer=lambda e, p: None
            )
        fake.assert_called_once_with("看看文件")

        self.session.mode = "plan"
        with patch.object(self.app_module, "run_agent", return_value="ok") as fake:
            self.app_module._run_round(
                "看看文件", self.session, self.style, observer=lambda e, p: None
            )
        fake.assert_called_once_with("看看文件", mode="plan")

    def test_footer_env_line_shows_plan_mode(self) -> None:
        """Footer 环境行在计划模式显示「计划模式」，并参与去重签名。"""
        from cli import fragments

        def plain(text: str) -> str:
            return fragments.strip_ansi(text)

        self.assertNotIn("计划模式", plain(self.app_module._env_line()))
        self.assertIn("计划模式", plain(self.app_module._env_line("plan")))

        footer = plain(
            self.app_module._footer_bar(
                self.style,
                pending=0,
                with_context=True,
                width=120,
                mode="plan",
            )
        )
        self.assertIn("计划模式", footer, f"Footer 未显示计划模式：{footer!r}")

        self.assertNotEqual(
            self.app_module._footer_env_signature("main", 120, "plan"),
            self.app_module._footer_env_signature("main", 120),
            "计划模式切换后 Footer 环境签名未变化，会复用旧环境行",
        )


# ---------------------------------------------------------------------------
# 3）轻量子代理
# ---------------------------------------------------------------------------
class SubagentTests(TempWorkspaceCase):
    """``spawn_subagent``：子回复、工具子集、深度限制、超时与异常降级。"""

    def setUp(self) -> None:
        super().setUp()
        subagents._set_depth(0)
        self.addCleanup(subagents._set_depth, 0)

    def test_subagent_returns_reply_with_readonly_tools(self) -> None:
        """fake llm 下 spawn 返回子回复，且只下发只读工具子集。"""
        tools_sent: list[list[str]] = []

        def fake_chat(messages, **kwargs):
            tools_sent.append(
                [item["function"]["name"] for item in (kwargs.get("tools") or [])]
            )
            return SimpleNamespace(content="子代理结论：要点有三条。", tool_calls=None)

        with patch("agent.llm.chat", side_effect=fake_chat):
            result = subagents.spawn_subagent({"task": "整理这三个文件的要点"})

        self.assertIs(result["ok"], True, result["message"])
        self.assertIn("子代理结论", result["data"]["reply"])
        self.assertEqual(result["data"]["depth"], 1)
        self.assertIn("子代理已完成", result["message"])
        self.assertEqual(result["data"]["allowed_tools"], subagents.subagent_allowed_tools())

        self.assertTrue(tools_sent, "子代理没有带工具 schema 调模型")
        sent = set(tools_sent[0])
        for blocked in ("write_file", "edit_file", "run_shell", "add_todo", "spawn_subagent"):
            self.assertNotIn(blocked, sent, f"子代理竟然拿到了 {blocked}")
        self.assertIn("read_text_file", sent)
        self.assertIn("summarize_items", sent)

    def test_subagent_does_not_persist_history(self) -> None:
        """子代理不写 data/history.json，也不改称呼偏好。"""
        history_file = Path(os.environ["DATA_DIR"]) / "history.json"

        with patch(
            "agent.llm.chat",
            return_value=SimpleNamespace(content="子代理回复。", tool_calls=None),
        ):
            result = subagents.spawn_subagent({"task": "读一下 README"})

        self.assertIs(result["ok"], True, result["message"])
        self.assertFalse(
            history_file.exists() and history_file.read_text(encoding="utf-8").strip(),
            "子代理写入了持久化对话历史",
        )

    def test_depth_limit_blocks_nested_spawn(self) -> None:
        """深度已达上限：spawn 直接返回可读失败，不再跑内核。"""
        subagents._set_depth(1)
        with patch("agent.graph.run_agent") as fake:
            result = subagents.spawn_subagent({"task": "再派一个子代理"})

        self.assertIs(result["ok"], False)
        self.assertIn("嵌套深度", result["message"])
        self.assertFalse(fake.called, "深度限制失效：子代理内仍派生了子代理")

    def test_timeout_degrades_to_readable_error(self) -> None:
        """超过 SUBAGENT_TIMEOUT：返回 ok:false，不阻塞主对话。"""

        def slow_run_agent(*args, **kwargs):
            time.sleep(1.0)
            return "迟到的回复"

        with patch.object(self.config, "get_subagent_timeout", return_value=0.05):
            with patch("agent.graph.run_agent", side_effect=slow_run_agent):
                started = time.perf_counter()
                result = subagents.spawn_subagent({"task": "很慢的子任务"})
                elapsed = time.perf_counter() - started

        self.assertIs(result["ok"], False)
        self.assertIn("超时", result["message"])
        self.assertLess(elapsed, 0.9, "超时未生效，主对话被拖住")

    def test_exception_degrades_to_readable_error(self) -> None:
        """子代理内核异常：转成可读 ok:false，不抛栈。"""
        with patch("agent.graph.run_agent", side_effect=RuntimeError("注入的子代理故障")):
            result = subagents.spawn_subagent({"task": "会炸的子任务"})

        self.assertIs(result["ok"], False)
        self.assertIn("子代理执行失败", result["message"])
        self.assertIn("注入的子代理故障", result["message"])

    def test_empty_reply_degrades_to_readable_error(self) -> None:
        """子代理没有回复：返回可读失败而不是空结果。"""
        with patch("agent.graph.run_agent", return_value=""):
            result = subagents.spawn_subagent({"task": "空回复子任务"})

        self.assertIs(result["ok"], False)
        self.assertIn("没有返回任何内容", result["message"])

    def test_invalid_params_fail_readably(self) -> None:
        """参数非法：返回可读失败，不跑内核。"""
        for params, expected in (
            ("非 dict", "params 必须是 dict 类型"),
            ({}, "task 必须是非空字符串"),
            ({"task": "   "}, "task 必须是非空字符串"),
        ):
            with self.subTest(params=params):
                result = subagents.spawn_subagent(params)  # type: ignore[arg-type]
                self.assertIs(result["ok"], False)
                self.assertIn(expected, result["message"])

    def test_spawn_through_graph_returns_subagent_reply(self) -> None:
        """端到端：主对话调用 spawn_subagent，工具结果带回子代理结论。"""
        call = make_tool_call(
            "spawn_subagent",
            json.dumps({"task": "子任务标记：整理三条要点"}, ensure_ascii=False),
            "spawn-call",
        )

        def fake_chat(messages, **kwargs):
            # 主对话拿到工具结果后的第二轮：最后一条是 role=tool。
            if any(item.get("role") == "tool" for item in messages):
                return SimpleNamespace(content="主对话收到子代理结论。", tool_calls=None)
            user_text = str(messages[-1].get("content") or "")
            if "子任务标记" in user_text:
                return SimpleNamespace(content="子代理结论：三条要点。", tool_calls=None)
            return SimpleNamespace(content=None, tool_calls=[call])

        with patch("agent.llm.chat", side_effect=fake_chat):
            reply = graph_module.run_agent("派个子代理整理要点")

        self.assertEqual(reply, "主对话收到子代理结论。")


if __name__ == "__main__":
    unittest.main()
