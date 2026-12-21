// R12 通知中心铃铛：渲染未读数、点开列表、点击跳转会话并标已读、定时/WS 刷新。
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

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

class MemoryStorage implements Storage {
  private values = new Map<string, string>();
  get length(): number {
    return this.values.size;
  }
  clear(): void {
    this.values.clear();
  }
  getItem(key: string): string | null {
    return this.values.get(key) ?? null;
  }
  key(index: number): string | null {
    return Array.from(this.values.keys())[index] ?? null;
  }
  removeItem(key: string): void {
    this.values.delete(key);
  }
  setItem(key: string, value: string): void {
    this.values.set(key, String(value));
  }
}

type Notif = {
  id: string;
  createdAt: number;
  title: string;
  body: string;
  source: string;
  sessionId: string | null;
  read: boolean;
  actionLabel?: string;
  actionRef?: string | null;
};
type JsonResponse = { ok: boolean; status: number; json: () => Promise<unknown> };
const json = (body: unknown, status = 200): JsonResponse => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

let container: HTMLDivElement;
let root: Root;
let socket: FakeWebSocket;
let fetchMock: ReturnType<typeof vi.fn>;
let notifications: Notif[];
let intervalCallbacks: Array<{ handler: TimerHandler; timeout: number }>;
let notificationJump: ((payload: { sessionId?: string | null; notificationId?: string | null }) => void) | null;

const seedNotifications = (): Notif[] => [
  {
    id: "n1",
    createdAt: 100,
    title: "通知一",
    body: "第一封正文",
    source: "schedule",
    sessionId: "s1",
    read: false,
  },
  {
    id: "n2",
    createdAt: 90,
    title: "通知二",
    body: "第二封正文",
    source: "schedule",
    sessionId: "s2",
    read: false,
  },
];

const settle = async () => {
  await act(async () => {
    const { promise, resolve } = Promise.withResolvers<void>();
    setTimeout(resolve, 0);
    await promise;
  });
};

const receive = async (frame: unknown) => {
  await act(async () => {
    socket.onmessage?.({ data: JSON.stringify(frame) });
  });
};

const callsTo = (pathPart: string) =>
  fetchMock.mock.calls.filter(([url]) => String(url).includes(pathPart));

beforeEach(async () => {
  FakeWebSocket.instances = [];
  notifications = seedNotifications();
  intervalCallbacks = [];
  const realSetInterval = window.setInterval.bind(window);
  vi.spyOn(window, "setInterval").mockImplementation(((handler: TimerHandler, timeout?: number, ...args: unknown[]) => {
    if (typeof timeout === "number") intervalCallbacks.push({ handler, timeout });
    return realSetInterval(handler, timeout, ...args);
  }) as typeof window.setInterval);
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: new MemoryStorage(),
  });
  window.localStorage.clear();
  window.__PA_CONNECTION__ = { port: 4321, token: "tk-test" };
  notificationJump = null;
  (window as unknown as { personalAgent?: unknown }).personalAgent = {
    onNotificationJump: (
      callback: (payload: { sessionId?: string | null; notificationId?: string | null }) => void,
    ) => {
      notificationJump = callback;
      return () => {
        notificationJump = null;
      };
    },
  };
  vi.stubGlobal("WebSocket", FakeWebSocket);
  fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const href = String(input);
    const method = (init?.method ?? "GET").toUpperCase();
    if (href.includes("/api/notifications/read-all") && method === "POST") {
      const updated = notifications.filter((n) => !n.read).length;
      notifications = notifications.map((n) => ({ ...n, read: true }));
      return json({ ok: true, updated });
    }
    const readMatch = href.match(/\/api\/notifications\/([^/]+)\/read$/);
    if (readMatch && method === "POST") {
      const id = decodeURIComponent(readMatch[1]);
      notifications = notifications.map((n) => (n.id === id ? { ...n, read: true } : n));
      return json({ ok: true, id });
    }
    if (href.includes("/api/notifications")) {
      return json({
        notifications,
        unreadCount: notifications.filter((n) => !n.read).length,
      });
    }
    if (href.includes("/api/commands")) return json([]);
    if (href.includes("/api/models")) return json({ models: [{ id: "test/model", name: "Test" }], source: "test" });
    if (href.includes("/api/sessions")) {
      return json({
        sessions: [
          { id: "s1", title: "会话一" },
          { id: "s2", title: "会话二" },
        ],
      });
    }
    return json({});
  });
  vi.stubGlobal("fetch", fetchMock);

  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(<App />);
  });
  socket = FakeWebSocket.instances[0];
  expect(socket).toBeDefined();
  await act(async () => {
    socket.onopen?.({});
  });
  await receive({ type: "welcome", runtimeId: "runtime-1", protocol: 1 });
  await settle();
  await receive({
    type: "snapshot",
    sessionId: "s1",
    stateVersion: 1,
    lastSeq: 0,
    isStreaming: false,
    pendingApprovals: [],
  });
  await settle();
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete (window as unknown as { personalAgent?: unknown }).personalAgent;
  delete window.__PA_CONNECTION__;
});

const bell = () => container.querySelector<HTMLButtonElement>("button.notif-bell");
const badge = () => container.querySelector<HTMLElement>(".notif-badge");
const openPanel = async () => {
  expect(bell()).not.toBeNull();
  await act(async () => {
    bell()!.click();
  });
  return container.querySelector<HTMLElement>(".notif-panel");
};

describe("notifications bell", () => {
  it("renders unread count and lists notifications when clicked", async () => {
    expect(bell()).not.toBeNull();
    expect(badge()?.textContent).toBe("2");

    const panel = await openPanel();
    expect(panel).not.toBeNull();
    const text = panel!.textContent ?? "";
    expect(text).toContain("通知一");
    expect(text).toContain("第一封正文");
    expect(text).toContain("通知二");
  });

  it("marks a notification read and jumps to its session", async () => {
    await openPanel();
    const items = Array.from(container.querySelectorAll<HTMLButtonElement>(".notif-item"));
    expect(items.length).toBe(2);
    const target = items.find((item) => (item.textContent ?? "").includes("通知二"));
    expect(target).toBeTruthy();
    await act(async () => {
      target!.click();
    });
    await settle();

    const readCalls = callsTo("/api/notifications/n2/read");
    expect(readCalls.length).toBe(1);
    expect((readCalls[0][1] as RequestInit).method).toBe("POST");
    // 跳转到 n2 对应的会话 s2。
    const active = container.querySelector<HTMLElement>(".session-item.active");
    expect(active?.dataset.sessionId).toBe("s2");
    // 未读数减一。
    expect(badge()?.textContent).toBe("1");
  });

  it("withdraws a delayed mail from the notification panel", async () => {
    notifications = [
      {
        ...seedNotifications()[0],
        id: "m1",
        title: "邮件已进入发送队列",
        body: "30 秒后发出给 a@b.com，可撤回",
        source: "mail",
        actionLabel: "撤回",
        actionRef: "q1",
      },
    ];
    await receive({
      type: "event",
      seq: 1,
      turnId: "t1",
      sessionId: "s1",
      name: "turn.end",
      ts: 1,
      data: { status: "done" },
    });
    await settle();
    await settle();
    await openPanel();
    const withdraw = container.querySelector<HTMLButtonElement>("button.notif-action");
    expect(withdraw).toBeTruthy();
    expect(withdraw!.textContent).toBe("撤回");
    await act(async () => {
      withdraw!.click();
    });
    await settle();
    const calls = callsTo("/api/mail/queue/q1/withdraw");
    expect(calls.length).toBe(1);
    expect((calls[0][1] as RequestInit).method).toBe("POST");
    expect((calls[0][1] as RequestInit).headers).toMatchObject({ "X-PA-Token": "tk-test" });
  });

  it("marks all notifications read from the panel", async () => {
    await openPanel();
    const button = Array.from(container.querySelectorAll<HTMLButtonElement>(".notif-panel button")).find(
      (b) => (b.textContent ?? "").includes("全部"),
    );
    expect(button).toBeTruthy();
    await act(async () => {
      button!.click();
    });
    await settle();
    expect(callsTo("/api/notifications/read-all").length).toBe(1);
    expect(badge()).toBeNull();
  });

  it("refreshes notifications when a WebSocket turn.end event arrives", async () => {
    const before = callsTo("/api/notifications").length;
    expect(before).toBeGreaterThanOrEqual(1);
    notifications = [
      {
        id: "n3",
        createdAt: 120,
        title: "新通知",
        body: "定时任务完成",
        source: "schedule",
        sessionId: "s1",
        read: false,
      },
    ];
    await receive({
      type: "event",
      seq: 1,
      turnId: "t1",
      sessionId: "s1",
      name: "turn.end",
      ts: 1,
      data: { status: "done" },
    });
    await settle();
    await settle();
    const after = callsTo("/api/notifications").length;
    expect(after).toBeGreaterThan(before);
    expect(badge()?.textContent).toBe("1");
  });

  it("polls notifications every 30 seconds", async () => {
    const before = callsTo("/api/notifications").length;
    const poll = intervalCallbacks.find((entry) => entry.timeout === 30_000);
    expect(poll).toBeTruthy();
    notifications = [
      {
        id: "n4",
        createdAt: 130,
        title: "轮询通知",
        body: "30 秒刷新",
        source: "schedule",
        sessionId: "s1",
        read: false,
      },
    ];
    await act(async () => {
      if (typeof poll!.handler === "function") poll!.handler();
    });
    await settle();
    expect(callsTo("/api/notifications").length).toBeGreaterThan(before);
    expect(badge()?.textContent).toBe("1");
  });

  it("点击系统通知后打开通知中心并定位到这条通知", async () => {
    expect(notificationJump).toBeTypeOf("function");
    await act(async () => {
      notificationJump?.({ sessionId: null, notificationId: "n2" });
    });
    await settle();
    const panel = container.querySelector<HTMLElement>(".notif-panel");
    expect(panel).not.toBeNull();
    const focused = container.querySelector<HTMLButtonElement>(
      'button.notif-item[data-notification-id="n2"]',
    );
    expect(focused).not.toBeNull();
    expect(focused!.dataset.focused).toBe("true");
    expect(focused!.className).toContain("focused");
  });
});
