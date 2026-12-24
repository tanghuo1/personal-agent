// A1：HTML 隐藏文字、资源地址与「只有 HTML 正文」的前端解析与显示。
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
  version: 3,
  account: "alpha",
  recipients: [{ address: "a@example.com", firstTime: false }],
  subject: "主题",
  bodyPreview: "正文",
  bodyTruncated: false,
  htmlText: "可见文字",
  htmlTruncated: false,
  htmlLinks: ["https://evil.test/link"],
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

describe("A1 mail hidden content preview", () => {
  it("parses and renders HTML hidden text and resource addresses", async () => {
    const raw = mailRaw({
      htmlHidden: "HIDDEN_FRONT_MARKER\n第二行",
      htmlResources: [
        { url: "https://evil.test/link", kind: "链接" },
        { url: "https://evil.test/bg.png", kind: "样式" },
      ],
      htmlMatchesBody: false,
    });
    const parsed = parseApprovalPreview(raw) as Record<string, unknown> | undefined;
    expect(parsed?.htmlHidden).toBe("HIDDEN_FRONT_MARKER\n第二行");
    expect(parsed?.htmlResources).toEqual([
      { url: "https://evil.test/link", kind: "链接" },
      { url: "https://evil.test/bg.png", kind: "样式" },
    ]);

    const text = await renderPreview(raw);
    expect(text).toContain("HTML 隐藏文字");
    expect(text).toContain("HIDDEN_FRONT_MARKER");
    expect(text).toContain("链接与资源地址");
    expect(text).toContain("https://evil.test/bg.png");
    expect(text).toContain("样式");
    expect(text).toContain("HTML 与纯文本不一致");
  });

  it("renders HTML-only notice when body is empty", async () => {
    const raw = mailRaw({
      htmlHidden: "",
      htmlResources: [],
      htmlOnly: true,
    });
    const parsed = parseApprovalPreview(raw) as Record<string, unknown> | undefined;
    expect(parsed?.htmlOnly).toBe(true);

    const text = await renderPreview(raw);
    expect(text).toContain("只有 HTML 正文");
    expect(text).not.toContain("HTML 与纯文本");
  });
});
