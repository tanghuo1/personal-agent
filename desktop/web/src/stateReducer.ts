// 状态机 reducer 与事件归并（从 state.ts 拆出）。

import {
  parseApprovalPreview,
  parseTaintSources,
  type ApprovalPayload,
  type EventMessage,
  type SessionMode,
  type SnapshotMessage,
} from "./protocol";
import type {
  Action,
  AppState,
  ApprovalHistoryItem,
  ApprovalItem,
  SessionState,
} from "./stateTypes";
import {
  approvalMetaFromData,
  cloneSession,
  copyApprovalMeta,
  currentAssistant,
  errorMessage,
  findSession,
  lastTool,
  resultToString,
  structuredErrorData,
  trimReceipts,
  turnUserBlock,
  upsertSession,
  usageNumber,
} from "./stateHelpers";

// ---------------------------------------------------------------------------
// Reducer
// ---------------------------------------------------------------------------

export function reducer(state: AppState, action: Action): AppState {
  switch (action.type) {
    case "conn":
      return { ...state, conn: action.state, connDetail: action.detail };

    case "welcome":
      return { ...state, runtimeId: action.msg.runtimeId };

    case "receipt": {
      const receipts = trimReceipts({
        ...state.receipts,
        [action.msg.requestId]: action.msg.status,
      });
      if (action.msg.status === "rejected") {
        const next = {
          ...state,
          sessions: state.sessions.map(cloneSession),
          receipts,
          lastError: action.msg.message ?? state.lastError,
        };
        // 回执只作用于它所属的会话；旧 daemon 没有 sessionId 时回退 activeId。
        const targetId = action.msg.sessionId ?? next.activeId;
        const s = targetId ? next.sessions.find((x) => x.info.id === targetId) : undefined;
        if (s) {
          // 精确标记尚未被 turn.start 认领的乐观消息；abort 回执不会误标
          // 已经真正开始的 R1（它的 user block 已有 turnId）。
          for (let index = s.blocks.length - 1; index >= 0; index -= 1) {
            const block = s.blocks[index];
            if (
              block.kind === "user" &&
              block.requestId === action.msg.requestId &&
              !block.turnId
            ) {
              block.rejected = true;
              break;
            }
          }
          // 从未开始：有对应乐观消息、没有 activeRequestId、也没有 abort 记录。
          // 已 abort：activeRequestId 保留且 abortSentFor 记录在案，不能当成无主。
          const neverStarted = Boolean(
            s.blocks.some(
              (block) =>
                block.kind === "user" &&
                block.requestId === action.msg.requestId &&
                !block.turnId,
            ) && !s.activeRequestId && !s.abortSentFor,
          );
          const matchesLiveTurn =
            s.activeRequestId === action.msg.requestId &&
            s.abortSentFor !== action.msg.requestId;
          if (neverStarted || matchesLiveTurn) {
            s.isStreaming = false;
            s.activeRequestId = undefined;
            s.abortSentFor = undefined;
            const last = s.blocks[s.blocks.length - 1];
            if (last?.kind === "assistant") last.streaming = false;
          }
        }
        return next;
      }
      return { ...state, receipts };
    }

    case "local-user": {
      // 必须克隆：StrictMode 会双调用 reducer，就地 push 会重复插入。
      const next = { ...state, sessions: state.sessions.map(cloneSession), lastError: undefined };
      const s = upsertSession(next, action.sessionId);
      s.blocks.push({
        kind: "user",
        text: action.text,
        requestId: action.requestId,
        rejected: false,
        mode: action.mode,
        permission: action.permission,
        model: action.model,
      });
      s.isStreaming = true;
      // 用户主动发了新消息：旧的失败轮不再可重试，横幅随之消失。
      s.failedTurn = undefined;
      s.info.updatedAt = Date.now() / 1000;
      next.activeId = s.info.id;
      return next;
    }

    case "local-command": {
      const next = { ...state, sessions: state.sessions.map(cloneSession), lastError: undefined };
      const s = upsertSession(next, action.sessionId);
      s.blocks.push({
        kind: "command",
        id: action.id,
        command: action.command,
        text: "",
        pending: true,
      });
      s.failedTurn = undefined;
      next.activeId = s.info.id;
      return next;
    }

    case "command-result": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      const block = s?.blocks.find(
        (b) => b.kind === "command" && b.id === action.id,
      );
      if (block && block.kind === "command") {
        block.text = action.text;
        block.pending = false;
        block.error = action.error;
      }
      return next;
    }

    case "abort-intent": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s || !s.activeRequestId) return state;
      // 保留 activeRequestId：回合仍在跑，只是已请求取消。abortSentFor
      // 让停止按钮去重，也让后续 Busy rejected 能识别「已 abort」状态。
      s.abortSentFor = s.activeRequestId;
      return next;
    }

    case "switch": {
      if (!findSession(state, action.sessionId)) return state;
      return { ...state, activeId: action.sessionId, lastError: undefined };
    }

    case "open-session": {
      // 命令（/session new、/session switch）返回目标会话 id：必要时把 daemon
      // 侧已存在的会话纳入本地列表，并切为活动会话（不是本地草稿）。
      const next = { ...state, sessions: state.sessions.map(cloneSession), lastError: undefined };
      const s = upsertSession(next, action.sessionId);
      s.local = false;
      next.activeId = action.sessionId;
      return next;
    }

    case "reset-cursor": {
      // 服务端事件日志回退（恢复检查点/数据回滚）：本地转录与游标都不可信，
      // 清零后由 ws 侧重新 subscribe(0) 的 backlog 从头重建。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.lastSeq = 0;
      s.blocks = [];
      s.turnError = undefined;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      s.pendingApprovals = [];
      s.approvalHistory = [];
      s.historyTruncatedBefore = undefined;
      s.failedTurn = undefined;
      return next;
    }

    case "prepend-events": {
      // F8：滚动到顶懒加载的更早事件。只重建更早的块并前置，不推进
      // lastSeq（当前窗口水位）也不影响实时事件去重。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const cutoff = s.historyTruncatedBefore;
      const incoming = action.events
        .filter(
          (ev) =>
            Number.isFinite(ev.seq) &&
            ev.seq > 0 &&
            (cutoff === undefined || ev.seq < cutoff),
        )
        .sort((a, b) => a.seq - b.seq);
      if (incoming.length > 0) {
        // 在老事件流上重放 reducer，得到与前缀一致的用户/助手/工具块。
        let temp: AppState = {
          conn: state.conn,
          sessions: [],
          activeId: null,
          receipts: {},
        };
        for (const ev of incoming) temp = applyEvent(temp, action.sessionId, ev);
        const older = temp.sessions.find((x) => x.info.id === action.sessionId);
        if (older) {
          if (older.blocks.length > 0) s.blocks = [...older.blocks, ...s.blocks];
          const known = new Set(s.approvalHistory.map((a) => a.id));
          const extra = older.approvalHistory.filter((a) => !known.has(a.id));
          if (extra.length > 0) {
            s.approvalHistory = [...extra, ...s.approvalHistory];
          }
        }
      }
      s.historyTruncatedBefore = action.nextTruncatedBefore;
      return next;
    }

    case "dismiss-error":
      return { ...state, lastError: undefined };

    case "error":
      return { ...state, lastError: action.message, conn: state.conn === "error" ? "error" : state.conn };

    case "approval":
      return applyApproval(state, action.sessionId, action.payload);

    case "approval-decided": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const target = s.pendingApprovals.find((p) => p.id === action.id);
      if (!target) return state;
      target.status = "resolving";
      target.decision = action.decision;
      return next;
    }

    case "new-session": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const fresh = upsertSession(next, action.sessionId);
      fresh.local = true;
      fresh.info.updatedAt = Date.now() / 1000;
      next.activeId = action.sessionId;
      return next;
    }

    case "sessions": {
      // 只合并元数据，不覆盖已有的转录/游标/流式状态。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      next.sessionsError = action.error;
      const byId = new Map(next.sessions.map((s) => [s.info.id, s]));
      const ordered: SessionState[] = [];
      for (const summary of action.sessions) {
        const existing = byId.get(summary.id);
        if (existing) {
          existing.info = { ...existing.info, ...summary };
          // 本地草稿标题还没 PATCH 成功：列表刷新暂时保留它。
          if (existing.pendingTitle) existing.info.title = existing.pendingTitle;
          existing.local = false;
          byId.delete(summary.id);
          ordered.push(existing);
        } else {
          ordered.push({
            info: { ...summary },
            blocks: [],
            lastSeq: 0,
            isStreaming: false,
            pendingApprovals: [],
            approvalHistory: [],
          });
        }
      }
      // daemon 已删除/未返回的本地会话（新建尚未发消息）保留在末尾。
      for (const leftover of byId.values()) ordered.push(leftover);
      next.sessions = ordered;
      if (!next.activeId && ordered.length > 0) next.activeId = ordered[0].info.id;
      return next;
    }

    case "session-summary": {
      // PATCH /api/sessions/{id} 的响应：只更新元数据，不动转录。
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.info = { ...s.info, ...action.summary };
      s.local = false;
      s.pendingTitle = undefined;
      return next;
    }

    case "delete-session": {
      const index = state.sessions.findIndex((s) => s.info.id === action.sessionId);
      if (index < 0) return state;
      const sessions = state.sessions.filter((s) => s.info.id !== action.sessionId);
      let activeId = state.activeId;
      if (activeId === action.sessionId) {
        // 与 daemon 列表顺序一致：优先下一条，删的是末尾则回到上一条。
        activeId = sessions[Math.min(index, sessions.length - 1)]?.info.id ?? null;
      }
      return { ...state, sessions, activeId };
    }

    case "title-local": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      const title = action.title.trim();
      s.info.title = title || null;
      if (s.local) s.pendingTitle = title || undefined;
      return next;
    }

    case "title-sync-start": {
      const next = { ...state, sessions: state.sessions.map(cloneSession) };
      const s = findSession(next, action.sessionId);
      if (!s) return state;
      s.pendingTitle = undefined;
      return next;
    }

    case "snapshot":
      return applySnapshot(state, action.msg);

    case "event":
      return applyEvent(state, action.sessionId, action.msg);
  }
}

function applySnapshot(state: AppState, msg: SnapshotMessage): AppState {
  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, msg.sessionId);
  // lastSeq 是“已应用事件”的水位，不是服务器最新 seq；快照不能推进它，
  // 否则随后补发的 backlog（seq ≤ snapshot.lastSeq）会被全部去重丢弃。
  // 但服务端水位倒退说明事件被重置/丢失：回退游标并清空转录，让 backlog 重建。
  if (msg.lastSeq < s.lastSeq) {
    s.lastSeq = msg.lastSeq;
    s.blocks = [];
    s.turnError = undefined;
    // 服务端事件重置是回合级终止：activeRequestId 与 abortSentFor 必须成对清。
    s.activeRequestId = undefined;
    s.abortSentFor = undefined;
    // 服务端事件被重置：审批也从头重建（快照只带 pending，历史来自重放）。
    s.pendingApprovals = [];
    s.approvalHistory = [];
    s.historyTruncatedBefore = undefined;
    s.failedTurn = undefined;
    s.tainted = false;
    s.taintSources = [];
  }
  const truncated = msg.truncatedBeforeSeq;
  if (
    typeof truncated === "number" &&
    Number.isInteger(truncated) &&
    truncated > s.lastSeq + 1
  ) {
    // 有事件落在 (lastSeq, truncatedBeforeSeq) 之间没有补发：记下缺口。
    // 保留更早的那个缺口（多次截断时用户最先缺的是最小下界）。
    s.historyTruncatedBefore =
      s.historyTruncatedBefore === undefined
        ? truncated
        : Math.min(s.historyTruncatedBefore, truncated);
  }
  if (msg.isStreaming) {
    s.isStreaming = true;
  } else if (s.activeRequestId || s.abortSentFor) {
    // 已认领/已 abort 的回合：空闲快照是终止证据，成对清 requestId/abort。
    s.isStreaming = false;
    s.activeRequestId = undefined;
    s.abortSentFor = undefined;
  } else {
    // 从未开始的乐观回合（有 requestId、未认领）不被空闲快照打断；
    // 等 turn.start 到达再收口。没有乐观块时才接受 idle=false。
    const hasOptimistic = s.blocks.some(
      (block) =>
        block.kind === "user" &&
        Boolean(block.requestId) &&
        !block.turnId &&
        !block.rejected,
    );
    s.isStreaming = hasOptimistic;
  }
  // 按 id 合并：本地已发出/已解决的审批不能被快照重置回 pending。
  const local = new Map(s.pendingApprovals.map((a) => [a.id, a]));
  const merged: ApprovalItem[] = [];
  for (const payload of msg.pendingApprovals) {
    const meta = approvalMetaFromData(payload as unknown as Record<string, unknown>);
    const existing = local.get(payload.id);
    if (existing) {
      merged.push({
        ...existing,
        ...meta,
        tool: payload.tool || existing.tool,
        params: payload.params ?? existing.params,
        preview: parseApprovalPreview(payload.preview) ?? existing.preview,
      });
      local.delete(payload.id);
    } else {
      merged.push({
        ...payload,
        ...meta,
        preview: parseApprovalPreview(payload.preview),
        status: "pending",
      });
    }
  }
  s.pendingApprovals = merged;
  if (!next.activeId) next.activeId = s.info.id;
  return next;
}

function applyApproval(state: AppState, sessionId: string, payload: ApprovalPayload): AppState {
  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, sessionId);
  if (s.pendingApprovals.some((a) => a.id === payload.id)) return state; // 幂等。
  const meta = approvalMetaFromData(payload as unknown as Record<string, unknown>);
  s.pendingApprovals.push({
    ...payload,
    ...meta,
    preview: parseApprovalPreview(payload.preview),
    status: "pending",
  });
  s.isStreaming = true;
  if (!next.activeId) next.activeId = s.info.id;
  return next;
}

function applyEvent(state: AppState, sessionId: string, msg: EventMessage): AppState {
  const existing = findSession(state, sessionId);
  if (existing && msg.seq <= existing.lastSeq) {
    return state; // (sessionId, seq) 去重：重放事件直接丢弃。
  }

  const next = { ...state, sessions: state.sessions.map(cloneSession) };
  const s = upsertSession(next, sessionId);
  s.lastSeq = Math.max(s.lastSeq, msg.seq);
  const data = msg.data;

  switch (msg.name) {
    case "turn.start": {
      s.isStreaming = true;
      s.local = false; // daemon 在 start_turn 里已 upsert 该会话。
      s.abortSentFor = undefined;
      s.turnError = undefined;
      // 新回合开始：上一轮的失败横幅不再适用。
      s.failedTurn = undefined;
      if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      // turn.start.data.requestId 由 runtime 下发，是 abort 的关联键。
      // 新回合没有 requestId 时也不能沿用上一回合的关联键。
      s.activeRequestId =
        typeof data.requestId === "string" ? data.requestId : undefined;
      const text = typeof data.text === "string" ? data.text : "";
      const turnId = msg.turnId;
      const requestId =
        typeof data.requestId === "string" ? data.requestId : undefined;
      const mode: SessionMode | undefined =
        data.mode === "plan" ? "plan" : data.mode === "normal" ? "normal" : undefined;
      // 优先按 requestId 精确认领；同文本的另一个 requestId 不能被旧回合认领。
      const byRequest = requestId
        ? [...s.blocks]
            .reverse()
            .find(
              (b) =>
                b.kind === "user" &&
                b.requestId === requestId &&
                !b.turnId,
            )
        : undefined;
      if (byRequest && byRequest.kind === "user") {
        byRequest.turnId = turnId;
        byRequest.rejected = false;
        break;
      }
      // 只有 turn.start 完全没有 requestId（旧 daemon 兼容）才允许文本回退。
      // 带 requestId 但未匹配时必须视为另一回合，不能抢走别的乐观块。
      if (!requestId) {
        const lastUser = [...s.blocks].reverse().find((b) => b.kind === "user");
        if (
          lastUser &&
          lastUser.kind === "user" &&
          lastUser.text === text &&
          !lastUser.turnId
        ) {
          lastUser.turnId = turnId;
          lastUser.rejected = false;
          break;
        }
      }
      // 重放/迟到 turn.start：同 turnId 的用户块已存在时不得重复插入。
      if (
        text &&
        !s.blocks.some((b) => b.kind === "user" && b.turnId === turnId)
      ) {
        s.blocks.push({ kind: "user", text, turnId, mode });
      }
      break;
    }

    case "assistant.delta":
      currentAssistant(s).text += typeof data.text === "string" ? data.text : "";
      break;

    case "assistant.done": {
      const a = currentAssistant(s);
      const finalText = typeof data.text === "string" ? data.text : "";
      if (!a.text.trim() && finalText) a.text = finalText;
      a.streaming = false;
      break;
    }

    case "reasoning.delta":
      currentAssistant(s).reasoning += typeof data.text === "string" ? data.text : "";
      break;

    case "tool.requested":
    case "tool.start": {
      const a = currentAssistant(s);
      const name = String(data.name ?? "工具");
      const callId = typeof data.callId === "string" ? data.callId : undefined;
      let card = callId ? a.tools.find((t) => t.callId === callId) : undefined;
      // 只有缺 callId 的旧事件才按“上一个同名待执行卡片”归并；带 callId 时
      // 必须精确匹配，否则同名多次调用（A、B）会被错误合并成一张卡。
      if (!card && !callId) {
        const last = lastTool(s);
        if (last && last.status === "pending" && last.name === name) card = last;
      }
      if (card) {
        card.status = msg.name === "tool.start" ? "running" : card.status;
        if (callId) card.callId = callId;
        card.params = (data.params as Record<string, unknown>) ?? card.params;
      } else {
        a.tools.push({
          key: callId ?? `${msg.turnId}:${msg.seq}`,
          callId,
          name,
          status: msg.name === "tool.start" ? "running" : "pending",
          params: (data.params as Record<string, unknown>) ?? {},
        });
      }
      break;
    }

    case "tool.end": {
      const a = currentAssistant(s);
      const name = String(data.name ?? "工具");
      const callId = typeof data.callId === "string" ? data.callId : undefined;
      const ok = data.error == null && data.ok !== false;
      let target = callId ? a.tools.find((t) => t.callId === callId) : undefined;
      if (!target) {
        // 仅在事件缺 callId（或卡片还没有 callId）时按同名未完成卡片回退，
        // 避免结束事件串到另一个同名调用上。
        const last = lastTool(s);
        if (
          last &&
          last.name === name &&
          (!callId || !last.callId) &&
          (last.status === "pending" || last.status === "running")
        ) {
          target = last;
        }
      }
      const failure = data.error ?? data.result;
      if (target) {
        target.status = ok ? "success" : "error";
        if (callId) target.callId = callId;
        if (!ok) {
          target.error = errorMessage(failure);
          target.errorData = structuredErrorData(data.result ?? data.error);
          target.result = undefined;
        } else {
          target.result = resultToString(data.result);
          target.error = undefined;
          target.errorData = undefined;
        }
      } else {
        a.tools.push({
          key: callId ?? `${msg.turnId}:${msg.seq}`,
          callId,
          name,
          status: ok ? "success" : "error",
          params: {},
          result: ok ? resultToString(data.result) : undefined,
          error: ok ? undefined : errorMessage(failure),
          errorData: ok ? undefined : structuredErrorData(data.result ?? data.error),
        });
      }
      break;
    }

    case "approval.request":
      if (
        typeof data.id === "string" &&
        !s.pendingApprovals.some((p) => p.id === data.id)
      ) {
        s.pendingApprovals.push({
          id: data.id,
          tool: String(data.tool ?? ""),
          params: (data.params as Record<string, unknown>) ?? {},
          risk: typeof data.risk === "string" ? data.risk : undefined,
          preview: parseApprovalPreview(data.preview),
          ...approvalMetaFromData(data),
          status: "pending",
        });
      }
      s.isStreaming = true;
      break;

    case "approval.resolved": {
      const id = String(data.id ?? "");
      if (!id) break;
      const pending = s.pendingApprovals.find((p) => p.id === id);
      // C1：超时转存待批准时后端仍记 deny，并带 parked: true；历史显示「已转为待批准」。
      const decision =
        data.parked === true
          ? "parked"
          : typeof data.decision === "string" && data.decision
            ? data.decision
            : pending?.decision ?? "unknown";
      s.pendingApprovals = s.pendingApprovals.filter((p) => p.id !== id);
      const item: ApprovalHistoryItem = {
        id,
        tool: pending?.tool ?? (typeof data.tool === "string" && data.tool ? data.tool : "工具"),
        params: pending?.params ?? ((data.params as Record<string, unknown>) ?? {}),
        risk: pending?.risk ?? (typeof data.risk === "string" ? data.risk : undefined),
        preview: pending?.preview ?? parseApprovalPreview(data.preview),
        decision,
        at: msg.ts,
      };
      copyApprovalMeta(item, pending);
      const existing = s.approvalHistory.find((h) => h.id === id);
      if (existing) Object.assign(existing, item);
      else s.approvalHistory.push(item);
      break;
    }

    case "context": {
      const categories =
        typeof data.categories === "object" && data.categories !== null
          ? (data.categories as Record<string, unknown>)
          : {};
      const numberOrZero = (value: unknown): number =>
        typeof value === "number" && Number.isFinite(value) ? value : 0;
      const window = numberOrZero(data.contextWindow);
      const free = typeof categories.free === "number" ? categories.free : null;
      next.context = {
        estimated: data.estimated === true,
        totalEstimated: numberOrZero(data.totalEstimated),
        contextWindow: window > 0 ? window : null,
        categories: {
          system: numberOrZero(categories.system),
          messages: numberOrZero(categories.messages),
          tools: numberOrZero(categories.tools),
          skills: numberOrZero(categories.skills),
          free,
        },
        messageCount: numberOrZero(data.messageCount),
        toolCount: numberOrZero(data.toolCount),
      };
      break;
    }

    case "usage": {
      const a = currentAssistant(s);
      // daemon 的 usage 键是 input / output / total（agent/llm.py）；
      // 扩展字段兼容 camelCase 与 snake_case，缺失保持 undefined。
      a.usage = {
        inputTokens: usageNumber(data, "input", "inputTokens", "input_tokens"),
        outputTokens: usageNumber(data, "output", "outputTokens", "output_tokens"),
        totalTokens: usageNumber(data, "total", "totalTokens", "total_tokens"),
        cost: usageNumber(data, "cost"),
        requests: usageNumber(data, "requests"),
        cacheRead: usageNumber(data, "cacheRead", "cache_read"),
        cacheWrite: usageNumber(data, "cacheWrite", "cache_write"),
        errors: usageNumber(data, "errors"),
      };
      break;
    }

    case "error": {
      const a = currentAssistant(s);
      const message = typeof data.message === "string" ? data.message : "出现未知错误";
      a.turnError = message;
      a.streaming = false;
      s.isStreaming = false;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      // 未认领的乐观消息从未被服务端接受；error 后不能留在“待发送”。
      for (const block of s.blocks) {
        if (block.kind === "user" && !block.turnId) block.rejected = true;
      }
      // 轮次级失败由随后的 turn.end（status/error_code）统一收口到
      // failedTurn；这里不再写全局 lastError，避免出现第二个旧语义横幅。
      break;
    }

    case "turn.end": {
      const a = currentAssistant(s);
      const finishedRequestId = s.activeRequestId;
      s.isStreaming = false;
      s.activeRequestId = undefined;
      s.abortSentFor = undefined;
      a.streaming = false;
      if (finishedRequestId && next.receipts[finishedRequestId]) {
        const receipts = { ...next.receipts };
        delete receipts[finishedRequestId];
        next.receipts = receipts;
      }
      const status = typeof data.status === "string" ? data.status : "";
      const errorCode =
        typeof data.error_code === "string" && data.error_code
          ? data.error_code
          : undefined;
      if (status === "error" || errorCode !== undefined) {
        // 失败轮：把横幅绑定到这一轮的用户输入与错误码，而不是「最后一条输入」。
        const user = turnUserBlock(s, msg.turnId);
        const reason =
          (typeof data.message === "string" && data.message) ||
          a.turnError ||
          "本轮执行失败";
        s.failedTurn = {
          turnId: msg.turnId,
          text: user?.text ?? "",
          code: errorCode ?? "turn_error",
          message: reason,
          requestId: user?.requestId,
          mode: user?.mode,
          permission: user?.permission,
          model: user?.model,
        };
        if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      } else {
        // done / aborted / paused_budget：这一轮没有失败，清掉旧失败标记。
        s.failedTurn = undefined;
        if (!next.activeId || next.activeId === sessionId) next.lastError = undefined;
      }
      break;
    }

    case "session.updated": {
      // data 形状宽松：尽量吸收 id/title/model/updatedAt。
      const info = s.info;
      if (typeof data.title === "string") info.title = data.title;
      if (typeof data.archived === "boolean") info.archived = data.archived;
      else if (typeof data.archived === "number") info.archived = data.archived;
      if (typeof data.model === "string") info.model = data.model;
      if (typeof data.permissionMode === "string") info.permissionMode = data.permissionMode;
      if (typeof data.mode === "string") info.mode = data.mode;
      if (typeof data.stateVersion === "number") info.stateVersion = data.stateVersion;
      if (typeof data.updatedAt === "number") info.updatedAt = data.updatedAt;
      if (typeof data.id === "string" && data.id !== info.id) {
        // 会话改名：迁移 activeId。
        info.id = data.id;
        if (next.activeId === sessionId) next.activeId = data.id;
      }
      // 最近更新的会话排最前（侧栏顺序与 daemon 的 updated_at 排序一致）。
      const index = next.sessions.indexOf(s);
      if (index > 0) {
        next.sessions.splice(index, 1);
        next.sessions.unshift(s);
      }
      break;
    }

    case "session.tainted": {
      const tainted = data.tainted === true;
      s.tainted = tainted;
      s.taintSources = tainted
        ? parseTaintSources(data.sources ?? data.taintSources ?? data.taint_sources) ?? []
        : [];
      break;
    }
  }

  if (!next.activeId) next.activeId = s.info.id;
  return next;
}
