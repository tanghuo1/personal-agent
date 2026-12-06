import { beforeEach, describe, expect, it, vi } from "vitest";
import { APPROVAL_UI_DECISIONS, makeApprovalRespond, resolveConnection } from "./protocol";

const STORED = JSON.stringify({ wsUrl: "ws://127.0.0.1:9999/ws", token: "stored-token" });

/** 测试环境（Node 26 + jsdom）没有可用的 localStorage，装一个内存实现。 */
const memoryStorage = () => {
  const store = new Map<string, string>();
  const storage: Storage = {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key) => store.get(key) ?? null,
    key: (index) => [...store.keys()][index] ?? null,
    removeItem: (key) => {
      store.delete(key);
    },
    setItem: (key, value) => {
      store.set(key, value);
    },
  };
  Object.defineProperty(window, "localStorage", { configurable: true, value: storage });
  return storage;
};

beforeEach(() => {
  memoryStorage();
  delete window.__PA_CONNECTION__;
  delete window.__PA_ALLOW_STORAGE__;
  delete window.personalAgent;
  vi.unstubAllEnvs();
  // 默认无 env 注入，避免开发默认值干扰回退链。
  vi.stubEnv("VITE_WS_URL", "");
  vi.stubEnv("VITE_PA_TOKEN", "");
});

describe("resolveConnection", () => {
  it("prefers the shell injection over everything else", () => {
    window.__PA_CONNECTION__ = { port: 4123, token: "shell-token" };
    window.localStorage.setItem("pa_conn", STORED);

    const conn = resolveConnection();

    expect(conn).toEqual({
      wsUrl: "ws://127.0.0.1:4123/ws",
      token: "shell-token",
      source: "shell",
      configured: true,
    });
  });

  it("falls back to the Electron preload bridge", () => {
    window.personalAgent = {
      getConnection: () => ({ port: 5555, token: "preload-token" }),
    };

    const conn = resolveConnection();

    expect(conn.source).toBe("preload");
    expect(conn.wsUrl).toBe("ws://127.0.0.1:5555/ws");
    expect(conn.token).toBe("preload-token");
    expect(conn.configured).toBe(true);
  });

  it("uses localStorage in development", () => {
    vi.stubEnv("DEV", true);
    window.localStorage.setItem("pa_conn", STORED);

    const conn = resolveConnection();

    expect(conn).toEqual({
      wsUrl: "ws://127.0.0.1:9999/ws",
      token: "stored-token",
      source: "storage",
      configured: true,
    });
  });

  it("never reads localStorage in a production build", () => {
    vi.stubEnv("DEV", false);
    window.localStorage.setItem("pa_conn", STORED);

    const conn = resolveConnection();

    expect(conn.source).toBe("unconfigured");
    expect(conn.configured).toBe(false);
    expect(conn.wsUrl).toBe("");
    expect(conn.token).toBe("");
  });

  it("allows an explicit dev escape hatch for localStorage", () => {
    vi.stubEnv("DEV", false);
    window.__PA_ALLOW_STORAGE__ = true;
    window.localStorage.setItem("pa_conn", STORED);

    const conn = resolveConnection();

    expect(conn.source).toBe("storage");
    expect(conn.configured).toBe(true);
    expect(conn.token).toBe("stored-token");
  });

  it("reports unconfigured instead of guessing a default port", () => {
    vi.stubEnv("DEV", false);

    const conn = resolveConnection();

    expect(conn.source).toBe("unconfigured");
    expect(conn.configured).toBe(false);
    expect(conn.wsUrl).toBe("");
    expect(conn.token).toBe("");
  });
});

describe("approval UI decisions", () => {
  it("offers only one-shot allow and deny, never allow_always", () => {
    expect(APPROVAL_UI_DECISIONS).toEqual(["allow_once", "deny"]);
    expect(APPROVAL_UI_DECISIONS).not.toContain("allow_always");
  });

  it("still serializes allow_always for wire compatibility", () => {
    expect(makeApprovalRespond("a1", "allow_always")).toEqual({
      type: "approval.respond",
      id: "a1",
      decision: "allow_always",
    });
  });
});
