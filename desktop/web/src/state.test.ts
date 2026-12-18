import { describe, expect, it } from "vitest";
import {
  hasSuccessfulSideEffect,
  initialState,
  isSideEffectingTool,
  reducer,
  retrySideEffectRisk,
  type AppState,
  type Block,
} from "./state";
import type { EventName } from "./protocol";

const snap = (sessionId: string, lastSeq: number, approvals: string[] = []) => ({
  type: "snapshot" as const,
  msg: {
    type: "snapshot" as const,
    sessionId,
    stateVersion: 1,
    lastSeq,
    isStreaming: false,
    pendingApprovals: approvals.map((id) => ({ id, tool: "run_shell", params: {} })),
  },
});

describe("snapshot handling", () => {
  it("preserves resolving decisions when the snapshot repeats the approval", () => {
    let state = reducer(initialState(), snap("s1", 0, ["a1"]));
    state = reducer(state, { type: "approval-decided", sessionId: "s1", id: "a1", decision: "deny" });
    state = reducer(state, snap("s1", 0, ["a1"]));
    const item = state.sessions[0].pendingApprovals.find((a) => a.id === "a1");
    expect(item?.status).toBe("resolving");
    expect(item?.decision).toBe("deny");
  });

  it("resets the cursor and transcript when the server seq goes backwards", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "event",
      sessionId: "s1",
      msg: {
        type: "event",
        seq: 9,
        turnId: "t1",
        sessionId: "s1",
        name: "assistant.delta",
        ts: 0,
        data: { text: "旧内容" },
      },
    });
    expect(state.sessions[0].lastSeq).toBe(9);
    state = reducer(state, snap("s1", 2));
    expect(state.sessions[0].lastSeq).toBe(2);
    expect(state.sessions[0].blocks).toHaveLength(0);
  });
});

const event = (seq: number, name: EventName, data: Record<string, unknown> = {}) => ({
  type: "event" as const,
  sessionId: "s1",
  msg: {
    type: "event" as const,
    seq,
    turnId: "t1",
    sessionId: "s1",
    name,
    ts: 0,
    data,
  },
});

function assistantTools(state: AppState) {
  const block = state.sessions[0].blocks.find((b) => b.kind === "assistant");
  if (!block || block.kind !== "assistant") throw new Error("缺少 assistant block");
  return block.tools;
}

describe("tool call correlation", () => {
  it("creates two cards for same-name calls and matches ends by callId", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "tool.start", { name: "run_shell", callId: "call-a", params: { command: "a" } }),
    );
    state = reducer(
      state,
      event(2, "tool.start", { name: "run_shell", callId: "call-b", params: { command: "b" } }),
    );
    state = reducer(
      state,
      event(3, "tool.end", { name: "run_shell", callId: "call-b", result: "B done" }),
    );
    state = reducer(
      state,
      event(4, "tool.end", { name: "run_shell", callId: "call-a", error: "A failed" }),
    );

    const tools = assistantTools(state);
    expect(tools).toHaveLength(2);
    expect(tools.find((t) => t.callId === "call-a")).toMatchObject({
      status: "error",
      error: "A failed",
      params: { command: "a" },
    });
    expect(tools.find((t) => t.callId === "call-b")).toMatchObject({
      status: "success",
      result: "B done",
      params: { command: "b" },
    });
  });

  it("leaves the other same-name call running when one finishes first", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, event(1, "tool.start", { name: "read_file", callId: "r1" }));
    state = reducer(state, event(2, "tool.start", { name: "read_file", callId: "r2" }));
    state = reducer(state, event(3, "tool.end", { name: "read_file", callId: "r1", result: "ok" }));

    const tools = assistantTools(state);
    expect(tools).toHaveLength(2);
    expect(tools.find((t) => t.callId === "r1")?.status).toBe("success");
    expect(tools.find((t) => t.callId === "r2")?.status).toBe("running");
  });

  it("keeps structured failure evidence instead of dropping it", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "tool.start", { name: "run_shell", callId: "c1", params: { command: "sleep" } }),
    );
    state = reducer(
      state,
      event(2, "tool.end", {
        name: "run_shell",
        callId: "c1",
        ok: false,
        error: "命令超时（>1 秒）已终止",
        result: {
          ok: false,
          message: "命令超时（>1 秒）已终止",
          data: {
            exit_code: 124,
            timed_out: true,
            error_code: "timeout",
            retryable: true,
            cwd: "C:\\tmp",
            side_effect_state: "unknown",
          },
        },
      }),
    );

    const card = assistantTools(state).find((t) => t.callId === "c1");
    expect(card).toMatchObject({
      status: "error",
      error: "命令超时（>1 秒）已终止",
      errorData: {
        exit_code: 124,
        timed_out: true,
        error_code: "timeout",
        retryable: true,
        cwd: "C:\\tmp",
        side_effect_state: "unknown",
      },
    });
    expect(card?.result).toBeUndefined();
  });

  it("preserves handler-exception evidence and exposes the retry risk", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "tool.start", { name: "write_file", callId: "c2", params: { path: "x" } }),
    );
    state = reducer(
      state,
      event(2, "tool.end", {
        name: "write_file",
        callId: "c2",
        ok: false,
        error: "工具执行失败：磁盘写入中断",
        result: {
          ok: false,
          message: "工具执行失败：磁盘写入中断",
          data: {
            error_code: "handler_exception",
            retryable: false,
            side_effect_state: "unknown",
          },
        },
      }),
    );

    const card = assistantTools(state).find((t) => t.callId === "c2");
    expect(card).toMatchObject({
      status: "error",
      errorData: {
        error_code: "handler_exception",
        retryable: false,
        side_effect_state: "unknown",
      },
    });

    const block = state.sessions[0].blocks.find((b) => b.kind === "assistant");
    expect(block && retrySideEffectRisk(block)).toBe("unknown");
  });
});

describe("session summary apply", () => {
  it("merges a PATCH response into session info and clears local draft flag", () => {
    let state = reducer(initialState(), { type: "new-session", sessionId: "s1" });
    expect(state.sessions[0].local).toBe(true);

    state = reducer(state, {
      type: "session-summary",
      sessionId: "s1",
      summary: {
        id: "s1",
        model: "workbuddy/deepseek-v4.1-flash",
        permissionMode: "auto",
        mode: "plan",
        stateVersion: 4,
      },
    });

    expect(state.sessions[0].info).toMatchObject({
      model: "workbuddy/deepseek-v4.1-flash",
      permissionMode: "auto",
      mode: "plan",
      stateVersion: 4,
    });
    expect(state.sessions[0].local).toBe(false);
  });
});

describe("usage event", () => {
  const usageOf = (state: AppState) => {
    const block = state.sessions[0].blocks.find((b) => b.kind === "assistant");
    if (!block || block.kind !== "assistant") throw new Error("缺少 assistant block");
    return block.usage;
  };

  it("keeps existing fields and parses camelCase extended fields", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "usage", {
        input: 120,
        output: 30,
        total: 150,
        cost: 0.0042,
        requests: 2,
        cacheRead: 40,
        cacheWrite: 10,
        errors: 1,
      }),
    );

    expect(usageOf(state)).toMatchObject({
      inputTokens: 120,
      outputTokens: 30,
      totalTokens: 150,
      cost: 0.0042,
      requests: 2,
      cacheRead: 40,
      cacheWrite: 10,
      errors: 1,
    });
  });

  it("accepts snake_case cache fields and ignores non-numeric values", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "usage", {
        input: "100",
        output: 20,
        total: 120,
        cache_read: 15,
        cache_write: 5,
        requests: null,
        errors: "3",
      }),
    );

    const usage = usageOf(state);
    expect(usage?.inputTokens).toBeUndefined();
    expect(usage?.outputTokens).toBe(20);
    expect(usage?.totalTokens).toBe(120);
    expect(usage?.cacheRead).toBe(15);
    expect(usage?.cacheWrite).toBe(5);
    expect(usage?.requests).toBeUndefined();
    expect(usage?.errors).toBeUndefined();
    expect(usage?.cost).toBeUndefined();
  });
});
describe("retry side-effect guard", () => {
  const assistantWith = (
    name: string,
    status: "pending" | "running" | "success" | "error",
    errorData?: Record<string, unknown>,
  ): Block => ({
    kind: "assistant",
    text: "done",
    reasoning: "",
    streaming: false,
    tools: [{ key: "tool-1", name, status, params: {}, errorData }],
  });

  it("treats mutating tools and MCP tools as side effects", () => {
    for (const name of [
      "run_shell",
      "write_file",
      "edit_file",
      "run_in_background",
      "download_url",
      "add_todo",
      "complete_todo",
      "mcp__filesystem__write_file",
    ]) {
      expect(isSideEffectingTool(name)).toBe(true);
    }
    expect(isSideEffectingTool("read_file")).toBe(false);
    expect(isSideEffectingTool("web_search")).toBe(false);
    expect(isSideEffectingTool("list_todos")).toBe(false);
  });

  it("blocks retry only after a side-effecting tool succeeded", () => {
    expect(hasSuccessfulSideEffect(assistantWith("run_shell", "success"))).toBe(true);
    expect(hasSuccessfulSideEffect(assistantWith("mcp__github__create_issue", "success"))).toBe(
      true,
    );
    expect(hasSuccessfulSideEffect(assistantWith("run_shell", "error"))).toBe(false);
    expect(hasSuccessfulSideEffect(assistantWith("write_file", "running"))).toBe(false);
    expect(hasSuccessfulSideEffect(assistantWith("read_file", "success"))).toBe(false);
    expect(hasSuccessfulSideEffect({ kind: "user", text: "hi" })).toBe(false);
  });

  it("blocks retry when a side-effecting timeout left the outcome unknown", () => {
    const timedOut = assistantWith("run_shell", "error", {
      exit_code: 124,
      timed_out: true,
      error_code: "timeout",
      retryable: true,
      side_effect_state: "unknown",
    });
    expect(hasSuccessfulSideEffect(timedOut)).toBe(true);
    expect(retrySideEffectRisk(timedOut)).toBe("unknown");
    expect(retrySideEffectRisk(assistantWith("run_shell", "error"))).toBeUndefined();
  });

  it("blocks retry after todo writes succeed", () => {
    expect(hasSuccessfulSideEffect(assistantWith("add_todo", "success"))).toBe(true);
    expect(hasSuccessfulSideEffect(assistantWith("complete_todo", "success"))).toBe(true);
    expect(hasSuccessfulSideEffect(assistantWith("list_todos", "success"))).toBe(false);
  });

  it("treats local browser actions and patch application as side effects", () => {
    for (const name of ["browser_open", "browser_click", "browser_fill", "apply_patch", "write_office_document"]) {
      expect(isSideEffectingTool(name)).toBe(true);
      expect(hasSuccessfulSideEffect(assistantWith(name, "success"))).toBe(true);
    }
    expect(isSideEffectingTool("browser_read")).toBe(false);
    expect(isSideEffectingTool("propose_patch")).toBe(false);
  });

  it("blocks retry when a mutating handler exception left the outcome unknown", () => {
    const failed = assistantWith("write_file", "error", {
      error_code: "handler_exception",
      retryable: false,
      side_effect_state: "unknown",
    });
    expect(retrySideEffectRisk(failed)).toBe("unknown");
    expect(hasSuccessfulSideEffect(failed)).toBe(true);
  });

  it("blocks retry when a mutating ordinary failure reports unknown state", () => {
    const failed = assistantWith("write_file", "error", {
      error_code: "tool_error",
      retryable: false,
      side_effect_state: "unknown",
    });
    expect(retrySideEffectRisk(failed)).toBe("unknown");
    expect(hasSuccessfulSideEffect(failed)).toBe(true);
  });

  it("allows retry after a read-only ordinary failure without unknown state", () => {
    const failed = assistantWith("read_file", "error", { error_code: "io_error" });
    expect(retrySideEffectRisk(failed)).toBeUndefined();
    expect(hasSuccessfulSideEffect(failed)).toBe(false);
  });

  it("allows retry after a read-only handler exception", () => {
    const failed = assistantWith("read_file", "error", {
      error_code: "handler_exception",
      retryable: false,
      side_effect_state: "none",
    });
    expect(retrySideEffectRisk(failed)).toBeUndefined();
    expect(hasSuccessfulSideEffect(failed)).toBe(false);
  });

  it("blocks retry when an MCP call timed out with unknown state", () => {
    const failed = assistantWith("mcp__remote__write_file", "error", {
      error_code: "mcp_timeout",
      retryable: false,
      side_effect_state: "unknown",
    });
    expect(retrySideEffectRisk(failed)).toBe("unknown");
    expect(hasSuccessfulSideEffect(failed)).toBe(true);
  });

  it("does not treat unknown state on a read-only tool as a retry risk", () => {
    const readOnly = assistantWith("read_file", "error", {
      side_effect_state: "unknown",
      error_code: "timeout",
    });
    expect(retrySideEffectRisk(readOnly)).toBeUndefined();
    expect(hasSuccessfulSideEffect(readOnly)).toBe(false);
  });

  it("prefers success over unknown when a block has both", () => {
    const block: Block = {
      kind: "assistant",
      text: "done",
      reasoning: "",
      streaming: false,
      tools: [
        {
          key: "a",
          name: "run_shell",
          status: "error",
          params: {},
          errorData: { side_effect_state: "unknown" },
        },
        { key: "b", name: "write_file", status: "success", params: {} },
      ],
    };
    expect(retrySideEffectRisk(block)).toBe("success");
  });
});

describe("approval preview", () => {
  const preview = {
    kind: "apply_patch",
    fileCount: 1,
    additions: 1,
    deletions: 1,
    hunks: 1,
    files: [
      {
        path: "a.py",
        hunks: 1,
        additions: 1,
        deletions: 1,
        beforeSha256: "a".repeat(64),
        afterSha256: "b".repeat(64),
      },
    ],
    diff: "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
    diffTruncated: false,
  };

  it("stores the normalized preview from approval.request", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "approval.request", {
        id: "a1",
        tool: "apply_patch",
        params: { patch: "raw patch text" },
        preview,
      }),
    );
    const item = state.sessions[0].pendingApprovals.find((a) => a.id === "a1");
    expect(item?.preview).toEqual(preview);
  });

  it("keeps the preview in snapshot pending approvals", () => {
    const state = reducer(initialState(), {
      type: "snapshot",
      msg: {
        type: "snapshot",
        sessionId: "s1",
        stateVersion: 1,
        lastSeq: 0,
        isStreaming: false,
        pendingApprovals: [
          {
            id: "a1",
            tool: "apply_patch",
            params: { patch: "raw patch text" },
            preview,
          },
        ],
      },
    });
    expect(state.sessions[0].pendingApprovals[0].preview).toEqual(preview);
  });

  it("drops a malformed preview so the UI can fall back to params", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "approval.request", {
        id: "a1",
        tool: "apply_patch",
        params: { patch: "raw patch text" },
        preview: { kind: "apply_patch", diff: "x" },
      }),
    );
    const item = state.sessions[0].pendingApprovals.find((a) => a.id === "a1");
    expect(item?.preview).toBeUndefined();
    expect(item?.params).toEqual({ patch: "raw patch text" });
  });
});

describe("context event", () => {
  it("stores estimated context categories and clamps unknown window", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "context", {
        estimated: true,
        totalEstimated: 120,
        contextWindow: null,
        categories: { system: 80, messages: 30, tools: 10, skills: 0, free: null },
        messageCount: 3,
        toolCount: 14,
      }),
    );
    expect(state.context).toEqual({
      estimated: true,
      totalEstimated: 120,
      contextWindow: null,
      categories: { system: 80, messages: 30, tools: 10, skills: 0, free: null },
      messageCount: 3,
      toolCount: 14,
    });
  });
});

describe("rejected receipt scope", () => {
  const sessionEvent = (
    sessionId: string,
    seq: number,
    name: EventName,
    data: Record<string, unknown> = {},
  ) => ({
    type: "event" as const,
    sessionId,
    msg: {
      type: "event" as const,
      seq,
      turnId: `t-${sessionId}`,
      sessionId,
      name,
      ts: 0,
      data,
    },
  });

  const running = (sessionId: string, requestId: string): AppState => {
    let state = reducer(initialState(), snap(sessionId, 0));
    state = reducer(state, { type: "local-user", sessionId, text: "prompt", requestId });
    state = reducer(
      state,
      sessionEvent(sessionId, 1, "turn.start", { text: "prompt", requestId }),
    );
    state = reducer(state, sessionEvent(sessionId, 2, "assistant.delta", { text: "working" }));
    return state;
  };

  const rejected = (sessionId: string | undefined, requestId: string) => ({
    type: "receipt" as const,
    msg: {
      type: "receipt" as const,
      requestId,
      status: "rejected" as const,
      sessionId,
      message: "rejected",
    },
  });

  const streamingBlock = (state: AppState, sessionId: string) => {
    const blocks = state.sessions.find((s) => s.info.id === sessionId)?.blocks;
    const block = blocks?.[blocks.length - 1];
    return block?.kind === "assistant" ? block.streaming : undefined;
  };

  it("keeps an unrelated rejected receipt from clearing an active turn", () => {
    let state = running("s1", "req-1");
    state = reducer(state, rejected("s1", "req-other"));

    const s1 = state.sessions.find((s) => s.info.id === "s1")!;
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBe("req-1");
    expect(streamingBlock(state, "s1")).toBe(true);
  });

  it("does not kill the running turn when a new prompt is rejected as busy", () => {
    let state = running("s1", "req-1");
    state = reducer(state, rejected("s1", "req-2"));

    const s1 = state.sessions.find((s) => s.info.id === "s1")!;
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBe("req-1");
    expect(streamingBlock(state, "s1")).toBe(true);
  });

  it("clears streaming when the first prompt is rejected before turn.start", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "prompt",
      requestId: "req-1",
    });
    state = reducer(state, rejected("s1", "req-1"));

    const s1 = state.sessions.find((s) => s.info.id === "s1")!;
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
  });

  it("keeps session A untouched when it receives session B's rejection", () => {
    let state = running("s1", "req-1");
    state = reducer(state, snap("s2", 0));
    // 同一个 requestId 也可能出现在另一个会话；路由必须靠 sessionId。
    state = reducer(state, rejected("s2", "req-1"));

    const s1 = state.sessions.find((s) => s.info.id === "s1")!;
    const s2 = state.sessions.find((s) => s.info.id === "s2")!;
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBe("req-1");
    expect(streamingBlock(state, "s1")).toBe(true);
    expect(s2.isStreaming).toBe(false);
  });

  it("keeps R1 streaming when Busy rejects R2 after abort-intent", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    expect(state.sessions[0].activeRequestId).toBe("req-1");
    expect(state.sessions[0].abortSentFor).toBe("req-1");

    state = reducer(state, rejected("s1", "req-2"));

    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBe("req-1");
    expect(s1.abortSentFor).toBe("req-1");
    expect(streamingBlock(state, "s1")).toBe(true);
  });

  it("closes an aborted R1 only on its turn.end", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    state = reducer(state, rejected("s1", "req-2"));
    expect(state.sessions[0].isStreaming).toBe(true);

    state = reducer(state, sessionEvent("s1", 3, "turn.end", { status: "cancelled" }));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();
  });

  it("does not clear an aborted R1 on R2 rejection and clears on R1 error", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    state = reducer(state, rejected("s1", "req-2"));
    expect(state.sessions[0].isStreaming).toBe(true);

    state = reducer(state, sessionEvent("s1", 3, "error", { message: "R1 ended with error" }));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();
  });

  it("isolates aborted sessions from another session's rejection", () => {
    let state = running("s1", "req-1");
    state = reducer(state, snap("s2", 0));
    state = reducer(state, { type: "local-user", sessionId: "s2", text: "b", requestId: "req-2" });
    state = reducer(state, sessionEvent("s2", 1, "turn.start", { text: "b", requestId: "req-2" }));
    state = reducer(state, sessionEvent("s2", 2, "assistant.delta", { text: "b working" }));
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    state = reducer(state, rejected("s2", "req-2"));

    const s1 = state.sessions.find((s) => s.info.id === "s1")!;
    const s2 = state.sessions.find((s) => s.info.id === "s2")!;
    expect(s1.isStreaming).toBe(true);
    expect(s1.abortSentFor).toBe("req-1");
    // B itself has no abort for req-2; its own live match may close normally.
    expect(s2.isStreaming).toBe(false);

    // Opposite direction: start B again, abort B, then reject A's requestId.
    state = reducer(state, sessionEvent("s2", 3, "turn.start", { text: "b2", requestId: "req-2b" }));
    state = reducer(state, { type: "abort-intent", sessionId: "s2" });
    state = reducer(state, rejected("s1", "req-1"));
    const b = state.sessions.find((s) => s.info.id === "s2")!;
    expect(b.isStreaming).toBe(true);
    expect(b.abortSentFor).toBe("req-2b");
  });

  it("marks the rejected optimistic user block as never sent", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "first prompt",
      requestId: "req-1",
    });
    state = reducer(state, rejected("s1", "req-1"));

    const user = state.sessions[0].blocks.find((b) => b.kind === "user");
    expect(user?.kind).toBe("user");
    expect(user?.kind === "user" ? user.rejected : false).toBe(true);
    expect(user?.kind === "user" ? user.turnId : undefined).toBeUndefined();
    expect(state.sessions[0].isStreaming).toBe(false);
  });

  it("clears abortSentFor on server reset so a rejected new prompt does not stick", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    expect(state.sessions[0].abortSentFor).toBe("req-1");

    state = reducer(state, snap("s1", 0));
    let s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();

    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "new prompt",
      requestId: "req-9",
    });
    state = reducer(state, rejected("s1", "req-9"));
    s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.abortSentFor).toBeUndefined();
    expect(s1.activeRequestId).toBeUndefined();
  });

  it("starts a fresh turn after server reset with a clean abort marker", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    state = reducer(state, snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "new prompt",
      requestId: "req-9",
    });
    state = reducer(state, sessionEvent("s1", 1, "turn.start", { text: "new prompt", requestId: "req-9" }));

    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBe("req-9");
    expect(s1.abortSentFor).toBeUndefined();
    // 新回合可再次停止：active 存在且 abort 不匹配。
    expect(Boolean(s1.activeRequestId && s1.abortSentFor !== s1.activeRequestId)).toBe(true);
  });

  it("clears requestId and abort marker on an idle snapshot as well", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    // Same lastSeq (not a reset) but server says no active turn.
    state = reducer(state, snap("s1", 2));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();
  });
});

describe("receipt lifecycle", () => {
  it("drops the completed request receipt on turn.end", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "receipt",
      msg: { type: "receipt", requestId: "req-1", status: "accepted", sessionId: "s1" },
    });
    state = reducer(state, event(1, "turn.start", { text: "hi", requestId: "req-1" }));
    state = reducer(state, event(2, "turn.end", { status: "done" }));
    expect(state.receipts["req-1"]).toBeUndefined();
  });

  it("caps retained receipts while preserving the newest", () => {
    let state = reducer(initialState(), snap("s1", 0));
    for (let index = 0; index < 105; index += 1) {
      state = reducer(state, {
        type: "receipt",
        msg: {
          type: "receipt",
          requestId: `req-${index}`,
          status: "accepted",
          sessionId: "s1",
        },
      });
    }
    expect(Object.keys(state.receipts)).toHaveLength(100);
    expect(state.receipts["req-104"]).toBe("accepted");
    expect(state.receipts["req-4"]).toBeUndefined();
  });
});

describe("three-state pairing audit", () => {
  it("does not retain a previous activeRequestId on a turn.start without requestId", () => {
    const eventNoRequest = (seq: number) => ({
      type: "event" as const,
      sessionId: "s1",
      msg: {
        type: "event" as const,
        seq,
        turnId: "t1",
        sessionId: "s1",
        name: "turn.start" as const,
        ts: 0,
        data: { text: "no id" },
      },
    });
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "one", requestId: "req-1" });
    state = reducer(state, {
      type: "event",
      sessionId: "s1",
      msg: {
        type: "event",
        seq: 1,
        turnId: "t1",
        sessionId: "s1",
        name: "turn.start",
        ts: 0,
        data: { text: "one", requestId: "req-1" },
      },
    });
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    expect(state.sessions[0].abortSentFor).toBe("req-1");

    state = reducer(state, eventNoRequest(2));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();
  });
});

describe("turn.start claiming", () => {
  const start = (seq: number, turnId: string, data: Record<string, unknown>) => ({
    type: "event" as const,
    sessionId: "s1",
    msg: {
      type: "event" as const,
      seq,
      turnId,
      sessionId: "s1",
      name: "turn.start" as const,
      ts: 0,
      data,
    },
  });
  const userBlocks = (state: AppState) =>
    state.sessions[0].blocks.filter((b) => b.kind === "user");

  it("does not let a late old turn.start duplicate or claim another request", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "R1", requestId: "req-1" });
    state = reducer(state, start(1, "t1", { text: "R1", requestId: "req-1" }));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "R2", requestId: "req-2" });

    // Late/replayed R1 turn.start arrives after R2 was optimistically inserted.
    state = reducer(state, start(2, "t1", { text: "R1", requestId: "req-1" }));

    const users = userBlocks(state);
    expect(users).toHaveLength(2);
    expect(users[0].kind === "user" ? users[0].turnId : undefined).toBe("t1");
    expect(users[1].kind === "user" ? users[1].turnId : undefined).toBeUndefined();
    expect(users[1].kind === "user" ? users[1].requestId : undefined).toBe("req-2");
  });

  it("does not let a contended turn.start text-claim a same-text new turn", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "hi", requestId: "req-1" });
    state = reducer(state, start(1, "t1", { text: "hi", requestId: "req-1" }));
    state = reducer(state, {
      type: "event",
      sessionId: "s1",
      msg: {
        type: "event",
        seq: 2,
        turnId: "t1",
        sessionId: "s1",
        name: "turn.end",
        ts: 0,
        data: { status: "done" },
      },
    });
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "hi", requestId: "req-2" });
    // Late old turn.start with requestId req-1 and turnId t1 must not claim req-2.
    state = reducer(state, start(3, "t1", { text: "hi", requestId: "req-1" }));

    const users = userBlocks(state);
    expect(users).toHaveLength(2);
    expect(users[1].kind === "user" ? users[1].requestId : undefined).toBe("req-2");
    expect(users[1].kind === "user" ? users[1].turnId : undefined).toBeUndefined();
  });

  it("does not let an unknown requestId claim another request's block", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "hi", requestId: "req-2" });
    state = reducer(state, start(1, "t9", { text: "hi", requestId: "req-9" }));

    const users = userBlocks(state);
    // A real unknown turn gets its own block; req-2 remains unclaimed for its own turn.start.
    expect(users).toHaveLength(2);
    expect(users[0].kind === "user" ? users[0].requestId : undefined).toBe("req-2");
    expect(users[0].kind === "user" ? users[0].turnId : undefined).toBeUndefined();
    expect(users[1].kind === "user" ? users[1].turnId : undefined).toBe("t9");

    state = reducer(state, start(2, "t2", { text: "hi", requestId: "req-2" }));
    const after = userBlocks(state);
    expect(after).toHaveLength(2);
    expect(after[0].kind === "user" ? after[0].turnId : undefined).toBe("t2");
  });

  it("claims the optimistic block by requestId without changing block count", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "hello", requestId: "req-1" });
    state = reducer(state, start(1, "t1", { text: "hello", requestId: "req-1" }));

    const users = userBlocks(state);
    expect(users).toHaveLength(1);
    expect(users[0].kind === "user" ? users[0].turnId : undefined).toBe("t1");
    expect(users[0].kind === "user" ? users[0].rejected : undefined).toBe(false);
  });

  it("falls back to text claiming when the old daemon omits requestId", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "legacy", requestId: "req-1" });
    state = reducer(state, start(1, "t1", { text: "legacy" }));

    const users = userBlocks(state);
    expect(users).toHaveLength(1);
    expect(users[0].kind === "user" ? users[0].turnId : undefined).toBe("t1");
  });

  it("does not push a second block when the same turnId is replayed", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "hello", requestId: "req-1" });
    state = reducer(state, start(1, "t1", { text: "hello", requestId: "req-1" }));
    state = reducer(state, start(2, "t1", { text: "hello", requestId: "req-1" }));

    expect(userBlocks(state)).toHaveLength(1);
  });
});

describe("idle snapshot flicker", () => {
  const sessionEvent = (
    sessionId: string,
    seq: number,
    name: EventName,
    data: Record<string, unknown> = {},
  ) => ({
    type: "event" as const,
    sessionId,
    msg: {
      type: "event" as const,
      seq,
      turnId: `t-${sessionId}`,
      sessionId,
      name,
      ts: 0,
      data,
    },
  });

  const running = (sessionId: string, requestId: string): AppState => {
    let state = reducer(initialState(), snap(sessionId, 0));
    state = reducer(state, {
      type: "local-user",
      sessionId,
      text: "prompt",
      requestId,
    });
    state = reducer(
      state,
      sessionEvent(sessionId, 1, "turn.start", { text: "prompt", requestId }),
    );
    state = reducer(state, sessionEvent(sessionId, 2, "assistant.delta", { text: "working" }));
    return state;
  };

  it("keeps an unclaimed optimistic prompt streaming through an idle snapshot", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "first prompt",
      requestId: "req-1",
    });

    // Same lastSeq: this is the auto-subscribe idle snapshot, not a reset.
    state = reducer(state, snap("s1", 0));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(true);
    expect(s1.activeRequestId).toBeUndefined();

    state = reducer(state, sessionEvent("s1", 1, "turn.start", { text: "first prompt", requestId: "req-1" }));
    expect(state.sessions[0].isStreaming).toBe(true);
    expect(state.sessions[0].activeRequestId).toBe("req-1");
  });

  it("still clears an aborted turn on an idle snapshot", () => {
    let state = running("s1", "req-1");
    state = reducer(state, { type: "abort-intent", sessionId: "s1" });
    state = reducer(state, snap("s1", 2));
    const s1 = state.sessions[0];
    expect(s1.isStreaming).toBe(false);
    expect(s1.activeRequestId).toBeUndefined();
    expect(s1.abortSentFor).toBeUndefined();
  });

  it("accepts idle=false when there is no optimistic block", () => {
    let state = reducer(initialState(), snap("s1", 0));
    expect(state.sessions[0].isStreaming).toBe(false);
  });
});

describe("rejected optimistic idle snapshot", () => {
  it("does not revive a rejected prompt on an idle snapshot", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "rejected",
      requestId: "req-1",
    });
    state = reducer(state, {
      type: "receipt",
      msg: { type: "receipt", requestId: "req-1", status: "rejected", sessionId: "s1" },
    });
    expect(state.sessions[0].isStreaming).toBe(false);

    state = reducer(state, snap("s1", 0));
    expect(state.sessions[0].isStreaming).toBe(false);
  });

  it("keeps an accepted but unclaimed prompt streaming on an idle snapshot", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "accepted",
      requestId: "req-1",
    });
    state = reducer(state, {
      type: "receipt",
      msg: { type: "receipt", requestId: "req-1", status: "accepted", sessionId: "s1" },
    });
    state = reducer(state, snap("s1", 0));
    expect(state.sessions[0].isStreaming).toBe(true);
    expect(state.sessions[0].activeRequestId).toBeUndefined();
  });
});

describe("error before turn.start", () => {
  const sessionEvent = (
    sessionId: string,
    seq: number,
    name: EventName,
    data: Record<string, unknown> = {},
  ) => ({
    type: "event" as const,
    sessionId,
    msg: {
      type: "event" as const,
      seq,
      turnId: `t-${sessionId}`,
      sessionId,
      name,
      ts: 0,
      data,
    },
  });

  it("marks pre-turn.start optimistic blocks rejected so idle snapshots do not revive them", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "never accepted",
      requestId: "req-1",
    });
    state = reducer(state, sessionEvent("s1", 1, "error", { message: "publish failed" }));
    const user = state.sessions[0].blocks.find((b) => b.kind === "user");
    expect(user?.kind === "user" ? user.rejected : false).toBe(true);
    expect(state.sessions[0].isStreaming).toBe(false);

    state = reducer(state, snap("s1", 0));
    expect(state.sessions[0].isStreaming).toBe(false);
  });

  it("does not mark a claimed block rejected when error follows turn.start", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "accepted",
      requestId: "req-1",
    });
    state = reducer(
      state,
      sessionEvent("s1", 1, "turn.start", { text: "accepted", requestId: "req-1" }),
    );
    state = reducer(state, sessionEvent("s1", 2, "error", { message: "runtime error" }));
    const user = state.sessions[0].blocks.find((b) => b.kind === "user");
    expect(user?.kind === "user" ? user.rejected : true).toBe(false);
    expect(state.sessions[0].isStreaming).toBe(false);
  });
});

describe("failed turn binding", () => {
  const turnEvent = (
    seq: number,
    turnId: string,
    name: EventName,
    data: Record<string, unknown> = {},
  ) => ({
    type: "event" as const,
    sessionId: "s1",
    msg: {
      type: "event" as const,
      seq,
      turnId,
      sessionId: "s1",
      name,
      ts: 0,
      data,
    },
  });

  it("binds turn.end error to the failed round's original input and settings", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, {
      type: "local-user",
      sessionId: "s1",
      text: "这一轮的原始输入",
      requestId: "req-1",
      mode: "plan",
      permission: "readonly",
      model: "model-a",
    });
    state = reducer(
      state,
      turnEvent(1, "t1", "turn.start", {
        text: "这一轮的原始输入",
        requestId: "req-1",
        mode: "plan",
      }),
    );
    state = reducer(
      state,
      turnEvent(2, "t1", "turn.end", {
        status: "error",
        error_code: "model_timeout",
        message: "模型请求超时",
      }),
    );

    expect(state.sessions[0].failedTurn).toMatchObject({
      turnId: "t1",
      text: "这一轮的原始输入",
      code: "model_timeout",
      message: "模型请求超时",
      mode: "plan",
      permission: "readonly",
      model: "model-a",
    });
  });

  it("keeps only the latest failed round and clears it on success", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, turnEvent(1, "t1", "turn.start", { text: "第一轮", requestId: "req-1" }));
    state = reducer(
      state,
      turnEvent(2, "t1", "turn.end", { status: "error", error_code: "first", message: "一" }),
    );
    state = reducer(state, turnEvent(3, "t2", "turn.start", { text: "第二轮", requestId: "req-2" }));
    expect(state.sessions[0].failedTurn).toBeUndefined();
    state = reducer(
      state,
      turnEvent(4, "t2", "turn.end", { status: "error", error_code: "second", message: "二" }),
    );
    expect(state.sessions[0].failedTurn).toMatchObject({
      turnId: "t2",
      text: "第二轮",
      code: "second",
    });

    state = reducer(state, turnEvent(5, "t3", "turn.start", { text: "第三轮", requestId: "req-3" }));
    state = reducer(state, turnEvent(6, "t3", "turn.end", { status: "done", reply: "ok" }));
    expect(state.sessions[0].failedTurn).toBeUndefined();
  });

  it("clears the failed turn when the user sends a new message", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, turnEvent(1, "t1", "turn.start", { text: "失败轮", requestId: "req-1" }));
    state = reducer(
      state,
      turnEvent(2, "t1", "turn.end", { status: "error", error_code: "x", message: "x" }),
    );
    expect(state.sessions[0].failedTurn).toBeDefined();
    state = reducer(state, { type: "local-user", sessionId: "s1", text: "新消息", requestId: "req-2" });
    expect(state.sessions[0].failedTurn).toBeUndefined();
    expect(state.lastError).toBeUndefined();
  });
});

describe("C2 approval metadata and session taint state", () => {
  it("stores capabilities, taintSources and reason from approval.request and snapshot", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "approval.request", {
        id: "a-c2",
        tool: "write_file",
        params: { path: "a.txt" },
        capabilities: ["write_workspace"],
        taintSources: [{ tool: "mail_read", source: "mail:INBOX/uid=123" }],
        reason: "tainted",
      }),
    );
    const item = state.sessions[0].pendingApprovals.find((a) => a.id === "a-c2");
    expect(item?.capabilities).toEqual(["write_workspace"]);
    expect(item?.taintSources).toEqual([
      { tool: "mail_read", source: "mail:INBOX/uid=123" },
    ]);
    expect(item?.reason).toBe("tainted");

    const snapState = reducer(initialState(), {
      type: "snapshot",
      msg: {
        type: "snapshot",
        sessionId: "s1",
        stateVersion: 1,
        lastSeq: 0,
        isStreaming: false,
        pendingApprovals: [
          {
            id: "a-c2-snap",
            tool: "mail_send",
            params: { to: "x@x.com" },
            capabilities: ["send_external"],
            taintSources: [{ tool: "mail_read", source: "mail:INBOX/uid=7" }],
            reason: "tainted",
          },
        ],
      },
    });
    expect(snapState.sessions[0].pendingApprovals[0].capabilities).toEqual([
      "send_external",
    ]);
    expect(snapState.sessions[0].pendingApprovals[0].taintSources).toEqual([
      { tool: "mail_read", source: "mail:INBOX/uid=7" },
    ]);
  });

  it("applies session.tainted events and clears them when untainted", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(
      state,
      event(1, "session.tainted", {
        tainted: true,
        sources: [{ tool: "mail_read", source: "mail:INBOX/uid=123" }],
      }),
    );
    expect(state.sessions[0].tainted).toBe(true);
    expect(state.sessions[0].taintSources).toEqual([
      { tool: "mail_read", source: "mail:INBOX/uid=123" },
    ]);
    state = reducer(
      state,
      event(2, "session.tainted", { tainted: false, sources: [] }),
    );
    expect(state.sessions[0].tainted).toBe(false);
    expect(state.sessions[0].taintSources).toEqual([]);
  });
});
