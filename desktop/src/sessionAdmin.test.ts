import { describe, expect, it } from "vitest";
import { initialState, isArchived, reducer } from "./state";
import type { EventName } from "./protocol";

const snap = (sessionId: string, lastSeq: number) => ({
  type: "snapshot" as const,
  msg: {
    type: "snapshot" as const,
    sessionId,
    stateVersion: 1,
    lastSeq,
    isStreaming: false,
    pendingApprovals: [],
  },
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
    ts: 10 + seq,
    data,
  },
});

describe("session rename and archive", () => {
  it("merges title/archived from a PATCH summary and from the list", () => {
    let state = reducer(initialState(), {
      type: "sessions",
      sessions: [{ id: "s1", title: null, archived: false, updatedAt: 1 }],
    });

    state = reducer(state, {
      type: "session-summary",
      sessionId: "s1",
      summary: { id: "s1", title: "新标题", archived: true },
    });
    expect(state.sessions[0].info.title).toBe("新标题");
    expect(isArchived(state.sessions[0])).toBe(true);

    // 列表刷新（includeArchived=1）返回的摘要同样合并。
    state = reducer(state, {
      type: "sessions",
      sessions: [{ id: "s1", title: "服务端标题", archived: 1, updatedAt: 2 }],
    });
    expect(state.sessions[0].info.title).toBe("服务端标题");
    expect(isArchived(state.sessions[0])).toBe(true);
  });

  it("keeps a local draft title until the summary carries it", () => {
    let state = reducer(initialState(), { type: "new-session", sessionId: "s1" });
    state = reducer(state, { type: "title-local", sessionId: "s1", title: "草稿标题" });
    expect(state.sessions[0].info.title).toBe("草稿标题");
    expect(state.sessions[0].pendingTitle).toBe("草稿标题");
    expect(state.sessions[0].local).toBe(true);
  });
});

describe("session delete", () => {
  it("removes the row and moves the active session to a neighbour", () => {
    let state = reducer(initialState(), {
      type: "sessions",
      sessions: [{ id: "s1" }, { id: "s2" }],
    });
    state = reducer(state, { type: "switch", sessionId: "s2" });

    state = reducer(state, { type: "delete-session", sessionId: "s2" });
    expect(state.sessions.map((s) => s.info.id)).toEqual(["s1"]);
    expect(state.activeId).toBe("s1");

    state = reducer(state, { type: "delete-session", sessionId: "s1" });
    expect(state.sessions).toHaveLength(0);
    expect(state.activeId).toBeNull();
  });
});

describe("approval history replay", () => {
  const request = () =>
    event(1, "approval.request", {
      id: "a1",
      tool: "run_shell",
      params: { command: "git status" },
      risk: "execute",
    });
  const resolved = () => event(2, "approval.resolved", { id: "a1", decision: "allow_once" });

  it("moves resolved approvals out of pending into history", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, request());
    expect(state.sessions[0].pendingApprovals).toHaveLength(1);
    expect(state.sessions[0].pendingApprovals[0].status).toBe("pending");

    state = reducer(state, resolved());
    expect(state.sessions[0].pendingApprovals).toHaveLength(0);
    expect(state.sessions[0].approvalHistory).toEqual([
      {
        id: "a1",
        tool: "run_shell",
        params: { command: "git status" },
        risk: "execute",
        decision: "allow_once",
        at: 12,
      },
    ]);
  });

  it("rebuilds history after a server reset and ignores duplicate seqs", () => {
    let state = reducer(initialState(), snap("s1", 0));
    state = reducer(state, request());
    state = reducer(state, resolved());

    // 水位倒退：转录与审批历史一起清空，随后由重放重建。
    state = reducer(state, snap("s1", 0));
    expect(state.sessions[0].approvalHistory).toHaveLength(0);

    state = reducer(state, request());
    state = reducer(state, resolved());
    expect(state.sessions[0].approvalHistory).toHaveLength(1);

    // 同一 (sessionId, seq) 重放不会产生第二条历史。
    state = reducer(state, resolved());
    expect(state.sessions[0].approvalHistory).toHaveLength(1);
  });
});
