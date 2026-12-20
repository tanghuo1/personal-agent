import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import OpsDrawer from "./OpsDrawer";
import { setRedactionSecrets } from "./markdown";
import type { ConnectionInfo } from "./protocol";
import type { ContextSnapshot } from "./state";

// React 18 的 act 需要该开关，否则测试环境会打印“未包裹 act”的警告。
declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
  // tsconfig 的 lib 停在 ES2021；测试运行时（Node 22+）已提供 Promise.withResolvers。
  interface PromiseConstructor {
    withResolvers<T>(): {
      promise: Promise<T>;
      resolve: (value: T) => void;
      reject: (reason?: unknown) => void;
    };
  }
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

function renderDrawer(context?: ContextSnapshot, sessionId?: string, reloadPage?: () => void) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(
      <OpsDrawer
        conn={conn}
        onClose={() => {}}
        context={context}
        sessionId={sessionId}
        reloadPage={reloadPage}
      />,
    );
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

function setSelectValue(select: HTMLSelectElement, value: string) {
  const setValue = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
  act(() => {
    setValue!.call(select, value);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

function findInput(label: string): HTMLInputElement {
  const input = scope!.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`);
  expect(input).toBeTruthy();
  return input!;
}

function findSelect(label: string): HTMLSelectElement {
  const select = scope!.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`);
  expect(select).toBeTruthy();
  return select!;
}

afterEach(() => {
  if (root) act(() => root!.unmount());
  scope?.remove();
  root = null;
  scope = null;
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setRedactionSecrets([]);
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

  it("fetches /api/runs alongside tasks and renders status, prompt and error", async () => {
    const mock = stubFetch((url) => {
      if (url.includes("/api/runs")) {
        return json({
          runs: [
            {
              id: "run-1",
              requestId: "req-1",
              sessionId: "s1",
              status: "paused_budget",
              prompt: "整理六个步骤",
              reply: "已达到单轮工具调用上限",
              error: "",
              startedAt: 10,
              finishedAt: 12,
              tools: [
                "read_file",
                "write_file",
                "run_shell",
                "crawl_url",
                "download_url",
                "web_search",
                "edit_file",
                "apply_patch",
              ],
              budget: { limit: 12, used: 12, exhausted: true },
            },
            {
              id: "run-2",
              requestId: "req-2",
              sessionId: "s1",
              status: "error",
              prompt: "失败的任务",
              reply: null,
              error: "模型请求失败",
              startedAt: 1,
              finishedAt: 2,
              tools: ["run_shell"],
              budget: { limit: 12, used: 1, exhausted: false },
            },
            {
              id: "run-3",
              requestId: "req-3",
              sessionId: "s1",
              status: "outcome_unknown",
              prompt: "守护进程中断的任务",
              reply: null,
              error: "daemon restarted before this turn finished",
              startedAt: 0.5,
              finishedAt: 0.7,
              fingerprintKnown: false,
              tools: [],
              budget: { limit: 12, used: 0, exhausted: false },
            },
          ],
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer(undefined, "s1");
    await flush();

    const text = scope!.textContent ?? "";
    expect(text).toContain("最近运行");
    expect(text).toContain("预算暂停");
    expect(text).toContain("预算耗尽");
    expect(text).toContain("整理六个步骤");
    expect(text).toContain("模型请求失败");
    expect(text).toContain("模型不可用");
    expect(text).toContain("结果未知");
    expect(text).toContain("中断");
    expect(text).toContain("守护进程中断的任务");
    expect(text).toContain("旧记录（无法核对请求内容）");
    expect(text).toContain("工具 12/12");
    expect(text).toContain("无工具");
    expect(text.match(/\d{2}:\d{2}:\d{2} · 2\.0s/)).toBeTruthy();

    const runItems = scope!.querySelectorAll("li.run-item");
    expect(runItems).toHaveLength(3);
    const outcomes = Array.from(
      scope!.querySelectorAll<HTMLElement>("span[data-outcome]"),
    ).map((node) => node.dataset.outcome);
    expect(outcomes).toEqual(["预算耗尽", "模型不可用", "中断"]);
    expect(scope!.querySelectorAll(".run-tool-pill")).toHaveLength(7);
    expect(text).toContain("read_file");
    expect(text).toContain("write_file");
    expect(text).toContain("run_shell");
    expect(text).toContain("web_search");
    expect(text).not.toContain("edit_file");
    expect(text).not.toContain("apply_patch");
    expect(text).toContain("+2");

    clickButton("+2");
    const expandedText = scope!.textContent ?? "";
    expect(expandedText).toContain("edit_file");
    expect(expandedText).toContain("apply_patch");
    expect(expandedText).toContain("收起");
    expect(scope!.querySelectorAll(".run-tool-pill")).toHaveLength(9);

    const urls = mock.mock.calls.map(([url]) => String(url));
    expect(urls.some((url) => url.endsWith("/api/tasks"))).toBe(true);
    expect(urls.some((url) => url.endsWith("/api/runs?sessionId=s1"))).toBe(true);
  });

  it("does not request runs without an active session", async () => {
    const mock = stubFetch(() => json({ tasks: [], active: 0 }));

    renderDrawer();
    await flush();

    const urls = mock.mock.calls.map(([url]) => String(url));
    expect(urls.some((url) => url.includes("/api/runs"))).toBe(false);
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

  it("lists configured MCP servers from mcp.json with transport and tools", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/mcp/servers")) {
        return json({
          servers: [
            { name: "fs", transport: "stdio", command: "npx", args: ["-y", "srv"], url: "" },
          ],
        });
      }
      if (url.endsWith("/api/mcp")) {
        return json({
          enabled: true,
          servers: [
            { name: "fs", status: "online", error: "", tools: ["read_file"], prompts: [], promptCount: 0 },
          ],
          toolCount: 1,
          promptCount: 0,
          errors: [],
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("MCP");
    await flush();

    const row = scope!.querySelector('[data-server="fs"]');
    expect(row).toBeTruthy();
    expect(row!.textContent).toContain("fs");
    expect(row!.textContent).toContain("stdio");
    expect(row!.textContent).toContain("工具 1");
  });

  it("submits a new stdio MCP server from the drawer form", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/mcp/servers") && init?.method === "POST") {
        return json(
          {
            server: { name: "fs", transport: "stdio", command: "npx", args: ["-y", "srv"], url: "" },
          },
          201,
        );
      }
      if (url.endsWith("/api/mcp/servers")) return json({ servers: [] });
      if (url.endsWith("/api/mcp")) {
        return json({ enabled: false, servers: [], toolCount: 0, promptCount: 0, errors: [] });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("MCP");
    await flush();

    setInputValue(findInput("MCP server 名称"), "fs");
    setInputValue(findInput("MCP 命令"), "npx");
    setInputValue(findInput("MCP 参数"), "-y srv");
    clickButton("添加");
    await flush();

    const post = mock.mock.calls.find(
      ([url, init]) =>
        String(url).endsWith("/api/mcp/servers") &&
        (init as RequestInit | undefined)?.method === "POST",
    );
    expect(post).toBeTruthy();
    expect(JSON.parse(String((post![1] as RequestInit).body))).toEqual({
      name: "fs",
      transport: "stdio",
      command: "npx",
      args: ["-y", "srv"],
    });
  });

  it("shows the backend error when adding an MCP server fails", async () => {
    stubFetch((url, init) => {
      if (url.endsWith("/api/mcp/servers") && init?.method === "POST") {
        return json({ error: "MCP server 名称已存在：fs" }, 400);
      }
      if (url.endsWith("/api/mcp/servers")) return json({ servers: [] });
      if (url.endsWith("/api/mcp")) {
        return json({ enabled: false, servers: [], toolCount: 0, promptCount: 0, errors: [] });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("MCP");
    await flush();

    setInputValue(findInput("MCP server 名称"), "fs");
    setInputValue(findInput("MCP 命令"), "npx");
    clickButton("添加");
    await flush();

    expect(scope!.textContent).toContain("名称已存在");
  });

  it("tests one MCP server and shows the returned tools", async () => {
    stubFetch((url) => {
      if (url.includes("/api/mcp/servers/fs/test")) {
        return json({
          name: "fs",
          transport: "stdio",
          status: "online",
          tools: ["echo"],
          toolCount: 1,
          error: "",
        });
      }
      if (url.endsWith("/api/mcp/servers")) {
        return json({
          servers: [{ name: "fs", transport: "stdio", command: "npx", args: [], url: "" }],
        });
      }
      if (url.endsWith("/api/mcp")) {
        return json({ enabled: false, servers: [], toolCount: 0, promptCount: 0, errors: [] });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("MCP");
    await flush();

    const button = scope!.querySelector<HTMLButtonElement>('button[aria-label="测试连接 fs"]');
    expect(button).toBeTruthy();
    act(() => button!.click());
    await flush();

    expect(scope!.textContent).toContain("online · 1 个工具：echo");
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

  it("previews, confirms and removes installed skills from the tools tab", async () => {
    let installed = false;
    const calls: Array<{ url: string; method: string; body: string }> = [];
    stubFetch((url, init) => {
      const method = init?.method ?? "GET";
      calls.push({
        url,
        method,
        body: typeof init?.body === "string" ? init.body : "",
      });
      if (url.endsWith("/api/tools")) {
        return json({
          tools: [],
          skills: installed
            ? [
                {
                  name: "demo",
                  description: "安装的技能",
                  source: "user",
                  installed: true,
                  thirdParty: true,
                  origin: "D:/fixtures/demo",
                  ref: "",
                },
              ]
            : [],
          prompts: [],
          warnings: [],
        });
      }
      if (url.endsWith("/api/skills/install") && method === "POST") {
        return json({
          token: "tok123",
          name: "demo",
          description: "安装的技能",
          source: "D:/fixtures/demo",
          sourceKind: "local",
          ref: "",
          sha256: "a".repeat(64),
          totalSize: 42,
          files: [
            { path: "SKILL.md", size: 30 },
            { path: "notes.txt", size: 12 },
          ],
          skillMd: "---\nname: demo\ndescription: 安装的技能\n---\n步骤内容",
          overwrite: false,
          diff: "",
          capabilities: ["persist"],
          thirdParty: true,
        });
      }
      if (url.endsWith("/api/skills/install/confirm") && method === "POST") {
        installed = true;
        return json({ ok: true, name: "demo", path: "D:/appdata/skills/demo", overwritten: false });
      }
      if (url.endsWith("/api/skills/remove") && method === "POST") {
        installed = false;
        return json({ ok: true, removed: "demo" });
      }
      if (url.endsWith("/api/project-rules")) return json({ files: [], warnings: [] });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("工具");
    await flush();

    setInputValue(findInput("技能安装来源"), "D:/fixtures/demo");
    clickButton("预览安装");
    await flush();

    const previewText = scope!.textContent ?? "";
    expect(previewText).toContain("demo");
    expect(previewText).toContain("安装的技能");
    expect(previewText).toContain("SKILL.md（30 字节）");
    expect(previewText).toContain("notes.txt（12 字节）");
    expect(previewText).toContain("步骤内容");
    // 预览阶段绝不调用确认接口。
    expect(calls.some((call) => call.url.endsWith("/api/skills/install/confirm"))).toBe(false);

    clickButton("确认安装");
    await flush();

    const confirmCall = calls.find((call) => call.url.endsWith("/api/skills/install/confirm"));
    expect(confirmCall?.body).toContain("tok123");
    expect(scope!.textContent).toContain("已安装技能 demo");
    expect(scope!.textContent).toContain("安装来源：D:/fixtures/demo");

    clickButton("移除");
    await flush();
    const removeCall = calls.find((call) => call.url.endsWith("/api/skills/remove"));
    expect(removeCall?.body).toContain("demo");
    expect(scope!.textContent).toContain("已移除技能 demo");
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

  it("renders editable preference controls and keeps the unknown persona selectable", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [],
          preferences: {
            name: "小肥",
            persona: "助手",
            reply_length: "简短",
            structure: "列表",
            tone: "温和",
          },
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(findInput("偏好名称").value).toBe("小肥");
    expect(findInput("偏好语气").value).toBe("温和");
    expect(findSelect("偏好人设").value).toBe("助手");
    expect(
      Array.from(findSelect("偏好人设").options).some((option) => option.value === "助手"),
    ).toBe(true);
    expect(findSelect("偏好回复长度").value).toBe("简短");
    expect(findSelect("偏好结构").value).toBe("列表");

    const values = Array.from(findSelect("偏好人设").options).map((option) => option.value);
    expect(values).toEqual(expect.arrayContaining(["companion", "assistant", "analyst", "coach"]));
    expect(Array.from(findSelect("偏好回复长度").options).map((option) => option.value)).toEqual(
      expect.arrayContaining(["concise", "detailed"]),
    );
    expect(Array.from(findSelect("偏好结构").options).map((option) => option.value)).toEqual(
      expect.arrayContaining(["conclusion-first", "step-by-step"]),
    );
    const save = Array.from(scope!.querySelectorAll<HTMLButtonElement>("button")).find(
      (button) => button.textContent?.trim() === "保存偏好",
    );
    expect(save).toBeTruthy();
  });

  it("saves edited preferences through PATCH /api/preferences and shows the saved state", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [],
          preferences: { name: "小肥", persona: "companion", reply_length: "concise", structure: "conclusion-first", tone: "简洁直接" },
        });
      }
      if (url.endsWith("/api/preferences")) {
        const patch = JSON.parse(String(init?.body ?? "{}"));
        return json({
          preferences: {
            name: "小肥",
            persona: "companion",
            reply_length: "concise",
            structure: "conclusion-first",
            tone: "简洁直接",
            ...patch,
          },
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    setInputValue(findInput("偏好名称"), "小鱼");
    setInputValue(findInput("偏好语气"), "温和一点");
    setSelectValue(findSelect("偏好人设"), "analyst");
    setSelectValue(findSelect("偏好回复长度"), "detailed");
    setSelectValue(findSelect("偏好结构"), "step-by-step");
    await flush();

    clickButton("保存偏好");
    await flush();

    const saveCall = mock.mock.calls.find(([url]) => String(url).endsWith("/api/preferences"));
    expect(saveCall).toBeTruthy();
    expect(saveCall?.[1]).toMatchObject({
      method: "PATCH",
      headers: { "X-PA-Token": "tk", "Content-Type": "application/json" },
    });
    expect(JSON.parse(String(saveCall?.[1]?.body))).toEqual({
      name: "小鱼",
      tone: "温和一点",
      persona: "analyst",
      reply_length: "detailed",
      structure: "step-by-step",
    });

    expect(scope!.textContent).toContain("偏好已保存");
    expect(findInput("偏好名称").value).toBe("小鱼");
    // 返回值已合并进只读表格。
    expect(scope!.querySelector("table.memory-prefs")?.textContent).toContain("小鱼");
  });

  it("keeps edits typed while a save is in flight", async () => {
    let resolveSave: ((value: JsonResponse) => void) | null = null;
    const mock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/preferences")) {
        const { promise, resolve } = Promise.withResolvers<JsonResponse>();
        resolveSave = resolve;
        return promise;
      }
      if (url.endsWith("/api/memory")) {
        return Promise.resolve(json({ facts: [], preferences: { name: "小肥", persona: "companion" } }));
      }
      return Promise.resolve(json({ tasks: [], active: 0 }));
    });
    vi.stubGlobal("fetch", mock);

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    setInputValue(findInput("偏好名称"), "新名");
    clickButton("保存偏好");
    await flush();

    expect(scope!.textContent).toContain("保存中…");
    setInputValue(findInput("偏好名称"), "更晚的输入");
    await flush();

    act(() => resolveSave?.(json({ preferences: { name: "新名" } })));
    await flush();

    expect(findInput("偏好名称").value).toBe("更晚的输入");
    expect(scope!.textContent).toContain("偏好已保存");
  });

  it("shows a save error without discarding the edited values", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/memory")) {
        return json({ facts: [], preferences: { name: "小肥", persona: "companion" } });
      }
      if (url.endsWith("/api/preferences")) return json({ error: "boom" }, 500);
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    setInputValue(findInput("偏好名称"), "小鱼");
    clickButton("保存偏好");
    await flush();

    expect(scope!.querySelector(".ops-error")?.textContent).toContain("偏好保存失败（HTTP 500）");
    expect(findInput("偏好名称").value).toBe("小鱼");
  });
});

describe("ops drawer checkpoints", () => {
  const checkpoint = {
    id: "c1",
    label: "发布前",
    lastSeq: 12,
    stateVersion: 1,
    createdAt: "2026-12-05T10:00:00Z",
  };

  function stubCheckpointApi(handlers: {
    list?: () => JsonResponse;
    create?: (label: string) => JsonResponse;
    restore?: () => JsonResponse;
  }) {
    return stubFetch((url, init) => {
      if (url.endsWith("/api/sessions/s1/checkpoints")) {
        if (init?.method === "POST") {
          const body = JSON.parse(String(init.body ?? "{}"));
          return handlers.create?.(String(body.label)) ?? json({ error: "unexpected" }, 500);
        }
        return handlers.list?.() ?? json({ checkpoints: [] });
      }
      if (url.endsWith("/api/sessions/s1/checkpoints/c1/restore")) {
        return handlers.restore?.() ?? json({ error: "unexpected" }, 500);
      }
      if (url.endsWith("/api/memory")) return json({ facts: [], preferences: {} });
      return json({ tasks: [], active: 0 });
    });
  }

  it("loads checkpoints for the active session and shows label, time and sequence", async () => {
    const mock = stubCheckpointApi({
      list: () => json({ checkpoints: [checkpoint] }),
    });

    renderDrawer(undefined, "s1");
    await flush();
    clickTab("记忆");
    await flush();

    const text = scope!.textContent ?? "";
    expect(text).toContain("检查点");
    expect(text).toContain("发布前");
    expect(text).toContain("seq 12");
    expect(text).toContain("2026-12-05T10:00:00Z");

    const listCall = mock.mock.calls.find(([url]) =>
      String(url).endsWith("/api/sessions/s1/checkpoints"),
    );
    expect(listCall?.[1]).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("creates a checkpoint through POST and appends it to the list", async () => {
    const mock = stubCheckpointApi({
      list: () => json({ checkpoints: [] }),
      create: (label) =>
        json({
          checkpoint: { id: "c2", label, lastSeq: 13, stateVersion: 1, createdAt: "2026-12-05T10:05:00Z" },
        }),
    });

    renderDrawer(undefined, "s1");
    await flush();
    clickTab("记忆");
    await flush();
    expect(scope!.textContent).toContain("暂无检查点。");

    setInputValue(findInput("检查点标签"), "发布前");
    clickButton("创建检查点");
    await flush();

    const createCall = mock.mock.calls.find(
      ([url, init]) => String(url).endsWith("/api/sessions/s1/checkpoints") && init?.method === "POST",
    );
    expect(createCall?.[1]).toMatchObject({
      method: "POST",
      headers: { "X-PA-Token": "tk", "Content-Type": "application/json" },
    });
    expect(JSON.parse(String(createCall?.[1]?.body))).toEqual({ label: "发布前" });
    expect(scope!.textContent).toContain("检查点已创建");
    expect(scope!.textContent).toContain("发布前");
    expect(findInput("检查点标签").value).toBe("");
  });

  it("confirms then restores a checkpoint and triggers the page reload hook", async () => {
    const reloadPage = vi.fn();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    const mock = stubCheckpointApi({
      list: () => json({ checkpoints: [checkpoint] }),
      restore: () => json({ restored: true }),
    });

    renderDrawer(undefined, "s1", reloadPage);
    await flush();
    clickTab("记忆");
    await flush();

    clickButton("恢复");
    await flush();

    expect(confirmSpy).toHaveBeenCalledTimes(1);
    const restoreCall = mock.mock.calls.find(([url]) =>
      String(url).endsWith("/api/sessions/s1/checkpoints/c1/restore"),
    );
    expect(restoreCall?.[1]).toMatchObject({
      method: "POST",
      headers: { "X-PA-Token": "tk" },
    });
    expect(scope!.textContent).toContain("已恢复到检查点「发布前」");
    expect(reloadPage).toHaveBeenCalledTimes(1);
  });

  it("keeps the list intact and skips reload when restore is rejected", async () => {
    const reloadPage = vi.fn();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    stubCheckpointApi({
      list: () => json({ checkpoints: [checkpoint] }),
      restore: () => json({ error: "not_found" }, 404),
    });

    renderDrawer(undefined, "s1", reloadPage);
    await flush();
    clickTab("记忆");
    await flush();

    clickButton("恢复");
    await flush();

    expect(scope!.textContent).toContain("检查点恢复失败（检查点不存在）");
    expect(scope!.textContent).toContain("发布前");
    expect(reloadPage).not.toHaveBeenCalled();
  });

  it("does not fetch checkpoints without an active session", async () => {
    const mock = stubFetch(() => json({ tasks: [], active: 0 }));

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(scope!.textContent).toContain("未选择会话；检查点需要真实会话。");
    const checkpointCalls = mock.mock.calls.filter(([url]) =>
      String(url).includes("/checkpoints"),
    );
    expect(checkpointCalls).toHaveLength(0);
  });
});

describe("ops drawer diagnostics tab", () => {
  it("fetches on tab entry, shows loading, then renders mixed statuses and redacts details", async () => {
    let resolveDiagnostics: ((value: JsonResponse) => void) | null = null;
    const mock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/diagnostics")) {
        const { promise, resolve } = Promise.withResolvers<JsonResponse>();
        resolveDiagnostics = resolve;
        return promise;
      }
      return Promise.resolve(json({ tasks: [], active: 0 }));
    });
    vi.stubGlobal("fetch", mock);
    setRedactionSecrets(["diag-secret-token"]);

    renderDrawer();
    await flush();
    expect(
      mock.mock.calls.filter(([url]) => String(url).endsWith("/api/diagnostics")),
    ).toHaveLength(0);

    clickTab("诊断");
    await flush();

    expect(scope!.textContent).toContain("加载中…");
    const refreshing = Array.from(scope!.querySelectorAll<HTMLButtonElement>("button")).find(
      (button) => button.textContent?.trim() === "刷新中…",
    );
    expect(refreshing).toBeTruthy();
    expect(refreshing!.disabled).toBe(true);

    act(() =>
      resolveDiagnostics?.(
        json({
          ok: false,
          generatedAt: "2026-12-05T12:00:00Z",
          checks: [
            { id: "config", status: "ok", summary: "配置可读" },
            {
              id: "mcp",
              status: "warn",
              summary: "一个 server 离线",
              detail: "github: 连接超时",
            },
            {
              id: "auth",
              status: "error",
              summary: "令牌校验失败",
              detail: "token diag-secret-token 无效",
            },
          ],
        }),
      ),
    );
    await flush();

    const text = scope!.textContent ?? "";
    expect(text).toContain("整体状态");
    expect(text).toContain("3 项检查");
    expect(text).toContain("生成于 2026-12-05T12:00:00Z");
    expect(text).toContain("配置可读");
    expect(text).toContain("一个 server 离线");
    expect(text).toContain("github: 连接超时");
    expect(text).toContain("令牌校验失败");
    expect(text).not.toContain("diag-secret-token");
    expect(text).toContain("token *** 无效");

    const overall = scope!.querySelector(".diag-overall");
    expect(overall?.getAttribute("data-status")).toBe("error");
    expect(overall?.querySelector(".diag-status")?.textContent).toBe("错误");

    const items = Array.from(scope!.querySelectorAll<HTMLLIElement>(".diag-item"));
    expect(items.map((item) => item.getAttribute("data-status"))).toEqual(["ok", "warn", "error"]);
    expect(items[0].querySelector(".diag-status")?.textContent).toBe("正常");
    expect(items[1].querySelector(".diag-status")?.textContent).toBe("警告");
    expect(items[2].querySelector(".diag-status")?.textContent).toBe("错误");
    expect(items[2].querySelector(".diag-detail")?.textContent).toBe("token *** 无效");

    const diagCalls = mock.mock.calls.filter(([url]) =>
      String(url).endsWith("/api/diagnostics"),
    );
    expect(diagCalls).toHaveLength(1);
    expect(diagCalls[0][1]).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("shows an independent error and retries through the refresh button", async () => {
    let calls = 0;
    const mock = stubFetch((url) => {
      if (url.endsWith("/api/diagnostics")) {
        calls += 1;
        if (calls === 1) return json({ error: "boom" }, 500);
        return json({
          ok: true,
          generatedAt: "2026-12-05T12:05:00Z",
          checks: [{ id: "daemon", status: "ok", summary: "运行正常" }],
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("诊断");
    await flush();

    expect(scope!.querySelector(".ops-error")?.textContent).toContain(
      "诊断获取失败（HTTP 500）",
    );

    clickButton("刷新");
    await flush();

    expect(scope!.querySelector(".ops-error")).toBeNull();
    expect(scope!.textContent).toContain("daemon");
    expect(scope!.textContent).toContain("运行正常");
    expect(scope!.querySelector(".diag-overall")?.getAttribute("data-status")).toBe("ok");

    const diagCalls = mock.mock.calls.filter(([url]) =>
      String(url).endsWith("/api/diagnostics"),
    );
    expect(diagCalls).toHaveLength(2);
    for (const [, init] of diagCalls) {
      expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
    }
  });
});

describe("ops drawer memory confirm (M13)", () => {
  it("filters pending inferred facts and confirms via POST /api/memory/{id}/confirm", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [
            {
              id: "f1",
              text: "已经确认的事实",
              created_at: "2026-12-01T08:00:00Z",
              inferred: false,
            },
            {
              id: "f2",
              text: "推断出来待确认的事实",
              created_at: "2026-12-02T08:00:00Z",
              inferred: true,
            },
          ],
          preferences: {},
        });
      }
      if (url.endsWith("/api/memory/f2/confirm") && init?.method === "POST") {
        return json({
          ok: true,
          fact: {
            id: "f2",
            text: "推断出来待确认的事实",
            created_at: "2026-12-02T08:00:00Z",
            inferred: false,
          },
        });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(scope!.textContent).toContain("已经确认的事实");
    expect(scope!.textContent).toContain("推断出来待确认的事实");

    clickButton("待确认");
    await flush();
    expect(scope!.textContent).toContain("推断出来待确认的事实");
    expect(scope!.textContent).not.toContain("已经确认的事实");

    const confirmBtn = scope!.querySelector<HTMLButtonElement>(
      'button[aria-label="确认 f2"]',
    );
    expect(confirmBtn).toBeTruthy();
    await act(async () => {
      confirmBtn!.click();
    });
    await flush();

    const confirmCall = mock.mock.calls.find(([url]) =>
      String(url).endsWith("/api/memory/f2/confirm"),
    );
    expect(confirmCall).toBeTruthy();
    expect(confirmCall![1]).toMatchObject({
      method: "POST",
      headers: { "X-PA-Token": "tk" },
    });
    expect(scope!.textContent).toContain("暂无待确认的推断事实。");
  });

  it("deletes a fact via DELETE /api/memory/{id}", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/memory")) {
        return json({
          facts: [
            {
              id: "f9",
              text: "要删掉的事实",
              created_at: "2026-12-03T08:00:00Z",
              inferred: false,
            },
          ],
          preferences: {},
        });
      }
      if (url.endsWith("/api/memory/f9") && init?.method === "DELETE") {
        return json({ ok: true, deleted: "f9" });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    const deleteBtn = scope!.querySelector<HTMLButtonElement>(
      'button[aria-label="删除 f9"]',
    );
    expect(deleteBtn).toBeTruthy();
    await act(async () => {
      deleteBtn!.click();
    });
    await flush();

    const deleteCall = mock.mock.calls.find(([url]) =>
      String(url).endsWith("/api/memory/f9"),
    );
    expect(deleteCall).toBeTruthy();
    expect(deleteCall![1]).toMatchObject({ method: "DELETE" });
    expect(scope!.textContent).not.toContain("要删掉的事实");
  });
});

describe("ops drawer memory search and forget (F3)", () => {
  const facts = [
    { id: "f1", text: "用户喜欢喝乌龙茶", created_at: "2026-12-01T08:00:00Z", inferred: false },
    { id: "f2", text: "用户养了一只猫", created_at: "2026-12-02T08:00:00Z", inferred: false },
  ];

  it("searches facts via GET /api/memory?q= and lists only hits", async () => {
    const mock = stubFetch((url) => {
      if (url.includes("/api/memory?q=")) {
        const q = decodeURIComponent(url.split("q=")[1] ?? "");
        return json({
          facts: facts.filter((fact) => fact.text.includes(q)),
          preferences: {},
        });
      }
      if (url.endsWith("/api/memory")) return json({ facts, preferences: {} });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();
    expect(scope!.textContent).toContain("用户养了一只猫");

    setInputValue(findInput("搜索记忆"), "乌龙茶");
    clickButton("搜索");
    await flush();

    const searchCall = mock.mock.calls.find(([url]) => String(url).includes("/api/memory?q="));
    expect(searchCall).toBeTruthy();
    expect(String(searchCall![0])).toBe(
      `http://127.0.0.1:8765/api/memory?q=${encodeURIComponent("乌龙茶")}`,
    );
    expect(scope!.textContent).toContain("用户喜欢喝乌龙茶");
    expect(scope!.textContent).not.toContain("用户养了一只猫");

    clickButton("清除搜索");
    await flush();
    expect(scope!.textContent).toContain("用户养了一只猫");
  });

  it("forgets matched facts after a second confirmation and re-searches empty", async () => {
    const deleted = new Set<string>();
    const mock = stubFetch((url, init) => {
      if (url.includes("/api/memory?q=")) {
        const q = decodeURIComponent(url.split("q=")[1] ?? "");
        const remaining = facts.filter(
          (fact) => fact.text.includes(q) && !deleted.has(fact.id),
        );
        return json({ facts: remaining, preferences: {} });
      }
      if (url.endsWith("/api/memory")) {
        return json({
          facts: facts.filter((fact) => !deleted.has(fact.id)),
          preferences: {},
        });
      }
      const deleteMatch = /\/api\/memory\/([^/?]+)$/.exec(url);
      if (deleteMatch && init?.method === "DELETE") {
        deleted.add(decodeURIComponent(deleteMatch[1]));
        return json({ ok: true, deleted: decodeURIComponent(deleteMatch[1]) });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    setInputValue(findInput("忘掉关键词"), "乌龙茶");
    clickButton("忘掉…");
    await flush();

    // 第一次点击只列出命中的全部事实，不删除，等待二次确认。
    expect(scope!.textContent).toContain("命中 1 条事实");
    expect(
      mock.mock.calls.some(([url, init]) => String(url).includes("/api/memory/") && init?.method === "DELETE"),
    ).toBe(false);

    clickButton("确认忘掉");
    await flush();

    const deleteCalls = mock.mock.calls.filter(
      ([url, init]) => /\/api\/memory\/f\d+$/.test(String(url)) && init?.method === "DELETE",
    );
    expect(deleteCalls.map(([url]) => String(url))).toEqual([
      "http://127.0.0.1:8765/api/memory/f1",
    ]);
    const searchCalls = mock.mock.calls.filter(([url]) =>
      String(url).includes("/api/memory?q="),
    );
    expect(searchCalls.length).toBeGreaterThanOrEqual(2);
    expect(scope!.textContent).toContain("已忘掉 1 条事实，再检索为空。");
    expect(scope!.textContent).not.toContain("用户喜欢喝乌龙茶");
    expect(scope!.textContent).toContain("用户养了一只猫");
  });
});

describe("ops drawer settings tab", () => {
  it("renders system notification switch and quiet hours with defaults and saves changes", async () => {
    const saved: unknown[] = [];
    window.personalAgent = {
      getConnection: () => ({ port: 8765, token: "tk" }),
      getNotificationPrefs: () => ({ enabled: true, quietStart: "23:00", quietEnd: "08:00" }),
      setNotificationPrefs: (prefs) => {
        saved.push(prefs);
        return prefs;
      },
    };
    stubFetch(() => json({ tasks: [], active: 0 }));

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    const toggle = findInput("系统通知");
    expect(toggle.type).toBe("checkbox");
    expect(toggle.checked).toBe(true);
    expect(findInput("免打扰开始").value).toBe("23:00");
    expect(findInput("免打扰结束").value).toBe("08:00");

    act(() => {
      toggle.click();
    });
    expect(toggle.checked).toBe(false);
    expect(saved).toEqual([{ enabled: false, quietStart: "23:00", quietEnd: "08:00" }]);
    expect(scope!.textContent).toContain("通知设置已保存");

    setInputValue(findInput("免打扰开始"), "22:30");
    expect(saved[saved.length - 1]).toEqual({
      enabled: false,
      quietStart: "22:30",
      quietEnd: "08:00",
    });
    delete window.personalAgent;
  });

  it("loads and saves daily briefing preset through /api/briefing-preset", async () => {
    let state = { enabled: false, time: "08:00" };
    const requests: { url: string; init?: RequestInit }[] = [];
    stubFetch((url, init) => {
      if (url.endsWith("/api/briefing-preset")) {
        requests.push({ url, init });
        if ((init?.method ?? "GET") === "GET") return json({ ...state });
        const body = JSON.parse(String(init?.body ?? "{}")) as {
          enabled?: unknown;
          time?: unknown;
        };
        state = {
          enabled: body.enabled === true,
          time: typeof body.time === "string" ? body.time : state.time,
        };
        return json({ ...state });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    const toggle = findInput("每日早报");
    expect(toggle.type).toBe("checkbox");
    expect(toggle.checked).toBe(false);
    expect(findInput("每日早报时间").value).toBe("08:00");

    await act(async () => {
      toggle.click();
    });
    await flush();
    expect(state.enabled).toBe(true);
    expect(toggle.checked).toBe(true);
    let putCall = requests.filter((item) => item.init?.method === "PUT").pop();
    expect(putCall).toBeTruthy();
    expect(JSON.parse(String(putCall!.init!.body))).toEqual({
      enabled: true,
      time: "08:00",
    });

    setInputValue(findInput("每日早报时间"), "07:30");
    await flush();
    expect(state.time).toBe("07:30");
    putCall = requests.filter((item) => item.init?.method === "PUT").pop();
    expect(JSON.parse(String(putCall!.init!.body))).toEqual({
      enabled: true,
      time: "07:30",
    });

    await act(async () => {
      toggle.click();
    });
    await flush();
    expect(state.enabled).toBe(false);
    expect(toggle.checked).toBe(false);
    putCall = requests.filter((item) => item.init?.method === "PUT").pop();
    expect(JSON.parse(String(putCall!.init!.body))).toEqual({
      enabled: false,
      time: "07:30",
    });
    expect(scope!.textContent).toContain("每日早报设置已保存");
  });

  it("loads and saves mail send delay preference through /api/preferences", async () => {
    let savedDelay = 30;
    let patchBody: unknown = null;
    stubFetch((url, init) => {
      const path = url.replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/memory") {
        return json({ facts: [], preferences: { mailSendDelaySeconds: savedDelay } });
      }
      if (path === "/api/preferences" && init?.method === "PATCH") {
        patchBody = JSON.parse(String(init.body ?? "{}"));
        savedDelay = (patchBody as { mailSendDelaySeconds: number }).mailSendDelaySeconds;
        return json({ preferences: { mailSendDelaySeconds: savedDelay } });
      }
      if (path === "/api/briefing-preset") {
        return json({ enabled: false, time: "08:00", scheduleId: null });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    const input = findInput("发信撤回窗口（秒）");
    expect(input.value).toBe("30");

    setInputValue(input, "45");
    clickButton("保存发信撤回窗口");
    await flush();

    expect(patchBody).toEqual({ mailSendDelaySeconds: 45 });
    expect(scope!.textContent).toContain("发信撤回窗口已保存");
  });

  it("resets mail send delay preference to null via 恢复默认", async () => {
    let savedDelay: number | undefined = 30;
    const patchBodies: unknown[] = [];
    stubFetch((url, init) => {
      const path = url.replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/memory") {
        return json({
          facts: [],
          preferences: savedDelay === undefined ? {} : { mailSendDelaySeconds: savedDelay },
        });
      }
      if (path === "/api/preferences" && init?.method === "PATCH") {
        const patchBody = JSON.parse(String(init.body ?? "{}"));
        patchBodies.push(patchBody);
        savedDelay = undefined;
        return json({ preferences: {} });
      }
      if (path === "/api/briefing-preset") {
        return json({ enabled: false, time: "08:00", scheduleId: null });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    const input = findInput("发信撤回窗口（秒）");
    expect(input.value).toBe("30");

    clickButton("恢复默认");
    await flush();

    expect(patchBodies).toEqual([{ mailSendDelaySeconds: null }]);
    expect(input.value).toBe("");
    expect(scope!.textContent).toContain("已恢复默认");
  });

  it("shows browser persistent profile status and clears it via /api/browser-profile/clear", async () => {
    let profile = { persistent: true, profileDir: "D:/data/browser-profile", exists: true };
    const posts: RequestInit[] = [];
    stubFetch((url, init) => {
      const path = url.replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/browser-profile") return json(profile);
      if (path === "/api/browser-profile/clear" && (init?.method ?? "GET") === "POST") {
        posts.push(init ?? {});
        profile = { ...profile, exists: false };
        return json({ ok: true, cleared: true, ...profile });
      }
      if (path === "/api/briefing-preset") {
        return json({ enabled: false, time: "08:00", scheduleId: null });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    expect(scope!.textContent).toContain("D:/data/browser-profile");
    expect(scope!.textContent).toContain("已开启 BROWSER_PERSISTENT_PROFILE");
    clickButton("清除浏览器持久资料");
    await flush();
    expect(posts.length).toBe(1);
    expect(scope!.textContent).toContain("浏览器持久资料已清除");
  });

  it("loads and renders usage progress bars and model breakdown from /api/usage", async () => {
    stubFetch((url) => {
      if (url.endsWith("/api/usage")) {
        return json({
          date: "2026-12-18",
          month: "2026-12",
          daily_used: 800,
          daily_limit: 1000,
          monthly_used: 900,
          monthly_limit: 1000,
          models: [
            { model: "model-a", daily_used: 500, monthly_used: 500 },
            { model: "model-b", daily_used: 300, monthly_used: 400 },
          ],
        });
      }
      if (url.endsWith("/api/briefing-preset")) {
        return json({ enabled: false, time: "08:00", scheduleId: null });
      }
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("设置");
    await flush();

    expect(scope!.textContent).toContain("用量");
    expect(scope!.textContent).toContain("800");
    expect(scope!.textContent).toContain("1000");
    expect(scope!.textContent).toContain("90%");
    expect(scope!.textContent).toContain("model-a");
    expect(scope!.textContent).toContain("model-b");
    const bars = scope!.querySelectorAll<HTMLElement>("[data-usage-bar]");
    expect(bars.length).toBe(2);
    expect(bars[0].getAttribute("data-usage-bar")).toBe("daily");
    expect(bars[0].querySelector<HTMLElement>(".usage-progress-fill")!.style.width).toBe("80%");
    expect(bars[1].getAttribute("data-usage-bar")).toBe("monthly");
  });
});

describe("ops drawer rule proposals (F5)", () => {
  it("lists pending rules and saves one via POST /api/rule-proposals/{id}/save", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/rule-proposals")) {
        return json({
          proposals: [
            {
              id: "rule_001",
              rule: "归档文件统一放 E 盘",
              scope: "project",
              quote: "以后归档放 E 盘",
              created_at: "2026-12-18T10:00:00",
            },
          ],
        });
      }
      if (url.endsWith("/api/rule-proposals/rule_001/save") && init?.method === "POST") {
        return json({
          ok: true,
          proposal: {
            id: "rule_001",
            rule: "归档文件统一放 E 盘",
            scope: "project",
            path: "E:/AGENTS.md",
          },
        });
      }
      if (url.endsWith("/api/memory")) return json({ facts: [], preferences: {} });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();

    expect(scope!.textContent).toContain("待确认规则");
    expect(scope!.textContent).toContain("归档文件统一放 E 盘");
    expect(scope!.textContent).toContain("出自你的话：以后归档放 E 盘");
    expect(scope!.textContent).toContain("项目规则");

    clickButton("保存为规则");
    await flush();

    const saveCall = mock.mock.calls.find(([url, init]) =>
      String(url).endsWith("/api/rule-proposals/rule_001/save") && init?.method === "POST",
    );
    expect(saveCall).toBeTruthy();
    expect((saveCall![1]?.headers as Record<string, string>)["X-PA-Token"]).toBe("tk");
    expect(scope!.textContent).not.toContain("归档文件统一放 E 盘");
  });

  it("dismisses a pending rule via POST /api/rule-proposals/{id}/dismiss", async () => {
    const mock = stubFetch((url, init) => {
      if (url.endsWith("/api/rule-proposals")) {
        return json({
          proposals: [
            { id: "rule_002", rule: "回复不要用 emoji", scope: "user", created_at: "" },
          ],
        });
      }
      if (url.endsWith("/api/rule-proposals/rule_002/dismiss") && init?.method === "POST") {
        return json({ ok: true, dismissed: "rule_002" });
      }
      if (url.endsWith("/api/memory")) return json({ facts: [], preferences: {} });
      return json({ tasks: [], active: 0 });
    });

    renderDrawer();
    await flush();
    clickTab("记忆");
    await flush();
    expect(scope!.textContent).toContain("回复不要用 emoji");
    expect(scope!.textContent).toContain("用户规则");

    clickButton("忽略");
    await flush();
    expect(
      mock.mock.calls.some(
        ([url, init]) =>
          String(url).endsWith("/api/rule-proposals/rule_002/dismiss") && init?.method === "POST",
      ),
    ).toBe(true);
    expect(scope!.textContent).not.toContain("回复不要用 emoji");
  });
});
