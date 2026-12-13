from __future__ import annotations

import unittest

from agent import graph


class PromptQualityTests(unittest.TestCase):
    def test_prompt_requires_steps_and_verification(self) -> None:
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("多步骤任务", prompt)
        self.assertIn("核对关键事实", prompt)
        self.assertIn("工具失败", prompt)
        self.assertIn("不编造成功结果", prompt)

    def test_simple_qa_stays_concise(self) -> None:
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("简单问答保持简洁", prompt)

    def test_prompt_finishes_instead_of_asking_by_default(self) -> None:
        """任务大或遇岔路时默认自己决定并做完；只有三类情况才提问。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("执行原则", prompt)
        self.assertIn("不要中途停下来征求意见", prompt)
        self.assertIn("遇到岔路，自己选一个合理方案", prompt)
        self.assertIn("不要问「你要 A 还是 B」", prompt)
        self.assertIn("先做能做的部分", prompt)
        self.assertIn("操作不可逆且有破坏性", prompt)
        self.assertIn("缺少只有用户才知道的关键信息", prompt)
        self.assertIn("两条路的后果差别很大且都不可逆", prompt)
        # 位置：任务处理要求之后、工具/技能说明之前。
        self.assertLess(prompt.index("任务处理要求"), prompt.index("执行原则"))
        self.assertLess(prompt.index("执行原则"), prompt.index("工具名以本会话工具清单为准"))
        self.assertLess(prompt.index("执行原则"), prompt.index("如果系统提示末尾列出了可用技能"))

    def test_multi_step_tasks_start_with_a_numbered_plan(self) -> None:
        """B3：4 步以上的任务先列编号计划，逐条执行并逐条报告。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("如果一件事需要 4 步以上", prompt)
        self.assertIn("先用一句话说明目标", prompt)
        self.assertIn("再列编号计划（1. 2. 3.）", prompt)
        self.assertIn("每完成一条用一句话说明结果再进下一条", prompt)
        self.assertIn("不要一次把计划执行完再一次性汇报", prompt)
        self.assertIn("第一条回复必须先给出编号计划", prompt)
        self.assertIn("列计划不是征求同意", prompt)
        self.assertIn("简单问答不需要列计划", prompt)
        # 位置：任务处理要求之后、执行原则之前。
        self.assertLess(prompt.index("任务处理要求"), prompt.index("如果一件事需要 4 步以上"))
        self.assertLess(
            prompt.index("如果一件事需要 4 步以上"), prompt.index("执行原则")
        )

    def test_large_tasks_must_write_plan_md_as_first_tool(self) -> None:
        """B4 硬约束：大任务第一个工具调用必须是 write_file plan.md。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("第一个工具调用必须是 write_file 写 plan.md", prompt)
        self.assertIn("不要先 list_dir/grep/read", prompt)
        self.assertIn("任务目标一句话", prompt)
        self.assertIn("分批方案（每批 3-6 个文件/步骤", prompt)
        self.assertIn("预计批次数", prompt)
        self.assertIn("写完 plan.md 之后才允许开始读文件或跑命令", prompt)
        self.assertIn("在 plan.md 里勾掉该批", prompt)
        self.assertIn("追加一句阶段结论", prompt)

    def test_large_tasks_require_scale_assessment_and_batches(self) -> None:
        """B4：大任务先自评规模、声明分批方案，并按批给出阶段结论。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("任务规模自评", prompt)
        self.assertIn("超过 8 步", prompt)
        self.assertIn("超过 5 个文件", prompt)
        self.assertIn("超过 2 万字符", prompt)
        self.assertIn("先声明拆解方案再动手", prompt)
        self.assertIn("我分 3 批", prompt)
        self.assertIn("分批收敛", prompt)
        self.assertIn("每一批做完必须给一句阶段结论", prompt)
        self.assertIn("信息已经足够写报告", prompt)
        self.assertIn("就停止继续读，直接产出", prompt)
        self.assertIn("子代理的正确用法", prompt)
        self.assertIn("只读的、可以并行的小调研", prompt)
        self.assertIn("必须自己抽查一遍再采用", prompt)
        self.assertIn("不能直接汇总", prompt)
        self.assertIn("每批最多 5-6 个文件", prompt)
        self.assertIn("禁止一次读取超过 5 个文件", prompt)
        self.assertIn("最多 3 批", prompt)
        self.assertIn("第 3 批结束必须写报告", prompt)
        self.assertIn("禁止无限追加读取", prompt)
        self.assertIn("立即停止读取并写文件", prompt)
        # 位置：任务处理要求之后、执行原则之前。
        self.assertLess(prompt.index("任务处理要求"), prompt.index("任务规模自评"))
        self.assertLess(prompt.index("任务规模自评"), prompt.index("执行原则"))

    def test_pending_todos_require_in_order_completion(self) -> None:
        """B3：已有待办时按待办顺序执行，并逐条 complete_todo。"""
        prompt = graph._build_system_prompt(
            {},
            [
                {"id": 1, "text": "读文件", "status": "pending"},
                {"id": 2, "text": "写总结", "status": "pending"},
            ],
            [],
        )
        self.assertIn("当前待办（共 2 条）", prompt)
        self.assertIn("按上述顺序逐条执行", prompt)
        self.assertIn("complete_todo", prompt)

    def test_prompt_requires_research_citations_and_fact_separation(self) -> None:
        """B09：联网调研必须引用实际抓取到的来源 URL，并区分事实与推断。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("来源 URL", prompt)
        self.assertIn("未实际抓取", prompt)
        self.assertIn("已验证事实", prompt)
        self.assertIn("推断", prompt)
        self.assertIn("不得编造", prompt)


class PermissionModePromptTests(unittest.TestCase):
    """系统提示必须声明本轮权限模式：模型无法从工具结果推断它。"""

    def _prompt(self, mode: str | None) -> str:
        return graph._build_system_prompt({}, [], [], permission_mode=mode)

    def test_each_mode_is_stated_explicitly(self) -> None:
        cases = {
            "readonly": ("只读（readonly）", "一律被拒绝"),
            "ask": ("询问（ask）", "needs_confirmation"),
            "auto": ("自动（auto）", "不需要逐次确认"),
        }
        for mode, (label, detail) in cases.items():
            with self.subTest(mode=mode):
                prompt = self._prompt(mode)
                self.assertIn("当前权限模式", prompt)
                self.assertIn(label, prompt)
                self.assertIn(detail, prompt)

    def test_modes_are_mutually_exclusive_in_prompt(self) -> None:
        auto_prompt = self._prompt("auto")
        self.assertNotIn("询问（ask）", auto_prompt)
        self.assertNotIn("只读（readonly）", auto_prompt)

    def test_turn_context_mode_wins(self) -> None:
        """daemon 的 per-turn 权限必须进提示，而不是回退进程默认值。"""
        class Context:
            permission_mode = "auto"

        messages = graph._build_messages(
            {"preferences": {}, "todos": [], "facts": [], "history": [],
             "user_input": "hi", "context": Context()}
        )
        self.assertIn("自动（auto）", messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
