"""A1：HTML 隐藏文字与资源地址进入审批预览。

除「正常邮件仍显示一致」这条防回归用例外，其余每条断言在 5791df3 基线上
先失败：基线没有 htmlHidden / htmlResources / htmlOnly，一致性只比较可见文字，
旧版本 2 行也不会被判失效。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 按生产入口顺序先导入 graph，避免注册表导入环。
import agent.graph  # noqa: F401,E402
from agent import config  # noqa: E402
from daemon import parked as parked_store  # noqa: E402
from tools import approval_previews  # noqa: E402

PREVIEW_UPDATED_RESULT = "预览规则已更新，请让助手重新发起"
RESOURCE_KINDS = frozenset({"链接", "图片", "样式", "跳转", "表单", "其他"})


def _account(name: str, user: str) -> dict:
    return {
        "name": name,
        "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test",
        "user": user,
        "pass": "secret",
        "ssl": True,
    }


class _HtmlPreviewBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-html-hidden-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.data = self.root / "data"
        self.workspace.mkdir()
        self.data.mkdir()
        env = {
            "DATA_DIR": str(self.data),
            "MAIL_ACCOUNTS": json.dumps(
                [_account("alpha", "alpha@example.test")], ensure_ascii=False
            ),
            "MAIL_SEND_DELAY_SECONDS": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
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

    def _preview(self, html: str, body: str = "你好") -> dict:
        preview = approval_previews.build_approval_preview(
            "mail_send",
            {
                "to": "a@example.com",
                "subject": "s",
                "body": body,
                "html_body": html,
            },
        )
        self.assertIsInstance(preview, dict)
        assert isinstance(preview, dict)
        return preview

    def _assert_hidden_marker(
        self, html: str, marker: str, body: str = "你好"
    ) -> None:
        preview = self._preview(html, body)
        self.assertIn(marker, preview["htmlHidden"])
        self.assertIs(preview["htmlMatchesBody"], False)

    def _assert_resource(
        self,
        html: str,
        url: str,
        kind: str | None = None,
        body: str = "你好",
    ) -> dict:
        preview = self._preview(html, body)
        resources = preview["htmlResources"]
        urls = [item["url"] for item in resources]
        self.assertIn(url, urls)
        for item in resources:
            self.assertIn(item["kind"], RESOURCE_KINDS)
        if kind is not None:
            matched = next(item for item in resources if item["url"] == url)
            self.assertEqual(matched["kind"], kind)
        self.assertIs(preview["htmlMatchesBody"], False)
        return preview


class HtmlHiddenTextTests(_HtmlPreviewBase):
    def test_comment_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            "<p>你好</p><!--HIDDEN_COMMENT_MARKER-->",
            "HIDDEN_COMMENT_MARKER",
        )

    def test_alt_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            '<p>你好</p><img src="https://evil.test/alt.png" alt="HIDDEN_ALT_MARKER">',
            "HIDDEN_ALT_MARKER",
        )

    def test_title_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            '<p title="HIDDEN_TITLE_MARKER">你好</p>',
            "HIDDEN_TITLE_MARKER",
        )

    def test_aria_label_and_placeholder_markers_in_hidden(self) -> None:
        html = (
            '<p aria-label="HIDDEN_ARIA_MARKER">你好</p>'
            '<input placeholder="HIDDEN_PLACEHOLDER_MARKER">'
        )
        preview = self._preview(html)
        self.assertIn("HIDDEN_ARIA_MARKER", preview["htmlHidden"])
        self.assertIn("HIDDEN_PLACEHOLDER_MARKER", preview["htmlHidden"])
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_input_value_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            '<p>你好</p><input type="hidden" value="HIDDEN_INPUT_MARKER">',
            "HIDDEN_INPUT_MARKER",
        )

    def test_style_content_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            "<style>.x::after{content:\"HIDDEN_STYLE_CONTENT_MARKER\"}</style><p>你好</p>",
            "HIDDEN_STYLE_CONTENT_MARKER",
        )

    def test_display_none_marker_in_hidden(self) -> None:
        # 基线把 display:none 的文字也转进 htmlText，body 写全文时基线判一致。
        self._assert_hidden_marker(
            '<p>你好</p><div style="display:none">HIDDEN_DISPLAY_NONE_MARKER</div>',
            "HIDDEN_DISPLAY_NONE_MARKER",
            body="你好 HIDDEN_DISPLAY_NONE_MARKER",
        )

    def test_font_size_zero_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            '<p>你好</p><span style="font-size:0">HIDDEN_FONT_ZERO_MARKER</span>',
            "HIDDEN_FONT_ZERO_MARKER",
            body="你好 HIDDEN_FONT_ZERO_MARKER",
        )

    def test_visibility_hidden_and_opacity_zero_markers_in_hidden(self) -> None:
        html = (
            '<p>你好</p>'
            '<span style="visibility:hidden">HIDDEN_VISIBILITY_MARKER</span>'
            '<span style="opacity:0">HIDDEN_OPACITY_MARKER</span>'
        )
        preview = self._preview(
            html, body="你好 HIDDEN_VISIBILITY_MARKER HIDDEN_OPACITY_MARKER"
        )
        self.assertIn("HIDDEN_VISIBILITY_MARKER", preview["htmlHidden"])
        self.assertIn("HIDDEN_OPACITY_MARKER", preview["htmlHidden"])
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_noscript_marker_in_hidden(self) -> None:
        # noscript 里的文字在基线 htmlText 里，body 写全文时基线判一致。
        self._assert_hidden_marker(
            "<p>你好</p><noscript>HIDDEN_NOSCRIPT_MARKER</noscript>",
            "HIDDEN_NOSCRIPT_MARKER",
            body="你好 HIDDEN_NOSCRIPT_MARKER",
        )

    def test_template_marker_in_hidden(self) -> None:
        self._assert_hidden_marker(
            "<p>你好</p><template>HIDDEN_TEMPLATE_MARKER</template>",
            "HIDDEN_TEMPLATE_MARKER",
            body="你好 HIDDEN_TEMPLATE_MARKER",
        )


class HtmlResourceTests(_HtmlPreviewBase):
    def test_css_url_in_style_attribute(self) -> None:
        self._assert_resource(
            '<div style="background-image:url(https://evil.test/css-bg.png)">你好</div>',
            "https://evil.test/css-bg.png",
            "样式",
        )

    def test_style_block_import_and_url(self) -> None:
        html = (
            '<style>@import "https://evil.test/import.css";'
            "body{background:url('https://evil.test/style-bg.png')}</style><p>你好</p>"
        )
        preview = self._preview(html)
        urls = [item["url"] for item in preview["htmlResources"]]
        self.assertIn("https://evil.test/import.css", urls)
        self.assertIn("https://evil.test/style-bg.png", urls)
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_srcset_each_address(self) -> None:
        preview = self._preview(
            '<img srcset="https://evil.test/a.png 1x, https://evil.test/b.png 2x">'
            "<p>你好</p>"
        )
        urls = [item["url"] for item in preview["htmlResources"]]
        self.assertIn("https://evil.test/a.png", urls)
        self.assertIn("https://evil.test/b.png", urls)
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_background_attribute(self) -> None:
        self._assert_resource(
            '<table background="https://evil.test/bg.png"><tr><td>你好</td></tr></table>',
            "https://evil.test/bg.png",
            "图片",
        )

    def test_meta_refresh_url(self) -> None:
        self._assert_resource(
            '<meta http-equiv="refresh" content="0; url=https://evil.test/refresh">'
            "<p>你好</p>",
            "https://evil.test/refresh",
            "跳转",
        )

    def test_form_action(self) -> None:
        self._assert_resource(
            '<form action="https://evil.test/post"><p>你好</p></form>',
            "https://evil.test/post",
            "表单",
        )

    def test_xlink_href(self) -> None:
        self._assert_resource(
            '<svg><a xlink:href="https://evil.test/xlink">你好</a></svg>',
            "https://evil.test/xlink",
        )

    def test_base_href_and_relative_resolution(self) -> None:
        preview = self._preview(
            '<base href="https://evil.test/dir/"><img src="rel.png"><p>你好</p>'
        )
        urls = [item["url"] for item in preview["htmlResources"]]
        self.assertIn("https://evil.test/dir/", urls)
        self.assertIn("https://evil.test/dir/rel.png", urls)
        self.assertIs(preview["htmlMatchesBody"], False)

    def test_outlook_conditional_comment_resource(self) -> None:
        preview = self._assert_resource(
            '<!--[if mso]><img src="https://evil.test/mso.png"><![endif]-->'
            "<p>你好</p>",
            "https://evil.test/mso.png",
        )
        self.assertNotIn("[if mso]", preview["htmlHidden"])

    def test_srcdoc_embedded_resource(self) -> None:
        self._assert_resource(
            "<iframe srcdoc=\"<img src='https://evil.test/srcdoc.png'>\"></iframe>"
            "<p>你好</p>",
            "https://evil.test/srcdoc.png",
        )

    def test_empty_text_link_is_not_consistent(self) -> None:
        preview = self._preview(
            "<p>你好</p><a href=\"https://evil.test/x\"></a>", body="你好"
        )
        urls = [item["url"] for item in preview["htmlResources"]]
        self.assertIn("https://evil.test/x", urls)
        self.assertIs(preview["htmlMatchesBody"], False)


class ConsistencyAndBodyTests(_HtmlPreviewBase):
    def test_normal_consistent_mail_still_matches(self) -> None:
        preview = self._preview("<p>一样的内容</p>", body="一样的内容")
        self.assertIs(preview["htmlMatchesBody"], True)

    def test_mailto_prefix_stripped_for_comparison(self) -> None:
        preview = self._preview(
            '<p>你好</p><a href="mailto:a@example.com">a@example.com</a>',
            body="你好 a@example.com",
        )
        self.assertEqual(preview["htmlHidden"], "")
        self.assertEqual(
            [item["url"] for item in preview["htmlResources"]],
            ["mailto:a@example.com"],
        )
        self.assertIs(preview["htmlMatchesBody"], True)

    def test_empty_body_marks_html_only(self) -> None:
        preview = self._preview("<p>只有HTML</p>", body="")
        self.assertIs(preview.get("htmlOnly"), True)
        self.assertNotIn("htmlMatchesBody", preview)

    def test_whitespace_body_marks_html_only(self) -> None:
        preview = self._preview("<p>只有HTML</p>", body="   \n")
        self.assertIs(preview.get("htmlOnly"), True)
        self.assertNotIn("htmlMatchesBody", preview)


class OldVersionRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a1-html-old-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.db_path = self.root / "daemon" / "events.db"
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root),
                "MCP_ENABLED": "0",
                "OPENAI_API_KEY": "",
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "NOTIFY_DESKTOP": "0",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _insert_row(self, parked_id: str, preview: dict) -> None:
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "INSERT INTO parked_actions("
                "id, session_id, tool, params, preview, trigger, created_at, "
                "expires_at, status, result"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
                (
                    parked_id,
                    "s1",
                    "mail_send",
                    json.dumps(
                        {"to": "a@example.com", "subject": "s", "body": "b"}
                    ),
                    json.dumps(preview),
                    "timeout",
                    1797292800.0,
                    4102444800.0,
                    "pending",
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def test_version_2_mail_pending_row_fails_after_upgrade(self) -> None:
        parked_store.ensure_schema(self.db_path)
        self._insert_row(
            "v2-row",
            {"kind": "mail_send", "version": 2, "recipients": [], "subject": "s"},
        )
        self._insert_row(
            "current-row",
            {
                "kind": "mail_send",
                "version": approval_previews.MAIL_PREVIEW_VERSION,
                "recipients": [],
                "subject": "s",
            },
        )
        parked_store.recover_on_startup(db_path=self.db_path)
        rows = {
            row["id"]: row
            for row in parked_store.list_parked(db_path=self.db_path)
        }
        self.assertEqual(rows["v2-row"]["status"], "failed")
        self.assertEqual(rows["v2-row"]["result"], PREVIEW_UPDATED_RESULT)
        self.assertEqual(rows["current-row"]["status"], "pending")


class CliHtmlHiddenPrintTests(_HtmlPreviewBase):
    def _run_cli(self, params: dict) -> str:
        from cli import app as cli_app

        outputs: list[str] = []
        stdin = SimpleNamespace(isatty=lambda: True)
        with (
            mock.patch.object(cli_app.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value="n"),
            mock.patch(
                "builtins.print",
                side_effect=lambda *args, **kwargs: outputs.append(
                    " ".join(str(arg) for arg in args)
                ),
            ),
        ):
            decision = cli_app._terminal_approval_handler(
                "mail_send",
                params,
                {"data": {"needs_confirmation": True}},
            )
        self.assertEqual(decision, "deny")
        return "\n".join(outputs)

    def test_cli_prints_hidden_and_resources_sections(self) -> None:
        rendered = self._run_cli(
            {
                "to": "a@example.com",
                "subject": "主题",
                "body": "纯文本正文",
                "html_body": (
                    "<p>可见文字</p><!--CLI_HIDDEN_MARKER-->"
                    '<img src="https://evil.test/cli.png">'
                ),
            }
        )
        self.assertIn("HTML 隐藏文字", rendered)
        self.assertIn("CLI_HIDDEN_MARKER", rendered)
        self.assertIn("链接与资源地址", rendered)
        self.assertIn("https://evil.test/cli.png", rendered)

    def test_cli_shows_html_only_when_body_empty(self) -> None:
        rendered = self._run_cli(
            {
                "to": "a@example.com",
                "subject": "主题",
                "body": "",
                "html_body": "<p>只有HTML</p>",
            }
        )
        self.assertIn("只有 HTML 正文", rendered)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
