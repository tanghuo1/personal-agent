// A3：HTML 分析未完成、隐藏文字截断、白名单不一致原因的前端解析与显示。
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { ApprovalPreviewView } from "./AppParts";
import { parseApprovalPreview } from "./protocol";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

const mailRaw = (extra: Record<string, unknown>) => ({
  kind: "mail_send",
  version: 4,
  account: "alpha",
  recipients: [{ address: "a@example.com", firstTime: false }],
  subject: "主题",
  bodyPreview: "正文",
  bodyTruncated: false,
  htmlText: "可见文字",
  htmlTruncated: false,
  htmlLinks: [],
  attachments: [],
  persist: false,
  ...extra,
});

async function renderPreview(raw: Record<string, unknown>): Promise<string> {
  const parsed = parseApprovalPreview(raw);
  expect(parsed).toBeTruthy();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<ApprovalPreviewView preview={parsed!} />);
  });
  return container.textContent ?? "";
}

describe("A3 mail HTML analysis preview", () => {
  it("parses and renders htmlHiddenTruncated with 已截断 notice", async () => {
    const raw = mailRaw({
      htmlHidden: "隐".repeat(300),
      htmlHiddenTruncated: true,
      htmlMatchesBody: false,
    });
    const parsed = parseApprovalPreview(raw);
    expect(parsed?.htmlHiddenTruncated).toBe(true);

    const text = await renderPreview(raw);
    expect(text).toContain("HTML 隐藏文字（已截断）");
  });

  it("renders htmlAnalysisIncomplete notice and does not show 一致", async () => {
    const raw = mailRaw({
      htmlAnalysisIncomplete: true,
      htmlIncompleteReason: "srcdoc 嵌套超过 3 层",
    });
    const parsed = parseApprovalPreview(raw);
    expect(parsed?.htmlAnalysisIncomplete).toBe(true);
    expect(parsed?.htmlIncompleteReason).toBe("srcdoc 嵌套超过 3 层");

    const text = await renderPreview(raw);
    expect(text).toContain("HTML 分析未完成");
    expect(text).toContain("srcdoc 嵌套超过 3 层");
    expect(text).not.toContain("HTML 与纯文本一致");
  });

  it("renders first mismatch reason when htmlMatchesBody is false", async () => {
    const raw = mailRaw({
      htmlMatchesBody: false,
      htmlMismatchReason: "含不在白名单里的标签 script",
    });
    const parsed = parseApprovalPreview(raw);
    expect(parsed?.htmlMismatchReason).toBe("含不在白名单里的标签 script");

    const text = await renderPreview(raw);
    expect(text).toContain("HTML 与纯文本不一致");
    expect(text).toContain("含不在白名单里的标签 script");
  });

  it("keeps new fields optional on old previews without them", async () => {
    const raw = mailRaw({ htmlHidden: "无", htmlMatchesBody: true });
    const parsed = parseApprovalPreview(raw);
    expect(parsed?.htmlHiddenTruncated).toBeUndefined();
    expect(parsed?.htmlAnalysisIncomplete).toBeUndefined();
    expect(parsed?.htmlMismatchReason).toBeUndefined();

    const text = await renderPreview(raw);
    expect(text).toContain("HTML 与纯文本一致");
    expect(text).not.toContain("已截断");
    expect(text).not.toContain("分析未完成");
  });
});
