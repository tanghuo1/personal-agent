import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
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

function stubFetch(handler: (url: string, init?: RequestInit) => JsonResponse) {
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/api/tasks")) return json({ tasks: [], active: 0 });
    return handler(url, init);
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}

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
  const button = Array.from(scope!.querySelectorAll<HTMLButtonElement>(".ops-tabs button")).find(
    (b) => b.textContent === label,
  );
  expect(button).toBeTruthy();
  act(() => button!.click());
}

const schedulePayload = (overrides: Record<string, unknown> = {}) => ({
  id: "sc1",
  sessionId: "s1",
  name: "每日早报",
  prompt: "整理今日早报",
  cron: "0 8 * * *",
  enabled: true,
  createdAt: 1760000000,
  lastRunAt: 1760003600,
  nextRunAt: 1760086400,
  lastResult: "已完成，3 条新闻",
  lastResultAt: 1760003700,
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

describe("ops drawer schedules tab", () => {
  it("renders name, cron, next run and last result from /api/schedules", async () => {
    const mock = stubFetch((url) => {
      if (url.endsWith("/api/schedules")) {
        return json({ schedules: [schedulePayload()] });
      }
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("定时任务");
    await flush();

    const row = scope!.querySelector('li[data-schedule-id="sc1"]');
    expect(row).toBeTruthy();
    const text = row!.textContent ?? "";
    expect(text).toContain("每日早报");
    expect(text).toContain("0 8 * * *");
    expect(text).toContain("下次运行");
    expect(text).toContain("已完成，3 条新闻");
    expect(text).toContain("删除");

    const getCall = mock.mock.calls.find(([url]) => String(url).endsWith("/api/schedules"));
    expect(getCall).toBeTruthy();
    expect((getCall![1] as RequestInit).method).toBe("GET");
  });

  it("falls back to prompt when a schedule has no name and shows empty result state", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/schedules")) {
        return json({
          schedules: [
            schedulePayload({
              id: "sc2",
              name: "",
              prompt: "无名任务提示词",
              lastResult: null,
              lastResultAt: null,
            }),
          ],
        });
      }
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("定时任务");
    await flush();

    const row = scope!.querySelector('li[data-schedule-id="sc2"]');
    expect(row).toBeTruthy();
    expect(row!.textContent).toContain("无名任务提示词");
    expect(row!.textContent).toContain("暂无结果");
  });

  it("marks schedules created by the assistant", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/schedules")) {
        return json({
          schedules: [
            schedulePayload({ id: "sc-agent", name: "助手任务", createdBy: "agent" }),
            schedulePayload({ id: "sc-user", name: "我的任务", createdBy: "user" }),
          ],
        });
      }
      return json({}, 404);
    });

    renderDrawer();
    await flush();
    clickTab("定时任务");
    await flush();

    const agentRow = scope!.querySelector('li[data-schedule-id="sc-agent"]');
    const userRow = scope!.querySelector('li[data-schedule-id="sc-user"]');
    expect(agentRow).toBeTruthy();
    expect(userRow).toBeTruthy();
    expect(agentRow!.textContent).toContain("由助手创建");
    expect(userRow!.textContent).not.toContain("由助手创建");
  });

  it("asks for confirmation and does not delete when cancelled", async () => {
    const mock = stubFetch((url) => {
      if (url.endsWith("/api/schedules")) {
        return json({ schedules: [schedulePayload()] });
      }
      return json({}, 404);
    });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);

    renderDrawer();
    await flush();
    clickTab("定时任务");
    await flush();

    const deleteBtn = scope!.querySelector<HTMLButtonElement>(
      'li[data-schedule-id="sc1"] button',
    );
    expect(deleteBtn).toBeTruthy();
    act(() => deleteBtn!.click());
    await flush();

    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(
      mock.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === "DELETE"),
    ).toBe(false);
    expect(scope!.querySelector('li[data-schedule-id="sc1"]')).toBeTruthy();
  });

  it("deletes after confirmation and refreshes the list", async () => {
    let deleted = false;
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/schedules/sc1") && init?.method === "DELETE") {
        deleted = true;
        return json({ deleted: "sc1" });
      }
      if (url.endsWith("/api/schedules")) {
        return json({ schedules: deleted ? [] : [schedulePayload()] });
      }
      return json({}, 404);
    });
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);

    renderDrawer();
    await flush();
    clickTab("定时任务");
    await flush();

    const deleteBtn = scope!.querySelector<HTMLButtonElement>(
      'li[data-schedule-id="sc1"] button',
    );
    expect(deleteBtn).toBeTruthy();
    act(() => deleteBtn!.click());
    await flush();
    await flush();

    expect(confirmSpy).toHaveBeenCalledTimes(1);
    const deleteCall = mock.mock.calls.find(
      ([url, init]) =>
        String(url).endsWith("/api/schedules/sc1") &&
        (init as RequestInit | undefined)?.method === "DELETE",
    );
    expect(deleteCall).toBeTruthy();
    const getCalls = mock.mock.calls.filter(
      ([url, init]) =>
        String(url).endsWith("/api/schedules") &&
        ((init as RequestInit | undefined)?.method ?? "GET") === "GET",
    );
    expect(getCalls.length).toBeGreaterThanOrEqual(2);
    expect(scope!.querySelector('li[data-schedule-id="sc1"]')).toBeNull();
  });
});
