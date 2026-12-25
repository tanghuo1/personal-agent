// 第七轮 C1：待批准「改完再批」前端测试（表单只出现可改字段、提交刷新预览、已修改留痕）。

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import { normalizeParked } from "./ops";
import type { ConnectionInfo } from "./protocol";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const conn: ConnectionInfo = {
  wsUrl: "ws://127.0.0.1:8765/ws",
  token: "tk-test",
  source: "env",
  configured: true,
};

const json = (body: unknown, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

const settle = async () => {
  await act(async () => {
    const { promise, resolve } = Promise.withResolvers<void>();
    setTimeout(resolve, 0);
    await promise;
  });
};

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.__PA_CONNECTION__;
});

async function renderDrawer() {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<OpsDrawer conn={conn} onClose={() => {}} initialTab="parked" />);
  });
  await settle();
  return container;
}

function buttonByLabel(scope: HTMLElement, label: string): HTMLButtonElement {
  const button = Array.from(scope.querySelectorAll<HTMLButtonElement>("button")).find(
    (el) => el.getAttribute("aria-label") === label || el.textContent?.trim() === label
  );
  expect(button, `找不到按钮 ${label}`).toBeTruthy();
  return button!;
}

async function click(el: HTMLElement) {
  await act(async () => {
    el.click();
    await Promise.resolve();
  });
  await settle();
}

async function setInputValue(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(
    input instanceof HTMLTextAreaElement
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype,
    "value"
  )?.set;
  await act(async () => {
    setter?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

describe("C1 待批准改完再批", () => {
  it("normalizeParked 解析 editable、editCount 与 editedFields", () => {
    const payload = normalizeParked({
      parked: [
        {
          id: "p1",
          tool: "mail_send",
          status: "pending",
          preview: {
            kind: "mail_send",
            version: 3,
            recipients: [{ address: "a@example.com", firstTime: false }],
            subject: "新主题",
            body: "正文",
            editable: ["subject", "body"],
            editCount: 2,
            editedFields: [{ field: "subject", before: "旧主题", after: "新主题", removed: false }],
          },
        },
      ],
    });
    expect(payload.parked[0].preview?.editable).toEqual(["subject", "body"]);
    expect(payload.parked[0].preview?.editCount).toBe(2);
    expect(payload.parked[0].preview?.editedFields).toEqual([
      { field: "subject", before: "旧主题", after: "新主题", removed: false },
    ]);
  });

  it("表单只出现 editable 字段；提交后刷新该条预览并显示已修改标记与原值", async () => {
    const initialItem = {
      id: "p-mail-edit",
      sessionId: "s1",
      scheduleId: null,
      tool: "mail_send",
      preview: {
        kind: "mail_send",
        version: 3,
        account: "tester",
        recipients: [{ address: "old@example.com", firstTime: true, resolvedFrom: "老张" }],
        subject: "原主题",
        body: "原正文",
        htmlText: "<p>HTML</p>",
        attachments: ["a.pdf", "b.pdf"],
        attachmentDetails: [
          { name: "a.pdf", size: 10 },
          { name: "b.pdf", size: 20 },
        ],
        editable: ["subject", "body"],
        persist: false,
      },
      capabilities: ["send_external"],
      taintSources: [],
      trigger: "guard",
      createdAt: 1797292800,
      decidedAt: null,
      expiresAt: 4102444800,
      status: "pending",
      result: "",
      sessionDeleted: false,
    };
    let items: Array<Record<string, unknown>> = [initialItem];
    const editCalls: Array<{ path: string; body: Record<string, unknown> }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/parked") return json({ parked: items });
        if (path === "/api/parked/p-mail-edit/edit" && method === "POST") {
          const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
          editCalls.push({ path, body });
          items = [
            {
              ...initialItem,
              preview: {
                ...initialItem.preview,
                subject: String((body.set as Record<string, unknown>).subject ?? ""),
                editable: ["subject", "body"],
                editCount: 1,
                editedFields: [
                  {
                    field: "subject",
                    before: "原主题",
                    after: String((body.set as Record<string, unknown>).subject ?? ""),
                    removed: false,
                  },
                ],
              },
            },
          ];
          return json({ ok: true, parked: items[0] });
        }
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      })
    );

    const scope = await renderDrawer();
    await click(buttonByLabel(scope, "修改 p-mail-edit"));

    const modal = scope.querySelector("[data-testid='parked-edit-modal']") as HTMLElement;
    expect(modal, "修改弹窗未打开").toBeTruthy();
    const fields = Array.from(modal.querySelectorAll("[data-field]")).map((el) =>
      el.getAttribute("data-field")
    );
    expect(fields.sort()).toEqual(["body", "subject"]);
    expect(modal.textContent).not.toContain("账号");
    expect(Array.from(modal.querySelectorAll("input[type='text']")).some((el) => (el as HTMLInputElement).value.includes("old@example.com"))).toBe(false);

    // 有 html_body 时改 body 不删 html_body 禁止提交。
    const bodyArea = modal.querySelector("textarea[aria-label='正文']") as HTMLTextAreaElement;
    await setInputValue(bodyArea, "新正文");
    const saveBtn = buttonByLabel(modal, "保存修改（保存后仍需批准）");
    expect(saveBtn.disabled).toBe(true);
    // 勾选删除 html_body 后可提交；同时删掉第 2 个附件（下标 1）。
    const checkboxes = Array.from(modal.querySelectorAll("input[type='checkbox']"));
    const removeHtmlBox = checkboxes[0] as HTMLInputElement;
    const removeBBox = modal.querySelector("input[aria-label='删除附件 b.pdf']") as HTMLInputElement;
    expect(removeBBox).toBeTruthy();
    await click(removeHtmlBox);
    await click(removeBBox);
    await setInputValue(bodyArea, "原正文"); // body 改回原文，只改主题测试
    const subjectInput = modal.querySelector("input[aria-label='主题']") as HTMLInputElement;
    await setInputValue(subjectInput, "修改后的主题");
    await click(buttonByLabel(modal, "保存修改（保存后仍需批准）"));

    expect(editCalls).toHaveLength(1);
    expect(editCalls[0].body.editCount).toBe(0);
    expect(editCalls[0].body.set).toEqual({ subject: "修改后的主题" });
    expect(editCalls[0].body.remove).toEqual({ html_body: true, attachments: [1] });
    expect(scope.textContent).toContain("修改后的主题");
    expect(scope.textContent).toContain("已修改 1 次");
    expect(scope.textContent).toContain("原主题");
    expect(scope.querySelector("[data-testid='parked-edit-modal']")).toBeNull();
  });

  it("calendar_add 表单只含可改字段并提供 rrule 删除；editable 为空时无可改输入", async () => {
    const calItem = {
      id: "p-cal-edit",
      sessionId: "s1",
      scheduleId: null,
      tool: "calendar_add",
      preview: {
        kind: "calendar_add",
        title: "评审会",
        start: "2026-12-25T10:00",
        end: "2026-12-25T11:00",
        allDay: false,
        location: "3F",
        note: "机密 token=abc123",
        rrule: "FREQ=WEEKLY",
        editable: ["title", "start", "end", "all_day", "location"],
        persist: true,
      },
      capabilities: [],
      taintSources: [],
      trigger: "guard",
      createdAt: 1797292800,
      decidedAt: null,
      expiresAt: 4102444800,
      status: "pending",
      result: "",
      sessionDeleted: false,
    };
    const legacyMail = {
      ...calItem,
      id: "p-legacy-mail",
      tool: "mail_send",
      preview: {
        kind: "mail_send",
        version: 3,
        recipients: [{ address: "a@example.com", firstTime: false }],
        subject: "旧邮件",
        body: "正文",
        editable: [],
      },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        if (path === "/api/parked") return json({ parked: [calItem, legacyMail] });
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      })
    );
    const scope = await renderDrawer();
    await click(buttonByLabel(scope, "修改 p-cal-edit"));
    let modal = scope.querySelector("[data-testid='parked-edit-modal']") as HTMLElement;
    const fields = Array.from(modal.querySelectorAll("[data-field]")).map((el) =>
      el.getAttribute("data-field")
    );
    expect(fields.sort()).toEqual(["all_day", "end", "location", "start", "title"]);
    expect(modal.textContent).toContain("删除重复规则");
    await click(buttonByLabel(modal, "取消"));

    await click(buttonByLabel(scope, "修改 p-legacy-mail"));
    modal = scope.querySelector("[data-testid='parked-edit-modal']") as HTMLElement;
    expect(modal).toBeTruthy();
    expect(modal.querySelectorAll("[data-field]")).toHaveLength(0);
    expect(modal.textContent).toContain("没有可修改的字段");
  });

  it("htmlText 为空串时（仅 <img> 或仅 <br>）仍显示删除 HTML 正文勾选框", async () => {
    const makeItem = (id: string, previewExtra: Record<string, unknown>) => ({
      id,
      sessionId: "s-html",
      scheduleId: null,
      tool: "mail_send",
      preview: {
        kind: "mail_send",
        version: 4,
        recipients: [{ address: "a@example.com", firstTime: false }],
        subject: "HTML 邮件",
        body: "",
        editable: ["subject", "body"],
        persist: false,
        ...previewExtra,
      },
      capabilities: [],
      taintSources: [],
      trigger: "guard",
      createdAt: 1797292800,
      decidedAt: null,
      expiresAt: 4102444800,
      status: "pending",
      result: "",
      sessionDeleted: false,
    });
    const items = [
      makeItem("p-img-only", {
        htmlPresent: true,
        htmlText: "",
        htmlResources: [{ url: "https://example.test/x.png", kind: "图片" }],
        htmlOnly: true,
      }),
      makeItem("p-br-only", {
        htmlPresent: true,
        htmlText: "",
        htmlResources: [],
        htmlOnly: true,
      }),
      // 旧预览兼容：没有 htmlPresent 字段，但 htmlText / htmlResources 已定义
      makeItem("p-br-legacy", {
        htmlText: "",
        htmlResources: [],
        htmlLinks: [],
        htmlOnly: true,
      }),
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        if (path === "/api/parked") return json({ parked: items });
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      })
    );
    const scope = await renderDrawer();
    for (const id of ["p-img-only", "p-br-only", "p-br-legacy"]) {
      await click(buttonByLabel(scope, `修改 ${id}`));
      const modal = scope.querySelector("[data-testid='parked-edit-modal']") as HTMLElement;
      expect(modal, `${id} 弹窗未打开`).toBeTruthy();
      expect(modal.textContent, `${id} 缺少删除 HTML 勾选框`).toContain("删除 HTML 正文");
      await click(buttonByLabel(modal, "取消"));
    }
  });
});
