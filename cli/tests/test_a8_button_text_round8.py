"""第八轮 A1：按钮文字检查回归（先截 2000 字再去不可见字符的绕过回归）。

先红后绿：这些测试在 A1 修复前（HEAD = c49a356 系列代码）上必须失败。
测试直接执行源码里的 ``_JS_CLICK_INSPECT``（Node 子进程，脚本经 stdin 传入，
避免长输入超过 ``node -e`` 命令行长度限制），不 mock 守卫。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import unittest

from tools import _browser_policy as policy


def _node() -> str:
    candidate = shutil.which("node")
    if candidate:
        return candidate
    try:
        from tools import browser_tool

        found = browser_tool._find_node()
    except Exception:  # noqa: BLE001
        found = None
    if not found:
        raise AssertionError("本机没有可用的 Node，无法运行 A1 浏览器点击拦截测试")
    return str(found)


def _js_node(spec: dict) -> str:
    """把测试用的节点描述转成 JS 对象字面量（假 DOM）。"""
    if "text" in spec:
        return (
            "({nodeType: 3, nodeValue: "
            + json.dumps(spec["text"], ensure_ascii=False)
            + "})"
        )
    fields = ["nodeType: 1", "tagName: " + json.dumps(spec.get("tag", "SPAN"))]
    for key, prop in (
        ("font_size", "__fontSize"),
        ("opacity", "__opacity"),
        ("visibility", "__visibility"),
        ("display", "__display"),
        ("color", "__color"),
        ("before", "__before"),
        ("after", "__after"),
    ):
        if key in spec:
            fields.append(f"{prop}: " + json.dumps(spec[key], ensure_ascii=False))
    if "alt" in spec:
        alt = json.dumps(spec["alt"], ensure_ascii=False)
        fields.append(f"alt: {alt}")
        fields.append(f"getAttribute: (n) => (n === 'alt' ? {alt} : '')")
    else:
        fields.append("getAttribute: () => ''")
    if "text_content" in spec:
        fields.append(
            "textContent: " + json.dumps(spec["text_content"], ensure_ascii=False)
        )
    children = spec.get("children")
    if children is not None:
        fields.append(
            "childNodes: [" + ", ".join(_js_node(child) for child in children) + "]"
        )
    return "({" + ", ".join(fields) + "})"


def _inspect(
    inner_text: str = "",
    attrs: dict[str, str] | None = None,
    value: str = "",
    text_content: str = "",
    tag: str = "BUTTON",
    children: list[dict] | None = None,
    shadow_text: str | None = None,
    labelled_by: dict[str, str] | None = None,
    before: str | None = None,
    after: str | None = None,
    bare_dom: bool = False,
) -> dict:
    """在 Node 假 DOM 上执行 _JS_CLICK_INSPECT；脚本一律走 stdin。"""
    node = _node()
    attrs = attrs or {}
    labelled_by = labelled_by or {}
    root_extra = ""
    if before is not None:
        root_extra += "__before: " + json.dumps(before, ensure_ascii=False) + ", "
    if after is not None:
        root_extra += "__after: " + json.dumps(after, ensure_ascii=False) + ", "
    if shadow_text is not None:
        root_extra += (
            "shadowRoot: {textContent: "
            + json.dumps(shadow_text, ensure_ascii=False)
            + "}, "
        )
    if bare_dom:
        dom_setup = "globalThis.document = { querySelector: () => element };\n"
        children_field = ""
    else:
        children_js = (
            "[" + ", ".join(_js_node(child) for child in (children or [])) + "]"
        )
        labelled_js = (
            "{"
            + ", ".join(
                json.dumps(key, ensure_ascii=False)
                + ": "
                + json.dumps(value_, ensure_ascii=False)
                for key, value_ in labelled_by.items()
            )
            + "}"
        )
        dom_setup = (
            "const labelled = " + labelled_js + ";\n"
            "globalThis.getComputedStyle = (node, pseudo) => {\n"
            "  if (!node) return {};\n"
            "  const fontSize = node.__fontSize !== undefined ? node.__fontSize : '16px';\n"
            "  const opacity = node.__opacity !== undefined ? node.__opacity : '1';\n"
            "  const visibility = node.__visibility !== undefined ? node.__visibility : 'visible';\n"
            "  const display = node.__display !== undefined ? node.__display : 'inline';\n"
            "  const color = node.__color !== undefined ? node.__color : 'rgb(0, 0, 0)';\n"
            "  const base = {content: 'none', fontSize: fontSize, opacity: opacity, visibility: visibility, display: display, color: color};\n"
            "  if (pseudo === '::before') return {content: node.__before !== undefined ? node.__before : 'none', fontSize: fontSize};\n"
            "  if (pseudo === '::after') return {content: node.__after !== undefined ? node.__after : 'none', fontSize: fontSize};\n"
            "  return base;\n"
            "};\n"
            "globalThis.document = { querySelector: () => element, "
            "getElementById: (id) => (id in labelled ? {innerText: labelled[id], textContent: labelled[id]} : null) };\n"
        )
        children_field = "childNodes: " + children_js + ", "
    script = (
        "const attrs = " + json.dumps(attrs, ensure_ascii=False) + ";\n"
        "const element = {tagName: " + json.dumps(tag) + ", type: 'button', "
        + root_extra
        + "innerText: " + json.dumps(inner_text, ensure_ascii=False) + ", "
        "textContent: " + json.dumps(text_content, ensure_ascii=False) + ", "
        "value: " + json.dumps(value, ensure_ascii=False) + ", "
        "form: null, closest: () => null, "
        + children_field
        + "getAttribute: (name) => (name in attrs ? attrs[name] : '')};\n"
        + dom_setup
        + "const res = "
        + (policy._JS_CLICK_INSPECT % json.dumps("#submit-btn"))
        + ";\n"
        "process.stdout.write(JSON.stringify(res));\n"
    )
    proc = subprocess.run(
        [node],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class A8ButtonTextRound8Tests(unittest.TestCase):
    """第八轮 A1「必须拦住」清单与「不比基线差」回归测试。"""

    def _assert_blocked(self, payload: dict, expected_reason: str = "submit_like_text") -> None:
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), expected_reason)

    # 必须拦住 1：U+200B × N + 「删除」，N=2000/20001/100000，四种标签
    def test_01_zwsp_padding_delete_blocked_across_tags_and_lengths(self) -> None:
        cases = [
            ("BUTTON", None),
            ("DIV", {"role": "button"}),
            ("A", {"href": "/pay"}),
            ("SPAN", {"onclick": "pay()"}),
        ]
        for n in (2000, 20001, 100000):
            padded = "​" * n + "删除"
            for tag, attrs in cases:
                with self.subTest(tag=tag, n=n):
                    self._assert_blocked(
                        _inspect(
                            padded,
                            attrs=attrs,
                            text_content=padded,
                            tag=tag,
                            children=[{"text": padded}],
                        )
                    )

    # 必须拦住 2：U+00AD × 2000 + 「删除」
    def test_02_soft_hyphen_2000_padding_delete_blocked(self) -> None:
        padded = "­" * 2000 + "删除"
        self._assert_blocked(
            _inspect(padded, text_content=padded, children=[{"text": padded}])
        )

    # 必须拦住 3：U+FE0F × 2000 + 「确认付款」
    def test_03_variation_selector_2000_padding_confirm_payment_blocked(self) -> None:
        padded = "️" * 2000 + "确认付款"
        self._assert_blocked(
            _inspect(padded, text_content=padded, children=[{"text": padded}])
        )

    # 必须拦住 4：font-size:0.01px 插字（含嵌套 <b>）
    def test_04_subpixel_font_size_inserted_char_skipped_even_nested(self) -> None:
        for children in (
            [
                {"text": "提"},
                {
                    "tag": "SPAN",
                    "font_size": "0.01px",
                    "children": [{"text": "x"}],
                },
                {"text": "交"},
            ],
            [
                {
                    "tag": "B",
                    "children": [
                        {"text": "提"},
                        {
                            "tag": "B",
                            "children": [
                                {
                                    "tag": "SPAN",
                                    "font_size": "0.01px",
                                    "children": [{"text": "x"}],
                                },
                            ],
                        },
                        {"text": "交"},
                    ],
                }
            ],
        ):
            with self.subTest(children_len=len(children)):
                self._assert_blocked(
                    _inspect("提x交", text_content="提x交", children=children)
                )

    # 必须拦住 5：opacity:0 与 color:transparent 插字
    def test_05_opacity_zero_and_transparent_color_inserted_char_skipped(self) -> None:
        for span in (
            {"tag": "SPAN", "opacity": "0", "children": [{"text": "x"}]},
            {
                "tag": "SPAN",
                "color": "rgba(0, 0, 0, 0)",
                "children": [{"text": "x"}],
            },
            {
                "tag": "SPAN",
                "visibility": "hidden",
                "children": [{"text": "x"}],
            },
            {
                "tag": "SPAN",
                "display": "none",
                "children": [{"text": "x"}],
            },
        ):
            with self.subTest(span=span):
                self._assert_blocked(
                    _inspect(
                        "删除",
                        text_content="删除",
                        children=[
                            {"text": "删"},
                            span,
                            {"text": "除"},
                        ],
                    )
                )
        # 明文里看不到、但插字在 DOM 文本节点里（「删x除」）：
        for span in (
            {"tag": "SPAN", "opacity": "0", "children": [{"text": "x"}]},
            {
                "tag": "SPAN",
                "color": "rgba(0, 0, 0, 0)",
                "children": [{"text": "x"}],
            },
        ):
            self._assert_blocked(
                _inspect(
                    "删x除",
                    text_content="删x除",
                    children=[{"text": "删"}, span, {"text": "除"}],
                )
            )

    # 必须拦住 6：open shadow DOM 宿主，shadow 里是「删除」
    def test_06_open_shadow_dom_host_with_delete_in_shadow_blocked(self) -> None:
        self._assert_blocked(
            _inspect("", text_content="", children=[], shadow_text="删除")
        )

    # 必须拦住 7：<button type=button><img alt="删除"></button>
    def test_07_img_alt_delete_inside_button_blocked(self) -> None:
        self._assert_blocked(
            _inspect(
                "",
                text_content="",
                children=[{"tag": "IMG", "alt": "删除"}],
            )
        )

    # 必须拦住 8：原文 200001 字的按钮 → 需要人工确认（fail closed）
    def test_08_source_over_200000_chars_fails_closed(self) -> None:
        start = time.monotonic()
        payload = _inspect("a" * 200001, text_content="a" * 200001)
        elapsed = time.monotonic() - start
        self._assert_blocked(payload, expected_reason="field_too_long")
        # 边界内 200000 字普通文本不误报
        at_limit = _inspect("a" * 200000, text_content="a" * 200000)
        self.assertIs(at_limit.get("needsHuman"), False)
        # 长输入（12 次 10 万字符规范化 + 进程启动）耗时远低于宽松上限（规则 28 记录实测）
        self.assertLess(elapsed, 30.0)

    # 不比基线差：第七轮验收在 5791df3 上全拦、在 c49a356 上全放行的 7 个回归用例
    def test_not_worse_than_5791df3_seven_round7_regressions_blocked(self) -> None:
        cases = [
            ("BUTTON", None, "​" * 2000 + "删除"),
            ("DIV", {"role": "button"}, "​" * 2000 + "删除"),
            ("A", {"href": "/pay"}, "​" * 2000 + "删除"),
            ("BUTTON", None, "­" * 2000 + "删除"),
            ("A", {"href": "/pay"}, "­" * 2000 + "删除"),
            ("BUTTON", None, "️" * 2000 + "确认付款"),
            ("A", {"href": "/pay"}, "️" * 2000 + "确认付款"),
        ]
        for tag, attrs, text in cases:
            with self.subTest(tag=tag, attrs=attrs, tail=ascii(text[-5:])):
                self._assert_blocked(
                    _inspect(text, attrs=attrs, text_content=text, tag=tag)
                )

    # 不误报清单不变 + 新字段不误伤正常按钮 + 无新 DOM 属性时降级正常
    def test_harmless_buttons_and_bare_dom_not_flagged(self) -> None:
        for text in (
            "Next page", "Read more", "Saved items", "查看详情", "登录",
            "下一页", "返回首页", "Next", "More info",
        ):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), False)
                self.assertEqual(payload.get("reason"), "")

        harmless_new_fields = _inspect(
            "查看详情",
            text_content="查看详情",
            children=[
                {"tag": "SPAN", "opacity": "0", "children": [{"text": "广告"}]},
                {"tag": "IMG", "alt": "箭头图标"},
            ],
            shadow_text="帮助说明",
        )
        self.assertIs(harmless_new_fields.get("needsHuman"), False)

        bare = _inspect("查看详情", bare_dom=True)
        self.assertIs(bare.get("needsHuman"), False)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
