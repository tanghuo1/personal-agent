"""Magpie provider 模型归一化、优先级与错误验收（规格 4.3）。"""

from __future__ import annotations

import importlib.util
import importlib
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def require_provider(test_case: unittest.TestCase):
    """provider 并行实现未合入时跳过对应契约测试。"""
    try:
        available = importlib.util.find_spec("agent.provider") is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest("agent.provider 尚未合并")
    return importlib.import_module("agent.provider")


class ProviderV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = require_provider(self)
        self.addCleanup(importlib.reload, self.provider)

    def mock_response(self, status_code: int = 200, payload: object = None):
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = payload
        return response

    def test_list_models_normalizes_id_name_and_model_fields(self) -> None:
        """覆盖规格 4.3：data[].id、name、model 三种字段均归一化。"""
        payload = {
            "data": [
                {"id": "model-id"},
                {"name": "model-name"},
                {"model": "model-field"},
            ]
        }
        client = MagicMock()
        client.get.return_value = self.mock_response(payload=payload)
        client_context = MagicMock()
        client_context.__enter__.return_value = client
        client_context.__exit__.return_value = False

        with patch("httpx.Client", return_value=client_context):
            self.assertEqual(
                self.provider.list_models(), ["model-id", "model-name", "model-field"]
            )

    def test_list_models_empty_list(self) -> None:
        """覆盖规格 4.3：合法空列表返回空列表。"""
        client = MagicMock()
        client.get.return_value = self.mock_response(payload={"data": []})
        client_context = MagicMock()
        client_context.__enter__.return_value = client
        client_context.__exit__.return_value = False

        with patch("httpx.Client", return_value=client_context):
            self.assertEqual(self.provider.list_models(), [])

    def test_list_models_non_200_and_bad_json_raise_readable_errors(self) -> None:
        """覆盖规格 4.3：非 200 和坏 JSON 转为可读 Provider 异常。"""
        for response in (
            self.mock_response(status_code=503),
            self.mock_response(status_code=200),
        ):
            if response.status_code == 200:
                response.json.side_effect = ValueError("bad json")
            client = MagicMock()
            client.get.return_value = response
            client_context = MagicMock()
            client_context.__enter__.return_value = client
            client_context.__exit__.return_value = False
            with self.subTest(status=response.status_code):
                with patch("httpx.Client", return_value=client_context):
                    with self.assertRaises(self.provider.ProviderError) as caught:
                        self.provider.list_models()
                self.assertNotIsInstance(caught.exception, ValueError)
                self.assertTrue(str(caught.exception).strip())

    def test_resolve_model_priority_active_then_default_then_legacy(self) -> None:
        """覆盖规格 4.3：active_model → DEFAULT_MODEL → AGENT_MODEL 优先级。"""
        with patch(
            "agent.config.get_settings",
            return_value=SimpleNamespace(default_model="configured-default", model="legacy-model"),
        ):
            self.assertEqual(self.provider.resolve_model(), "configured-default")
            self.provider.set_active_model(" active-model ")
            self.assertEqual(self.provider.resolve_model(), "active-model")

        with patch.object(self.provider, "get_active_model", return_value=None), patch(
            "agent.config.get_settings",
            return_value=SimpleNamespace(default_model="", model="legacy-model"),
        ):
            self.assertEqual(self.provider.resolve_model(), "legacy-model")

    def test_resolve_model_uses_active_before_default(self) -> None:
        """覆盖规格 4.3：会话 active_model 高于 DEFAULT_MODEL。"""
        with patch.object(self.provider, "get_active_model", return_value="session-model"), patch(
            "agent.config.get_settings",
            return_value=SimpleNamespace(default_model="configured-default", model="legacy-model"),
        ):
            self.assertEqual(self.provider.resolve_model(), "session-model")

    def test_resolve_model_fails_readably_when_all_sources_empty(self) -> None:
        """覆盖规格 4.3：没有任何模型配置时报可读错误。"""
        with patch.object(self.provider, "get_active_model", return_value=None), patch(
            "agent.config.get_settings",
            return_value=SimpleNamespace(default_model="", model=""),
        ):
            with self.assertRaises(self.provider.ProviderConfigError) as caught:
                self.provider.resolve_model()
        self.assertTrue(str(caught.exception).strip())

    def test_set_active_model_trims_and_rejects_empty(self) -> None:
        """覆盖规格 4.3：会话模型 trim，空串拒绝。"""
        self.provider.set_active_model("  chosen-model \t")
        self.assertEqual(self.provider.get_active_model(), "chosen-model")
        with self.assertRaises(self.provider.ProviderConfigError):
            self.provider.set_active_model("  \t")


if __name__ == "__main__":
    unittest.main()
