// 第八轮 C2 通知直达：「查看」跳到对应待批准行、3 秒高亮、已处理提示、无 action_ref 兼容。
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { fetchParkedItem, normalizeParked } from "./ops";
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

type JsonResponse = { ok: boolean; status: number; json: () => Promise<unknown> };
const json = (body: unknown, status = 200): JsonResponse => ({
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

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.OPEN;
  sent: string[] = [];
  onopen: ((ev?: unknown) => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }
}

const makeRow = (id: string, status = "pending", title = "行标题") => ({
  id,
  sessionId: null,
  scheduleId: null,
  tool: "calendar_add",
  preview: {
    kind: "calendar_add",
    title,
    start: "2026-12-27T10:00",
    end: "2026-12-27T11:00",
    allDay: false,
    location: "",
    note: "",
    rrule: "",
    persist: false,
  },
  capabilities: [],
  taintSources: [],
  trigger: "guard",
  createdAt: 100,
  decidedAt: status === "pending" ? null : 120,
  expiresAt: 9999999999,
  status,
  result: "",
  sessionDeleted: false,
});

type ParkedFixture = ReturnType<typeof makeRow>;

let appRoot: Root | null = null;
let appContainer: HTMLDivElement | null = null;

async function mountWithNotifications(
  notifications: Array<Record<string, unknown>>,
  rows: ParkedFixture[],
  detailRows?: Record<string, ParkedFixture>,
  scrollSpy?: ReturnType<typeof vi.fn>,
) {
  FakeWebSocket.instances = [];
  window.__PA_CONNECTION__ = { port: 4321, token: "tk-test" };
  vi.stubGlobal("WebSocket", FakeWebSocket);
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    writable: true,
    value: scrollSpy ?? vi.fn(),
  });

  const detailMap = detailRows ?? Object.fromEntries(rows.map((r) => [r.id, r]));
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.includes("/api/notifications/read-all") && method === "POST") {
      return json({ ok: true });
    }
    if (/\/api\/notifications\/[^/]+\/read/.test(url) && method === "POST") {
      return json({ ok: true });
    }
    if (url.includes("/api/notifications")) {
      return json({
        notifications,
        unreadCount: notifications.filter((n) => !n.read).length,
      });
    }
    const detailMatch = url.match(/\/api\/parked\/([^/?]+)$/);
    if (detailMatch) {
      const id = decodeURIComponent(detailMatch[1]);
      const found = detailMap[id];
      return found ? json({ parked: found }) : json({ error: "待批准操作不存在" }, 404);
    }
    if (url.includes("/api/parked")) {
      return json({ parked: rows });
    }
    if (url.includes("/api/sessions")) return json({ sessions: [] });
    if (url.includes("/api/models")) return json({ models: [] });
    if (url.includes("/api/commands")) return json([]);
    return json({});
  });
  vi.stubGlobal("fetch", fetchMock);

  appContainer = document.createElement("div");
  document.body.appendChild(appContainer);
  appRoot = createRoot(appContainer);
  await act(async () => {
    appRoot!.render(<App />);
  });
  const socket = FakeWebSocket.instances[0];
  await act(async () => {
    socket.onopen?.({});
  });
  for (const frame of [
    { type: "welcome", runtimeId: "runtime-1", protocol: 1 },
    {
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 1,
      lastSeq: 0,
      isStreaming: false,
      pendingApprovals: [],
    },
  ]) {
    await act(async () => {
      socket.onmessage?.({ data: JSON.stringify(frame) });
    });
  }
  await settle();
  return { fetchMock, scrollSpy: scrollSpy ?? (HTMLElement.prototype.scrollIntoView as unknown as ReturnType<typeof vi.fn>) };
}

afterEach(() => {
  vi.useRealTimers();
  if (appRoot) act(() => appRoot!.unmount());
  appContainer?.remove();
  appRoot = null;
  appContainer = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.__PA_CONNECTION__;
});

describe("C2 fetchParkedItem", () => {
  it("fetches one public parked row by id and reports 404 as missing", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/parked/p-missing")) {
        return json({ error: "待批准操作不存在" }, 404);
      }
      return json({ parked: makeRow("p-found", "executed") });
    });
    vi.stubGlobal("fetch", fetchMock);
    const found = await fetchParkedItem(conn, "p-found");
    expect(found.error).toBeUndefined();
    expect(found.data?.status).toBe("executed");
    expect(found.data?.id).toBe("p-found");

    const missing = await fetchParkedItem(conn, "p-missing");
    expect(missing.data).toBeUndefined();
    expect(missing.error).toContain("不存在");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("C2 notification direct jump", () => {
  it("jumps to actionRef row, scrolls it into view and highlights it for 3 seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const rows = [makeRow("p-new", "pending", "新行"), makeRow("p-target", "pending", "目标行")];
    const notice = {
      id: "n-c2",
      createdAt: 200,
      title: "加日程",
      body: "待批准操作",
      source: "parked",
      sessionId: null,
      read: true,
      actionLabel: "查看",
      actionRef: "p-target",
    };
    const { scrollSpy } = await mountWithNotifications([notice], rows);
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>("button.notif-bell")!.click();
    });
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>("button.notif-action")!.click();
    });
    await settle();

    const target = appContainer!.querySelector<HTMLElement>('li[data-parked-id="p-target"]');
    const other = appContainer!.querySelector<HTMLElement>('li[data-parked-id="p-new"]');
    expect(target).toBeTruthy();
    expect(target!.classList.contains("parked-highlight")).toBe(true);
    expect(target!.getAttribute("data-highlighted")).toBe("true");
    expect(other!.classList.contains("parked-highlight")).toBe(false);
    expect(scrollSpy).toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(3000);
    });
    await settle();
    const after = appContainer!.querySelector<HTMLElement>('li[data-parked-id="p-target"]');
    expect(after!.classList.contains("parked-highlight")).toBe(false);
    expect(after!.getAttribute("data-highlighted")).not.toBe("true");
  });

  it.each([
    ["executed", makeRow("p-done", "executed"), false],
    ["rejected", makeRow("p-rej", "rejected"), false],
    ["expired", makeRow("p-exp", "expired"), false],
    ["not-found", makeRow("p-missing", "pending"), true],
  ])("shows 该事项已处理 when target row is %s", async (_label, row, isMissing) => {
    const rows = isMissing ? [] : [row];
    const notice = {
      id: "n-done",
      createdAt: 200,
      title: "加日程",
      body: "",
      source: "parked",
      sessionId: null,
      read: true,
      actionLabel: "查看",
      actionRef: row.id,
    };
    const { scrollSpy } = await mountWithNotifications(
      [notice],
      rows,
      isMissing ? {} : undefined,
    );
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>("button.notif-bell")!.click();
    });
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>("button.notif-action")!.click();
    });
    await settle();

    expect(appContainer!.querySelector(".ops-drawer")?.textContent).toContain("该事项已处理");
    expect(appContainer!.querySelector(".parked-highlight")).toBeNull();
    expect(scrollSpy).not.toHaveBeenCalled();
  });

  it("opens the parked list without highlight for legacy notifications without action_ref", async () => {
    const rows = [makeRow("p-a"), makeRow("p-b")];
    const notice = {
      id: "n-legacy",
      createdAt: 200,
      title: "旧通知",
      body: "",
      source: "parked",
      sessionId: "s1",
      read: true,
      actionLabel: "",
    };
    const { fetchMock } = await mountWithNotifications([notice], rows);
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>("button.notif-bell")!.click();
    });
    await act(async () => {
      appContainer!.querySelector<HTMLButtonElement>('.notif-item[data-notification-id="n-legacy"]')!.click();
    });
    await settle();

    expect(appContainer!.querySelector(".ops-drawer")?.textContent).toContain("待批准");
    expect(appContainer!.querySelectorAll(".parked-item")).toHaveLength(2);
    expect(appContainer!.querySelector(".parked-highlight")).toBeNull();
    expect(appContainer!.querySelector(".ops-drawer")?.textContent).not.toContain("该事项已处理");
    expect(
      fetchMock.mock.calls.some(([url]) => /\/api\/parked\/[^/?]+$/.test(String(url))),
    ).toBe(false);
  });

  it("parses normalizeParked without mutating status", () => {
    const payload = normalizeParked({ parked: [makeRow("p-1", "rejected")] });
    expect(payload.parked[0].status).toBe("rejected");
  });

  it("handles Windows system notification click carrying parkedId", async () => {
    let jumpCallback: ((payload: Record<string, unknown>) => void) | null = null;
    (window as unknown as { personalAgent?: unknown }).personalAgent = {
      onNotificationJump: (cb: (payload: Record<string, unknown>) => void) => {
        jumpCallback = cb;
        return () => {};
      },
    };
    try {
      const rows = [makeRow("p-sys", "pending")];
      await mountWithNotifications([], rows);
      expect(jumpCallback).toBeTruthy();
      await act(async () => {
        jumpCallback!({ sessionId: null, notificationId: "n-sys", parkedId: "p-sys" });
      });
      await settle();
      const row = appContainer!.querySelector<HTMLElement>('li[data-parked-id="p-sys"]');
      expect(row).toBeTruthy();
      expect(row!.classList.contains("parked-highlight")).toBe(true);
    } finally {
      delete (window as unknown as { personalAgent?: unknown }).personalAgent;
    }
  });
});
