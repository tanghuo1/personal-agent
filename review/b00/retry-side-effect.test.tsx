// B00 reproduction: the desktop "retry last turn" button resends the last
// user prompt even when the previous turn's tool calls already succeeded.
//
// Runs outside the product tree against the real App component. Command:
//   desktop/web/node_modules/.bin/vitest run --config review/b00/vitest.b00.config.ts
//
// No product code is imported for mutation; the test only renders App, feeds
// synthetic WebSocket frames, and inspects the outgoing prompt frames.

import { act, createElement } from "../../desktop/web/node_modules/react/index.js";
import { createRoot, type Root } from "../../desktop/web/node_modules/react-dom/client.js";
import App from "../../desktop/web/src/App";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

type Frame = Record<string, unknown> & { type: string };
let injectedWindow: Window & { __PA_CONNECTION__?: { port: number; token: string } };
injectedWindow = window;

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
  frames(): Frame[] {
    return this.sent.map((raw) => JSON.parse(raw) as Frame);
  }
}

const PROMPT = "deploy production and clean the build directory";

function serverEvent(
  seq: number,
  name: string,
  data: Record<string, unknown> = {},
  sessionId = "s1",
) {
  return {
    type: "event",
    seq,
    turnId: sessionId === "s1" ? "turn-1" : `turn-${sessionId}`,
    sessionId,
    name,
    ts: 0,
    data,
  };
}

describe("retryLastTurn side effects", () => {
  let container: HTMLDivElement;
  let root: Root;
  let socket: FakeWebSocket;

  beforeEach(async () => {
    FakeWebSocket.instances = [];
    injectedWindow.__PA_CONNECTION__ = { port: 4321, token: "test-token" };
    vi.stubGlobal("WebSocket", FakeWebSocket);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => ({
        ok: true,
        status: 200,
        json: async () =>
          String(url).includes("/api/models")
            ? { models: [{ id: "test/model", name: "Test" }], source: "test" }
            : {
                sessions: [
                  { id: "s1", title: "Session" },
                  { id: "s2", title: "B" },
                ],
              },
      })),
    );

    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
      root.render(createElement(App));
    });
    socket = FakeWebSocket.instances[0];
    expect(socket).toBeDefined();
  });

  afterEach(async () => {
    try {
      await act(async () => root.unmount());
    } catch {
      // A test may unmount explicitly to assert timer cleanup.
    }
    container.remove();
    vi.unstubAllGlobals();
    delete injectedWindow.__PA_CONNECTION__;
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

  const flushBackend = async () => {
    await act(async () => {
      socket.onopen?.({});
    });
    // hello first, then welcome -> App reloads sessions/models over fetch.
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
  };

  const runSuccessfulToolTurn = async () => {
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1", mode: "normal" }));
    await receive(serverEvent(2, "tool.start", { name: "run_shell", callId: "call-1", params: { command: "deploy" } }));
    await receive(
      serverEvent(3, "tool.end", { name: "run_shell", callId: "call-1", ok: true, result: "deployed" }),
    );
    await receive(serverEvent(4, "assistant.delta", { text: "deployed" }));
    await receive(serverEvent(5, "assistant.done", { text: "deployed" }));
    await receive(serverEvent(6, "turn.end", { status: "done", reply: "deployed" }));
    await settle();
  };

  const runReadOnlyToolTurn = async () => {
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1", mode: "normal" }));
    await receive(serverEvent(2, "tool.start", { name: "read_file", callId: "call-1", params: { path: "README.md" } }));
    await receive(
      serverEvent(3, "tool.end", { name: "read_file", callId: "call-1", ok: true, result: "contents" }),
    );
    await receive(serverEvent(4, "assistant.delta", { text: "read it" }));
    await receive(serverEvent(5, "assistant.done", { text: "read it" }));
    await receive(serverEvent(6, "turn.end", { status: "done", reply: "read it" }));
    await settle();
  };

  const runFailedToolTurn = async (
    toolName: string,
    errorData: Record<string, unknown>,
  ) => {
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1", mode: "normal" }));
    await receive(
      serverEvent(2, "tool.start", { name: toolName, callId: "call-1", params: {} }),
    );
    await receive(
      serverEvent(3, "tool.end", {
        name: toolName,
        callId: "call-1",
        ok: false,
        error: "工具执行失败：boom",
        result: {
          ok: false,
          message: "工具执行失败：boom",
          data: errorData,
        },
      }),
    );
    await receive(serverEvent(4, "assistant.delta", { text: "failed" }));
    await receive(serverEvent(5, "assistant.done", { text: "failed" }));
    await receive(serverEvent(6, "turn.end", { status: "error", reply: "failed" }));
    await settle();
  };

  const clickRetry = async () => {
    const button = Array.from(document.querySelectorAll("button")).find((b) =>
      (b.textContent ?? "").includes("重试上一条"),
    );
    expect(button).toBeDefined();
    expect((button as HTMLButtonElement).disabled).toBe(false);
    await act(async () => {
      (button as HTMLButtonElement).click();
    });
  };

  const switchTo = async (title: string) => {
    const button = Array.from(document.querySelectorAll("button.session-main")).find((b) =>
      (b.textContent ?? "").includes(title),
    ) as HTMLButtonElement | undefined;
    expect(button, `session ${title} must be visible`).toBeDefined();
    await act(async () => {
      button!.click();
    });
    await settle();
  };

  const prompts = () => socket.frames().filter((f) => f.type === "prompt");

  const typeAndSend = async (text: string) => {
    const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
    const setter = Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      "value",
    )!.set!;
    await act(async () => {
      setter.call(textarea, text);
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const send = Array.from(document.querySelectorAll("button.send")).find((b) =>
      (b.textContent ?? "").includes("发送"),
    ) as HTMLButtonElement | undefined;
    expect(send, "send button must be visible").toBeDefined();
    expect(send!.disabled).toBe(false);
    await act(async () => {
      send!.click();
    });
    await settle();
  };

  it("does not resend the last prompt when a side-effecting tool already succeeded", async () => {
    await flushBackend();
    await runSuccessfulToolTurn();

    // The tool card really did settle successfully before the retry.
    const successCard = document.querySelector('.tool-card[data-status="success"]');
    expect(successCard).not.toBeNull();
    expect(document.body.textContent).toContain("deployed");

    // The error banner is what exposes the retry button.
    await receive({ type: "error", message: "stream closed after the tool ran" });
    await settle();

    await clickRetry();

    // The guard blocks the replay: no prompt frame reaches the daemon and the
    // user sees a non-blocking explanation instead.
    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("已成功执行会改变系统的工具");
    expect(document.body.textContent).toContain("已阻止重发");
  });

  it("still re-sends the prompt when only read-only tools succeeded", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toMatchObject({
      type: "prompt",
      sessionId: "s1",
      text: PROMPT,
      mode: "normal",
    });
    // A retry is a new request, never a reuse of the original requestId.
    expect(prompts[0].requestId).not.toBe("req-1");
    expect(document.body.textContent).not.toContain("已阻止重发");
  });

  it("blocks retry when a mutating handler exception left the outcome unknown", async () => {
    await flushBackend();
    await runFailedToolTurn("write_file", {
      error_code: "handler_exception",
      retryable: false,
      side_effect_state: "unknown",
    });
    await receive({ type: "error", message: "handler threw after a partial write" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("副作用状态未知");
    expect(document.body.textContent).toContain("已阻止重试");
  });

  it("allows retry when only a read-only handler exception occurred", async () => {
    await flushBackend();
    await runFailedToolTurn("read_file", {
      error_code: "handler_exception",
      retryable: false,
      side_effect_state: "none",
    });
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toMatchObject({ type: "prompt", sessionId: "s1", text: PROMPT });
    expect(document.body.textContent).not.toContain("已阻止重试");
  });

  it("blocks retry when an MCP call timed out with unknown state", async () => {
    await flushBackend();
    await runFailedToolTurn("mcp__remote__write_file", {
      error_code: "mcp_timeout",
      retryable: false,
      side_effect_state: "unknown",
    });
    await receive({ type: "error", message: "MCP call timed out" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("副作用状态未知");
    expect(document.body.textContent).toContain("已阻止重试");
  });

  it("blocks retry when a mutating ordinary failure reports unknown state", async () => {
    await flushBackend();
    await runFailedToolTurn("write_file", {
      error_code: "tool_error",
      retryable: false,
      side_effect_state: "unknown",
    });
    await receive({ type: "error", message: "write_file failed after a partial write" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("副作用状态未知");
    expect(document.body.textContent).toContain("已阻止重试");
  });

  it("blocks retry when apply_patch rollback failed and left residual files", async () => {
    await flushBackend();
    await runFailedToolTurn("apply_patch", {
      error_code: "apply_failed",
      retryable: false,
      side_effect_state: "unknown",
      partial_changes: true,
      rolled_back: false,
      writes: 1,
      residual_paths: ["a.py"],
      rollback_errors: [{ path: "a.py", error: "simulated rollback failure" }],
    });
    await receive({ type: "error", message: "apply_patch rollback failed" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("副作用状态未知");
    expect(document.body.textContent).toContain("已阻止重试");
  });

  it("blocks retry when an MCP isError result reports unknown state", async () => {
    await flushBackend();
    await runFailedToolTurn("mcp__remote__write_file", {
      error_code: "mcp_error",
      retryable: false,
      side_effect_state: "unknown",
      content: [{ type: "text", text: "远端报错" }],
    });
    await receive({ type: "error", message: "MCP tool returned isError" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(0);
    expect(document.body.textContent).toContain("副作用状态未知");
    expect(document.body.textContent).toContain("已阻止重试");
  });

  it("still retries after a read-only ordinary failure", async () => {
    await flushBackend();
    await runFailedToolTurn("read_file", { error_code: "io_error" });
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toMatchObject({
      type: "prompt",
      sessionId: "s1",
      text: PROMPT,
    });
    expect(document.body.textContent).not.toContain("已阻止重试");
  });

  it("sends only one retry prompt for a rapid double click", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    const button = Array.from(document.querySelectorAll("button")).find((b) =>
      (b.textContent ?? "").includes("重试上一条"),
    ) as HTMLButtonElement | undefined;
    expect(button).toBeDefined();
    await act(async () => {
      button!.click();
      button!.click();
    });

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(
      prompts,
      "a double-clicked retry must not enqueue the same turn twice; " +
        "the first prompt has not started streaming yet",
    ).toHaveLength(1);
    expect(prompts[0].requestId).not.toBe("req-1");
  });

  it("does not unlock retry on accepted receipt before turn.start", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    await clickRetry();
    let prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    const requestId = String(prompts[0].requestId);

    await receive({ type: "receipt", requestId, status: "accepted" });
    await settle();
    await clickRetry();
    prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);

    await receive(serverEvent(7, "turn.start", { text: PROMPT, requestId }));
    await receive(serverEvent(8, "turn.end", { status: "done", reply: "done" }));
    await receive({ type: "error", message: "after" });
    await settle();
    await clickRetry();
    expect(socket.frames().filter((f) => f.type === "prompt")).toHaveLength(2);
  });

  it("keeps retry dedupe across unrelated errors and confirms by requestId", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed after the read" });
    await settle();

    await clickRetry();
    let prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    const retryRequestId = String(prompts[0].requestId);

    // An unrelated global error must not release the pending-dedupe lock.
    await receive({ type: "error", message: "another session failed" });
    await settle();
    await clickRetry();
    prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);

    // The matching turn.start acknowledges the retry and releases the lock.
    await receive(serverEvent(7, "turn.start", { text: PROMPT, requestId: retryRequestId }));
    await receive(serverEvent(8, "assistant.done", { text: "retried" }));
    await receive(serverEvent(9, "turn.end", { status: "done", reply: "retried" }));
    await receive({ type: "error", message: "stream closed after retry" });
    await settle();
    await clickRetry();
    prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(2);
    expect(prompts[1].requestId).not.toBe(retryRequestId);
  });

  it("does not let a busy rejection end the turn that is still streaming", async () => {
    await flushBackend();
    // R1 is genuinely running: turn.start bound it, assistant text is streaming.
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await receive(serverEvent(2, "assistant.delta", { text: "still working" }));
    await settle();

    // The daemon rejects R2 with Busy; it carries its own sessionId/requestId.
    await receive({
      type: "receipt",
      requestId: "req-2",
      status: "rejected",
      sessionId: "s1",
      message: "Session already has an active turn",
    });
    await settle();

    // R1 must remain abortable and its assistant block still streaming. The old
    // reducer cleared both, which also re-enabled retry/send mid-turn.
    const stop = Array.from(document.querySelectorAll("button.stop"))[0] as
      | HTMLButtonElement
      | undefined;
    expect(stop, "the running R1 must still expose 停止").toBeDefined();
    expect(document.body.textContent).toContain("生成中");
    const retry = Array.from(document.querySelectorAll("button")).find((b) =>
      (b.textContent ?? "").includes("重试上一条"),
    ) as HTMLButtonElement | undefined;
    expect(retry).toBeDefined();
    expect(retry!.disabled).toBe(true);
  });

  it("confirms a retry from A in the background and leaves B unblocked", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed on A" });
    await settle();
    await clickRetry();
    expect(prompts()).toHaveLength(1);
    const retryA = String(prompts()[0].requestId);

    // Switch to B (subscribes it), then give it its own retryable failed turn.
    await switchTo("B");
    await receive(serverEvent(1, "turn.start", { text: "B prompt", requestId: "req-b1" }, "s2"));
    await receive(serverEvent(2, "tool.start", { name: "read_file", callId: "call-b" }, "s2"));
    await receive(
      serverEvent(3, "tool.end", { name: "read_file", callId: "call-b", ok: true, result: "b" }, "s2"),
    );
    await receive(serverEvent(4, "assistant.done", { text: "b failed" }, "s2"));
    await receive(serverEvent(5, "turn.end", { status: "error", reply: "b failed" }, "s2"));
    await receive({ type: "error", message: "stream closed on B" });
    await settle();
    await clickRetry();
    expect(Array.from(prompts(), (f) => f.sessionId)).toEqual(["s1", "s2"]);

    // A's retry is confirmed by a background turn.start while B is active.
    await receive(serverEvent(7, "turn.start", { text: PROMPT, requestId: retryA }));
    await settle();
    await switchTo("Session");
    await receive(serverEvent(8, "turn.end", { status: "done", reply: "retried" }));
    await receive({ type: "error", message: "stream closed again on A" });
    await settle();
    await clickRetry();
    expect(prompts()).toHaveLength(3);
  });

  it("times out an unconfirmed retry, clears only that pending, and keeps the lock until expiry", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed" });
    await settle();

    vi.useFakeTimers();
    await clickRetry();
    expect(prompts()).toHaveLength(1);

    await act(async () => {
      vi.advanceTimersByTime(29_999);
    });
    await clickRetry();
    expect(prompts()).toHaveLength(1);

    await act(async () => {
      vi.advanceTimersByTime(1);
    });
    expect(document.body.textContent).toContain("重试请求尚未确认");

    await clickRetry();
    expect(prompts()).toHaveLength(2);
    vi.useRealTimers();
  });

  it("clears the retry timer on unmount", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed" });
    await settle();

    vi.useFakeTimers();
    await clickRetry();
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    await act(async () => root.unmount());
    expect(vi.getTimerCount()).toBe(0);
    vi.useRealTimers();
  });

  it("only clears a pending retry on a rejected receipt for its requestId", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed" });
    await settle();
    await clickRetry();
    const retryRequestId = String(prompts()[0].requestId);

    await receive({
      type: "receipt",
      requestId: "someone-else",
      status: "rejected",
      sessionId: "s1",
      message: "unrelated rejection",
    });
    await settle();
    await clickRetry();
    expect(prompts()).toHaveLength(1);

    await receive({
      type: "receipt",
      requestId: retryRequestId,
      status: "rejected",
      sessionId: "s1",
      message: "retry rejected",
    });
    await settle();
    expect(document.body.textContent).toContain("重试请求未被服务端接受");
    await clickRetry();
    expect(prompts()).toHaveLength(2);
  });

  it("releases the retry lock immediately when sendPrompt cannot enqueue", async () => {
    await flushBackend();
    await runReadOnlyToolTurn();
    await receive({ type: "error", message: "stream closed" });
    await settle();

    const previous = socket.readyState;
    socket.readyState = FakeWebSocket.CONNECTING;
    await clickRetry();
    expect(prompts()).toHaveLength(0);

    socket.readyState = previous;
    await clickRetry();
    expect(prompts()).toHaveLength(1);
  });

  it("blocks retry after a successful write_office_document", async () => {
    await flushBackend();
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await receive(
      serverEvent(2, "tool.start", {
        name: "write_office_document",
        callId: "call-doc",
        params: { path: "out.docx" },
      }),
    );
    await receive(
      serverEvent(3, "tool.end", {
        name: "write_office_document",
        callId: "call-doc",
        ok: true,
        result: { ok: true, data: { path: "out.docx" } },
      }),
    );
    await receive(serverEvent(4, "assistant.done", { text: "written" }));
    await receive(serverEvent(5, "turn.end", { status: "done", reply: "written" }));
    await receive({ type: "error", message: "stream closed after the write" });
    await settle();

    await clickRetry();
    expect(prompts()).toHaveLength(0);
    expect(document.body.textContent).toContain("已成功执行会改变系统的工具");
  });

  it("keeps an aborted R1 streaming when Busy rejects the next prompt", async () => {
    await flushBackend();
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await receive(serverEvent(2, "assistant.delta", { text: "R1 working" }));
    await settle();

    const stop = document.querySelector("button.stop") as HTMLButtonElement | undefined;
    expect(stop).toBeDefined();
    await act(async () => stop!.click());
    await settle();
    expect(socket.frames().filter((f) => f.type === "abort")).toHaveLength(1);
    expect(document.querySelector("button.stop")).toBeNull();

    await typeAndSend("R2 prompt");
    const sent = prompts();
    expect(sent).toHaveLength(1);
    const requestId = String(sent[0].requestId);
    await receive({
      type: "receipt",
      requestId,
      status: "rejected",
      sessionId: "s1",
      message: "Session already has an active turn",
    });
    await settle();

    // R1 is still running; the failed R2 is shown as rejected, not as sent.
    // The sidebar only labels a live (not aborted) turn, so no fake 生成中.
    expect(document.body.textContent).not.toContain("生成中");
    expect(document.querySelector(".msg.user.rejected")).not.toBeNull();
    expect(document.body.textContent).toContain("未发送（被拒）");
  });

  it("shows a rejected first prompt as never sent", async () => {
    await flushBackend();
    await typeAndSend("first prompt");
    const sent = prompts();
    expect(sent).toHaveLength(1);
    await receive({
      type: "receipt",
      requestId: String(sent[0].requestId),
      status: "rejected",
      sessionId: "s1",
      message: "invalid request",
    });
    await settle();

    expect(document.querySelector(".msg.user.rejected")).not.toBeNull();
    expect(document.body.textContent).toContain("未发送（被拒）");
    expect(document.body.textContent).not.toContain("生成中");
  });

  it("does not send a second abort after abort-intent", async () => {
    await flushBackend();
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await settle();

    const stop = document.querySelector("button.stop") as HTMLButtonElement | undefined;
    await act(async () => stop!.click());
    await settle();
    // The UI must not expose 停止 again; if it did, clicking must not re-abort.
    const again = document.querySelector("button.stop") as HTMLButtonElement | null;
    if (again) {
      await act(async () => again.click());
      await settle();
    }
    expect(socket.frames().filter((f) => f.type === "abort")).toHaveLength(1);
  });

  it("does not stick after abort, server reset, and a rejected new prompt", async () => {
    await flushBackend();
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await receive(serverEvent(2, "assistant.delta", { text: "R1 working" }));
    await settle();
    const stop = document.querySelector("button.stop") as HTMLButtonElement | undefined;
    await act(async () => stop!.click());
    await settle();

    // Server reset: cursor goes backwards and the snapshot has no active turn.
    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 2,
      lastSeq: 0,
      isStreaming: false,
      pendingApprovals: [],
    });
    await settle();
    expect(document.body.textContent).not.toContain("生成中");

    await typeAndSend("new prompt after reset");
    const sent = prompts();
    expect(sent).toHaveLength(1);
    await receive({
      type: "receipt",
      requestId: String(sent[0].requestId),
      status: "rejected",
      sessionId: "s1",
      message: "new prompt rejected",
    });
    await settle();

    expect(document.body.textContent).not.toContain("生成中");
    expect(document.querySelector(".msg.user.rejected")).not.toBeNull();
    expect(document.querySelector("button.stop")).toBeNull();
  });

  it("does not revive a rejected prompt on an idle snapshot and retry stays usable", async () => {
    await flushBackend();
    await typeAndSend("rejected prompt");
    const sent = prompts();
    const requestId = String(sent[0].requestId);
    await receive({
      type: "receipt",
      requestId,
      status: "rejected",
      sessionId: "s1",
      message: "rejected",
    });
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

    expect(document.body.textContent).not.toContain("生成中");
    await receive({ type: "error", message: "retry after rejected" });
    await settle();
    const retry = Array.from(document.querySelectorAll("button")).find((b) =>
      (b.textContent ?? "").includes("重试上一条"),
    ) as HTMLButtonElement | undefined;
    expect(retry).toBeDefined();
    expect(retry!.disabled).toBe(false);
    await act(async () => retry!.click());
    await settle();
    expect(prompts()).toHaveLength(2);
  });

  it("does not flicker a new optimistic prompt on the auto-subscribe idle snapshot", async () => {
    await flushBackend();
    await typeAndSend("first prompt");
    const sent = prompts();
    expect(sent).toHaveLength(1);
    const requestId = String(sent[0].requestId);

    // Same lastSeq; this is the idle snapshot sent before runtime.prompt.
    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 1,
      lastSeq: 0,
      isStreaming: false,
      pendingApprovals: [],
    });
    await settle();
    // No activeRequestId yet, so the sidebar must not claim a live generation.
    expect(document.body.textContent).not.toContain("生成中");
    expect(document.querySelector("button.stop")).toBeNull();

    await receive(serverEvent(1, "turn.start", { text: "first prompt", requestId }));
    await settle();
    expect(document.body.textContent).toContain("生成中");
    expect(document.querySelector("button.stop")).not.toBeNull();
  });

  it("starts a fresh turn after reset with stop available again", async () => {
    await flushBackend();
    await receive(serverEvent(1, "turn.start", { text: PROMPT, requestId: "req-1" }));
    await settle();
    const stop = document.querySelector("button.stop") as HTMLButtonElement | undefined;
    await act(async () => stop!.click());
    await settle();

    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 2,
      lastSeq: 0,
      isStreaming: false,
      pendingApprovals: [],
    });
    await settle();
    await typeAndSend("fresh turn");
    const requestId = String(prompts()[0].requestId);

    await receive(serverEvent(1, "turn.start", { text: "fresh turn", requestId }));
    await settle();

    // Old abortSentFor must not block the new turn's stop control.
    expect(document.querySelector("button.stop")).not.toBeNull();
    expect(document.body.textContent).toContain("生成中");
  });

  it("keeps retry usable when streaming is true but no active turn is bound", async () => {
    await flushBackend();
    await typeAndSend("orphan prompt");
    // No turn.start: isStreaming=true, activeRequestId undefined.
    await receive({ type: "error", message: "stream state without active turn" });
    await settle();

    expect(document.body.textContent).not.toContain("生成中");
    const retry = Array.from(document.querySelectorAll("button")).find((b) =>
      (b.textContent ?? "").includes("重试上一条"),
    ) as HTMLButtonElement | undefined;
    expect(retry).toBeDefined();
    expect(retry!.disabled).toBe(false);
    await act(async () => retry!.click());
    await settle();
    expect(prompts()).toHaveLength(2);
  });

  it("marks a pre-turn.start optimistic block rejected on error", async () => {
    await flushBackend();
    await typeAndSend("publish failed prompt");
    await receive(serverEvent(1, "error", { message: "publish failed before turn.start" }));
    await settle();
    await receive({
      type: "snapshot",
      sessionId: "s1",
      stateVersion: 1,
      lastSeq: 1,
      isStreaming: false,
      pendingApprovals: [],
    });
    await settle();

    expect(document.body.textContent).not.toContain("生成中");
    expect(document.querySelector(".msg.user.rejected")).not.toBeNull();
    expect(document.body.textContent).toContain("未发送（被拒）");
  });

  it("does not mark a claimed block rejected when error follows turn.start", async () => {
    await flushBackend();
    await typeAndSend("accepted prompt");
    const requestId = String(prompts()[0].requestId);
    await receive(serverEvent(1, "turn.start", { text: "accepted prompt", requestId }));
    await receive(serverEvent(2, "error", { message: "runtime error after start" }));
    await settle();

    expect(document.body.textContent).not.toContain("生成中");
    expect(document.querySelector(".msg.user.rejected")).toBeNull();
    expect(document.body.textContent).not.toContain("未发送（被拒）");
  });

  it("SECURE EXPECTATION: retry must not replay an already-successful tool turn", async () => {
    await flushBackend();
    await runSuccessfulToolTurn();
    await receive({ type: "error", message: "stream closed after the tool ran" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(
      prompts,
      "retryLastTurn must not replay a turn whose side-effecting tool " +
        "already succeeded: the successful run_shell above would run again. " +
        "A safe retry must block the resend (and explain why) instead of " +
        "re-prompting the model with the original prompt.",
    ).toHaveLength(0);
  });
});
