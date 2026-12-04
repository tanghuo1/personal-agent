"""W1-C 验收：``load_skill`` 工具与 :func:`agent.skills.get_skill` 自动加载链路。

契约：
- ``agent.skills.get_skill(name)`` 返回 ``{name, description, body, source, path}``；
  技能不存在 / 名字非法 / frontmatter 坏掉时返回 ``None``（不抛异常）；
- ``tools.skill_tool.load_skill({"name": ...})`` 成功时 ``ok:true`` 且 data 含
  ``name`` / ``description`` / ``source`` / ``body``；不存在时 ``ok:false`` 且
  message 列出可用技能名；
- ``tools.registry`` 里 load_skill 已登记并对模型可见（``get_tool_schemas()``），
  ``get_handler("load_skill")`` 能真实调用并拿回正文；
- 系统提示里补了「需要某个技能的详细步骤时调用 load_skill」。

隔离：``agent.config.PROJECT_ROOT`` 与 ``APPDATA`` 都指向临时目录，
不读仓库内真实 ``skills/``，不联网。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """依赖模块缺失时跳过，避免拖红无关用例。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class SkillToolCase(unittest.TestCase):
    """临时项目根 + 临时用户技能目录。"""

    def setUp(self) -> None:
        self.skills = require_module(self, "agent.skills")
        self.config = require_module(self, "agent.config")
        self.skill_tool = require_module(self, "tools.skill_tool")
        self.registry = require_module(self, "tools.registry")

        self.root = Path(tempfile.mkdtemp(prefix="agent-skill-tool-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(
            os.environ,
            {"APPDATA": str(self.root / "appdata"), "NO_COLOR": "1"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    # -- 夹具 ---------------------------------------------------------------
    def write_skill(
        self,
        name: str,
        body: str = "技能正文",
        *,
        description: str = "测试技能",
        directory: str | None = None,
        frontmatter: str | None = None,
    ) -> Path:
        """在临时项目根写一个 ``skills/<dir>/SKILL.md``，返回路径。"""
        folder = self.root / "skills" / (directory or name)
        folder.mkdir(parents=True, exist_ok=True)
        header = frontmatter if frontmatter is not None else (
            f"---\nname: {name}\ndescription: {description}\n---\n"
        )
        path = folder / "SKILL.md"
        path.write_text(f"{header}{body}", encoding="utf-8")
        return path


class GetSkillTests(SkillToolCase):
    """``get_skill`` 的三种情况：存在 / 不存在 / 坏 frontmatter。"""

    def test_existing_skill_returns_all_fields(self) -> None:
        path = self.write_skill(
            "demo",
            body="# 步骤\n1. 先做 A\n2. 再做 B\n",
            description="演示技能",
        )

        result = self.skills.get_skill("demo")

        self.assertIsInstance(result, dict)
        self.assertEqual(result["name"], "demo")
        self.assertEqual(result["description"], "演示技能")
        self.assertIn("1. 先做 A", result["body"])
        self.assertEqual(result["source"], "project")
        self.assertEqual(Path(result["path"]), path)
        # frontmatter 不应该混进正文。
        self.assertNotIn("description:", result["body"])

    def test_name_is_case_insensitive_and_accepts_slash_prefix(self) -> None:
        self.write_skill("demo", body="正文内容")

        for variant in ("DEMO", "Demo", "dEmO", "/skill:demo", "/skill:DEMO", "  demo  "):
            result = self.skills.get_skill(variant)
            self.assertIsNotNone(result, f"{variant!r} 未能命中 demo")
            self.assertEqual(result["name"], "demo")

    def test_exact_name_wins_over_case_insensitive_match(self) -> None:
        """先精确命中，再 casefold：大小写不同的两个条目都能被各自找到。"""
        Skill = getattr(self.skills, "Skill")
        scan = self.skills.SkillScan(
            skills=[
                Skill(name="demo", description="小写", body="小写正文", path=Path("a")),
                Skill(name="Demo", description="大写", body="大写正文", path=Path("b")),
            ]
        )

        self.assertEqual(scan.find("demo").name, "demo")
        self.assertEqual(scan.find("Demo").name, "Demo")
        # 既非精确命中的第三种子写法，落到大小写不敏感分支（首个匹配）。
        self.assertEqual(scan.find("DEMO").name, "demo")
        self.assertIsNone(scan.find(""), "空名不应命中任何技能")

    def test_casefold_matches_upper_case_stored_name(self) -> None:
        """存量名字未统一小写时（casefold 分支）也能命中。"""
        Skill = getattr(self.skills, "Skill")
        scan = self.skills.SkillScan(
            skills=[Skill(name="MiXeD", description="", body="正文", path=Path("x"))]
        )

        self.assertEqual(scan.find("mixed").name, "MiXeD")
        self.assertEqual(scan.find("MIXED").name, "MiXeD")

    def test_duplicate_case_names_keep_project_priority(self) -> None:
        """同名（忽略大小写）时仍按项目优先，用户目录那份只产生 warning。"""
        project = self.write_skill("demo", body="项目正文")
        user_dir = self.root / "appdata" / "personal-agent" / "skills" / "demo"
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: 用户版\n---\n用户正文\n", encoding="utf-8"
        )

        result = self.skills.get_skill("DEMO")

        self.assertIsNotNone(result)
        self.assertEqual(result["body"], "项目正文")
        self.assertEqual(Path(result["path"]), project)
        self.assertTrue(self.skills.scan_skills().warnings, "重名冲突应当产生 warning")

    def test_missing_skill_returns_none(self) -> None:
        self.write_skill("demo", body="正文内容")

        self.assertIsNone(self.skills.get_skill("nope"))

    def test_empty_skills_dir_returns_none(self) -> None:
        (self.root / "skills").mkdir(parents=True, exist_ok=True)

        self.assertIsNone(self.skills.get_skill("demo"))

    def test_no_skills_dir_at_all_returns_none(self) -> None:
        self.assertIsNone(self.skills.get_skill("demo"))

    def test_invalid_name_returns_none(self) -> None:
        self.write_skill("demo", body="正文内容")

        for bad in ("", "   ", "../escape", "bad name", ".hidden", "名字"):
            self.assertIsNone(self.skills.get_skill(bad), f"{bad!r} 不应命中技能")
        self.assertIsNone(self.skills.get_skill(None))  # type: ignore[arg-type]
        self.assertIsNone(self.skills.get_skill(123))  # type: ignore[arg-type]

    def test_broken_frontmatter_returns_none(self) -> None:
        """缺结束分隔符 → 扫描跳过该技能，get_skill 返回 None。"""
        self.write_skill("demo", body="正文", frontmatter="---\nname: demo\n")

        self.assertIsNone(self.skills.get_skill("demo"))

    def test_broken_frontmatter_does_not_hide_other_skills(self) -> None:
        self.write_skill("demo", body="正文", frontmatter="---\nname: demo\n")
        self.write_skill("good", body="好的正文", description="可用技能")

        self.assertIsNone(self.skills.get_skill("demo"))
        good = self.skills.get_skill("good")
        self.assertIsNotNone(good)
        self.assertEqual(good["body"], "好的正文")

    def test_empty_body_skill_is_skipped(self) -> None:
        self.write_skill("empty", body="   \n\n")

        self.assertIsNone(self.skills.get_skill("empty"))


class LoadSkillToolTests(SkillToolCase):
    """``load_skill`` 工具的返回结构。"""

    def test_success_payload(self) -> None:
        self.write_skill("demo", body="# 步骤\n先做 A\n", description="演示技能")

        result = self.skill_tool.load_skill({"name": "demo"})

        self.assertTrue(result["ok"], result)
        self.assertEqual(
            set(result["data"]) >= {"name", "description", "source", "body"},
            True,
            f"data 缺少字段：{sorted(result['data'])}",
        )
        self.assertEqual(result["data"]["name"], "demo")
        self.assertEqual(result["data"]["description"], "演示技能")
        self.assertEqual(result["data"]["source"], "project")
        self.assertIn("先做 A", result["data"]["body"])
        self.assertIn("demo", result["message"])
        self.assertTrue(result["message"].strip())

    def test_mixed_case_name_loads_body(self) -> None:
        """验收要求：load_skill 的名字不区分大小写（Example → example）。"""
        self.write_skill("example", body="# 步骤\n先做 A\n", description="演示技能")

        for variant in ("Example", "EXAMPLE", "/skill:Example"):
            result = self.skill_tool.load_skill({"name": variant})
            self.assertTrue(result["ok"], f"{variant!r} 载入失败：{result}")
            self.assertEqual(result["data"]["name"], "example")
            self.assertIn("先做 A", result["data"]["body"])

    def test_missing_skill_lists_available_names(self) -> None:
        self.write_skill("alpha", body="正文 A")
        self.write_skill("beta", body="正文 B")

        result = self.skill_tool.load_skill({"name": "gamma"})

        self.assertFalse(result["ok"], result)
        self.assertEqual(result["data"], {})
        self.assertIn("gamma", result["message"])
        self.assertIn("alpha", result["message"])
        self.assertIn("beta", result["message"])

    def test_missing_skill_without_any_skills(self) -> None:
        result = self.skill_tool.load_skill({"name": "gamma"})

        self.assertFalse(result["ok"])
        self.assertIn("没有可用技能", result["message"])

    def test_bad_params(self) -> None:
        self.write_skill("demo", body="正文")

        for params in ({}, {"name": ""}, {"name": "   "}, {"name": 1}, {"name": None}):
            result = self.skill_tool.load_skill(params)  # type: ignore[arg-type]
            self.assertFalse(result["ok"], f"{params!r} 不应成功")
            self.assertIn("demo", result["message"], f"{params!r} 未提示可用技能")

        self.assertFalse(self.skill_tool.load_skill("demo")["ok"])  # type: ignore[arg-type]

    def test_broken_frontmatter_fails_with_hint(self) -> None:
        self.write_skill("demo", body="正文", frontmatter="---\nname: demo\n")

        result = self.skill_tool.load_skill({"name": "demo"})

        self.assertFalse(result["ok"])
        self.assertIn("demo", result["message"])


class RegistryWiringTests(SkillToolCase):
    """注册表接线：schema 可见 + handler 可真实调用。"""

    def test_schema_is_visible_with_clear_description(self) -> None:
        schemas = self.registry.get_tool_schemas()
        by_name = {item["function"]["name"]: item["function"] for item in schemas}

        self.assertIn("load_skill", by_name, "load_skill 未下发给模型")
        function = by_name["load_skill"]
        self.assertEqual(function["parameters"].get("type"), "object")
        self.assertIn("name", function["parameters"]["properties"])
        self.assertEqual(function["parameters"]["required"], ["name"])
        description = function["description"]
        self.assertIn("技能", description)
        self.assertIn("描述", description)
        self.assertTrue(
            any(word in description for word in ("调用", "载入")),
            f"描述未说明何时调用：{description}",
        )

    def test_handler_is_registered_and_returns_body(self) -> None:
        self.write_skill("demo", body="# 步骤\n先做 A，再做 B\n", description="演示技能")

        handler = self.registry.get_handler("load_skill")
        self.assertTrue(callable(handler), "load_skill 没有登记 handler")

        errors = self.registry.validate_params("load_skill", {"name": "demo"})
        self.assertEqual(errors, [], f"参数校验意外失败：{errors}")

        result = handler({"name": "demo"})

        self.assertTrue(result["ok"], result)
        self.assertIn("先做 A，再做 B", result["data"]["body"])

    def test_validate_params_requires_name(self) -> None:
        errors = self.registry.validate_params("load_skill", {})

        self.assertTrue(errors, "缺少 name 时应当校验失败")
        self.assertTrue(any("name" in item for item in errors), errors)

    def test_unknown_skill_through_handler_is_fail(self) -> None:
        self.write_skill("demo", body="正文")
        handler = self.registry.get_handler("load_skill")

        result = handler({"name": "missing"})

        self.assertFalse(result["ok"])
        self.assertIn("demo", result["message"])


class SystemPromptHintTests(SkillToolCase):
    """系统提示里要告诉模型可以调用 load_skill。"""

    def test_system_prompt_mentions_load_skill(self) -> None:
        graph = require_module(self, "agent.graph")

        prompt = graph._build_system_prompt({}, [], [])

        self.assertIn("load_skill", prompt)
        self.assertIn("技能", prompt)


if __name__ == "__main__":
    unittest.main()