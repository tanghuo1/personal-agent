"""P6-2：按请求主模型隔离的降级别名表（显式 model 路径）。"""

from __future__ import annotations

import importlib
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
from openai import APITimeoutError, AuthenticationError


def _module(name: str):
    return importlib.import_module(name)


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://example.invalid/v1/chat/completions")


def _timeout_error() -> APITimeoutError:
    return APITimeoutError(request=_request())


def _auth_error() -> AuthenticationError:
    return AuthenticationError(
        "unauthorized", response=httpx.Response(401, request=_request()), body=None
    )


def _ok_response(content: str):
    message = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=message, finish_reason="stop")
    return SimpleNamespace(choices=[choice], usage=None)


class _FakeCompletions:
    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.calls: list[str] = []
        self.lock = threading.Lock()

    def create(self, **kwargs):
        model = str(kwargs.get("model") or "")
        with self.lock:
            self.calls.append(model)
        return self.behavior(model)


class AliasCase(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = _module("agent.llm")
        self.llm.reset_effective_model()
        self.addCleanup(self.llm.reset_effective_model)
        env = mock.patch.dict(
            os.environ,
            {
                "MODEL_FALLBACKS": "",
                "MODEL_ALIAS_TTL": "",
                "DEFAULT_MODEL": "",
                "AGENT_MODEL": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        connection = mock.patch.object(
            self.llm,
            "_connection_settings",
            return_value=("https://example.invalid/v1", "test-key", False, ""),
        )
        connection.start()
        self.addCleanup(connection.stop)

    def install_client(self, behavior) -> _FakeCompletions:
        completions = _FakeCompletions(behavior)
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        patcher = mock.patch.object(self.llm, "get_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return completions

    @staticmethod
    def _raise(error):
        raise error

    def test_alias_skips_primary_on_next_chat(self) -> None:
        def behavior(model: str):
            if model == "A":
                return self._raise(_timeout_error())
            return _ok_response("from-B")

        completions = self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B"}):
            first = self.llm.chat([{"role": "user", "content": "hi"}], model="A")
            self.assertEqual(first.content, "from-B")
            with self.assertLogs("agent.llm", level="WARNING") as logs:
                second = self.llm.chat([{"role": "user", "content": "hi"}], model="A")

        self.assertEqual(second.content, "from-B")
        self.assertEqual(completions.calls.count("A"), 1, "第二次不应再撞主模型")
        self.assertEqual(completions.calls.count("B"), 2)
        self.assertEqual(completions.calls, ["A", "B", "B"])
        self.assertIn("model alias: A -> B", "\n".join(logs.output))

    def test_other_primary_is_not_affected(self) -> None:
        def behavior(model: str):
            if model == "A":
                return self._raise(_timeout_error())
            return _ok_response(f"from-{model}")

        completions = self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B"}):
            self.llm.chat([{"role": "user", "content": "hi"}], model="A")
            completions.calls.clear()
            result = self.llm.chat([{"role": "user", "content": "hi"}], model="C")

        self.assertEqual(result.content, "from-C")
        self.assertEqual(completions.calls, ["C"], "C 不应命中 A->B 的别名")

    def test_alias_expires_and_retries_primary(self) -> None:
        state = {"primary_ok": False}

        def behavior(model: str):
            if model == "A" and not state["primary_ok"]:
                return self._raise(_timeout_error())
            return _ok_response(f"from-{model}")

        completions = self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B"}):
            self.llm.chat([{"role": "user", "content": "hi"}], model="A")
            state["primary_ok"] = True
            completions.calls.clear()
            future = time.monotonic() + self.llm.MODEL_ALIAS_TTL_SECONDS + 1
            with mock.patch.object(
                self.llm.time, "monotonic", return_value=future
            ):
                result = self.llm.chat(
                    [{"role": "user", "content": "hi"}], model="A"
                )

        self.assertEqual(result.content, "from-A")
        self.assertEqual(completions.calls, ["A"], "别名过期后应重新尝试主模型")
        self.assertNotIn("A", self.llm._MODEL_ALIASES)

    def test_auth_error_does_not_write_alias(self) -> None:
        def behavior(model: str):
            if model == "A":
                return self._raise(_auth_error())
            return _ok_response("from-B")

        completions = self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B"}):
            first = self.llm.chat([{"role": "user", "content": "hi"}], model="A")
            second = self.llm.chat([{"role": "user", "content": "hi"}], model="A")

        self.assertEqual(first.content, self.llm.AUTH_ERROR_MESSAGE)
        self.assertEqual(second.content, self.llm.AUTH_ERROR_MESSAGE)
        self.assertEqual(completions.calls, ["A", "A"], "401 不应写别名")
        self.assertEqual(self.llm._MODEL_ALIASES, {})

    def test_alias_table_capacity_evicts_oldest(self) -> None:
        values = iter(range(1, 40))
        with mock.patch.object(
            self.llm.time, "monotonic", side_effect=lambda: next(values)
        ):
            for index in range(33):
                self.llm._remember_alias(f"P{index}", f"F{index}")

        self.assertEqual(len(self.llm._MODEL_ALIASES), 32)
        self.assertNotIn("P0", self.llm._MODEL_ALIASES, "最旧条目应被淘汰")
        self.assertIn("P32", self.llm._MODEL_ALIASES)

    def test_non_explicit_path_keeps_effective_cache_and_no_alias(self) -> None:
        def behavior(model: str):
            if model == "A":
                return self._raise(_timeout_error())
            return _ok_response("from-B")

        self.install_client(behavior)
        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B"}):
            with mock.patch.object(
                self.llm.provider, "resolve_model", return_value="A"
            ):
                result = self.llm.chat([{"role": "user", "content": "hi"}])

        self.assertEqual(result.content, "from-B")
        self.assertEqual(self.llm.get_effective_model(), "B")
        self.assertEqual(self.llm._MODEL_ALIASES, {}, "no-explicit 路径不写别名")

    def test_parallel_primaries_use_their_own_aliases(self) -> None:
        def behavior(model: str):
            if model in {"A", "C"}:
                return self._raise(_timeout_error())
            return _ok_response(f"from-{model}")

        completions = self.install_client(behavior)
        self.llm._remember_alias("A", "B")
        self.llm._remember_alias("C", "D")
        results: dict[str, str] = {}
        barrier = threading.Barrier(2)

        def worker(primary: str) -> None:
            barrier.wait()
            message = self.llm.chat(
                [{"role": "user", "content": "hi"}], model=primary
            )
            results[primary] = message.content

        with mock.patch.dict(os.environ, {"MODEL_FALLBACKS": "B,D"}):
            threads = [
                threading.Thread(target=worker, args=(primary,))
                for primary in ("A", "C")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)

        self.assertEqual(results, {"A": "from-B", "C": "from-D"})
        self.assertNotIn("A", completions.calls)
        self.assertNotIn("C", completions.calls)
        self.assertEqual(sorted(completions.calls), ["B", "D"])


if __name__ == "__main__":
    unittest.main()