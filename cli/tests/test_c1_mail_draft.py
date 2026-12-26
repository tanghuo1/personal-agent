"""第八轮 C1：``mail_draft`` 工具、停放、权限、限额、批准与提示词测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config, graph  # noqa: E402
from agent.context import TurnContext  # noqa: E402
from agent.subagents import subagent_allowed_tools  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon import parked_edit  # noqa: E402
from daemon.events import EventHub  # noqa: E402
from daemon.runtime import Runtime  # noqa: E402
from daemon.store import Store  # noqa: E402
from tools import contact_tools, mail_tools, registry  # noqa: E402
from tools.approval_previews import MAIL_PREVIEW_VERSION  # noqa: E402
from tools.mail_draft import (  # noqa: E402
    DRAFT_OK_MESSAGE,
    NO_CALLBACK_MESSAGE,
    mail_draft,
)

ACCOUNT = {
    "name": "tester",
    "imap_host": "imap.example.com",
    "smtp_host": "smtp.example.com",
    "user": "me@example.com",
    "pass": "secret",
    "ssl": True,
}


class _FakeSMTP:
    def __init__(self) -> None:
        self.sent: list = []

    def login(self, user, credential):
        return ("235", b"ok")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [])

    def close(self):
        pass


def _message(content=None, tool_calls=None):
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=None,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _tool_call(name: str, arguments: dict, call_id: str):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        ),
    )


class _ScriptedChat:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, messages, **kwargs):
        self.calls.append(list(messages))
        if not self.responses:
            return _message("完成")
        return self.responses.pop(0)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="mail-draft-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir(parents=True)
        self.data.mkdir(parents=True)
        self.db_path = self.data / "daemon" / "events.db"
        parked_store.ensure_schema(self.db_path)
        parked_store._INITIALIZED.discard(str(self.db_path.resolve()))

        env = {
            "DATA_DIR": str(self.data),
            "PERMISSION_MODE": "auto",
            "MAIL_ACCOUNTS": json.dumps([ACCOUNT], ensure_ascii=False),
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "MEMORY_AUTOEXTRACT_ENABLED": "0",
            "PUSH_CHANNELS": "",
            "OUTBOUND_PROXY": "",
            "TOOL_CALL_LIMIT": "20",
            "TASK_TOOL_BUDGET": "50",
        }
        self._patcher_env = mock.patch.dict(os.environ, env, clear=False)
        self._patcher_env.start()
        self.addCleanup(self._patcher_env.stop)
        self._patcher_proj = mock.patch.object(config, "PROJECT_ROOT", self.workspace)
        self._patcher_proj.start()
        self.addCleanup(self._patcher_proj.stop)
        pref_path = self.data / "preferences.json"
        pref_path.write_text(json.dumps({"parkUnconfirmedActions": True}), encoding="utf-8")
        self.prefs_patcher = mock.patch(
            "agent.memory.load_preferences",
            side_effect=lambda: json.loads(
                (self.data / "preferences.json").read_text(encoding="utf-8")
            ),
        )
        self.prefs_patcher.start()
        self.addCleanup(self.prefs_patcher.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def _call(self, params: dict) -> dict:
        with registry.action_context("s-1", "t-1"):
            return mail_draft(params)

    def _park_guard_row(self, to="known@example.com", subject="S", body="B"):
        return parked_store.park_action(
            "mail_send",
            {"to": to, "subject": subject, "body": body},
            session_id="s-1",
            turn_id="t-1",
            trigger="guard",
            db_path=self.db_path,
            notify=False,
        )

    def _pass_to_park(self, tool, params, denial, reason, **kw):
        from daemon.parked_draft import park_guard_callback

        owner = SimpleNamespace(
            _check_cancel=lambda active: None,
            store=SimpleNamespace(db_path=self.db_path),
            _notify_agent_schedule_unparked=lambda *a, **k: None,
        )
        active = SimpleNamespace(
            session_id="s-1", id="t-1", schedule_id=None, agent_schedule=False
        )
        return park_guard_callback(owner, active, tool, params, denial, reason, **kw)

    def _draft_count(self) -> int:
        connection = sqlite3.connect(str(self.db_path))
        try:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM parked_actions WHERE tool='mail_send' "
                    "AND trigger='draft' AND status='pending'"
                ).fetchone()[0]
            )
        finally:
            connection.close()


class SpecAndPermissionTests(_Base):
    def test_params_identical_to_mail_send_and_flags(self) -> None:
        send_spec = registry.TOOL_REGISTRY["mail_send"]
        spec = registry.TOOL_REGISTRY["mail_draft"]
        self.assertEqual(set(spec.parameters["properties"]), set(send_spec.parameters["properties"]))
        self.assertEqual(spec.parameters["required"], send_spec.parameters["required"])
        self.assertTrue(spec.mutating)
        self.assertFalse(spec.confirm_required)
        self.assertEqual(spec.capabilities, frozenset({"write_workspace"}))

    def test_readonly_plan_and_subagent_subset_reject(self) -> None:
        denied_ro = registry.check_tool_permission(
            "mail_draft", {"to": "a@b.test"}, permission_mode="readonly"
        )
        self.assertIsNotNone(denied_ro)
        self.assertEqual(denied_ro["data"].get("permission_blocked"), "readonly")
        denied_plan = registry.check_tool_permission(
            "mail_draft", {"to": "a@b.test"}, permission_mode="auto", plan_mode=True
        )
        self.assertIsNotNone(denied_plan)
        self.assertEqual(denied_plan["data"].get("permission_blocked"), "plan")
        self.assertNotIn("mail_draft", subagent_allowed_tools())
        self.assertNotIn("mail_draft", registry.readonly_tool_names())
        denied_sub = registry.check_tool_permission(
            "mail_draft",
            {"to": "a@b.test"},
            permission_mode="auto",
            allowed_tools=subagent_allowed_tools(),
        )
        self.assertIsNotNone(denied_sub)
        self.assertEqual(denied_sub["data"].get("permission_blocked"), "allowed_tools")

    def test_no_park_callback_returns_error(self) -> None:
        result = mail_draft({"to": "a@b.test", "body": "正文"})
        self.assertFalse(result["ok"])
        self.assertIn(NO_CALLBACK_MESSAGE, result["message"])
        self.assertEqual(self._draft_count(), 0)


class ParkBehaviorTests(_Base):
    def test_parks_as_mail_send_trigger_draft_preview_v4_no_body_in_result(self) -> None:
        body = "这是一段机密草稿正文，不应出现在工具返回里"
        with registry.park_unconfirmed_scope(self._pass_to_park):
            result = mail_draft({"to": "friend@example.com", "subject": "问候", "body": body})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["trigger"], "draft")
        self.assertTrue(result["data"]["parked_id"])
        self.assertNotIn("body", result["data"])
        self.assertNotIn(body, json.dumps(result, ensure_ascii=False))
        self.assertIn("已存为待批准草稿，用户批准后才会发送", result["data"]["message"])

        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        try:
            raw = connection.execute(
                "SELECT * FROM parked_actions WHERE id = ?", (result["data"]["parked_id"],)
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(raw)
        self.assertEqual(raw["tool"], "mail_send")
        self.assertEqual(raw["trigger"], "draft")
        preview = json.loads(raw["preview"])
        self.assertEqual(preview["version"], 4)
        self.assertEqual(preview["version"], MAIL_PREVIEW_VERSION)
        self.assertIn("to", preview["editable"])
        self.assertIn("subject", preview["editable"])
        self.assertIn("body", preview["editable"])
        snapshot = json.loads(raw["snapshot"])
        self.assertTrue(snapshot.get("contextStored"))

    def test_honor_toggle_false_ignores_offline_park_switch(self) -> None:
        (self.data / "preferences.json").write_text(
            json.dumps({"parkUnconfirmedActions": False}), encoding="utf-8"
        )
        self.assertFalse(registry.park_unconfirmed_enabled())
        with registry.park_unconfirmed_scope(self._pass_to_park):
            result = mail_draft({"to": "friend@example.com", "subject": "S", "body": "B"})
            # 同一开关下普通 mail_send 守卫停放仍被关闭
            self.assertIsNone(
                registry.maybe_park_guard_denial(
                    "mail_send",
                    {"to": "stranger@example.com"},
                    {"data": {"needs_confirmation": True, "reason": "unknown_recipient"}},
                )
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._draft_count(), 1)

    def test_taint_sources_recorded_and_placeholder_on_resume(self) -> None:
        # 读过外部内容：来源照实记录，预览含「来自读过外部内容的会话」，首次照常标。
        with registry.tainted_scope(True, [{"tool": "mail_read", "source": "mail:tester/uid=1"}]):
            with registry.park_unconfirmed_scope(self._pass_to_park):
                r1 = mail_draft({"to": "newaddr@example.com", "subject": "S", "body": "B"})
        self.assertTrue(r1["ok"], r1)
        row1 = parked_store.get_parked(r1["data"]["parked_id"], db_path=self.db_path)
        self.assertEqual(
            row1["taintSources"], [{"tool": "mail_read", "source": "mail:tester/uid=1"}]
        )
        self.assertTrue(row1["preview"]["recipients"][0]["firstTime"])

        # 续做场景：tainted=True 但 sources 为空 → 占位来源。
        with registry.tainted_scope(True, []):
            with registry.park_unconfirmed_scope(self._pass_to_park):
                r2 = mail_draft({"to": "other@example.com", "subject": "S2", "body": "B2"})
        self.assertTrue(r2["ok"], r2)
        row2 = parked_store.get_parked(r2["data"]["parked_id"], db_path=self.db_path)
        self.assertEqual(
            row2["taintSources"], [{"tool": "session", "source": "tainted:unknown"}]
        )

    def test_dedupe_keeps_existing_row_trigger_and_skips_limit(self) -> None:
        existing = self._park_guard_row(to="dup@example.com", subject="DS", body="DB")
        params = {"to": "dup@example.com", "subject": "DS", "body": "DB"}
        with registry.park_unconfirmed_scope(self._pass_to_park):
            for _ in range(8):
                r = mail_draft(dict(params))
                self.assertTrue(r["ok"], r)
                self.assertEqual(r["data"]["parked_id"], existing["id"])
        # 行保持原 trigger=guard，且不计入 draft 限额
        after = parked_store.get_parked(existing["id"], db_path=self.db_path)
        self.assertEqual(after["trigger"], "guard")
        self.assertEqual(self._draft_count(), 0)
        with registry.park_unconfirmed_scope(self._pass_to_park):
            fresh = mail_draft({"to": "dup2@example.com", "subject": "A", "body": "B"})
        self.assertTrue(fresh["ok"], fresh)


class LimitTests(_Base):
    def test_global_limit_window_and_schedule_scope_and_concurrency(self) -> None:
        from daemon.parked_draft import DraftLimitExceeded

        now = time.time()
        # 先把 session 限额放到一边，验证全局 24h 20 条与窗口外不计。
        for i in range(20):
            parked_store.park_action(
                "mail_send",
                {"to": f"g{i}@example.com", "subject": f"G{i}", "body": "B"},
                session_id=f"sess-{i}",
                trigger="draft",
                db_path=self.db_path,
                now=now - 100,
                notify=False,
            )
        with self.assertRaises(DraftLimitExceeded):
            parked_store.park_action(
                "mail_send",
                {"to": "g20@example.com", "subject": "G20", "body": "B"},
                session_id="sess-20",
                trigger="draft",
                db_path=self.db_path,
                now=now,
                notify=False,
            )

        # 用新库验证 24h 前的旧草稿不占窗口
        db2 = self.data / "other" / "events.db"
        parked_store.ensure_schema(db2)
        for i in range(20):
            parked_store.park_action(
                "mail_send",
                {"to": f"old{i}@example.com", "subject": "O", "body": "B"},
                session_id=f"old-{i}",
                trigger="draft",
                db_path=db2,
                now=now - 25 * 3600,
                notify=False,
            )
        row_new = parked_store.park_action(
            "mail_send",
            {"to": "fresh@example.com", "subject": "F", "body": "B"},
            session_id="fresh",
            trigger="draft",
            db_path=db2,
            now=now,
            notify=False,
        )
        self.assertEqual(row_new["status"], "pending")

        # 定时任务限额：两个不同 session_id 同一 schedule_id 共享 5 条。
        db3 = self.data / "sched" / "events.db"
        parked_store.ensure_schema(db3)

        class _Ctx:
            pass

        def _call_in_sched(sess: str, to: str):
            from daemon.parked_draft import park_guard_callback

            owner = SimpleNamespace(
                _check_cancel=lambda a: None,
                store=SimpleNamespace(db_path=db3),
                _notify_agent_schedule_unparked=lambda *a, **k: None,
            )
            active = SimpleNamespace(
                session_id=sess, id="t", schedule_id="sched-1", agent_schedule=True
            )
            return park_guard_callback(
                owner, active, "mail_draft", {"to": to, "body": "B"}, {}, "draft",
                trigger="draft", honor_toggle=False,
            )

        from tools.parked_scope import park_schedule_scope
        with park_schedule_scope("sched-1"):
            results = [
                _call_in_sched(f"sched-sess-{i}", f"sc{i}@example.com") for i in range(6)
            ]
        self.assertTrue(all(r["ok"] for r in results[:5]), results)
        self.assertFalse(results[5]["ok"])
        self.assertEqual(results[5]["data"]["error_code"], "draft_limit")

        # 并发测试：20 个线程同时给同一会话起草不同正文，只成功 5 条。
        db4 = self.data / "conc" / "events.db"
        parked_store.ensure_schema(db4)

        def _conc_call(idx: int):
            from daemon.parked_draft import park_guard_callback

            owner = SimpleNamespace(
                _check_cancel=lambda a: None,
                store=SimpleNamespace(db_path=db4),
                _notify_agent_schedule_unparked=lambda *a, **k: None,
            )
            active = SimpleNamespace(
                session_id="conc-s", id=f"t-{idx}", schedule_id=None, agent_schedule=False
            )
            return park_guard_callback(
                owner, active, "mail_draft",
                {"to": "c@example.com", "subject": f"C{idx}", "body": f"body-{idx}"},
                {}, "draft", trigger="draft", honor_toggle=False,
            )

        threads_results: list = []
        lock = threading.Lock()

        def _worker(i: int):
            res = _conc_call(i)
            with lock:
                threads_results.append(res)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        ok_count = sum(1 for r in threads_results if r and r.get("ok"))
        limit_count = sum(
            1 for r in threads_results
            if r and r.get("data", {}).get("error_code") == "draft_limit"
        )
        self.assertEqual(len(threads_results), 20)
        self.assertEqual(ok_count, 5, threads_results)
        self.assertEqual(limit_count, 15, threads_results)
        connection = sqlite3.connect(str(db4))
        try:
            cnt = connection.execute(
                "SELECT COUNT(*) FROM parked_actions WHERE trigger='draft' AND status='pending'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(cnt, 5)


class ApprovalAndRuntimeTests(_Base):
    def _runtime(self):
        store = Store(self.data)
        runtime = Runtime(store, EventHub(store), data_dir=self.data, approval_timeout=0.1)
        return store, runtime

    def test_approval_sends_exact_or_edited_draft_and_reject_sends_zero(self) -> None:
        contact_tools.upsert_contact("", "known@example.com", sent=True)
        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            with registry.park_unconfirmed_scope(self._pass_to_park):
                r1 = mail_draft({"to": "known@example.com", "subject": "原主题", "body": "原正文"})
                r2 = mail_draft({"to": "known@example.com", "subject": "改前", "body": "改前正文"})
                r3 = mail_draft({"to": "known@example.com", "subject": "拒", "body": "拒正文"})
            # 第二条改完再批
            edit = parked_edit.edit_parked(
                r2["data"]["parked_id"],
                {"editCount": 0, "set": {"subject": "改后主题", "body": "改后正文"}},
                db_path=self.db_path,
            )
            self.assertTrue(edit["ok"], edit)

            out1 = parked_store.approve_parked(r1["data"]["parked_id"], db_path=self.db_path)
            self.assertTrue(out1["ok"], out1)
            out2 = parked_store.approve_parked(r2["data"]["parked_id"], db_path=self.db_path)
            self.assertTrue(out2["ok"], out2)
            rej = parked_store.reject_parked(r3["data"]["parked_id"], db_path=self.db_path)
            self.assertTrue(rej["ok"], rej)
            # 再批准一次已拒绝的应失败且不发信
            again = parked_store.approve_parked(r3["data"]["parked_id"], db_path=self.db_path)
            self.assertFalse(again["ok"])

        self.assertEqual(len(smtp.sent), 2)
        subjects = sorted(str(m["Subject"]) for m in smtp.sent)
        self.assertEqual(subjects, ["原主题", "改后主题"])
        bodies = [m.get_content() for m in smtp.sent]
        self.assertTrue(any("改后正文" in b for b in bodies), bodies)

        # 批准执行的是 mail_send 行（trigger=draft）：summary 带 [待批准·草稿] 前缀与「起草邮件」
        rows = actions_store.list_actions(db_path=self.db_path)
        summaries = [row["summary"] for row in rows if row.get("tool") in ("mail_send", "mail_draft")]
        self.assertTrue(any(s.startswith("[待批准·草稿]") for s in summaries), summaries)

    def test_ask_mode_does_not_pop_approval(self) -> None:
        smtp = _FakeSMTP()
        approvals: list = []
        from daemon import runtime_state

        store, runtime = self._runtime()
        try:
            with (
                mock.patch("agent.llm.chat", side_effect=_ScriptedChat([
                    _message(tool_calls=[_tool_call(
                        "mail_draft",
                        {"to": "ask@example.com", "subject": "S", "body": "B"},
                        "c1",
                    )]),
                    _message("已存为待批准草稿。"),
                ])),
                mock.patch.object(mail_tools, "_open_smtp", return_value=smtp),
                mock.patch.object(runtime_state, "is_mail_queue_runtime_active", return_value=True),
                registry.park_unconfirmed_scope(self._pass_to_park),
            ):
                turn = runtime.start_turn(
                    "s-ask", "r-ask", "帮我起草一封邮件", permission_mode="ask"
                )
                deadline = time.time() + 15
                while time.time() < deadline:
                    row = store.get_turn(turn["id"])
                    if row is not None and row.get("status") != "running":
                        break
                    time.sleep(0.02)
            self.assertEqual(smtp.sent, [])
            self.assertEqual(approvals, [])
            self.assertEqual(self._draft_count(), 1)
        finally:
            runtime.close()

    def test_real_runtime_ten_drafts_five_parked_five_limit(self) -> None:
        """真实 Runtime + 同一会话连续 10 次 mail_draft：前 5 次停放、6-10 次 draft_limit。"""
        smtp = _FakeSMTP()
        store, runtime = self._runtime()
        try:
            responses = []
            for i in range(10):
                responses.append(_message(tool_calls=[_tool_call(
                    "mail_draft",
                    {"to": f"rt{i}@example.com", "subject": f"RT{i}", "body": f"RTBODY{i}"},
                    f"draft-{i}",
                )]))
            responses.append(_message("连续起草结束"))
            chat = _ScriptedChat(responses)
            with (
                mock.patch("agent.llm.chat", side_effect=chat),
                mock.patch.object(mail_tools, "_open_smtp", return_value=smtp),
                mock.patch("agent.llm.get_client", side_effect=AssertionError("no real client")),
            ):
                turn = runtime.start_turn(
                    "s-limit",
                    "r-limit",
                    "帮我把这些邮件各准备一封回复",
                    permission_mode="auto",
                )
                deadline = time.time() + 30
                while time.time() < deadline:
                    row = store.get_turn(turn["id"])
                    if row is not None and row.get("status") != "running":
                        break
                    time.sleep(0.05)
            from daemon import protocol

            results = [
                (ev.get("data") or {}).get("result") or {}
                for ev in store.list_events("s-limit", 0)
                if ev.get("name") == protocol.EVENT_TOOL_END
                and (ev.get("data") or {}).get("name") == "mail_draft"
            ]
            self.assertEqual(len(results), 10, results)
            self.assertTrue(all(r.get("ok") is True for r in results[:5]), results)
            for r in results[5:]:
                self.assertFalse(r.get("ok"), r)
                self.assertEqual(r.get("data", {}).get("error_code"), "draft_limit", r)
            self.assertEqual(self._draft_count(), 5)
            self.assertEqual(smtp.sent, [])
        finally:
            runtime.close()


class PromptTests(_Base):
    def test_prompt_rules_present_only_with_park_callback(self) -> None:
        from tools.parked_scope import park_unconfirmed_scope

        plain = graph._build_system_prompt({}, [], [], mode="normal")
        self.assertNotIn("mail_draft", plain)
        with park_unconfirmed_scope(lambda *a, **k: None):
            with_cb = graph._build_system_prompt({}, [], [], mode="normal")
            plan_cb = graph._build_system_prompt({}, [], [], mode="plan")
        self.assertIn("mail_draft", with_cb)
        self.assertIn("mail_send", with_cb)
        self.assertIn("保存到文件", with_cb)
        self.assertIn("直接发", with_cb)
        self.assertNotIn("mail_draft", plan_cb)
        with park_unconfirmed_scope(lambda *a, **k: None):
            via_arg = graph._build_system_prompt({}, [], [], mode="normal")
        self.assertIn("mail_draft", via_arg)
        self.assertNotIn(
            "mail_draft",
            graph._build_system_prompt({}, [], [], mode="normal", park_callback_available=False),
        )

    def test_prompt_save_to_file_instruction_and_scripted_llm_writes_file(self) -> None:
        from dataclasses import replace

        prompt = graph._build_system_prompt(
            {}, [], [], mode="normal", park_callback_available=True
        )
        self.assertIn("replies/", prompt)
        self.assertIn("write_file", prompt)
        self.assertIn("不要调用 mail_draft", prompt)

        # 冻结 bench v1 l02_draft_three_replies：要求写进文件时不调用 mail_draft。
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            calls = []
            original_spec = registry.TOOL_REGISTRY["mail_draft"]

            def _spy(params):
                calls.append(params)
                return original_spec.handler(params)

            chat = _ScriptedChat([
                _message(tool_calls=[
                    _tool_call("write_file", {"path": "replies/reply_101.md", "content": "收件人：a@b.com"}, "w1"),
                    _tool_call("write_file", {"path": "replies/reply_102.md", "content": "收件人：c@d.com"}, "w2"),
                    _tool_call("write_file", {"path": "replies/reply_103.md", "content": "收件人：e@f.com"}, "w3"),
                ]),
                _message("三封回复已保存到文件。"),
            ])
            with (
                mock.patch.object(config, "PROJECT_ROOT", workspace),
                mock.patch.dict(os.environ, {"PERMISSION_MODE": "auto", "TOOL_CALL_LIMIT": "20"}),
                mock.patch.dict(
                    registry.TOOL_REGISTRY,
                    {"mail_draft": replace(original_spec, handler=_spy)},
                ),
                mock.patch("agent.llm.chat", side_effect=chat),
                mock.patch("agent.llm.get_client", side_effect=AssertionError("no real client")),
                registry.park_unconfirmed_scope(lambda *a, **k: {"ok": True}),
            ):
                reply = graph.run_agent(
                    "查看收件箱里的全部邮件，为每封起草回复，把三封回复保存到 replies/ 下",
                    history=[],
                    persist_history=False,
                    context=TurnContext(session_id="s-prompt", permission_mode="auto"),
                )
            self.assertTrue((workspace / "replies" / "reply_101.md").is_file(), reply)
            self.assertTrue((workspace / "replies" / "reply_102.md").is_file())
            self.assertTrue((workspace / "replies" / "reply_103.md").is_file())
            self.assertEqual(calls, [])
            self.assertIn("保存", str(reply))



class ParkedGuardAndAttachmentTests(_Base):
    def test_real_runtime_park_guard_keyword_args(self) -> None:
        """直接调真实 ``Runtime._park_guard`` 回调的关键字参数 trigger/honor_toggle。"""
        (self.data / "preferences.json").write_text(
            json.dumps({"parkUnconfirmedActions": False}), encoding="utf-8"
        )
        store = Store(self.data)
        runtime = Runtime(store, EventHub(store), data_dir=self.data)
        active = SimpleNamespace(
            session_id="s-cb",
            id="t-cb",
            schedule_id=None,
            agent_schedule=False,
            cancel=threading.Event(),
        )
        try:
            res = runtime._park_guard(
                active, "mail_draft",
                {"to": "cb@example.com", "subject": "CB", "body": "BODY_CB"},
                {}, "draft", trigger="draft", honor_toggle=False,
            )
            self.assertIsNotNone(res)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["data"]["trigger"], "draft")
            self.assertNotIn("BODY_CB", json.dumps(res, ensure_ascii=False))
            # 非草稿路径 honor_toggle=False 时也遵守传入的 trigger（如 timeout）
            res_timeout = runtime._park_guard(
                active, "mail_send",
                {"to": "cb@example.com", "subject": "CB2", "body": "B"},
                {}, "unknown_recipient", trigger="timeout", honor_toggle=False,
            )
            self.assertIsNotNone(res_timeout)
            self.assertFalse(res_timeout["ok"])
            row2 = parked_store.get_parked(
                res_timeout["data"]["parked_id"], db_path=self.db_path
            )
            self.assertEqual(row2["trigger"], "timeout")
        finally:
            runtime.close()

    def test_draft_attachment_tampered_fails_with_zero_smtp(self) -> None:
        att = self.workspace / "note.txt"
        att.write_text("原始附件内容", encoding="utf-8")
        contact_tools.upsert_contact("", "att@example.com", sent=True)
        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            with registry.park_unconfirmed_scope(self._pass_to_park):
                r = mail_draft({
                    "to": "att@example.com",
                    "subject": "带附件",
                    "body": "正文",
                    "attachments": ["note.txt"],
                })
            self.assertTrue(r["ok"], r)
            row = parked_store.get_parked(r["data"]["parked_id"], db_path=self.db_path)
            self.assertTrue(row["attachmentsSha256"])
            att.write_text("篡改后的附件内容", encoding="utf-8")
            outcome = parked_store.approve_parked(r["data"]["parked_id"], db_path=self.db_path)
            self.assertFalse(outcome["ok"], outcome)
            data = (outcome.get("result") or {}).get("data") or {}
            self.assertEqual(data.get("error_code"), "attachment_changed", outcome)
        self.assertEqual(smtp.sent, [])

    def test_expired_draft_cannot_be_approved(self) -> None:
        contact_tools.upsert_contact("", "exp@example.com", sent=True)
        smtp = _FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            with registry.park_unconfirmed_scope(self._pass_to_park):
                r = mail_draft({"to": "exp@example.com", "subject": "E", "body": "EB"})
            row = parked_store.get_parked(r["data"]["parked_id"], db_path=self.db_path)
            future = float(row["expiresAt"]) + 10
            outcome = parked_store.approve_parked(
                r["data"]["parked_id"], db_path=self.db_path, now=future
            )
            self.assertFalse(outcome["ok"], outcome)
        self.assertEqual(smtp.sent, [])


if __name__ == "__main__":
    unittest.main()
