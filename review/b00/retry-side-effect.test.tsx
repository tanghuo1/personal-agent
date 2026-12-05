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

function serverEvent(seq: number, name: string, data: Record<string, unknown> = {}) {
  return {
    type: "event",
    seq,
    turnId: "turn-1",
    sessionId: "s1",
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
            : { sessions: [{ id: "s1", title: "Session" }] },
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
    await act(async () => root.unmount());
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

  it("re-sends the last user prompt after a turn whose tool call already succeeded", async () => {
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

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toMatchObject({
      type: "prompt",
      sessionId: "s1",
      text: PROMPT,
      mode: "normal",
    });
    // This is the side effect: the daemon receives the whole prompt again and
    // run_agent will re-run the model/tool loop, even though the tool already
    // succeeded in turn-1.
  });

  it("SECURE EXPECTATION (red): retry must not replay an already-successful tool turn", async () => {
    await flushBackend();
    await runSuccessfulToolTurn();
    await receive({ type: "error", message: "stream closed after the tool ran" });
    await settle();

    await clickRetry();

    const prompts = socket.frames().filter((f) => f.type === "prompt");
    expect(
      prompts,
      "retryLastTurn blindly resends the last user prompt (App.tsx:484-500). " +
        "The successful tool call above stays recorded, so retrying replays a " +
        "turn whose side effects already ran once. A safe retry must resume " +
        "from the failed step / reuse the successful tool result instead of " +
        "re-prompting the model with the original prompt.",
    ).toHaveLength(0);
  });
});
