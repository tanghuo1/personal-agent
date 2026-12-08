// 真实 App 组件的审批卡：apply_patch 必须渲染规范化 preview，而非只展示原始参数。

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

let container: HTMLDivElement;
let root: Root;
let socket: FakeWebSocket;

beforeEach(async () => {
  FakeWebSocket.instances = [];
  window.__PA_CONNECTION__ = { port: 4321, token: "test-token" };
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => ({
      ok: true,
      status: 200,
      json: async () =>
        String(url).includes("/api/models")
          ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
          : { sessions: [{ id: "s1", title: "Session" }] },
    })),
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
