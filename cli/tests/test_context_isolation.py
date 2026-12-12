"""TurnContext 隔离测试：模型、历史文件、工具观察者、权限模式。

不触发真实模型请求：只测状态装配与分发边界。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent import config, graph, provider
from agent.context import TurnContext


class ActiveModelTest(unittest.TestCase):
    def test_context_model_wins(self) -> None:
        state = {"context": TurnContext(model="model-a")}
        self.assertEqual(graph._active_model(state), "model-a")

    def test_blank_context_falls_back_to_process_model(self) -> None:
        with mock.patch.object(provider, "get_active_model", return_value="model-b"):
            self.assertEqual(graph._active_model({"context": TurnContext()}), "model-b")

    def test_missing_context_keeps_legacy_behavior(self) -> None:
        with mock.patch.object(provider, "get_active_model", return_value="model-c"):
            self.assertEqual(graph._active_model({}), "model-c")


class LoadStateHistoryTest(unittest.TestCase):
    def _load(self, context: TurnContext) -> dict:
        settings = SimpleNamespace(
            history_limit=10,
            history_file=Path(tempfile.gettempdir()) / "pa-test-history-none.json",
        )
        with (
            mock.patch.object(graph.config, "get_settings", return_value=settings),
            mock.patch.object(graph.memory, "load_preferences", return_value={}),
            mock.patch.object(graph.memory, "load_todos", return_value=[]),
            mock.patch.object(graph.memory, "list_facts", return_value=[]),
        ):
            return graph.load_state({"context": context})

    def test_history_file_from_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_file = Path(tmp) / "history.json"
            history_file.write_text(
                json.dumps([{"role": "user", "content": "old"}], ensure_ascii=False),
                encoding="utf-8",
            )
            state = self._load(TurnContext(history_file=history_file))
            self.assertEqual(state["history"], [{"role": "user", "content": "old"}])

    def test_context_model_loaded(self) -> None:
        state = self._load(TurnContext(model="model-x"))
        self.assertEqual(state["active_model"], "model-x")


class ReplyNodeHistoryTest(unittest.TestCase):
    def test_writes_to_context_history_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_file = Path(tmp) / "history.json"
            history_file.write_text("[]", encoding="utf-8")
            with mock.patch.object(graph, "_maybe_update_preferences"):
                graph.reply_node(
                    {
                        "user_input": "hi",
                        "reply": "yo",
                        "persist_history": True,
                        "context": TurnContext(history_file=history_file),
                    }
                )
            # P2-3：历史文件已是 JSONL，用记忆层读取（兼容旧数组）。
            from agent.memory.history import read_history

            entries = read_history(history_file)
            self.assertEqual([item["role"] for item in entries], ["user", "assistant"])
            self.assertEqual([item["content"] for item in entries], ["hi", "yo"])


class ToolObserverTest(unittest.TestCase):
    def test_local_observer_takes_precedence(self) -> None:
        seen: list[tuple[str, str]] = []
        graph.set_tool_observer(lambda event, payload: seen.append(("global", event)))
        try:
            with mock.patch.object(graph, "_resolve_handler", return_value=None):
                graph._execute_tool(
                    "unknown_tool",
                    {},
                    observer=lambda event, payload: seen.append(("local", event)),
                )
        finally:
            graph.set_tool_observer(None)
        self.assertIn(("local", "tool_end"), seen)
        self.assertFalse(any(origin == "global" for origin, _ in seen))

    def test_observer_payload_carries_call_id(self) -> None:
        payloads: list[dict] = []
        with mock.patch.object(graph, "_resolve_handler", return_value=None):
            graph._execute_tool(
                "unknown_tool",
                {},
                observer=lambda event, payload: payloads.append(payload),
                call_id="call_7",
            )
        self.assertEqual(payloads[-1].get("callId"), "call_7")


class PermissionModeTest(unittest.TestCase):
    def test_explicit_permission_mode_reaches_gate(self) -> None:
        captured: dict[str, object] = {}

        def fake_gate(name, params, **kwargs):
            captured.update(kwargs)
            return None

        with mock.patch.object(graph, "check_tool_permission", fake_gate):
            self.assertIsNone(
                graph._check_permission("write_file", {}, permission_mode="readonly")
            )
        self.assertEqual(captured.get("permission_mode"), "readonly")


class PermissionOverrideTest(unittest.TestCase):
    def test_handler_sees_turn_permission_mode(self) -> None:
        seen: dict[str, str] = {}
        before = config.get_permission_mode()

        def handler(params):
            seen["mode"] = config.get_permission_mode()
            return {"ok": True, "data": {}, "message": "done"}

        with (
            mock.patch.object(graph, "_resolve_handler", return_value=handler),
            mock.patch.object(graph, "_validate_tool_params", return_value=[]),
            mock.patch.object(graph, "check_tool_permission", return_value=None),
        ):
            result = graph._execute_tool("write_file", {}, permission_mode="auto")

        self.assertTrue(result.get("ok"))
        self.assertEqual(seen.get("mode"), "auto")
        self.assertEqual(config.get_permission_mode(), before)


class RunAgentWiringTest(unittest.TestCase):
    class FakeGraph:
        def __init__(self) -> None:
            self.initial: dict | None = None

        def invoke(self, initial: dict, config: dict | None = None) -> dict:
            self.initial = initial
            self.config = config
            return {"reply": "ok"}

    def test_context_and_observer_reach_initial_state(self) -> None:
        fake = self.FakeGraph()
        context = TurnContext(session_id="s1", model="m1")
        observer = lambda event, payload: None  # noqa: E731
        with (
            mock.patch.object(graph, "get_graph", return_value=fake),
            mock.patch.object(graph, "_ensure_mcp_registered_once"),
        ):
            self.assertEqual(
                graph.run_agent("hi", context=context, tool_observer=observer), "ok"
            )
        assert fake.initial is not None
        self.assertIs(fake.initial["context"], context)
        self.assertIs(fake.initial["tool_observer"], observer)

    def test_defaults_stay_legacy(self) -> None:
        fake = self.FakeGraph()
        with (
            mock.patch.object(graph, "get_graph", return_value=fake),
            mock.patch.object(graph, "_ensure_mcp_registered_once"),
        ):
            graph.run_agent("hi")
        assert fake.initial is not None
        self.assertIsNone(fake.initial["context"])
        self.assertIsNone(fake.initial["tool_observer"])


class RealGraphContextTest(unittest.TestCase):
    """真实 LangGraph 路径：context 必须穿过节点，而不是被通道丢弃。"""

    def test_context_model_survives_graph_nodes(self) -> None:
        captured: dict[str, object] = {}

        def fake_chat(messages, **kwargs):
            captured["model"] = kwargs.get("model")
            return SimpleNamespace(
                content="ok",
                reasoning_content=None,
                tool_calls=None,
                finish_reason="stop",
            )

        settings = SimpleNamespace(
            history_limit=10,
            tool_call_limit=3,
            history_file=Path(tempfile.gettempdir()) / "pa-test-history-none.json",
        )
        with (
            mock.patch.object(graph, "_ensure_mcp_registered_once"),
            mock.patch.object(graph.config, "get_settings", return_value=settings),
            mock.patch.object(graph.memory, "load_preferences", return_value={}),
            mock.patch.object(graph.memory, "load_todos", return_value=[]),
            mock.patch.object(graph.memory, "list_facts", return_value=[]),
            mock.patch.object(graph.llm, "chat", side_effect=fake_chat),
        ):
            reply = graph.run_agent(
                "hi",
                context=TurnContext(session_id="s1", model="model-context"),
                persist_history=False,
            )
        self.assertEqual(reply, "ok")
        self.assertEqual(captured.get("model"), "model-context")


class ConcurrentIsolationTest(unittest.TestCase):
    def test_two_contexts_do_not_share_model_or_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files = [Path(tmp) / "a.json", Path(tmp) / "b.json"]
            for index, path in enumerate(files):
                path.write_text(
                    json.dumps([{"role": "user", "content": f"h{index}"}]),
                    encoding="utf-8",
                )
            contexts = [
                TurnContext(session_id=f"s{index}", model=f"m{index}", history_file=path)
                for index, path in enumerate(files)
            ]
            settings = SimpleNamespace(history_limit=10)
            with (
                mock.patch.object(graph.config, "get_settings", return_value=settings),
                mock.patch.object(graph.memory, "load_preferences", return_value={}),
                mock.patch.object(graph.memory, "load_todos", return_value=[]),
                mock.patch.object(graph.memory, "list_facts", return_value=[]),
            ):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    states = list(pool.map(lambda ctx: graph.load_state({"context": ctx}), contexts))
            self.assertEqual([state["active_model"] for state in states], ["m0", "m1"])
            self.assertEqual(
                [state["history"][0]["content"] for state in states], ["h0", "h1"]
            )


if __name__ == "__main__":
    unittest.main()
