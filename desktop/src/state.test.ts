import { describe, expect, it } from "vitest";
import { initialState, reducer } from "./state";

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