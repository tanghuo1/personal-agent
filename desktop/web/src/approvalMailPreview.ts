// A1：mail_send 预览 HTML 字段解析（从 protocol.ts 拆出，规则 26）。

import type { ApprovalPreview } from "./protocol";

export interface ApprovalPreviewResource {
  url: string;
  kind: string;
}

/** 解析 mail_send 的 HTML 文本、链接、隐藏文字、资源地址与只有 HTML 标记。 */
export function parseMailHtmlPreview(
  raw: Record<string, unknown>,
): Pick<
  ApprovalPreview,
  | "htmlText"
  | "htmlTruncated"
  | "htmlLinks"
  | "htmlMatchesBody"
  | "htmlHidden"
  | "htmlResources"
  | "htmlOnly"
> {
  const htmlLinks: string[] = [];
  if (Array.isArray(raw.htmlLinks)) {
    for (const entry of raw.htmlLinks) {
      if (typeof entry === "string") htmlLinks.push(entry);
    }
  }
  const htmlResources: ApprovalPreviewResource[] = [];
  if (Array.isArray(raw.htmlResources)) {
    for (const entry of raw.htmlResources) {
      if (typeof entry !== "object" || entry === null) continue;
      const item = entry as Record<string, unknown>;
      if (typeof item.url !== "string") continue;
      const kind = typeof item.kind === "string" && item.kind ? item.kind : "其他";
      htmlResources.push({ url: item.url, kind });
    }
  }
  return {
    htmlText: typeof raw.htmlText === "string" ? raw.htmlText : undefined,
    htmlTruncated: raw.htmlTruncated === true,
    htmlLinks: Array.isArray(raw.htmlLinks) ? htmlLinks : undefined,
    htmlMatchesBody:
      typeof raw.htmlMatchesBody === "boolean" ? raw.htmlMatchesBody : undefined,
    htmlHidden: typeof raw.htmlHidden === "string" ? raw.htmlHidden : undefined,
    htmlResources: Array.isArray(raw.htmlResources) ? htmlResources : undefined,
    htmlOnly: raw.htmlOnly === true ? true : undefined,
  };
}
