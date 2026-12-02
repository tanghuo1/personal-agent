"""Skills 与提示词模板验收：frontmatter、优先级、命令列表与一次性注入。

依据 ``MASTER-PLAN-2026-12-01.md`` P1 #9/#10 与 ``agent/skills.py`` 的契约：
- frontmatter 只认 ``---`` 块内的 ``key: value``；缺结束分隔符或坏行 → 抛
  :class:`FrontmatterError`，扫描时跳过该条目并记 warning，不影响启动；
- 项目 ``skills/`` 优先于用户 ``%APPDATA%/personal-agent/skills``，同名冲突保留
  项目版本并记 warning；
- ``/skills`` / ``/prompts`` 输出名称与来源；``/skill:<名称>`` 的注入只生效一次，
  下一行输入时清空；``/<模板名> 参数`` 把 ``$ARGUMENTS`` 替换为参数。

隔离：``agent.config.PROJECT_ROOT`` patch 到临时目录、``APPDATA`` 指向临时目录，
``DATA_DIR`` 临时；不读仓库内真实 ``skills/`` ``prompts/``，也不联网。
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
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class SkillsCase(unittest.TestCase):
    """临时项目根 + 临时用户目录 + 清理一次性技能状态。"""

    def setUp(self) -> None:
        self.skills = require_module(self, "agent.skills")
        self.config = require_module(self, "agent.config")
        self.commands = require_module(self, "cli.commands")

        self.root = Path(tempfile.mkdtemp(prefix="agent-skills-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "APPDATA": str(self.root / "appdata"),
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        # 技能 / 模板目录都从 config.PROJECT_ROOT 派生：指到临时项目根即可隔离。
        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        self.skills.clear_staged_skill()
        self.addCleanup(self.skills.clear_staged_skill)

    # -- 夹具 ---------------------------------------------------------------
    def write_skill(
        self,
        name: str,
        body: str = "技能正文",
        *,
        description: str = "测试技能",
        source: str = "project",
        directory: str | None = None,
        frontmatter: str | None = None,
    ) -> Path:
        """在项目或用户技能目录写一个 SKILL.md，返回路径。"""
        if source == "project":
            base = self.root / "skills"
        else:
            base = self.root / "appdata" / "personal-agent" / "skills"
        folder = base / (directory or name)
        folder.mkdir(parents=True, exist_ok=True)
        header = frontmatter if frontmatter is not None else (
            f"---\nname: {name}\ndescription: {description}\n---\n"
        )
        path = folder / "SKILL.md"
        path.write_text(f"{header}{body}", encoding="utf-8")
        return path

    def write_prompt(
        self,
        name: str,
        body: str,
        *,
        description: str | None = "测试模板",
        source: str = "project",
    ) -> Path:
        """在项目或用户 prompts 目录写一个模板文件。"""
        if source == "project":
            base = self.root / "prompts"
        else:
            base = self.root / "appdata" / "personal-agent" / "prompts"
        base.mkdir(parents=True, exist_ok=True)
        header = f"---\ndescription: {description}\n---\n" if description else ""
        path = base / f"{name}.md"
        path.write_text(f"{header}{body}", encoding="utf-8")
        return path


class FrontmatterTests(SkillsCase):
    """frontmatter 解析：正常 / 缺字段 / 坏格式。"""

    def test_parses_basic_frontmatter_and_body(self) -> None:
        """P1 #9：``---`` 块内的 key: value 解析为字典，正文单独返回。"""
        fields, body = self.skills.parse_frontmatter(
            "---\nname: demo\ndescription: 演示技能\n---\n步骤一\n步骤二\n"
        )

        self.assertEqual(fields, {"name": "demo", "description": "演示技能"})
        self.assertEqual(body, "步骤一\n步骤二")

    def test_missing_frontmatter_returns_whole_text(self) -> None:
        """P1 #9：没有 frontmatter 时返回 ``({}, 原文)``。"""
        fields, body = self.skills.parse_frontmatter("纯正文\n第二行")

        self.assertEqual(fields, {})
        self.assertEqual(body, "纯正文\n第二行")

    def test_quotes_crlf_and_bom_are_normalized(self) -> None:
        """P1 #9：BOM / CRLF 与成对引号都被规整。"""
        fields, body = self.skills.parse_frontmatter(
            '\ufeff---\r\nname: "demo"\r\ndescription: \'带引号\'\r\n---\r\n正文'
        )

        self.assertEqual(fields, {"name": "demo", "description": "带引号"})
        self.assertEqual(body, "正文")

    def test_unsupported_yaml_lines_are_skipped(self) -> None:
        """P1 #9：嵌套/列表/注释行跳过，不影响 name/description。"""
        fields, _body = self.skills.parse_frontmatter(
            "---\nname: x\n  nested: y\n- list-item\n# comment\ndescription: d\n---\nbody"
        )

        self.assertEqual(fields, {"name": "x", "description": "d"})

    def test_missing_closing_delimiter_raises(self) -> None:
        """P1 #9：缺少结束 ``---`` 抛 ``FrontmatterError``（扫描时跳过该技能）。"""
        for text in ("---\nname: x\n", "---\ndescription: d\n正文"):
            with self.subTest(text=text):
                with self.assertRaises(self.skills.FrontmatterError) as caught:
                    self.skills.parse_frontmatter(text)
                self.assertIn("---", str(caught.exception))

    def test_malformed_line_raises(self) -> None:
        """P1 #9：无法解析的行（缺冒号 / 空键）抛 ``FrontmatterError``。"""
        for text in (
            "---\nname: x\nbad-line\n---\nbody",
            "---\n: value\n---\nbody",
        ):
            with self.subTest(text=text):
                with self.assertRaises(self.skills.FrontmatterError) as caught:
                    self.skills.parse_frontmatter(text)
                self.assertIn("无法解析", str(caught.exception))


class SkillScanTests(SkillsCase):
    """技能扫描：正常条目、坏条目跳过、项目优先。"""

    def test_valid_skill_is_loaded(self) -> None:
        """P1 #9：读入名称、描述、正文与来源；正文不含 frontmatter。"""
        path = self.write_skill("demo", "步骤一\n步骤二", description="演示技能")

        scan = self.skills.scan_skills()

        self.assertEqual(scan.names(), ["demo"])
        skill = scan.skills[0]
        self.assertEqual(skill.description, "演示技能")
        self.assertEqual(skill.body, "步骤一\n步骤二")
        self.assertEqual(skill.source, "project")
        self.assertEqual(skill.source_label, "项目")
        self.assertEqual(Path(skill.path), path)
        self.assertEqual(scan.warnings, [])

    def test_name_falls_back_to_directory_name(self) -> None:
        """P1 #9：frontmatter 没写 name 时用目录名作技能名。"""
        self.write_skill(
            "dir-name", "正文", directory="dir-name", frontmatter="---\ndescription: 无名字\n---\n"
        )

        scan = self.skills.scan_skills()

        self.assertEqual(scan.names(), ["dir-name"])
        self.assertEqual(scan.skills[0].description, "无名字")

    def test_bad_entries_are_skipped_with_warnings(self) -> None:
        """P1 #9：坏 frontmatter / 空正文 / 非法名 / 缺文件都跳过并记 warning。"""
        self.write_skill("good", "正常正文")
        self.write_skill("broken", "正文", frontmatter="---\nname: broken\n")
        self.write_skill("empty-body", "\n\n")
        self.write_skill("bad name", "正文", frontmatter="---\nname: Bad Name!\n---\n")
        (self.root / "skills" / "no-skill-file").mkdir(parents=True)

        scan = self.skills.scan_skills()

        self.assertEqual(scan.names(), ["good"], f"坏条目未被跳过：{scan.names()}")
        joined = "\n".join(scan.warnings)
        self.assertIn("frontmatter 解析失败", joined)
        self.assertIn("正文为空", joined)
        self.assertIn("技能名不合法", joined)
        self.assertEqual(len(scan.warnings), 3, f"警告数量不符：{scan.warnings}")

    def test_project_skill_wins_over_user_skill(self) -> None:
        """P1 #9：同名时项目优先，用户版本被忽略且记 warning。"""
        project_path = self.write_skill("demo", "项目正文", description="项目版本")
        user_path = self.write_skill(
            "demo", "用户正文", description="用户版本", source="user"
        )

        scan = self.skills.scan_skills()

        self.assertEqual(len(scan.skills), 1, "同名技能未被去重")
        self.assertEqual(scan.skills[0].source, "project")
        self.assertEqual(scan.skills[0].body, "项目正文")
        self.assertEqual(Path(scan.skills[0].path), project_path)
        joined = "\n".join(scan.warnings)
        self.assertIn("项目优先", joined)
        self.assertIn(str(project_path), joined)
        self.assertIn(str(user_path), joined)

    def test_user_only_skill_is_kept_with_user_source(self) -> None:
        """P1 #9：只在用户目录存在的技能可用，来源标「用户」。"""
        self.write_skill("user-only", "用户正文", source="user")

        scan = self.skills.scan_skills()

        self.assertEqual(scan.names(), ["user-only"])
        self.assertEqual(scan.skills[0].source, "user")
        self.assertEqual(scan.skills[0].source_label, "用户")

    def test_missing_directories_yield_empty_scan(self) -> None:
        """P1 #9：目录都不存在时返回空结果，不抛异常。"""
        scan = self.skills.scan_skills()

        self.assertEqual(scan.skills, [])
        self.assertEqual(scan.warnings, [])
        self.assertIsNone(self.skills.find_skill("nope", scan))


class PromptScanTests(SkillsCase):
    """提示词模板扫描与渲染。"""

    def test_valid_prompt_is_loaded(self) -> None:
        """P1 #10：``prompts/*.md`` 映射为命令，描述来自 frontmatter。"""
        path = self.write_prompt("writing", "请写一段关于 $ARGUMENTS 的文字。")

        scan = self.skills.scan_prompts()

        self.assertEqual(scan.names(), ["writing"])
        template = scan.templates[0]
        self.assertEqual(template.description, "测试模板")
        self.assertEqual(template.source, "project")
        self.assertEqual(Path(template.path), path)
        self.assertIn("$ARGUMENTS", template.body)

    def test_description_falls_back_to_first_body_line(self) -> None:
        """P1 #10：没有 frontmatter 描述时取正文首个非空行。"""
        self.write_prompt("summary", "# 总结要点\n\n正文", description=None)

        scan = self.skills.scan_prompts()

        self.assertEqual(scan.templates[0].description, "总结要点")

    def test_bad_templates_are_skipped_with_warnings(self) -> None:
        """P1 #10：文件名不可用或正文为空的模板跳过并记 warning。"""
        self.write_prompt("good", "正常正文")
        self.write_prompt("bad name", "正文")
        self.write_prompt("empty", "   ")

        scan = self.skills.scan_prompts()

        self.assertEqual(scan.names(), ["good"])
        joined = "\n".join(scan.warnings)
        self.assertIn("文件名不可用作命令", joined)
        self.assertIn("模板正文为空", joined)

    def test_project_prompt_wins_over_user_prompt(self) -> None:
        """P1 #10：同名模板项目优先，用户版本被忽略并记 warning。"""
        self.write_prompt("writing", "项目正文", description="项目模板")
        self.write_prompt("writing", "用户正文", description="用户模板", source="user")

        scan = self.skills.scan_prompts()

        self.assertEqual(len(scan.templates), 1)
        self.assertEqual(scan.templates[0].source, "project")
        self.assertEqual(scan.templates[0].body, "项目正文")
        self.assertIn("项目优先", "\n".join(scan.warnings))

    def test_render_prompt_substitutes_arguments(self) -> None:
        """P1 #10：``$ARGUMENTS`` 全部替换；无占位符时追加参数；空参数不追加。"""
        template = self.skills.PromptTemplate(
            name="writing",
            description="",
            body="主题：$ARGUMENTS；再强调一次 $ARGUMENTS。",
            path=Path("writing.md"),
        )
        plain = self.skills.PromptTemplate(
            name="plain", description="", body="请给出结论。", path=Path("plain.md")
        )

        self.assertEqual(
            self.skills.render_prompt(template, "小猫"),
            "主题：小猫；再强调一次 小猫。",
        )
        self.assertEqual(
            self.skills.render_prompt(plain, "补充说明"), "请给出结论。\n\n补充说明"
        )
        self.assertEqual(self.skills.render_prompt(plain, ""), "请给出结论。")
        self.assertEqual(self.skills.render_prompt(template, ""), "主题：；再强调一次 。")


class SkillsCommandTests(SkillsCase):
    """``/skills`` ``/prompts`` 的输出契约。"""

    def test_skills_lists_name_source_and_description(self) -> None:
        """P1 #9：输出含技能名、来源标签与描述。"""
        self.write_skill("demo", description="演示技能")
        self.write_skill("user-only", source="user", description="用户技能")

        output = self.commands.dispatch_command("/skills")

        self.assertIn("可用技能（2 个）", output)
        self.assertIn("demo", output)
        self.assertIn("[项目]", output)
        self.assertIn("演示技能", output)
        self.assertIn("user-only", output)
        self.assertIn("[用户]", output)
        self.assertIn("/skill:", output)
        self.assertNotIn("Traceback", output)

    def test_skills_reports_conflict_warning(self) -> None:
        """P1 #9：同名冲突在 /skills 里以警告形式展示。"""
        self.write_skill("demo", description="项目版本")
        self.write_skill("demo", description="用户版本", source="user")

        output = self.commands.dispatch_command("/skills")

        self.assertIn("警告（1 条）", output)
        self.assertIn("项目优先", output)

    def test_skills_empty_state_is_readable(self) -> None:
        """P1 #9：没有技能时给出放置方式提示。"""
        output = self.commands.dispatch_command("/skills")

        self.assertIn("当前没有可用技能", output)
        self.assertIn("SKILL.md", output)

    def test_prompts_lists_name_source_and_description(self) -> None:
        """P1 #10：输出 ``/模板名``、来源与描述。"""
        self.write_prompt("writing", "正文", description="写作模板")

        output = self.commands.dispatch_command("/prompts")

        self.assertIn("提示词模板（1 个）", output)
        self.assertIn("/writing", output)
        self.assertIn("[项目]", output)
        self.assertIn("写作模板", output)
        self.assertIn("$ARGUMENTS", output)

    def test_prompts_empty_state_is_readable(self) -> None:
        """P1 #10：没有模板时给出放置方式提示。"""
        output = self.commands.dispatch_command("/prompts")

        self.assertIn("当前没有提示词模板", output)
        self.assertIn("prompts", output)


class OneShotSkillTests(SkillsCase):
    """``/skill:<名称>`` 一次性注入与清空。"""

    def test_stage_skill_and_inject_once(self) -> None:
        """P1 #9：``/skill:<名>`` 安排注入，本轮系统提示带上正文，下一行输入清空。"""
        self.write_skill("demo", "步骤一\n步骤二", description="演示技能")

        output = self.commands.dispatch_command("/skill:demo")

        self.assertIn("已加载技能 demo", output)
        self.assertIn("演示技能", output)
        self.assertEqual(self.skills.pending_skill_name(), "demo")

        additions = self.skills.prompt_additions()
        self.assertIn("[可用技能]", additions)
        self.assertIn("- demo：演示技能", additions)
        self.assertIn("[已加载技能 demo]", additions)
        self.assertIn("步骤一", additions)
        # 已取用但尚未清空：等下一行输入才结算。
        self.assertEqual(self.skills.pending_skill_name(), "demo")

        # 模拟 REPL 读下一行：parse_command 会先结算上一轮的一次性技能。
        self.commands.parse_command("/help")

        self.assertIsNone(self.skills.pending_skill_name(), "下一行输入后技能未清空")
        again = self.skills.prompt_additions()
        self.assertNotIn("[已加载技能 demo]", again)
        self.assertNotIn("步骤一", again)

    def test_staged_skill_is_not_cleared_before_use(self) -> None:
        """P1 #9：只安排未使用的一次性技能不会在下一行输入时丢失。"""
        self.write_skill("demo", "正文")

        self.commands.dispatch_command("/skill:demo")
        self.commands.parse_command("/help")

        self.assertEqual(
            self.skills.pending_skill_name(), "demo", "尚未注入的技能被提前清空"
        )

    def test_unknown_skill_is_readable(self) -> None:
        """P1 #9：未找到技能时给可读提示，不改变注入状态。"""
        output = self.commands.dispatch_command("/skill:no-such-skill")

        self.assertIn("未找到技能", output)
        self.assertIsNone(self.skills.pending_skill_name())

    def test_empty_skill_name_shows_usage(self) -> None:
        """P1 #9：``/skill:`` 缺名称时给用法。"""
        output = self.commands.dispatch_command("/skill:")

        self.assertIn("用法", output)


class PromptCommandTests(SkillsCase):
    """模板命令：``/<模板名> 参数`` 走内核一轮。"""

    def test_template_command_passes_rendered_text_to_kernel(self) -> None:
        """P1 #10：``$ARGUMENTS`` 替换后作为本轮用户输入交给内核。"""
        self.write_prompt("writing", "请写一段关于 $ARGUMENTS 的文字。")

        with patch("agent.graph.run_agent", return_value="模板回复") as fake:
            output = self.commands.dispatch_command("/writing 小猫")

        self.assertEqual(output, "模板回复")
        fake.assert_called_once_with("请写一段关于 小猫 的文字。")

    def test_template_without_placeholder_appends_arguments(self) -> None:
        """P1 #10：没有 ``$ARGUMENTS`` 时参数追加到末尾。"""
        self.write_prompt("summary", "请给出结论。", description="总结")

        with patch("agent.graph.run_agent", return_value="好的") as fake:
            self.commands.dispatch_command("/summary 重点看第二节")

        fake.assert_called_once_with("请给出结论。\n\n重点看第二节")

    def test_builtin_command_wins_over_same_named_template(self) -> None:
        """P1 #10：内置命令优先，模板文件不能盖掉 /help 等。"""
        self.write_prompt("help", "这是模板正文")

        output = self.commands.dispatch_command("/help")

        self.assertIn("可用命令", output)
        self.assertNotIn("这是模板正文", output)


class SystemPromptInjectionTests(SkillsCase):
    """技能提示与内核系统提示的接线。"""

    def test_prompt_additions_empty_without_skills(self) -> None:
        """P1 #9：没有技能时不产生任何附加段。"""
        self.assertEqual(self.skills.prompt_additions(), "")

    def test_prompt_additions_lists_available_skills(self) -> None:
        """P1 #9：有技能时给出 ``[可用技能]`` 段（名称 + 描述）。"""
        self.write_skill("demo", description="演示技能")

        additions = self.skills.prompt_additions()

        self.assertTrue(additions.startswith("[可用技能]"), additions)
        self.assertIn("- demo：演示技能", additions)
        # W1：模型可自主加载（load_skill），用户也可手动 /skill:<名称> 加载。
        self.assertIn("load_skill", additions)
        self.assertIn("name=<技能名>", additions)
        self.assertIn("/skill:<名称>", additions)

    def test_system_prompt_contains_skills_block(self) -> None:
        """P1 #9：内核系统提示末尾带上技能段。"""
        graph = require_module(self, "agent.graph")
        self.write_skill("demo", description="演示技能")
        self.skills.install_system_prompt_hook()

        prompt = graph._build_system_prompt({}, [], [])

        self.assertIn("[可用技能]", prompt)
        self.assertIn("demo", prompt)

    def test_hook_install_is_idempotent_and_uninstallable(self) -> None:
        """P1 #9：钩子重复安装返回 False，卸载后可恢复原函数。"""
        graph = require_module(self, "agent.graph")
        self.skills.install_system_prompt_hook()

        self.assertIs(self.skills.install_system_prompt_hook(), False, "钩子被重复安装")

        try:
            self.assertTrue(self.skills.uninstall_system_prompt_hook())
            self.assertFalse(
                getattr(graph._build_system_prompt, "__skills_prompt_hook__", False),
                "卸载后钩子标记仍在",
            )
            self.write_skill("demo", description="演示技能")
            self.assertNotIn("[可用技能]", graph._build_system_prompt({}, [], []))
            self.assertFalse(self.skills.uninstall_system_prompt_hook(), "重复卸载未返回 False")
        finally:
            self.skills.install_system_prompt_hook()


if __name__ == "__main__":
    unittest.main()
