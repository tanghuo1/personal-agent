"""桌面协议 v1 契约测试：fixtures、构造器与校验边界。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from daemon import protocol as p

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "desktop"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ClientFixtureTest(unittest.TestCase):
    def test_hello_fixture(self) -> None:
        message = load("hello.json")
        self.assertIs(p.validate_client_message(message), message)

    def test_approval_response_fixture(self) -> None:
        message = load("approval.respond.json")
        self.assertIs(p.validate_client_message(message), message)

    def test_hello_rejects_wrong_protocol(self) -> None:
        message = p.hello("token")
        message["protocol"] = p.PROTOCOL_VERSION + 1
        with self.assertRaises(p.ProtocolError) as ctx:
            p.validate_client_message(message)
        self.assertEqual(ctx.exception.code, p.ERROR_UNSUPPORTED_PROTOCOL)

    def test_prompt_rejects_unknown_mode(self) -> None:
        message = p.prompt("r1", "s1", "hi", mode="yolo")
        with self.assertRaises(p.ProtocolError):
            p.validate_client_message(message)

    def test_approval_rejects_unknown_decision(self) -> None:
        message = p.approval_response("a1", "maybe")
        with self.assertRaises(p.ProtocolError):
            p.validate_client_message(message)

    def test_subscribe_roundtrip(self) -> None:
        message = p.subscribe("s1", 7)
        self.assertIs(p.validate_client_message(message), message)
        self.assertEqual(message["lastSeq"], 7)

    def test_subscribe_rejects_negative_cursor(self) -> None:
        with self.assertRaises(p.ProtocolError):
            p.validate_client_message(p.subscribe("s1", -1))

    def test_unsubscribe_roundtrip(self) -> None:
        message = p.unsubscribe("s1")
        self.assertIs(p.validate_client_message(message), message)


class ServerFixtureTest(unittest.TestCase):
    def test_welcome_fixture(self) -> None:
        message = load("welcome.json")
        self.assertIs(p.validate_server_message(message), message)

    def test_snapshot_fixture(self) -> None:
        message = load("snapshot.json")
        self.assertIs(p.validate_server_message(message), message)

    def test_event_fixture(self) -> None:
        message = load("event.json")
        self.assertIs(p.validate_server_message(message), message)

    def test_approval_request_fixture(self) -> None:
        message = load("approval.request.json")
        self.assertIs(p.validate_server_message(message), message)

    def test_event_rejects_unknown_name(self) -> None:
        message = p.event(1, "t1", "assistant.unknown")
        with self.assertRaises(p.ProtocolError):
            p.validate_server_message(message)

    def test_event_rejects_boolean_seq(self) -> None:
        message = p.event(1, "t1", p.EVENT_ASSISTANT_DELTA)
        message["seq"] = True
        with self.assertRaises(p.ProtocolError):
            p.validate_server_message(message)

    def test_receipt_rejects_unknown_status(self) -> None:
        message = p.receipt("r1", "done")
        with self.assertRaises(p.ProtocolError):
            p.validate_server_message(message)

    def test_receipt_carries_optional_session_id(self) -> None:
        message = p.receipt("r1", p.RECEIPT_REJECTED, session_id="s1", message="busy")
        self.assertEqual(message["sessionId"], "s1")
        self.assertIs(p.validate_server_message(message), message)

    def test_receipt_rejects_non_string_session_id(self) -> None:
        message = p.receipt("r1", p.RECEIPT_ACCEPTED)
        message["sessionId"] = 7
        with self.assertRaises(p.ProtocolError):
            p.validate_server_message(message)


class RoundTripTest(unittest.TestCase):
    def test_dumps_loads(self) -> None:
        message = p.event(
            3, "t1", p.EVENT_TOOL_START, {"name": "read_text_file"}, session_id="s1"
        )
        decoded = p.loads(p.dumps(message))
        self.assertEqual(decoded, message)
        p.validate_server_message(decoded)

    def test_loads_rejects_non_object(self) -> None:
        with self.assertRaises(p.ProtocolError):
            p.loads("[]")

    def test_loads_rejects_bad_json(self) -> None:
        with self.assertRaises(p.ProtocolError):
            p.loads("{not json")


if __name__ == "__main__":
    unittest.main()
