"""L2.4 流式后端与回调穿透验收（规格 3.6 / REVIEW R3）。

全部离线：用假的 OpenAI 客户端伪造 chunk 序列，不打真实网络。

覆盖：
- 流式文本拼接、tool_calls 分片合并、finish_reason、usage 缺失；
- 回调顺序（on_first_content / on_chunk / on_tool_state）；
- 非流式路径行为不变（既有调用方零改动）；
- 回调异常不中断主流程（只记 WARNING）；
- 网关不支持流式时整段兜底（TTFT 留空）；
- graph 穿透：工具开始/成功/结束触发 on_tool_state，工具后的下一轮仍走流式。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx  # pyright: ignore[reportMissingImports]
from openai import BadRequestError  # pyright: ignore[reportMissingImports]

from agent import graph, llm


# ---------------------------------------------------------------------------
# 假客户端与 chunk 构造
# ---------------------------------------------------------------------------
def make_chunk(
    content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
) -> SimpleNamespace:
    """构造一个与 openai ``ChatCompletionChunk`` 同构的 chunk。"""
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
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
) -> SimpleNamespace:
    """构造一个非流式 ``ChatCompletion`` 同构响应。"""
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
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


def bad_request(message: str = "stream not supported") -> BadRequestError:
    """构造一个 400 异常（模拟网关拒绝流式参数）。"""
    request = httpx.Request("POST", "http://gateway.local/v1/chat/completions")
    response = httpx.Response(400, request=request, json={"error": {"message": message}})
    return BadRequestError(message, response=response, body=None)


class StreamTestCase(unittest.TestCase):
    """流式用例基类：隔离配置、连接与用量快照。"""

    def setUp(self) -> None:
        llm.reset_usage()
        llm.reset_metrics()
        self.addCleanup(llm.reset_usage)
        self.addCleanup(llm.reset_metrics)
        self.data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-l2-stream-")
        self.addCleanup(self.data_dir.cleanup)
        env = {
            "DATA_DIR": self.data_dir.name,
            "OPENAI_API_KEY": "",
            # 本文件断言上游调用次数；关闭每轮后的事实自动提炼，避免多一次调用。
            "MEMORY_AUTOEXTRACT_ENABLED": "0",
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_client(self, results: list[Any]) -> FakeClient:
        """让 ``llm.get_client`` 返回假客户端（离线）。"""
        client = FakeClient(results)
        patcher = patch("agent.llm.get_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 连接配置也短路：不需要真实网关与密钥。
        settings = patch(
            "agent.llm._connection_settings",
            return_value=("http://gateway.local/v1", "test-token", True, "test"),
        )
        settings.start()
        self.addCleanup(settings.stop)
        return client

    def make_callbacks(self, events: list[tuple]) -> llm.StreamCallbacks:
        """把事件收集到列表里的回调集合。"""

        def on_chunk(text: str) -> None:
            events.append(("chunk", text))

        def on_first_content(ts: float) -> None:
            events.append(("first_content", ts))

        def on_tool_state(name: str, state: str) -> None:
            events.append(("tool_state", name, state))

        return llm.StreamCallbacks(
            on_chunk=on_chunk,
            on_first_content=on_first_content,
            on_tool_state=on_tool_state,
        )

    def chat(self, **kwargs: Any) -> Any:
        """调用 ``llm.chat``（固定离线参数）。"""
        return llm.chat(
            [{"role": "user", "content": "你好"}],
            model="test-model",
            **kwargs,
        )


class StreamContentTests(StreamTestCase):
    """流式内容拼接与工具分片合并。"""

    def test_text_chunks_are_concatenated_in_order(self) -> None:
        """delta.content 逐块拼接成完整内容。"""
        self.use_client(
            [
                [
                    make_chunk(content="你好"),
                    make_chunk(content="，"),
                    make_chunk(content="世界"),
                    make_chunk(finish_reason="stop"),
                ]
            ]
        )
        events: list[tuple] = []
        message = self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(message.content, "你好，世界")
        self.assertEqual(message.role, "assistant")
        self.assertEqual(message.finish_reason, "stop")
        self.assertIsNone(message.tool_calls)
        self.assertEqual(
            [event for event in events if event[0] == "chunk"],
            [("chunk", "你好"), ("chunk", "，"), ("chunk", "世界")],
        )

    def test_first_content_fires_before_first_chunk(self) -> None:
        """首个内容到达时先触发 on_first_content，再广播 chunk。"""
        self.use_client([[make_chunk(content="甲"), make_chunk(content="乙")]])
        events: list[tuple] = []
        self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(events[0][0], "first_content")
        self.assertIsInstance(events[0][1], float)
        self.assertEqual([event[0] for event in events], ["first_content", "chunk", "chunk"])

    def test_tool_call_fragments_are_merged(self) -> None:
        """tool_calls 分片按 index 合并：id / name / arguments 累加。"""
        self.use_client(
            [
                [
                    make_chunk(content="我先执行"),
                    make_chunk(
                        tool_calls=[
                            make_tool_fragment(0, call_id="call_1", name="bash", arguments='{"cmd":')
                        ]
                    ),
                    make_chunk(tool_calls=[make_tool_fragment(0, arguments='"ls"}')]),
                    make_chunk(finish_reason="tool_calls"),
                ]
            ]
        )
        events: list[tuple] = []
        message = self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertIsNotNone(message.tool_calls)
        self.assertEqual(len(message.tool_calls), 1)
        call = message.tool_calls[0]
        self.assertEqual(call.id, "call_1")
        self.assertEqual(call.type, "function")
        self.assertEqual(call.function.name, "bash")
        self.assertEqual(call.function.arguments, '{"cmd":"ls"}')
        self.assertEqual(message.finish_reason, "tool_calls")
        self.assertEqual(
            [event for event in events if event[0] == "tool_state"],
            [("tool_state", "bash", "requested")],
        )

    def test_multiple_tool_calls_keep_index_order(self) -> None:
        """多个工具调用按 index 归并，顺序稳定。"""
        self.use_client(
            [
                [
                    make_chunk(
                        tool_calls=[
                            make_tool_fragment(1, call_id="call_b", name="second", arguments="{}")
                        ]
                    ),
                    make_chunk(
                        tool_calls=[
                            make_tool_fragment(0, call_id="call_a", name="first", arguments='{"x":1}')
                        ]
                    ),
                    make_chunk(finish_reason="tool_calls"),
                ]
            ]
        )
        message = self.chat(stream=True)

        self.assertIsNotNone(message.tool_calls)
        self.assertEqual([call.id for call in message.tool_calls], ["call_a", "call_b"])
        self.assertEqual(message.tool_calls[0].function.name, "first")
        self.assertEqual(message.tool_calls[1].function.name, "second")

    def test_usage_missing_is_none_and_not_faked(self) -> None:
        """流式没有 usage 时不补 0：快照与指标都为 None。"""
        self.use_client([[make_chunk(content="无用量"), make_chunk(finish_reason="stop")]])
        message = self.chat(stream=True)

        self.assertEqual(message.content, "无用量")
        self.assertIsNone(llm.get_last_usage())
        metrics = llm.get_last_metrics()
        self.assertIsNone(metrics["output_tokens"])

    def test_usage_present_is_recorded(self) -> None:
        """流式带 usage 时写入用量快照。"""
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        self.use_client(
            [
                [
                    make_chunk(content="有用量"),
                    make_chunk(finish_reason="stop", usage=usage),
                ]
            ]
        )
        self.chat(stream=True)

        self.assertEqual(
            llm.get_last_usage(), {"input": 10, "output": 5, "total": 15}
        )
        self.assertEqual(llm.get_last_metrics()["output_tokens"], 5)

    def test_streaming_ttft_is_recorded(self) -> None:
        """流式有首个内容事件时 TTFT 有值。"""
        self.use_client([[make_chunk(content="甲")]])
        self.chat(stream=True)

        metrics = llm.get_last_metrics()
        self.assertIsNotNone(metrics["first_content_at"])
        self.assertIsNotNone(metrics["ttft_s"])
        self.assertGreaterEqual(float(metrics["ttft_s"] or 0.0), 0.0)


class NonStreamCompatibilityTests(StreamTestCase):
    """非流式路径必须与既有行为一致。"""

    def test_non_stream_returns_original_message_object(self) -> None:
        """非流式仍返回接口原始 message 对象（调用方零改动）。"""
        response = make_full_response(content="原始回复")
        client = self.use_client([response])
        events: list[tuple] = []

        message = self.chat(callbacks=self.make_callbacks(events))

        self.assertIs(message, response.choices[0].message)
        self.assertEqual(message.content, "原始回复")
        self.assertEqual(len(client.completions.calls), 1)
        self.assertNotIn("stream", client.completions.calls[0])
        self.assertEqual(events, [])

    def test_non_stream_ttft_stays_empty(self) -> None:
        """非流式没有中间事件，TTFT 留空（不伪造）。"""
        self.use_client([make_full_response(content="非流式")])
        self.chat()

        metrics = llm.get_last_metrics()
        self.assertIsNone(metrics["ttft_s"])
        self.assertIsNone(metrics["first_content_at"])

    def test_chat_signature_keeps_old_positional_api(self) -> None:
        """旧的调用方式（位置参数 + tools）仍然可用。"""
        client = self.use_client([make_full_response(content="兼容")])
        schema = {"type": "function", "function": {"name": "noop"}}
        message = llm.chat(
            [{"role": "user", "content": "hi"}],
            "test-model",
            [schema],
            None,
        )

        self.assertEqual(message.content, "兼容")
        self.assertEqual(client.completions.calls[0]["tools"], [schema])

    def test_non_stream_tool_calls_still_parsed_by_graph(self) -> None:
        """非流式的 tool_calls 仍能被 graph 解析（不回归）。"""
        tool_call = SimpleNamespace(
            id="call_x",
            type="function",
            function=SimpleNamespace(name="summarize_items", arguments='{"items": []}'),
        )
        self.use_client(
            [
                make_full_response(content=None, tool_calls=[tool_call]),
                make_full_response(content="已完成。"),
            ]
        )
        with patch("agent.graph.get_handler", return_value=lambda params: {"ok": True, "data": {}, "message": ""}):
            result = graph.build_graph().invoke(
                {
                    "user_input": "请汇总",
                    "pending_tool_calls": [],
                    "tool_results": [],
                    "error": None,
                }
            )

        self.assertEqual(result["reply"], "已完成。")


class CallbackRobustnessTests(StreamTestCase):
    """回调异常不得中断主流程。"""

    def test_chunk_callback_error_does_not_break_stream(self) -> None:
        """on_chunk 抛异常时，模型内容仍完整返回。"""
        self.use_client(
            [[make_chunk(content="甲"), make_chunk(content="乙"), make_chunk(finish_reason="stop")]]
        )

        def boom(_text: str) -> None:
            raise RuntimeError("展示层炸了")

        with self.assertLogs("agent.llm", level="WARNING") as captured:
            message = self.chat(
                stream=True, callbacks=llm.StreamCallbacks(on_chunk=boom)
            )

        self.assertEqual(message.content, "甲乙")
        self.assertTrue(any("回调异常" in line for line in captured.output))

    def test_tool_state_callback_error_does_not_break_stream(self) -> None:
        """on_tool_state 抛异常时，工具合并结果仍然正确。"""
        self.use_client(
            [
                [
                    make_chunk(
                        tool_calls=[
                            make_tool_fragment(0, call_id="c1", name="bash", arguments="{}")
                        ]
                    ),
                    make_chunk(finish_reason="tool_calls"),
                ]
            ]
        )

        def boom(_name: str, _state: str) -> None:
            raise RuntimeError("展示层炸了")

        with self.assertLogs("agent.llm", level="WARNING"):
            message = self.chat(
                stream=True, callbacks=llm.StreamCallbacks(on_tool_state=boom)
            )

        self.assertIsNotNone(message.tool_calls)
        self.assertEqual(message.tool_calls[0].function.name, "bash")


class StreamFallbackTests(StreamTestCase):
    """网关不支持流式时的整段兜底。"""

    def test_gateway_rejecting_stream_falls_back_to_full_response(self) -> None:
        """网关拒绝流式参数时整段返回，TTFT 留空。"""
        client = self.use_client(
            [bad_request(), bad_request(), make_full_response(content="整段兜底")]
        )
        events: list[tuple] = []

        message = self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(message.content, "整段兜底")
        # 三次调用：两次流式尝试 + 一次整段兜底。
        self.assertEqual(len(client.completions.calls), 3)
        self.assertNotIn("stream", client.completions.calls[-1])
        # TTFT 留空：不触发 on_first_content。
        self.assertEqual([event for event in events if event[0] == "first_content"], [])
        self.assertIsNone(llm.get_last_metrics()["ttft_s"])

    def test_gateway_ignoring_stream_returns_full_response(self) -> None:
        """网关忽略 stream 直接返回整段响应时，整段兜底且不抛异常。"""
        self.use_client([make_full_response(content="网关未返回流")])
        events: list[tuple] = []

        message = self.chat(stream=True, callbacks=self.make_callbacks(events))

        self.assertEqual(message.content, "网关未返回流")
        self.assertEqual([event for event in events if event[0] == "first_content"], [])
        self.assertIsNone(llm.get_last_metrics()["ttft_s"])
        # 整段内容仍以一次 chunk 广播，只监听 chunk 的上层也能拿到文本。
        self.assertEqual(
            [event for event in events if event[0] == "chunk"],
            [("chunk", "网关未返回流")],
        )

    def test_gateway_rejecting_stream_options_retries_without(self) -> None:
        """网关只认识 stream、不认识 stream_options 时自动降级重试。"""
        client = self.use_client(
            [
                bad_request("stream_options unsupported"),
                [make_chunk(content="降级成功")],
            ]
        )

        message = self.chat(stream=True)

        self.assertEqual(message.content, "降级成功")
        self.assertEqual(len(client.completions.calls), 2)
        self.assertIn("stream_options", client.completions.calls[0])
        self.assertNotIn("stream_options", client.completions.calls[1])

    def test_stream_request_error_is_converted_to_readable_message(self) -> None:
        """流式过程中报错时转为可读兜底消息，不抛未捕获异常。"""
        self.use_client([RuntimeError("网关炸了")])
        message = self.chat(stream=True)

        self.assertEqual(message.content, llm.GENERIC_ERROR_MESSAGE)


class GraphCallbackPenetrationTests(StreamTestCase):
    """graph 穿透：工具状态回调 + 工具后的下一轮仍走流式。"""

    def test_tool_states_are_reported_and_next_reply_streams(self) -> None:
        """工具开始/成功/结束触发 on_tool_state；工具后的回复继续流式。"""
        tool_chunks = [
            make_chunk(
                tool_calls=[
                    make_tool_fragment(0, call_id="call_bash", name="bash", arguments='{"cmd":"ls"}')
                ]
            ),
            make_chunk(finish_reason="tool_calls"),
        ]
        reply_chunks = [
            make_chunk(content="执行完毕，"),
            make_chunk(content="共 2 个文件。"),
            make_chunk(finish_reason="stop"),
        ]
        client = self.use_client([tool_chunks, reply_chunks])
        events: list[tuple] = []

        def handler(params: dict) -> dict:
            return {"ok": True, "data": {"count": 2}, "message": "done"}

        with patch("agent.graph.get_handler", return_value=handler), patch(
            "agent.graph.validate_params", return_value=[]
        ):
            reply = graph.run_agent(
                "请列出目录", callbacks=self.make_callbacks(events)
            )

        self.assertEqual(reply, "执行完毕，共 2 个文件。")
        tool_states = [event for event in events if event[0] == "tool_state"]
        self.assertEqual(
            tool_states,
            [
                ("tool_state", "bash", "requested"),
                ("tool_state", "bash", "start"),
                ("tool_state", "bash", "ok"),
                ("tool_state", "bash", "end"),
            ],
        )
        # 两次模型请求都走流式：工具后的下一轮同样是流式。
        self.assertEqual(len(client.completions.calls), 2)
        for call in client.completions.calls:
            self.assertTrue(call.get("stream"))
        # 第二轮回复的 chunk 仍然逐块广播。
        self.assertEqual(
            [event for event in events if event[0] == "chunk"][-2:],
            [("chunk", "执行完毕，"), ("chunk", "共 2 个文件。")],
        )

    def test_tool_failure_reports_error_state(self) -> None:
        """工具失败时 on_tool_state 报 error 而非 ok。"""
        tool_chunks = [
            make_chunk(
                tool_calls=[
                    make_tool_fragment(0, call_id="call_bash", name="bash", arguments="{}")
                ]
            ),
            make_chunk(finish_reason="tool_calls"),
        ]
        reply_chunks = [make_chunk(content="工具失败了。")]
        self.use_client([tool_chunks, reply_chunks])
        events: list[tuple] = []

        def handler(params: dict) -> dict:
            raise RuntimeError("工具炸了")

        with patch("agent.graph.get_handler", return_value=handler), patch(
            "agent.graph.validate_params", return_value=[]
        ):
            reply = graph.run_agent(
                "请执行工具", callbacks=self.make_callbacks(events)
            )

        self.assertTrue(reply)
        tool_states = [event for event in events if event[0] == "tool_state"]
        self.assertIn(("tool_state", "bash", "error"), tool_states)
        self.assertIn(("tool_state", "bash", "end"), tool_states)
        self.assertNotIn(("tool_state", "bash", "ok"), tool_states)

    def test_without_callbacks_graph_keeps_non_stream_path(self) -> None:
        """没有回调注册表时保持原非流式行为（stream 参数为 False）。"""
        with patch("agent.llm.chat", return_value=SimpleNamespace(content="非流式", tool_calls=None)) as chat:
            reply = graph.run_agent("你好")

        self.assertEqual(reply, "非流式")
        self.assertFalse(chat.call_args.kwargs.get("stream"))
        self.assertIsNone(chat.call_args.kwargs.get("callbacks"))

    def test_callbacks_are_injected_through_state_not_polled(self) -> None:
        """回调注册表经 graph state 注入，llm 不持有 UI 引用。"""
        captured: dict[str, Any] = {}

        def fake_chat(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            captured.update(kwargs)
            return SimpleNamespace(content="好的。", tool_calls=None)

        with patch("agent.llm.chat", side_effect=fake_chat):
            graph.run_agent("你好", callbacks=llm.StreamCallbacks())

        self.assertTrue(captured.get("stream"))
        self.assertIsInstance(captured.get("callbacks"), llm.StreamCallbacks)
        # llm 侧只拿到回调对象本身，没有任何 UI / 终端引用。
        self.assertFalse(hasattr(captured.get("callbacks"), "app"))
        self.assertFalse(hasattr(captured.get("callbacks"), "buffer"))


if __name__ == "__main__":
    unittest.main()
