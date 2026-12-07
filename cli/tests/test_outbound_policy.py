"""出站策略：``fetch_url`` / ``download_url`` 固定直连，不读取环境代理。"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from tools import download_tool, outbound_policy, web_tools

PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def _clear_proxy_env() -> None:
    for name in PROXY_ENV_KEYS:
        for candidate in (name, name.lower()):
            os.environ.pop(candidate, None)


class DirectOnlyPolicyTest(unittest.TestCase):
    def test_make_transport_disables_environment_proxy(self) -> None:
        with mock.patch.object(outbound_policy.httpx, "HTTPTransport") as factory:
            outbound_policy.make_transport()
        factory.assert_called_once_with(trust_env=False)

    def test_fetch_client_options_disable_environment_proxy(self) -> None:
        options = web_tools._client_options(
            "https://example.com/page",
            5.0,
            follow_redirects=False,
            strict_transport=True,
        )
        self.assertIs(options["trust_env"], False)
        self.assertIs(options["follow_redirects"], False)

    def test_download_client_options_disable_environment_proxy(self) -> None:
        options = download_tool._client_options()
        self.assertIs(options["trust_env"], False)
        self.assertIs(options["follow_redirects"], False)


class ProxyEnvironmentTest(unittest.TestCase):
    def test_detection_is_case_insensitive_and_hides_values(self) -> None:
        secret_url = "http://user:{{PASSWORD_7ch9m2jd}}@proxy.invalid:3128"
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["http_proxy"] = secret_url
            os.environ["ALL_PROXY"] = "socks5://proxy.invalid:1080"
            detected = outbound_policy.proxy_environment()

        self.assertEqual(set(detected), set(PROXY_ENV_KEYS))
        self.assertTrue(detected["HTTP_PROXY"])
        self.assertTrue(detected["ALL_PROXY"])
        self.assertFalse(detected["HTTPS_PROXY"])
        self.assertFalse(detected["NO_PROXY"])
        rendered = json.dumps(detected)
        self.assertNotIn("proxy.invalid", rendered)
        self.assertNotIn("user", rendered)
        self.assertNotIn("socks5", rendered)

    def test_blank_values_are_not_configured(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_proxy_env()
            os.environ["HTTP_PROXY"] = "   "
            os.environ["HTTPS_PROXY"] = ""
            detected = outbound_policy.proxy_environment()
        self.assertFalse(any(detected.values()))


if __name__ == "__main__":
    unittest.main()
