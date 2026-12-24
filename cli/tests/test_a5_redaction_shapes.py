"""A5：脱敏残余形态。

覆盖第五轮列出的漏网形态：空格分隔的 ``--password`` 一类选项、
``curl -uuser:pass``、``PGPASSWORD=``、中文键、XML 标签、Slack 与
Google API 密钥固定前缀；同时保护回归项、排除写法与第四轮不误报清单。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import agent.graph  # noqa: F401,E402 - 按生产入口先导入 graph
from agent import logging_setup  # noqa: E402

# 第四轮 A4 的不误报清单，原样保留。
_UNCHANGED = (
    "find . -print",
    "tokens: 1186",
    "max_tokens=1024",
    "bypass_proxy=true",
    "pass_rate: 0.95",
    "token_count: 1186",
    "max_token=4096",
    "PWD=/home/u/proj",
    "OLDPWD=/tmp",
    "passenger=abcdefg",
    "pass_count=12",
    "bypass=true",
)

# 排除的写法：选项名更长、下一个参数以 -- 开头、sudoers 与 shell 变量。
_EXCLUDED = (
    "--password-file /tmp/a5-pw-file",
    "--passwordless true",
    "--no-password --verbose",
    "--secret-ref /tmp/a5-secret-ref",
    "--token --verbose",
    "--secret --dry-run",
    "--api-key --quiet",
    "--password --verbose",
    "NOPASSWD: /usr/bin/systemctl",
    "PWD=/home/u/proj",
    "OLDPWD=/tmp",
)

# AIza + 35 位 [0-9A-Za-z_-]，共 39 字符。
_GOOGLE_KEY = "AIzaSyA5GoogleApiKey0123456789abcdefghi"


class A5RedactionShapeTests(unittest.TestCase):
    def _assert_redacted(self, text: str, raw: str) -> None:
        redacted = logging_setup.redact_text(text)
        self.assertNotIn(raw, redacted)
        self.assertIn("***", redacted)

    def test_space_separated_secret_options(self) -> None:
        cases = (
            ("--password A5OptPw42", "A5OptPw42"),
            ("--passwd A5Passwd42", "A5Passwd42"),
            ("--token A5TokenVal42", "A5TokenVal42"),
            ("--secret A5SecretVal42", "A5SecretVal42"),
            ("--api-key A5ApiKeyVal42", "A5ApiKeyVal42"),
            ('cmd --password "A5 Opt Pass 42"', "A5 Opt Pass 42"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_curl_user_without_space(self) -> None:
        self._assert_redacted(
            "curl -uadmin:A5CurlNoSpace42 https://example.com",
            "A5CurlNoSpace42",
        )
        self._assert_redacted(
            "curl -uadmin:A5CurlNoSpace43 -s https://example.com",
            "A5CurlNoSpace43",
        )

    def test_key_name_ending_with_password(self) -> None:
        self._assert_redacted("PGPASSWORD=A5PgPass42 psql -h db", "A5PgPass42")
        self._assert_redacted("export PGPASSWORD='A5 Pg Pass 42'", "A5 Pg Pass 42")

    def test_chinese_key_value(self) -> None:
        cases = (
            ("密码=A5CnPass42", "A5CnPass42"),
            ("口令：A5CnKou42", "A5CnKou42"),
            ("密钥=A5CnKey42", "A5CnKey42"),
            ("令牌：A5CnToken42", "A5CnToken42"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_xml_tag_content(self) -> None:
        cases = (
            ("<password>A5XmlPass42</password>", "A5XmlPass42"),
            ("<secret>A5XmlSecret42</secret>", "A5XmlSecret42"),
            ("<token>A5XmlToken42</token>", "A5XmlToken42"),
            ("<apiKey>A5XmlApi42</apiKey>", "A5XmlApi42"),
            ('<password type="raw">A5XmlRaw42</password>', "A5XmlRaw42"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_slack_token_prefix(self) -> None:
        cases = (
            ("slack token xoxb-A5SlackToken42", "A5SlackToken42"),
            ("slack token xoxa-A5SlackToken43", "A5SlackToken43"),
            ("slack token xoxp-A5SlackToken44", "A5SlackToken44"),
            ("slack token xoxr-A5SlackToken45", "A5SlackToken45"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_google_api_key_prefix(self) -> None:
        self.assertEqual(len(_GOOGLE_KEY), 39)
        self._assert_redacted(f"key={_GOOGLE_KEY}", _GOOGLE_KEY)

    def test_a4_regression_protections(self) -> None:
        cases = (
            ("MYSQL_PWD=A5MysqlPwd42", "A5MysqlPwd42"),
            ('"api_key" : "A5JsonKey42"', "A5JsonKey42"),
            ("--password=X1234", "X1234"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_excluded_shapes_are_unchanged(self) -> None:
        for text in _EXCLUDED:
            with self.subTest(text=text):
                self.assertEqual(logging_setup.redact_text(text), text)

    def test_a4_non_secret_shapes_are_unchanged(self) -> None:
        for text in _UNCHANGED:
            with self.subTest(text=text):
                self.assertEqual(logging_setup.redact_text(text), text)

    def test_curl_combined_short_options_with_u(self) -> None:
        self._assert_redacted(
            "curl -sSu user:A5CurlCombo42 https://example.com",
            "A5CurlCombo42",
        )
        self._assert_redacted(
            "curl -sSuuser:A5CurlCombo43 https://example.com",
            "A5CurlCombo43",
        )
        self._assert_redacted(
            "curl -ksS -u user:A5CurlCombo44 https://example.com",
            "A5CurlCombo44",
        )

    def test_xml_namespace_extra_tags_and_cdata(self) -> None:
        cases = (
            ("<access_token>A5XmlAccess42</access_token>", "A5XmlAccess42"),
            ("<refresh_token>A5XmlRefresh42</refresh_token>", "A5XmlRefresh42"),
            ("<client_secret>A5XmlClient42</client_secret>", "A5XmlClient42"),
            ("<api_key>A5XmlApiKey42</api_key>", "A5XmlApiKey42"),
            ("<apikey>A5XmlApikey42</apikey>", "A5XmlApikey42"),
            (
                "<ns:password>A5XmlNs42</ns:password>",
                "A5XmlNs42",
            ),
            ("<ns:token>A5XmlNsToken42</ns:token>", "A5XmlNsToken42"),
            (
                "<token><![CDATA[A5XmlCdata42]]></token>",
                "A5XmlCdata42",
            ),
            (
                '<password><![CDATA[A5XmlCdataPass42]]></password>',
                "A5XmlCdataPass42",
            ),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_xapp_token_prefix(self) -> None:
        self._assert_redacted(
            "slack app token xapp-1-A5XappToken42-abcdef123456",
            "A5XappToken42",
        )

    def test_chinese_key_shi_wei_forms(self) -> None:
        cases = (
            ("密码是A5CnShi42", "A5CnShi42"),
            ("口令是A5CnKouShi42", "A5CnKouShi42"),
            ("密码为A5CnWei42", "A5CnWei42"),
            ("口令为A5CnKouWei42", "A5CnKouWei42"),
            ("密码是：A5CnShiColon42", "A5CnShiColon42"),
            ("密码为：A5CnWeiColon42", "A5CnWeiColon42"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_chinese_key_false_positives_unchanged(self) -> None:
        cases = (
            "忘记密码：请点击链接重置",
            "密码：已重置",
            "忘记口令：请点击链接重置",
            "密码是：请点击链接重置",
            "密码为：已重置",
            "密码：“请点击链接重置”",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(logging_setup.redact_text(text), text)

    def test_chinese_key_quoted_and_numeric_values_redacted(self) -> None:
        cases = (
            ("密码：张三1990", "张三1990"),
            ("密码：“A5CnQuoted42”", "A5CnQuoted42"),
            ("密码：「A5CnBracket42」", "A5CnBracket42"),
            ("密码：（A5CnParen42）", "A5CnParen42"),
            ("密码：“abcd1234”", "abcd1234"),
            ("密码：「abcd1234」", "abcd1234"),
            ("密码为abcd1234", "abcd1234"),
            ("密码是：abcd1234", "abcd1234"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_fullwidth_chinese_password_redacted(self) -> None:
        cases = (
            ("密码：ａｂｃｄ１２３４", "ａｂｃｄ１２３４"),
            ("口令：ＡＢＣＤ１２３４", "ＡＢＣＤ１２３４"),
            ("密码：ａｂｃｄ１２３４", "ａｂｃｄ１２３４"),
        )
        for text, raw in cases:
            with self.subTest(text=text):
                self._assert_redacted(text, raw)

    def test_docker_login_p_redacted(self) -> None:
        self._assert_redacted(
            "docker login -u admin -p A5DockerLogin42 registry.example.com",
            "A5DockerLogin42",
        )

    def test_podman_login_p_redacted(self) -> None:
        self._assert_redacted(
            "podman login -u admin -p A5PodmanLogin42 registry.example.com",
            "A5PodmanLogin42",
        )

    def test_redis_cli_password_redacted(self) -> None:
        self._assert_redacted("redis-cli -a A5RedisPass42", "A5RedisPass42")
        self._assert_redacted(
            "redis-cli -h 127.0.0.1 --pass A5RedisPass43", "A5RedisPass43"
        )

    def test_zip_p_password_redacted(self) -> None:
        self._assert_redacted(
            "zip -r out.zip secret.txt -P A5ZipPass42", "A5ZipPass42"
        )

    def test_unzip_p_password_redacted(self) -> None:
        self._assert_redacted("unzip -P A5UnzipPass42 out.zip", "A5UnzipPass42")

    def test_7z_attached_p_password_redacted(self) -> None:
        self._assert_redacted(
            "7z a -p{{SECRET_q9w8e7r6t5}} out.7z secret.txt",
            "{{SECRET_q9w8e7r6t5}}",
        )

    def test_htpasswd_b_password_redacted(self) -> None:
        self._assert_redacted(
            "htpasswd -b /etc/nginx/.htpasswd alice A5Htpasswd42",
            "A5Htpasswd42",
        )

    def test_openssl_enc_k_password_redacted(self) -> None:
        self._assert_redacted(
            "openssl enc -aes-256-cbc -k A5OpensslKey42 -in a.txt -out b.enc",
            "A5OpensslKey42",
        )

    def test_aws_configure_set_secret_redacted(self) -> None:
        self._assert_redacted(
            "aws configure set aws_secret_access_key A5AwsSecret42",
            "A5AwsSecret42",
        )

    def test_short_flags_false_positives_unchanged(self) -> None:
        cases = (
            "docker run -p 8080:80 nginx",
            "grep -a pattern file.txt",
            "ls -a",
            "cp -P source.txt dest.txt",
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(logging_setup.redact_text(text), text)

    def test_parked_mail_preview_keeps_normal_body_sentence(self) -> None:
        from tools import approval_previews

        with tempfile.TemporaryDirectory(prefix="a5-redact-preview-") as temp:
            with mock.patch.dict(os.environ, {"DATA_DIR": temp}, clear=False):
                preview = approval_previews.build_parked_preview(
                    "mail_send",
                    {
                        "to": "a@example.com",
                        "subject": "账号通知",
                        "body": "忘记密码：请点击链接重置",
                    },
                    context={
                        "account": "alpha",
                        "recipients": ["a@example.com"],
                        "resolved_from": [""],
                    },
                )
        assert isinstance(preview, dict)
        self.assertEqual(preview.get("body"), "忘记密码：请点击链接重置")


if __name__ == "__main__":
    unittest.main()
