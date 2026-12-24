"""第七轮 A7：按钮文字残余（2000 字上限、aria-labelledby、伪元素 content、
font-size:0 插字、ruby 注音拆字）。

先红后绿：这些测试在第七轮 A7 改动前的代码上必须失败。
测试直接执行源码里的 ``_JS_CLICK_INSPECT``（Node 子进程），不 mock 守卫。
"""

from __future__ import annotations

import json
import shutil
import subprocess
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
        raise AssertionError("本机没有可用的 Node，无法运行 A7 浏览器点击拦截测试")
    return str(found)


def _js_node(spec: dict) -> str:
    """把测试用的节点描述转成 JS 对象字面量。"""
    if "text" in spec:
        return (
            "({nodeType: 3, nodeValue: "
            + json.dumps(spec["text"], ensure_ascii=False)
            + "})"
        )
    fields = ["nodeType: 1", "tagName: " + json.dumps(spec.get("tag", "SPAN"))]
    if "font_size" in spec:
        fields.append("__fontSize: " + json.dumps(spec["font_size"]))
    if "before" in spec:
        fields.append("__before: " + json.dumps(spec["before"], ensure_ascii=False))
    if "after" in spec:
        fields.append("__after: " + json.dumps(spec["after"], ensure_ascii=False))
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
    labelled_by: dict[str, str] | None = None,
    children: list[dict] | None = None,
    before: str | None = None,
    after: str | None = None,
    bare_dom: bool = False,
) -> dict:
    node = _node()
    attrs = attrs or {}
    labelled_by = labelled_by or {}
    root_extra = ""
    if before is not None:
        root_extra += "__before: " + json.dumps(before, ensure_ascii=False) + ", "
    if after is not None:
        root_extra += "__after: " + json.dumps(after, ensure_ascii=False) + ", "
    if bare_dom:
        dom_setup = (
            "globalThis.document = { querySelector: () => element };\n"
        )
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
            "  if (pseudo === '::before') return {content: node.__before !== undefined ? node.__before : 'none', fontSize: fontSize};\n"
            "  if (pseudo === '::after') return {content: node.__after !== undefined ? node.__after : 'none', fontSize: fontSize};\n"
            "  return {content: 'none', fontSize: fontSize};\n"
            "};\n"
            "globalThis.document = { querySelector: () => element, "
            "getElementById: (id) => (id in labelled ? {innerText: labelled[id], textContent: labelled[id]} : null) };\n"
        )
        children_field = "childNodes: " + children_js + ", "
    script = (
        "const attrs = " + json.dumps(attrs, ensure_ascii=False) + ";\n"
        "const element = {tagName: 'BUTTON', type: 'button', "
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
        [node, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class A7ButtonTextRound7Tests(unittest.TestCase):
    def _assert_blocked(self, payload: dict) -> None:
        self.assertIs(payload.get("needsHuman"), True)
        self.assertEqual(payload.get("reason"), "submit_like_text")

    def test_long_description_over_200_chars_with_trailing_delete_is_blocked(self) -> None:
        long_text = "详情" * 125 + "删除"
        self.assertEqual(len(long_text), 252)
        self.assertGreater(len(long_text), 200)
        self._assert_blocked(_inspect(long_text, text_content=long_text))

    def test_aria_labelledby_points_to_confirm_payment_is_blocked(self) -> None:
        self._assert_blocked(
            _inspect(
                "×",
                text_content="×",
                attrs={"aria-labelledby": "lbl-1"},
                labelled_by={"lbl-1": "确认付款"},
            )
        )

    def test_aria_labelledby_multiple_ids_concatenated(self) -> None:
        self._assert_blocked(
            _inspect(
                "×",
                text_content="×",
                attrs={"aria-labelledby": "lbl-a lbl-b"},
                labelled_by={"lbl-a": "取消", "lbl-b": "删除"},
            )
        )

    def test_pseudo_before_content_delete_on_icon_button_is_blocked(self) -> None:
        self._assert_blocked(_inspect("×", text_content="×", before='"删除"'))

    def test_pseudo_after_content_delete_on_icon_button_is_blocked(self) -> None:
        self._assert_blocked(_inspect("×", text_content="×", after='"删除"'))

    def test_pseudo_content_multiple_quoted_segments_concatenated(self) -> None:
        self._assert_blocked(_inspect("×", text_content="×", before='"删" "除"'))

    def test_font_size_zero_inserted_character_is_skipped(self) -> None:
        self._assert_blocked(
            _inspect(
                "提x交",
                text_content="提x交",
                children=[
                    {"text": "提"},
                    {
                        "tag": "SPAN",
                        "font_size": "0px",
                        "children": [{"text": "x"}],
                    },
                    {"text": "交"},
                ],
            )
        )

    def test_ruby_annotation_is_skipped(self) -> None:
        self._assert_blocked(
            _inspect(
                "删shān除",
                text_content="删shān除",
                children=[
                    {
                        "tag": "RUBY",
                        "children": [
                            {"text": "删"},
                            {
                                "tag": "RT",
                                "children": [{"text": "shān"}],
                            },
                        ],
                    },
                    {"text": "除"},
                ],
            )
        )

    def test_bare_dom_without_new_helpers_still_works(self) -> None:
        payload = _inspect("查看详情", bare_dom=True)
        self.assertIs(payload.get("needsHuman"), False)
        self.assertEqual(payload.get("reason"), "")

    def test_fourth_to_sixth_round_harmless_buttons_unchanged(self) -> None:
        for text in (
            "Next page", "Read more", "Saved items", "查看详情", "登录",
            "下一页", "返回首页", "Next", "More info",
        ):
            with self.subTest(text=text):
                payload = _inspect(text)
                self.assertIs(payload.get("needsHuman"), False)
                self.assertEqual(payload.get("reason"), "")

    def test_harmless_with_pseudo_arrow_and_labelledby_text_not_flagged(self) -> None:
        payload = _inspect(
            "→",
            text_content="→",
            attrs={"aria-labelledby": "lbl-help"},
            labelled_by={"lbl-help": "查看更多"},
            before='"→"',
        )
        self.assertIs(payload.get("needsHuman"), False)
        self.assertEqual(payload.get("reason"), "")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
