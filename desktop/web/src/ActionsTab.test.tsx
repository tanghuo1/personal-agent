import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import { groupActionsByDay, normalizeActions, type ActionItem } from "./ops";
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

function renderDrawer(onSelectSession?: (sessionId: string) => void) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(<OpsDrawer conn={conn} onClose={() => {}} onSelectSession={onSelectSession} />);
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

const pad = (n: number) => String(n).padStart(2, "0");
function dayKey(offsetDays: number): string {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function dayTs(offsetDays: number, hour: number, minute = 0): number {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  d.setHours(hour, minute, 0, 0);
  return Math.floor(d.getTime() / 1000);
}

const action = (overrides: Partial<ActionItem> = {}): ActionItem => ({
  id: "a1",
  ts: dayTs(0, 10, 30),
  sessionId: "s1",
  turnId: "t1",
  tool: "write_file",
  capabilities: ["write_workspace"],
  summary: "写入 notes/plan.md（+42 行）",
  target: "notes/plan.md",
  approvedBy: "",
  result: "ok",
  ...overrides,
});

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ops drawer actions tab", () => {
  it("groups actions by day and renders summary and result", async () => {
    const rows = [
      action({ id: "a1", ts: dayTs(0, 9, 15), summary: "写入 notes/plan.md（+42 行）" }),
      action({
        id: "a2",
        ts: dayTs(-1, 18, 5),
        sessionId: "s2",
        tool: "mail_send",
        capabilities: ["send_external"],
        summary: "发送邮件给 a@b.com：主题 周报",
        target: "a@b.com",
      }),
      action({
        id: "a3",
        ts: dayTs(0, 11, 0),
        sessionId: "s3",
        tool: "run_shell",
        capabilities: ["execute"],
        summary: "执行命令：echo hi",
        target: "echo hi",
        result: "error",
      }),
    ];
    const mock = stubFetch((url) => {
      if (url.endsWith("/api/actions")) return json({ actions: rows });
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("操作记录");
    await flush();

    const days = Array.from(scope!.querySelectorAll<HTMLElement>(".action-day"));
    expect(days.map((el) => el.dataset.day)).toEqual([dayKey(0), dayKey(-1)]);
    expect(days[0].textContent).toContain(dayKey(0));
    expect(days[0].querySelectorAll("li.action-item").length).toBe(2);
    expect(days[1].querySelectorAll("li.action-item").length).toBe(1);

    const row = scope!.querySelector('li.action-item[data-action-id="a1"]');
    expect(row?.textContent).toContain("写入 notes/plan.md（+42 行）");
    const failed = scope!.querySelector('li.action-item[data-action-id="a3"]');
    expect(failed?.textContent).toContain("失败");
    expect(failed?.getAttribute("data-result")).toBe("error");

    const getCall = mock.mock.calls.find(([url]) => String(url).endsWith("/api/actions"));
    expect(getCall).toBeTruthy();
    expect((getCall![1] as RequestInit).method).toBe("GET");
    expect(((getCall![1] as RequestInit).headers as Record<string, string>)["X-PA-Token"]).toBe("tk");
  });

  it("filters actions by capability type", async () => {
    const rows = [
      action({ id: "w", capabilities: ["write_workspace"], summary: "写入 a.md" }),
      action({ id: "e", capabilities: ["execute"], summary: "执行命令：ls" }),
      action({ id: "s", capabilities: ["send_external"], summary: "发送邮件给 a@b.com：主题 X" }),
      action({ id: "d", capabilities: ["delete"], summary: "删除日程：evt1" }),
      action({ id: "p", capabilities: ["persist"], summary: "创建定时任务：早报" }),
    ];
    stubFetch((url) => {
      if (url.endsWith("/api/actions")) return json({ actions: rows });
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("操作记录");
    await flush();

    const rowIds = () =>
      Array.from(scope!.querySelectorAll<HTMLElement>("li.action-item")).map(
        (el) => el.dataset.actionId,
      );
    expect(rowIds().sort()).toEqual(["d", "e", "p", "s", "w"]);

    const filter = (capability: string) => {
      const button = scope!.querySelector<HTMLButtonElement>(
        `.action-filters button[data-capability="${capability}"]`,
      );
      expect(button).toBeTruthy();
      act(() => button!.click());
    };

    filter("execute");
    expect(rowIds()).toEqual(["e"]);
    filter("send_external");
    expect(rowIds()).toEqual(["s"]);
    filter("delete");
    expect(rowIds()).toEqual(["d"]);
    filter("write");
    expect(rowIds()).toEqual(["w"]);
    filter("persist");
    expect(rowIds()).toEqual(["p"]);
    filter("all");
    expect(rowIds().length).toBe(5);
  });

  it("jumps to the action's session", async () => {
    const onSelectSession = vi.fn();
    stubFetch((url) => {
      if (url.endsWith("/api/actions")) {
        return json({
          actions: [
            action({ id: "a1", sessionId: "sess-jump" }),
            action({ id: "a2", sessionId: null as unknown as string }),
          ],
        });
      }
      return json({}, 404);
    });

    renderDrawer(onSelectSession);
    await flush();
    clickTab("操作记录");
    await flush();

    const jump = scope!.querySelector<HTMLButtonElement>(
      'li.action-item[data-action-id="a1"] button.action-jump',
    );
    expect(jump).toBeTruthy();
    act(() => jump!.click());
    expect(onSelectSession).toHaveBeenCalledWith("sess-jump");

    const noJump = scope!.querySelector(
      'li.action-item[data-action-id="a2"] button.action-jump',
    );
    expect(noJump).toBeNull();
  });

  it("withdraws a pending delayed mail action", async () => {
    let withdrawn = false;
    const mock = stubFetch((url, init) => {
      if (url.includes("/api/mail/queue/q1/withdraw") && init?.method === "POST") {
        withdrawn = true;
        return json({ ok: true, id: "q1" });
      }
      if (url.endsWith("/api/actions")) {
        return json({
          actions: [
            action({
              id: "m1",
              tool: "mail_send",
              capabilities: ["send_external"],
              summary: "发送邮件给 a@b.com：主题 周报",
              target: "a@b.com",
              result: withdrawn ? "cancelled" : "pending",
              queueId: withdrawn ? null : "q1",
            }),
          ],
        });
      }
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("操作记录");
    await flush();

    const row = scope!.querySelector<HTMLElement>('li.action-item[data-action-id="m1"]');
    expect(row?.textContent).toContain("待发送");
    const withdraw = row?.querySelector<HTMLButtonElement>("button.action-withdraw");
    expect(withdraw).toBeTruthy();
    expect(withdraw!.textContent).toBe("撤回");

    await act(async () => {
      withdraw!.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await flush();

    const call = mock.mock.calls.find(([url]) => String(url).includes("/api/mail/queue/q1/withdraw"));
    expect(call).toBeTruthy();
    expect((call![1] as RequestInit).method).toBe("POST");
    const updated = scope!.querySelector<HTMLElement>('li.action-item[data-action-id="m1"]');
    expect(updated?.textContent).toContain("已撤回");
    expect(updated?.getAttribute("data-result")).toBe("cancelled");
    expect(scope!.querySelector("button.action-withdraw")).toBeNull();
  });

  it("clears actions after confirmation", async () => {
    let cleared = false;
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/actions/clear") && init?.method === "POST") {
        cleared = true;
        return json({ ok: true, deleted: 1 });
      }
      if (url.endsWith("/api/actions")) {
        return json({ actions: cleared ? [] : [action({ id: "a1" })] });
      }
      return json({}, 404);
    });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);

    renderDrawer();
    await flush();
    clickTab("操作记录");
    await flush();

    const clearButton = Array.from(
      scope!.querySelectorAll<HTMLButtonElement>("button"),
    ).find((b) => b.textContent?.includes("清空操作记录"));
    expect(clearButton).toBeTruthy();
    await act(async () => {
      clearButton!.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await flush();

    expect(confirmSpy).toHaveBeenCalled();
    const clearCall = mock.mock.calls.find(([url]) => String(url).endsWith("/api/actions/clear"));
    expect(clearCall).toBeTruthy();
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(scope!.querySelectorAll("li.action-item").length).toBe(0);
  });
});

describe("actions normalization", () => {
  it("normalizes camelCase and snake_case payloads", () => {
    const normalized = normalizeActions({
      actions: [
        {
          id: "x1",
          ts: 1760000000,
          session_id: "s1",
          turn_id: "t1",
          tool: "run_shell",
          capabilities: ["execute"],
          summary: "执行命令：echo hi",
          target: "echo hi",
          approved_by: "user",
          result: "error",
        },
      ],
    });
    expect(normalized.actions).toHaveLength(1);
    expect(normalized.actions[0]).toMatchObject({
      id: "x1",
      sessionId: "s1",
      turnId: "t1",
      approvedBy: "user",
      result: "error",
    });
  });

  it("groups by local day newest first", () => {
    const grouped = groupActionsByDay([
      action({ id: "old", ts: dayTs(-1, 8) }),
      action({ id: "new", ts: dayTs(0, 9) }),
    ]);
    expect(grouped.map((g) => g.day)).toEqual([dayKey(0), dayKey(-1)]);
    expect(grouped[0].items.map((i) => i.id)).toEqual(["new"]);
  });
});
