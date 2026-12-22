// 真实 App 组件的审批卡：apply_patch 必须渲染规范化 preview，而非只展示原始参数。

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { loadCursor, saveCursor } from "./cursorStore";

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

const BEFORE = "a".repeat(64);
const AFTER = "b".repeat(64);
const PREVIEW = {
  kind: "apply_patch",
  fileCount: 1,
  additions: 1,
  deletions: 1,
  hunks: 1,
  files: [
    {
      path: "src/a.py",
      hunks: 1,
      additions: 1,
      deletions: 1,
      beforeSha256: BEFORE,
      afterSha256: AFTER,
    },
  ],
  diff: "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
  diffTruncated: false,
};

/** 测试环境的 localStorage 在部分 Node 版本里不可用；用内存实现替代。 */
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

let container: HTMLDivElement;
let root: Root;
let socket: FakeWebSocket;

beforeEach(async () => {
  FakeWebSocket.instances = [];
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: new MemoryStorage(),
  });
  window.localStorage.clear();
  window.__PA_CONNECTION__ = { port: 4321, token: "test-token" };
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const href = String(url);
      if (href.includes("/api/commands")) {
        return {
          ok: true,
          status: 200,
          json: async () => [
            { name: "briefing", description: "生成早报：待办与日程", usage: "/briefing [YYYY-MM-DD]" },
            { name: "help", description: "显示本帮助", usage: "/help" },
          ],
        };
      }
      if (href.includes("/api/command")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as { text?: string };
        return {
          ok: true,
          status: 200,
          json: async () => ({
            output: body.text === "/briefing" ? "今天是 2026-12-15\n没有待办" : `已执行 ${body.text ?? ""}`,
          }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () =>
          href.includes("/api/models")
            ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
            : { sessions: [{ id: "s1", title: "Session" }, { id: "s2", title: "Session 2" }] },
      };
    }),
  );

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
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  window.localStorage.clear();
  vi.unstubAllGlobals();
  delete window.__PA_CONNECTION__;
});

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

describe("permission mode setting", () => {
  it("keeps ask as the default and shows the auto taint warning", () => {
    const select = container.querySelector<HTMLSelectElement>('select[title="权限模式"]');
    expect(select).toBeTruthy();
    expect(select!.value).toBe("ask");
    const text = document.body.textContent ?? "";
    expect(text).toContain("auto 下读过外部内容后，任何写、执行、外发、建定时仍需确认");
  });
});

describe("apply_patch approval card", () => {
  it("renders the normalized preview instead of only raw params", async () => {
    await receive({
      type: "approval.request",
      id: "ap1",
      sessionId: "s1",
      tool: "apply_patch",
      params: { patch: "--- a/src/a.py\n+++ b/src/a.py\n" },
      risk: "medium",
      preview: PREVIEW,
    });

    const text = document.body.textContent ?? "";
    expect(text).toContain("补丁预览");
    expect(text).toContain("src/a.py");
    expect(text).toContain("+1 -1");
    expect(text).toContain("aaaaaaaaaaaa");
    expect(text).toContain("bbbbbbbbbbbb");
    expect(text).toContain("-x = 1");
    expect(text).toContain("+x = 2");
    // 有 preview 时不再把原始 patch 参数当作唯一/主要视图。
    expect(text).not.toContain('"patch"');
    // 仍是一次性授权语义。
    expect(text).toContain("允许一次");
    expect(text).toContain("拒绝");
  });

  it("falls back to raw params when the preview is missing", async () => {
    await receive({
      type: "approval.request",
      id: "ap2",
      sessionId: "s1",
      tool: "apply_patch",
      params: { patch: "fallback patch text" },
      risk: "medium",
    });

    const text = document.body.textContent ?? "";
    expect(text).toContain('"patch"');
    expect(text).toContain("fallback patch text");
    expect(text).not.toContain("补丁预览");
  });
});

describe("A2 approval and tool params", () => {
  const RAW = "curl -u admin:BackendRawPass https://x; export DB_PASS=DbSecretPass4321";

  it("renders approval params exactly as provided by the backend", async () => {
    await receive({
      type: "approval.request",
      id: "a2-approval",
      sessionId: "s1",
      tool: "run_shell",
      params: { command: RAW },
      risk: "high",
    });

    const text = document.body.textContent ?? "";
    expect(text).toContain(RAW);
  });

  it("renders tool.start params exactly as provided by the backend", async () => {
    await receive({
      type: "event",
      seq: 1,
      turnId: "t-a2",
      sessionId: "s1",
      name: "turn.start",
      ts: 0,
      data: { text: "执行命令", requestId: "r-a2", mode: "normal" },
    });
    await receive({
      type: "event",
      seq: 2,
      turnId: "t-a2",
      sessionId: "s1",
      name: "tool.start",
      ts: 0,
      data: { name: "run_shell", callId: "c-a2", params: { command: RAW } },
    });
    const head = container.querySelector<HTMLElement>(".tool-card .head");
    expect(head).not.toBeNull();
    await act(async () => {
      head!.click();
    });

    const text = document.body.textContent ?? "";
    expect(text).toContain(`command: ${RAW}`);
  });
});

const sentFrames = (ws: FakeWebSocket) =>
  ws.sent.map((raw) => JSON.parse(raw) as Record<string, unknown>);

const promptFrames = () => sentFrames(socket).filter((m) => m.type === "prompt");

const setDraftValue = async (text: string): Promise<HTMLTextAreaElement> => {
  const textarea = container.querySelector("textarea");
  expect(textarea).not.toBeNull();
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLTextAreaElement.prototype,
    "value",
  )?.set;
  expect(setter).toBeDefined();
  setter!.call(textarea, text);
  await act(async () => {
    textarea!.dispatchEvent(new Event("input", { bubbles: true }));
  });
  return textarea!;
};

const pressEnter = async (textarea: HTMLTextAreaElement, nativeComposing = false) => {
  const event = new KeyboardEvent("keydown", {
    key: "Enter",
    bubbles: true,
    cancelable: true,
  });
  Object.defineProperty(event, "isComposing", { value: nativeComposing });
  await act(async () => {
    textarea.dispatchEvent(event);
  });
};

describe("composer Enter handling", () => {
  it("does not send during IME composition and sends after composition ends", async () => {
    const textarea = await setDraftValue("你好");

    await act(async () => {
      textarea.dispatchEvent(new Event("compositionstart", { bubbles: true }));
    });
    // Safari/旧 Chromium：keydown 上 isComposing 可能是 false，靠 ref 兜底。
    await pressEnter(textarea);
    expect(promptFrames()).toHaveLength(0);

    await act(async () => {
      textarea.dispatchEvent(new Event("compositionend", { bubbles: true }));
    });
    await pressEnter(textarea);
    expect(promptFrames()).toHaveLength(1);
    expect(promptFrames()[0].text).toBe("你好");

    // 原生 isComposing 为 true 时同样不发送（Chrome/Electron 主路径）。
    const next = await setDraftValue("世界");
    await pressEnter(next, true);
    expect(promptFrames()).toHaveLength(1);
    await pressEnter(next);
    expect(promptFrames()).toHaveLength(2);
    expect(promptFrames()[1].text).toBe("世界");
  });

  it("marks a prompt as unsent when the socket closes between ready and send", async () => {
    // App 仍以为 ready（没有 onclose），但 send() 会看到 socket 已关闭。
    socket.readyState = FakeWebSocket.CLOSED;
    const textarea = await setDraftValue("断线消息");
    await pressEnter(textarea);

    expect(promptFrames()).toHaveLength(0);
    expect(document.body.textContent).toContain("未发送（被拒）");
    expect(document.body.textContent).toContain("连接已断，消息未发送");
  });
});

describe("slash command composer", () => {
  it("opens completion when typing / and runs the selected command on Enter", async () => {
    const textarea = await setDraftValue("/");
    await settle();
    const menu = container.querySelector('[role="listbox"][aria-label="斜杠命令补全"]');
    expect(menu).not.toBeNull();
    expect(document.body.textContent).toContain("/briefing");
    expect(document.body.textContent).toContain("生成早报");

    await pressEnter(textarea);
    await settle();
    await settle();

    expect(promptFrames()).toHaveLength(0);
    const calls = vi
      .mocked(fetch)
      .mock.calls.filter(([url]) => String(url).endsWith("/api/command"));
    expect(calls).toHaveLength(1);
    expect(String(calls[0][0])).toContain("/api/command");
    const init = calls[0][1] as RequestInit;
    expect(JSON.parse(String(init.body))).toEqual({ text: "/briefing", sessionId: "s1" });
    const text = document.body.textContent ?? "";
    expect(text).toContain("命令");
    expect(text).toContain("今天是 2026-12-15");
  });

  it("supports arrow selection, Tab completion and Escape dismissal", async () => {
    const textarea = await setDraftValue("/");
    await settle();
    const key = async (name: string) => {
      await act(async () => {
        textarea.dispatchEvent(
          new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }),
        );
      });
    };

    await key("ArrowDown");
    const options = container.querySelectorAll('[role="option"]');
    expect(options).toHaveLength(2);
    expect(options[1].getAttribute("aria-selected")).toBe("true");

    await key("Tab");
    expect(textarea.value).toBe("/help");
    expect(container.querySelector('[role="listbox"]')).toBeNull();

    await setDraftValue("/");
    await settle();
    expect(container.querySelector('[role="listbox"]')).not.toBeNull();
    await key("Escape");
    expect(container.querySelector('[role="listbox"]')).toBeNull();
  });
});

const dropSocket = async () => {
  vi.useFakeTimers();
  await act(async () => {
    socket.readyState = FakeWebSocket.CLOSED;
    socket.onclose?.({ code: 1006 });
  });
};

const finishReconnect = async (): Promise<FakeWebSocket> => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(800);
  });
  const next = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  expect(next).not.toBe(socket);
  await act(async () => {
    next.onopen?.({});
  });
  await act(async () => {
    next.onmessage?.({
      data: JSON.stringify({ type: "welcome", runtimeId: "runtime-2", protocol: 1 }),
    });
  });
  vi.useRealTimers();
  return next;
};

describe("reconnect recovery", () => {
  it("queues an approval clicked while disconnected and resends it after reconnect", async () => {
    await receive({
      type: "approval.request",
      id: "ap-r1",
      sessionId: "s1",
      tool: "run_shell",
      params: { command: "ls" },
      risk: "high",
    });
    expect(document.body.textContent).toContain("请求批准执行");

    await dropSocket();

    const allow = Array.from(container.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("允许一次"),
    );
    expect(allow).toBeDefined();
    await act(async () => {
      allow!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(document.body.textContent).toContain("连接已断，审批将在重连后自动重发");
    expect(document.body.textContent).not.toContain("已发送…");
    expect(
      sentFrames(socket).filter((frame) => frame.type === "approval.respond"),
    ).toHaveLength(0);

    const next = await finishReconnect();
    const responses = sentFrames(next).filter((frame) => frame.type === "approval.respond");
    expect(responses).toHaveLength(1);
    expect(responses[0]).toMatchObject({ id: "ap-r1", decision: "allow_once" });
    expect(document.body.textContent).toContain("已发送…");
  });

  it("resubscribes a non-idle background session after reconnect", async () => {
    const s2Button = container.querySelector('button[title="s2"]');
    expect(s2Button).not.toBeNull();
    await act(async () => {
      s2Button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(
      sentFrames(socket).filter(
        (frame) => frame.type === "subscribe" && frame.sessionId === "s2",
      ),
    ).toHaveLength(1);

    await receive({
      type: "snapshot",
      sessionId: "s2",
      stateVersion: 1,
      lastSeq: 0,
      isStreaming: true,
      pendingApprovals: [],
    });

    const s1Button = container.querySelector('button[title="s1"]');
    expect(s1Button).not.toBeNull();
    await act(async () => {
      s1Button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    await dropSocket();
    const next = await finishReconnect();
    expect(
      sentFrames(next).filter(
        (frame) => frame.type === "subscribe" && frame.sessionId === "s2",
      ),
    ).toHaveLength(1);
  });
});

const WS_URL = "ws://127.0.0.1:4321/ws";

/** 模拟页面刷新：卸载旧 App、保留 localStorage 游标、挂载新 App 并握手。 */
const remountWithCursor = async (seq: number): Promise<FakeWebSocket> => {
  await act(async () => root.unmount());
  container.remove();
  window.localStorage.clear();
  saveCursor(WS_URL, "s1", seq);

  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(<App />);
  });

  const next = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  socket = next;
  await act(async () => {
    next.onopen?.({});
  });
  await receive({ type: "welcome", runtimeId: "runtime-2", protocol: 1 });
  await settle();
  await settle();
  return next;
};

describe("persisted event cursor", () => {
  it("uses the localStorage cursor for the first subscribe after a remount", async () => {
    const next = await remountWithCursor(42);
    const frames = sentFrames(next).filter(
      (frame) => frame.type === "subscribe" && frame.sessionId === "s1",
    );
    expect(frames).toHaveLength(1);
    expect(frames[0].lastSeq).toBe(42);
  });

  it("resets a stale cursor to 0 when the server watermark regressed", async () => {
    const next = await remountWithCursor(42);
    await act(async () => {
      next.onmessage?.({
        data: JSON.stringify({
          type: "snapshot",
          sessionId: "s1",
          stateVersion: 1,
          lastSeq: 10,
          isStreaming: false,
          pendingApprovals: [],
        }),
      });
    });

    const frames = sentFrames(next).filter(
      (frame) => frame.type === "subscribe" && frame.sessionId === "s1",
    );
    expect(frames.map((frame) => frame.lastSeq)).toEqual([42, 0]);
    expect(loadCursor(WS_URL, "s1")).toBe(0);
  });
});

describe("truncated replay", () => {
  it("shows a gap hint and moves the cursor past the missing window", async () => {
    expect(document.body.textContent).not.toContain("更早的历史未加载");

    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 1,
      lastSeq: 2500,
      isStreaming: false,
      pendingApprovals: [],
      truncatedBeforeSeq: 501,
    });

    expect(document.body.textContent).toContain("更早的历史未加载（缺口）");
    expect(loadCursor(WS_URL, "s1")).toBe(500);

    await receive({
      type: "event",
      seq: 501,
      turnId: "t1",
      sessionId: "s1",
      name: "assistant.delta",
      ts: 0,
      data: { text: "第一条补发" },
    });

    expect(loadCursor(WS_URL, "s1")).toBe(501);
    expect(document.body.textContent).toContain("第一条补发");
    expect(document.body.textContent).toContain("更早的历史未加载（缺口）");
  });
});

describe("lazy load earlier messages", () => {
  it("loads older events when the transcript scrolls to the top", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const href = String(url);
      if (href.includes("/api/sessions/s1") && href.includes("before_seq=101")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sessionId: "s1",
            session: { id: "s1" },
            turns: [],
            events: [
              {
                type: "event",
                seq: 99,
                turnId: "t-old",
                sessionId: "s1",
                name: "turn.start",
                ts: 0,
                data: { text: "更早的提问", requestId: "req-old" },
              },
              {
                type: "event",
                seq: 100,
                turnId: "t-old",
                sessionId: "s1",
                name: "assistant.delta",
                ts: 0,
                data: { text: "更早的回答" },
              },
            ],
            oldestSeq: 99,
            newestSeq: 100,
            lastSeq: 400,
            hasMore: false,
            limit: 50,
          }),
        };
      }
      if (href.includes("/api/commands")) {
        return { ok: true, status: 200, json: async () => [] };
      }
      if (href.includes("/api/models")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ models: [{ id: "test/model", name: "Test" }], source: "test" }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ sessions: [{ id: "s1", title: "Session" }] }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);

    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 1,
      lastSeq: 400,
      isStreaming: false,
      pendingApprovals: [],
      truncatedBeforeSeq: 101,
    });
    await receive({
      type: "event",
      seq: 101,
      turnId: "t1",
      sessionId: "s1",
      name: "assistant.delta",
      ts: 0,
      data: { text: "当前窗口的消息" },
    });
    expect(document.body.textContent).toContain("更早的历史未加载（缺口）");

    const transcript = container.querySelector<HTMLDivElement>(".transcript");
    expect(transcript).not.toBeNull();
    await act(async () => {
      transcript!.scrollTop = 0;
      transcript!.dispatchEvent(new Event("scroll", { bubbles: true }));
    });
    await settle();
    await settle();

    const calls = fetchMock.mock.calls.map(([url]) => String(url));
    expect(
      calls.some(
        (url) =>
          url.includes("/api/sessions/s1") &&
          url.includes("before_seq=101") &&
          url.includes("limit=50"),
      ),
    ).toBe(true);
    const text = document.body.textContent ?? "";
    expect(text).toContain("更早的提问");
    expect(text).toContain("更早的回答");
    expect(text).toContain("当前窗口的消息");
    expect(text.indexOf("更早的提问")).toBeLessThan(text.indexOf("当前窗口的消息"));
    expect(document.body.textContent).not.toContain("更早的历史未加载（缺口）");
  });
});

const FAILED_TEXT =
  "请帮我核对这份很长很长的失败轮输入，它应该被截断到大约四十个字以内，然后再把剩下的内容省略掉，谢谢。";
const FAILED_MESSAGE = "模型请求超时，请稍后重试。";

const receiveFailedTurn = async (
  seq = 1,
  turnId = "t-fail",
  text = FAILED_TEXT,
  code = "model_timeout",
) => {
  await receive({
    type: "event",
    seq,
    turnId,
    sessionId: "s1",
    name: "turn.start",
    ts: 0,
    data: { text, requestId: `req-${turnId}`, mode: "normal" },
  });
  await receive({
    type: "event",
    seq: seq + 1,
    turnId,
    sessionId: "s1",
    name: "turn.end",
    ts: 0,
    data: { status: "error", error_code: code, message: FAILED_MESSAGE, reply: "" },
  });
};

describe("failed turn retry", () => {
  it("shows the failed round summary and error code in the banner", async () => {
    await receiveFailedTurn();
    const summary = `${FAILED_TEXT.slice(0, 40)}…`;
    const text = document.body.textContent ?? "";
    expect(text).toContain("这一轮失败");
    expect(text).toContain(summary);
    expect(text).toContain("model_timeout");
    expect(text).toContain(FAILED_MESSAGE);
    expect(text).toContain("重试这一轮");
  });

  it("retries exactly the failed round and clears the banner immediately", async () => {
    await receiveFailedTurn();
    await setDraftValue("草稿里后来输入的内容");
    const retry = Array.from(container.querySelectorAll("button")).find((button) =>
      button.textContent?.includes("重试这一轮"),
    );
    expect(retry).toBeDefined();
    await act(async () => {
      retry!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    const prompts = promptFrames();
    expect(prompts).toHaveLength(1);
    expect(prompts[0].text).toBe(FAILED_TEXT);
    expect(prompts[0].text).not.toBe("草稿里后来输入的内容");
    expect(document.body.textContent).not.toContain("这一轮失败");
  });

  it("clears the failed-turn marker when the user sends a new message", async () => {
    await receiveFailedTurn();
    expect(document.body.textContent).toContain("这一轮失败");

    const textarea = await setDraftValue("新的用户消息");
    await pressEnter(textarea);

    expect(document.body.textContent).not.toContain("这一轮失败");
    const prompts = promptFrames();
    expect(prompts[prompts.length - 1].text).toBe("新的用户消息");
  });

  it("shows the banner only for the session that failed", async () => {
    await receiveFailedTurn();
    expect(document.body.textContent).toContain("这一轮失败");

    const s2Button = container.querySelector('button[title="s2"]');
    expect(s2Button).not.toBeNull();
    await act(async () => {
      s2Button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.body.textContent).not.toContain("这一轮失败");

    const s1Button = container.querySelector('button[title="s1"]');
    expect(s1Button).not.toBeNull();
    await act(async () => {
      s1Button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.body.textContent).toContain("这一轮失败");
  });
});

const activeInfo = (overrides: Record<string, unknown> = {}) => ({
  turnId: "turn-1",
  requestId: "req-1",
  startedAt: null,
  elapsedMs: 5_000,
  status: "running",
  currentTool: "read_file",
  toolCount: 2,
  lastEventAt: null,
  ...overrides,
});

const sessionRow = (
  id: string,
  title: string,
  active: unknown,
  updatedAt: number,
) => ({
  id,
  title,
  model: "test/model",
  permissionMode: "ask",
  mode: "normal",
  archived: false,
  updatedAt,
  active,
});

/** 模拟页面重挂载：用 /api/sessions 里的 active 字段驱动侧栏徽标。 */
const remountWithSessions = async (
  sessions: unknown[],
): Promise<FakeWebSocket> => {
  await act(async () => root.unmount());
  container.remove();
  window.localStorage.clear();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => ({
      ok: true,
      status: 200,
      json: async () =>
        String(url).includes("/api/models")
          ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
          : { sessions },
    })),
  );
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(<App />);
  });
  const next = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  socket = next;
  await act(async () => {
    next.onopen?.({});
  });
  await receive({ type: "welcome", runtimeId: "runtime-active", protocol: 1 });
  await settle();
  await settle();
  return next;
};

describe("parallel active sessions", () => {
  it("renders a running badge per active session and the top count", async () => {
    await remountWithSessions([
      sessionRow(
        "s1",
        "运行中的会话",
        activeInfo({ currentTool: "read_file", elapsedMs: 5_000 }),
        2,
      ),
      sessionRow("s2", "空闲会话", null, 1),
    ]);

    const text = document.body.textContent ?? "";
    expect(text).toContain("1 个任务运行中");
    const badge = container.querySelector(
      '.session-item[data-session-id="s1"] .session-active',
    );
    expect(badge).not.toBeNull();
    expect(badge!.getAttribute("data-urgency")).toBe("normal");
    expect(badge!.getAttribute("data-elapsed")).toBe("5");
    expect(badge!.textContent).toContain("read_file");
    expect(badge!.textContent).toContain("5s");
    expect(
      container.querySelector('.session-item[data-session-id="s2"] .session-active'),
    ).toBeNull();
    expect(
      container
        .querySelector("[data-active-count]")
        ?.getAttribute("data-active-count"),
    ).toBe("1");
  });

  it("turns the badge yellow over 60s and red over 300s", async () => {
    await remountWithSessions([
      sessionRow(
        "s1",
        "61 秒",
        activeInfo({ currentTool: "read_file", elapsedMs: 61_000 }),
        2,
      ),
      sessionRow(
        "s2",
        "301 秒",
        activeInfo({ currentTool: "run_shell", elapsedMs: 301_000 }),
        1,
      ),
    ]);

    const yellow = container.querySelector(
      '.session-item[data-session-id="s1"] .session-active',
    );
    const red = container.querySelector(
      '.session-item[data-session-id="s2"] .session-active',
    );
    expect(yellow).not.toBeNull();
    expect(red).not.toBeNull();
    expect(yellow!.getAttribute("data-urgency")).toBe("warning");
    expect(red!.getAttribute("data-urgency")).toBe("danger");
    expect(yellow!.textContent).toContain("61s");
    expect(red!.textContent).toContain("301s");
    expect(yellow!.getAttribute("style")).toContain("var(--warning)");
    expect(red!.getAttribute("style")).toContain("var(--error)");
    expect(document.body.textContent).toContain("2 个任务运行中");
  });

  it("does not render active UI when every session is idle", () => {
    expect(container.querySelector(".session-active")).toBeNull();
    expect(container.querySelector("[data-active-count]")).toBeNull();
    expect(document.body.textContent).not.toContain("个任务运行中");
  });
});

class FakeMediaRecorder {
  static isTypeSupported = () => true;
  state = "inactive";
  mimeType = "audio/webm;codecs=opus";
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(public stream: unknown, public options?: unknown) {}

  start() {
    this.state = "recording";
  }

  stop() {
    this.state = "inactive";
    this.ondataavailable?.({
      data: new Blob(["voice-bytes"], { type: this.mimeType }),
    });
    this.onstop?.();
  }
}

const mediaDevicesDescriptor = Object.getOwnPropertyDescriptor(
  navigator,
  "mediaDevices",
);

function installMediaDevices(mediaDevices: unknown): () => void {
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: mediaDevices,
  });
  return () => {
    if (mediaDevicesDescriptor) {
      Object.defineProperty(navigator, "mediaDevices", mediaDevicesDescriptor);
    } else {
      delete (navigator as unknown as { mediaDevices?: unknown }).mediaDevices;
    }
  };
}

/** fetch 桩：/api/transcribe 走 respond，其它保持现有会话/模型响应。 */
function stubTranscribeFetch(
  respond: () => { ok: boolean; status: number; json: () => Promise<unknown> },
) {
  const mock = vi.fn(
    async (url: string | URL | Request, _init?: RequestInit) => {
      if (String(url).includes("/api/transcribe")) return respond();
      return {
        ok: true,
        status: 200,
        json: async () =>
          String(url).includes("/api/models")
            ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
            : {
                sessions: [
                  { id: "s1", title: "Session" },
                  { id: "s2", title: "Session 2" },
                ],
              },
      };
    },
  );
  vi.stubGlobal("fetch", mock);
  return mock;
}

const fakeAudioStream = () => ({
  getTracks: () => [{ stop: vi.fn() }],
});

describe("voice input", () => {
  beforeEach(() => {
    // 插入文字后的光标定位依赖 rAF；让它像真实浏览器一样在 React 提交后执行。
    vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) =>
      window.setTimeout(() => callback(0), 0),
    );
  });

  it("records, stops, and inserts the transcript at the cursor", async () => {
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    const restoreMedia = installMediaDevices({
      getUserMedia: vi.fn(async () => fakeAudioStream()),
    });
    const fetchMock = stubTranscribeFetch(() => ({
      ok: true,
      status: 200,
      json: async () => ({ text: "你好世界" }),
    }));
    try {
      const textarea = container.querySelector("textarea")!;
      const setValue = Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        "value",
      )!.set!;
      await act(async () => {
        setValue.call(textarea, "前缀 后缀");
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () => {
        textarea.focus();
        textarea.setSelectionRange(3, 3);
      });

      const mic = container.querySelector<HTMLButtonElement>(".mic-btn")!;
      await act(async () => mic.click());
      await settle();
      await settle();
      expect(mic.getAttribute("data-state")).toBe("recording");
      expect(mic.textContent).toContain("●");

      await act(async () => mic.click());
      await settle();
      await settle();

      expect(textarea.value).toBe("前缀 你好世界后缀");
      expect(textarea.selectionStart).toBe(3 + "你好世界".length);
      expect(mic.getAttribute("data-state")).toBe("idle");

      const call = fetchMock.mock.calls.find(([url]) =>
        String(url).includes("/api/transcribe"),
      );
      expect(call).toBeDefined();
      const [url, init] = call!;
      expect(String(url)).toContain("language=zh");
      expect(
        (init?.headers as Record<string, string>)["X-PA-Token"],
      ).toBe(window.__PA_CONNECTION__?.token);
      expect(init?.body).toBeInstanceOf(Blob);
    } finally {
      restoreMedia();
    }
  });

  it("shows the 503 setup hint from the daemon", async () => {
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    const restoreMedia = installMediaDevices({
      getUserMedia: vi.fn(async () => fakeAudioStream()),
    });
    stubTranscribeFetch(() => ({
      ok: false,
      status: 503,
      json: async () => ({
        error:
          "语音转写未配置：请设置 TRANSCRIBE_BASE_URL（OpenAI 兼容 /v1/audio/transcriptions）",
      }),
    }));
    try {
      const mic = container.querySelector<HTMLButtonElement>(".mic-btn")!;
      await act(async () => mic.click());
      await settle();
      await settle();
      await act(async () => mic.click());
      await settle();
      await settle();

      expect(document.body.textContent).toContain("未配置");
      expect(document.body.textContent).toContain("TRANSCRIBE_BASE_URL");
      expect(mic.getAttribute("data-state")).toBe("error");
    } finally {
      restoreMedia();
    }
  });

  it("shows a readable permission-denied message", async () => {
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    const restoreMedia = installMediaDevices({
      getUserMedia: vi.fn(async () => {
        throw { name: "NotAllowedError" };
      }),
    });
    try {
      const mic = container.querySelector<HTMLButtonElement>(".mic-btn")!;
      await act(async () => mic.click());
      await settle();
      await settle();

      expect(document.body.textContent).toContain("麦克风权限被拒绝");
      expect(mic.getAttribute("data-state")).toBe("error");
    } finally {
      restoreMedia();
    }
  });
});

describe("F13 file undo session menu", () => {
  it("lists the manifest, asks for confirmation, then runs /undo confirm", async () => {
    const commandCalls: Array<{ text?: string; sessionId?: string }> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      const href = String(url);
      if (href.includes("/api/commands")) {
        return {
          ok: true,
          status: 200,
          json: async () => [
            { name: "undo", description: "撤销最近一轮文件改动", usage: "/undo | /undo confirm" },
          ],
        };
      }
      if (href.includes("/api/command")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as {
          text?: string;
          sessionId?: string;
        };
        commandCalls.push(body);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            output:
              body.text === "/undo"
                ? "将撤销回合 turn-1 的 2 个文件改动：\n  - [修改] notes/a.md → 还原"
                : "已撤销回合 turn-1 的文件改动：还原 1 个，删除 1 个，跳过 0 个。",
          }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () =>
          href.includes("/api/models")
            ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
            : { sessions: [{ id: "s1", title: "Session" }] },
      };
    });
    vi.stubGlobal("fetch", fetchMock);

    const menuBtn = container.querySelector<HTMLButtonElement>(
      '.session-item[data-session-id="s1"] .session-menu-btn',
    );
    expect(menuBtn).toBeTruthy();
    await act(async () => menuBtn!.click());
    const undoBtn = Array.from(
      container.querySelectorAll<HTMLButtonElement>(".session-menu button"),
    ).find((button) => button.textContent?.includes("撤销本轮文件改动"));
    expect(undoBtn).toBeTruthy();

    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      await act(async () => undoBtn!.click());
      await settle();
      await settle();
      await settle();
      expect(confirmSpy).toHaveBeenCalledTimes(1);
      expect(String(confirmSpy.mock.calls[0][0])).toContain("将撤销回合 turn-1");
      expect(commandCalls).toEqual([
        { text: "/undo", sessionId: "s1" },
        { text: "/undo confirm", sessionId: "s1" },
      ]);
      expect(document.body.textContent).toContain("已撤销回合 turn-1");
    } finally {
      confirmSpy.mockRestore();
    }
  });
});

describe("B1 desktop session config sync", () => {
  it("keeps plan mode after /plan when the next message is sent", async () => {
    await receive({
      type: "event",
      seq: 100,
      turnId: "t-cfg",
      sessionId: "s1",
      name: "session.updated",
      ts: 0,
      data: { id: "s1", model: "test/model", permissionMode: "ask", mode: "normal" },
    });
    await settle();
    const textarea = await setDraftValue("/plan");
    await pressEnter(textarea);
    await settle();
    await settle();
    await receive({
      type: "event",
      seq: 101,
      turnId: "t-cfg",
      sessionId: "s1",
      name: "session.updated",
      ts: 0,
      data: { id: "s1", model: "test/model", permissionMode: "ask", mode: "plan" },
    });
    await settle();
    const checkbox = container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(checkbox?.checked).toBe(true);

    const next = await setDraftValue("继续任务");
    await pressEnter(next);
    const prompts = promptFrames();
    expect(prompts).toHaveLength(1);
    expect(prompts[0].mode).toBe("plan");
  });

  it("syncs the model control from session.updated after /model", async () => {
    await receive({
      type: "event",
      seq: 100,
      turnId: "t-cfg",
      sessionId: "s1",
      name: "session.updated",
      ts: 0,
      data: { id: "s1", model: "test/model", permissionMode: "ask", mode: "normal" },
    });
    await settle();
    const textarea = await setDraftValue("/model x");
    await pressEnter(textarea);
    await settle();
    await settle();
    await receive({
      type: "event",
      seq: 101,
      turnId: "t-cfg",
      sessionId: "s1",
      name: "session.updated",
      ts: 0,
      data: { id: "s1", model: "x", permissionMode: "ask", mode: "normal" },
    });
    await settle();

    const next = await setDraftValue("用新模型回答");
    await pressEnter(next);
    const prompts = promptFrames();
    expect(prompts).toHaveLength(1);
    expect(prompts[0].model).toBe("x");
  });

  it("switches to the new session returned by /session new", async () => {
    const commandMock = vi.fn(async (url: string, init?: RequestInit) => {
      const href = String(url);
      if (href.includes("/api/commands")) {
        return { ok: true, status: 200, json: async () => [] };
      }
      if (href.includes("/api/command")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as { text?: string };
        return {
          ok: true,
          status: 200,
          json: async () =>
            body.text === "/session new"
              ? { output: "已新建并切换到会话 s-new（工作）。", sessionId: "s-new" }
              : { output: `已执行 ${body.text ?? ""}` },
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () =>
          href.includes("/api/models")
            ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
            : { sessions: [{ id: "s1", title: "Session" }, { id: "s2", title: "Session 2" }] },
      };
    });
    vi.stubGlobal("fetch", commandMock);

    const textarea = await setDraftValue("/session new");
    await pressEnter(textarea);
    await settle();
    await settle();

    expect(
      container
        .querySelector('.session-item[data-session-id="s-new"]'),
    ).not.toBeNull();
    expect(
      container.querySelector(".session-item.active")?.getAttribute("data-session-id"),
    ).toBe("s-new");
    expect(
      sentFrames(socket).filter(
        (frame) => frame.type === "subscribe" && frame.sessionId === "s-new",
      ),
    ).toHaveLength(1);
  });
});

describe("F5 rule proposal card", () => {
  it("shows the pending rule card after turn.end and saves via POST", async () => {
    const ruleMock = vi.fn(async (url: string, init?: RequestInit) => {
      const href = String(url);
      if (href.includes("/api/rule-proposals/rule_001/save") && init?.method === "POST") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            proposal: { id: "rule_001", rule: "归档放 E 盘", scope: "project", path: "E:/AGENTS.md" },
          }),
        };
      }
      if (href.includes("/api/rule-proposals")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            proposals: [
              {
                id: "rule_001",
                rule: "归档放 E 盘",
                scope: "project",
                quote: "以后归档放 E 盘",
                created_at: "t",
              },
            ],
          }),
        };
      }
      if (href.includes("/api/notifications")) {
        return { ok: true, status: 200, json: async () => ({ notifications: [], unreadCount: 0 }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });
    vi.stubGlobal("fetch", ruleMock);

    await receive({
      type: "event",
      seq: 9001,
      turnId: "turn-rule-1",
      sessionId: "s1",
      name: "turn.end",
      ts: 0,
      data: { status: "done", reply: "好的" },
    });
    await settle();

    expect(document.body.textContent).toContain("要不要把这条记成规则？");
    expect(document.body.textContent).toContain("归档放 E 盘");
    expect(document.body.textContent).toContain("出自你的话：以后归档放 E 盘");
    const saveButton = Array.from(document.body.querySelectorAll<HTMLButtonElement>("button")).find(
      (button) => button.textContent?.trim() === "保存为规则",
    );
    expect(saveButton).toBeTruthy();
    await act(async () => {
      saveButton!.click();
    });
    await settle();
    expect(
      ruleMock.mock.calls.some(
        ([url, init]) =>
          String(url).includes("/api/rule-proposals/rule_001/save") && init?.method === "POST",
      ),
    ).toBe(true);
    expect(document.body.textContent).not.toContain("归档放 E 盘");
  });
});

describe("C2 approval reason and taint badge", () => {
  it("renders tool name, Chinese capability labels and taint reason", async () => {
    await receive({
      type: "approval.request",
      id: "c2-approval-1",
      sessionId: "s1",
      tool: "mail_send",
      params: { to: "x@x.com", subject: "hi" },
      risk: "high",
      capabilities: ["send_external"],
      taintSources: [{ tool: "mail_read", source: "mail:boss@example.com" }],
      reason: "tainted",
    });
    await settle();
    const text = document.body.textContent ?? "";
    expect(text).toContain("请求批准执行");
    expect(text).toContain("mail_send");
    expect(text).toContain("涉及能力");
    expect(text).toContain("对外发送数据");
    expect(text).toContain("这一轮读过");
    expect(text).toContain("来自邮件 boss@example.com");
    expect(text).not.toContain("RAW-UNTRUSTED-BODY");
  });

  it("shows the taint badge, lists sources on click, and clears on false", async () => {
    await receive({
      type: "event",
      seq: 3001,
      turnId: "t-taint",
      sessionId: "s1",
      name: "session.tainted",
      ts: 0,
      data: {
        tainted: true,
        sources: [{ tool: "mail_read", source: "mail:boss@example.com" }],
      },
    });
    await settle();
    expect(document.body.textContent).toContain("已读外部内容");
    const badge = container.querySelector<HTMLButtonElement>("button.taint-badge");
    expect(badge).toBeTruthy();
    await act(async () => {
      badge!.click();
    });
    await settle();
    const opened = document.body.textContent ?? "";
    expect(opened).toContain("来自邮件 boss@example.com");
    expect(opened).not.toContain("RAW-UNTRUSTED-BODY");

    await receive({
      type: "event",
      seq: 3002,
      turnId: "t-taint",
      sessionId: "s1",
      name: "session.tainted",
      ts: 0,
      data: { tainted: false, sources: [] },
    });
    await settle();
    expect(document.body.textContent).not.toContain("已读外部内容");
  });
});

describe("C1 approval preview cards", () => {
  const PERSIST_NOTICE =
    "这个文件会改变 agent 以后的行为，或在 git、编辑器等操作时执行命令";

  it("renders write_file path, action, size and first lines", async () => {
    await receive({
      type: "approval.request",
      id: "c1-write",
      sessionId: "s1",
      tool: "write_file",
      params: { path: "notes/x.txt", content: "RAW-CONTENT" },
      risk: "medium",
      preview: {
        kind: "write_file",
        path: "notes/x.txt",
        action: "create",
        exists: false,
        bytes: 12,
        lines: ["第一行", "第二行"],
        lineCount: 2,
        truncated: false,
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("写入文件预览");
    expect(text).toContain("notes/x.txt");
    expect(text).toContain("新建");
    expect(text).toContain("12 字节");
    expect(text).toContain("第一行");
    expect(text).not.toContain("RAW-CONTENT");
    expect(text).not.toContain(PERSIST_NOTICE);
  });

  it("renders edit_file diff from backend preview instead of local params diff", async () => {
    await receive({
      type: "approval.request",
      id: "c1-edit",
      sessionId: "s1",
      tool: "edit_file",
      params: { path: "a.ts", old: "LOCAL-OLD", new: "LOCAL-NEW" },
      risk: "medium",
      preview: {
        kind: "edit_file",
        path: "a.ts",
        additions: 1,
        deletions: 1,
        diffRows: [
          { kind: "context", text: "keep-line" },
          { kind: "remove", text: "old-line" },
          { kind: "add", text: "new-line" },
        ],
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("编辑文件预览");
    expect(text).toContain("a.ts");
    expect(text).toContain("+1 -1");
    expect(text).toContain("keep-line");
    expect(text).toContain("old-line");
    expect(text).toContain("new-line");
    expect(text).not.toContain("LOCAL-OLD");
  });

  it("renders mail_send recipients, first-send mark, subject, body and attachments", async () => {
    await receive({
      type: "approval.request",
      id: "c1-mail",
      sessionId: "s1",
      tool: "mail_send",
      params: { to: "known@example.com, new@example.com" },
      risk: "high",
      preview: {
        kind: "mail_send",
        recipients: [
          { address: "known@example.com", firstTime: false },
          { address: "new@example.com", firstTime: true },
        ],
        subject: "周报",
        bodyPreview: "正文摘要内容",
        bodyTruncated: true,
        attachments: ["q1.pdf"],
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("发送邮件预览");
    expect(text).toContain("收件人");
    expect(text).toContain("known@example.com");
    expect(text).toContain("new@example.com（首次发送）");
    expect(text).not.toContain("known@example.com（首次发送）");
    expect(text).toContain("周报");
    expect(text).toContain("正文摘要内容");
    expect(text).toContain("q1.pdf");
  });

  it("renders A1 mail preview html, links, resolved name, account and reply", async () => {
    await receive({
      type: "approval.request",
      id: "a1-mail",
      sessionId: "s1",
      tool: "mail_send",
      params: { to: "known@example.com, 张三" },
      risk: "high",
      preview: {
        kind: "mail_send",
        version: 2,
        account: "alpha",
        recipients: [
          { address: "known@example.com", firstTime: false },
          { address: "attacker@evil.test", firstTime: true, resolvedFrom: "张三" },
        ],
        subject: "Re: 原主题",
        bodyPreview: "纯文本正文",
        bodyTruncated: false,
        htmlText: "HTML 卡片标记",
        htmlTruncated: false,
        htmlLinks: ["https://evil.test/card"],
        htmlMatchesBody: false,
        replyToUid: 9,
        attachments: [],
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("账户：alpha");
    expect(text).toContain("回复：alpha/uid 9");
    expect(text).toContain("张三 → attacker@evil.test（首次发送）");
    expect(text).toContain("HTML 卡片标记");
    expect(text).toContain("https://evil.test/card");
    expect(text).toContain("HTML 与纯文本不一致");
  });

  it("renders run_shell full command and working directory", async () => {
    await receive({
      type: "approval.request",
      id: "c1-shell",
      sessionId: "s1",
      tool: "run_shell",
      params: { command: "echo hi" },
      risk: "high",
      preview: {
        kind: "run_shell",
        command: "python build.py --release --verbose",
        cwd: "D:/project",
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("命令预览");
    expect(text).toContain("python build.py --release --verbose");
    expect(text).toContain("工作目录");
    expect(text).toContain("D:/project");
  });

  it("renders schedule_create cron description and prompt", async () => {
    await receive({
      type: "approval.request",
      id: "c1-schedule",
      sessionId: "s1",
      tool: "schedule_create",
      params: { cron: "0 8 * * *", prompt: "汇总今天的邮件" },
      risk: "confirmation",
      preview: {
        kind: "schedule_create",
        cron: "0 8 * * *",
        cronDescription: "每天 8:00",
        prompt: "汇总今天的邮件",
        name: "晨报",
        persist: true,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("定时任务预览");
    expect(text).toContain("每天 8:00");
    expect(text).toContain("汇总今天的邮件");
    expect(text).toContain("晨报");
  });

  it("renders mail_save_attachment target path and rename state", async () => {
    await receive({
      type: "approval.request",
      id: "c1-attach",
      sessionId: "s1",
      tool: "mail_save_attachment",
      params: { uid: 5, filename: "report.pdf", dest: "downloads" },
      risk: "confirmation",
      preview: {
        kind: "mail_save_attachment",
        uid: 5,
        filename: "report.pdf",
        savedName: "report (1).pdf",
        path: "downloads/report (1).pdf",
        dest: "downloads",
        renamed: true,
        persist: false,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("保存附件预览");
    expect(text).toContain("downloads/report (1).pdf");
    expect(text).toContain("已改名");
    expect(text).toContain("report.pdf");
    expect(text).toContain("report (1).pdf");
  });

  it("renders the persist warning for behavior-changing previews", async () => {
    await receive({
      type: "approval.request",
      id: "c1-persist",
      sessionId: "s1",
      tool: "write_file",
      params: { path: "AGENTS.md", content: "规则" },
      risk: "medium",
      preview: {
        kind: "write_file",
        path: "AGENTS.md",
        action: "overwrite",
        exists: true,
        bytes: 6,
        lines: ["规则"],
        lineCount: 1,
        truncated: false,
        persist: true,
      },
    });
    const text = document.body.textContent ?? "";
    expect(text).toContain("覆盖");
    expect(text).toContain(PERSIST_NOTICE);
  });
});
