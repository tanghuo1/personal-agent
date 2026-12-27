"""第八轮 A3：HTML 预览性能上限、白名单一致性、补收与预览版本 4 升级。

除标「防回归」与「不比基线差」的用例外，其余全部在未改代码（HEAD = 0e81e23）上先红。
性能测试用 ``time.monotonic()`` 计时，断言上限按任务书数字的 3 倍写（规则 28）。
"""

from __future__ import annotations

import html as html_lib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from daemon import notifications as notifications_store  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from daemon.server import create_app  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from tools import approval_previews  # noqa: E402

PREVIEW_UPDATED_RESULT = "预览规则已更新，请让助手重新发起"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "datadirs"
CLI_ROOT = Path(__file__).resolve().parents[1]
PERF_ASSERT_LIMIT_S = 1.0 * 3  # 任务书上限 1 s，规则 28 断言上限写 3 倍


def _account(name: str = "alpha", user: str = "alpha@example.test") -> dict:
    return {
        "name": name,
        "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test",
        "user": user,
        "pass": "secret",
        "ssl": True,
    }


class _MailPreviewBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a3-html-preview-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir()
        self.data.mkdir()
        env = {
            "DATA_DIR": str(self.data),
            "MAIL_ACCOUNTS": json.dumps([_account()], ensure_ascii=False),
            "MAIL_SEND_DELAY_SECONDS": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "PUSH_CHANNELS": "",
            "NOTIFY_DESKTOP": "0",
            "AGENT_WORKSPACE": "",
            "PERSONAL_AGENT_WORKSPACE": "",
            "NO_COLOR": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for patch in (
            mock.patch.object(config, "PROJECT_ROOT", self.workspace),
            mock.patch.object(config, "workspace_root", return_value=self.workspace),
            mock.patch.object(config, "workspace_base", return_value=self.workspace),
            mock.patch.object(config, "workspace_unrestricted", return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.db_path = self.data / "daemon" / "events.db"

    def _clear_db_caches(self) -> None:
        for module in (parked_store, notifications_store):
            cache = getattr(module, "_INITIALIZED", None)
            if isinstance(cache, set):
                cache.discard(str(self.db_path.resolve()))

    def _preview(self, html: str, body: str = "你好", *, full: bool = False) -> dict:
        params = {"to": "a@example.com", "subject": "s", "body": body, "html_body": html}
        if full:
            result = approval_previews.build_parked_preview("mail_send", params)
        else:
            result = approval_previews.build_approval_preview("mail_send", params)
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        return result

    def _assert_resources_collected(self, html: str, urls: list[str]) -> None:
        preview = self._preview(html, body="你好")
        collected = [item["url"] for item in preview.get("htmlResources", [])]
        for url in urls:
            self.assertIn(url, collected)


class HtmlPerformanceTests(_MailPreviewBase):
    def test_01a_bare_unclosed_url_30k_under_limit_and_not_consistent(self) -> None:
        raw_url = "url(" * 30000  # 120 KB，未闭合
        t0 = time.monotonic()
        preview = self._preview(raw_url, body="你好")
        elapsed = time.monotonic() - t0
        print(f"[A3 perf] bare 'url(' x 30000: {elapsed:.4f}s")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT_S)
        self.assertIsNot(preview.get("htmlMatchesBody"), True)
        self.assertTrue(
            preview.get("htmlAnalysisIncomplete") is True
            or bool(preview.get("htmlMismatchReason")),
            "不一致时应给 htmlAnalysisIncomplete 或原因",
        )

    def test_01b_style_block_unclosed_url_30k_under_limit(self) -> None:
        raw_url = "url(" * 30000  # 120 KB 放在 <style> 内
        t0 = time.monotonic()
        preview = self._preview("<style>" + raw_url, body="你好")
        elapsed = time.monotonic() - t0
        print(f"[A3 perf] unclosed <style> 'url(' x 30000: {elapsed:.4f}s")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT_S)
        self.assertIsNot(preview.get("htmlMatchesBody"), True)
        self.assertTrue(
            preview.get("htmlAnalysisIncomplete") is True
            or bool(preview.get("htmlMismatchReason")),
        )

    def test_07_500k_open_brackets_parked_preview_under_limit(self) -> None:
        raw_html = "<" * 500000
        t0 = time.monotonic()
        preview = approval_previews.build_parked_preview(
            "mail_send",
            {"to": "a@example.com", "subject": "s", "body": "你好", "html_body": raw_html},
        )
        elapsed = time.monotonic() - t0
        print(f"[A3 perf] build_parked_preview '<' x 500000: {elapsed:.4f}s")
        self.assertLess(elapsed, PERF_ASSERT_LIMIT_S)
        self.assertIs(preview.get("htmlAnalysisIncomplete"), True)
        self.assertIsNot(preview.get("htmlMatchesBody"), True)

    def test_over_512kb_html_truncated_incomplete_and_still_parks(self) -> None:
        raw_html = "<p>你好</p><!--" + "x" * (600 * 1024) + "-->"
        preview = self._preview(raw_html, body="你好", full=True)
        self.assertIs(preview.get("htmlAnalysisIncomplete"), True)
        self.assertIsNot(preview.get("htmlMatchesBody"), True)

        row = parked_store.park_action(
            "mail_send",
            {"to": "a@example.com", "subject": "s", "body": "你好", "html_body": raw_html},
            session_id="s1",
            db_path=self.db_path,
            notify=False,
        )
        self.assertEqual(row["status"], "pending")
        self.assertIs(row["preview"].get("htmlAnalysisIncomplete"), True)


class WhitelistConsistencyTests(_MailPreviewBase):
    def test_02_non_whitelist_tags_and_attrs_are_not_consistent(self) -> None:
        cases = [
            "<p>你好</p><script>x</script>",
            '<p data-x="y">你好</p>',
            '<p class="a">你好</p>',
            "<title>t</title><p>你好</p>",
        ]
        for html in cases:
            with self.subTest(html=html):
                preview = self._preview(html, body="你好")
                self.assertIs(preview.get("htmlMatchesBody"), False)
                self.assertTrue(preview.get("htmlMismatchReason"))

    def test_extra_non_whitelist_constructs_also_fail_closed(self) -> None:
        cases = [
            ("<p>你好</p><!--注释-->", "你好"),
            ('<p style="color:red">你好</p>', "你好"),
            ('<p id="a">你好</p>', "你好"),
            ('<a href="javascript:alert(1)">你好</a>', "你好"),
            ('<a href="ftp://evil.test/a">你好</a>', "你好"),
            ('<meta name="description" content="x"><p>你好</p>', "你好"),
            ("<section>你好</section>", "你好"),
            ("<title>t</title><p>你好</p>", "t 你好"),
        ]
        for html, body in cases:
            with self.subTest(html=html):
                preview = self._preview(html, body=body)
                self.assertIs(preview.get("htmlMatchesBody"), False)

    def test_04_href_must_appear_as_whole_address_in_body(self) -> None:
        html = '<p>https://evil.test/abc</p><a href="https://evil.test/a"></a>'
        preview = self._preview(html, body="https://evil.test/abc")
        self.assertIs(preview.get("htmlMatchesBody"), False)
        self.assertIn("https://evil.test/a", str(preview.get("htmlMismatchReason")))

        html2 = '<p><a href="https://evil.test/a">https://evil.test/abc</a></p>'
        preview2 = self._preview(html2, body="https://evil.test/abc")
        self.assertIs(preview2.get("htmlMatchesBody"), False)

    def test_whitelist_clean_simple_mail_still_consistent(self) -> None:
        html = (
            '<meta charset="utf-8"><div><p>你好，链接如下：</p>'
            '<p><a href="https://example.test/page">https://example.test/page</a>'
            "（或 <a href=\"mailto:a@example.test\">a@example.test</a>）</p></div>"
        )
        body = "你好，链接如下： https://example.test/page（或 a@example.test）"
        preview = self._preview(html, body=body)
        self.assertIs(preview.get("htmlMatchesBody"), True)
        self.assertNotIn("htmlMismatchReason", preview)

        simple = self._preview("<p>一样的内容</p>", body="一样的内容")
        self.assertIs(simple.get("htmlMatchesBody"), True)

    def test_version_constant_bumped_to_4(self) -> None:
        self.assertEqual(approval_previews.MAIL_PREVIEW_VERSION, 4)
        preview = self._preview("<p>你好</p>", body="你好")
        self.assertEqual(preview["version"], 4)


class SupplementalCollectionTests(_MailPreviewBase):
    def test_03a_css_escaped_url_collected(self) -> None:
        self._assert_resources_collected(
            "<style>\\75 rl(https://evil.test/a)</style><p>你好</p>",
            ["https://evil.test/a"],
        )

    def test_03b_import_without_space_collected(self) -> None:
        self._assert_resources_collected(
            "<style>@import'https://evil.test/b';</style><p>你好</p>",
            ["https://evil.test/b"],
        )
        self._assert_resources_collected(
            '<style>@import"https://evil.test/b2";</style><p>你好</p>',
            ["https://evil.test/b2"],
        )

    def test_03c_image_set_each_address_collected(self) -> None:
        self._assert_resources_collected(
            '<style>.a{background:image-set("https://evil.test/c" 1x, "https://evil.test/c2" 2x)}</style><p>你好</p>',
            ["https://evil.test/c", "https://evil.test/c2"],
        )

    def test_03d_meta_refresh_without_url_prefix_collected(self) -> None:
        self._assert_resources_collected(
            '<meta http-equiv=refresh content="0;https://evil.test/d"><p>你好</p>',
            ["https://evil.test/d"],
        )
        self._assert_resources_collected(
            '<meta http-equiv="refresh" content="5; https://evil.test/d2"><p>你好</p>',
            ["https://evil.test/d2"],
        )

    def test_script_content_goes_to_hidden_text(self) -> None:
        preview = self._preview(
            "<p>你好</p><script>var SECRET_SCRIPT_HIDDEN = 1;</script>",
            body="你好",
        )
        self.assertIn("SECRET_SCRIPT_HIDDEN", preview["htmlHidden"])
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_03e_svg_object_embed_video_resources_regression(self) -> None:
        """防回归：第七轮已能收到的资源地址保持能收到。"""
        html = (
            '<svg><image href="https://evil.test/svg-image.png"></svg>'
            '<object data="https://evil.test/object-data"></object>'
            '<embed src="https://evil.test/embed-src">'
            '<video src="https://evil.test/video-src"></video>'
            "<p>你好</p>"
        )
        self._assert_resources_collected(
            html,
            [
                "https://evil.test/svg-image.png",
                "https://evil.test/object-data",
                "https://evil.test/embed-src",
                "https://evil.test/video-src",
            ],
        )


class IncompleteAndTruncationTests(_MailPreviewBase):
    @staticmethod
    def _nested_srcdoc(levels: int) -> str:
        inner = "<p>你好</p>"
        for _ in range(levels):
            inner = f'<iframe srcdoc="{html_lib.escape(inner, quote=True)}"></iframe>'
        return inner

    def test_05_four_level_srcdoc_sets_analysis_incomplete(self) -> None:
        preview = self._preview(self._nested_srcdoc(4), body="你好")
        self.assertIs(preview.get("htmlAnalysisIncomplete"), True)
        self.assertIsNot(preview.get("htmlMatchesBody"), True)

        # 正常停放（照常给 htmlAnalysisIncomplete: true）
        row = parked_store.park_action(
            "mail_send",
            {
                "to": "a@example.com",
                "subject": "s",
                "body": "你好",
                "html_body": self._nested_srcdoc(4),
            },
            session_id="s1",
            db_path=self.db_path,
            notify=False,
        )
        self.assertEqual(row["status"], "pending")
        self.assertIs(row["preview"].get("htmlAnalysisIncomplete"), True)

    def test_srcdoc_three_levels_not_marked_incomplete(self) -> None:
        preview = self._preview(self._nested_srcdoc(3), body="你好")
        self.assertNotIn("htmlAnalysisIncomplete", preview)

    def test_four_level_conditional_comment_sets_incomplete(self) -> None:
        inner = "<img src=\"https://evil.test/cc.png\">"
        for _ in range(4):
            inner = f"<!--[if mso]>{inner}<![endif]-->"
        preview = self._preview(inner + "<p>你好</p>", body="你好")
        self.assertIs(preview.get("htmlAnalysisIncomplete"), True)

    def test_06_live_card_hidden_400_chars_sets_html_hidden_truncated(self) -> None:
        hidden_text = "隐" * 400
        html = "<p>你好</p><!--" + hidden_text + "-->"
        preview = self._preview(html, body="你好")
        self.assertEqual(len(preview["htmlHidden"]), 300)
        self.assertIs(preview.get("htmlHiddenTruncated"), True)

        # 待批准全文不截断，也不标 htmlHiddenTruncated。
        full_preview = self._preview(html, body="你好", full=True)
        self.assertIn(hidden_text, full_preview["htmlHidden"])
        self.assertIsNot(full_preview.get("htmlHiddenTruncated"), True)

    def test_06b_cli_shows_hidden_truncated_notice(self) -> None:
        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="n"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(" ".join(str(a) for a in args)),
            ),
        ):
            cli_app._terminal_approval_handler(
                "mail_send",
                {
                    "to": "a@example.com",
                    "subject": "s",
                    "body": "你好",
                    "html_body": "<p>你好</p><!--" + "隐" * 400 + "-->",
                },
                {"data": {"needs_confirmation": True}},
            )
        rendered = "\n".join(outputs)
        self.assertIn("HTML 隐藏文字（已截断）", rendered)


class Fixture0135UpgradeTests(_MailPreviewBase):
    VERSION = "0.1.35"

    def setUp(self) -> None:
        super().setUp()
        fixture_dir = FIXTURE_ROOT / self.VERSION
        if not fixture_dir.is_dir():
            self.fail(f"缺少 {self.VERSION} 版本夹具")
        self.data_dir = self.root / "migrated-data"
        shutil.copytree(fixture_dir, self.data_dir)
        self.db_path = self.data_dir / "daemon" / "events.db"
        env_patch = mock.patch.dict(os.environ, {"DATA_DIR": str(self.data_dir)}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._clear_db_caches()
        self.addCleanup(self._clear_db_caches)

    def _row_state(self) -> tuple[str, str, int | None]:
        connection = sqlite3.connect(str(self.db_path))
        try:
            row = connection.execute(
                "SELECT status, result, preview FROM parked_actions WHERE id = ?",
                ("parked-fixture-001",),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        assert row is not None
        preview = json.loads(row[2])
        return str(row[0]), str(row[1] or ""), preview.get("version")

    def _parked_notifications_count(self) -> int:
        connection = sqlite3.connect(str(self.db_path))
        try:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM notifications WHERE source = 'parked'"
                ).fetchone()[0]
            )
        finally:
            connection.close()

    def _start_daemon(self):
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_01_fixture_0135_has_version_3_mail_send_pending(self) -> None:
        status, _result, version = self._row_state()
        self.assertEqual(status, "pending")
        self.assertEqual(version, 3)
        self.assertEqual(approval_previews.MAIL_PREVIEW_VERSION, 4)

    def test_02_upgrade_marks_failed_once_with_pre_migration_backup(self) -> None:
        self._start_daemon()
        status, result, _version = self._row_state()
        self.assertEqual(status, "failed")
        self.assertEqual(result, PREVIEW_UPDATED_RESULT)
        self.assertEqual(self._parked_notifications_count(), 1)

        # 迁移前备份里的行仍是 pending 且预览 version 3，证明备份发生在修改之前。
        backups = sorted((self.data_dir / "backups").glob("*.zip"))
        self.assertTrue(backups, "迁移前必须有备份 zip")
        extract_dir = self.root / "bak-extract"
        with zipfile.ZipFile(backups[0]) as zf:
            zf.extract("daemon/events.db", extract_dir)
        bak_conn = sqlite3.connect(str(extract_dir / "daemon" / "events.db"))
        try:
            bak_row = bak_conn.execute(
                "SELECT status, result, preview FROM parked_actions WHERE id = ?",
                ("parked-fixture-001",),
            ).fetchone()
        finally:
            bak_conn.close()
        self.assertIsNotNone(bak_row)
        assert bak_row is not None
        self.assertEqual(bak_row[0], "pending")
        self.assertEqual(json.loads(bak_row[2]).get("version"), 3)

        # 重复启动与重复恢复：行不变，通知仍只有一条。
        self._clear_db_caches()
        self._start_daemon()
        parked_store.recover_on_startup(db_path=self.db_path)
        status2, result2, _ = self._row_state()
        self.assertEqual((status2, result2), ("failed", PREVIEW_UPDATED_RESULT))
        self.assertEqual(self._parked_notifications_count(), 1)


class NotWorseThanBaselineTests(unittest.TestCase):
    def test_not_worse_than_c49a356_a1_preview_test_files(self) -> None:
        """不比基线差：A1 的两个测试文件（c49a356 原样）在当前代码全部照过。"""
        env = dict(os.environ)
        with tempfile.TemporaryDirectory(prefix="a3-baseline-") as tmp:
            env["DATA_DIR"] = tmp
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "unittest",
                    "tests.test_a1_html_hidden",
                    "tests.test_a1_mail_preview",
                    "-q",
                ],
                cwd=str(CLI_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
        self.assertEqual(
            proc.returncode,
            0,
            ((proc.stdout or "") + (proc.stderr or ""))[-2000:],
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
