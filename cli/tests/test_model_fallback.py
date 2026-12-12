"""P3-3：模型失败自动 fallback（候选模型链）。"""

from __future__ import annotations

import importlib
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
from openai import (
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
)


def _module(name: str):
    return importlib.import_module(name)


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://example.invalid/v1/chat/completions")


def _timeout_error() -> APITimeoutError:
    return APITimeoutError(request=_request())


def _status_error(cls, code: int):
    return cls("boom", response=httpx.Response(code, request=_request()), body=None)


def _ok_response(content: str):
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice], usage=None)


class _FakeCompletions:
    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        return self.behavior(kwargs)


class FallbackCase(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = _module("agent.llm")
        self.llm.reset_effective_model()
        self.addCleanup(self.llm.reset_effective_model)
        env = mock.patch.dict(
            os.environ,
            {"MODEL_FALLBACKS": "", "DEFAULT_MODEL": "", "AGENT_MODEL": ""},
        )
        env.start()
        self.addCleanup(env.stop)
        # 连接配置固定为远端 OpenAI 兼容网关（非本机 → 超时文案取 TIMEOUT_*）。
        self.connection = mock.patch.object(
            self.llm,
            "_connection_settings",
            return_value=("https://example.invalid/v1", "test-key", False, ""),
        )
        self.connection.start()
        self.addCleanup(self.connection.stop)

    def install_client(self, behavior) -> _FakeCompletions:
        completions = _FakeCompletions(behavior)
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=completions)
        )
        patcher = mock.patch.object(self.llm, "get_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return completions

    def test_timeout_falls_back_to_second_model(self) -> None:
        completions = self.install_client(
            lambda kwargs: (
                (_ for _ in ()).throw(_timeout_error())
                if kwargs["model"] == "model-a"
                else _ok_response("来自第二个模型")
            )
        )
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "model-b"}):
            with self.assertLogs("agent.llm", level="WARNING") as logs:
                message = self.llm.chat(
                    [{"role": "user", "content": "hi"}], model="model-a"
                )

        self.assertEqual(message.content, "来自第二个模型")
        self.assertEqual(
            [call["model"] for call in completions.calls], ["model-a", "model-b"]
        )
        joined = "\n".join(logs.output)
        self.assertIn("fallback: model-a -> model-b reason=", joined)

    def test_all_models_fail_keeps_constant_and_lists_models(self) -> None:
        self.install_client(lambda kwargs: (_ for _ in ()).throw(_timeout_error()))
        with mock.patch.dict(
            os.environ, {"MODEL_FALLBACKS": "model-b,model-c"}
        ):
            with self.assertLogs("agent.llm", level="WARNING") as logs:
                message = self.llm.chat(
                    [{"role": "user", "content": "hi"}], model="model-a"
                )

        # runtime 依赖常量值判定 error_code：content 必须原样保留。
        self.assertEqual(message.content, self.llm.TIMEOUT_ERROR_MESSAGE)
        self.assertEqual(
            message.attempted_models, ["model-a", "model-b", "model-c"]
        )
        for name in ("model-a", "model-b", "model-c"):
            self.assertIn(name, message.error_detail)
        joined = "\n".join(logs.output)
        self.assertIn("fallback: model-a -> model-b", joined)
        self.assertIn("fallback: model-b -> model-c", joined)
        self.assertIn("全部失败", joined)

    def test_auth_error_does_not_fallback(self) -> None:
        completions = self.install_client(
            lambda kwargs: (_ for _ in ()).throw(_status_error(AuthenticationError, 401))
        )
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "model-b"}):
            with self.assertLogs("agent.llm", level="WARNING") as logs:
                message = self.llm.chat(
                    [{"role": "user", "content": "hi"}], model="model-a"
                )

        self.assertEqual(len(completions.calls), 1, "401 不应换模型")
        self.assertEqual(message.content, self.llm.AUTH_ERROR_MESSAGE)
        self.assertNotIn("fallback:", "\n".join(logs.output))

    def test_bad_request_does_not_fallback(self) -> None:
        completions = self.install_client(
            lambda kwargs: (_ for _ in ()).throw(_status_error(BadRequestError, 400))
        )
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "model-b"}):
            message = self.llm.chat(
                [{"role": "user", "content": "hi"}], model="model-a"
            )

        self.assertEqual(len(completions.calls), 1, "400 参数错误不应换模型")
        self.assertEqual(message.content, self.llm.GENERIC_ERROR_MESSAGE)

    def test_without_fallbacks_calls_once_like_before(self) -> None:
        completions = self.install_client(
            lambda kwargs: (_ for _ in ()).throw(_timeout_error())
        )
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": ""}):
            message = self.llm.chat(
                [{"role": "user", "content": "hi"}], model="model-a"
            )

        self.assertEqual(len(completions.calls), 1)
        self.assertEqual(message.content, self.llm.TIMEOUT_ERROR_MESSAGE)

    def test_retryable_statuses_and_empty_choices_fall_back(self) -> None:
        cases = {
            "404": lambda kwargs: (_ for _ in ()).throw(_status_error(NotFoundError, 404)),
            "429": lambda kwargs: (_ for _ in ()).throw(_status_error(RateLimitError, 429)),
            "500": lambda kwargs: (_ for _ in ()).throw(_status_error(InternalServerError, 500)),
            "empty": lambda kwargs: SimpleNamespace(choices=[], usage=None),
            "unknown": lambda kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        }
        for name, first_behavior in cases.items():
            with self.subTest(case=name):
                self.llm.reset_effective_model()

                def behavior(kwargs, _first=first_behavior):
                    if kwargs["model"] == "model-a":
                        return _first(kwargs)
                    return _ok_response("fallback-ok")

                completions = self.install_client(behavior)
                with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "model-b"}):
                    message = self.llm.chat(
                        [{"role": "user", "content": "hi"}], model="model-a"
                    )
                self.assertEqual(message.content, "fallback-ok")
                self.assertEqual(
                    [call["model"] for call in completions.calls],
                    ["model-a", "model-b"],
                )

    def test_effective_model_is_reused_and_explicit_model_bypasses(self) -> None:
        self.llm.reset_effective_model()
        state = {"succeed_a": False}

        def behavior(kwargs):
            model = kwargs["model"]
            if model == "model-a" and not state["succeed_a"]:
                raise _timeout_error()
            return _ok_response(f"reply-from-{model}")

        completions = self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "model-b"}):
            with mock.patch.object(
                self.llm.provider, "resolve_model", return_value="model-a"
            ):
                # 1) 首选失败 → fallback 成功，记住 model-b。
                first = self.llm.chat([{"role": "user", "content": "hi"}])
                self.assertEqual(first.content, "reply-from-model-b")
                self.assertEqual(self.llm.get_effective_model(), "model-b")

                # 2) 下次未显式传 model：直接复用 model-b，只调用一次。
                completions.calls.clear()
                second = self.llm.chat([{"role": "user", "content": "hi"}])
                self.assertEqual(second.content, "reply-from-model-b")
                self.assertEqual(
                    [call["model"] for call in completions.calls], ["model-b"]
                )

                # 3) 显式传 model-a：不走缓存；成功也不覆盖缓存。
                state["succeed_a"] = True
                completions.calls.clear()
                third = self.llm.chat(
                    [{"role": "user", "content": "hi"}], model="model-a"
                )
                self.assertEqual(third.content, "reply-from-model-a")
                self.assertEqual(
                    [call["model"] for call in completions.calls], ["model-a"]
                )
                self.assertEqual(self.llm.get_effective_model(), "model-b")

                # 4) 全部失败 → 清空缓存，下次重新解析主模型。
                state["succeed_a"] = False
                self.install_client(
                    lambda kwargs: (_ for _ in ()).throw(_timeout_error())
                )
                failed = self.llm.chat([{"role": "user", "content": "hi"}])
                self.assertEqual(failed.content, self.llm.TIMEOUT_ERROR_MESSAGE)
                self.assertIsNone(self.llm.get_effective_model())

    def test_settings_parse_model_fallbacks(self) -> None:
        config = _module("agent.config")
        with mock.patch.dict(
            os.environ, {"MODEL_FALLBACKS": " a, b ,,a, c , "}
        ):
            settings = config.get_settings()
        self.assertEqual(settings.model_fallbacks, ("a", "b", "c"))
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": ""}):
            self.assertEqual(config.get_settings().model_fallbacks, ())


if __name__ == "__main__":
    unittest.main()