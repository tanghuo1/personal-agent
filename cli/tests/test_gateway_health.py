"""技能包 1/3：模型网关巡检工具测试。

所有用例都 patch 掉真实的 HTTP 调用与网关配置解析，
既不访问本机 Magpie，也不访问任何在线服务。
"""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

import httpx

from tools import gateway_health_tools as gh
from tools import registry

BASE_URL = "http://127.0.0.1:3425/v1"
HEADERS = {"Authorization": "Bearer magpie-test"}


class _FakeResponse:
    """只带 status_code 的最小响应对象。"""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class GatewayHealthCase(unittest.TestCase):
    """统一 patch 目标解析，避免读取真实环境变量。"""

    def setUp(self) -> None:
        target = patch.object(
            gh, "_resolve_target", return_value=(BASE_URL, HEADERS)
        )
        target.start()
        self.addCleanup(target.stop)

    def probe(self, params: dict | None = None) -> dict:
        return gh.gateway_health({} if params is None else params)


# ---------------------------------------------------------------------------
# 1. 全成功：ok 三个，best 是最快的
# ---------------------------------------------------------------------------
class AllSuccessTests(GatewayHealthCase):
    def test_three_models_ok_and_fastest_is_best(self) -> None:
        models = ["fast/no", "fast/yes", "fast/mid"]
        delays = {models[0]: 0.15, models[1]: 0.01, models[2]: 0.06}

        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            time.sleep(delays[json["model"]])
            return _FakeResponse(200)

        with patch.object(gh, "_http_post", side_effect=fake_post) as post:
            result = self.probe({"models": models})

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(
            sorted(item["model"] for item in data["ok"]), sorted(models)
        )
        self.assertEqual(data["failed"], [])
        self.assertEqual(data["best"], "fast/yes")
        # 每个模型只发一次 max_tokens=8 的 ping。
        self.assertEqual(post.call_count, 3)
        for call in post.call_args_list:
            self.assertEqual(call.kwargs["json"]["max_tokens"], 8)
            self.assertFalse(call.kwargs["trust_env"])


# ---------------------------------------------------------------------------
# 2. 一个 429：failed 里带 429
# ---------------------------------------------------------------------------
class RateLimitTests(GatewayHealthCase):
    def test_one_429_reported_in_failed(self) -> None:
        models = ["ok/a", "limited/b", "ok/c"]

        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            return _FakeResponse(429 if json["model"] == "limited/b" else 200)

        with patch.object(gh, "_http_post", side_effect=fake_post):
            result = self.probe({"models": models})

        data = result["data"]
        self.assertEqual(len(data["ok"]), 2)
        self.assertEqual(len(data["failed"]), 1)
        failed = data["failed"][0]
        self.assertEqual(failed["model"], "limited/b")
        self.assertIn("429", failed["reason"])
        self.assertIn("限流", failed["reason"])
        self.assertIn(data["best"], {"ok/a", "ok/c"})


# ---------------------------------------------------------------------------
# 3. 全部失败：best 为 None，工具本身不报错
# ---------------------------------------------------------------------------
class AllFailedTests(GatewayHealthCase):
    def test_all_failed_best_is_none(self) -> None:
        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            return _FakeResponse(502)

        with patch.object(gh, "_http_post", side_effect=fake_post):
            result = self.probe({"models": ["a", "b", "c"]})

        self.assertTrue(result["ok"], "工具调用本身应成功，失败体现在 data 里")
        data = result["data"]
        self.assertEqual(data["ok"], [])
        self.assertIsNone(data["best"])
        self.assertEqual(len(data["failed"]), 3)
        self.assertIn("502", data["failed"][0]["reason"])


# ---------------------------------------------------------------------------
# 4. 超时：failed 原因含 timeout
# ---------------------------------------------------------------------------
class TimeoutTests(GatewayHealthCase):
    def test_timeout_reason(self) -> None:
        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            if json["model"] == "slow/b":
                raise httpx.ReadTimeout("boom")
            return _FakeResponse(200)

        with patch.object(gh, "_http_post", side_effect=fake_post):
            result = self.probe({"models": ["good/a", "slow/b"]})

        data = result["data"]
        self.assertEqual(len(data["ok"]), 1)
        self.assertEqual(len(data["failed"]), 1)
        self.assertEqual(data["failed"][0]["model"], "slow/b")
        self.assertIn("timeout", data["failed"][0]["reason"].lower())
        self.assertEqual(data["best"], "good/a")


# ---------------------------------------------------------------------------
# 5. 自定义 models / 环境变量默认值生效
# ---------------------------------------------------------------------------
class CandidateModelsTests(GatewayHealthCase):
    def test_custom_models_used(self) -> None:
        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            return _FakeResponse(200)

        with patch.object(gh, "_http_post", side_effect=fake_post) as post:
            result = self.probe({"models": ["custom/one", "custom/two"]})

        self.assertEqual(
            [call.kwargs["json"]["model"] for call in post.call_args_list],
            ["custom/one", "custom/two"],
        )
        self.assertEqual(
            sorted(item["model"] for item in result["data"]["ok"]),
            ["custom/one", "custom/two"],
        )

    def test_env_models_used_and_deduped(self) -> None:
        def fake_post(url, *, headers, json, timeout, trust_env):  # noqa: A002
            return _FakeResponse(200)

        with patch.dict(
            os.environ,
            {"GATEWAY_HEALTH_MODELS": "env/a, env/b, env/a"},
            clear=False,
        ), patch.object(gh, "_http_post", side_effect=fake_post) as post:
            result = self.probe({})

        self.assertEqual(
            [call.kwargs["json"]["model"] for call in post.call_args_list],
            ["env/a", "env/b"],
        )
        self.assertEqual(len(result["data"]["ok"]), 2)

    def test_bad_models_type_returns_fail(self) -> None:
        result = self.probe({"models": "not-a-list"})
        self.assertFalse(result["ok"])
        self.assertIn("数组", result["message"])

    def test_invalid_timeout_returns_fail(self) -> None:
        result = self.probe({"timeout": 0})
        self.assertFalse(result["ok"])
        self.assertIn("timeout", result["message"])


# ---------------------------------------------------------------------------
# 注册表登记：只读、可下发、可直接调用
# ---------------------------------------------------------------------------
class RegistryTests(unittest.TestCase):
    def test_registered_as_readonly_tool(self) -> None:
        spec = registry.TOOL_REGISTRY.get("gateway_health")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertFalse(spec.mutating)
        self.assertFalse(spec.hidden)
        # R1：带能力标签的工具经 get_handler 守卫包装，spec 内保留原始 handler。
        self.assertIs(spec.handler, gh.gateway_health)
        self.assertTrue(callable(registry.get_handler("gateway_health")))
        names = {
            schema["function"]["name"]
            for schema in registry.get_tool_schemas()
        }
        self.assertIn("gateway_health", names)


if __name__ == "__main__":
    unittest.main()
