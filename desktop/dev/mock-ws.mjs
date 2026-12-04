// 本地开发用 mock：同一端口同时提供 WS /ws 与 HTTP /api/sessions（X-PA-Token 鉴权）。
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
      model: model ?? "workbuddy/deepseek-v4.1-flash",
      permissionMode: permissionMode ?? "ask",
      mode: mode ?? "normal",
      stateVersion: 1,
      createdAt: now,
      updatedAt: now,
      seq: 0,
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
    model: session.model,
    permissionMode: session.permissionMode,
    mode: session.mode,
    stateVersion: session.stateVersion,
    createdAt: session.createdAt,
    updatedAt: session.updatedAt,
  };
}

// 预置 SNAPSHOT 里的会话，模拟 daemon 里已有历史。
ensureSession(SNAPSHOT.sessionId);
const seed = sessions.get(SNAPSHOT.sessionId);
seed.stateVersion = SNAPSHOT.stateVersion;
seed.seq = SNAPSHOT.lastSeq;

// ---------------------------------------------------------------------------
// HTTP + WS 同端口
// ---------------------------------------------------------------------------

const server = createServer((req, res) => {
  const sendJson = (status, payload) => {
    const body = JSON.stringify(payload);
    res.writeHead(status, {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Headers": "X-PA-Token",
      "Access-Control-Allow-Methods": "GET, OPTIONS",
    });
    res.end(body);
  };

  if (req.method === "OPTIONS") {
    sendJson(204, {});
    return;
  }
  const path = (req.url ?? "/").split("?")[0];
  if (path === "/api/sessions" && req.method === "GET") {
    if (req.headers["x-pa-token"] !== TOKEN) {
      sendJson(401, { error: "unauthorized" });
      return;
    }
    const list = [...sessions.values()]
      .sort((a, b) => b.updatedAt - a.updatedAt || a.id.localeCompare(b.id))
      .map(summary);
    sendJson(200, { sessions: list });
    return;
  }
  sendJson(404, { error: "not_found" });
});

const wss = new WebSocketServer({ server, path: "/ws" });

server.listen(PORT, HOST, () => {
  console.log(`[mock] HTTP http://${HOST}:${PORT}/api/sessions（X-PA-Token: ${TOKEN}）`);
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

  const bump = (session) => {
    session.stateVersion += 1;
    session.updatedAt = Date.now() / 1000;
  };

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

  const emit = (session, turnId, name, data) => {
    session.seq += 1;
    bump(session);
    const frame = makeEvent(session.seq, turnId, session.id, name, data);
    // 与 daemon 一致：approval.request 事件同时以顶层帧下发。
    if (name === "approval.request") {
      send({ ...APPROVAL_SAMPLE, sessionId: session.id });
    }
    session.log.push({ seq: frame.seq, turnId, name, ts: frame.ts, data: frame.data });
    if (subscriptions.has(session.id)) send(frame);
    return frame;
  };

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
        if (waitApproval && msg.id === APPROVAL_SAMPLE.id) {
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

    // 一次工具调用 + 一次审批。
    emit(session, turnId, "tool.start", { name: "run_shell", params: { command: "git status" } });
    await sleep(150);
    emit(session, turnId, "approval.request", {
      id: APPROVAL_SAMPLE.id,
      tool: APPROVAL_SAMPLE.tool,
      params: APPROVAL_SAMPLE.params,
      risk: APPROVAL_SAMPLE.risk,
    });

    const decision = await new Promise((resolve) => {
      waitApproval = { resolve };
    });
    emit(session, turnId, "approval.resolved", { id: APPROVAL_SAMPLE.id, decision });

    if (decision === "deny") {
      emit(session, turnId, "tool.end", { name: "run_shell", error: "用户拒绝了该操作" });
      emit(session, turnId, "assistant.delta", { text: "\n\n该操作已被你拒绝，我先不执行。" });
      return finishTurn(session, turnId);
    }

    await sleep(300);
    emit(session, turnId, "tool.end", {
      name: "run_shell",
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
    activeRequestId = null;
    // 与真实 daemon 一致：回合结束补发 session.updated，桌面端据此刷新侧栏。
    emit(session, turnId, "session.updated", {
      id: session.id,
      model: session.model,
      permissionMode: session.permissionMode,
      mode: session.mode,
      stateVersion: session.stateVersion,
      updatedAt: session.updatedAt,
    });
    console.log(`[mock] 回合 ${turnId} 结束（session=${session.id} seq=${session.seq}${aborted ? "，被中止" : ""}）`);
  }

  ws.on("close", () => {
    if (waitApproval) {
      const w = waitApproval;
      waitApproval = null;
      w.resolve("deny");
    }
  });
});