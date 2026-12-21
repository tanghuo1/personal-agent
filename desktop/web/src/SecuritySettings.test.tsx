import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import { setRedactionSecrets } from "./markdown";
import { normalizeDiagnostics } from "./ops";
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

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setRedactionSecrets([]);
});

describe("normalizeDiagnostics security section", () => {
  it("keeps security items when present and omits them for older payloads", () => {
    const payload = normalizeDiagnostics({
      ok: true,
      generatedAt: "2026-12-21T10:00:00Z",
      checks: [],
      security: [
        {
          id: "permission-mode",
          title: "权限模式",
          status: "warn",
          summary: "全局默认权限模式为 auto",
          why: "auto 风险",
          howToFix: "改回 ask",
        },
        { id: "mobile-enabled", status: "ok", summary: "未开启", why: "w", howToFix: "f" },
        { id: "", status: "warn" },
        null,
      ],
    });
    expect(payload.security).toEqual([
      {
        id: "permission-mode",
        title: "权限模式",
        status: "warn",
        summary: "全局默认权限模式为 auto",
        why: "auto 风险",
        howToFix: "改回 ask",
      },
      {
        id: "mobile-enabled",
        title: "mobile-enabled",
        status: "ok",
        summary: "未开启",
        why: "w",
        howToFix: "f",
      },
    ]);
    expect(normalizeDiagnostics({ ok: true, checks: [] })).toEqual({
      ok: true,
      checks: [],
      generatedAt: "",
    });
  });
});

describe("ops drawer settings security section", () => {
  it("fetches /api/diagnostics on the settings tab and renders security items", async () => {
    const mock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      const path = url.replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/diagnostics") {
        return json({
          ok: true,
          generatedAt: "2026-12-21T10:00:00Z",
          checks: [{ id: "daemon", status: "ok", summary: "运行中" }],
          security: [
            {
              id: "permission-mode",
              title: "权限模式",
              status: "warn",
              summary: "全局默认权限模式为 auto",
              why: "auto 模式无需逐次确认",
              howToFix: "改回 ask",
            },
            {
              id: "mobile-enabled",
              title: "手机入口",
              status: "ok",
              summary: "手机入口未开启",
              why: "开启后局域网可访问",
              howToFix: "不需要时保持关闭",
            },
          ],
        });
      }
      if (path === "/api/memory") {
        return json({ facts: [], preferences: {} });
      }
      if (path === "/api/briefing-preset") {
        return json({ enabled: false, time: "08:00", scheduleId: null });
      }
      if (path === "/api/usage") {
        return json({
          date: "2026-12-21",
          month: "2026-12",
          daily_used: 0,
          monthly_used: 0,
          models: [],
        });
      }
      if (path === "/api/browser-profile") {
        return json({ persistent: false, exists: false });
      }
      return json({ tasks: [], active: 0 });
    });
    vi.stubGlobal("fetch", mock);

    const container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root!.render(<OpsDrawer conn={conn} onClose={() => {}} />);
    });
    scope = container;
    await flush();

    const settingsTab = Array.from(
      scope.querySelectorAll<HTMLButtonElement>(".ops-tabs button"),
    ).find((button) => button.textContent === "设置");
    expect(settingsTab).toBeTruthy();
    act(() => settingsTab!.click());
    await flush();

    const text = scope.textContent ?? "";
    expect(text).toContain("安全体检");
    expect(text).toContain("只读检查");
    expect(text).toContain("权限模式");
    expect(text).toContain("全局默认权限模式为 auto");
    expect(text).toContain("为什么：auto 模式无需逐次确认");
    expect(text).toContain("怎么改：改回 ask");
    expect(text).toContain("手机入口未开启");
    const items = Array.from(scope.querySelectorAll<HTMLLIElement>(".security-item"));
    expect(items.map((item) => item.getAttribute("data-status"))).toEqual(["warn", "ok"]);
    expect(items[0].querySelector(".diag-status")?.textContent).toBe("注意");
    expect(items[1].querySelector(".diag-status")?.textContent).toBe("正常");

    const diagCalls = mock.mock.calls.filter(([url]) =>
      String(url).endsWith("/api/diagnostics"),
    );
    expect(diagCalls).toHaveLength(1);
    expect(diagCalls[0][1]).toMatchObject({
      method: "GET",
      headers: { "X-PA-Token": "tk" },
    });
  });
});
