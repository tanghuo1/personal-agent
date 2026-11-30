"""G2 /usage 验收：用量数据层归一化、参数校验、错误降级与 ``/usage`` 命令输出契约。

说明（依据 ``SPEC-CLI-v3.md`` 5.2、4.2）：
- 数据层（``agent.provider.get_usage_summary`` / ``get_usage_requests``）已合并，
  用例直接断言其对外契约；
- 命令层（``/usage``）由同事并行实现，未合并前派发返回「暂未接入」占位提示；
  相关用例按仓库既有做法 ``skipTest`` 并在原因里写明，命令合入后自动生效，
  避免长期红叉掩盖真正的缺口；
- 一律用 ``httpx.MockTransport`` 拦截请求，或指向 ``127.0.0.1:1``（无服务监听，
  立即连接拒绝），不访问真实网络；
- ``DATA_DIR`` 一律临时目录，不污染仓库内 ``data/``。

契约要点（规格 5.2）：
1. 汇总字段齐全；网关没给的字段为 ``None``，不编造数字；
2. ``agents[]`` 有本 Agent 分项时取分项，不拿全网关汇总顶替（``scope=agent``）；
3. 分页参数非法抛可读异常；记录结构固定；
4. 网络失败 / 非 200 / 坏 JSON 转可读 ``ProviderError``；
5. 命令行输出含请求次数与 token，费用为 ``None`` 时不显示成本，网关报错单行提示且不退出 REPL。
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import io
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# 测试用网关地址：本机、无服务监听；拦截失效时会立即连接拒绝，不会打到真实网关。
TEST_BASE_URL = "http://127.0.0.1:1/v1"
TEST_API_KEY = "e2e-g1-test-key-0123456789abcdef"
TEST_CALLER_ID = "usage-test-agent"
OTHER_CALLER_ID = "someone-else"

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
    "HISTORY_LIMIT",
    "REQUEST_TIMEOUT",
    "PERSONAL_AGENT_DEBUG",
    "NO_COLOR",
)

# 用量汇总固定字段（规格 5.2 / provider docstring）。
SUMMARY_FIELDS = (
    "period",
    "since",
    "agent",
    "scope",
    "calls",
    "input",
    "output",
    "cache_read",
    "cache_write",
    "cost",
    "errors",
)

# 逐条记录固定字段（规格 5.2：session、模型、token 明细）。
RECORD_FIELDS = (
    "time",
    "model",
    "provider",
    "status",
    "input",
    "output",
    "cache_read",
    "cache_write",
    "cost",
    "duration_ms",
    "session",
    "agent",
    "endpoint",
    "request_id",
)

USAGE_REQUESTS_KEYS = ("period", "agent", "limit", "offset", "total", "count", "records")

# 命令层未合并前派发返回的占位提示特征。
_PLACEHOLDER_MARKERS = ("暂未接入", "尚未接入", "未实现", "开发中")
# /help 里不允许残留的占位说明。
_PENDING_HELP_MARKERS = (
    "暂未接入",
    "尚未接入",
    "接入后可用",
    "G2",
    "占位",
    "TODO",
    "待后续",
    "后续版本",
)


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


def readable_message(test_case: unittest.TestCase, message: str, *, param: str) -> None:
    """断言异常/提示信息「可读」：非空、含中文、带参数名、无堆栈、不含完整 Key。"""
    text = (message or "").strip()
    test_case.assertTrue(text, "异常信息为空")
    test_case.assertNotIn("Traceback", text, f"异常信息带堆栈：{text!r}")
    test_case.assertNotIn(TEST_API_KEY, text, "异常信息泄漏了完整 Key")
    test_case.assertTrue(
        any(ord(char) > 127 for char in text),
        f"异常信息应为可读中文提示：{text!r}",
    )
    if param:
        test_case.assertIn(param, text.lower(), f"异常信息未指明参数 {param}：{text!r}")


def is_placeholder(output: str) -> bool:
    """派发结果是否为「命令未接入」占位提示。"""
    return any(marker in str(output) for marker in _PLACEHOLDER_MARKERS)


def digits_text(output: str) -> str:
    """去掉数字千分位分隔符，使 ``3400`` / ``3,400`` 两种展示都能命中。"""
    return re.sub(r"(?<=\d)[,\uFF0C](?=\d)", "", output)


class _MockGatewayCase(unittest.TestCase):
    """提供 httpx 拦截工厂：保留真实 Client，只替换 transport。"""

    def setUp(self) -> None:
        self.httpx = importlib.import_module("httpx")
        self.provider = require_module(self, "agent.provider")

        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent-g2-usage-"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        isolate_env(
            self,
            DATA_DIR=str(self.tmp_dir),
            NO_COLOR="1",
            LOG_LEVEL="WARNING",
            MAGPIE_BASE_URL=TEST_BASE_URL,
            MAGPIE_API_KEY=TEST_API_KEY,
            MAGPIE_CALLER_ID=TEST_CALLER_ID,
            DEFAULT_MODEL="usage-test-model",
            REQUEST_TIMEOUT="3",
        )

        self.requests: list = []
        self.client_kwargs: list[dict] = []

    def mock_gateway(
        self,
        payload: dict | list | None = None,
        status_code: int = 200,
        text: str | None = None,
    ):
        """构造 ``patch("httpx.Client")`` 替身，返回上下文管理器。"""
        requests = self.requests
        client_kwargs = self.client_kwargs
        real_client = self.httpx.Client

        def handler(request):
            requests.append(request)
            if text is not None:
                return self.httpx.Response(status_code, text=text)
            body = {"data": []} if payload is None else payload
            return self.httpx.Response(status_code, json=body)

        def factory(*args, **kwargs):
            client_kwargs.append(dict(kwargs))
            kwargs["transport"] = self.httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        return patch("httpx.Client", new=factory)

    def request_params(self, index: int = 0) -> dict[str, str]:
        """返回第 index 次请求的查询参数。"""
        self.assertGreater(len(self.requests), index, "未观察到预期次数的网关请求")
        return dict(self.requests[index].url.params)

    def request_headers(self, index: int = 0) -> dict[str, str]:
        """返回第 index 次请求的小写化请求头。"""
        self.assertGreater(len(self.requests), index, "未观察到预期次数的网关请求")
        return {key.lower(): value for key, value in self.requests[index].headers.items()}

    def request_path(self, index: int = 0) -> str:
        """返回第 index 次请求的路径。"""
        self.assertGreater(len(self.requests), index, "未观察到预期次数的网关请求")
        return self.requests[index].url.path


# ---------------------------------------------------------------------------
# 汇总：字段归一化与 Agent 口径
# ---------------------------------------------------------------------------
class UsageSummaryTests(_MockGatewayCase):
    """``get_usage_summary`` 的字段契约（规格 5.2 汇总优先 / 不编造数字）。"""

    def test_summary_returns_all_documented_fields(self) -> None:
        """G2/5.2：汇总返回固定字段集合，便于 CLI 直接取值。"""
        payload = {
            "period": "30d",
            "since": "2026-11-01T00:00:00Z",
            "agents": [
                {
                    "id": TEST_CALLER_ID,
                    "calls": 12,
                    "input": 3400,
                    "output": 1200,
                    "cache_read": 800,
                    "cache_write": 100,
                    "cost": 0.42,
                    "errors": 1,
                }
            ],
        }
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary()

        self.assertIsInstance(summary, dict)
        missing = [field for field in SUMMARY_FIELDS if field not in summary]
        self.assertEqual(missing, [], f"汇总缺少字段：{missing}")
        self.assertEqual(summary["calls"], 12)
        self.assertEqual(summary["input"], 3400)
        self.assertEqual(summary["output"], 1200)
        self.assertEqual(summary["cache_read"], 800)
        self.assertEqual(summary["cache_write"], 100)
        self.assertAlmostEqual(summary["cost"], 0.42)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["agent"], TEST_CALLER_ID)

    def test_summary_uses_agent_breakdown_not_gateway_totals(self) -> None:
        """G2/5.2：``agents[]`` 有本 Agent 分项时取分项，不拿全网关数字顶替。"""
        payload = {
            "calls": 9999,
            "input": 9_999_999,
            "output": 9_999_999,
            "cache_read": 9_999_999,
            "cost": 999.0,
            "agents": [
                {"id": OTHER_CALLER_ID, "calls": 500, "input": 50_000},
                {
                    "id": TEST_CALLER_ID,
                    "calls": 7,
                    "input": 100,
                    "output": 50,
                    "cache_read": 20,
                    "cost": 0.5,
                },
            ],
        }
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary()

        self.assertEqual(summary["scope"], "agent", "取到本 Agent 分项时 scope 应为 agent")
        self.assertEqual(summary["calls"], 7, "取了全网关汇总请求次数而非本 Agent 分项")
        self.assertEqual(summary["input"], 100, "取了全网关输入 token 而非本 Agent 分项")
        self.assertEqual(summary["output"], 50)
        self.assertEqual(summary["cache_read"], 20)
        self.assertAlmostEqual(summary["cost"], 0.5)

    def test_summary_missing_fields_are_none_not_fabricated(self) -> None:
        """G2/5.2：网关未给的字段为 ``None``，不编造 0 或占位数字。"""
        payload = {"agents": [{"id": TEST_CALLER_ID}]}
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary()

        for field in ("calls", "input", "output", "cache_read", "cache_write", "cost", "errors"):
            with self.subTest(field=field):
                self.assertIsNone(summary[field], f"缺字段 {field} 被编造成 {summary[field]!r}")
        self.assertIsNone(summary["since"])

    def test_summary_unknown_agent_breakdown_yields_none(self) -> None:
        """G2/5.2：分项里没有本 Agent 时宁可留空，也不回退全网关数字。"""
        payload = {
            "calls": 4321,
            "input": 111,
            "agents": [{"id": OTHER_CALLER_ID, "calls": 4321}],
        }
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary()

        self.assertEqual(summary["scope"], "agent")
        self.assertIsNone(summary["calls"], "未命中本 Agent 分项时回退成了全网关请求次数")
        self.assertIsNone(summary["input"], "未命中本 Agent 分项时回退成了全网关 token")

    def test_summary_without_breakdown_marks_non_agent_scope(self) -> None:
        """G2/5.2：网关未提供 ``agents[]`` 时退回顶层数值，但必须标明不是按 Agent 过滤。"""
        payload = {"period": "7d", "calls": 31, "input": 700, "output": 300}
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary("7d")

        self.assertNotEqual(
            summary["scope"], "agent", "无分项时不应声称数值取自本 Agent"
        )
        self.assertEqual(summary["period"], "7d")
        self.assertEqual(summary["calls"], 31)
        self.assertEqual(summary["input"], 700)

    def test_summary_maps_gateway_field_aliases(self) -> None:
        """G2/5.2：网关字段别名（requests / prompt_tokens / cached_tokens / cost_usd）也能归一化。"""
        payload = {
            "agents": [
                {
                    "id": TEST_CALLER_ID,
                    "requests": 5,
                    "prompt_tokens": 120,
                    "completion_tokens": 60,
                    "cached_tokens": 30,
                    "cache_write_tokens": 10,
                    "cost_usd": 1.25,
                }
            ]
        }
        with self.mock_gateway(payload):
            summary = self.provider.get_usage_summary()

        self.assertEqual(summary["calls"], 5)
        self.assertEqual(summary["input"], 120)
        self.assertEqual(summary["output"], 60)
        self.assertEqual(summary["cache_read"], 30)
        self.assertEqual(summary["cache_write"], 10)
        self.assertAlmostEqual(summary["cost"], 1.25)

    def test_summary_period_falls_back_to_30d(self) -> None:
        """G2/5.2：区间为空时回落 ``30d``，并把该区间带给网关。"""
        with self.mock_gateway({"agents": [{"id": TEST_CALLER_ID, "calls": 1}]}):
            summary = self.provider.get_usage_summary("   ")

        self.assertEqual(summary["period"], "30d")
        self.assertEqual(self.request_params().get("period"), "30d")

    def test_summary_request_targets_usage_endpoint_with_caller_identity(self) -> None:
        """G2/5.2 + G1：只读本 Agent 口径——请求带 agent 参数与 magpie-<caller> 鉴权。"""
        with self.mock_gateway({"agents": [{"id": TEST_CALLER_ID, "calls": 1}]}):
            self.provider.get_usage_summary()

        self.assertIn("magpie", self.request_path(), f"请求路径不是用量接口：{self.request_path()}")
        self.assertIn("usage", self.request_path())
        params = self.request_params()
        self.assertEqual(params.get("agent"), TEST_CALLER_ID, "未带本 Agent 标识（规格 5.2）")
        headers = self.request_headers()
        self.assertEqual(
            headers.get("authorization"),
            f"Bearer magpie-{TEST_CALLER_ID}",
            "用量请求未按 G1 携带调用方标识",
        )
        # 本地网关必须绕过系统代理（G1/4.5）；否则代理会改写请求头。
        self.assertTrue(self.client_kwargs, "未观察到 httpx.Client 构造参数")
        self.assertIs(self.client_kwargs[0].get("trust_env"), False)

    def test_summary_non_object_payload_raises_readable_error(self) -> None:
        """G2/5.2：响应结构不符（JSON 数组）转可读 ProviderError。"""
        with self.mock_gateway([1, 2, 3]):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_summary()

        message = str(caught.exception)
        self.assertNotIn("Traceback", message)

    def test_summary_connection_failure_raises_readable_error(self) -> None:
        """G2/5.2：网关不可达转 ``GatewayUnavailableError``，信息可读且不含 Key。"""
        with self.assertRaises(self.provider.ProviderError) as caught:
            self.provider.get_usage_summary()

        self.assertIsInstance(caught.exception, self.provider.GatewayUnavailableError)
        message = str(caught.exception)
        self.assertNotIn("Traceback", message)
        self.assertNotIn(TEST_API_KEY, message, "异常信息泄漏了完整 Key")
        self.assertIn("127.0.0.1:1", message, f"异常信息未包含网关地址：{message!r}")
        self.assertTrue(any(ord(char) > 127 for char in message), "异常信息应为可读中文")

    def test_summary_http_error_status_raises_readable_error(self) -> None:
        """G2/5.2：非 200 转可读异常（带状态码），不抛原始堆栈。"""
        with self.mock_gateway({"error": "boom"}, status_code=503):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_summary()

        message = str(caught.exception)
        self.assertIn("503", message, f"异常信息未包含状态码：{message!r}")
        self.assertNotIn("Traceback", message)
        self.assertNotIn(TEST_API_KEY, message)

    def test_summary_non_json_body_raises_readable_error(self) -> None:
        """G2/5.2：坏 JSON 转可读异常，不让解析错误冒到 UI。"""
        with self.mock_gateway(status_code=200, text="<html>not json</html>"):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_summary()

        message = str(caught.exception)
        self.assertNotIn("Traceback", message)
        self.assertTrue(message.strip(), "异常信息为空")


# ---------------------------------------------------------------------------
# 逐条记录：结构、过滤与参数校验
# ---------------------------------------------------------------------------
class UsageRequestsTests(_MockGatewayCase):
    """``get_usage_requests`` 的结构契约与参数校验（规格 5.2）。"""

    def _rows_payload(self, **extra) -> dict:
        payload = {
            "period": "30d",
            "offset": 0,
            "total": 2,
            "rows": [
                {
                    "t": "2026-11-20T10:00:00Z",
                    "model": "deepseek-v4.1-flash",
                    "provider": "pdd",
                    "status": 200,
                    "in": 120,
                    "out": 60,
                    "cache_read": 40,
                    "cache_write": 5,
                    "cost": 0.01,
                    "ms": 850,
                    "session": "sess-abc",
                    "agent": TEST_CALLER_ID,
                    "ep": "/v1/chat/completions",
                    "rid": "req-1",
                },
                {"t": "2026-11-20T10:01:00Z", "in": 10, "out": 5, "status": 200},
            ],
        }
        payload.update(extra)
        return payload

    def test_requests_returns_documented_structure(self) -> None:
        """G2/5.2：返回 period/agent/limit/offset/total/count/records 固定结构。"""
        with self.mock_gateway(self._rows_payload()):
            result = self.provider.get_usage_requests(limit=20, offset=0)

        self.assertIsInstance(result, dict)
        missing = [key for key in USAGE_REQUESTS_KEYS if key not in result]
        self.assertEqual(missing, [], f"返回结构缺少字段：{missing}")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["total"], 2)
        self.assertIsInstance(result["records"], list)
        self.assertEqual(len(result["records"]), 2)
        for record in result["records"]:
            with self.subTest(record=record.get("time")):
                self.assertIsInstance(record, dict)
                absent = [field for field in RECORD_FIELDS if field not in record]
                self.assertEqual(absent, [], f"记录缺少字段：{absent}")

    def test_requests_normalizes_abbreviated_record_fields(self) -> None:
        """G2/5.2：网关缩写字段（t / in / out / ms / ep / rid）映射到可读字段名。"""
        with self.mock_gateway(self._rows_payload()):
            result = self.provider.get_usage_requests()

        first = result["records"][0]
        self.assertEqual(first["time"], "2026-11-20T10:00:00Z")
        self.assertEqual(first["model"], "deepseek-v4.1-flash")
        self.assertEqual(first["input"], 120)
        self.assertEqual(first["output"], 60)
        self.assertEqual(first["cache_read"], 40)
        self.assertEqual(first["status"], 200)
        self.assertEqual(first["duration_ms"], 850)
        self.assertEqual(first["session"], "sess-abc")
        self.assertEqual(first["endpoint"], "/v1/chat/completions")
        self.assertEqual(first["request_id"], "req-1")

    def test_requests_missing_record_fields_are_none(self) -> None:
        """G2/5.2：条目缺字段时为 ``None``，不编造数字。"""
        with self.mock_gateway({"rows": [{"t": "2026-11-20T10:00:00Z"}]}):
            result = self.provider.get_usage_requests()

        record = result["records"][0]
        for field in ("input", "output", "cache_read", "cache_write", "cost", "status"):
            with self.subTest(field=field):
                self.assertIsNone(record[field])

    def test_requests_defaults_to_caller_id_filter(self) -> None:
        """G2/5.2：默认只读本 Agent 的记录（不展示其他应用私有请求）。"""
        with self.mock_gateway(self._rows_payload()):
            result = self.provider.get_usage_requests()

        self.assertEqual(result["agent"], TEST_CALLER_ID)
        self.assertEqual(self.request_params().get("agent"), TEST_CALLER_ID)

    def test_requests_explicit_agent_filter_overrides_default(self) -> None:
        """G2/5.2：显式传入 agent 时按其过滤。"""
        with self.mock_gateway(self._rows_payload()):
            result = self.provider.get_usage_requests(agent=OTHER_CALLER_ID)

        self.assertEqual(result["agent"], OTHER_CALLER_ID)
        self.assertEqual(self.request_params().get("agent"), OTHER_CALLER_ID)

    def test_requests_passes_limit_and_offset(self) -> None:
        """G2/5.2：分页参数原样带到网关并回显。"""
        with self.mock_gateway(self._rows_payload(offset=10, total=50)):
            result = self.provider.get_usage_requests(limit=5, offset=10)

        params = self.request_params()
        self.assertEqual(params.get("limit"), "5")
        self.assertEqual(params.get("offset"), "10")
        self.assertEqual(result["limit"], 5)
        self.assertEqual(result["offset"], 10)
        self.assertEqual(result["total"], 50)

    def test_requests_invalid_limit_raises_readable_error(self) -> None:
        """G2/5.2：limit 非法（0 / 超上限 / 非整数 / 布尔）抛可读异常，不发请求。"""
        for bad in (0, -3, 100_000, "abc", None, True):
            with self.subTest(limit=bad):
                with self.assertRaises(self.provider.ProviderError) as caught:
                    self.provider.get_usage_requests(limit=bad)
                readable_message(self, str(caught.exception), param="limit")
        self.assertEqual(self.requests, [], "参数非法时仍发起了网关请求")

    def test_requests_invalid_offset_raises_readable_error(self) -> None:
        """G2/5.2：offset 非法（负数 / 非整数）抛可读异常，不发请求。"""
        for bad in (-1, -100, "abc", None, True):
            with self.subTest(offset=bad):
                with self.assertRaises(self.provider.ProviderError) as caught:
                    self.provider.get_usage_requests(offset=bad)
                readable_message(self, str(caught.exception), param="offset")
        self.assertEqual(self.requests, [], "参数非法时仍发起了网关请求")

    def test_requests_network_failure_raises_readable_error(self) -> None:
        """G2/5.2：网关不可达时抛可读异常，不抛原始网络栈。"""
        with self.assertRaises(self.provider.ProviderError) as caught:
            self.provider.get_usage_requests()

        self.assertIsInstance(caught.exception, self.provider.GatewayUnavailableError)
        message = str(caught.exception)
        self.assertNotIn("Traceback", message)
        self.assertNotIn(TEST_API_KEY, message)
        self.assertIn("127.0.0.1:1", message)

    def test_requests_http_error_status_raises_readable_error(self) -> None:
        """G2/5.2：非 200 转可读异常。"""
        with self.mock_gateway({"error": "boom"}, status_code=500):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_requests()

        self.assertIn("500", str(caught.exception))
        self.assertNotIn("Traceback", str(caught.exception))

    def test_requests_non_json_body_raises_readable_error(self) -> None:
        """G2/5.2：坏 JSON 转可读异常。"""
        with self.mock_gateway(status_code=200, text="not-json-at-all"):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_requests()

        self.assertNotIn("Traceback", str(caught.exception))

    def test_requests_non_object_payload_raises_readable_error(self) -> None:
        """G2/5.2：响应不是 JSON 对象时抛可读异常。"""
        with self.mock_gateway([{"t": "x"}]):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_requests()

        self.assertNotIn("Traceback", str(caught.exception))

    def test_requests_rows_not_list_raises_readable_error(self) -> None:
        """G2/5.2：``rows`` 不是数组时抛可读异常。"""
        with self.mock_gateway({"rows": "oops"}):
            with self.assertRaises(self.provider.ProviderError) as caught:
                self.provider.get_usage_requests()

        self.assertNotIn("Traceback", str(caught.exception))

    def test_requests_missing_rows_yields_empty_records(self) -> None:
        """G2/5.2：无记录时返回空列表，不抛异常。"""
        with self.mock_gateway({"total": 0}):
            result = self.provider.get_usage_requests()

        self.assertEqual(result["records"], [])
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["total"], 0)

    def test_requests_skips_non_object_rows(self) -> None:
        """G2/5.2：无法解读的条目被丢弃，其余记录照常返回。"""
        payload = {"rows": ["junk", 42, None, {"t": "2026-11-20T10:00:00Z", "in": 3}]}
        with self.mock_gateway(payload):
            result = self.provider.get_usage_requests()

        self.assertEqual(result["count"], 1)
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(result["records"][0]["input"], 3)


# ---------------------------------------------------------------------------
# /usage 命令层（同事并行实现，未合并前跳过）
# ---------------------------------------------------------------------------
class UsageCommandTests(_MockGatewayCase):
    """``/usage`` 命令的输出契约（规格 5.2 CLI 展示要求）。"""

    def setUp(self) -> None:
        super().setUp()
        self.commands = require_module(self, "cli.commands")

    def usage_output(self) -> str:
        """派发 ``/usage``；命令未合并且返回占位提示时跳过本用例。"""
        output = self.commands.dispatch_command("/usage")
        if is_placeholder(output):
            self.skipTest(
                "/usage 命令尚未合并（派发返回占位提示）；数据层契约已由本文件其余用例覆盖"
            )
        self.assertIsInstance(output, str)
        self.assertTrue(output.strip(), "/usage 输出为空")
        return output

    def summary_payload(
        self,
        *,
        calls: int = 12,
        input_tokens: int = 3400,
        output_tokens: int = 1200,
        cache_read: int = 800,
        cost: float | None = 0.42,
    ) -> dict:
        """构造一份「全网关数字 + 本 Agent 分项」的汇总响应。"""
        entry: dict = {
            "id": TEST_CALLER_ID,
            "calls": calls,
            "input": input_tokens,
            "output": output_tokens,
            "cache_read": cache_read,
        }
        if cost is not None:
            entry["cost"] = cost
        return {
            "period": "30d",
            "since": "2026-11-01T00:00:00Z",
            "calls": 9999,
            "agents": [{"id": OTHER_CALLER_ID, "calls": 9999}, entry],
        }

    def test_usage_command_shows_call_count_and_tokens(self) -> None:
        """G2/5.2：``/usage`` 输出含请求次数与输入/输出 token。"""
        with self.mock_gateway(self.summary_payload()):
            output = self.usage_output()

        numeric = digits_text(output)
        self.assertIn("12", numeric, f"输出未包含请求次数：{output!r}")
        self.assertIn("3400", numeric, f"输出未包含输入 token：{output!r}")
        self.assertIn("1200", numeric, f"输出未包含输出 token：{output!r}")
        self.assertIn("token", output.lower(), f"输出未标注 token 字段：{output!r}")

    def test_usage_command_omits_cost_when_field_missing(self) -> None:
        """G2/5.2：费用字段缺失时不显示成本，也不出现 None 字样。"""
        with self.mock_gateway(self.summary_payload(cost=None)):
            output = self.usage_output()

        lowered = output.lower()
        for marker in ("费用", "成本", "cost", "¥", "$"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, lowered, f"费用为 None 时仍显示成本：{output!r}")
        self.assertNotIn("none", lowered, f"输出出现 None 字样：{output!r}")
        self.assertNotIn("null", lowered, f"输出出现 null 字样：{output!r}")

    def test_usage_command_shows_cost_when_gateway_returns_it(self) -> None:
        """G2/5.2：网关返回费用字段时展示成本。"""
        with self.mock_gateway(self.summary_payload(cost=7.5)):
            output = self.usage_output()

        self.assertIn("7.5", output, f"网关给了费用字段但输出未展示成本：{output!r}")

    def test_usage_command_all_missing_fields_stay_readable(self) -> None:
        """G2/5.2：网关只给空分项时输出仍可读，不打印 None / nan。"""
        payload = {"period": "30d", "agents": [{"id": TEST_CALLER_ID}]}
        with self.mock_gateway(payload):
            output = self.usage_output()

        lowered = output.lower()
        for marker in ("none", "null", "nan", "traceback"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, lowered, f"输出含不可读占位：{output!r}")

    def test_usage_command_gateway_error_is_single_readable_line(self) -> None:
        """G2/5.2：网关不可达时单行可读提示，不含堆栈与 Key。"""
        output = self.usage_output()

        self.assertNotIn("Traceback", output, f"网关错误输出了堆栈：{output!r}")
        self.assertNotIn(TEST_API_KEY, output, "错误提示泄漏了完整 Key")
        self.assertIn("网关", output, f"提示应为可读中文：{output!r}")
        self.assertNotIn("\n", output.strip(), f"网关错误应为单行提示：{output!r}")

    def test_usage_command_does_not_exit_repl(self) -> None:
        """G2/5.2：``/usage`` 失败后 REPL 不退出，继续处理后续输入。"""
        cli_app = require_module(self, "cli.app")
        render = require_module(self, "cli.render")

        with patch.object(cli_app, "_is_configured", return_value=True), patch.object(
            cli_app, "_startup_notice", return_value=None
        ), patch.object(
            cli_app, "_pending_todo_count", return_value=0
        ), patch.object(
            render, "terminal_width", return_value=100
        ), patch(
            "builtins.input", side_effect=["/usage", "/todos", "/exit"]
        ) as fake_input:
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                exit_code = cli_app._run_repl(render.Style(enabled=False))

        output = buffer.getvalue()
        self.assertEqual(exit_code, 0, f"REPL 未正常退出：{output!r}")
        self.assertEqual(fake_input.call_count, 3, "/usage 之后 REPL 未继续读取输入")
        # 每条输入前都会打印一次 footer：3 次说明 /usage 的两侧循环都还活着。
        self.assertEqual(
            output.count("🤖"), 3, f"footer 次数不足，REPL 提前退出：{output!r}"
        )
        self.assertIn("待办", output, f"/usage 之后的下一条命令未执行：{output!r}")
        self.assertNotIn("Traceback", output)
        self.assertNotIn(TEST_API_KEY, output)

    def test_usage_command_reports_records_when_available(self) -> None:
        """G2/5.2：网关同时提供逐条记录时，汇总展示不受影响且无堆栈。"""
        rows_payload = {
            "period": "30d",
            "total": 1,
            "rows": [
                {
                    "t": "2026-11-20T10:00:00Z",
                    "model": "deepseek-v4.1-flash",
                    "status": 200,
                    "in": 120,
                    "out": 60,
                }
            ],
        }

        def handler(request):
            self.requests.append(request)
            if "requests" in request.url.path:
                return self.httpx.Response(200, json=rows_payload)
            return self.httpx.Response(200, json=self.summary_payload())

        real_client = self.httpx.Client

        def factory(*args, **kwargs):
            kwargs["transport"] = self.httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        with patch("httpx.Client", new=factory):
            output = self.usage_output()

        self.assertNotIn("Traceback", output, f"读取记录时出错：{output!r}")
        self.assertNotIn("none", output.lower(), f"输出含不可读占位：{output!r}")


class UsageHelpWordingTests(_MockGatewayCase):
    """``/help`` 文案不再保留 /usage 的占位说明（规格 4.2 / 5.2）。"""

    def setUp(self) -> None:
        super().setUp()
        self.commands = require_module(self, "cli.commands")

    def test_help_lists_usage_command(self) -> None:
        """4.2/5.2：``/help`` 必须列出 ``/usage``（不在时说明命令表分叉）。"""
        help_output = self.commands.dispatch_command("/help")

        self.assertIn("/usage", help_output, f"/help 未列出 /usage：{help_output!r}")
        self.assertNotIn("Traceback", help_output)

    def test_help_lists_usage_without_placeholder(self) -> None:
        """G2/4.2：命令落地后 /help 不再出现「接入后可用」类占位说明。"""
        help_output = self.commands.dispatch_command("/help")
        usage_probe = self.commands.dispatch_command("/usage")
        if is_placeholder(usage_probe):
            self.skipTest(
                "/usage 命令尚未合并，/help 仍保留占位说明（等待命令层合入后本用例生效）"
            )

        self.assertIn("/usage", help_output, f"/help 未列出 /usage：{help_output!r}")
        for marker in _PENDING_HELP_MARKERS:
            with self.subTest(marker=marker):
                self.assertNotIn(
                    marker,
                    help_output,
                    f"/help 仍含占位说明 {marker!r}：{help_output!r}",
                )
        self.assertNotIn("Traceback", help_output)


if __name__ == "__main__":
    unittest.main()
