"""I-C 联网工具验收：``web_search`` 与 ``fetch_url``。

依据 ``MASTER-PLAN-2026-12-01.md`` P0 #2/#3 与 ``tools/web_tools.py`` 的契约：
- 失败（无 Key、未知提供商、非 http(s) scheme、HTTP 错误、二进制内容）
  一律返回 ``{"ok": False, "data": {}, "message": <可读中文>}``，不抛栈；
- ``fetch_url`` 抽取标题与正文（去导航/脚本），超长内容截断并标注；
- 搜索结果归一化为 ``{title, url, snippet, published?}``，摘要里的高亮标签被剥离。

全程不访问真实网络：要么直接拒绝（无 Key / 非法 scheme），要么用
``httpx.MockTransport`` 拦截请求；连接失败用例指向 ``127.0.0.1:1``（立即拒绝）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


SEARCH_ENV_KEYS = (
    "SEARCH_PROVIDER",
    "SEARCH_API_KEY",
    "TAVILY_API_KEY",
    "BRAVE_API_KEY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)


class WebToolCase(unittest.TestCase):
    """公共装置：清空搜索配置，按需在用例内重建。"""

    def setUp(self) -> None:
        self.httpx = importlib.import_module("httpx")
        self.web = require_module(self, "tools.web_tools")

        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in SEARCH_ENV_KEYS:
            os.environ.pop(name, None)

        self.requests: list = []
        self.client_kwargs: list[dict] = []
        # 不访问真实 DNS：测试主机名固定映射到公网地址。
        resolver_patch = patch.object(
            self.web, "_resolve_host", new=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)

    HOST_IPS = {
        "example.com": "93.184.216.34",
        "public.test": "8.8.8.8",
        "cdn.test": "8.8.4.4",
        "loop.test": "8.8.8.8",
    }

    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        """测试 hosts：只允许显式映射的主机，禁止真实解析。"""
        try:
            return (self.HOST_IPS[host],)
        except KeyError:
            raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}") from None

    def start_counting_server(self) -> str:
        """启动只统计命中次数的本机服务器，返回其基地址。"""
        _CountingHandler.hits = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), _CountingHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address[:2]
        return f"http://{host}:{port}"

    def assert_tool_result(self, result: object, expected_ok: bool) -> dict:
        """校验工具统一返回结构，返回可继续断言的字典。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)  # 供静态检查收窄类型
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)
        json.dumps(result, ensure_ascii=False)
        return result

    def mock_client(self, response: object):
        """构造 ``patch("httpx.Client")``：真实 Client + MockTransport。"""
        requests = self.requests
        client_kwargs = self.client_kwargs
        real_client = self.httpx.Client
        prepared = response

        def handler(request):
            requests.append(request)
            if callable(prepared):
                return prepared(request)
            return prepared

        def factory(*args, **client_options):
            client_kwargs.append(dict(client_options))
            client_options["transport"] = self.httpx.MockTransport(handler)
            return real_client(*args, **client_options)

        return patch("httpx.Client", new=factory)


HTML_PAGE = """<!DOCTYPE html>
<html>
  <head><title>  示例标题 · 站点  </title></head>
  <body>
    <nav>导航链接</nav>
    <script>window.secret = "脚本内容";</script>
    <header>页头广告</header>
    <main>
      <h1>正文标题</h1>
      <p>第一段正文内容。</p>
      <p>第二段正文内容。</p>
    </main>
    <footer>页脚版权</footer>
  </body>
</html>
"""


class _CountingHandler(BaseHTTPRequestHandler):
    """第二台服务器：用于证明被拦截的目标从未被访问。"""

    protocol_version = "HTTP/1.1"
    hits = 0

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        type(self).hits += 1
        body = b"private-secret"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebSearchConfigTests(WebToolCase):
    def test_missing_api_key_is_readable(self) -> None:
        """P0 #2：未配置 Key 时返回可读提示，且不发请求。"""
        result = self.assert_tool_result(self.web.web_search({"query": "测试"}), False)

        self.assertIn("API Key", result["message"])
        self.assertIn("SEARCH_API_KEY", result["message"])
        self.assertEqual(self.requests, [], "未配置 Key 时仍发起了网络请求")

    def test_unknown_provider_is_readable(self) -> None:
        """P0 #2：未知提供商给出可读提示。"""
        with patch.dict(os.environ, {"SEARCH_PROVIDER": "serpapi", "SEARCH_API_KEY": "k"}):
            result = self.assert_tool_result(self.web.web_search({"query": "测试"}), False)

        self.assertIn("未知搜索提供商", result["message"])
        self.assertIn("tavily", result["message"])

    def test_invalid_query_and_time_range_are_readable(self) -> None:
        """P0 #2：参数非法时返回可读失败。"""
        with patch.dict(os.environ, {"SEARCH_API_KEY": "k"}):
            blank = self.assert_tool_result(self.web.web_search({"query": "  "}), False)
            bad_range = self.assert_tool_result(
                self.web.web_search({"query": "x", "time_range": "decade"}), False
            )
            wrong_type = self.assert_tool_result(
                self.web.web_search({"query": "x", "time_range": 7}), False
            )

        self.assertIn("query 必须是非空字符串", blank["message"])
        self.assertIn("time_range 取值不合法", bad_range["message"])
        self.assertIn("time_range 必须是字符串", wrong_type["message"])


class WebSearchResultTests(WebToolCase):
    def test_tavily_results_are_normalized(self) -> None:
        """P0 #2：Tavily 结果归一化，高亮标签剥离、摘要截断。"""
        payload = {
            "results": [
                {
                    "title": "<strong>要点</strong>标题",
                    "url": "https://example.com/a",
                    "content": "摘要  内容\n带空白",
                    "published_date": "2026-12-01",
                },
                {"title": "无链接条目", "content": "会被丢弃"},
            ]
        }
        response = self.httpx.Response(200, json=payload)

        with patch.dict(os.environ, {"SEARCH_API_KEY": "test-key"}), self.mock_client(
            response
        ):
            result = self.assert_tool_result(self.web.web_search({"query": "测试"}), True)

        self.assertEqual(result["data"]["provider"], "tavily")
        self.assertEqual(result["data"]["query"], "测试")
        self.assertEqual(len(result["data"]["results"]), 1, "缺少链接的条目应被丢弃")
        item = result["data"]["results"][0]
        self.assertEqual(item["title"], "要点 标题", "摘要里的高亮标签未被剥离")
        self.assertNotIn("<strong>", item["title"])
        self.assertEqual(item["url"], "https://example.com/a")
        self.assertEqual(item["snippet"], "摘要 内容 带空白")
        self.assertEqual(item["published"], "2026-12-01")
        self.assertIn("1 条结果", result["message"])
        # 请求本身带鉴权头与查询词，且没有打到真实网络。
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            self.requests[0].headers.get("authorization"), "Bearer test-key"
        )
        self.assertEqual(json.loads(self.requests[0].content.decode("utf-8"))["query"], "测试")

    def test_search_http_error_is_readable(self) -> None:
        """P0 #2：搜索接口非 200 时返回可读提示（含状态码）。"""
        with patch.dict(os.environ, {"SEARCH_API_KEY": "test-key"}), self.mock_client(
            self.httpx.Response(429, json={"error": "quota"})
        ):
            result = self.assert_tool_result(self.web.web_search({"query": "测试"}), False)

        self.assertIn("HTTP 429", result["message"])
        self.assertNotIn("Traceback", result["message"])


class FetchUrlRejectionTests(WebToolCase):
    def test_non_http_scheme_is_rejected(self) -> None:
        """P0 #3：file/javascript 等非 http(s) 协议直接拒绝，不发请求。"""
        for url in ("file:///etc/passwd", "file://C:/Windows/win.ini", "javascript:alert(1)"):
            with self.subTest(url=url):
                result = self.assert_tool_result(self.web.fetch_url({"url": url}), False)
                self.assertIn("仅支持 http/https", result["message"])
        self.assertEqual(self.requests, [], "非法 scheme 仍发起了网络请求")

    def test_missing_host_and_bad_params_are_readable(self) -> None:
        """P0 #3：缺主机名、空 URL、参数类型错误都返回可读失败。"""
        cases = [
            ({"url": "http://"}, "URL 缺少主机名"),
            ({"url": "   "}, "url 必须是非空字符串"),
            ({"url": "https://example.com", "max_chars": "100"}, "max_chars 必须是整数"),
            ({"url": "https://example.com", "max_chars": -1}, "max_chars 必须大于 0"),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                result = self.assert_tool_result(self.web.fetch_url(params), False)
                self.assertIn(expected, result["message"])

    def test_http_error_status_is_readable(self) -> None:
        """P0 #3：非 2xx 状态码转可读提示。"""
        with self.mock_client(self.httpx.Response(404, text="not found")):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "https://example.com/missing"}), False
            )

        self.assertIn("HTTP 404", result["message"])
        self.assertNotIn("Traceback", result["message"])

    def test_binary_content_is_rejected(self) -> None:
        """P0 #3：二进制内容（含 NUL 字节、未知类型）拒绝解析。"""
        response = self.httpx.Response(
            200,
            content=b"\x00\x01\x02binary",
            headers={"content-type": "application/octet-stream"},
        )
        with self.mock_client(response):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "https://example.com/blob"}), False
            )

        self.assertIn("不支持的内容类型", result["message"])

    def test_connection_failure_is_readable(self) -> None:
        """P0 #3：连接失败转可读提示，不抛栈。"""

        def handler(request):
            raise self.httpx.ConnectError("connection refused", request=request)

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "https://example.com/page"}), False
            )

        self.assertIn("抓取失败", result["message"])
        self.assertNotIn("Traceback", result["message"])


class FetchUrlSsrfTests(WebToolCase):
    """SSRF：fetch_url 与下载器共用同一套逐跳校验。"""

    def test_direct_loopback_is_blocked_before_request(self) -> None:
        base = self.start_counting_server()

        result = self.assert_tool_result(
            self.web.fetch_url({"url": f"{base}/secret"}), False
        )

        self.assertEqual(result["data"]["error_code"], "blocked_private_target")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertEqual(_CountingHandler.hits, 0)
        self.assertEqual(self.requests, [])

    def test_private_link_local_and_ipv6_targets_are_rejected(self) -> None:
        targets = (
            "http://10.0.0.5/x",
            "http://172.16.3.4/x",
            "http://192.168.0.9/x",
            "http://169.254.169.254/latest/meta-data",
            "http://100.64.0.1/x",
            "http://198.18.0.1/x",
            "http://0.0.0.0/x",
            "http://224.0.0.1/x",
            "http://240.0.0.1/x",
            "http://[::1]/x",
            "http://[fe80::1]/x",
            "http://[fc00::1]/x",
            "http://[::]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://localhost/x",
            "http://metadata.localhost/x",
            "http://LOCALHOST./x",
        )
        for target in targets:
            with self.subTest(target=target):
                result = self.assert_tool_result(
                    self.web.fetch_url({"url": target}), False
                )
                self.assertEqual(
                    result["data"]["error_code"], "blocked_private_target"
                )
                self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertEqual(self.requests, [], "被拒绝的目标仍发起了网络请求")

    def test_public_source_redirect_to_loopback_never_hits_target(self) -> None:
        target_base = self.start_counting_server()

        def handler(request):
            return self.httpx.Response(
                302, headers={"Location": f"{target_base}/secret"}
            )

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "http://public.test/start"}), False
            )

        self.assertEqual(result["data"]["error_code"], "blocked_private_target")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertTrue(result["data"]["final_url"].startswith(target_base))
        self.assertEqual(_CountingHandler.hits, 0)
        self.assertEqual(len(self.requests), 1, "只应请求公网源站一次")

    def test_safe_redirect_is_followed_with_pinned_ips(self) -> None:
        def handler(request):
            if request.url.path == "/start":
                return self.httpx.Response(
                    302, headers={"Location": "http://cdn.test/final"}
                )
            return self.httpx.Response(
                200,
                content=b"<html><head><title>OK</title></head><body><p>safe</p></body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "http://public.test/start"}), True
            )

        self.assertEqual(result["data"]["final_url"], "http://cdn.test/final")
        self.assertEqual(
            [request.url.host for request in self.requests],
            ["8.8.8.8", "8.8.4.4"],
            "每一跳都必须连接已校验并固定的 IP",
        )
        self.assertEqual(
            [request.headers["host"] for request in self.requests],
            ["public.test", "cdn.test"],
            "固定 IP 后必须保留原始 Host",
        )

    def test_https_to_http_redirect_is_blocked(self) -> None:
        def handler(request):
            return self.httpx.Response(
                302, headers={"Location": "http://public.test/next"}
            )

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "https://public.test/start"}), False
            )

        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "https_downgrade")
        self.assertEqual(len(self.requests), 1)

    def test_redirect_with_credentials_is_blocked(self) -> None:
        def handler(request):
            return self.httpx.Response(
                302, headers={"Location": "http://user@public.test/next"}
            )

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "http://public.test/start"}), False
            )

        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "embedded_credentials")

    def test_embedded_credentials_are_rejected(self) -> None:
        result = self.assert_tool_result(
            self.web.fetch_url({"url": "https://user:hunter2@example.com/page"}), False
        )

        self.assertEqual(result["data"]["error_code"], "invalid_url")
        self.assertEqual(self.requests, [])

    def test_redirect_chain_is_bounded(self) -> None:
        def handler(request):
            return self.httpx.Response(
                302, headers={"Location": "http://loop.test/again"}
            )

        with self.mock_client(handler):
            result = self.assert_tool_result(
                self.web.fetch_url({"url": "http://loop.test/start"}), False
            )

        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "too_many_redirects")
        self.assertEqual(len(self.requests), self.web.MAX_REDIRECTS + 1)


class FetchUrlContentTests(WebToolCase):
    def fetch(self, url: str = "https://example.com/article", **params) -> dict:
        return self.web.fetch_url({"url": url, **params})

    def test_html_title_and_body_are_extracted(self) -> None:
        """P0 #3：抽取标题与正文，跳过 nav/script/footer。"""
        response = self.httpx.Response(
            200,
            content=HTML_PAGE.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
        )
        with self.mock_client(response):
            result = self.assert_tool_result(self.fetch(), True)

        data = result["data"]
        self.assertEqual(data["title"], "示例标题 · 站点")
        self.assertIn("第一段正文内容。", data["content"])
        self.assertIn("第二段正文内容。", data["content"])
        for noise in ("导航链接", "脚本内容", "页脚版权"):
            with self.subTest(noise=noise):
                self.assertNotIn(noise, data["content"], f"正文残留了 {noise}")
        self.assertIs(data["truncated"], False)
        self.assertEqual(data["chars"], len(data["content"]))
        self.assertEqual(data["content_type"], "text/html")
        self.assertIn("正文", result["message"])

    def test_long_body_is_truncated_with_marker(self) -> None:
        """P0 #3：正文超过 max_chars 时截断并追加标注。"""
        body = "很长的一段正文。" * 200
        page = f"<html><head><title>长文</title></head><body><p>{body}</p></body></html>"
        response = self.httpx.Response(
            200,
            content=page.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
        )

        with self.mock_client(response):
            result = self.assert_tool_result(self.fetch(max_chars=200), True)

        data = result["data"]
        self.assertEqual(data["max_chars"], 200)
        self.assertIs(data["truncated"], True, "超长正文未标记 truncated")
        self.assertIn("[内容已截断", data["content"])
        self.assertGreater(data["chars"], data["max_chars"])
        self.assertIn("已截断", result["message"])

    def test_plain_text_is_returned_verbatim(self) -> None:
        """P0 #3：text/plain 直接作为正文返回（空白折叠成单空格）。"""
        response = self.httpx.Response(
            200,
            content="纯文本  第一行\n第二行".encode("utf-8"),
            headers={"content-type": "text/plain; charset=utf-8"},
        )
        with self.mock_client(response):
            result = self.assert_tool_result(self.fetch(), True)

        self.assertEqual(result["data"]["content"], "纯文本 第一行 第二行")
        self.assertEqual(result["data"]["title"], "")

    def test_fetch_disables_auto_redirect_and_env_proxy(self) -> None:
        """P0 #3：抓取由工具逐跳校验，禁用自动重定向与环境代理。"""
        response = self.httpx.Response(
            200,
            content=b"<title>ok</title><p>ok</p>",
            headers={"content-type": "text/html"},
        )
        with self.mock_client(response):
            self.assert_tool_result(self.fetch("https://example.com/page"), True)

        self.assertTrue(self.client_kwargs, "未观察到 httpx.Client 构造参数")
        options = self.client_kwargs[0]
        self.assertIs(options.get("follow_redirects"), False)
        self.assertIs(options.get("trust_env"), False)


if __name__ == "__main__":
    unittest.main()
