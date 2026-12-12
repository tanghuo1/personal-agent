"""POST /api/transcribe: validation and OpenAI-compatible upstream bridge."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon.server import create_app


class FakeTranscribeHandler(BaseHTTPRequestHandler):
    response_status = 200
    response_body: dict = {"text": "你好"}
    requests: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        type(self).requests.append(
            {
                "path": self.path,
                "content_type": self.headers.get("Content-Type", ""),
                "body": body,
            }
        )
        payload = json.dumps(
            type(self).response_body, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(type(self).response_status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class TranscribeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeTranscribeHandler)
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True
        )
        cls.thread.start()
        cls.base_url = (
            f"http://127.0.0.1:{cls.server.server_address[1]}/v1"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        FakeTranscribeHandler.response_status = 200
        FakeTranscribeHandler.response_body = {"text": "你好"}
        FakeTranscribeHandler.requests = []
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"X-PA-Token": self.app.state.daemon.token}

    def _env(self, **values: str):
        return mock.patch.dict(
            os.environ,
            {key: str(value) for key, value in values.items()},
            clear=False,
        )

    def _post(self, data: bytes, content_type: str, headers: dict | None = None):
        request_headers = dict(self.headers)
        if content_type:
            request_headers["Content-Type"] = content_type
        if headers:
            request_headers.update(headers)
        return self.client.post(
            "/api/transcribe?language=zh",
            content=data,
            headers=request_headers,
        )

    def test_unconfigured_returns_503_with_setup_hint(self) -> None:
        with self._env(TRANSCRIBE_BASE_URL=""):
            response = self._post(b"audio", "audio/wav")
        self.assertEqual(response.status_code, 503)
        error = response.json()["error"]
        self.assertIn("未配置", error)
        self.assertIn("TRANSCRIBE_BASE_URL", error)
        self.assertEqual(FakeTranscribeHandler.requests, [])

    def test_bad_content_type_returns_400(self) -> None:
        with self._env(TRANSCRIBE_BASE_URL=self.base_url):
            response = self._post(b"audio", "text/plain")
        self.assertEqual(response.status_code, 400)
        self.assertIn("不支持", response.json()["error"])
        self.assertEqual(FakeTranscribeHandler.requests, [])

    def test_oversize_returns_413(self) -> None:
        with self._env(
            TRANSCRIBE_BASE_URL=self.base_url,
            TRANSCRIBE_MAX_BYTES="8",
        ):
            response = self._post(b"123456789", "audio/wav")
        self.assertEqual(response.status_code, 413)
        self.assertIn("上限", response.json()["error"])
        self.assertEqual(FakeTranscribeHandler.requests, [])

    def test_empty_body_returns_400(self) -> None:
        with self._env(TRANSCRIBE_BASE_URL=self.base_url):
            response = self._post(b"", "audio/wav")
        self.assertEqual(response.status_code, 400)
        self.assertIn("音频内容为空", response.json()["error"])
        self.assertEqual(FakeTranscribeHandler.requests, [])

    def test_success_returns_text_from_upstream(self) -> None:
        FakeTranscribeHandler.response_body = {"text": "你好"}
        body = b"RIFF-fake-wav-bytes"
        with self._env(
            TRANSCRIBE_BASE_URL=self.base_url,
            TRANSCRIBE_API_KEY="test-key",
            TRANSCRIBE_TIMEOUT="5",
            TRANSCRIBE_MAX_BYTES="1000000",
        ):
            response = self._post(body, "audio/webm;codecs=opus")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"text": "你好"})
        self.assertEqual(len(FakeTranscribeHandler.requests), 1)
        upstream = FakeTranscribeHandler.requests[0]
        self.assertTrue(upstream["path"].startswith("/v1/audio/transcriptions"))
        self.assertIn("multipart/form-data", upstream["content_type"])
        self.assertIn(body[:8], upstream["body"])

    def test_upstream_500_returns_502(self) -> None:
        FakeTranscribeHandler.response_status = 500
        FakeTranscribeHandler.response_body = {"error": "boom"}
        with self._env(
            TRANSCRIBE_BASE_URL=self.base_url,
            TRANSCRIBE_TIMEOUT="5",
        ):
            response = self._post(b"audio-bytes", "audio/wav")

        self.assertEqual(response.status_code, 502)
        self.assertIn("上游失败", response.json()["error"])

    def test_empty_upstream_text_returns_422(self) -> None:
        FakeTranscribeHandler.response_body = {"text": ""}
        with self._env(
            TRANSCRIBE_BASE_URL=self.base_url,
            TRANSCRIBE_TIMEOUT="5",
        ):
            response = self._post(b"audio-bytes", "audio/wav")

        self.assertEqual(response.status_code, 422)
        self.assertIn("没有识别到语音内容", response.json()["error"])

    def test_missing_token_returns_401(self) -> None:
        response = self.client.post(
            "/api/transcribe",
            content=b"audio",
            headers={"Content-Type": "audio/wav"},
        )
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()