"""阶段 2 function calling、错误兜底与单轮调用上限验收。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.graph import _build_messages, build_graph


def make_tool_call(name: str, arguments: str, call_id: str) -> dict:
    """构造与 OpenAI chat.completions tool_call 一致的消息片段。"""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def initial_state(user_input: str) -> dict:
    """构造一次对话图运行的初始状态。"""
    return {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }


class FunctionCallingTests(unittest.TestCase):
    def test_system_prompt_includes_preference_name_and_tone(self) -> None:
        """覆盖规格 3.2.4：系统提示注入称呼与语气偏好。"""
        secret = "prompt-secret-test-value"
        with patch.dict(os.environ, {"OPENAI_API_KEY": secret}):
            messages = _build_messages(
                {
                    "preferences": {
                        "name": "专属测试称呼",
                        "tone": "温和且精炼的测试语气",
                        "extra": {},
                    },
                    "history": [],
                    "todos": [],
                    "user_input": "请回复",
                }
            )

        system_prompt = messages[0]["content"]
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("专属测试称呼", system_prompt)
        self.assertIn("温和且精炼的测试语气", system_prompt)
        self.assertNotIn("OPENAI_API_KEY", system_prompt)
        self.assertNotIn(secret, system_prompt)

    def test_companion_preferences_are_injected_into_system_prompt(self) -> None:
        """覆盖 CLI v2 5.4–5.5：陪伴人设与长度/结构偏好注入提示。"""
        messages = _build_messages(
            {
                "preferences": {
                    "name": "自然称呼",
                    "persona": "companion",
                    "tone": "随和自然的个性语气",
                    "reply_length": "concise",
                    "structure": "conclusion-first",
                    "extra": {"avoid": "不要堆砌客套"},
                },
                "history": [],
                "todos": [],
                "user_input": "你好",
            }
        )
        prompt = messages[0]["content"]
        for preference in (
            "自然称呼",
            "随和自然的个性语气",
            "不要堆砌客套",
        ):
            with self.subTest(preference=preference):
                self.assertIn(preference, prompt)
        self.assertIn("简洁", prompt)
        self.assertIn("结论", prompt)

    def test_companion_preferences_persist_and_survive_reload(self) -> None:
        """覆盖 CLI v2 5.4、5.6：偏好字段保存并可从记忆层重读。"""
        from agent.memory import load_preferences, save_preferences

        preferences = {
            "name": "偏好持久化用户",
            "persona": "companion",
            "tone": "轻松直接",
            "reply_length": "concise",
            "structure": "conclusion-first",
            "extra": {"note": "延续自定义偏好"},
            "parkUnconfirmedActions": True,
        }
        with tempfile.TemporaryDirectory(
            prefix="personal-agent-prefs-"
        ) as data_dir, patch.dict(os.environ, {"DATA_DIR": data_dir}):
            save_preferences(preferences)
            self.assertEqual(load_preferences(), preferences)

    def test_default_preferences_expose_companion_fields(self) -> None:
        """覆盖 CLI v2 5.4：默认偏好中存在完整 companion 字段。"""
        from agent.memory import DEFAULT_PREFERENCES

        self.assertEqual(DEFAULT_PREFERENCES.get("persona", "companion"), "companion")
        self.assertEqual(DEFAULT_PREFERENCES.get("reply_length", "concise"), "concise")
        self.assertEqual(
            DEFAULT_PREFERENCES.get("structure", "conclusion-first"),
            "conclusion-first",
        )

    def test_default_preferences_include_companion_profile_fields(self) -> None:
        """覆盖 CLI v2 5.4：默认偏好包含随和陪伴所需字段。"""
        from agent.memory import DEFAULT_PREFERENCES

        self.assertEqual(DEFAULT_PREFERENCES.get("persona"), "companion")
        self.assertEqual(DEFAULT_PREFERENCES.get("reply_length"), "concise")
        self.assertEqual(DEFAULT_PREFERENCES.get("structure"), "conclusion-first")

    def test_model_tool_call_add_todo_triggers_tool_execution(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 1 条：无关键词时模型可触发工具。"""
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-model-choice-")
        self.addCleanup(data_dir.cleanup)
        env = {
            "DATA_DIR": data_dir.name,
            "OPENAI_API_KEY": "",
            "TOOL_CALL_LIMIT": "3",
        }
        with patch.dict(os.environ, env):
            with patch(
                "agent.llm.chat",
                side_effect=[
                    SimpleNamespace(
                        content=None,
                        tool_calls=[
                            make_tool_call(
                                "add_todo",
                                '{"text": "由模型选择的工具调用"}',
                                "model-selected-call",
                            )
                        ],
                    ),
                    SimpleNamespace(content="已记下。", tool_calls=None),
                ],
            ) as chat:
                result = build_graph().invoke(
                    initial_state("Please handle this request without route keywords")
                )

        self.assertEqual(
            [item["tool"] for item in result["tool_results"]], ["add_todo"]
        )
        self.assertTrue(result["tool_results"][0]["result"]["ok"])
        self.assertEqual(chat.call_count, 2)
        self.assertTrue(
            any(message["role"] == "tool" for message in chat.call_args_list[1].args[0])
        )

    def test_save_note_tool_is_removed_and_add_todo_is_the_write_path(self) -> None:
        """覆盖阶段 D/E P1-3：待办只经 add_todo 写入，save_note 已移除。"""
        from tools.registry import get_handler

        self.assertIsNone(get_handler("save_note"))
        self.assertIsNotNone(get_handler("add_todo"))

    def test_keyword_match_without_model_tool_call_does_not_execute_a_tool(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 1 条：工具选择不再使用关键词路由。"""
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-no-keyword-route-")
        self.addCleanup(data_dir.cleanup)
        with patch.dict(
            os.environ,
            {
                "DATA_DIR": data_dir.name,
                "OPENAI_API_KEY": "",
                "TOOL_CALL_LIMIT": "3",
            },
        ):
            with patch(
                "agent.llm.chat",
                return_value=SimpleNamespace(content="我会先直接回应。", tool_calls=None),
            ) as chat:
                with patch("agent.graph._execute_tool") as execute_tool:
                    result = build_graph().invoke(initial_state("请汇总：第一条；第二条"))

        self.assertEqual(result["reply"], "我会先直接回应。")
        chat.assert_called_once()
        self.assertFalse(execute_tool.called)

    def test_tool_calls_send_registry_schemas_to_model(self) -> None:
        """覆盖规格 3.2.1、3.2.2：模型请求携带注册表 schema。"""
        from tools.registry import get_tool_schemas

        expected_schemas = get_tool_schemas()
        self.assertTrue(expected_schemas)
        model_response = SimpleNamespace(
            content="已汇总。",
            tool_calls=[
                make_tool_call(
                    "summarize_items",
                    json.dumps({"items": ["第一条", "第二条"]}, ensure_ascii=False),
                    "schema-call",
                )
            ],
        )
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-schema-test-")
        self.addCleanup(data_dir.cleanup)
        env = {
            "DATA_DIR": data_dir.name,
            "OPENAI_API_KEY": "",
            "TOOL_CALL_LIMIT": "3",
        }
        with patch.dict(os.environ, env):
            with patch(
                "agent.llm.chat",
                side_effect=[
                    model_response,
                    SimpleNamespace(content="已汇总。", tool_calls=None),
                ],
            ) as chat:
                build_graph().invoke(initial_state("请处理一下"))

        first_request = chat.call_args_list[0]
        self.assertEqual(first_request.kwargs.get("tools"), expected_schemas)
        second_request_messages = chat.call_args_list[1].args[0]
        tool_message = next(
            message for message in second_request_messages if message["role"] == "tool"
        )
        self.assertEqual(tool_message["tool_call_id"], "schema-call")

    def run_tool_call(self, name: str, raw_arguments: str) -> tuple[dict, object]:
        """在临时记忆目录中离线运行一个模型工具调用及最终回复。"""
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-tool-call-")
        self.addCleanup(data_dir.cleanup)
        call = make_tool_call(name, raw_arguments, f"call-{self.id()}")
        model_responses = [
            SimpleNamespace(content=None, tool_calls=[call]),
            SimpleNamespace(content="已处理本次工具请求。", tool_calls=None),
        ]
        env = {
            "DATA_DIR": data_dir.name,
            "OPENAI_API_KEY": "",
            "TOOL_CALL_LIMIT": "3",
        }
        with patch.dict(os.environ, env):
            with patch("agent.llm.chat", side_effect=model_responses):
                result = build_graph().invoke(initial_state("请处理这项请求"))
        return result, data_dir

    def test_bad_json_arguments_return_tool_error_without_crashing(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 2 条：工具参数 JSON 损坏时安全降级。"""
        result, _ = self.run_tool_call("summarize_items", '{"items": [')

        self.assertTrue(result["reply"])
        self.assertEqual(len(result["tool_results"]), 1)
        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertIn("JSON", tool_result["message"])
        self.assertIsInstance(tool_result["data"], dict)

    def test_unknown_tool_returns_error_without_crashing(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 2 条：未知工具名给出统一失败结果。"""
        result, _ = self.run_tool_call("unknown_tool_for_test", "{}")

        self.assertTrue(result["reply"])
        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertIn("未知工具", tool_result["message"])

    def test_wrong_parameter_type_returns_error_without_crashing(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 2 条：工具参数类型错误时安全降级。"""
        arguments = json.dumps({"items": "应为字符串数组"}, ensure_ascii=False)
        result, _ = self.run_tool_call("summarize_items", arguments)

        self.assertTrue(result["reply"])
        tool_result = result["tool_results"][0]["result"]
        self.assertIs(tool_result["ok"], False)
        self.assertTrue(tool_result["message"])

    def test_tool_call_limit_stops_repeated_model_requests(self) -> None:
        """覆盖规格 3.2.2、3.2.5 第 3 条：单轮调用不会超过配置上限。

        预算耗尽后内核补一次不带 tools 的收尾调用：工具请求仍停在 3 次
        （2 次执行 + 1 次被丢弃），总调用数 4。
        """
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-call-limit-")
        self.addCleanup(data_dir.cleanup)
        repeated_call = make_tool_call(
            "add_todo", '{"text": "限额测试待办"}', "repeated-call"
        )
        summary_text = "预算用尽收尾：已添加 2 条待办，卡在第 3 条。"
        tool_rounds: list[int] = []
        summary_rounds: list[int] = []

        def fake_chat(messages, *args, **kwargs):
            """带 tools schema 的是工具轮；收尾调用不带 tools。"""
            if kwargs.get("tools"):
                tool_rounds.append(len(tool_rounds))
                return SimpleNamespace(content=None, tool_calls=[repeated_call])
            summary_rounds.append(len(summary_rounds))
            return SimpleNamespace(content=summary_text, tool_calls=None)

        env = {
            "DATA_DIR": data_dir.name,
            "OPENAI_API_KEY": "",
            "TOOL_CALL_LIMIT": "2",
        }
        with patch.dict(os.environ, env):
            with patch("agent.llm.chat", side_effect=fake_chat) as chat:
                result = build_graph().invoke(
                    initial_state("请处理重复工具请求"),
                    config={"recursion_limit": 20},
                )

            from agent.memory import load_todos

            todos = load_todos()

        self.assertEqual(len(result["tool_results"]), 2)
        self.assertEqual(len(tool_rounds), 3, "工具请求轮次应保持 3 次")
        self.assertEqual(len(summary_rounds), 1, "预算耗尽后应有一次收尾调用")
        self.assertEqual(chat.call_count, 4)
        self.assertEqual(len(todos), 2)
        self.assertEqual(result["reply"], summary_text)
        self.assertNotEqual(result["reply"], "工具已执行，但未能生成回复。")
        pending = result["pending_progress"]
        self.assertIsInstance(pending, dict)
        self.assertEqual(
            set(pending), {"completed", "blockedAt", "resumable", "limit", "used"}
        )
        self.assertTrue(pending.get("resumable"))


if __name__ == "__main__":
    unittest.main()
