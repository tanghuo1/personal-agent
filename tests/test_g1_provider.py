"""G1 / provider 验收：鉴权头、调用方标识、配置判定、本地代理绕过、连接失败。

说明：
- 全部通过 ``httpx.MockTransport`` 拦截请求，不访问真实网络；
- 网关地址指向 ``127.0.0.1:1``，即使拦截失效也是本机立即拒绝，不会打到真实网关；
- ``DATA_DIR`` 一律指向临时目录，避免污染仓库内的 ``data/``；
- 依据 ``SPEC-CLI-v3.md`` 第 4.1 / 4.5 / 5.1 / 7 节：鉴权头、调用方标识、
  ``is_configured`` 判定（含 P2-4 入口修正）、本机地址四形态、连接拒绝异常；
- 对实现细节不确定的部分（调用方标识的字段名与承载位置）采用行为断言，
  避免绑定具体实现。
"""

from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 测试用网关地址：本机、且无服务监听，拦截失效时会立即连接拒绝。
TEST_BASE_URL = "http://127.0.0.1:1/v1"
# 鉴权断言用的密钥；两个来源设成同一值，实现取任一来源都能得到同一请求头。
TEST_API_KEY = "e2e-g1-test-key-0123456789abcdef"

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
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
    # G1/P2-4：``data/config.json`` 缺失时实现会回退 ``%APPDATA%\\personal-agent\\config.json``；
    # 这里一并清空，由各用例显式指向临时目录，避免读到开发机真实配置。
    "APPDATA",
)

# 调用方标识在 Settings 上可能使用的字段名（规格未给出准确命名）。
_CALLER_ID_FIELDS = ("caller_id", "magpie_caller_id", "caller")


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


def isolate_env(test_case: unittest.TestCase, **overrides: str) -> None:
    """清空相关环境变量后再写入本次用例需要的值。"""
    env = patch.dict(os.environ, {}, clear=False)
    env.start()
    test_case.addCleanup(env.stop)
    for name in _ENV_KEYS:
        os.environ.pop(name, None)
    for key, value in overrides.items():
        if value is not None:
            os.environ[key] = value


def flat_request(request) -> str:
    """把请求压平成可搜索文本：方法 + URL + 全部头 + 请求体。"""
    parts = [request.method, str(request.url)]
    for key, value in request.headers.items():
        parts.append(f"{key}: {value}")
    try:
        body = request.content
    except Exception:  # noqa: BLE001 - 流式请求体读不到时忽略
        body = b""
    if body:
        parts.append(body.decode("utf-8", "replace"))
    return "\n".join(parts)


class _MockTransportCase(unittest.TestCase):
    """提供 mock transport 客户端工厂的公共基类。"""

    def setUp(self) -> None:
        # 动态导入：与实现侧一致，避免静态分析因解释器环境差异误报。
        self.httpx = importlib.import_module("httpx")
        self.provider = require_module(self, "agent.provider")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-g1-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        isolate_env(
            self,
            DATA_DIR=str(self.tmp_dir),
            # P2-4：模型解析会回退 %APPDATA%\\personal-agent\\config.json，必须一并隔离。
            APPDATA=str(self.tmp_dir / "appdata"),
            NO_COLOR="1",
        )
        self.requests: list = []
        self.client_kwargs: list[dict] = []

    def client_factory(
        self,
        payload: dict | None = None,
        status_code: int = 200,
        text: str | None = None,
    ):
        """构造 httpx.Client 替身：保留真实 Client，仅替换 transport。

        ``text`` 非 None 时返回纯文本响应体（用于构造非 JSON 响应）。
        """
        requests = self.requests
        client_kwargs = self.client_kwargs
        real_client = self.httpx.Client

        def handler(request: "object"):
            requests.append(request)
            if text is not None:
                return self.httpx.Response(status_code, text=text)
            return self.httpx.Response(
                status_code, json=payload if payload is not None else {"data": []}
            )

        def factory(*args, **kwargs):
            client_kwargs.append(dict(kwargs))
            kwargs["transport"] = self.httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        return factory

    def run_list_models(self, base_url: str = TEST_BASE_URL) -> list[str]:
        """在 mock transport 下调用 list_models。"""
        os.environ["MAGPIE_BASE_URL"] = base_url
        with patch("httpx.Client", new=self.client_factory({"data": [{"id": "m1"}]})):
            return self.provider.list_models()

    def request_headers(self, index: int = 0) -> dict[str, str]:
        """返回第 index 次请求的小写化请求头。"""
        self.assertGreater(len(self.requests), index, "未观察到预期次数的请求")
        return {key.lower(): value for key, value in self.requests[index].headers.items()}

    def caller_id_value(self, provider_config) -> tuple[str, str]:
        """返回 (来源名, 调用方标识)：Settings 或 GatewaySettings 任一承载均可。"""
        sources = [("Settings", provider_config.get_settings())]
        try:
            sources.append(("GatewaySettings", self.provider.get_gateway_settings()))
        except Exception:  # noqa: BLE001 - provider 未合并/读取失败时只看 Settings
            pass
        for source_name, obj in sources:
            for name in _CALLER_ID_FIELDS:
                if hasattr(obj, name):
                    return source_name, getattr(obj, name)
        self.fail(
            "Settings / GatewaySettings 尚未提供调用方标识字段（MAGPIE_CALLER_ID，"
            "期望字段名之一：caller_id / magpie_caller_id / caller）：G1 未合并"
        )


class AuthorizationHeaderTests(_MockTransportCase):
    def test_list_models_sends_bearer_authorization_header(self) -> None:
        """G1：caller_id 非空时鉴权头为 ``Bearer magpie-<caller_id>``。

        Magpie 实测（本机 3425 网关）只按该形态归属 Agent：默认 caller_id
        为 ``personal-agent``，显式 ``MAGPIE_CALLER_ID`` 覆盖后同步生效。
        """
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        for env_value, expected_token in (
            (None, "magpie-personal-agent"),
            ("ci-runner-7", "magpie-ci-runner-7"),
        ):
            with self.subTest(caller_id=expected_token):
                if env_value is None:
                    os.environ.pop("MAGPIE_CALLER_ID", None)
                else:
                    os.environ["MAGPIE_CALLER_ID"] = env_value
                self.requests.clear()

                models = self.run_list_models()

                self.assertEqual(models, ["m1"])
                self.assertEqual(len(self.requests), 1, "list_models 应恰好发出一次请求")
                header = self.requests[0].headers.get("authorization")
                self.assertEqual(
                    header,
                    f"Bearer {expected_token}",
                    "鉴权头未使用 magpie-<caller_id> 形态（Magpie 实测归属口径）",
                )

    def test_authorization_falls_back_to_api_key_when_caller_id_empty(self) -> None:
        """G1：caller_id 为空时鉴权头回退为 ``Bearer <MAGPIE_API_KEY>``。

        注：环境变量 ``MAGPIE_CALLER_ID=""`` 会回落到默认值 personal-agent，
        所以这里直接构造空 caller_id 的网关快照，验证令牌回退分支。
        """
        os.environ["MAGPIE_API_KEY"] = "magpie-only-key-1234"
        os.environ.pop("OPENAI_API_KEY", None)
        gateway_without_caller = self.provider.GatewaySettings(
            base_url=TEST_BASE_URL,
            api_key="magpie-only-key-1234",
            default_model="",
            caller_id="",
        )

        with patch.object(
            self.provider, "get_gateway_settings", return_value=gateway_without_caller
        ), patch("httpx.Client", new=self.client_factory({"data": [{"id": "m1"}]})):
            models = self.provider.list_models()

        self.assertEqual(models, ["m1"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            self.requests[0].headers.get("authorization"),
            "Bearer magpie-only-key-1234",
            "caller_id 为空时鉴权头未回退到 MAGPIE_API_KEY",
        )

    def test_local_gateway_without_explicit_key_still_works(self) -> None:
        """G1/5.1：本机免 Key 网关在未显式配置 Key 时仍能拉取模型。"""
        os.environ.pop("MAGPIE_API_KEY", None)
        os.environ.pop("OPENAI_API_KEY", None)

        models = self.run_list_models(base_url="http://127.0.0.1:3425/v1")

        self.assertEqual(models, ["m1"], "本机网关不应因未配置 Key 而失败")
        self.assertEqual(len(self.requests), 1)


class CallerIdTests(_MockTransportCase):
    def test_settings_default_caller_id_is_personal_agent(self) -> None:
        """G1：``MAGPIE_CALLER_ID`` 未设置时默认 ``personal-agent``。

        注：SPEC 5.1 正文写作 ``magpie-personal-agent``，与 §7 契约表的默认值
        ``personal-agent`` 不一致；本用例以 §7 契约表为准，实现侧需保持一致。
        """
        provider_config = require_module(self, "agent.config")
        source, value = self.caller_id_value(provider_config)
        self.assertEqual(value, "personal-agent", f"{source} 的调用方标识默认值不符")

    def test_settings_caller_id_follows_env(self) -> None:
        """G1：``MAGPIE_CALLER_ID`` 覆盖默认调用方标识。"""
        os.environ["MAGPIE_CALLER_ID"] = "ci-runner-7"
        provider_config = require_module(self, "agent.config")
        source, value = self.caller_id_value(provider_config)
        self.assertEqual(value, "ci-runner-7", f"{source} 未跟随 MAGPIE_CALLER_ID")

    def test_request_carries_caller_id(self) -> None:
        """G1：请求携带调用方标识（默认值与显式配置各验一次）。"""
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        for env_value, expected in ((None, "personal-agent"), ("ci-runner-7", "ci-runner-7")):
            with self.subTest(caller_id=expected):
                if env_value is None:
                    os.environ.pop("MAGPIE_CALLER_ID", None)
                else:
                    os.environ["MAGPIE_CALLER_ID"] = env_value
                self.requests.clear()
                self.run_list_models()
                self.assertEqual(len(self.requests), 1)
                blob = flat_request(self.requests[0])
                self.assertIn(
                    expected,
                    blob,
                    f"请求未携带调用方标识 {expected!r}：G1 未合并\n{blob}",
                )

    def test_caller_id_is_carried_in_request_headers(self) -> None:
        """G1：调用方标识进入请求头（默认值与显式配置各验一次）。"""
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        for env_value, expected in ((None, "personal-agent"), ("ci-runner-7", "ci-runner-7")):
            with self.subTest(caller_id=expected):
                if env_value is None:
                    os.environ.pop("MAGPIE_CALLER_ID", None)
                else:
                    os.environ["MAGPIE_CALLER_ID"] = env_value
                self.requests.clear()
                self.run_list_models()
                headers = self.request_headers()
                matched = {key: value for key, value in headers.items() if expected in value}
                self.assertTrue(
                    matched,
                    f"调用方标识 {expected!r} 未出现在任何请求头：G1 未合并\n{headers}",
                )


class IsConfiguredTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-g1-cfg-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        isolate_env(
            self,
            DATA_DIR=str(self.tmp_dir),
            # P2-4：只隔离 DATA_DIR 时，模型解析仍会读到开发机真实
            # %APPDATA%\\personal-agent\\config.json，导致“未配模型”用例被污染。
            APPDATA=str(self.tmp_dir / "appdata"),
            NO_COLOR="1",
        )

    def test_base_url_and_key_configured_is_true(self) -> None:
        """G1：只配置 base_url + key 时 ``is_configured`` 为 True。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_BASE_URL"] = TEST_BASE_URL
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        settings = self.config.get_settings()
        self.assertIs(settings.is_configured, True)

    def test_all_empty_is_false(self) -> None:
        """G1：网关与 OpenAI 两侧地址/Key 都为空时 ``is_configured`` 为 False。

        Magpie 地址/Key 都有文档默认值，环境变量置空会回落到默认值（默认即真），
        所以这里显式构造空快照验证判定语义。
        """
        blank = dataclasses.replace(
            self.config.get_settings(),
            base_url="",
            api_key="",
            magpie_base_url="",
            magpie_api_key="",
        )
        self.assertIs(blank.is_configured, False)

    def test_model_only_is_false(self) -> None:
        """G1：只有模型名、没有任何地址/Key 时 ``is_configured`` 为 False。"""
        only_model = dataclasses.replace(
            self.config.get_settings(),
            model="only-a-model",
            default_model="only-a-model",
            base_url="",
            api_key="",
            magpie_base_url="",
            magpie_api_key="",
        )
        self.assertIs(only_model.is_configured, False)

    def test_configured_without_model_is_true(self) -> None:
        """G1/P2-4：网关 base_url + key 齐备即可进入，缺 DEFAULT_MODEL 也算已配置。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ.pop("DEFAULT_MODEL", None)
        os.environ.pop("AGENT_MODEL", None)

        settings = self.config.get_settings()
        self.assertIs(
            settings.is_configured,
            True,
            "只配网关未配模型时应允许进入 REPL（模型解析推迟到首轮）：P2-4 未合并",
        )
        self.assertEqual(settings.default_model, "")

    def test_magpie_key_only_is_true(self) -> None:
        """G1/5.1：只配置 MAGPIE_API_KEY（base_url 走默认值）时视为已配置。"""
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("MAGPIE_BASE_URL", None)

        settings = self.config.get_settings()
        self.assertIs(settings.is_configured, True)

    def test_base_url_only_is_false(self) -> None:
        """G1/5.1：只有地址、没有任何 Key 时不算已配置。"""
        base_url_only = dataclasses.replace(
            self.config.get_settings(),
            base_url=TEST_BASE_URL,
            api_key="",
            magpie_base_url=TEST_BASE_URL,
            magpie_api_key="",
        )
        self.assertIs(base_url_only.is_configured, False)

    def test_is_configured_is_strict_bool(self) -> None:
        """G1：``is_configured`` 返回布尔值，而非真值/None 的三态残留。"""
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        self.assertIsInstance(self.config.get_settings().is_configured, bool)
        os.environ.pop("MAGPIE_API_KEY", None)
        os.environ.pop("OPENAI_API_KEY", None)
        self.assertIsInstance(self.config.get_settings().is_configured, bool)


class LocalBaseUrlTests(_MockTransportCase):
    def test_local_forms_detected(self) -> None:
        """G1/4.5：四种本机地址形态都判定为本地。"""
        local_addresses = (
            "127.0.0.1",
            "localhost",
            "::1",
            "http://[::1]",
            "http://127.0.0.1:3425/v1",
            "http://localhost:3425/v1",
            "http://[::1]:3425/v1",
        )
        for address in local_addresses:
            with self.subTest(address=address):
                self.assertIs(
                    self.provider.is_local_base_url(address),
                    True,
                    f"本机地址未被识别为本地：{address}",
                )

    def test_non_local_address_is_not_local(self) -> None:
        """G1/4.5：公网地址不判定为本地（不绕过代理）。"""
        for address in ("https://api.openai.com/v1", "http://10.0.0.5:3425/v1"):
            with self.subTest(address=address):
                self.assertIs(self.provider.is_local_base_url(address), False)

    def test_local_forms_case_and_scheme_variants(self) -> None:
        """G1/4.5：大小写、带/不带协议和端口的本机写法都判定为本地。"""
        for address in (
            "LOCALHOST",
            "http://LOCALHOST",
            "http://localhost",
            "http://127.0.0.1",
            "http://[::1]",
        ):
            with self.subTest(address=address):
                self.assertIs(
                    self.provider.is_local_base_url(address),
                    True,
                    f"本机地址未被识别为本地：{address}",
                )

    def test_lookalike_host_is_not_local(self) -> None:
        """G1/4.5：包含本机名但不是本机的主机名不得误判（防子串匹配）。"""
        for address in (
            "http://localhost.evil.com/v1",
            "http://127.0.0.1.evil.com/v1",
            "http://notlocalhost/v1",
            "http://[::1].evil.com/v1",
        ):
            with self.subTest(address=address):
                self.assertIs(
                    self.provider.is_local_base_url(address),
                    False,
                    f"非本机地址被误判为本地：{address}",
                )

    def test_malformed_input_is_not_local_without_raising(self) -> None:
        """G1/4.5：空串、坏 URL 不判定为本地也不抛异常。"""
        for address in ("", "   ", "not a url", "http://", "::1:3425"):
            with self.subTest(address=address):
                self.assertIs(
                    self.provider.is_local_base_url(address),
                    False,
                    f"非法地址不应判定为本地：{address!r}",
                )

    def test_local_gateway_bypasses_proxy(self) -> None:
        """G1/4.5：本机网关的 HTTP 客户端禁用环境代理（trust_env=False）。"""
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        for address in ("http://127.0.0.1:3425/v1", "http://[::1]:3425/v1"):
            with self.subTest(address=address):
                self.client_kwargs.clear()
                self.run_list_models(base_url=address)
                self.assertTrue(self.client_kwargs, "未观察到 httpx.Client 构造参数")
                kwargs = self.client_kwargs[0]
                self.assertIs(
                    kwargs.get("trust_env"),
                    False,
                    f"本机网关未绕过系统代理（期望 trust_env=False）：{kwargs}",
                )


class GatewayUnavailableTests(_MockTransportCase):
    def test_connection_refused_becomes_readable_gateway_error(self) -> None:
        """G1/4.5：连接被拒绝时抛 ``GatewayUnavailableError``，信息可读。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY
        os.environ["REQUEST_TIMEOUT"] = "3"

        with self.assertRaises(self.provider.GatewayUnavailableError) as caught:
            self.provider.list_models()

        message = str(caught.exception).strip()
        self.assertTrue(message, "异常信息为空")
        self.assertNotIn("Traceback", message)
        self.assertIn("127.0.0.1:1", message, f"异常信息未包含网关地址：{message!r}")
        self.assertIn("网关", message, f"异常信息应为可读中文提示：{message!r}")

    def test_gateway_error_is_provider_error(self) -> None:
        """G1/4.5：网关异常属于 ProviderError，上层可统一捕获转可读提示。"""
        self.assertIsInstance(
            self.provider.GatewayUnavailableError("网关不可用"),
            self.provider.ProviderError,
        )

    def test_http_error_status_becomes_readable_error(self) -> None:
        """G1/5.2：网关返回 5xx 时转可读异常，不抛原始堆栈。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        with patch(
            "httpx.Client",
            new=self.client_factory(status_code=500, payload={"error": "boom"}),
        ):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.list_models()

        message = str(caught.exception)
        self.assertIn("500", message, f"异常信息未包含状态码：{message!r}")
        self.assertNotIn("Traceback", message)
        self.assertNotIn(TEST_API_KEY, message, "异常信息泄漏了完整 Key")

    def test_non_json_body_becomes_readable_error(self) -> None:
        """G1/5.2：网关返回非 JSON 内容时转可读异常。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        with patch(
            "httpx.Client",
            new=self.client_factory(status_code=200, text="<html>not json</html>"),
        ):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.list_models()

        self.assertNotIn("Traceback", str(caught.exception))

    def test_connection_error_message_does_not_leak_api_key(self) -> None:
        """G1/4.1：网关不可用的可读提示不含完整 Key（脱敏要求）。"""
        os.environ["MAGPIE_BASE_URL"] = TEST_BASE_URL
        os.environ["MAGPIE_API_KEY"] = TEST_API_KEY
        os.environ["OPENAI_API_KEY"] = TEST_API_KEY

        with self.assertRaises(self.provider.GatewayUnavailableError) as caught:
            self.provider.list_models()

        self.assertNotIn(TEST_API_KEY, str(caught.exception))


class CommandDispatchTests(unittest.TestCase):
    """G1/5.1：命令分发对网关异常给出可读输出，模型切换落在会话状态上。"""

    def setUp(self) -> None:
        self.commands = require_module(self, "cli.commands")
        self.provider = require_module(self, "agent.provider")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-g1-cmd-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        isolate_env(
            self,
            DATA_DIR=str(self.tmp_dir),
            # P2-4：持久化模型兜底路径也在 APPDATA 下，一并隔离。
            APPDATA=str(self.tmp_dir / "appdata"),
            NO_COLOR="1",
            MAGPIE_BASE_URL=TEST_BASE_URL,
            MAGPIE_API_KEY=TEST_API_KEY,
            OPENAI_API_KEY=TEST_API_KEY,
            REQUEST_TIMEOUT="3",
        )

    def test_models_command_reports_gateway_unavailable_without_stack(self) -> None:
        """G1/4.5：/models 在网关不可达时返回可读中文提示，不抛堆栈。"""
        output = self.commands.dispatch_command("/models")

        self.assertIsInstance(output, str)
        self.assertTrue(output.strip(), "/models 输出为空")
        self.assertIn("网关", output, f"提示应为可读中文：{output!r}")
        self.assertNotIn("Traceback", output)
        self.assertNotIn(TEST_API_KEY, output, "/models 输出泄漏了完整 Key")

    def test_model_command_updates_session_model(self) -> None:
        """G1/5.1：/model <名称> 后会话模型立即生效（进程内状态变更）。

        用子进程执行，避免把会话模型全局状态泄漏给同进程内的其它用例。
        """
        code = (
            "from cli import commands;"
            "from agent import provider;"
            "commands.dispatch_command('/model g1-dispatch-model');"
            "print('RESULT=' + str(provider.get_active_model()))"
        )
        completed = subprocess.run(  # noqa: S603 - 固定解释器与自建代码
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, f"/model 子进程失败：{completed.stderr}")
        self.assertIn(
            "RESULT=g1-dispatch-model",
            completed.stdout,
            f"/model 未改变会话模型：{completed.stdout!r}\n{completed.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
