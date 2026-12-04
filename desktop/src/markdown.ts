// 模型输出 → HTML 的唯一出口：marked 解析后必须过 DOMPurify。
// 任何 dangerouslySetInnerHTML 只能使用 renderMarkdown 的返回值。

import DOMPurify from "dompurify";
import { marked } from "marked";

// marked 同步模式，避免流式渲染闪烁。
marked.setOptions({ async: false, gfm: true, breaks: true });

/** 需要从渲染内容里抹掉的敏感串（daemon 令牌）。 */
let secrets: string[] = [];

export function setRedactionSecrets(values: Array<string | null | undefined>): void {
  secrets = values.filter((v): v is string => typeof v === "string" && v.length >= 8);
}

/** 把已登记的秘密替换成 ***（纯文本层，先于 markdown 解析）。 */
export function redactSecrets(text: string): string {
  let out = text;
  for (const secret of secrets) out = out.split(secret).join("***");
  return out;
}

export function sanitizeHtml(html: string): string {
  return DOMPurify.sanitize(html, {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["style", "form", "iframe", "object", "embed", "script"],
    FORBID_ATTR: ["style"],
    ALLOW_DATA_ATTR: false,
  });
}

// 外链强制 noopener，避免 window.opener 逃逸。
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName !== "A") return;
  const href = node.getAttribute("href") ?? "";
  if (!/^https?:/i.test(href)) return;
  node.setAttribute("target", "_blank");
  node.setAttribute("rel", "noopener noreferrer");
});

/** markdown → 安全 HTML。令牌回显会被抹掉。 */
export function renderMarkdown(text: string): string {
  const raw = marked.parse(redactSecrets(text), { async: false }) as string;
  return sanitizeHtml(raw);
}