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
  expect(button, `tab ${label}`).toBeTruthy();
  act(() => button!.click());
}

function stubMobileFetch(pairResponse: () => JsonResponse) {
  const calls: { url: string; method: string }[] = [];
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/api/tasks")) return json({ tasks: [], active: 0 });
    calls.push({ url, method: (init?.method ?? "GET").toUpperCase() });
    if (url.endsWith("/api/mobile/pair")) return pairResponse();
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

describe("mobile pair tab (R16)", () => {
  it("renders a QR code from the URL returned by /api/mobile/pair", async () => {
    const url = "http://100.64.12.34:8787/#token=demo-fixture";
    const { calls } = stubMobileFetch(() => json({ url }));
    renderDrawer();
    clickTab("手机端");
    await flush();
    await flush();

    const pairCall = calls.find((c) => c.url.endsWith("/api/mobile/pair"));
    expect(pairCall).toBeTruthy();
    expect(pairCall!.method).toBe("GET");

    const container = scope!.querySelector("[data-mobile-qr]");
    expect(container, "qr container").toBeTruthy();
    const svg = container!.querySelector("svg");
    expect(svg, "qr svg").toBeTruthy();
    expect(svg!.getAttribute("role")).toBe("img");
    expect(svg!.getAttribute("aria-label")).toContain("二维码");
    expect(svg!.getAttribute("data-qr-url")).toBe(url);
    const path = svg!.querySelector("path");
    expect(path, "qr modules path").toBeTruthy();
    expect((path!.getAttribute("d") ?? "").length).toBeGreaterThan(50);
    // Tailscale address shown as text (without the token).
    expect(scope!.textContent).toContain("100.64.12.34:8787");
    expect(scope!.textContent).toContain("Tailscale");
    expect(scope!.textContent).not.toContain("mobile-token-r16");
  });

  it("shows the missing-Tailscale hint when the backend cannot resolve a host", async () => {
    stubMobileFetch(() =>
      json({ error: "未找到 Tailscale 地址，请显式设置 MOBILE_HOST" }, 503),
    );
    renderDrawer();
    clickTab("手机端");
    await flush();
    await flush();

    expect(scope!.textContent).toContain("未找到 Tailscale 地址");
    expect(scope!.textContent).toContain("MOBILE_HOST");
    expect(scope!.querySelector("[data-mobile-qr]")).toBeNull();
  });

  it("shows the MOBILE_ENABLED-off hint when the mobile server is disabled", async () => {
    stubMobileFetch(() =>
      json(
        { error: "手机端未启用：请设置 MOBILE_ENABLED=1 后重启守护进程", enabled: false },
        503,
      ),
    );
    renderDrawer();
    clickTab("手机端");
    await flush();
    await flush();

    expect(scope!.textContent).toContain("MOBILE_ENABLED=1");
    expect(scope!.querySelector("[data-mobile-qr]")).toBeNull();
  });
});
