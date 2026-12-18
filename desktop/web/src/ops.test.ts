import { afterEach, describe, expect, it, vi } from "vitest";
import type { ConnectionInfo } from "./protocol";
import {
  classifyRunOutcome,
  confirmSkillInstall,
  createCheckpoint,
  dismissRuleProposal,
  fetchRuleProposals,
  saveRuleProposal,
  diagnosticsOverallStatus,
  fetchCheckpoints,
  fetchDiagnostics,
  fetchLogs,
  fetchMemory,
  fetchNotifications,
  fetchRules,
  fetchRuns,
  fetchTasks,
  fetchTools,
  fetchUsage,
  filterLogEntries,
  normalizeCheckpoints,
  normalizeDiagnostics,
  normalizeNotifications,
  normalizeRuns,
  normalizeSkillInstallPreview,
  normalizeTasks,
  normalizeUsage,
  markAllNotificationsRead,
  markNotificationRead,
  parseLogLine,
  parseLogLines,
  previewSkillInstall,
  reloadMcp,
  restoreCheckpoint,
  runCommand,
  savePreferences,
} from "./ops";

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

afterEach(() => vi.unstubAllGlobals());

describe("task mapping", () => {
  it("maps camelCase rows, trims ids and drops malformed entries", () => {
    const payload = normalizeTasks({
      active: 2,
      tasks: [
        {
          id: "t1",
          command: "npm run build",
          status: "running",
          startedAt: 10,
          endedAt: null,
          durationS: 3.5,
          exitCode: null,
          error: "",
          output: "building",
        },
        {
          id: "t2",
          command: "git status",
          status: "ok",
          startedAt: 1,
          endedAt: 2.5,
          durationS: 1.5,
          exitCode: 0,
          error: "",
          output: "",
        },
        { id: " t3 ", command: "sleep 1" },
        null,
        { command: "没有 id" },
      ],
    });

    expect(payload.active).toBe(2);
    expect(payload.tasks.map((t) => t.id)).toEqual(["t1", "t2", "t3"]);
    expect(payload.tasks[0]).toMatchObject({
      command: "npm run build",
      status: "running",
      startedAt: 10,
      durationS: 3.5,
      exitCode: null,
      output: "building",
    });
    expect(payload.tasks[2]).toEqual({
      id: "t3",
      command: "sleep 1",
      status: "unknown",
      startedAt: null,
      endedAt: null,
      durationS: null,
      exitCode: null,
      error: "",
      output: "",
    });
  });

  it("accepts snake_case fields and derives active when absent", () => {
    const payload = normalizeTasks({
      tasks: [
        { id: "a", command: "sleep 1", status: "running", started_at: 5, duration_s: 2.25, exit_code: 3 },
        { id: "b", command: "true", status: "ok", exit_code: 0 },
      ],
    });
    expect(payload.active).toBe(1);
    expect(payload.tasks[0]).toMatchObject({ startedAt: 5, durationS: 2.25, exitCode: 3 });
    expect(normalizeTasks(null)).toEqual({ tasks: [], active: 0 });
  });

  it("requests /api/tasks with the token and maps the response", async () => {
    const mock = stubFetch(() =>
      json({ tasks: [{ id: "t1", command: "ls", status: "ok", exitCode: 0 }], active: 0 }),
    );
    const result = await fetchTasks(conn);
    expect(result.error).toBeUndefined();
    expect(result.data?.tasks[0].command).toBe("ls");

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/tasks");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("turns 401 into a non-blocking error", async () => {
    stubFetch(() => json({ error: "unauthorized" }, 401));
    const result = await fetchTasks(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toContain("令牌无效");
  });
});

describe("run mapping", () => {
  it("maps run status, prompt, error and budget, and drops rows without id", () => {
    const payload = normalizeRuns({
      runs: [
        {
          id: "r1",
          requestId: "req1",
          sessionId: "s1",
          status: "paused_budget",
          prompt: "整理仓库",
          reply: "已达到单轮工具调用上限",
          error: null,
          startedAt: 10,
          finishedAt: 12.5,
          fingerprintKnown: false,
          tools: ["read_file", 123, "", "run_shell"],
          budget: { limit: 12, used: 12, exhausted: true },
        },
        { id: "r2", status: "done", toolCalls: 6, tool_budget: 12, budgetExhausted: false },
        { id: "r3", status: "done", legacy: true },
        { requestId: "missing-id" },
        null,
      ],
    });

    expect(payload.runs.map((run) => run.id)).toEqual(["r1", "r2", "r3"]);
    expect(payload.runs[0]).toMatchObject({
      requestId: "req1",
      sessionId: "s1",
      status: "paused_budget",
      prompt: "整理仓库",
      reply: "已达到单轮工具调用上限",
      error: null,
      startedAt: 10,
      finishedAt: 12.5,
      fingerprintKnown: false,
      tools: ["read_file", "run_shell"],
      budget: { limit: 12, used: 12, exhausted: true },
    });
    expect(payload.runs[1]).toMatchObject({
      fingerprintKnown: true,
      tools: [],
      budget: { limit: 12, used: 6, exhausted: false },
    });
    expect(payload.runs[2]).toMatchObject({ tools: [] });
    expect(payload.runs[2].fingerprintKnown).toBe(false);
    expect(normalizeRuns(null)).toEqual({ runs: [] });
  });

  it("requests /api/runs with the session id and token", async () => {
    const mock = stubFetch(() =>
      json({ runs: [{ id: "r1", status: "done", prompt: "hi", budget: { limit: 12, used: 0 } }] }),
    );
    const result = await fetchRuns(conn, "s 1");

    expect(result.error).toBeUndefined();
    expect(result.data?.runs[0].status).toBe("done");
    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/runs?sessionId=s%201");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("reports a missing session as a non-blocking error", async () => {
    stubFetch(() => json({ error: "session not found" }, 404));
    const result = await fetchRuns(conn, "missing");
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("运行记录获取失败（会话不存在）");
  });
});

describe("run outcome classification", () => {
  const base = {
    status: "error",
    error: null as string | null,
    budget: { limit: 12, used: 0, exhausted: false },
  };

  it("classifies status-based outcomes first", () => {
    expect(classifyRunOutcome({ ...base, status: "done" })).toBe("成功");
    expect(classifyRunOutcome({ ...base, status: "running" })).toBe("运行中");
    expect(classifyRunOutcome({ ...base, status: "paused_budget" })).toBe("预算耗尽");
    expect(
      classifyRunOutcome({
        ...base,
        status: "done",
        budget: { ...base.budget, exhausted: true },
      }),
    ).toBe("预算耗尽");
    expect(classifyRunOutcome({ ...base, status: "aborted" })).toBe("中断");
    expect(classifyRunOutcome({ ...base, status: "outcome_unknown" })).toBe("中断");
  });

  it("classifies known error messages", () => {
    const classify = (error: string) => classifyRunOutcome({ ...base, error });
    expect(classify("模型请求超时，请稍后重试。")).toBe("超时");
    expect(classify("request timed out")).toBe("超时");
    expect(classify("模型服务暂时不可用，请稍后重试。")).toBe("模型不可用");
    expect(classify("API Key 或接口鉴权无效")).toBe("模型不可用");
    expect(classify("permission denied: write_file")).toBe("权限拒绝");
    expect(classify("只读模式不允许写文件")).toBe("权限拒绝");
    expect(classify("run_shell 工具执行失败（exit code 1）")).toBe("工具失败");
  });

  it("falls back to 其他 for unknown or empty errors", () => {
    expect(classifyRunOutcome({ ...base, status: "mystery" })).toBe("其他");
    expect(classifyRunOutcome({ ...base, error: null })).toBe("其他");
    expect(classifyRunOutcome({ ...base, error: "未知错误" })).toBe("其他");
  });
});

describe("MCP reload", () => {
  it("POSTs /api/mcp/reload and returns the refreshed status", async () => {
    const mock = stubFetch(() =>
      json({
        enabled: true,
        servers: [
          { name: "fs", status: "online", error: "", tools: ["read_file"], prompts: [], promptCount: 0 },
        ],
        toolCount: 1,
        promptCount: 0,
        errors: [],
      }),
    );
    const result = await reloadMcp(conn);

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/mcp/reload");
    expect(init).toMatchObject({ method: "POST", headers: { "X-PA-Token": "tk" } });
    expect(result.data?.enabled).toBe(true);
    expect(result.data?.toolCount).toBe(1);
    expect(result.data?.servers[0]).toMatchObject({ name: "fs", status: "online" });
  });

  it("keeps the panel usable when reload fails", async () => {
    stubFetch(() => json({ error: "boom" }, 500));
    const result = await reloadMcp(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("MCP 重载失败（HTTP 500）");
  });
});

describe("log fetching", () => {
  it("requests selected log and keeps only string lines", async () => {
    const mock = stubFetch(() =>
      json({ name: "shell", path: "C:\\logs\\shell.log", lines: ["a", 1, "b"] }),
    );
    const result = await fetchLogs(conn, "shell");
    expect(result.data).toEqual({ name: "shell", path: "C:\\logs\\shell.log", lines: ["a", "b"] });

    const [url] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/logs?name=shell&lines=200");
  });

  it("surfaces 404 (missing file) and 400 (bad name) as tab errors", async () => {
    stubFetch(() => json({ error: "not_found" }, 404));
    const missing = await fetchLogs(conn, "agent");
    expect(missing.data).toBeUndefined();
    expect(missing.error).toBe("日志读取失败（日志文件不存在）");

    stubFetch(() => json({ error: "bad_name" }, 400));
    const bad = await fetchLogs(conn, "shell");
    expect(bad.error).toBe("日志读取失败（日志类型无效）");
  });
});

describe("log parsing", () => {
  const raw = "2026-12-04 09:07:29 | INFO | agent.llm | 请求完成";

  it("parses the standard log format into structured fields", () => {
    expect(parseLogLine(raw)).toEqual({
      raw,
      at: "2026-12-04 09:07:29",
      level: "INFO",
      logger: "agent.llm",
      message: "请求完成",
    });
  });

  it("keeps pipes inside the message and normalizes WARN to WARNING", () => {
    const entry = parseLogLine("2026-12-04 09:07:29 | WARN | agent.tools | a | b");
    expect(entry.level).toBe("WARNING");
    expect(entry.logger).toBe("agent.tools");
    expect(entry.message).toBe("a | b");
  });

  it("falls back to the raw line when the format does not match", () => {
    const text = "Traceback (most recent call last):";
    expect(parseLogLine(text)).toEqual({
      raw: text,
      at: "",
      level: "",
      logger: "",
      message: text,
    });
  });

  it("filters entries by level, with ERROR covering CRITICAL", () => {
    const entries = parseLogLines([
      "2026-12-04 09:07:29 | DEBUG | a | d",
      "2026-12-04 09:07:30 | INFO | a | i",
      "2026-12-04 09:07:31 | WARNING | a | w",
      "2026-12-04 09:07:32 | ERROR | a | e",
      "2026-12-04 09:07:33 | CRITICAL | a | c",
      "raw line",
    ]);

    expect(filterLogEntries(entries, "all")).toHaveLength(6);
    expect(filterLogEntries(entries, "DEBUG").map((e) => e.message)).toEqual(["d"]);
    expect(filterLogEntries(entries, "INFO").map((e) => e.message)).toEqual(["i"]);
    expect(filterLogEntries(entries, "WARNING").map((e) => e.message)).toEqual(["w"]);
    expect(filterLogEntries(entries, "ERROR").map((e) => e.message)).toEqual(["e", "c"]);
  });
});

describe("tools fetching", () => {
  it("requests /api/tools with the token and normalizes all lists", async () => {
    const mock = stubFetch(() =>
      json({
        tools: [
          { name: " bash ", description: "运行命令", parameters: { type: "object" } },
          { name: "", description: "缺少名称" },
          null,
        ],
        skills: [
          { name: "lead", description: "调度多个线程", source: "builtin" },
          { name: "no-source" },
        ],
        prompts: [{ name: "review_pr", description: "审查 PR", source: "user" }],
        warnings: ["skills 目录缺失", 7],
      }),
    );

    const result = await fetchTools(conn);
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      tools: [{ name: "bash", description: "运行命令", parameters: { type: "object" } }],
      skills: [
        { name: "lead", description: "调度多个线程", source: "builtin" },
        { name: "no-source", description: "", source: "" },
      ],
      prompts: [{ name: "review_pr", description: "审查 PR", source: "user" }],
      warnings: ["skills 目录缺失"],
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/tools");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("reports a non-blocking error when tools cannot be read", async () => {
    stubFetch(() => json({ error: "boom" }, 500));
    const result = await fetchTools(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("工具清单获取失败（HTTP 500）");
  });
});

describe("memory fetching", () => {
  it("requests /api/memory with the token and normalizes facts and preferences", async () => {
    const mock = stubFetch(() =>
      json({
        facts: [
          { id: " f1 ", text: "喜欢喝乌龙茶", created_at: "2026-12-01T08:00:00Z" },
          { id: "", text: "缺少 id" },
          null,
        ],
        preferences: {
          name: "小肥",
          persona: "助手",
          reply_length: "简短",
          structure: "列表",
          tone: "温和",
          extra: "先给结论",
          ignored: 12,
        },
      }),
    );

    const result = await fetchMemory(conn);
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      facts: [{ id: "f1", text: "喜欢喝乌龙茶", created_at: "2026-12-01T08:00:00Z" }],
      preferences: {
        name: "小肥",
        persona: "助手",
        reply_length: "简短",
        structure: "列表",
        tone: "温和",
        extra: "先给结论",
      },
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/memory");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("tolerates missing facts and empty preferences", async () => {
    stubFetch(() => json({}));
    const result = await fetchMemory(conn);
    expect(result.data).toEqual({ facts: [], preferences: {} });
  });

  it("reports a non-blocking error when memory cannot be read", async () => {
    stubFetch(() => json({ error: "boom" }, 500));
    const result = await fetchMemory(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("记忆获取失败（HTTP 500）");
  });

  it("passes a search query as q= on GET /api/memory", async () => {
    const mock = stubFetch(() => json({ facts: [], preferences: {} }));
    await fetchMemory(conn, undefined, "乌龙茶");
    const [url] = mock.mock.calls[0];
    expect(String(url)).toBe(
      `http://127.0.0.1:8765/api/memory?q=${encodeURIComponent("乌龙茶")}`,
    );
  });
});

describe("preference saving", () => {
  it("PATCHes /api/preferences with the partial patch and returns the merged preferences", async () => {
    const mock = stubFetch(() =>
      json({
        preferences: {
          name: "小肥",
          persona: "companion",
          tone: "温和",
          reply_length: "concise",
          structure: "conclusion-first",
          extra: { ignored: true },
        },
      }),
    );

    const result = await savePreferences(conn, { name: "小肥", tone: "温和", persona: "companion" });
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      name: "小肥",
      persona: "companion",
      tone: "温和",
      reply_length: "concise",
      structure: "conclusion-first",
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/preferences");
    expect(init).toMatchObject({
      method: "PATCH",
      headers: { "X-PA-Token": "tk", "Content-Type": "application/json" },
    });
    expect(JSON.parse(String(init?.body))).toEqual({
      name: "小肥",
      tone: "温和",
      persona: "companion",
    });
  });

  it("reports a non-blocking error when the save is rejected", async () => {
    stubFetch(() => json({ error: "invalid" }, 400));
    const result = await savePreferences(conn, { persona: "unknown" });
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("偏好保存失败（偏好值无效）");
  });

  it("reports an HTTP error for server failures", async () => {
    stubFetch(() => json({ error: "boom" }, 500));
    const result = await savePreferences(conn, { name: "小肥" });
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("偏好保存失败（HTTP 500）");
  });
});

describe("project rules fetching", () => {
  it("requests /api/project-rules with the token and keeps file bodies", async () => {
    const mock = stubFetch(() =>
      json({
        files: [
          { name: "AGENTS.md", path: "AGENTS.md", content: "先读文档" },
          { name: "", path: "docs/STYLE.md", content: "缩进两格" },
          { name: "", path: "", content: "无路径" },
        ],
        warnings: ["docs 目录不存在"],
      }),
    );

    const result = await fetchRules(conn);
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      files: [
        { name: "AGENTS.md", path: "AGENTS.md", content: "先读文档" },
        { name: "STYLE.md", path: "docs/STYLE.md", content: "缩进两格" },
      ],
      warnings: ["docs 目录不存在"],
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/project-rules");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("reports a non-blocking error when rules cannot be read", async () => {
    stubFetch(() => json({ error: "boom" }, 404));
    const result = await fetchRules(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("项目规则获取失败（HTTP 404）");
  });
});

describe("checkpoint listing", () => {
  it("requests /api/sessions/{id}/checkpoints with the token and normalizes rows", async () => {
    const mock = stubFetch(() =>
      json({
        checkpoints: [
          {
            id: " c1 ",
            label: "before refactor",
            lastSeq: 42,
            stateVersion: 3,
            createdAt: "2026-12-05T09:00:00Z",
          },
          { id: "", label: "缺少 id" },
          { id: "c2", label: 7, last_seq: "9", state_version: 4, created_at: 1_700_000_000_000 },
        ],
      }),
    );

    const result = await fetchCheckpoints(conn, "s1");
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      checkpoints: [
        {
          id: "c1",
          label: "before refactor",
          lastSeq: 42,
          stateVersion: 3,
          createdAt: "2026-12-05T09:00:00Z",
        },
        {
          id: "c2",
          label: "",
          lastSeq: null,
          stateVersion: 4,
          createdAt: new Date(1_700_000_000_000).toISOString(),
        },
      ],
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/sessions/s1/checkpoints");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("encodes session ids and reports a missing session", async () => {
    const mock = stubFetch(() => json({ error: "not_found" }, 404));
    const result = await fetchCheckpoints(conn, "s/1");
    expect(String(mock.mock.calls[0][0])).toBe(
      "http://127.0.0.1:8765/api/sessions/s%2F1/checkpoints",
    );
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("检查点获取失败（会话不存在）");
  });

  it("treats a missing checkpoints array as empty", () => {
    expect(normalizeCheckpoints({})).toEqual({ checkpoints: [] });
    expect(normalizeCheckpoints(null)).toEqual({ checkpoints: [] });
  });
});

describe("checkpoint creation", () => {
  it("POSTs the label and returns the created checkpoint", async () => {
    const mock = stubFetch(() =>
      json({
        checkpoint: {
          id: "c2",
          label: "发布前",
          lastSeq: 12,
          stateVersion: 1,
          createdAt: "2026-12-05T10:00:00Z",
        },
      }),
    );

    const result = await createCheckpoint(conn, "s1", "发布前");
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      id: "c2",
      label: "发布前",
      lastSeq: 12,
      stateVersion: 1,
      createdAt: "2026-12-05T10:00:00Z",
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/sessions/s1/checkpoints");
    expect(init).toMatchObject({
      method: "POST",
      headers: { "X-PA-Token": "tk", "Content-Type": "application/json" },
    });
    expect(JSON.parse(String(init?.body))).toEqual({ label: "发布前" });
  });

  it("reports a rejected label without throwing", async () => {
    stubFetch(() => json({ error: "invalid" }, 400));
    const result = await createCheckpoint(conn, "s1", " ");
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("检查点创建失败（标签无效）");
  });

  it("reports a malformed success response instead of an empty checkpoint", async () => {
    stubFetch(() => json({ checkpoint: null }));
    const result = await createCheckpoint(conn, "s1", "发布前");
    expect(result.data).toBeUndefined();
    expect(result.error).toContain("检查点创建失败");
  });
});

describe("checkpoint restore", () => {
  it("POSTs to the restore endpoint and returns the restored flag", async () => {
    const mock = stubFetch(() => json({ restored: true }));

    const result = await restoreCheckpoint(conn, "s1", "c1");
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({ restored: true });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/sessions/s1/checkpoints/c1/restore");
    expect(init).toMatchObject({ method: "POST", headers: { "X-PA-Token": "tk" } });
  });

  it("encodes checkpoint ids and reports a missing checkpoint", async () => {
    const mock = stubFetch(() => json({ error: "not_found" }, 404));
    const result = await restoreCheckpoint(conn, "s1", "c/1");
    expect(String(mock.mock.calls[0][0])).toBe(
      "http://127.0.0.1:8765/api/sessions/s1/checkpoints/c%2F1/restore",
    );
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("检查点恢复失败（检查点不存在）");
  });
});

describe("diagnostics fetching", () => {
  it("requests /api/diagnostics with the token and normalizes mixed checks", async () => {
    const mock = stubFetch(() =>
      json({
        ok: false,
        generatedAt: "2026-12-05T12:00:00Z",
        checks: [
          { id: " config ", status: "ok", summary: "配置可读", detail: "" },
          { id: "mcp", status: "warn", summary: "一个 server 离线", detail: "github: 连接超时" },
          { id: "daemon", status: "error", summary: "daemon 无响应" },
          { id: "unknown", status: "weird", summary: "未知状态" },
          { id: "", status: "ok", summary: "缺少 id" },
          null,
        ],
      }),
    );

    const result = await fetchDiagnostics(conn);
    expect(result.error).toBeUndefined();
    expect(result.data).toEqual({
      ok: false,
      generatedAt: "2026-12-05T12:00:00Z",
      checks: [
        { id: "config", status: "ok", summary: "配置可读" },
        { id: "mcp", status: "warn", summary: "一个 server 离线", detail: "github: 连接超时" },
        { id: "daemon", status: "error", summary: "daemon 无响应" },
        { id: "unknown", status: "warn", summary: "未知状态" },
      ],
    });

    const [url, init] = mock.mock.calls[0];
    expect(String(url)).toBe("http://127.0.0.1:8765/api/diagnostics");
    expect(init).toMatchObject({ method: "GET", headers: { "X-PA-Token": "tk" } });
  });

  it("reports a non-blocking error when diagnostics cannot be read", async () => {
    stubFetch(() => json({ error: "boom" }, 500));
    const result = await fetchDiagnostics(conn);
    expect(result.data).toBeUndefined();
    expect(result.error).toBe("诊断获取失败（HTTP 500）");
  });

  it("treats a missing checks list as empty and derives overall ok", () => {
    expect(normalizeDiagnostics(null)).toEqual({ ok: true, checks: [], generatedAt: "" });
    expect(normalizeDiagnostics({ checks: [] })).toEqual({ ok: true, checks: [], generatedAt: "" });
  });

  it("derives an overall status with error over warn and ok=false as error", () => {
    const check = (status: "ok" | "warn" | "error") => ({ id: status, status, summary: "" });
    expect(diagnosticsOverallStatus({ ok: true, checks: [check("ok")], generatedAt: "" })).toBe("ok");
    expect(diagnosticsOverallStatus({ ok: true, checks: [check("warn")], generatedAt: "" })).toBe("warn");
    expect(
      diagnosticsOverallStatus({ ok: false, checks: [check("warn"), check("error")], generatedAt: "" }),
    ).toBe("error");
    expect(diagnosticsOverallStatus({ ok: false, checks: [], generatedAt: "" })).toBe("error");
  });
});

describe("slash command execution", () => {
  it("sends the current sessionId with the command text", async () => {
    const mock = stubFetch(() => json({ output: "ok" }));
    const result = await runCommand(conn, "/model x", "s-1");
    expect(result.data).toBe("ok");
    const init = mock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(String(init.body))).toEqual({ text: "/model x", sessionId: "s-1" });
  });
});

describe("notification center API", () => {
  it("normalizes camelCase and snake_case rows with unread count", () => {
    const payload = normalizeNotifications({
      notifications: [
        { id: " n1 ", createdAt: 10, title: "标题", body: "正文", source: "schedule", sessionId: "s1", read: false },
        { id: "n2", created_at: 5, title: 123, body: null, source: null, session_id: "s2", read: true },
        { title: "no id" },
      ],
      unreadCount: 7,
    });
    expect(payload.unreadCount).toBe(7);
    expect(payload.notifications).toEqual([
      { id: "n1", createdAt: 10, title: "标题", body: "正文", source: "schedule", sessionId: "s1", read: false },
      { id: "n2", createdAt: 5, title: "", body: "", source: "", sessionId: "s2", read: true },
    ]);
    expect(normalizeNotifications({ notifications: [{ id: "a", read: false }, { id: "b", read: true }] }).unreadCount).toBe(1);
    expect(normalizeNotifications(null)).toEqual({ notifications: [], unreadCount: 0 });
  });

  it("builds GET query for unread and limit and posts read/read-all", async () => {
    const mock = stubFetch((url) => {
      if (url.includes("/api/notifications?")) return json({ notifications: [], unreadCount: 0 });
      if (url.includes("/read-all")) return json({ ok: true, updated: 3 });
      return json({ ok: true, id: "n 1" });
    });
    await fetchNotifications(conn, { unread: true, limit: 5 });
    const firstUrl = String(mock.mock.calls[0][0]);
    expect(firstUrl).toContain("unread=1");
    expect(firstUrl).toContain("limit=5");

    const read = await markNotificationRead(conn, "n 1");
    expect(read.data).toBe("n 1");
    const readInit = mock.mock.calls[1][1] as RequestInit;
    expect(readInit.method).toBe("POST");
    expect(String(mock.mock.calls[1][0])).toContain("/api/notifications/n%201/read");

    const all = await markAllNotificationsRead(conn);
    expect(all.data).toBe(3);
    expect((mock.mock.calls[2][1] as RequestInit).method).toBe("POST");
  });
});

describe("F10 usage panel", () => {
  it("normalizes snake_case usage with limits, ratios and model rows", () => {
    const payload = normalizeUsage({
      date: "2026-12-18",
      month: "2026-12",
      daily_used: 800,
      daily_limit: 1000,
      monthly_used: 900,
      monthly_limit: null,
      models: [
        { model: "model-b", daily_used: 200, monthly_used: 300 },
        { model: "model-a", daily_used: 600, monthly_used: 600 },
        { model: "", daily_used: 1, monthly_used: 1 },
      ],
    });
    expect(payload.date).toBe("2026-12-18");
    expect(payload.month).toBe("2026-12");
    expect(payload.dailyUsed).toBe(800);
    expect(payload.dailyLimit).toBe(1000);
    expect(payload.monthlyUsed).toBe(900);
    expect(payload.monthlyLimit).toBeNull();
    expect(payload.dailyRatio).toBeCloseTo(0.8);
    expect(payload.monthlyRatio).toBeNull();
    expect(payload.models).toEqual([
      { model: "model-a", dailyUsed: 600, monthlyUsed: 600 },
      { model: "model-b", dailyUsed: 200, monthlyUsed: 300 },
    ]);
  });

  it("fetches GET /api/usage with the token header", async () => {
    const mock = stubFetch(() =>
      json({
        date: "2026-12-18",
        month: "2026-12",
        dailyUsed: 10,
        dailyLimit: null,
        monthlyUsed: 20,
        monthlyLimit: null,
        models: [],
      }),
    );
    const result = await fetchUsage(conn);
    expect(result.data?.dailyUsed).toBe(10);
    const url = String(mock.mock.calls[0][0]);
    expect(url).toContain("/api/usage");
    const init = mock.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>)["X-PA-Token"]).toBe("tk");
  });
});

describe("F5 rule proposal API", () => {
  it("normalizes proposals and fetches with token", async () => {
    const mock = stubFetch(() =>
      json({
        proposals: [
          {
            id: "rule_001",
            rule: "归档放 E 盘",
            scope: "project",
            quote: "以后归档放 E 盘",
            created_at: "t",
          },
          { id: "rule_002", rule: "别用表格", scope: "user" },
          { id: "", rule: "丢弃", scope: "project" },
          { id: "rule_003", rule: "  ", scope: "project" },
        ],
      }),
    );
    const result = await fetchRuleProposals(conn);
    expect(result.data?.proposals).toEqual([
      {
        id: "rule_001",
        rule: "归档放 E 盘",
        scope: "project",
        quote: "以后归档放 E 盘",
        created_at: "t",
      },
      { id: "rule_002", rule: "别用表格", scope: "user", quote: "", created_at: "" },
    ]);
    expect(String(mock.mock.calls[0][0])).toContain("/api/rule-proposals");
    expect((mock.mock.calls[0][1]?.headers as Record<string, string>)["X-PA-Token"]).toBe("tk");
  });

  it("saves and dismisses proposals via POST", async () => {
    const mock = stubFetch((url) => {
      if (String(url).endsWith("/save")) {
        return json({
          ok: true,
          proposal: { id: "rule_001", rule: "归档放 E 盘", scope: "project", path: "E:/AGENTS.md" },
        });
      }
      return json({ ok: true, dismissed: "rule_001" });
    });
    const saved = await saveRuleProposal(conn, "rule_001");
    expect(saved.data).toMatchObject({ ok: true, id: "rule_001", path: "E:/AGENTS.md" });
    expect(mock.mock.calls[0][1]?.method).toBe("POST");
    expect(String(mock.mock.calls[0][0])).toContain("/api/rule-proposals/rule_001/save");

    const dismissed = await dismissRuleProposal(conn, "rule_001");
    expect(dismissed.data).toMatchObject({ ok: true, id: "rule_001" });
    expect(mock.mock.calls[1][1]?.method).toBe("POST");
    expect(String(mock.mock.calls[1][0])).toContain("/api/rule-proposals/rule_001/dismiss");
  });
});

describe("skill install ops (F4)", () => {
  it("normalizes install preview payload with camelCase and snake_case fields", () => {
    const preview = normalizeSkillInstallPreview({
      token: "tok",
      name: "demo",
      description: "演示",
      source: "D:/fixtures/demo",
      sourceKind: "local",
      ref: "",
      sha256: "a".repeat(64),
      total_size: 40,
      files: [{ path: "SKILL.md", size: 30 }, { path: "notes.txt", size: "10" }, { size: 1 }],
      skill_md: "---\nname: demo\n---\n正文",
      overwrite: true,
      diff: "修改 SKILL.md",
      capabilities: ["persist"],
      thirdParty: true,
    });
    expect(preview.token).toBe("tok");
    expect(preview.totalSize).toBe(40);
    expect(preview.files).toEqual([
      { path: "SKILL.md", size: 30 },
      { path: "notes.txt", size: 10 },
    ]);
    expect(preview.skillMd).toContain("正文");
    expect(preview.overwrite).toBe(true);
    expect(preview.diff).toContain("修改");
    expect(preview.capabilities).toEqual(["persist"]);
    expect(preview.thirdParty).toBe(true);
  });

  it("previews and confirms an install with explicit user confirmation", async () => {
    const mock = stubFetch((url) => {
      if (String(url).endsWith("/api/skills/install")) {
        return json({ token: "tok", name: "demo", files: [], skillMd: "" });
      }
      return json({ ok: true, name: "demo", path: "D:/skills/demo", overwritten: false });
    });
    const shown = await previewSkillInstall(conn, "D:/fixtures/demo");
    expect(shown.data?.token).toBe("tok");
    expect(mock.mock.calls[0][1]?.method).toBe("POST");
    expect(String(mock.mock.calls[0][1]?.body)).toContain("D:/fixtures/demo");

    const confirmed = await confirmSkillInstall(conn, "tok");
    expect(confirmed.data).toMatchObject({ ok: true, name: "demo" });
    expect(String(mock.mock.calls[1][0])).toContain("/api/skills/install/confirm");
    expect(String(mock.mock.calls[1][1]?.body)).toContain("tok");
  });
});
