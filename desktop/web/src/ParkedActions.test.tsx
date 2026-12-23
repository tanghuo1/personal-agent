// C1 离线待批：待批准列表、批准/拒绝、通知按来源分派、日历预览与偏好开关。
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import OpsDrawer from "./OpsDrawer";
import { parseApprovalPreview } from "./protocol";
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

const parkedMail = {
  id: "p1",
  sessionId: "s1",
  scheduleId: null,
  tool: "mail_send",
  preview: {
    kind: "mail_send",
    recipients: [{ address: "boss@example.com", firstTime: true }],
    subject: "周报",
    body: "第一行\n第二行完整正文",
    attachments: ["report.pdf"],
    attachmentDetails: [{ name: "report.pdf", size: 2048 }],
    persist: false,
  },
  capabilities: ["send_external"],
  taintSources: [{ tool: "mail_read", source: "msg:42" }],
  trigger: "guard",
  createdAt: 1797292800,
  decidedAt: null,
  expiresAt: 1797897600,
  status: "pending",
  result: "",
  sessionDeleted: true,
};

const parkedCalendar = {
  id: "p2",
  sessionId: "s2",
  scheduleId: null,
  tool: "calendar_add",
  preview: {
    kind: "calendar_add",
    title: "项目评审",
    start: "2026-12-24T10:00",
    end: "2026-12-24T11:00",
    allDay: false,
    location: "会议室 A",
    note: "带材料",
    rrule: "",
    persist: false,
  },
  capabilities: ["write_workspace"],
  taintSources: [],
  trigger: "timeout",
  createdAt: 1797292800,
  decidedAt: null,
  expiresAt: 1797897600,
  status: "pending",
  result: "",
  sessionDeleted: false,
};

describe("C1 parked normalization and previews", () => {
  it("parses parked calendar_add preview and mail full body/attachments", () => {
    const parked = normalizeParked({ parked: [parkedMail, parkedCalendar] });
    expect(parked.parked).toHaveLength(2);
    const mail = parked.parked[0];
    expect(mail.preview?.kind).toBe("mail_send");
    expect(mail.preview?.body).toBe("第一行\n第二行完整正文");
    expect(mail.preview?.attachmentDetails).toEqual([{ name: "report.pdf", size: 2048 }]);
    expect(mail.taintSources).toEqual([{ tool: "mail_read", source: "msg:42" }]);
    expect(mail.sessionDeleted).toBe(true);
    const calendar = parked.parked[1];
    expect(calendar.preview?.kind).toBe("calendar_add");
    expect(calendar.preview?.title).toBe("项目评审");
    expect(calendar.preview?.start).toBe("2026-12-24T10:00");
    expect(calendar.preview?.allDay).toBe(false);
    expect(parseApprovalPreview({ kind: "calendar_add" })).toBeUndefined();
  });

  it("parses and renders A1 mail preview fields (html, links, names, account, reply)", async () => {
    const preview = {
      kind: "mail_send",
      version: 2,
      account: "alpha",
      recipients: [
        { address: "known@example.com", firstTime: false },
        { address: "attacker@evil.test", firstTime: true, resolvedFrom: "张三" },
      ],
      subject: "Re: 原主题",
      body: "纯文本正文",
      htmlText: "HTML 正文标记\n隐藏指令",
      htmlTruncated: false,
      htmlLinks: ["https://evil.test/track", "https://evil.test/pixel.png"],
      htmlMatchesBody: false,
      replyToUid: 7,
      replyFrom: "Boss <boss@example.test>",
      replySubject: "原主题",
      attachments: [],
      attachmentDetails: [],
      persist: false,
    };
    const parsed = parseApprovalPreview(preview);
    expect(parsed?.account).toBe("alpha");
    expect(parsed?.version).toBe(2);
    expect(parsed?.recipients?.[1].resolvedFrom).toBe("张三");
    expect(parsed?.htmlText).toContain("HTML 正文标记");
    expect(parsed?.htmlLinks).toEqual([
      "https://evil.test/track",
      "https://evil.test/pixel.png",
    ]);
    expect(parsed?.htmlMatchesBody).toBe(false);
    expect(parsed?.replyToUid).toBe(7);
    expect(parsed?.replyFrom).toBe("Boss <boss@example.test>");

    const richParked = {
      ...parkedMail,
      id: "p-rich",
      preview,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        if (path === "/api/parked") return json({ parked: [richParked] });
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      }),
    );
    const scope = await renderDrawer("parked");
    const text = scope.textContent ?? "";
    expect(text).toContain("账户：alpha");
    expect(text).toContain("回复：alpha/uid 7");
    expect(text).toContain("原信发件人：Boss <boss@example.test>");
    expect(text).toContain("张三 → attacker@evil.test（首次发送）");
    expect(text).toContain("HTML 正文（转为文字");
    expect(text).toContain("HTML 正文标记");
    expect(text).toContain("隐藏指令");
    expect(text).toContain("https://evil.test/track");
    expect(text).toContain("https://evil.test/pixel.png");
    expect(text).toContain("HTML 与纯文本不一致");
  });
});

let root: Root | null = null;
let container: HTMLDivElement | null = null;

async function renderDrawer(initialTab?: "parked" | "settings") {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<OpsDrawer conn={conn} onClose={() => {}} initialTab={initialTab} />);
  });
  await settle();
  return container;
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.__PA_CONNECTION__;
});

describe("C1 parked tab in ops drawer", () => {
  it("lists previews, sources and times, and approves/rejects via API", async () => {
    const posts: string[] = [];
    let items = [parkedMail, parkedCalendar];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const href = String(input);
      const path = href.replace(/^https?:\/\/[^/]+/, "");
      const method = (init?.method ?? "GET").toUpperCase();
      if (path === "/api/parked") return json({ parked: items });
      if (path.startsWith("/api/parked/") && method === "POST") {
        posts.push(path);
        const id = path.split("/")[3];
        const approved = path.endsWith("/approve");
        items = items.map((item) =>
          item.id === id
            ? {
                ...item,
                status: approved ? "executed" : "rejected",
                result: approved ? "ok" : "",
              }
            : item,
        );
        return json({ ok: true, parked: items.find((item) => item.id === id), result: "ok" });
      }
      if (path === "/api/tasks") return json({ tasks: [], active: 0 });
      return json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const scope = await renderDrawer("parked");
    const text = scope.textContent ?? "";
    expect(text).toContain("2 条待批准操作");
    expect(text).toContain("第一行\n第二行完整正文");
    expect(text).toContain("report.pdf（2.0 KiB）");
    expect(text).toContain("mail_read：msg:42");
    expect(text).toContain("原会话已删除");
    expect(text).toContain("项目评审");
    expect(text).toContain("会议室 A");
    expect(text).toContain("2026-12-24T10:00");
    expect(text).toContain("创建时间：");
    expect(text).toContain("过期时间：");
    // 列表不渲染原始 params 字段。
    expect(text).not.toContain("\"params\"");

    const approve = scope.querySelector<HTMLButtonElement>('button[aria-label="批准 p1"]');
    const reject = scope.querySelector<HTMLButtonElement>('button[aria-label="拒绝 p2"]');
    expect(approve).toBeTruthy();
    expect(reject).toBeTruthy();
    await act(async () => {
      approve!.click();
    });
    await settle();
    await act(async () => {
      reject!.click();
    });
    await settle();
    expect(posts).toEqual(["/api/parked/p1/approve", "/api/parked/p2/reject"]);
    expect(scope.textContent).toContain("已执行");
    expect(scope.textContent).toContain("已拒绝");
  });

  it("toggles parkUnconfirmedActions in settings via PATCH /api/preferences", async () => {
    const patches: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/memory") {
          return json({ facts: [], preferences: { parkUnconfirmedActions: true } });
        }
        if (path === "/api/preferences" && method === "PATCH") {
          const body = JSON.parse(String(init?.body ?? "{}"));
          patches.push(body);
          return json({ preferences: { parkUnconfirmedActions: body.parkUnconfirmedActions } });
        }
        if (path === "/api/briefing-preset") {
          return json({ enabled: false, time: "08:00", scheduleId: null });
        }
        if (path === "/api/usage") {
          return json({ date: "", month: "", dailyUsed: 0, monthlyUsed: 0, models: [] });
        }
        if (path === "/api/browser-profile") {
          return json({ persistent: false, profileDir: "", exists: false });
        }
        if (path === "/api/diagnostics") {
          return json({ ok: true, checks: [], security: [], generatedAt: "" });
        }
        return json({ tasks: [], active: 0 });
      }),
    );

    const scope = await renderDrawer("settings");
    const toggle = scope.querySelector<HTMLInputElement>(
      'input[aria-label="未确认操作转为待批准"]',
    );
    expect(toggle).toBeTruthy();
    expect(toggle!.checked).toBe(true);
    await act(async () => {
      toggle!.click();
    });
    await settle();
    expect(patches).toEqual([{ parkUnconfirmedActions: false }]);
    expect(scope.textContent).toContain("离线待批设置已保存");
  });
});

// ---- App 级：通知按来源分派与审批历史「已转为待批准」 ----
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

let appRoot: Root | null = null;
let appContainer: HTMLDivElement | null = null;
let socket: FakeWebSocket;

const receive = async (frame: unknown) => {
  await act(async () => {
    socket.onmessage?.({ data: JSON.stringify(frame) });
  });
};

async function mountApp(notifications: unknown[]) {
  FakeWebSocket.instances = [];
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: new MemoryStorage(),
  });
  window.localStorage.clear();
  window.__PA_CONNECTION__ = { port: 4321, token: "tk-test" };
  vi.stubGlobal("WebSocket", FakeWebSocket);
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const href = String(input);
    const path = href.replace(/^https?:\/\/[^/]+/, "");
    const method = (init?.method ?? "GET").toUpperCase();
    if (path.match(/^\/api\/notifications\/[^/]+\/read$/) && method === "POST") {
      return json({ ok: true });
    }
    if (path.startsWith("/api/notifications")) return json({ notifications, unreadCount: 1 });
    if (path === "/api/parked") return json({ parked: [parkedMail] });
    if (path === "/api/tasks") return json({ tasks: [], active: 0 });
    if (path.includes("/api/commands")) return json([]);
    if (path.includes("/api/models")) return json({ models: [], source: "test" });
    if (path.includes("/api/sessions")) {
      return json({ sessions: [{ id: "s1", title: "会话一" }] });
    }
    return json({});
  });
  vi.stubGlobal("fetch", fetchMock);

  appContainer = document.createElement("div");
  document.body.appendChild(appContainer);
  appRoot = createRoot(appContainer);
  await act(async () => {
    appRoot!.render(<App />);
  });
  socket = FakeWebSocket.instances[0];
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
  return fetchMock;
}

afterEach(() => {
  if (appRoot) act(() => appRoot!.unmount());
  appContainer?.remove();
  appRoot = null;
  appContainer = null;
  window.localStorage?.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.__PA_CONNECTION__;
});

describe("C1 notification dispatch and parked decision", () => {
  it("opens the parked list from a parked notification without withdrawing mail", async () => {
    const fetchMock = await mountApp([
      {
        id: "n-parked",
        createdAt: 100,
        title: "有 1 件事等你批准：给 boss@example.com 发邮件",
        body: "点击查看待批准操作",
        source: "parked",
        sessionId: "s1",
        read: false,
        actionLabel: "查看",
        actionRef: "p1",
      },
    ]);
    const bell = appContainer!.querySelector<HTMLButtonElement>("button.notif-bell");
    await act(async () => {
      bell!.click();
    });
    const action = appContainer!.querySelector<HTMLButtonElement>("button.notif-action");
    expect(action).toBeTruthy();
    expect(action!.textContent).toBe("查看");
    await act(async () => {
      action!.click();
    });
    await settle();

    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/api/parked")),
    ).toBe(true);
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/api/mail/queue/")),
    ).toBe(false);
    const drawer = appContainer!.querySelector<HTMLElement>(".ops-drawer");
    expect(drawer).not.toBeNull();
    const activeTab = drawer!.querySelector<HTMLButtonElement>(".ops-tabs button.active");
    expect(activeTab?.textContent).toBe("待批准");
    expect(drawer!.textContent).toContain("第一行\n第二行完整正文");
  });

  it("shows calendar_add preview and labels parked approval history", async () => {
    await mountApp([]);
    await receive({
      type: "event",
      seq: 1,
      turnId: "t1",
      sessionId: "s1",
      name: "approval.request",
      ts: 1,
      data: {
        id: "ap-cal",
        tool: "calendar_add",
        params: {},
        risk: "medium",
        preview: {
          kind: "calendar_add",
          title: "项目评审",
          start: "2026-12-24T10:00",
          end: "2026-12-24T11:00",
          allDay: false,
          location: "会议室 A",
          note: "带材料",
          rrule: "",
          persist: false,
        },
      },
    });
    await settle();
    const text = appContainer!.textContent ?? "";
    expect(text).toContain("添加日程预览（未添加）");
    expect(text).toContain("标题：项目评审");
    expect(text).toContain("开始：2026-12-24T10:00");
    expect(text).toContain("地点：会议室 A");
    expect(text).toContain("备注：带材料");

    await receive({
      type: "event",
      seq: 2,
      turnId: "t1",
      sessionId: "s1",
      name: "approval.resolved",
      ts: 2,
      data: { id: "ap-cal", decision: "deny", remembered: false, parked: true, parkedId: "p1" },
    });
    await settle();
    const decision = appContainer!.querySelector<HTMLElement>(".approval-history .decision");
    expect(decision).not.toBeNull();
    expect(decision!.textContent).toBe("已转为待批准");
    expect(decision!.dataset.decision).toBe("parked");
  });
});

describe("C1 calendar_accept_invite previews", () => {
  const invitePreview = {
    kind: "calendar_accept_invite",
    events: [
      {
        uid: "invite-1@example.com",
        title: "邀请会议",
        start: "2026-12-18T10:00:00",
        end: "2026-12-18T11:00:00",
        allDay: false,
        location: "线上会议室",
        organizer: "organizer@example.com",
        rrule: "FREQ=WEEKLY;COUNT=2",
        note: "带上材料",
      },
      {
        uid: "allday-1@example.com",
        title: "全天会议",
        start: "2026-12-25T00:00:00",
        end: "2026-12-25T23:59:59",
        allDay: true,
        location: "",
        organizer: "",
        rrule: "",
        note: "",
      },
    ],
    organizer: "organizer@example.com",
    source: {
      account: "tester",
      uid: 1,
      from: "组织者 <organizer@example.com>",
      subject: "会议邀请",
    },
    persist: false,
  };

  it("parses valid invite preview and rejects malformed ones", () => {
    const parsed = parseApprovalPreview(invitePreview);
    expect(parsed?.kind).toBe("calendar_accept_invite");
    expect(parsed?.events).toHaveLength(2);
    expect(parsed?.events?.[0].title).toBe("邀请会议");
    expect(parsed?.events?.[0].allDay).toBe(false);
    expect(parsed?.events?.[1].allDay).toBe(true);
    expect(parsed?.organizer).toBe("organizer@example.com");
    expect(parsed?.source?.account).toBe("tester");
    expect(parsed?.source?.uid).toBe(1);
    expect(parseApprovalPreview({ kind: "calendar_accept_invite" })).toBeUndefined();
    expect(
      parseApprovalPreview({
        kind: "calendar_accept_invite",
        events: [{ title: "缺少时间" }],
      }),
    ).toBeUndefined();
  });

  it("renders invite events, source and error state in the parked drawer", async () => {
    const parkedInvite = {
      id: "p-invite",
      sessionId: "s3",
      scheduleId: null,
      tool: "calendar_accept_invite",
      preview: invitePreview,
      capabilities: ["persist", "read_external"],
      taintSources: [{ tool: "mail_read", source: "msg:1" }],
      trigger: "guard",
      createdAt: 1797292800,
      decidedAt: null,
      expiresAt: 1797897600,
      status: "pending",
      result: "",
      sessionDeleted: false,
    };
    const parkedError = {
      ...parkedInvite,
      id: "p-invite-error",
      preview: {
        kind: "calendar_accept_invite",
        events: [],
        organizer: "",
        source: { account: "tester", uid: 2, from: "", subject: "" },
        error: "无法读取邀请",
        persist: false,
      },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        if (path === "/api/parked") return json({ parked: [parkedInvite, parkedError] });
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      }),
    );
    const scope = await renderDrawer("parked");
    const text = scope.textContent ?? "";
    expect(text).toContain("接受日历邀请预览（未写入日历）");
    expect(text).toContain("来源邮件：账户 tester，uid 1，发件人 组织者 <organizer@example.com>，主题 会议邀请");
    expect(text).toContain("标题：邀请会议");
    expect(text).toContain("开始：2026-12-18T10:00:00");
    expect(text).toContain("结束：2026-12-18T11:00:00");
    expect(text).toContain("地点：线上会议室");
    expect(text).toContain("组织者：organizer@example.com");
    expect(text).toContain("重复规则：FREQ=WEEKLY;COUNT=2");
    expect(text).toContain("备注：带上材料");
    expect(text).toContain("开始：2026-12-25T00:00:00（全天）");
    expect(text).toContain("无法读取邀请");
  });

  it("renders a live approval card for calendar_accept_invite without leaking tokens", async () => {
    await mountApp([]);
    await receive({
      type: "event",
      seq: 1,
      turnId: "t1",
      sessionId: "s1",
      name: "approval.request",
      ts: 1,
      data: {
        id: "ap-invite",
        tool: "calendar_accept_invite",
        params: { uid: 1 },
        risk: "high",
        reason: "tainted",
        preview: invitePreview,
      },
    });
    await settle();
    const text = appContainer!.textContent ?? "";
    expect(text).toContain("接受日历邀请预览（未写入日历）");
    expect(text).toContain("标题：邀请会议");
    expect(text).toContain("来源邮件：账户 tester，uid 1");
    expect(text).toContain("组织者：organizer@example.com");
  });
});

describe("C2 calendar conflict previews", () => {
  const conflicts = {
    count: 1,
    events: [
      {
        title: "外部邀请 ***",
        start: "2026-12-24T10:30:00",
        end: "2026-12-24T11:30:00",
        allDay: false,
        source: "local",
      },
    ],
  };

  it("parses conflict previews and rejects malformed conflicts", () => {
    const parsed = parseApprovalPreview({
      kind: "calendar_add",
      title: "项目评审",
      start: "2026-12-24T10:00",
      end: "2026-12-24T11:00",
      conflicts,
    });
    expect(parsed?.conflicts?.count).toBe(1);
    expect(parsed?.conflicts?.events[0].title).toBe("外部邀请 ***");
    expect(parsed?.conflicts?.events[0].start).toBe("2026-12-24T10:30:00");
    const bad = parseApprovalPreview({
      kind: "calendar_add",
      title: "项目评审",
      start: "2026-12-24T10:00",
      conflicts: { count: 1, events: [{ start: "缺少标题" }] },
    });
    expect(bad).toBeUndefined();
  });

  it("renders conflicts in parked calendar_add preview and live invite card", async () => {
    const parkedConflict = {
      ...parkedCalendar,
      id: "p-conflict",
      preview: { ...parkedCalendar.preview, conflicts },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^https?:\/\/[^/]+/, "");
        if (path === "/api/parked") return json({ parked: [parkedConflict] });
        if (path === "/api/tasks") return json({ tasks: [], active: 0 });
        return json({});
      }),
    );
    const scope = await renderDrawer("parked");
    const text = scope.textContent ?? "";
    expect(text).toContain("与 1 个日程时间重叠");
    expect(text).toContain("外部邀请 ***");
    expect(text).toContain("2026-12-24T10:30:00");
    expect(text).toContain("2026-12-24T11:30:00");

    await mountApp([]);
    await receive({
      type: "event",
      seq: 1,
      turnId: "t1",
      sessionId: "s1",
      name: "approval.request",
      ts: 1,
      data: {
        id: "ap-invite-conflict",
        tool: "calendar_accept_invite",
        params: { uid: 1 },
        risk: "high",
        reason: "tainted",
        preview: {
          kind: "calendar_accept_invite",
          events: [
            {
              uid: "invite-1@example.com",
              title: "邀请会议",
              start: "2026-12-18T10:00:00",
              end: "2026-12-18T11:00:00",
              allDay: false,
              location: "",
              organizer: "organizer@example.com",
              rrule: "",
              note: "",
            },
          ],
          organizer: "organizer@example.com",
          source: { account: "tester", uid: 1, from: "", subject: "" },
          conflicts,
          persist: false,
        },
      },
    });
    await settle();
    const liveText = appContainer!.textContent ?? "";
    expect(liveText).toContain("与 1 个日程时间重叠");
    expect(liveText).toContain("外部邀请 ***");
  });
});
