"""W5-a：模型元数据（上下文窗口 + 价格）离线验收。

说明：
- 全部通过 ``httpx.MockTransport`` 拦截请求，不访问真实网络；
- 网关地址指向 ``127.0.0.1:1``（无服务监听），即使拦截失效也是本机立即拒绝；
- ``DATA_DIR`` / ``APPDATA`` 一律指向临时目录，避免读到开发机真实配置；
- 覆盖点：含 / 不含元数据的两种 payload、字段缺失不编造 0、缓存命中、
  provider 前缀唯一匹配、同名歧义、未知模型返回 None、网关失败不抛异常、
  以及 ``list_models()`` 行为与返回类型保持不变。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# 测试用网关地址：本机、无服务监听；拦截失效时会立即连接拒绝。
TEST_BASE_URL = "http://127.0.0.1:1/v1"

_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MAGPIE_BASE_URL",
    "MAGPIE_API_KEY",
    "MAGPIE_CALLER_ID",
    "DEFAULT_MODEL",
    "AGENT_MODEL",
    "DATA_DIR",
    "LOG_LEVEL",
    "REQUEST_TIMEOUT",
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
    "APPDATA",
)

# 归一化后的模型元数据固定字段。
DETAIL_FIELDS = (
    "id",
    "display_name",
    "context_window",
    "max_input",
    "max_output",
    "prompt_price",
    "completion_price",
    "provider",
)

# 含完整元数据的 Magpie 真实形状（字段名取自本机 3425 网关实测）。
FULL_PAYLOAD = {
    "data": [
        {
            "id": "dsh/deepseek-v4-pro",
            "display_name": "DeepSeek V4 Pro",
            "context_length": 1000000,
            "context_window": 1000000,
            "max_input_tokens": 1000000,
            "max_output_tokens": 384000,
            "owned_by": "dsh",
            "object": "model",
            "pricing": {
                "completion": "0.00000198",
                "input_cache_read": "0.000000022",
                "prompt": "0.00000066",
            },
        },
        {
            "id": "pdd/deepseek-v4.1-flash-1017",
            "display_name": "DeepSeek V4.1 Flash 1017",
            "context_length": 1000000,
            "max_input_tokens": 1000000,
            "max_output_tokens": 128000,
            "owned_by": "pdd",
            "pricing": {
                "completion": "0.0000006",
                "input_cache_read": "0.000000003",
                "prompt": "0.00000015",
            },
        },
    ]
}

# 只有模型名、没有任何元数据的 payload。
BARE_PAYLOAD = {
    "data": [
        {"id": "bare/model-x"},
        {"id": "bare/model-y", "display_name": "Bare Y"},
    ]
}


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class ModelMetaTestCase(unittest.TestCase):
    """公共基类：环境隔离 + mock transport 客户端工厂。"""

    def setUp(self) -> None:
        self.httpx = importlib.import_module("httpx")
        self.provider = require_module(self, "agent.provider")

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-w5-meta-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_KEYS:
            os.environ.pop(name, None)
        os.environ["DATA_DIR"] = str(self.tmp_dir)
        os.environ["APPDATA"] = str(self.tmp_dir / "appdata")
        os.environ["NO_COLOR"] = "1"
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["REQUEST_TIMEOUT"] = "3"

        # 元数据缓存是进程内状态，用例之间必须隔离。
        self.provider.clear_model_meta_cache()
        self.addCleanup(self.provider.clear_model_meta_cache)

        self.requests: list = []

    def client_factory(
        self,
        payload: object = None,
        status_code: int = 200,
        text: str | None = None,
    ):
        """构造 httpx.Client 替身：保留真实 Client，仅替换 transport。"""
        requests = self.requests
        real_client = self.httpx.Client

        def handler(request: "object"):
            requests.append(request)
            if text is not None:
                return self.httpx.Response(status_code, text=text)
            return self.httpx.Response(
                status_code, json=payload if payload is not None else {"data": []}
            )

        def factory(*args, **kwargs):
            kwargs["transport"] = self.httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        return factory

    def call_with(
        self, func, payload=None, status_code: int = 200, text: str | None = None
    ):
        """在 mock transport 下调用一个 provider 函数。"""
        with patch(
            "httpx.Client",
            new=self.client_factory(payload, status_code=status_code, text=text),
        ):
            return func()


class ListModelDetailsTests(ModelMetaTestCase):
    """``list_model_details()``：归一化与缺字段处理。"""

    def test_normalizes_magpie_payload(self) -> None:
        """含元数据的 payload 归一化为固定字段 dict。"""
        details = self.call_with(self.provider.list_model_details, FULL_PAYLOAD)

        self.assertEqual(len(details), 2)
        first = details[0]
        self.assertEqual(tuple(first.keys()), DETAIL_FIELDS)
        self.assertEqual(first["id"], "dsh/deepseek-v4-pro")
        self.assertEqual(first["display_name"], "DeepSeek V4 Pro")
        self.assertEqual(first["context_window"], 1000000)
        self.assertEqual(first["max_input"], 1000000)
        self.assertEqual(first["max_output"], 384000)
        self.assertAlmostEqual(first["prompt_price"], 0.00000066)
        self.assertAlmostEqual(first["completion_price"], 0.00000198)
        self.assertEqual(first["provider"], "dsh")

    def test_missing_fields_are_none_not_zero(self) -> None:
        """缺失字段为 None，不编造 0。"""
        details = self.call_with(self.provider.list_model_details, BARE_PAYLOAD)

        self.assertEqual(len(details), 2)
        for detail in details:
            self.assertIsNone(detail["context_window"])
            self.assertIsNone(detail["max_input"])
            self.assertIsNone(detail["max_output"])
            self.assertIsNone(detail["prompt_price"])
            self.assertIsNone(detail["completion_price"])
        self.assertIsNone(details[0]["display_name"])
        self.assertEqual(details[1]["display_name"], "Bare Y")

    def test_partial_pricing_keeps_missing_side_none(self) -> None:
        """只给一半价格时，另一半仍为 None。"""
        payload = {
            "data": [
                {
                    "id": "x/only-prompt",
                    "pricing": {"prompt": "0.5"},
                }
            ]
        }
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertAlmostEqual(details[0]["prompt_price"], 0.5)
        self.assertIsNone(details[0]["completion_price"])

    def test_context_length_is_used_as_context_window(self) -> None:
        """只有 ``context_length`` 时也能归一化成 context_window。"""
        payload = {"data": [{"id": "x/a", "context_length": 262144}]}
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertEqual(details[0]["context_window"], 262144)

    def test_numeric_strings_are_parsed(self) -> None:
        """字符串形式的数字（网关真实形态）能解析成数值。"""
        payload = {
            "data": [
                {
                    "id": "x/a",
                    "context_length": "1000000",
                    "max_output_tokens": "128000",
                    "pricing": {"prompt": "0.00000015", "completion": "0.0000006"},
                }
            ]
        }
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertEqual(details[0]["context_window"], 1000000)
        self.assertEqual(details[0]["max_output"], 128000)
        self.assertAlmostEqual(details[0]["prompt_price"], 0.00000015)
        self.assertAlmostEqual(details[0]["completion_price"], 0.0000006)

    def test_entries_without_id_are_skipped(self) -> None:
        """没有可用 id 的条目被跳过，不产生 id=None 的脏数据。"""
        payload = {"data": [{"display_name": "无 id"}, "not-a-dict", {"id": "x/ok"}]}
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertEqual([detail["id"] for detail in details], ["x/ok"])

    def test_duplicate_ids_are_deduplicated(self) -> None:
        """重复 id 只保留一条。"""
        payload = {"data": [{"id": "x/a"}, {"id": "x/a"}]}
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertEqual(len(details), 1)

    def test_provider_falls_back_to_id_prefix(self) -> None:
        """没有 owned_by 时，provider 取模型 id 的 ``provider/`` 前缀。"""
        payload = {"data": [{"id": "jet-hub-qiniu/qwen-turbo"}]}
        details = self.call_with(self.provider.list_model_details, payload)

        self.assertEqual(details[0]["provider"], "jet-hub-qiniu")

    def test_list_models_behavior_unchanged(self) -> None:
        """``list_models()`` 行为与返回类型不变：仍是 id 字符串列表。"""
        models = self.call_with(self.provider.list_models, FULL_PAYLOAD)

        self.assertIsInstance(models, list)
        self.assertTrue(all(isinstance(item, str) for item in models))
        self.assertEqual(
            models, ["dsh/deepseek-v4-pro", "pdd/deepseek-v4.1-flash-1017"]
        )

    def test_gateway_error_raises_readable_error(self) -> None:
        """网关异常仍是可读的 Provider 异常（不静默吞掉）。"""
        with self.assertRaises(self.provider.ProviderError):
            self.call_with(self.provider.list_model_details, None, status_code=500)


class GetModelInfoTests(ModelMetaTestCase):
    """``get_model_info()``：查找、缓存与降级。"""

    def test_finds_by_exact_id(self) -> None:
        """按完整 id 命中。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("dsh/deepseek-v4-pro"), FULL_PAYLOAD
        )

        self.assertIsNotNone(info)
        self.assertEqual(info["id"], "dsh/deepseek-v4-pro")
        self.assertEqual(info["context_window"], 1000000)

    def test_find_is_case_insensitive(self) -> None:
        """大小写不敏感。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("DSH/DeepSeek-V4-Pro"), FULL_PAYLOAD
        )

        self.assertIsNotNone(info)
        self.assertEqual(info["id"], "dsh/deepseek-v4-pro")

    def test_finds_by_provider_stripped_unique_name(self) -> None:
        """去掉 provider/ 前缀后唯一命中。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("deepseek-v4.1-flash-1017"),
            FULL_PAYLOAD,
        )

        self.assertIsNotNone(info)
        self.assertEqual(info["id"], "pdd/deepseek-v4.1-flash-1017")

    def test_ambiguous_provider_prefix_returns_none(self) -> None:
        """多个 provider 下同名模型视为歧义，返回 None 而不是猜一个。"""
        payload = {
            "data": [
                {"id": "dsh/same-name"},
                {"id": "pdd/same-name"},
            ]
        }
        info = self.call_with(
            lambda: self.provider.get_model_info("same-name"), payload
        )

        self.assertIsNone(info)

    def test_unknown_model_returns_none(self) -> None:
        """未知模型返回 None。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("no/such-model"), FULL_PAYLOAD
        )

        self.assertIsNone(info)

    def test_empty_model_id_returns_none(self) -> None:
        """空模型名直接返回 None，且不发请求。"""
        info = self.call_with(lambda: self.provider.get_model_info("   "), FULL_PAYLOAD)

        self.assertIsNone(info)
        self.assertEqual(self.requests, [])

    def test_cache_hit_avoids_second_request(self) -> None:
        """60s 缓存命中：两次查询只发一次请求。"""
        with patch("httpx.Client", new=self.client_factory(FULL_PAYLOAD)):
            first = self.provider.get_model_info("dsh/deepseek-v4-pro")
            second = self.provider.get_model_info("pdd/deepseek-v4.1-flash-1017")

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(len(self.requests), 1, "缓存命中时应只发一次请求")

    def test_cache_expires_and_refetches(self) -> None:
        """缓存过期后重新拉取。"""
        with patch("httpx.Client", new=self.client_factory(FULL_PAYLOAD)):
            self.provider.get_model_info("dsh/deepseek-v4-pro")
            # 把过期时刻推到过去，等价于 TTL 过期。
            self.provider._model_meta_cache["expires_at"] = 0.0
            self.provider.get_model_info("dsh/deepseek-v4-pro")

        self.assertEqual(len(self.requests), 2, "缓存过期后应重新拉取")

    def test_gateway_failure_returns_none_without_raising(self) -> None:
        """网关失败返回 None，不抛异常。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("dsh/deepseek-v4-pro"),
            None,
            status_code=500,
        )

        self.assertIsNone(info)

    def test_gateway_unreachable_returns_none_without_raising(self) -> None:
        """连不上网关（未拦截时指向 127.0.0.1:1）返回 None，不抛异常。"""
        info = self.provider.get_model_info("dsh/deepseek-v4-pro")

        self.assertIsNone(info)

    def test_invalid_json_returns_none_without_raising(self) -> None:
        """返回非 JSON 时返回 None，不抛异常。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("dsh/deepseek-v4-pro"),
            None,
            text="<html>not json</html>",
        )

        self.assertIsNone(info)

    def test_missing_metadata_still_returns_entry(self) -> None:
        """模型存在但没有元数据时，仍返回条目，字段为 None。"""
        info = self.call_with(
            lambda: self.provider.get_model_info("bare/model-x"), BARE_PAYLOAD
        )

        self.assertIsNotNone(info)
        self.assertEqual(info["id"], "bare/model-x")
        self.assertIsNone(info["context_window"])
        self.assertIsNone(info["max_output"])

    def test_result_is_a_copy(self) -> None:
        """返回的是副本：外部改动不会污染缓存。"""
        with patch("httpx.Client", new=self.client_factory(FULL_PAYLOAD)):
            info = self.provider.get_model_info("dsh/deepseek-v4-pro")
            info["context_window"] = -1
            again = self.provider.get_model_info("dsh/deepseek-v4-pro")

        self.assertEqual(again["context_window"], 1000000)


if __name__ == "__main__":
    unittest.main()
