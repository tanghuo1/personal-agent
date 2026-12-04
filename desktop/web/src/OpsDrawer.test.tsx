import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";

// React 18 的 act 需要该开关，否则测试环境会打印“未包裹 act”的警告。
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
  const mock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
    handler(String(input), init),
  );
  vi.stubGlobal("fetch", mock);
  return mock;
}

let root: Root | null = null;
let scope: HTMLDivElement | null = null;

function renderDrawer(context?: ContextSnapshot) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(<OpsDrawer conn={conn} onClose={() => {}} context={context} />);
  });
  scope = container;
  return container;
}

/** 冲掉 fetch 的微任务与随后的 setState。 */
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

function clickButton(label: string) {
  const button = Array.from(scope!.querySelectorAll<HTMLButtonElement>("button")).find(
    (b) => b.textContent?.trim() === label,
  );
  expect(button).toBeTruthy();
  act(() => button!.click());
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  act(() => {
    setValue!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("ops drawer", () => {
  it("renders mapped tasks from the initial fetch", async () => {
    stubFetch(() =>
      json({
        active: 1,
        tasks: [
          {
            id: "t1",
            command: "npm run build",
            status: "running",
            durationS: 3.5,
            exitCode: null,
            error: "",
            output: "building...",
          },
          {
            id: "t2",
            command: "pytest",
            status: "error",
            durationS: 24,
            exitCode: 1,
            error: "退出码 1",
            output: "1 failed",
          },
        ],
      }),
    );

    renderDrawer();
    await flush();

    expect(scope!.textContent).toContain("npm run build");
    expect(scope!.textContent).toContain("运行中");
    expect(scope!.textContent).toContain("失败");
    expect(scope!.textContent).toContain("exit 1");
    expect(scope!.textContent).toContain("退出码 1");
  });

  it("polls tasks every 2 seconds while the tasks tab is open", async () => {
    vi.useFakeTimers();
    const mock = stubFetch(() => json({ tasks: [], active: 0 }));

    renderDrawer();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mock).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(mock).toHaveBeenCalledTimes(2);
  });

  it("refreshes MCP status through POST /api/mcp/reload", async () => {
    const offline = {
      enabled: true,
      servers: [
        { name: "github", status: "offline", error: "连接超时", tools: [], prompts: [], promptCount: 0 },
      ],
      toolCount: 0,
      promptCount: 0,
      errors: ["github: 连接超时"],
    };
    const online = {
      enabled: true,
      servers: [
        {
          name: "github",
          status: "online",
          error: "",
          tools: ["create_issue"],
          prompts: ["review_pr"],
          promptCount: 1,
        },
      ],
      toolCount: 1,
      promptCount: 1,
      errors: [],
    };
    const mock = stubFetch((url) => {
      if (url.endsWith("/api/mcp/reload")) return json(online);
      if (url.endsWith("/api/mcp")) return json(offline);
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("MCP");
    await flush();

    expect(scope!.textContent).toContain("github");
    expect(scope!.textContent).toContain("离线");
    expect(scope!.textContent).toContain("连接超时");

    clickButton("重新加载");
    await flush();

    expect(scope!.textContent).toContain("在线");
    expect(scope!.textContent).toContain("create_issue");
    const reloadCall = mock.mock.calls.find(([url]) => String(url).endsWith("/api/mcp/reload"));
    expect(reloadCall?.[1]).toMatchObject({ method: "POST" });
  });

  it("shows a non-blocking error when the log file is missing", async () => {
    const mock = stubFetch((url) => {
      if (url.includes("/api/logs")) return json({ error: "not_found" }, 404);
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("日志");
    await flush();

    expect(scope!.querySelector(".ops-error")?.textContent).toContain("日志文件不存在");

    // 切到 shell 日志仍走同一错误路径，面板保持可用（非阻塞）。
    const select = scope!.querySelector<HTMLSelectElement>(".ops-toolbar select");
    expect(select).toBeTruthy();
    const setValue = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
    act(() => {
      setValue!.call(select, "shell");
      select!.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();

    const logCalls = mock.mock.calls.filter(([url]) => String(url).includes("/api/logs"));
    expect(String(logCalls[logCalls.length - 1]?.[0])).toContain("name=shell");
    expect(scope!.querySelector(".ops-error")?.textContent).toContain("日志文件不存在");
  });
});

describe("ops drawer context tab", () => {
  it("renders estimated categories without inventing a free window", async () => {
    stubFetch(() => json({ tasks: [], active: 0 }));
    renderDrawer({
      estimated: true,
      totalEstimated: 120,
      contextWindow: null,
      categories: { system: 80, messages: 30, tools: 10, skills: 0, free: null },
      messageCount: 3,
      toolCount: 14,
    });
    await flush();
    clickTab("上下文");
    expect(scope!.textContent).toContain("估算总量 120 tokens");
    expect(scope!.textContent).toContain("system prompt");
    expect(scope!.textContent).toContain("80 tokens");
    expect(scope!.textContent).toContain("空闲窗口");
    expect(scope!.textContent).toContain("未知");
    expect(scope!.textContent).toContain("非精确 tokenizer");
  });
});

describe("ops drawer tools tab", () => {
  it("renders tools, skills, prompts, warnings and read-only project rules", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/tools")) {
        return json({
          tools: [
            { name: "bash", description: "运行 shell 命令", parameters: { type: "object" } },
          ],
          skills: [{ name: "lead", description: "调度多个线程", source: "builtin" }],
          prompts: [{ name: "review_pr", description: "审查 PR", source: "user" }],
          warnings: ["skills 目录缺失"],
        });
      }
      if (url.endsWith("/api/project-rules")) {
        return json({
          files: [{ name: "AGENTS.md", path: "AGENTS.md", content: "先读文档再改代码" }],
          warnings: ["规则缓存过期"],
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("工具");
    await flush();

    const text = scope!.textContent ?? "";
    expect(text).toContain("bash");
    expect(text).toContain("运行 shell 命令");
    expect(text).toContain("lead");
    expect(text).toContain("调度多个线程");
    expect(text).toContain("来源：builtin");
    expect(text).toContain("review_pr");
    expect(text).toContain("审查 PR");
    expect(text).toContain("skills 目录缺失");
    expect(text).toContain("AGENTS.md");
    expect(text).toContain("先读文档再改代码");
    expect(text).toContain("规则缓存过期");

    const rules = scope!.querySelector<HTMLDetailsElement>("details.ops-rules");
    expect(rules).toBeTruthy();
    expect(rules!.open).toBe(false);
  });

  it("filters the combined tool list by query", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/tools")) {
        return json({
          tools: [{ name: "bash", description: "运行 shell 命令" }],
          skills: [{ name: "lead", description: "调度多个线程", source: "builtin" }],
          prompts: [],
          warnings: [],
        });
      }
      if (url.endsWith("/api/project-rules")) return json({ files: [], warnings: [] });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("工具");
    await flush();

    const input = scope!.querySelector<HTMLInputElement>(".ops-search");
    expect(input).toBeTruthy();
    setInputValue(input!, "lead");
    await flush();

    expect(scope!.textContent).toContain("lead");
    expect(scope!.textContent).not.toContain("bash");
    expect(scope!.textContent).toContain("0 个工具 · 1 个 skill · 0 个 prompt");

    setInputValue(input!, "不存在的条目");
    await flush();
    expect(scope!.textContent).toContain("没有匹配的工具、skills 或 prompts。");
  });

  it("shows tools and rules errors without blocking the memory tab", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/tools")) return json({ error: "boom" }, 500);
      if (url.endsWith("/api/project-rules")) return json({ error: "boom" }, 500);
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [{ id: "f1", text: "仍然可用", created_at: "2026-12-01T08:00:00Z" }],
          preferences: {},
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("工具");
    await flush();

    const errors = Array.from(scope!.querySelectorAll(".ops-error"))
      .map((node) => node.textContent ?? "")
      .join(" | ");
    expect(errors).toContain("工具清单获取失败（HTTP 500）");
    expect(errors).toContain("项目规则获取失败（HTTP 500）");

    clickTab("记忆");
    await flush();
    expect(scope!.textContent).toContain("仍然可用");
  });
});

describe("ops drawer memory tab", () => {
  it("renders facts and preferences read-only", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [{ id: "f1", text: "喜欢乌龙茶", created_at: "2026-12-01T08:00:00Z" }],
          preferences: {
            name: "小肥",
            persona: "助手",
            reply_length: "简短",
            structure: "列表",
            tone: "温和",
            extra: "先给结论",
          },
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    const text = scope!.textContent ?? "";
    expect(text).toContain("记忆事实");
    expect(text).toContain("f1");
    expect(text).toContain("喜欢乌龙茶");
    expect(text).toContain("2026-12-01T08:00:00Z");
    expect(text).toContain("偏好");
    expect(text).toContain("小肥");
    expect(text).toContain("助手");
    expect(text).toContain("回复长度");
    expect(text).toContain("简短");
    expect(text).toContain("列表");
    expect(text).toContain("温和");
    expect(text).toContain("先给结论");
    expect(scope!.querySelector("table.memory-prefs")).toBeTruthy();
  });

  it("shows an empty state when no memory is stored", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/memory")) return json({ facts: [], preferences: {} });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(scope!.textContent).toContain("暂无记忆数据。");
  });

  it("shows a non-blocking error and keeps other tabs usable", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/memory")) return json({ error: "boom" }, 500);
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(scope!.querySelector(".ops-error")?.textContent).toContain("记忆获取失败（HTTP 500）");

    clickTab("任务");
    await flush();
    expect(scope!.textContent).toContain("暂无后台任务。");
  });
});
