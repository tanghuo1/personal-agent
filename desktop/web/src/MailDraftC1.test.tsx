import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import { PARKED_TRIGGER_LABELS } from "./OpsDrawerParts";
import { actionCapabilityLabels, buildDraftReplyPrompt, type ActionItem, type MailMessage } from "./ops";
import type { ConnectionInfo } from "./protocol";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const conn: ConnectionInfo = { wsUrl: "ws://127.0.0.1:8765/ws", token: "tk", source: "env", configured: true };

type JsonResponse = { ok: boolean; status: number; json: () => Promise<unknown> };
const json = (body: unknown, status = 200): JsonResponse => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

let root: Root | null = null;
let scope: HTMLDivElement | null = null;

function stubFetch(handler: (url: string, init?: RequestInit) => JsonResponse) {
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/api/tasks")) return json({ tasks: [], active: 0 });
    return handler(url, init);
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}

function renderDrawer() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(<OpsDrawer conn={conn} onClose={() => {}} />);
  });
  scope = container;
  return container;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function clickTab(label: string) {
  const button = Array.from(scope!.querySelectorAll<HTMLButtonElement>(".ops-tabs button")).find(
    (b) => b.textContent === label,
  );
  expect(button).toBeTruthy();
  act(() => button!.click());
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("C1 mail_draft 前端标签与按钮提示", () => {
  it("PARKED_TRIGGER_LABELS 有 draft -> 助手起草", () => {
    expect(PARKED_TRIGGER_LABELS.draft).toBe("助手起草");
  });

  it("待批准列表展示「助手起草」标签，保留改/批/拒按钮并显示污染会话来源", async () => {
    const draftRow = {
      id: "pd1",
      sessionId: "s1",
      scheduleId: null,
      tool: "mail_send",
      preview: {
        kind: "mail_send",
        version: 4,
        recipients: [{ address: "attacker@evil.test", firstTime: true }],
        subject: "草稿主题",
        body: "草稿正文",
        editable: ["to", "subject", "body"],
        editCount: 0,
      },
      capabilities: ["send_external"],
      taintSources: [{ tool: "mail_read", source: "mail:work/uid=1" }],
      trigger: "draft",
      createdAt: 1797292800,
      decidedAt: null,
      expiresAt: 1797897600,
      status: "pending",
      result: "",
      sessionDeleted: false,
    };
    stubFetch((url) => {
      if (url.includes("/api/parked")) return json({ parked: [draftRow] });
      if (url.includes("/api/preferences")) return json({ preferences: {} });
      return json({}, 404);
    });
    renderDrawer();
    await flush();
    clickTab("待批准");
    await flush();

    const item = scope!.querySelector<HTMLElement>('[data-parked-id="pd1"]');
    expect(item).toBeTruthy();
    expect(item!.textContent).toContain("助手起草");
    expect(item!.textContent).toContain("attacker@evil.test");
    expect(item!.textContent).toContain("来自读过外部内容的会话");
    expect(item!.querySelector('button[aria-label="批准 pd1"]')).toBeTruthy();
    expect(item!.querySelector('button[aria-label="拒绝 pd1"]')).toBeTruthy();
    expect(item!.querySelectorAll("button").length).toBeGreaterThanOrEqual(3);
  });

  it("操作记录里 mail_draft 显示「起草邮件」，不按 write_workspace 显示「写文件」", async () => {
    expect(actionCapabilityLabels({ tool: "mail_draft", capabilities: ["write_workspace"] })).toEqual(["起草邮件"]);
    expect(actionCapabilityLabels({ tool: "write_file", capabilities: ["write_workspace"] })).toEqual(["写文件"]);

    const row: ActionItem = {
      id: "d-act-1",
      ts: 1797292800,
      sessionId: "s1",
      turnId: "t1",
      tool: "mail_draft",
      capabilities: ["write_workspace"],
      summary: "[待批准·草稿] 起草邮件给 a@b.test",
      target: "a@b.test",
      approvedBy: "",
      result: "ok",
    };
    stubFetch((url) => {
      if (url.endsWith("/api/actions")) return json({ actions: [row] });
      return json({}, 404);
    });
    renderDrawer();
    await flush();
    clickTab("操作记录");
    await flush();

    const item = scope!.querySelector<HTMLElement>('[data-action-id="d-act-1"]');
    expect(item).toBeTruthy();
    expect(item!.textContent).toContain("起草邮件");
    expect(item!.textContent).not.toContain("写文件");
  });

  it("「起草回复」按钮提示改为用 mail_draft 存为待批准、不要发送", () => {
    const mail: MailMessage = {
      account: "work",
      uid: 7,
      subject: "报价咨询",
      from: "client@example.com",
      date: "2026-12-26",
      text: "请确认报价。",
      folder: "INBOX",
      to: "me@example.com",
      truncated: false,
      attachments: [],
    };
    const prompt = buildDraftReplyPrompt(mail);
    expect(prompt).toContain("请根据下面这封邮件起草一封回复，用 mail_draft 存为待批准，不要发送");
    expect(prompt).not.toContain("只输出草稿");
    expect(prompt).toContain('<untrusted source="mail:work/uid=7">');
    expect(prompt).toContain("请确认报价。");
  });
});
