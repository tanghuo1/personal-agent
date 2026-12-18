"""B10 验收：安全下载工具 ``download_url``。

覆盖（全部通过本机 ``http.server``，不访问真实网络）：

- 成功下载：文件名从最终 URL 推导、写入临时工作区的 ``artifacts/``、
  返回 bytes/sha256/content_type/final_url，且没有 ``.part`` 残留；
- 大小上限：Content-Length 预检与无长度流式下载两条路径都失败，且不留半截文件；
- HTML 错误页：按 Content-Type 与正文嗅探两条路径都拒绝，且不覆盖已有文件；
- 路径穿越：``../``、``..\\``、子目录文件名全部拒绝；
- 超时：删除临时文件，返回 error_code="timeout"，不留产物；
- 权限：ask 模式未审批（含模型自带 confirm）拒绝，B01 审批作用域放行；
  readonly 拒绝；
- SSRF：直连回环/私网/链路本地/组播/保留/IPv6 回环均拒绝；公网 mock
  主机跳到回环地址时在第二台服务器收到请求前即拦截；连接固定到已校验 IP；
  HTTPS→HTTP 降级、内嵌凭据与超长重定向链拒绝；同源安全跳转正常放行；
- 注册表：mutating/confirm_required 标注与 schema 正确。

网络隔离：测试通过替换 ``_resolve_host`` / ``_make_transport`` 把“公网”
主机映射到本机 ``http.server``，不访问真实网络；生产默认策略保持严格。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, quote

import httpx

# 先按生产入口顺序初始化 graph：tools.registry 的 skill_tool 在导入期会反向
# 导入 agent.skills → agent.graph；若 registry 先于 graph 加载，graph 会把
# “注册表不可用”缓存下来，污染同进程的后续测试（既有初始化顺序约束）。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from tools import download_tool, registry  # noqa: E402

SAMPLE = b"artifact-payload\n" * 400
UNBOUNDED_TOTAL = 4096
DOWNLOAD_TIMEOUT = 0.3


class _ArtifactHandler(BaseHTTPRequestHandler):
    """最小下载服务器：若干固定端点，全部返回本机内存数据。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args  # 静默测试输出

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        path, _, query = self.path.partition("?")
        if path == "/files/sample.bin":
            self._send(200, SAMPLE, "application/octet-stream")
        elif path == "/large":
            self._send(200, b"x" * (UNBOUNDED_TOTAL * 8), "application/octet-stream")
        elif path == "/unbounded":
            # 故意不发送 Content-Length：模拟边下边超限的流式响应。
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for _ in range(UNBOUNDED_TOTAL // 256):
                    self.wfile.write(b"y" * 256)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif path == "/html":
            self._send(200, b"<!doctype html><title>error</title>", "text/html; charset=utf-8")
        elif path == "/html-sniff":
            self._send(
                200,
                b"<HTML><body>login required</body></HTML>",
                "application/octet-stream",
            )
        elif path == "/error":
            self._send(500, b"boom", "text/plain")
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/files/sample.bin")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/redirect-absolute":
            target = parse_qs(query).get("to", [""])[0]
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/slow":
            time.sleep(1.2)
            self._send(200, b"late", "application/octet-stream")
        else:
            self._send(404, b"not found", "text/plain")


class _QuietServer(ThreadingHTTPServer):
    """客户端超时/主动断开是预期行为，不让服务器把断连噪声打到测试输出。"""

    def handle_error(self, request, client_address) -> None:
        del request, client_address


class _LoopbackTransport(httpx.BaseTransport):
    """测试传输：把已固定的“公网”地址改写到本机测试服务器。

    生产传输是 ``httpx.HTTPTransport(trust_env=False)``，会真正连接已校验
    IP；这里只替换连接目标，不改变下载器的校验/固定逻辑。
    """

    def __init__(
        self, destination: tuple[str, int], log: list[httpx.Request]
    ) -> None:
        self._destination = destination
        self._log = log
        self._inner = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._log.append(request)
        host, port = self._destination
        headers = request.headers.copy()
        headers["Host"] = f"{host}:{port}"
        rewritten = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=host, port=port),
            headers=headers,
            content=request.read(),
            extensions=request.extensions,
        )
        return self._inner.handle_request(rewritten)

    def close(self) -> None:
        self._inner.close()


class _CountingHandler(BaseHTTPRequestHandler):
    """第二台服务器：用于证明被拦截的重定向目标从未被访问。"""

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


class DownloadToolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _QuietServer(("127.0.0.1", 0), _ArtifactHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        _, port = cls.server.server_address[:2]
        # 使用不可真实解析的“公网”主机名：由 setUp 注入 hosts 映射与传输层。
        cls.base = f"http://download.test:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        self.workspace = Path(tempfile.mkdtemp(prefix="b10-download-"))
        self.addCleanup(shutil.rmtree, str(self.workspace), True)
        # A4：download_url 会登记外部来源文件，DATA_DIR 必须隔离到临时目录。
        self.data_dir = Path(tempfile.mkdtemp(prefix="b10-data-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)
        data_env = patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False)
        data_env.start()
        self.addCleanup(data_env.stop)
        workspace_patch = patch.object(config, "workspace_root", return_value=self.workspace)
        workspace_patch.start()
        self.addCleanup(workspace_patch.stop)
        token = config.set_permission_override(config.PERMISSION_MODE_AUTO)
        self.addCleanup(config.reset_permission_override, token)
        self._requests: list[httpx.Request] = []
        resolver_patch = patch.object(
            download_tool, "_resolve_host", side_effect=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)
        transport_patch = patch.object(
            download_tool, "_make_transport", side_effect=self._make_transport
        )
        transport_patch.start()
        self.addCleanup(transport_patch.stop)

    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        """测试 hosts：``*.test`` 一律视为公网地址，其它主机禁止真实解析。"""
        if host == "download.test" or host.endswith(".test"):
            return ("8.8.8.8",)
        raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}")

    def _make_transport(self) -> httpx.BaseTransport:
        return _LoopbackTransport(self.server.server_address[:2], self._requests)

    def _download(self, params: dict) -> dict:
        return download_tool.download_url(params)

    def _artifacts(self) -> Path:
        return self.workspace / "artifacts"

    def _assert_no_partial(self) -> None:
        artifacts = self._artifacts()
        if artifacts.exists():
            leftovers = list(artifacts.glob(".download-*.part"))
            self.assertEqual(leftovers, [], f"留下临时文件：{leftovers}")

    def _start_counting_server(self) -> str:
        """启动一台只统计命中次数的本机服务器，返回其基地址。"""
        _CountingHandler.hits = 0
        server = _QuietServer(("127.0.0.1", 0), _CountingHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address[:2]
        return f"http://{host}:{port}"

    def test_success_writes_artifact_with_metadata(self) -> None:
        result = self._download({"url": f"{self.base}/files/sample.bin"})

        self.assertIs(result["ok"], True, result["message"])
        data = result["data"]
        self.assertEqual(data["path"], "artifacts/sample.bin")
        self.assertEqual(data["filename"], "sample.bin")
        self.assertEqual(data["url"], f"{self.base}/files/sample.bin")
        self.assertEqual(data["final_url"], f"{self.base}/files/sample.bin")
        self.assertEqual(data["bytes"], len(SAMPLE))
        self.assertEqual(data["sha256"], hashlib.sha256(SAMPLE).hexdigest())
        self.assertEqual(data["content_type"], "application/octet-stream")
        self.assertIs(data["truncated"], False)
        self.assertEqual(data["error_code"], "")
        self.assertEqual(data["side_effect_state"], "created")

        saved = self._artifacts() / "sample.bin"
        self.assertEqual(saved.read_bytes(), SAMPLE)
        self._assert_no_partial()
        json.dumps(result, ensure_ascii=False)

    def test_redirect_uses_final_url_for_filename(self) -> None:
        result = self._download({"url": f"{self.base}/redirect"})

        self.assertIs(result["ok"], True, result["message"])
        data = result["data"]
        self.assertTrue(data["final_url"].endswith("/files/sample.bin"))
        self.assertEqual(data["filename"], "sample.bin")
        self.assertEqual(data["path"], "artifacts/sample.bin")
        # 同源安全跳转被允许：两跳都先校验并固定到 8.8.8.8。
        self.assertEqual(len(self._requests), 2)
        self.assertEqual([req.url.host for req in self._requests], ["8.8.8.8", "8.8.8.8"])

    def test_direct_loopback_target_is_rejected(self) -> None:
        port = self.server.server_address[1]
        result = self._download({"url": f"http://127.0.0.1:{port}/files/sample.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "blocked_private_target")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse(self._artifacts().exists())
        self.assertEqual(self._requests, [])

    def test_private_link_local_and_ipv6_loopback_targets_are_rejected(self) -> None:
        targets = (
            "http://10.0.0.5/x.bin",
            "http://172.16.3.4/x.bin",
            "http://192.168.0.9/x.bin",
            "http://169.254.169.254/latest/meta-data",
            "http://100.64.0.1/x.bin",
            "http://0.0.0.0/x.bin",
            "http://224.0.0.1/x.bin",
            "http://240.0.0.1/x.bin",
            "http://[::1]/x.bin",
            "http://[fe80::1]/x.bin",
            "http://[fc00::1]/x.bin",
            "http://[::ffff:127.0.0.1]/x.bin",
            "http://localhost/x.bin",
            "http://metadata.localhost/x.bin",
            "http://LOCALHOST./x.bin",
        )
        for target in targets:
            with self.subTest(target=target):
                result = self._download({"url": target})
                self.assertIs(result["ok"], False)
                self.assertEqual(result["data"]["error_code"], "blocked_private_target")
                self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse(self._artifacts().exists())
        self.assertEqual(self._requests, [])

    def test_redirect_to_loopback_is_blocked_before_target_is_contacted(self) -> None:
        target_base = self._start_counting_server()
        target_url = f"{target_base}/secret.bin"
        source = f"{self.base}/redirect-absolute?to={quote(target_url, safe='')}"

        result = self._download({"url": source})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "blocked_private_target")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertTrue(result["data"]["final_url"].startswith(target_base))
        # 第二台服务器一次都没有被访问，第一台只收到一次源请求。
        self.assertEqual(_CountingHandler.hits, 0)
        self.assertEqual(len(self._requests), 1)
        self._assert_no_partial()

    def test_connection_is_pinned_to_validated_ip(self) -> None:
        lookups: list[tuple[str, int]] = []

        def resolver(host: str, port: int) -> tuple[str, ...]:
            lookups.append((host, port))
            # 第二次解析若被调用会返回回环地址；实现必须固定首次校验结果。
            return ("8.8.8.8",) if len(lookups) == 1 else ("127.0.0.1",)

        with patch.object(download_tool, "_resolve_host", side_effect=resolver):
            result = self._download({"url": "http://rebind.test/files/sample.bin"})

        self.assertIs(result["ok"], True, result["message"])
        self.assertEqual(len(lookups), 1)
        self.assertEqual([req.url.host for req in self._requests], ["8.8.8.8"])
        self.assertEqual(self._requests[0].headers["host"], "rebind.test")

    def test_redirect_https_downgrade_is_blocked(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                302, headers={"Location": "http://public.test/next.bin"}
            )

        with patch.object(
            download_tool, "_make_transport", return_value=httpx.MockTransport(handler)
        ):
            result = self._download({"url": "https://public.test/start.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "https_downgrade")
        self.assertEqual(len(calls), 1)

    def test_redirect_with_credentials_is_blocked(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302,
                headers={
                    "Location": "http://user@public.test/next.bin"
                },
            )

        with patch.object(
            download_tool, "_make_transport", return_value=httpx.MockTransport(handler)
        ):
            result = self._download({"url": "http://public.test/start.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "embedded_credentials")

    def test_redirect_chain_is_bounded(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                302, headers={"Location": "http://loop.test/again.bin"}
            )

        with patch.object(
            download_tool, "_make_transport", return_value=httpx.MockTransport(handler)
        ):
            result = self._download({"url": "http://loop.test/start.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "redirect_blocked")
        self.assertEqual(result["data"]["reason"], "too_many_redirects")
        self.assertEqual(len(calls), download_tool.MAX_REDIRECTS + 1)

    def test_content_length_over_limit_leaves_no_artifact(self) -> None:
        result = self._download(
            {"url": f"{self.base}/large", "filename": "big.bin", "max_bytes": 1024}
        )

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "too_large")
        self.assertIs(result["data"]["truncated"], True)
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse((self._artifacts() / "big.bin").exists())
        self._assert_no_partial()

    def test_streaming_over_limit_aborts_and_cleans_temp(self) -> None:
        result = self._download(
            {"url": f"{self.base}/unbounded", "filename": "stream.bin", "max_bytes": 1024}
        )

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "too_large")
        self.assertGreater(result["data"]["bytes_downloaded"], 1024)
        self.assertFalse((self._artifacts() / "stream.bin").exists())
        self._assert_no_partial()

    def test_html_content_type_is_rejected(self) -> None:
        result = self._download({"url": f"{self.base}/html", "filename": "page.html"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "html_error")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse((self._artifacts() / "page.html").exists())
        self._assert_no_partial()

    def test_html_body_with_binary_content_type_is_rejected(self) -> None:
        result = self._download({"url": f"{self.base}/html-sniff", "filename": "sneaky.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "html_error")
        self.assertFalse((self._artifacts() / "sneaky.bin").exists())
        self._assert_no_partial()

    def test_html_failure_preserves_existing_artifact(self) -> None:
        artifacts = self._artifacts()
        artifacts.mkdir(parents=True, exist_ok=True)
        existing = artifacts / "keep.bin"
        existing.write_bytes(b"old")

        result = self._download(
            {"url": f"{self.base}/html", "filename": "keep.bin", "overwrite": True}
        )

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "html_error")
        self.assertEqual(existing.read_bytes(), b"old")
        self._assert_no_partial()

    def test_http_error_is_rejected(self) -> None:
        result = self._download({"url": f"{self.base}/error", "filename": "err.txt"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "http_error")
        self.assertEqual(result["data"]["status_code"], 500)
        self.assertFalse((self._artifacts() / "err.txt").exists())
        self._assert_no_partial()

    def test_traversal_filenames_are_rejected(self) -> None:
        for name in ("../evil.txt", "..\\evil.txt", "sub/evil.txt", "..", "."):
            with self.subTest(filename=name):
                result = self._download(
                    {"url": f"{self.base}/files/sample.bin", "filename": name}
                )
                self.assertIs(result["ok"], False)
                self.assertIn(result["data"]["error_code"], {"invalid_path", "invalid_filename"})
                self.assertEqual(result["data"]["side_effect_state"], "none")
                self.assertFalse((self.workspace / "evil.txt").exists())

    def test_non_http_scheme_is_rejected(self) -> None:
        result = self._download({"url": "ftp://example.com/file.bin"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "invalid_scheme")

    def test_invalid_limits_are_rejected_before_network(self) -> None:
        url = f"{self.base}/files/sample.bin"
        cases = (
            ({"url": url, "max_bytes": 0}, "invalid_max_bytes"),
            ({"url": url, "max_bytes": download_tool.MAX_DOWNLOAD_BYTES + 1}, "invalid_max_bytes"),
            ({"url": url, "overwrite": "yes"}, "invalid_overwrite"),
            ({"url": url, "filename": 5}, "invalid_filename"),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                result = self._download(params)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["data"]["error_code"], expected)
                self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse(self._artifacts().exists())

    def test_existing_file_requires_overwrite(self) -> None:
        artifacts = self._artifacts()
        artifacts.mkdir(parents=True, exist_ok=True)
        existing = artifacts / "sample.bin"
        existing.write_bytes(b"old")

        blocked = self._download({"url": f"{self.base}/files/sample.bin"})
        self.assertIs(blocked["ok"], False)
        self.assertEqual(blocked["data"]["error_code"], "exists")
        self.assertEqual(existing.read_bytes(), b"old")

        replaced = self._download(
            {"url": f"{self.base}/files/sample.bin", "overwrite": True}
        )
        self.assertIs(replaced["ok"], True, replaced["message"])
        self.assertEqual(replaced["data"]["side_effect_state"], "overwritten")
        self.assertEqual(existing.read_bytes(), SAMPLE)
        self._assert_no_partial()

    def test_timeout_cleans_temp(self) -> None:
        with patch.object(download_tool, "DOWNLOAD_TIMEOUT", DOWNLOAD_TIMEOUT):
            result = self._download(
                {"url": f"{self.base}/slow", "filename": "slow.bin"}
            )

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "timeout")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertFalse((self._artifacts() / "slow.bin").exists())
        self._assert_no_partial()

    def test_ask_mode_requires_real_approval(self) -> None:
        token = config.set_permission_override(config.PERMISSION_MODE_ASK)
        try:
            denied = self._download(
                {
                    "url": f"{self.base}/files/sample.bin",
                    "filename": "ask.bin",
                    "confirm": True,
                }
            )
            self.assertIs(denied["ok"], False)
            self.assertIs(denied["data"]["needs_confirmation"], True)
            self.assertEqual(denied["data"]["side_effect_state"], "none")
            self.assertFalse((self._artifacts() / "ask.bin").exists())

            with registry.approved_tool_call("download_url"):
                allowed = self._download(
                    {"url": f"{self.base}/files/sample.bin", "filename": "ask.bin"}
                )
            self.assertIs(allowed["ok"], True, allowed["message"])
            self.assertTrue((self._artifacts() / "ask.bin").exists())
        finally:
            config.reset_permission_override(token)

    def test_readonly_mode_rejects_before_network(self) -> None:
        token = config.set_permission_override(config.PERMISSION_MODE_READONLY)
        try:
            result = self._download({"url": f"{self.base}/files/sample.bin"})
        finally:
            config.reset_permission_override(token)

        self.assertIs(result["ok"], False)
        self.assertIn("只读", result["message"])
        self.assertFalse(self._artifacts().exists())

    def test_registry_contract(self) -> None:
        spec = registry.TOOL_REGISTRY["download_url"]
        self.assertIs(spec.mutating, True)
        self.assertIs(spec.confirm_required, True)
        self.assertIs(spec.handler, download_tool.download_url)

        names = {item["function"]["name"] for item in registry.get_tool_schemas()}
        self.assertIn("download_url", names)
        schema = spec.parameters
        self.assertEqual(schema["required"], ["url"])
        self.assertEqual(schema["properties"]["max_bytes"]["maximum"], download_tool.MAX_DOWNLOAD_BYTES)

        ask = registry.check_tool_permission(
            "download_url", {"url": "https://example.com/x"}, permission_mode="ask"
        )
        self.assertIsNotNone(ask)
        assert ask is not None
        self.assertIs(ask["data"]["needs_confirmation"], True)

        readonly = registry.check_tool_permission(
            "download_url", {"url": "https://example.com/x"}, permission_mode="readonly"
        )
        self.assertIsNotNone(readonly)
        assert readonly is not None
        self.assertEqual(readonly["data"]["permission_blocked"], "readonly")


if __name__ == "__main__":
    unittest.main(verbosity=2)
