"""W2-B：thinking / reasoning 数据源验收。

全部离线：用假的 OpenAI 客户端伪造 chunk 序列，不打真实网络。

覆盖：
- 流式 ``delta.reasoning_content`` / ``delta.reasoning`` 分片拼接成
  ``reasoning_content``；
- 回调顺序（``on_reasoning`` 与 ``on_chunk`` 按流里的先后交错）；
- 没有推理内容时不触发 ``on_reasoning``；
- 非流式路径行为不变（仍返回原始 message 对象）；
- usage 里可选的 ``reasoning_tokens``；
- graph 穿透：``on_reasoning`` 原样透传，工具轮之后的下一轮继续支持；
- 配置项 ``THINKING_LEVEL`` / ``SHOW_THINKING``。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent import config, graph, llm


# ---------------------------------------------------------------------------
# 假客户端与 chunk 构造
# ---------------------------------------------------------------------------
def make_chunk(
    content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
    reasoning: str | None = None,
    reasoning_field: str = "reasoning_content",
) -> SimpleNamespace:
    """构造一个与 openai ``ChatCompletionChunk`` 同构的 chunk。

    ``reasoning_field`` 指定推理字段名（``reasoning_content`` 或 ``reasoning``）；
    为 None 时 delta 上干脆没有这个属性（模拟不支持推理的网关）。
    """
    delta_kwargs: dict[str, Any] = {"content": content, "tool_calls": tool_calls}
    if reasoning is not None:
        delta_kwargs[reasoning_field] = reasoning
    delta = SimpleNamespace(**delta_kwargs)
    choice = SimpleNamespace(index=0, delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


def make_tool_fragment(
    index: int = 0,
    call_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
) -> SimpleNamespace:
    """构造一个 ``delta.tool_calls`` 分片。"""
    function = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=call_id, type="function", function=function)


def make_full_response(
    content: str | None = "整段回复",
    tool_calls: list[Any] | None = None,
    finish_reason: str = "stop",
    usage: Any = None,
    reasoning: str | None = None,
) -> SimpleNamespace:
    """构造一个非流式 ``ChatCompletion`` 同构响应。"""
    message_kwargs: dict[str, Any] = {"content": content, "tool_calls": tool_calls}
    if reasoning is not None:
        message_kwargs["reasoning_content"] = reasoning
    message = SimpleNamespace(**message_kwargs)
    choice = SimpleNamespace(index=0, message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


class FakeCompletions:
    """假的 ``client.chat.completions``，按调用顺序返回预设结果。"""

    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self._results:
            raise AssertionError("FakeCompletions 没有更多预设结果")
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeClient:
    """假的 OpenAI 客户端。"""

    def __init__(self, results: list[Any]) -> None:
        self.completions = FakeCompletions(results)
        self.chat = SimpleNamespace(completions=self.completions)


class ReasoningTestCase(unittest.TestCase):
    """用例基类：隔离配置、连接与用量快照。"""

    def setUp(self) -> None:
        llm.reset_usage()
        llm.reset_metrics()
        self.addCleanup(llm.reset_usage)
        self.addCleanup(llm.reset_metrics)
        self.data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-w2-reasoning-")
        self.addCleanup(self.data_dir.cleanup)
        patcher = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.data_dir.name,
                "OPENAI_API_KEY": "",
                # 本文件断言上游调用次数；关闭每轮后的事实自动提炼，避免多一次调用。
                "MEMORY_AUTOEXTRACT_ENABLED": "0",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_client(self, results: list[Any]) -> FakeClient:
        """让 ``llm.get_client`` 返回假客户端（离线）。"""
        client = FakeClient(results)
        patcher = patch("agent.llm.get_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = patch(
            "agent.llm._connection_settings",
            return_value=("http://gateway.local/v1", "test-token", True, "test"),
        )
        settings.start()
        self.addCleanup(settings.stop)
        return client

    def make_callbacks(self, events: list[tuple]) -> llm.StreamCallbacks:
        """把事件收集到列表里的回调集合（含 on_reasoning）。"""

        def on_chunk(text: str) -> None:
            events.append(("chunk", text))

        def on_first_content(ts: float) -> None:
            events.append(("first_content", ts))

        def on_tool_state(name: str, state: str) -> None:
            events.append(("tool_state", name, state))

        def on_reasoning(text: str) -> None:
            events.append(("reasoning", text))

        return llm.StreamCallbacks(
            on_chunk=on_chunk,
            on_first_content=on_first_content,
            on_tool_state=on_tool_state,
            on_reasoning=on_reasoning,
        )

    def chat(self, **kwargs: Any) -> Any:
        """调用 ``llm.chat``（固定离线参数）。"""
        return llm.chat(
            [{"role": "user", "content": "你好"}],
            model="test-model",
            **kwargs,
        )


# ---------------------------------------------------------------------------
# 推理分片拼接
# ---------------------------------------------------------------------------
class ReasoningConcatenationTests(ReasoningTestCase):
    """``delta.reasoning_content`` 分片拼成完整的 reasoning_content。"""

    def test_reasoning_fragments_are_concatenated(self) -> None:
        """多段推理分片按顺序拼接成完整推理文本。"""
        self.use_client(
            [
                [
                    make_chunk(reasoning="先想想，"),
                    make_chunk(reasoning="再回答。"),
                    make_chunk(content="答案", finish_reason="stop"),
                ]
            ]
        )
        message = self.chat(stream=True)

        self.assertEqual(message.reasoning_content, "先想想，再回答。")
        # 正文不受影响。
        self.assertEqual(message.content, "答案")

    def test_reasoning_only_stream_has_empty_content(self) -> None:
        """只有推理、没有正文时：推理照常拼接，正文为空。"""
        self.use_client([[make_chunk(reasoning="只有推理", finish_reason="stop")]])
        message = self.chat(stream=True)

        self.assertEqual(message.reasoning_content, "只有推理")
        self.assertIsNone(message.content)

    def test_reasoning_field_alias_is_supported(self) -> None:
        """``delta.reasoning``（另一种网关写法）同样被识别。"""
        self.use_client(
            [[make_chunk(reasoning="别名推理", reasoning_field="reasoning")]]
        )
        message = self.chat(stream=True)

        self.assertEqual(message.reasoning_content, "别名推理")

    def test_reasoning_before_content_is_kept_separate(self) -> None:
        """推理先到、正文后到时两者不互相污染。"""
        self.use_client(
            [
                [
                    make_chunk(reasoning="思考中"),
                    make_chunk(content="结论"),
                ]
            ]
        )
        message = self.chat(stream=True)

        self.assertEqual(message.reasoning_content, "思考中")
        self.assertEqual(message.content, "结论")

    def test_stream_without_reasoning_has_empty_reasoning_content(self) -> None:
        """没有推理内容时 reasoning_content 为空串。"""
        self.use_client([[make_chunk(content="普通回复")]])
        message = self.chat(stream=True)

        self.assertEqual(message.reasoning_content, "")
        self.assertEqual(message.content, "普通回复")


# ---------------------------------------------------------------------------
# 回调契约
# ---------------------------------------------------------------------------
class ReasoningCallbackTests(ReasoningTestCase):
    """``on_reasoning`` 回调契约。"""

    def test_reasoning_callback_fires_with_each_fragment(self) -> None:
        """每段推理分片广播一次 on_reasoning。"""
        self.use_client(
            [
                [
                    make_chunk(reasoning="甲"),
                    make_chunk(reasoning="乙"),
                ]
            ]
        )
        events: list[tuple] = []
        self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(
            [event for event in events if event[0] == "reasoning"],
            [("reasoning", "甲"), ("reasoning", "乙")],
        )

    def test_reasoning_and_content_callbacks_interleave_in_stream_order(self) -> None:
        """推理与正文的回调按流里的先后交错，不分组。"""
        self.use_client(
            [
                [
                    make_chunk(reasoning="想1"),
                    make_chunk(content="答1"),
                    make_chunk(reasoning="想2"),
                    make_chunk(content="答2"),
                ]
            ]
        )
        events: list[tuple] = []
        self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(
            [event for event in events if event[0] in ("reasoning", "chunk")],
            [
                ("reasoning", "想1"),
                ("chunk", "答1"),
                ("reasoning", "想2"),
                ("chunk", "答2"),
            ],
        )

    def test_no_reasoning_means_no_reasoning_callback(self) -> None:
        """没有推理内容时完全不触发 on_reasoning。"""
        self.use_client([[make_chunk(content="无推理"), make_chunk(content="后续")]])
        events: list[tuple] = []
        self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual([event for event in events if event[0] == "reasoning"], [])
        # 其它回调不受影响。
        self.assertEqual(
            [event for event in events if event[0] == "chunk"],
            [("chunk", "无推理"), ("chunk", "后续")],
        )

    def test_reasoning_does_not_trigger_first_content(self) -> None:
        """推理不算“首个内容”：TTFT 仍由正文决定。"""
        self.use_client([[make_chunk(reasoning="只有推理"), make_chunk(content="正文")]])
        events: list[tuple] = []
        self.chat(stream=True, callbacks=self.make_callbacks(events))

        kinds = [event[0] for event in events]
        self.assertEqual(kinds.index("reasoning"), 0)
        self.assertEqual(kinds.index("first_content"), 1)
        self.assertEqual(kinds.index("chunk"), 2)

    def test_reasoning_callback_error_does_not_break_stream(self) -> None:
        """on_reasoning 抛异常时，模型内容仍完整返回。"""
        self.use_client(
            [[make_chunk(reasoning="会炸"), make_chunk(content="正文", finish_reason="stop")]]
        )

        def boom(_text: str) -> None:
            raise RuntimeError("展示层炸了")

        with self.assertLogs("agent.llm", level="WARNING") as captured:
            message = self.chat(
                stream=True, callbacks=llm.StreamCallbacks(on_reasoning=boom)
            )

        self.assertEqual(message.content, "正文")
        self.assertEqual(message.reasoning_content, "会炸")
        self.assertTrue(any("回调异常" in line for line in captured.output))

    def test_callbacks_without_on_reasoning_still_work(self) -> None:
        """旧回调集合（没有 on_reasoning）照常工作，向后兼容。"""
        self.use_client([[make_chunk(reasoning="推理"), make_chunk(content="正文")]])
        chunks: list[str] = []
        message = self.chat(
            stream=True, callbacks=llm.StreamCallbacks(on_chunk=chunks.append)
        )

        self.assertEqual(chunks, ["正文"])
        self.assertEqual(message.reasoning_content, "推理")

    def test_dict_callbacks_support_on_reasoning(self) -> None:
        """字典形态的回调注册表也能带 on_reasoning。"""
        self.use_client([[make_chunk(reasoning="字典推理")]])
        seen: list[str] = []
        self.chat(stream=True, callbacks={"on_reasoning": seen.append})

        self.assertEqual(seen, ["字典推理"])

    def test_object_callbacks_support_on_reasoning(self) -> None:
        """带同名属性的对象形态回调注册表也能带 on_reasoning。"""
        self.use_client([[make_chunk(reasoning="对象推理")]])
        seen: list[str] = []

        class Registry:
            def on_reasoning(self, text: str) -> None:
                seen.append(text)

        self.chat(stream=True, callbacks=Registry())
        self.assertEqual(seen, ["对象推理"])


# ---------------------------------------------------------------------------
# 非流式路径不变
# ---------------------------------------------------------------------------
class NonStreamReasoningTests(ReasoningTestCase):
    """非流式路径必须与既有行为一致。"""

    def test_non_stream_returns_original_message_object(self) -> None:
        """非流式仍返回接口原始 message 对象（调用方零改动）。"""
        response = make_full_response(content="原始回复")
        self.use_client([response])
        events: list[tuple] = []

        message = self.chat(callbacks=self.make_callbacks(events))

        self.assertIs(message, response.choices[0].message)
        self.assertEqual(message.content, "原始回复")
        # 非流式不触发任何回调（与既有行为一致）。
        self.assertEqual(events, [])

    def test_non_stream_message_carries_reasoning_content(self) -> None:
        """非流式返回的 message 上带上 reasoning_content 字段（有则带、无则空）。"""
        self.use_client([make_full_response(content="普通")])
        message = self.chat()

        self.assertEqual(message.reasoning_content, "")

    def test_non_stream_keeps_gateway_reasoning_content(self) -> None:
        """网关给了 reasoning_content 时，非流式原样带出。"""
        self.use_client([make_full_response(content="有推理", reasoning="网关的推理")])
        message = self.chat()

        self.assertEqual(message.reasoning_content, "网关的推理")
        self.assertEqual(message.content, "有推理")

    def test_non_stream_usage_has_no_reasoning_tokens_by_default(self) -> None:
        """网关没给推理 token 时，usage 里不出现这个键（不编造）。"""
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        self.use_client([make_full_response(content="用量", usage=usage)])
        self.chat()

        self.assertEqual(
            llm.get_last_usage(), {"input": 10, "output": 5, "total": 15}
        )


# ---------------------------------------------------------------------------
# usage：可选的 reasoning_tokens
# ---------------------------------------------------------------------------
class ReasoningUsageTests(ReasoningTestCase):
    """usage 里的可选 ``reasoning_tokens``。"""

    def test_usage_reasoning_tokens_are_recorded(self) -> None:
        """网关给了推理 token 时写进用量快照。"""
        usage = SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            reasoning_tokens=7,
        )
        self.use_client(
            [[make_chunk(reasoning="想", finish_reason="stop", usage=usage)]]
        )
        self.chat(stream=True)

        snapshot = llm.get_last_usage()
        self.assertIsNotNone(snapshot)
        usage_snapshot = snapshot or {}
        self.assertEqual(usage_snapshot.get("reasoning_tokens"), 7)
        # 原有字段不变。
        self.assertEqual(usage_snapshot.get("input"), 10)
        self.assertEqual(usage_snapshot.get("output"), 5)
        self.assertEqual(usage_snapshot.get("total"), 15)

    def test_usage_reasoning_tokens_from_completion_details(self) -> None:
        """OpenAI 标准位置（completion_tokens_details）也能取到。"""
        details = SimpleNamespace(reasoning_tokens=4)
        usage = SimpleNamespace(
            prompt_tokens=3,
            completion_tokens=6,
            total_tokens=9,
            completion_tokens_details=details,
        )
        self.use_client([[make_chunk(content="x", finish_reason="stop", usage=usage)]])
        self.chat(stream=True)

        snapshot = llm.get_last_usage()
        self.assertIsNotNone(snapshot)
        usage_snapshot = snapshot or {}
        self.assertEqual(usage_snapshot.get("reasoning_tokens"), 4)

    def test_usage_without_reasoning_tokens_has_no_such_key(self) -> None:
        """没有推理 token 时 usage 里不出现该键。"""
        usage = SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3)
        self.use_client([[make_chunk(content="x", finish_reason="stop", usage=usage)]])
        self.chat(stream=True)

        snapshot = llm.get_last_usage()
        self.assertIsNotNone(snapshot)
        usage_snapshot = snapshot or {}
        self.assertNotIn("reasoning_tokens", usage_snapshot)


# ---------------------------------------------------------------------------
# graph 穿透
# ---------------------------------------------------------------------------
class GraphReasoningPenetrationTests(ReasoningTestCase):
    """graph 穿透：``on_reasoning`` 原样透传，工具轮之后继续支持。"""

    def test_reasoning_callback_passes_through_graph(self) -> None:
        """graph 把 on_reasoning 原样透传给 llm。"""
        self.use_client([[make_chunk(reasoning="图里的推理"), make_chunk(content="回复")]])
        events: list[tuple] = []

        reply = graph.run_agent("你好", callbacks=self.make_callbacks(events))

        self.assertEqual(reply, "回复")
        self.assertIn(("reasoning", "图里的推理"), events)

    def test_reasoning_continues_after_tool_round(self) -> None:
        """工具轮之后的下一轮模型回复同样有推理回调。"""
        tool_chunks = [
            make_chunk(
                tool_calls=[
                    make_tool_fragment(0, call_id="call_bash", name="bash", arguments='{"cmd":"ls"}')
                ]
            ),
            make_chunk(finish_reason="tool_calls"),
        ]
        reply_chunks = [
            make_chunk(reasoning="工具之后还要想一下"),
            make_chunk(content="执行完毕。"),
            make_chunk(finish_reason="stop"),
        ]
        client = self.use_client([tool_chunks, reply_chunks])
        events: list[tuple] = []

        def handler(params: dict) -> dict:
            return {"ok": True, "data": {"count": 2}, "message": "done"}

        with patch("agent.graph.get_handler", return_value=handler), patch(
            "agent.graph.validate_params", return_value=[]
        ):
            reply = graph.run_agent("请列出目录", callbacks=self.make_callbacks(events))

        self.assertEqual(reply, "执行完毕。")
        self.assertIn(("reasoning", "工具之后还要想一下"), events)
        # 两轮都走流式。
        self.assertEqual(len(client.completions.calls), 2)
        for call in client.completions.calls:
            self.assertTrue(call.get("stream"))

    def test_legacy_callback_registry_still_works(self) -> None:
        """旧注册表（只有 on_chunk）照常工作，不报错。"""
        self.use_client([[make_chunk(reasoning="推理"), make_chunk(content="正文")]])
        chunks: list[str] = []

        reply = graph.run_agent(
            "你好", callbacks=llm.StreamCallbacks(on_chunk=chunks.append)
        )

        self.assertEqual(reply, "正文")
        self.assertEqual(chunks, ["正文"])

    def test_graph_without_callbacks_keeps_non_stream_path(self) -> None:
        """没有回调注册表时保持原非流式行为。"""
        with patch(
            "agent.llm.chat",
            return_value=SimpleNamespace(content="非流式", tool_calls=None),
        ) as chat:
            reply = graph.run_agent("你好")

        self.assertEqual(reply, "非流式")
        self.assertFalse(chat.call_args.kwargs.get("stream"))


# ---------------------------------------------------------------------------
# 配置项
# ---------------------------------------------------------------------------
class ThinkingConfigTests(unittest.TestCase):
    """``THINKING_LEVEL`` / ``SHOW_THINKING`` 配置。"""

    def setUp(self) -> None:
        self.data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-w2-config-")
        self.addCleanup(self.data_dir.cleanup)
        patcher = patch.dict(os.environ, {"DATA_DIR": self.data_dir.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("THINKING_LEVEL", "SHOW_THINKING"):
            os.environ.pop(name, None)

    def test_defaults(self) -> None:
        """默认：档位未知（空串）、不展示推理。"""
        self.assertEqual(config.get_thinking_level(), "")
        self.assertFalse(config.get_show_thinking())

    def test_thinking_level_accepts_all_levels(self) -> None:
        """七个合法档位都能读出来。"""
        for level in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
            with patch.dict(os.environ, {"THINKING_LEVEL": level}):
                self.assertEqual(config.get_thinking_level(), level)

    def test_thinking_level_invalid_falls_back_to_unknown(self) -> None:
        """非法档位回退为空串（未知），不抛异常。"""
        with patch.dict(os.environ, {"THINKING_LEVEL": "ultra"}):
            self.assertEqual(config.get_thinking_level(), "")

    def test_show_thinking_switch(self) -> None:
        """SHOW_THINKING=1/0 控制是否展示推理。"""
        with patch.dict(os.environ, {"SHOW_THINKING": "1"}):
            self.assertTrue(config.get_show_thinking())
        with patch.dict(os.environ, {"SHOW_THINKING": "0"}):
            self.assertFalse(config.get_show_thinking())

    def test_settings_expose_thinking_fields(self) -> None:
        """配置快照带上 thinking_level / show_thinking。"""
        settings = config.get_settings()
        self.assertEqual(settings.thinking_level, "")
        self.assertFalse(settings.show_thinking)

        with patch.dict(os.environ, {"THINKING_LEVEL": "high", "SHOW_THINKING": "1"}):
            settings = config.get_settings()
            self.assertEqual(settings.thinking_level, "high")
            self.assertTrue(settings.show_thinking)


if __name__ == "__main__":
    unittest.main()
