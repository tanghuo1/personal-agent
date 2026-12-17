import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import type { ConnectionInfo } from "./protocol";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const conn: ConnectionInfo = {
  wsUrl: "ws://127.0.0.1:8765/ws",
  token: "tk",
  source: "env",
  configured: true,
};

type JsonResponse = { ok: boolean; status: number; json: () => Promise<unknown> };

const json = (body: unknown, status = 200): JsonResponse => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

const PRESETS = {
  "163": {
    imap_host: "imap.163.com",
    imap_port: 993,
    smtp_host: "smtp.163.com",
    smtp_port: 465,
    hint: "网页版 163 邮箱 → 设置 → 开启 IMAP/SMTP 服务并获取授权码",
  },
  qq: {
    imap_host: "imap.qq.com",
    imap_port: 993,
    smtp_host: "smtp.qq.com",
    smtp_port: 465,
    hint: "QQ 邮箱 → 设置 → 账户 → 生成授权码",
  },
};

let root: Root | null = null;
let scope: HTMLDivElement | null = null;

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
  const button = Array.from(
    scope!.querySelectorAll<HTMLButtonElement>(".ops-tabs button"),
  ).find((b) => b.textContent === label);
  expect(button).toBeTruthy();
  act(() => button!.click());
}

function clickButton(label: string) {
  const button = Array.from(
    scope!.querySelectorAll<HTMLButtonElement>("button"),
  ).find((b) => b.textContent?.trim() === label);
  expect(button).toBeTruthy();
  act(() => button!.click());
}

function input(name: string): HTMLInputElement {
  const element = scope!.querySelector<HTMLInputElement>(`[name="${name}"]`);
  expect(element, `input ${name}`).toBeTruthy();
  return element!;
}

function select(name: string): HTMLSelectElement {
  const element = scope!.querySelector<HTMLSelectElement>(`select[name="${name}"]`);
  expect(element, `select ${name}`).toBeTruthy();
  return element!;
}

function setInputValue(element: HTMLInputElement, value: string) {
  const setValue = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  )?.set;
  act(() => {
    setValue!.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function setSelectValue(element: HTMLSelectElement, value: string) {
  const setValue = Object.getOwnPropertyDescriptor(
    HTMLSelectElement.prototype,
    "value",
  )?.set;
  act(() => {
    setValue!.call(element, value);
    element.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

function stubMailFetch() {
  const calls: { url: string; method: string; body: unknown }[] = [];
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? "GET").toUpperCase();
    let body: unknown = undefined;
    if (typeof init?.body === "string") {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = init.body;
      }
    }
    calls.push({ url, method, body });
    if (url.endsWith("/api/mail/presets")) return json(PRESETS);
    if (url.endsWith("/api/mail/test")) {
      return json({ ok: true, data: { account: "163box" }, message: "连接成功" });
    }
    if (url.endsWith("/api/mail/accounts")) {
      return json({
        ok: true,
        data: { name: "163box", user: "tester@163.com", imap_host: "imap.163.com" },
        message: "邮箱账号已保存",
      });
    }
    return json({});
  });
  vi.stubGlobal("fetch", mock);
  return { mock, calls };
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("mail account wizard (R15)", () => {
  it("auto-fills hosts/ports and shows the hint when a provider is selected", async () => {
    stubMailFetch();
    renderDrawer();
    clickTab("邮箱");
    await flush();

    setSelectValue(select("provider"), "163");
    expect(input("imap_host").value).toBe("imap.163.com");
    expect(input("imap_port").value).toBe("993");
    expect(input("smtp_host").value).toBe("smtp.163.com");
    expect(input("smtp_port").value).toBe("465");
    expect(scope!.textContent).toContain("开启 IMAP/SMTP 服务并获取授权码");

    setSelectValue(select("provider"), "qq");
    expect(input("imap_host").value).toBe("imap.qq.com");
    expect(scope!.textContent).toContain("生成授权码");
  });

  it("tests the connection and saves the account via the new endpoint", async () => {
    const { calls } = stubMailFetch();
    renderDrawer();
    clickTab("邮箱");
    await flush();

    setInputValue(input("name"), "163box");
    setSelectValue(select("provider"), "163");
    setInputValue(input("user"), "tester@163.com");
    setInputValue(input("pass"), "app-auth-code-r15");

    clickButton("测试连接");
    await flush();
    const testCall = calls.find((c) => c.url.endsWith("/api/mail/test"));
    expect(testCall).toBeTruthy();
    expect(testCall!.method).toBe("POST");
    expect(testCall!.body).toMatchObject({
      name: "163box",
      provider: "163",
      user: "tester@163.com",
      pass: "app-auth-code-r15",
      imap_host: "imap.163.com",
      imap_port: 993,
      smtp_host: "smtp.163.com",
      smtp_port: 465,
    });
    expect(scope!.textContent).toContain("连接成功");

    clickButton("保存");
    await flush();
    const saveCall = calls.find((c) => c.url.endsWith("/api/mail/accounts"));
    expect(saveCall).toBeTruthy();
    expect(saveCall!.method).toBe("POST");
    expect(saveCall!.body).toMatchObject({
      name: "163box",
      provider: "163",
      user: "tester@163.com",
      pass: "app-auth-code-r15",
      imap_host: "imap.163.com",
      imap_port: 993,
      smtp_host: "smtp.163.com",
      smtp_port: 465,
    });
    expect(scope!.textContent).toContain("邮箱账号已保存");
  });

  it("shows the servers input for the 'other' provider", async () => {
    stubMailFetch();
    renderDrawer();
    clickTab("邮箱");
    await flush();

    setSelectValue(select("provider"), "other");
    setInputValue(input("imap_host"), "imap.example.com");
    setInputValue(input("imap_port"), "1993");
    setInputValue(input("smtp_host"), "smtp.example.com");
    setInputValue(input("smtp_port"), "1587");
    expect(input("imap_host").value).toBe("imap.example.com");
    expect(input("smtp_port").value).toBe("1587");
  });
});
