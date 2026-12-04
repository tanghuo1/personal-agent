import { act, useEffect } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useWsClient, type WsClient } from "./ws";
import type { Action } from "./state";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/** 只记录被构造次数与地址；不开真实连接。 */
class FakeWebSocket {
  static readonly OPEN = 1;
  static readonly CONNECTING = 0;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.CONNECTING;
  sent: string[] = [];
  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.readyState = 3;
  }
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

const renderClient = async (dispatch: (a: Action) => void) => {
  let current: WsClient | null = null;
  function Harness() {
    const client = useWsClient(dispatch, () => null, () => undefined);
    useEffect(() => {
      current = client;
    });
    return null;
  }
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<Harness />);
  });
  return () => current;
};

beforeEach(() => {
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  delete window.__PA_CONNECTION__;
  delete window.__PA_ALLOW_STORAGE__;
  delete window.personalAgent;
  vi.unstubAllEnvs();
  vi.stubEnv("VITE_WS_URL", "");
  vi.stubEnv("VITE_PA_TOKEN", "");
  vi.stubEnv("DEV", false);
});

afterEach(async () => {
  if (root) {
    await act(async () => root!.unmount());
    root = null;
  }
  container?.remove();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("useWsClient without connection info", () => {
  it("reports unconfigured and never opens or retries a socket", async () => {
    vi.useFakeTimers();
    const dispatch = vi.fn();
    const getClient = await renderClient(dispatch);

    expect(dispatch).toHaveBeenCalledWith({
      type: "conn",
      state: "unconfigured",
      detail: "未配置连接",
    });
    expect(getClient()?.conn.configured).toBe(false);
    expect(getClient()?.ready).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);

    await act(async () => {
      vi.advanceTimersByTime(120_000);
    });

    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(dispatch.mock.calls.filter(([action]) => action.type === "conn")).toHaveLength(1);
  });

  it("guards HTTP helpers instead of fetching with an empty origin", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const getClient = await renderClient(vi.fn());

    const models = await getClient()!.fetchModels();
    const sessions = await getClient()!.reloadSessions();

    expect(models).toEqual({ models: [], error: "未配置连接" });
    expect(sessions.sessions).toEqual([]);
    expect(sessions.error).toBe("未配置连接");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("useWsClient with shell injection", () => {
  it("connects to the injected port", async () => {
    window.__PA_CONNECTION__ = { port: 4321, token: "inj-token" };
    const dispatch = vi.fn();
    await renderClient(dispatch);

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(FakeWebSocket.instances[0].url).toBe("ws://127.0.0.1:4321/ws");
    expect(dispatch).toHaveBeenCalledWith({
      type: "conn",
      state: "connecting",
      detail: "ws://127.0.0.1:4321/ws",
    });
  });
});