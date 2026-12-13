"""B09 验收：最小「研究 → 抓取 → 报告 → 验证」流程。

全部离线：真实 LangGraph 内核 + 固定顺序的假模型；``web_search`` 用注册表内
替换的固定结果，``fetch_url`` 抓取本机 ``http.server`` 提供的两篇 HTML；
临时 ``DATA_DIR`` / 工作区，默认工具预算 12，不访问真实网络、不需要任何 Key。

覆盖：
- 一轮内完成 5 次工具调用（搜索、抓取 2 篇、写 Markdown、读回），预算未耗尽；
- 报告同时给出实际抓取到的来源 URL，并把「已验证事实」与「推断」分开；
- 搜索命中但未抓取的 URL 不出现在报告里；
- daemon 回合以 ``done`` 落库，不是 ``paused_budget``。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import ExitStack
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

# 先按生产入口顺序初始化 graph：tools.registry 的 skill_tool 在导入期会反向
# 导入 agent.skills → agent.graph；若 registry 先于 graph 加载，graph 会把
# “注册表不可用”缓存下来，污染同进程的后续测试（既有初始化顺序约束）。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from agent.graph import run_agent  # noqa: E402
from daemon import protocol  # noqa: E402
from daemon.server import create_app  # noqa: E402
from daemon.store import STATUS_PAUSED_BUDGET  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from tools import registry, web_tools  # noqa: E402

ALPHA_FACT = "示例流程包含三步"
BETA_FACT = "复核确认三步流程可在单轮内完成"
UNFETCHED_URL = "https://example.invalid/unfetched"
REPORT_PATH = "research/report.md"
DEFAULT_BUDGET = 12

ALPHA_PAGE = f"""<!DOCTYPE html>
<html>
  <head><title>Alpha 来源</title></head>
  <body>
    <nav>导航噪声</nav>
    <main>
      <h1>Alpha 研究记录</h1>
      <p>{ALPHA_FACT}；记录日期为 2026-01-10。</p>
    </main>
    <footer>页脚噪声</footer>
  </body>
</html>
"""

BETA_PAGE = f"""<!DOCTYPE html>
<html>
  <head><title>Beta 来源</title></head>
  <body>
    <main>
      <h1>Beta 独立复核</h1>
      <p>{BETA_FACT}，复核日期为 2026-02-02。</p>
    </main>
  </body>
</html>
"""


class _ResearchHandler(BaseHTTPRequestHandler):
    """两篇固定 HTML 页面；记录命中路径，证明 fetch_url 真的走了本机服务。"""

    protocol_version = "HTTP/1.1"
    hits: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args  # 静默测试输出

    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        self.hits.append(self.path)
        pages = {
            "/sources/alpha.html": ALPHA_PAGE,
            "/sources/beta.html": BETA_PAGE,
        }
        page = pages.get(self.path)
        if page is None:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _QuietServer(ThreadingHTTPServer):
    """客户端断开是预期行为，不让服务器把噪声打到测试输出。"""

    def handle_error(self, request, client_address) -> None:
        del request, client_address


class _LoopbackTransport(httpx.BaseTransport):
    """把已固定的“公网”地址改写到本机测试服务器。

    生产传输直连已校验 IP；测试只替换连接目标，不改变 fetch_url 的
    校验、固定 IP、Host/SNI 逻辑。
    """

    def __init__(self, destination: tuple[str, int]) -> None:
        self._destination = destination
        self._inner = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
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


def make_tool_call(name: str, arguments: dict, call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }


class ResearchFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = _QuietServer(("127.0.0.1", 0), _ResearchHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        _, port = cls.server.server_address[:2]
        # 使用不可真实解析的“公网”主机名：setUp 注入 hosts 映射与传输层。
        cls.base = f"http://research.test:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="b09-research-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.data_dir = self.root / "data"
        self.workspace = self.root / "workspace"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspace.mkdir(parents=True, exist_ok=True)
        _ResearchHandler.hits.clear()
        self.search_queries: list[str] = []
        self.query = "本地检索流程"
        self.alpha_url = f"{self.base}/sources/alpha.html"
        self.beta_url = f"{self.base}/sources/beta.html"
        self.report = self._build_report()
        resolver_patch = mock.patch.object(
            web_tools, "_resolve_host", side_effect=self._resolve_host
        )
        resolver_patch.start()
        self.addCleanup(resolver_patch.stop)
        transport_patch = mock.patch.object(
            web_tools, "_make_transport", side_effect=self._make_transport
        )
        transport_patch.start()
        self.addCleanup(transport_patch.stop)

    # -- 夹具 ---------------------------------------------------------------
    def _resolve_host(self, host: str, port: int) -> tuple[str, ...]:
        """测试 hosts：``*.test`` 一律视为公网地址，禁止真实解析。"""
        if host == "research.test" or host.endswith(".test"):
            return ("8.8.8.8",)
        raise AssertionError(f"测试不允许真实 DNS 解析：{host}:{port}")

    def _make_transport(self) -> httpx.BaseTransport:
        return _LoopbackTransport(self.server.server_address[:2])

    def _build_report(self) -> str:
        return (
            "# 本地检索流程研究报告\n\n"
            "## 已验证事实\n"
            f"- Alpha 来源（{self.alpha_url}）记录：{ALPHA_FACT}。\n"
            f"- Beta 来源（{self.beta_url}）记录：{BETA_FACT}。\n\n"
            "## 推断\n"
            "- 两份来源结论一致，说明该流程可在单轮工具预算内完成"
            "（推断，未覆盖更多样本）。\n\n"
            "## 来源\n"
            f"- {self.alpha_url}\n"
            f"- {self.beta_url}\n"
        )

    def _fake_search(self, params: dict) -> dict:
        query = params.get("query")
        self.search_queries.append(query)
        return {
            "ok": True,
            "data": {
                "provider": "fixture",
                "query": query,
                "results": [
                    {
                        "title": "Alpha 来源",
                        "url": self.alpha_url,
                        "snippet": ALPHA_FACT,
                    },
                    {
                        "title": "Beta 来源",
                        "url": self.beta_url,
                        "snippet": BETA_FACT,
                    },
                    {
                        "title": "未抓取的搜索命中",
                        "url": UNFETCHED_URL,
                        "snippet": "只命中搜索结果，没有抓取正文。",
                    },
                ],
            },
            "message": "固定搜索结果：3 条",
        }

    def _responses(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    make_tool_call("web_search", {"query": self.query}, "call-search")
                ],
            ),
            SimpleNamespace(
                content=None,
                tool_calls=[
                    make_tool_call("fetch_url", {"url": self.alpha_url}, "call-alpha")
                ],
            ),
            SimpleNamespace(
                content=None,
                tool_calls=[
                    make_tool_call("fetch_url", {"url": self.beta_url}, "call-beta")
                ],
            ),
            SimpleNamespace(
                content=None,
                tool_calls=[
                    make_tool_call(
                        "write_file",
                        {"path": REPORT_PATH, "content": self.report},
                        "call-write",
                    )
                ],
            ),
            SimpleNamespace(
                content=None,
                tool_calls=[
                    make_tool_call(
                        "read_text_file", {"path": REPORT_PATH}, "call-read"
                    )
                ],
            ),
            SimpleNamespace(
                content="报告已写入并读回核对；两份来源都实际抓取过，推断已单独标注。",
                tool_calls=None,
            ),
        ]

    def _patched(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "DATA_DIR": str(self.data_dir),
                    "TOOL_CALL_LIMIT": "",
                    "PERMISSION_MODE": "auto",
                    "HISTORY_FILE": "",
                    # 本文件断言上游调用次数；关闭每轮后的事实自动提炼。
                    "MEMORY_AUTOEXTRACT_ENABLED": "0",
                },
                clear=False,
            )
        )
        stack.enter_context(
            mock.patch.object(config, "workspace_root", return_value=self.workspace)
        )
        search_spec = replace(
            registry.TOOL_REGISTRY["web_search"], handler=self._fake_search
        )
        stack.enter_context(
            mock.patch.dict(registry.TOOL_REGISTRY, {"web_search": search_spec})
        )
        # 研究流程不连接 MCP，避免导入期/首轮注册尝试触碰外部服务。
        stack.enter_context(mock.patch("agent.graph._ensure_mcp_registered_once"))
        return stack

    def _assert_report(self) -> None:
        target = self.workspace / REPORT_PATH
        self.assertTrue(target.exists(), "报告文件没有写入工作区")
        content = target.read_text(encoding="utf-8")
        self.assertEqual(content, self.report)
        self.assertIn("已验证事实", content)
        self.assertIn("推断", content)
        self.assertIn(self.alpha_url, content)
        self.assertIn(self.beta_url, content)
        self.assertIn(ALPHA_FACT, content)
        self.assertIn(BETA_FACT, content)
        self.assertNotIn(
            UNFETCHED_URL, content, "报告引用了只在搜索结果里出现、未实际抓取的来源"
        )

    # -- 用例 ---------------------------------------------------------------
    def test_research_flow_completes_in_one_turn_without_budget_pause(self) -> None:
        events: list[tuple[str, dict]] = []
        budgets: list[dict] = []

        with self._patched():
            with mock.patch("agent.llm.chat", side_effect=self._responses()) as chat:
                reply = run_agent(
                    "研究本地检索流程：搜索、抓取来源，写一份带来源与事实/推断区分的"
                    f" Markdown 报告到 {REPORT_PATH}，然后读回核对。",
                    persist_history=False,
                    tool_observer=lambda event, payload: events.append((event, payload)),
                    budget_observer=budgets.append,
                )

        starts = [payload["name"] for event, payload in events if event == "tool_start"]
        self.assertEqual(
            starts,
            ["web_search", "fetch_url", "fetch_url", "write_file", "read_text_file"],
        )
        self.assertEqual(len(starts), 5, "研究流程至少需要 4 次工具调用")
        self.assertEqual(chat.call_count, 6)
        self.assertEqual(self.search_queries, [self.query])

        ends = [(payload["name"], payload["result"]) for event, payload in events if event == "tool_end"]
        self.assertTrue(
            all(result["ok"] for _name, result in ends),
            f"工具调用出现失败：{ends}",
        )
        fetch_text = "\n".join(
            result["data"]["content"] for name, result in ends if name == "fetch_url"
        )
        self.assertIn(ALPHA_FACT, fetch_text)
        self.assertIn(BETA_FACT, fetch_text)
        read_result = next(result for name, result in ends if name == "read_text_file")
        self.assertEqual(read_result["data"]["content"], self.report)

        self.assertEqual(
            budgets,
            [
                {
                    "limit": DEFAULT_BUDGET,
                    "used": 5,
                    "exhausted": False,
                    "pending": None,
                }
            ],
            "本轮不应触发工具预算暂停，pending 也必须为空",
        )
        self.assertFalse(budgets[0]["exhausted"])
        self.assertIsNone(budgets[0]["pending"])
        self.assertEqual(_ResearchHandler.hits.count("/sources/alpha.html"), 1)
        self.assertEqual(_ResearchHandler.hits.count("/sources/beta.html"), 1)

        self.assertIn("读回核对", reply)
        self._assert_report()

    @staticmethod
    def _until(socket, kind: str, name: str | None = None) -> dict:
        for _ in range(200):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if (
                message["type"] == protocol.SERVER_RECEIPT
                and message["status"] == protocol.RECEIPT_REJECTED
            ):
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def test_daemon_turn_is_done_not_paused_budget(self) -> None:
        app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.3,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        with self._patched():
            with TestClient(app) as client, mock.patch(
                "agent.llm.chat", side_effect=self._responses()
            ) as chat:
                token = app.state.daemon.token
                with client.websocket_connect("/ws") as socket:
                    hello = protocol.hello(token)
                    hello.update(sessionId="s1", lastSeq=0)
                    socket.send_json(hello)
                    self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
                    self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
                    socket.send_json(protocol.prompt("r1", "s1", "研究并写报告"))
                    end = self._until(
                        socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END
                    )

        self.assertEqual(chat.call_count, 6)
        self.assertEqual(end["data"]["status"], "done")
        self.assertNotEqual(end["data"]["status"], STATUS_PAUSED_BUDGET)
        self.assertEqual(
            end["data"]["budget"],
            {"limit": DEFAULT_BUDGET, "used": 5, "exhausted": False},
        )
        runs = app.state.store.list_turns("s1")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "done")
        self.assertFalse(runs[0]["budgetExhausted"])
        self.assertEqual(runs[0]["toolCalls"], 5)
        self._assert_report()


if __name__ == "__main__":
    unittest.main(verbosity=2)
