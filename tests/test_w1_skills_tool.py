"""W1-D 验收：``load_skill`` 技能加载工具。

依据协调者给出的 W1 契约（Skills 工具）：

- 注册表里有一个工具 ``load_skill``，入参 ``{"name": str}``，schema 对模型可见；
- 技能存在时返回 ``{ok: true, data: {name, description, source, body}, message}``，
  ``body`` 是 SKILL.md 去掉 frontmatter 后的正文，结果可 JSON 序列化；
- 技能不存在、frontmatter 损坏（扫描阶段跳过）、正文为空时返回 ``ok: false``
  与可读原因，不抛异常。

隔离要求：``PROJECT_ROOT`` 指向临时目录（技能从临时 ``skills/`` 扫描）、
``DATA_DIR`` / ``APPDATA`` 一律临时目录，不联网。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

GOOD_BODY = "## 使用步骤\n\n1. 先读需求，再动手。\n2. 不要替用户编造事实。\n"


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class LoadSkillCase(unittest.TestCase):
    """临时项目根 + 临时数据目录；通过注册表调用 ``load_skill``。"""

    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.registry = require_module(self, "tools.registry")

        self.root = Path(tempfile.mkdtemp(prefix="agent-w1-skill-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        env_patch = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.skills_dir = self.root / "skills"
        self.skills_dir.mkdir(parents=True, exist_ok=True)

    # -- 造夹具 -----------------------------------------------------------
    def write_skill(self, directory: str, text: str) -> Path:
        """在临时项目 ``skills/<directory>/SKILL.md`` 写入内容。"""
        target = self.skills_dir / directory / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def good_skill(
        self,
        directory: str = "demo",
        name: str = "demo",
        description: str = "演示技能：先读需求再动手",
        body: str = GOOD_BODY,
    ) -> Path:
        return self.write_skill(
            directory,
            f"---\nname: {name}\ndescription: {description}\n---\n{body}",
        )

    # -- 调用工具 ---------------------------------------------------------
    def load_skill(self, params: dict[str, Any]) -> dict:
        """走注册表的 schema 校验 + handler 调用 ``load_skill``。"""
        handler = self.registry.get_handler("load_skill")
        self.assertTrue(callable(handler), "注册表里没有 load_skill 工具")
        self.assertEqual(
            self.registry.validate_params("load_skill", params),
            [],
            f"load_skill 入参未通过 schema 校验：{params!r}",
        )
        result = handler(params)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"}, "返回结构不符合工具约定")
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        json.dumps(result, ensure_ascii=False)  # 必须可序列化
        return result


class LoadSkillSuccessTests(LoadSkillCase):
    """技能存在：返回正文与来源，且不带 frontmatter。"""

    def test_returns_body_and_metadata(self) -> None:
        """``load_skill`` 返回 name/description/source/body，body 为正文。"""
        self.good_skill()

        result = self.load_skill({"name": "demo"})

        self.assertIs(result["ok"], True, f"已有技能应加载成功：{result}")
        data = result["data"]
        self.assertEqual(data.get("name"), "demo")
        self.assertEqual(data.get("description"), "演示技能：先读需求再动手")
        self.assertIn("source", data, "data 缺 source 字段")
        body = data.get("body")
        self.assertIsInstance(body, str, "data.body 应为字符串")
        self.assertIn("不要替用户编造事实", body)
        self.assertNotIn("---", body, "body 不应包含 frontmatter 分隔线")
        self.assertNotIn("description:", body, "body 不应包含 frontmatter 字段")
        self.assertTrue(result["message"].strip(), "成功时也应给出可读说明")

    def test_skill_name_is_case_insensitive(self) -> None:
        """技能名查找大小写不敏感，返回规范化的名称。"""
        self.good_skill()

        result = self.load_skill({"name": "Demo"})

        self.assertIs(result["ok"], True, f"大小写不同也应找到技能：{result}")
        self.assertEqual(str(result["data"].get("name")).lower(), "demo")
    def test_result_is_json_round_trip(self) -> None:
        """返回结果能 JSON 往返，正文与元数据不丢。"""
        self.good_skill()

        payload = json.loads(json.dumps(self.load_skill({"name": "demo"}), ensure_ascii=False))

        self.assertIs(payload["ok"], True)
        self.assertIn("不要替用户编造事实", payload["data"]["body"])


class LoadSkillFailureTests(LoadSkillCase):
    """技能不存在 / frontmatter 坏 / 正文空：返回 ok:false，不抛异常。"""

    def test_missing_skill_fails_readably(self) -> None:
        """技能不存在时 ok:false，提示里带技能名。"""
        result = self.load_skill({"name": "no-such-skill"})

        self.assertIs(result["ok"], False, f"不存在的技能不应成功：{result}")
        self.assertIn("no-such-skill", result["message"])
        self.assertTrue(result["message"].strip())

    def test_missing_frontmatter_terminator_fails(self) -> None:
        """frontmatter 缺少结束分隔符：扫描阶段跳过，工具返回 ok:false。"""
        self.write_skill("broken", "---\nname: broken\ndescription: 坏文件\n正文没有分隔符\n")

        result = self.load_skill({"name": "broken"})

        self.assertIs(result["ok"], False, f"坏 frontmatter 不应成功：{result}")
        self.assertTrue(result["message"].strip(), "失败时必须说明原因")

    def test_unparsable_frontmatter_line_fails(self) -> None:
        """frontmatter 行不是 key: value：同样按坏文件处理。"""
        self.write_skill("badline", "---\nname badline\n---\n正文\n")

        result = self.load_skill({"name": "badline"})

        self.assertIs(result["ok"], False, f"坏 frontmatter 不应成功：{result}")
        self.assertTrue(result["message"].strip())

    def test_empty_body_is_skipped(self) -> None:
        """正文为空（只有 frontmatter）的技能被跳过，工具返回 ok:false。"""
        self.write_skill("empty", "---\nname: empty\ndescription: 没有正文\n---\n   \n")

        result = self.load_skill({"name": "empty"})

        self.assertIs(result["ok"], False, f"空正文技能不应成功：{result}")
        self.assertTrue(result["message"].strip())


class LoadSkillSchemaTests(LoadSkillCase):
    """``load_skill`` 在注册表与模型可见 schema 中。"""

    def test_registry_entry_and_schema(self) -> None:
        """TOOL_REGISTRY 有 load_skill，参数是必填的 name: string。"""
        spec = self.registry.TOOL_REGISTRY.get("load_skill")
        self.assertIsNotNone(spec, "注册表缺少 load_skill 工具")
        parameters = spec.parameters
        self.assertEqual(parameters.get("type"), "object")
        self.assertIn("name", parameters.get("properties") or {})
        self.assertEqual(parameters["properties"]["name"].get("type"), "string")
        self.assertIn("name", parameters.get("required") or [], "name 应为必填参数")
        self.assertIn("技能", spec.description, "description 应说明用途是加载技能")

    def test_visible_in_tool_schemas(self) -> None:
        """load_skill 出现在下发给模型的 tools 列表里。"""
        names = {item["function"]["name"] for item in self.registry.get_tool_schemas()}
        self.assertIn("load_skill", names, "load_skill 未下发给模型")

    def test_validate_params_rejects_bad_input(self) -> None:
        """缺参数、类型错误都被 schema 拒绝，合法入参通过。"""
        self.assertTrue(self.registry.validate_params("load_skill", {}), "缺 name 应被拒绝")
        self.assertTrue(
            self.registry.validate_params("load_skill", {"name": 1}), "name 不是字符串应被拒绝"
        )
        self.assertEqual(self.registry.validate_params("load_skill", {"name": "demo"}), [])


if __name__ == "__main__":
    unittest.main()
