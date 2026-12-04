// 本地开发用 mock：同一端口同时提供 WS /ws 与 HTTP（X-PA-Token 鉴权）。
//   GET  /api/sessions          会话列表
//   GET  /api/models            模型目录（P1 契约，source=magpie）
//   PATCH /api/sessions/{id}    保存模型/权限/模式并广播 session.updated
// 形状取自 daemon/protocol.py 与 tests/fixtures/desktop/*.json。启动：npm run mock（默认 :8765）。
//
// 流程：hello → welcome + snapshot →（prompt）→ turn.start → reasoning.delta →
// assistant.delta 流式 → tool.start → approval.request →（approval.respond）→
// approval.resolved → tool.end → assistant.delta → usage → turn.end。

import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { WebSocketServer } from "ws";

const here = dirname(fileURLToPath(import.meta.url));
const FIXTURES = join(here, "..", "..", "tests", "fixtures", "desktop");

const PORT = Number(process.env.MOCK_PORT ?? 8765);
const HOST = process.env.MOCK_HOST ?? "127.0.0.1";
// 开发令牌；与 src/protocol.ts 的默认回退一致（可用 MOCK_TOKEN 覆盖）。
const TOKEN = process.env.MOCK_TOKEN ?? "dev-token";

/** GET /api/models 的固定目录（P1 契约的 camelCase 形状）。 */
const MODELS = [
  {
    id: "workbuddy/deepseek-v4.1-flash",
    displayName: "DeepSeek V4.1 Flash (Workbuddy)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "pdd/deepseek-v4.1-flash-1017",
    displayName: "DeepSeek V4.1 Flash (PDD)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "maas-qianwenaiapi/deepseek-v4.1-flash-1017",
    displayName: "DeepSeek V4.1 Flash (Qianwen API)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "minimax-code/MiniMax-M3",
    displayName: "MiniMax M3 (Code)",
    contextWindow: 200000,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "jet-hub-officeace/deepseek-v4.1-flash",
    displayName: "DeepSeek V4.1 Flash (Jet Hub)",
    contextWindow: 131072,
    maxOutputTokens: 8192,
    reasoning: true,
    toolCall: true,
  },
  {
    id: "group/never-stuck",
    displayName: "Never Stuck (Group)",
    contextWindow: 65536,
    maxOutputTokens: 4096,
    reasoning: false,
    toolCall: true,
  },
];

function fixture(name) {
  return JSON.parse(readFileSync(join(FIXTURES, `${name}.json`), "utf8"));
}

const WELCOME = fixture("welcome");
const SNAPSHOT = fixture("snapshot");
const EVENT_SAMPLE = fixture("event");
const APPROVAL_SAMPLE = fixture("approval.request");

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 构造一帧 event：seq 递增，带 sessionId（真实 daemon 每帧都带）。 */
function makeEvent(seq, turnId, sessionId, name, data) {
  return {
    type: EVENT_SAMPLE.type,
    seq,
    turnId,
    sessionId,
    name,
    ts: Math.floor(Date.now() / 1000),
    data: data ?? {},
  };
}

const DELTAS = [
  "好的，",
  "我来帮你",
  "查看仓库状态。\n\n",
  "我会先执行 `git status`，",
  "然后总结",
  "当前分支与工作区的",
  "变更情况。",
];

const FOLLOWUP = [
  "\n\n**结果总结**\n",
  "- 当前分支：`desktop/w0-w1`\n",
  "- 工作区存在未提交改动\n",
  "- 建议先运行测试再提交",
];

// ---------------------------------------------------------------------------
// 会话簿：mock 的内存状态，供 /api/sessions 与 WS 共用。
// ---------------------------------------------------------------------------

/** sessionId → {id, model, permissionMode, mode, stateVersion, createdAt, updatedAt, seq, log} */
const sessions = new Map();

function ensureSession(id, { model, permissionMode, mode } = {}) {
  let session = sessions.get(id);
  if (!session) {
    const now = Date.now() / 1000;
    session = {
      id,
      title: null,
      archived: false,
      model: model ?? "workbuddy/deepseek-v4.1-flash",
      permissionMode: permissionMode ?? "ask",
      mode: mode ?? "normal",
      stateVersion: 1,
      createdAt: now,
      updatedAt: now,
      seq: 0,
      /** 有回合在跑时 DELETE 返回 409。 */
      streaming: false,
      /** allow_always 授权（权限模式变化时清空，与 daemon P1 契约一致）。 */
      grants: new Set(),
      /** 已发布事件（重放用）：{seq, turnId, name, ts, data} */
      log: [],
    };
    sessions.set(id, session);
  }
  return session;
}

function summary(session) {
  return {
    id: session.id,
    title: session.title,
    archived: Boolean(session.archived),
    model: session.model,
    permissionMode: session.permissionMode,
    mode: session.mode,
    stateVersion: session.stateVersion,
    createdAt: session.createdAt,
    updatedAt: session.updatedAt,
  };
}

/** 活跃 WS 连接：{subscriptions:Set<string>, send(frame)}。 */
const connections = new Set();

function bump(session) {
  session.stateVersion += 1;
  session.updatedAt = Date.now() / 1000;
}

/** 记录事件并推送给订阅了该会话的连接（HTTP PATCH 也复用它）。 */
function publish(session, turnId, name, data) {
  session.seq += 1;
  bump(session);
  const frame = makeEvent(session.seq, turnId, session.id, name, data);
  // 与 daemon 一致：approval.request 事件同时以顶层帧下发。
  if (name === "approval.request") {
    for (const client of connections) {
      if (client.subscriptions.has(session.id)) {
        client.send({
          type: "approval.request",
          sessionId: session.id,
          id: data.id,
          tool: data.tool,
          params: data.params,
          risk: data.risk,
        });
      }
    }
  }
  session.log.push({ seq: frame.seq, turnId, name, ts: frame.ts, data: frame.data });
  for (const client of connections) {
    if (client.subscriptions.has(session.id)) client.send(frame);
  }
  return frame;
}

// 预置 SNAPSHOT 里的会话，模拟 daemon 里已有历史。
ensureSession(SNAPSHOT.sessionId);
const seed = sessions.get(SNAPSHOT.sessionId);
seed.stateVersion = SNAPSHOT.stateVersion;
seed.seq = SNAPSHOT.lastSeq;
seed.title = "仓库状态检查";
// 预置一段已解决的审批：订阅重放时前端据此重建审批历史。
seed.log = [
  {
    seq: 1,
    turnId: "seed",
    name: "approval.request",
    ts: Math.floor(Date.now() / 1000) - 120,
    data: {
      id: APPROVAL_SAMPLE.id,
      tool: APPROVAL_SAMPLE.tool,
      params: APPROVAL_SAMPLE.params,
      risk: APPROVAL_SAMPLE.risk,
      callId: "call-seed",
    },
  },
  {
    seq: 2,
    turnId: "seed",
    name: "approval.resolved",
    ts: Math.floor(Date.now() / 1000) - 110,
    data: { id: APPROVAL_SAMPLE.id, decision: "allow_once" },
  },
];

// 仅 includeArchived=1 时可见，用于验证归档切换。
const archivedDemo = ensureSession("archived-demo");
archivedDemo.title = "旧对话（已归档）";
archivedDemo.archived = true;
archivedDemo.createdAt = archivedDemo.updatedAt = Date.now() / 1000 - 86_400;

// ---------------------------------------------------------------------------
// HTTP + WS 同端口
// ---------------------------------------------------------------------------

async function readJsonBody(req, limit = 64 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error("body too large");
    chunks.push(chunk);
  }
  if (size === 0) return {};
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

const SESSION_PATH = /^\/api\/sessions\/([A-Za-z0-9][A-Za-z0-9_-]{0,63})$/;

const server = createServer(async (req, res) => {
  const sendJson = (status, payload) => {
    const body = JSON.stringify(payload);
    res.writeHead(status, {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Headers": "X-PA-Token, Content-Type",
      "Access-Control-Allow-Methods": "GET, PATCH, DELETE, OPTIONS",
    });
    res.end(body);
  };

  if (req.method === "OPTIONS") {
    sendJson(204, {});
    return;
  }
  const url = new URL(req.url ?? "/", `http://${req.headers.host ?? HOST}`);
  const path = url.pathname;
  if ((path === "/api/sessions" || path === "/api/models") && req.method === "GET") {
    if (req.headers["x-pa-token"] !== TOKEN) {
      sendJson(401, { error: "unauthorized" });
      return;
    }
    if (path === "/api/models") {
      sendJson(200, { models: MODELS, source: "magpie" });
      return;
    }
    const includeArchived =
      url.searchParams.get("includeArchived") === "1" ||
      url.searchParams.get("includeArchived") === "true";
    const list = [...sessions.values()]
      .filter((session) => includeArchived || !session.archived)
      .sort((a, b) => b.updatedAt - a.updatedAt || a.id.localeCompare(b.id))
      .map(summary);
    sendJson(200, { sessions: list });
    return;
  }

  const patchMatch = SESSION_PATH.exec(path);
  if (patchMatch && req.method === "DELETE") {
    if (req.headers["x-pa-token"] !== TOKEN) {
      sendJson(401, { error: "unauthorized" });
      return;
    }
    const id = patchMatch[1];
    const session = sessions.get(id);
    if (!session) {
      sendJson(404, { error: "session_not_found" });
      return;
    }
    if (session.streaming) {
      sendJson(409, { error: "session_busy", message: "有回合正在执行" });
      return;
    }
    sessions.delete(id);
    for (const client of connections) client.subscriptions.delete(id);
    sendJson(200, { deleted: id });
    console.log(`[mock] DELETE ${id}`);
    return;
  }

  if (patchMatch && req.method === "PATCH") {
    if (req.headers["x-pa-token"] !== TOKEN) {
      sendJson(401, { error: "unauthorized" });
      return;
    }
    const session = sessions.get(patchMatch[1]);
    if (!session) {
      sendJson(404, { error: "session_not_found" });
      return;
    }

    let body;
    try {
      body = await readJsonBody(req);
    } catch {
      sendJson(400, { error: "invalid_json" });
      return;
    }
    if (typeof body !== "object" || body === null || Array.isArray(body)) {
      sendJson(400, { error: "invalid_body" });
      return;
    }

    // 先整体校验，任何非法字段都不写入（与 daemon P1 契约一致）。
    if (body.model !== undefined && !MODELS.some((m) => m.id === body.model)) {
      sendJson(400, { error: "invalid_model" });
      return;
    }
    if (
      body.permissionMode !== undefined &&
      !["readonly", "ask", "auto"].includes(body.permissionMode)
    ) {
      sendJson(400, { error: "invalid_permissionMode" });
      return;
    }
    if (body.mode !== undefined && !["normal", "plan"].includes(body.mode)) {
      sendJson(400, { error: "invalid_mode" });
      return;
    }
    if (body.title !== undefined && (typeof body.title !== "string" || body.title.length > 80)) {
      sendJson(400, { error: "invalid_title", message: "标题最长 80 个字符" });
      return;
    }
    if (body.archived !== undefined && typeof body.archived !== "boolean") {
      sendJson(400, { error: "invalid_archived" });
      return;
    }

    if (body.model !== undefined) session.model = body.model;
    if (body.permissionMode !== undefined) {
      if (body.permissionMode !== session.permissionMode) session.grants.clear();
      session.permissionMode = body.permissionMode;
    }
    if (body.mode !== undefined) session.mode = body.mode;
    if (body.title !== undefined) session.title = body.title.trim() || null;
    if (body.archived !== undefined) session.archived = body.archived;

    // publish 内会 bump stateVersion/updatedAt，再把摘要广播给订阅者。
    publish(session, "config", "session.updated", { ...summary(session) });
    const updated = summary(session);
    sendJson(200, { session: updated });
    console.log(
      `[mock] PATCH ${session.id} → title=${JSON.stringify(updated.title)} archived=${updated.archived} model=${updated.model} permission=${updated.permissionMode} mode=${updated.mode}`,
    );
    return;
  }

  sendJson(404, { error: "not_found" });
});

const wss = new WebSocketServer({ server, path: "/ws" });

server.listen(PORT, HOST, () => {
  console.log(
    `[mock] HTTP http://${HOST}:${PORT}/api/sessions?includeArchived=1、/api/models、PATCH/DELETE /api/sessions/{id}（X-PA-Token: ${TOKEN}）`,
  );
  console.log(`[mock] WS   ws://${HOST}:${PORT}/ws`);
});

wss.on("connection", (ws) => {
  let greeted = false;
  let streaming = false;
  let aborted = false;
  /** 当前回合的 client requestId（turn.start 回显，abort 关联）。 */
  let activeRequestId = null;
  let waitApproval = null; // {resolve}
  /** 本连接的订阅集合；未显式订阅时退化到 hello 的会话。 */
  const subscriptions = new Set();
  let helloSession = SNAPSHOT.sessionId;

  const send = (obj) => {
    if (ws.readyState === ws.OPEN) ws.send(JSON.stringify(obj));
  };

  /** 供 HTTP PATCH 等全局发布路径复用。 */
  const client = { subscriptions, send };
  connections.add(client);

  const snapshotOf = (session) => ({
    ...SNAPSHOT,
    sessionId: session.id,
    stateVersion: session.stateVersion,
    lastSeq: session.seq,
    isStreaming: streaming,
    pendingApprovals: [],
  });

  /** 先快照，再补发 seq > lastSeq 的事件（与 daemon 订阅语义一致）。 */
  const replay = (session, lastSeq) => {
    send(snapshotOf(session));
    for (const entry of session.log) {
      if (entry.seq > lastSeq) {
        send(makeEvent(entry.seq, entry.turnId, session.id, entry.name, entry.data));
      }
    }
  };

  /** 回合事件：记录后广播给所有订阅了该会话的连接。 */
  const emit = (session, turnId, name, data) => publish(session, turnId, name, data);

  ws.on("message", async (raw) => {
    let msg;
    try {
      msg = JSON.parse(raw.toString());
    } catch {
      send({ type: "error", code: "bad_message", message: "消息不是合法 JSON" });
      return;
    }

    switch (msg.type) {
      case "hello": {
        if (msg.protocol !== 1) {
          send({ type: "error", code: "unsupported_protocol", message: `不支持协议版本 ${msg.protocol}` });
          ws.close(1008);
          return;
        }
        if (msg.token !== TOKEN) {
          send({ type: "error", code: "bad_token", message: "令牌无效" });
          ws.close(1008);
          return;
        }
        greeted = true;
        helloSession = typeof msg.sessionId === "string" ? msg.sessionId : SNAPSHOT.sessionId;
        const session = ensureSession(helloSession);
        const lastSeq = Number.isInteger(msg.lastSeq) && msg.lastSeq >= 0 ? msg.lastSeq : 0;
        send(WELCOME);
        subscriptions.add(session.id);
        replay(session, lastSeq);
        console.log(`[mock] hello 通过（client=${msg.client}，session=${session.id}）`);
        return;
      }

      case "subscribe": {
        if (!greeted) {
          send({ type: "error", code: "bad_message", message: "尚未完成 hello 握手" });
          return;
        }
        // 与真实 daemon 一致：subscribe 只读取，不创建会话行。
        const session = sessions.get(msg.sessionId);
        const lastSeq = Number.isInteger(msg.lastSeq) && msg.lastSeq >= 0 ? msg.lastSeq : 0;
        if (!session) {
          send({ ...SNAPSHOT, sessionId: msg.sessionId, stateVersion: 0, lastSeq: 0, isStreaming: false, pendingApprovals: [] });
          console.log(`[mock] subscribe ${msg.sessionId}（尚未落库）`);
          return;
        }
        subscriptions.add(session.id);
        replay(session, lastSeq);
        console.log(`[mock] subscribe ${session.id} lastSeq=${lastSeq}`);
        return;
      }

      case "unsubscribe": {
        subscriptions.delete(msg.sessionId);
        send({ type: "receipt", requestId: msg.sessionId, status: "accepted" });
        return;
      }

      case "prompt": {
        if (!greeted) {
          send({ type: "error", code: "bad_message", message: "尚未完成 hello 握手" });
          return;
        }
        if (streaming) {
          send({ type: "receipt", requestId: msg.requestId, status: "rejected", message: "上一轮尚未结束" });
          return;
        }
        const session = ensureSession(msg.sessionId || helloSession, {
          model: msg.model,
          permissionMode: msg.permission ?? undefined,
          mode: msg.mode,
        });
        if (msg.model) session.model = msg.model;
        if (msg.permission) session.permissionMode = msg.permission;
        if (msg.mode) session.mode = msg.mode;
        // 与 daemon 一致：prompt 路径自动订阅（ensure_subscription），先快照再补发。
        if (!subscriptions.has(session.id)) replay(session, 0);
        subscriptions.add(session.id);
        streaming = true;
        session.streaming = true;
        aborted = false;
        activeRequestId = msg.requestId;
        const turnId = `t${Date.now()}`;
        send({ type: "receipt", requestId: msg.requestId, status: "accepted" });
        await runTurn(session, turnId, msg.text ?? "");
        return;
      }

      case "abort": {
        aborted = true;
        if (waitApproval) {
          const w = waitApproval;
          waitApproval = null;
          w.resolve("deny");
        }
        send({ type: "receipt", requestId: msg.requestId, status: "accepted" });
        return;
      }

      case "approval.respond": {
        if (waitApproval && msg.id === waitApproval.id) {
          const w = waitApproval;
          waitApproval = null;
          w.resolve(msg.decision);
        } else {
          send({ type: "error", code: "bad_message", message: `未知审批 id：${msg.id}` });
        }
        return;
      }

      default:
        send({ type: "error", code: "bad_message", message: `未知消息类型：${msg.type}` });
    }
  });

  async function runTurn(session, turnId, promptText) {
    emit(session, turnId, "turn.start", { requestId: activeRequestId, sessionId: session.id, text: promptText, mode: session.mode });
    emit(session, turnId, "reasoning.delta", { text: "用户想查看仓库状态；先跑 git status……" });
    emit(session, turnId, "reasoning.delta", { text: "需要 shell 权限，按 ask 模式请求批准。" });

    for (const chunk of DELTAS) {
      if (aborted) break;
      await sleep(90);
      emit(session, turnId, "assistant.delta", { text: chunk });
    }
    if (aborted) return finishTurn(session, turnId);

    // 一次工具调用 + 一次审批。callId 是 start/end 关联键（与 daemon 一致）。
    emit(session, turnId, "tool.start", {
      name: "run_shell",
      callId: "call-1",
      params: { command: "git status" },
    });
    await sleep(150);
    const approvalId = `a-${turnId}`;
    emit(session, turnId, "approval.request", {
      id: approvalId,
      tool: APPROVAL_SAMPLE.tool,
      callId: "call-1",
      params: APPROVAL_SAMPLE.params,
      risk: APPROVAL_SAMPLE.risk,
    });

    const decision = await new Promise((resolve) => {
      waitApproval = { id: approvalId, resolve };
    });
    emit(session, turnId, "approval.resolved", { id: approvalId, decision });

    if (decision === "deny") {
      emit(session, turnId, "tool.end", { name: "run_shell", callId: "call-1", error: "用户拒绝了该操作" });
      emit(session, turnId, "assistant.delta", { text: "\n\n该操作已被你拒绝，我先不执行。" });
      return finishTurn(session, turnId);
    }

    await sleep(300);
    emit(session, turnId, "tool.end", {
      name: "run_shell",
      callId: "call-1",
      result: "On branch desktop/w0-w1\nChanges not staged for commit:\n  modified: desktop/src/App.tsx",
    });

    for (const chunk of FOLLOWUP) {
      if (aborted) break;
      await sleep(60);
      emit(session, turnId, "assistant.delta", { text: chunk });
    }

    await finishTurn(session, turnId);
  }

  async function finishTurn(session, turnId) {
    emit(session, turnId, "assistant.done", {});
    emit(session, turnId, "usage", { input: 128, output: 256, total: 384 });
    emit(session, turnId, "turn.end", { status: aborted ? "aborted" : "done", reply: "" });
    streaming = false;
    session.streaming = false;
    activeRequestId = null;
    // 与真实 daemon 一致：回合结束补发 session.updated，桌面端据此刷新侧栏。
    emit(session, turnId, "session.updated", {
      id: session.id,
      title: session.title,
      archived: session.archived,
      model: session.model,
      permissionMode: session.permissionMode,
      mode: session.mode,
      stateVersion: session.stateVersion,
      updatedAt: session.updatedAt,
    });
    console.log(`[mock] 回合 ${turnId} 结束（session=${session.id} seq=${session.seq}${aborted ? "，被中止" : ""}）`);
  }

  ws.on("close", () => {
    connections.delete(client);
    if (waitApproval) {
      const w = waitApproval;
      waitApproval = null;
      w.resolve("deny");
    }
  });
});