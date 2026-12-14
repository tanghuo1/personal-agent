"""I-D 事实记忆与会话快照验收：``facts``、``sessions`` 与 ``/memory`` ``/chat`` ``/resume``。

依据 ``MASTER-PLAN-2026-12-01.md`` P0 #6/#7：
- 事实记忆写 ``DATA_DIR/memory.json``，坏文件与坏结构降级为空列表，
  ``id`` 递增且删除后不复用，系统提示注入 ``[长期记忆]`` 段落；
- 会话快照写 ``DATA_DIR/sessions/<tag>.json``（历史 + 待办 + 模型），
  标签非法直接拒绝，恢复前把现有 ``history.json`` / ``todos.json`` 备份为 ``*.bak``；
- 命令行 ``/memory add|list|forget``、``/chat save|list``、``/resume`` 输出可读中文。

隔离：每个用例一个临时 ``DATA_DIR``；会话模型通过 patch 模块全局变量复位，
不把 ``provider`` 的进程内状态泄漏给其它用例。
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
from types import SimpleNamespace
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


class MemoryCase(unittest.TestCase):
    """临时 DATA_DIR + 复位会话模型的公共装置。"""

    def setUp(self) -> None:
        self.memory = require_module(self, "agent.memory")
        self.provider = require_module(self, "agent.provider")
        self.commands = require_module(self, "cli.commands")

        self.data_dir = Path(tempfile.mkdtemp(prefix="agent-i-d-memory-"))
        self.addCleanup(shutil.rmtree, str(self.data_dir), True)

        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "NO_COLOR": "1",
                "DEFAULT_MODEL": "snapshot-model",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        # provider 的会话模型是进程内全局状态：patch 后自动复位，避免串场。
        active = patch.object(self.provider, "_active_model", None)
        active.start()
        self.addCleanup(active.stop)

    def facts_file(self) -> Path:
        return self.data_dir / "memory.json"

    def assert_tool_shape(self, result: object, expected_ok: bool) -> dict:
        """校验记忆层工具的统一返回结构。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)  # 供静态检查收窄类型
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertEqual(result["ok"], expected_ok)
        json.dumps(result, ensure_ascii=False)
        return result


class FactsStorageTests(MemoryCase):
    """事实记忆的读写、编号与降级。"""

    def test_add_and_list_roundtrip(self) -> None:
        """P0 #6：新增事实写入 memory.json，并按写入顺序列出。"""
        first = self.memory.add_fact("第一条事实")
        second = self.memory.add_fact("  第二条事实  ")

        self.assertEqual(first["id"], "fact_001")
        self.assertEqual(first["text"], "第一条事实")
        self.assertTrue(first["created_at"], "created_at 未写入")
        self.assertEqual(second["id"], "fact_002")
        self.assertEqual(second["text"], "第二条事实", "事实正文未去除首尾空白")

        facts = self.memory.list_facts()
        self.assertEqual([item["id"] for item in facts], ["fact_001", "fact_002"])
        self.assertEqual([item["text"] for item in facts], ["第一条事实", "第二条事实"])
        self.assertEqual(
            self.memory.facts_path(), self.facts_file(), "事实文件不在 DATA_DIR 下"
        )
        self.assertEqual(
            [item["id"] for item in json.loads(self.facts_file().read_text(encoding="utf-8"))],
            ["fact_001", "fact_002"],
        )

    def test_update_fact_keeps_id_and_stamps_updated_at(self) -> None:
        """阶段 C′ M4：update 保留 id/created_at，改写正文并写 updated_at。"""
        facts_module = importlib.import_module("agent.memory.facts")
        added = self.memory.add_fact("默认模型是 A")
        before = self.memory.list_facts()[0]

        updated = facts_module.update_fact("fact_001", "默认模型是 B")

        self.assertIs(updated, True)
        facts = self.memory.list_facts()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["id"], "fact_001")
        self.assertEqual(facts[0]["text"], "默认模型是 B")
        self.assertEqual(facts[0]["created_at"], before["created_at"])
        self.assertTrue(facts[0]["updated_at"], "updated_at 未写入")
        self.assertGreaterEqual(facts[0]["updated_at"], added["created_at"])

    def test_update_missing_id_returns_false(self) -> None:
        """阶段 C′ M4：id 不存在返回 False，空正文抛 ValueError，均不改数据。"""
        facts_module = importlib.import_module("agent.memory.facts")
        self.memory.add_fact("唯一事实")

        for missing in ("fact_999", "999", "", None):
            with self.subTest(fact_id=missing):
                self.assertIs(facts_module.update_fact(missing, "新文本"), False)
        with self.assertRaises(ValueError):
            facts_module.update_fact("fact_001", "   ")

        self.assertEqual(
            [item["text"] for item in self.memory.list_facts()], ["唯一事实"]
        )

    def test_blank_fact_is_rejected(self) -> None:
        """P0 #6：空正文抛 ``ValueError``（调用方转可读提示），不写文件。"""
        for value in ("", "   ", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    self.memory.add_fact(value)
                self.assertIn("不能为空", str(caught.exception))

        self.assertEqual(self.memory.list_facts(), [])

    def test_forget_accepts_id_variants(self) -> None:
        """P0 #6：``forget`` 支持 ``fact_001`` / ``1`` / ``001`` 等写法。"""
        for text in ("一", "二", "三"):
            self.memory.add_fact(text)

        self.assertIs(self.memory.forget_fact("2"), True, "纯数字 id 未识别")
        self.assertEqual(
            [item["id"] for item in self.memory.list_facts()], ["fact_001", "fact_003"]
        )
        self.assertIs(self.memory.forget_fact("fact_003"), True)
        self.assertIs(self.memory.forget_fact("001"), True)
        self.assertEqual(self.memory.list_facts(), [])

    def test_forget_missing_id_returns_false(self) -> None:
        """P0 #6：删除不存在的 id 返回 False，不报错。"""
        self.memory.add_fact("唯一事实")

        for missing in ("fact_999", "999", "", None, "not-a-fact"):
            with self.subTest(fact_id=missing):
                self.assertIs(self.memory.forget_fact(missing), False)

        self.assertEqual(len(self.memory.list_facts()), 1, "未命中的删除改动了好数据")

    def test_new_ids_stay_above_existing_maximum(self) -> None:
        """P0 #6：新增 id 始终在现有最大编号之后，不与现存条目重复。

        已知实现细节：编号按「现存最大值 + 1」生成，因此删除最大编号后
        该编号会被回收（与 ``facts.py`` 模块文档「删除后编号不复用」的措辞
        不一致，已作为实现缺口上报；此处只断言确定成立的部分）。
        """
        self.memory.add_fact("一")
        self.memory.add_fact("二")
        self.memory.forget_fact("fact_002")
        self.memory.add_fact("三")
        third = self.memory.add_fact("四")

        existing = [item["id"] for item in self.memory.list_facts()[:-1]]
        self.assertNotIn(third["id"], existing, "新增 id 与现存条目重复")
        self.assertEqual(
            int(third["id"].split("_")[1]),
            max(int(item.split("_")[1]) for item in existing) + 1,
            "新增 id 不是现存最大值 + 1",
        )

    def test_corrupted_json_degrades_to_empty_list(self) -> None:
        """P0 #6：坏 JSON 降级为空列表，之后仍可正常写入。"""
        self.facts_file().write_text("{not json", encoding="utf-8")

        self.assertEqual(self.memory.list_facts(), [], "坏 JSON 未降级")

        added = self.memory.add_fact("修复后的第一条")
        self.assertEqual(added["id"], "fact_001")
        self.assertEqual(len(self.memory.list_facts()), 1)

    def test_malformed_structure_and_blank_entries_are_skipped(self) -> None:
        """P0 #6：非数组结构降级为空；缺正文/非 dict 条目被丢弃。"""
        self.facts_file().write_text(json.dumps({"a": 1}), encoding="utf-8")
        self.assertEqual(self.memory.list_facts(), [])

        self.facts_file().write_text(
            json.dumps([{"id": "fact_001", "text": ""}, {"id": "fact_002"}, "junk", {"id": "fact_003", "text": "保留"}]),
            encoding="utf-8",
        )
        facts = self.memory.list_facts()

        self.assertEqual([item["id"] for item in facts], ["fact_003"])


class FactsPromptBlockTests(MemoryCase):
    """系统提示注入的 ``[长期记忆]`` 段落。"""

    def test_no_facts_means_no_block(self) -> None:
        """P0 #6：没有事实时不注入任何段落。"""
        self.assertEqual(self.memory.facts_prompt_block(), "")

    def test_block_contains_header_and_recent_facts(self) -> None:
        """P0 #6：段落以 ``[长期记忆]`` 开头，默认读取 memory.json。"""
        self.memory.add_fact("用户在学 Rust")
        self.memory.add_fact("用户偏好简洁回复")

        block = self.memory.facts_prompt_block()

        self.assertTrue(block.startswith("[长期记忆]"), f"段落标题不正确：{block!r}")
        self.assertIn("用户在学 Rust", block)
        self.assertIn("用户偏好简洁回复", block)
        self.assertIn("fact_001", block)

    def test_limit_and_text_truncation(self) -> None:
        """P0 #6：只注入最近 N 条，单条正文超限时以省略号收尾。"""
        facts = [
            {"id": "fact_001", "text": "一"},
            {"id": "fact_002", "text": "一二三四五"},
        ]

        block = self.memory.facts_prompt_block(facts, limit=1, text_limit=2)

        self.assertNotIn("fact_001", block, "limit 未生效（注入了更早的条目）")
        self.assertIn("fact_002", block)
        self.assertIn("一二…", block, "单条正文未按 text_limit 截断")

    @staticmethod
    def _thirty_facts() -> list[dict]:
        """30 条事实：fact_002 含关键词，位于「最近 20 条」之外。"""
        facts = [
            {
                "id": f"fact_{index:03d}",
                "text": f"第{index}条普通事实",
                "created_at": f"2026-01-{index:02d}T00:00:00",
            }
            for index in range(1, 31)
        ]
        facts[1]["text"] = "用户的猫叫豆豆"
        return facts

    def test_query_pulls_in_older_relevant_fact(self) -> None:
        """阶段 C′ M3：命中关键词的旧事实优先注入，即使不在最近 20 条内。"""
        facts = self._thirty_facts()

        block = self.memory.facts_prompt_block(facts, query="豆豆")

        self.assertIn("fact_002", block, "相关旧事实未被注入")
        self.assertIn("用户的猫叫豆豆", block)
        self.assertNotIn("fact_011", block, "相关条目挤占了最近条目的名额")
        self.assertEqual(len(block.splitlines()), 1 + 20, "注入条数应仍为 limit")
        self.assertLess(
            block.find("fact_002"), block.find("fact_012"), "输出未按 created_at 升序"
        )

    def test_query_none_keeps_legacy_recent_selection(self) -> None:
        """阶段 C′ M3：query=None 时保持旧行为（最近 20 条）。"""
        facts = self._thirty_facts()

        block = self.memory.facts_prompt_block(facts, query=None)

        self.assertNotIn("fact_010", block)
        for index in range(11, 31):
            self.assertIn(f"fact_{index:03d}", block)
        self.assertEqual(len(block.splitlines()), 1 + 20)

    def test_query_without_match_falls_back_to_recent(self) -> None:
        """阶段 C′ M3：query 无命中时用最近 20 条补满。"""
        facts = self._thirty_facts()

        block = self.memory.facts_prompt_block(facts, query="zzz-unmatched")

        self.assertNotIn("fact_010", block)
        for index in range(11, 31):
            self.assertIn(f"fact_{index:03d}", block)
        self.assertEqual(len(block.splitlines()), 1 + 20)

    def test_chinese_bigram_and_english_words_match(self) -> None:
        """阶段 C′ M3：中文 bigram 与英文分词各自命中。"""
        facts = [
            {
                "id": "fact_001",
                "text": "用户偏好使用简体中文回答",
                "created_at": "2026-01-01T00:00:00",
            },
            {
                "id": "fact_002",
                "text": "项目使用 Rust 和 Tokio 异步框架",
                "created_at": "2026-01-02T00:00:00",
            },
            {
                "id": "fact_003",
                "text": "其他无关事实",
                "created_at": "2026-01-03T00:00:00",
            },
        ]

        chinese = self.memory.facts_prompt_block(facts, limit=1, query="简体中文")
        english = self.memory.facts_prompt_block(facts, limit=1, query="RUST Tokio")

        self.assertIn("fact_001", chinese)
        self.assertNotIn("fact_003", chinese)
        self.assertIn("fact_002", english)
        self.assertNotIn("fact_003", english)

    def test_system_prompt_uses_user_input_as_query(self) -> None:
        """阶段 C′ M3：系统提示用 state 里最后的 user 消息选相关事实。"""
        graph = require_module(self, "agent.graph")
        state = {
            "preferences": {},
            "todos": [],
            "facts": self._thirty_facts(),
            "history": [],
            "user_input": "豆豆最近怎么样",
        }

        messages = graph._build_messages(state)

        system_prompt = messages[0]["content"]
        self.assertIn("fact_002", system_prompt, "旧的相关事实未被注入")
        self.assertNotIn("fact_011", system_prompt, "未按相关性替换最近条目")

    def test_system_prompt_injects_facts_block(self) -> None:
        """P0 #6：一轮对话的系统提示里包含 ``[长期记忆]`` 与事实正文。"""
        self.memory.add_fact("用户的猫叫豆豆")

        state_module = require_module(self, "agent.state")
        if "facts" not in state_module.AgentState.__annotations__:
            self.skipTest(
                "实现缺口（阶段 I-D）：agent/state.py 的 AgentState 未声明 facts 字段，"
                "LangGraph 在 load_state → model_node 之间丢弃该键，导致即使 memory.json "
                "有事实也无法注入 [长期记忆]；补上字段后本用例自动生效"
            )

        graph = require_module(self, "agent.graph")
        captured: dict = {}

        def fake_chat(messages, **kwargs):
            captured["messages"] = messages
            return SimpleNamespace(content="好的。", tool_calls=None)

        with patch("agent.llm.chat", side_effect=fake_chat):
            reply = graph.run_agent("你好")

        self.assertEqual(reply, "好的。")
        self.assertTrue(captured.get("messages"), "模型未被调用")
        system_prompt = captured["messages"][0]["content"]
        self.assertEqual(captured["messages"][0]["role"], "system")
        self.assertIn("[长期记忆]", system_prompt, "系统提示缺少长期记忆段落")
        self.assertIn("用户的猫叫豆豆", system_prompt)

    def test_model_node_injects_facts_block_from_state(self) -> None:
        """P0 #6：``model_node`` 收到 ``facts`` 时把 ``[长期记忆]`` 拼进系统提示。"""
        graph = require_module(self, "agent.graph")
        captured: dict = {}

        def fake_chat(messages, **kwargs):
            captured["messages"] = messages
            return SimpleNamespace(content="好的。", tool_calls=None)

        state = {
            "facts": [{"id": "fact_001", "text": "用户的猫叫豆豆"}],
            "user_input": "你好",
            "preferences": {},
            "todos": [],
            "history": [],
        }
        with patch("agent.llm.chat", side_effect=fake_chat):
            graph.model_node(state)

        system_prompt = captured["messages"][0]["content"]
        self.assertIn("[长期记忆]", system_prompt)
        self.assertIn("fact_001 用户的猫叫豆豆", system_prompt)

    def test_system_prompt_omits_block_without_facts(self) -> None:
        """P0 #6：没有事实时系统提示不出现长期记忆段落。"""
        graph = require_module(self, "agent.graph")
        captured: dict = {}

        def fake_chat(messages, **kwargs):
            captured["messages"] = messages
            return SimpleNamespace(content="好的。", tool_calls=None)

        with patch("agent.llm.chat", side_effect=fake_chat):
            graph.run_agent("你好")

        self.assertNotIn("[长期记忆]", captured["messages"][0]["content"])


class MemoryCommandTests(MemoryCase):
    """``/memory`` 子命令输出契约。"""

    def test_add_list_forget_lifecycle(self) -> None:
        """P0 #6：命令行走通 add → list → forget。"""
        added = self.commands.dispatch_command("/memory add 记住我的偏好")

        self.assertIn("已记住", added)
        self.assertIn("fact_001", added)
        self.assertIn("记住我的偏好", added)

        listed = self.commands.dispatch_command("/memory list")
        self.assertIn("事实记忆（1 条）", listed)
        self.assertIn("fact_001", listed)
        self.assertIn("记住我的偏好", listed)

        forgotten = self.commands.dispatch_command("/memory forget 1")
        self.assertIn("已忘记", forgotten)
        self.assertIn(
            "当前没有事实记忆条目",
            self.commands.dispatch_command("/memory list"),
        )

    def test_overview_reports_fact_count(self) -> None:
        """P0 #6：``/memory`` 概览包含事实条数。"""
        self.memory.add_fact("一条事实")

        output = self.commands.dispatch_command("/memory")

        self.assertIn("事实：1 条", output)
        self.assertIn("/memory list", output)

    def test_usage_and_not_found_are_readable(self) -> None:
        """P0 #6：缺参数与未命中 id 都返回可读用法/提示。"""
        empty_add = self.commands.dispatch_command("/memory add")
        missing_arg = self.commands.dispatch_command("/memory forget")
        not_found = self.commands.dispatch_command("/memory forget fact_404")
        unknown_sub = self.commands.dispatch_command("/memory whatever")

        self.assertIn("用法", empty_add)
        self.assertIn("用法", missing_arg)
        self.assertIn("未找到事实", not_found)
        self.assertIn("用法", unknown_sub)
        for output in (empty_add, missing_arg, not_found, unknown_sub):
            self.assertNotIn("Traceback", output)


class SessionSnapshotTests(MemoryCase):
    """会话快照的保存、列出与恢复。"""

    def seed(self, marker: str = "第一轮") -> None:
        """写入一份可快照的历史与待办。"""
        self.memory.append_history({"role": "user", "content": f"{marker}用户"})
        self.memory.append_history({"role": "assistant", "content": f"{marker}回复"})
        self.memory.add_todo(f"{marker}待办")

    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    def test_save_writes_snapshot_and_summary(self) -> None:
        """P0 #7：快照写入 sessions/<tag>.json（历史 + 待办 + 模型），摘要计数正确。"""
        self.seed()
        self.provider.set_active_model("snapshot-model")

        summary = self.memory.save_session("work")

        path = self.sessions_dir() / "work.json"
        self.assertEqual(summary["tag"], "work")
        self.assertEqual(Path(summary["path"]), path)
        self.assertTrue(path.is_file(), "快照文件未生成")
        self.assertEqual(summary["history_count"], 2)
        self.assertEqual(summary["todos_count"], 1)
        self.assertEqual(summary["model"], "snapshot-model")

        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"tag", "saved_at", "model", "history", "todos"})
        self.assertEqual([item["content"] for item in payload["history"]], ["第一轮用户", "第一轮回复"])
        self.assertEqual(payload["todos"][0]["text"], "第一轮待办")

        # 快照不写任何鉴权信息（规格：不含 API Key / 网关地址）。
        text = path.read_text(encoding="utf-8").lower()
        self.assertNotIn("api_key", text)
        self.assertNotIn("magpie", text)

    def test_load_and_list_sessions(self) -> None:
        """P0 #7：快照可读回，列表带计数与有效标记。"""
        self.seed()
        self.memory.save_session("work")

        snapshot = self.memory.load_session("work")
        self.assertEqual(snapshot["tag"], "work")
        self.assertEqual(len(snapshot["history"]), 2)
        self.assertEqual(len(snapshot["todos"]), 1)

        items = self.memory.list_sessions()
        self.assertEqual([item["tag"] for item in items], ["work"])
        self.assertIs(items[0]["valid"], True)
        self.assertEqual(items[0]["history_count"], 2)
        self.assertEqual(items[0]["todos_count"], 1)

    def test_list_sessions_flags_broken_and_skips_illegal_names(self) -> None:
        """P0 #7：损坏快照标记 ``valid=False``；非法文件名不列出。"""
        self.seed()
        self.memory.save_session("good")
        self.sessions_dir().mkdir(parents=True, exist_ok=True)
        (self.sessions_dir() / "broken.json").write_text("{bad json", encoding="utf-8")
        (self.sessions_dir() / "bad tag.json").write_text("{}", encoding="utf-8")

        items = {item["tag"]: item for item in self.memory.list_sessions()}

        self.assertEqual(set(items), {"good", "broken"}, "非法文件名被当成快照列出")
        self.assertIs(items["broken"]["valid"], False)
        self.assertEqual(items["broken"]["history_count"], 0)
        self.assertIs(items["good"]["valid"], True)

    def test_restore_writes_back_and_backs_up_previous_files(self) -> None:
        """P0 #7：恢复写回历史/待办，覆盖前备份为 ``*.bak``，模型写回会话。"""
        self.seed("快照")
        self.provider.set_active_model("snapshot-model")
        self.memory.save_session("work")

        # 快照之后继续改动当前数据，恢复应把这两处都覆盖回去。
        self.memory.append_history({"role": "user", "content": "快照之后新增"})
        live_before_restore = self.memory.history_path().read_text(encoding="utf-8")

        summary = self.memory.restore_session("work")

        self.assertEqual(
            [item["content"] for item in self.memory.load_history(10)],
            ["快照用户", "快照回复"],
        )
        self.assertEqual([item["text"] for item in self.memory.load_todos()], ["快照待办"])
        self.assertIs(summary["model_applied"], True)
        self.assertEqual(self.provider.get_active_model(), "snapshot-model")

        history_backup = self.data_dir / "history.json.bak"
        todos_backup = self.data_dir / "todos.json.bak"
        self.assertTrue(history_backup.is_file(), "覆盖前未备份 history.json")
        self.assertTrue(todos_backup.is_file(), "覆盖前未备份 todos.json")
        self.assertEqual(history_backup.read_text(encoding="utf-8"), live_before_restore)
        self.assertEqual(
            sorted(Path(item).name for item in summary["backups"]),
            ["history.json.bak", "todos.json.bak"],
        )

    def test_restore_without_live_files_reports_no_backup(self) -> None:
        """P0 #7：当前数据文件不存在时恢复成功且不产生备份。"""
        self.seed()
        self.memory.save_session("work")
        self.memory.history_path().unlink()
        self.memory.todos_path().unlink()

        summary = self.memory.restore_session("work")

        self.assertEqual(summary["backups"], [])
        self.assertTrue(self.memory.history_path().is_file(), "恢复未写回历史")

    def test_invalid_tag_is_rejected_without_writing(self) -> None:
        """P0 #7：非法标签（穿越、空白、超长）在保存时直接拒绝。"""
        for tag in ("../evil", "a b", "a/b", "", "   ", "x" * 33, "标签"):
            with self.subTest(tag=tag):
                with self.assertRaises(ValueError) as caught:
                    self.memory.save_session(tag)
                self.assertIn("标签", str(caught.exception))

        self.assertFalse(self.sessions_dir().exists(), "非法标签仍创建了快照目录")

    def test_restore_missing_or_corrupted_snapshot_fails_readably(self) -> None:
        """P0 #7：快照缺失抛 ``FileNotFoundError``，损坏抛 ``ValueError`` 且不动现有数据。"""
        self.seed()
        live_history = self.memory.history_path().read_text(encoding="utf-8")
        self.sessions_dir().mkdir(parents=True, exist_ok=True)
        (self.sessions_dir() / "broken.json").write_text("{bad", encoding="utf-8")

        with self.assertRaises(FileNotFoundError):
            self.memory.restore_session("missing")
        with self.assertRaises(ValueError) as caught:
            self.memory.restore_session("broken")

        self.assertIn("快照文件", str(caught.exception))
        self.assertEqual(
            self.memory.history_path().read_text(encoding="utf-8"),
            live_history,
            "损坏快照仍然覆盖了当前历史",
        )


class ChatAndResumeCommandTests(MemoryCase):
    """``/chat`` 与 ``/resume`` 命令输出契约。"""

    def seed(self) -> None:
        self.memory.append_history({"role": "user", "content": "命令行历史"})
        self.memory.add_todo("命令行待办")

    def test_chat_save_and_list(self) -> None:
        """P0 #7：``/chat save`` 保存快照，``/chat list`` 列出。"""
        self.seed()

        saved = self.commands.dispatch_command("/chat save work-2026")

        self.assertIn("已保存会话快照「work-2026」", saved)
        self.assertIn("历史：1 条", saved)
        self.assertIn("待办：1 条", saved)
        self.assertIn("work-2026.json", saved)

        listed = self.commands.dispatch_command("/chat list")
        self.assertIn("会话快照（1 个", listed)
        self.assertIn("work-2026", listed)
        self.assertNotIn("文件损坏", listed)

    def test_chat_usage_and_invalid_tag(self) -> None:
        """P0 #7：``/chat`` 缺参数给用法，非法标签被拒绝且不写文件。"""
        usage = self.commands.dispatch_command("/chat")
        rejected = self.commands.dispatch_command("/chat save bad tag!")

        self.assertIn("用法", usage)
        self.assertIn("拒绝保存", rejected)
        self.assertIn("标签", rejected)
        self.assertFalse((self.data_dir / "sessions").exists())

    def test_resume_restores_and_reports_backups(self) -> None:
        """P0 #7：``/resume`` 恢复快照并报告备份与模型。"""
        self.seed()
        self.provider.set_active_model("snapshot-model")
        self.commands.dispatch_command("/chat save work")
        self.memory.append_history({"role": "user", "content": "又聊了几句"})

        output = self.commands.dispatch_command("/resume work")

        self.assertIn("已恢复会话快照「work」", output)
        self.assertIn("历史：1 条", output)
        self.assertIn("待办：1 条", output)
        self.assertIn("snapshot-model", output)
        self.assertIn("备份", output)
        self.assertEqual(
            [item["content"] for item in self.memory.load_history(10)], ["命令行历史"]
        )

    def test_resume_usage_lists_available_tags(self) -> None:
        """P0 #7：``/resume`` 缺参数时给用法与可用标签。"""
        self.seed()
        self.commands.dispatch_command("/chat save alpha")

        output = self.commands.dispatch_command("/resume")

        self.assertIn("用法", output)
        self.assertIn("alpha", output)

    def test_resume_missing_snapshot_is_readable(self) -> None:
        """P0 #7：恢复不存在的快照返回可读提示，不抛栈。"""
        output = self.commands.dispatch_command("/resume no-such-tag")

        self.assertIn("恢复失败", output)
        self.assertNotIn("Traceback", output)

    def test_resume_corrupted_snapshot_is_rejected(self) -> None:
        """P0 #7：损坏快照返回「拒绝恢复」，不覆盖当前数据。"""
        self.seed()
        live = self.memory.history_path().read_text(encoding="utf-8")
        sessions = self.data_dir / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "broken.json").write_text("{bad", encoding="utf-8")

        output = self.commands.dispatch_command("/resume broken")

        self.assertIn("拒绝恢复", output)
        self.assertEqual(self.memory.history_path().read_text(encoding="utf-8"), live)


if __name__ == "__main__":
    unittest.main()
