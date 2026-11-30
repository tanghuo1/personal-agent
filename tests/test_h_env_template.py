"""exe 首启 .env 模板自测（G3：DEFAULT_MODEL 留空，AGENT_MODEL 兜底）。"""

from __future__ import annotations

import unittest

from agent import config


def _env_values(text: str) -> dict[str, str]:
    """把 .env 文本解析成键值字典（忽略注释与空行）。"""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


class DefaultEnvTemplateTests(unittest.TestCase):
    def test_default_model_empty_and_agent_model_has_fallback(self) -> None:
        """G3：模板里 DEFAULT_MODEL 必须留空。

        否则 exe 首启生成的 .env 会盖住 Magpie Agents 页写入
        ``data/config.json`` 的 ``default_model``，导致网关侧选模型对 exe 不生效；
        开箱可用改由 ``AGENT_MODEL`` 兜底。
        """
        values = _env_values(config.default_env_content())
        self.assertIn("DEFAULT_MODEL", values, "模板应包含 DEFAULT_MODEL 行")
        self.assertEqual(
            values["DEFAULT_MODEL"],
            "",
            "DEFAULT_MODEL 必须留空，避免覆盖 Magpie 写入的 config.json",
        )
        self.assertIn("AGENT_MODEL", values, "模板应包含 AGENT_MODEL 兜底行")
        self.assertEqual(values["AGENT_MODEL"], config.DEFAULT_GATEWAY_MODEL)
        self.assertTrue(values["AGENT_MODEL"], "AGENT_MODEL 应有兜底默认值")


if __name__ == "__main__":
    unittest.main()
