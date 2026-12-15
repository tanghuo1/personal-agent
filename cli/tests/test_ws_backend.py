"""WebSocket backend 声明回归：uvicorn ws=auto + 真实 loopback 握手。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import uvicorn
from websockets.sync.client import connect

from daemon import protocol
from daemon.server import create_app
from tests.testing_ports import pick_free_port


class WebSocketBackendTest(unittest.TestCase):
    def test_uvicorn_auto_has_websocket_protocol_class(self) -> None:
        config = uvicorn.Config(app=None, ws="auto", log_level="error")
        config.load()
        self.assertIsNotNone(
            config.ws_protocol_class,
            "uvicorn ws=auto 未解析到 WebSocket backend；检查 uvicorn[standard] 依赖声明",
        )

    def test_real_uvicorn_loopback_handshake(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ws-backend-") as temp:
            data_dir = Path(temp)
            app = create_app(
                {
                    "data_dir": data_dir,
                    "approval_timeout": 0.3,
                    "web_dir": data_dir / "missing-web",
                }
            )
            token = app.state.daemon.token
            config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=pick_free_port(),
                ws="auto",
                log_level="error",
                lifespan="off",
            )
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            self.addCleanup(self._stop, server, thread)
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                if not thread.is_alive():
                    self.fail("uvicorn server 提前退出")
                time.sleep(0.02)
            self.assertTrue(server.started, "uvicorn server 未在 10 秒内启动")
            assert server.servers and server.servers[0].sockets
            port = server.servers[0].sockets[0].getsockname()[1]
            # 回环地址不走代理：默认 proxy=True 会读 HTTP_PROXY 等环境变量，
            # 在配了代理的机器上连本地 daemon 会被代理拦截。
            with connect(
                f"ws://127.0.0.1:{port}/ws", open_timeout=5, proxy=None
            ) as socket:
                hello = protocol.hello(token)
                hello.update(sessionId="ws-fixture", lastSeq=0)
                socket.send(json.dumps(hello, ensure_ascii=False))
                welcome = json.loads(socket.recv(timeout=5))
                self.assertEqual(welcome["type"], protocol.SERVER_WELCOME)
                snapshot = json.loads(socket.recv(timeout=5))
                self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)

    @staticmethod
    def _stop(server: uvicorn.Server, thread: threading.Thread) -> None:
        server.should_exit = True
        thread.join(timeout=10)
        if thread.is_alive():
            raise AssertionError("uvicorn 测试服务器线程未在 10 秒内结束")


if __name__ == "__main__":
    unittest.main(verbosity=2)
