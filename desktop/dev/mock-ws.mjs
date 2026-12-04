// 本地开发用 WS mock：按 daemon/protocol.py 的线上形状回放一次假回合。
// 形状取自 tests/fixtures/desktop/*.json。启动：npm run mock（默认 :8765）。
//
// 流程：hello → welcome + snapshot →（prompt）→ turn.start → reasoning.delta →
// assistant.delta 流式 → tool.start → approval.request →（等待 approval.respond）→
// approval.resolved → tool.end → assistant.delta → usage → turn.end。

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { WebSocketServer } from "ws";

const here = dirname(fileURLToPath(import.meta.url));
const FIXTURES = join(here, "..", "..", "tests", "fixtures", "desktop");

const PORT = Number(process.env.MOCK_PORT ?? 8765);
// fixture hello.json 中的演示令牌（64 个 0）。
const TOKEN = "0000000000000000000000000000000000000000000000000000000000000000";

function fixture(name) {
  return JSON.parse(readFileSync(join(FIXTURES, `${name}.json`), "utf8"));
}

const WELCOME = fixture("welcome");
const SNAPSHOT = fixture("snapshot");
const EVENT_SAMPLE = fixture("event");
const APPROVAL_SAMPLE = fixture("approval.request");

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 构造一帧 event：seq 递增，turnId 归属。 */
function makeEvent(seq, turnId, name, data) {
  return {
    type: EVENT_SAMPLE.type,
    seq,
    turnId,
    name,
    ts: Date.now() / 1000,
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

const server = new WebSocketServer({ port: PORT, path: "/ws" });
console.log(`[mock-ws] 监听 ws://127.0.0.1:${PORT}/ws（令牌：${TOKEN}）`);

server.on("connection", (ws) => {
  let greeted = false;
  let seq = SNAPSHOT.lastSeq; // 续号：从快照的 lastSeq 之后递增。
  let streaming = false;
  let aborted = false;
  let waitApproval = null; // {resolve}

  const send = (obj) => {
    if (ws.readyState === ws.OPEN) ws.send(JSON.stringify(obj));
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
          ws.close();
          return;
        }
        if (msg.token !== TOKEN) {
          send({ type: "error", code: "bad_token", message: "令牌无效" });
          ws.close();
          return;
        }
        greeted = true;
        send(WELCOME);
        send(SNAPSHOT);
        console.log(`[mock-ws] hello 通过（client=${msg.client}）`);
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
        streaming = true;
        aborted = false;
        const turnId = `t${Date.now()}`;
        const sessionId = msg.sessionId || SNAPSHOT.sessionId;
        send({ type: "receipt", requestId: msg.requestId, status: "accepted" });
        await runTurn(ws, turnId, sessionId, msg.text ?? "");
        return;
      }

      case "abort": {
        aborted = true;
        if (waitApproval) {
          // 审批等待中被中止：直接放行结束。
          const w = waitApproval;
          waitApproval = null;
          w.resolve("deny");
        }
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

  async function runTurn(wsRef, turnId, sessionId, promptText) {
    const next = () => ++seq;

    send(makeEvent(next(), turnId, "turn.start", { sessionId, prompt: promptText }));
    send(makeEvent(next(), turnId, "reasoning.delta", { text: "用户想查看仓库状态；先跑 git status……" }));
    send(makeEvent(next(), turnId, "reasoning.delta", { text: "需要 shell 权限，按 ask 模式请求批准。" }));

    for (const chunk of DELTAS) {
      if (aborted) break;
      await sleep(90);
      send(makeEvent(next(), turnId, "assistant.delta", { text: chunk }));
    }
    if (aborted) return finishTurn(turnId, sessionId);

    // 一次工具调用 + 一次审批。
    send(makeEvent(next(), turnId, "tool.start", { name: "run_shell", params: { command: "git status" } }));
    await sleep(150);

    send({ ...APPROVAL_SAMPLE }); // approval.request（顶层帧）
    send(makeEvent(next(), turnId, "approval.request", { ...APPROVAL_SAMPLE }));

    const decision = await new Promise((resolve) => {
      waitApproval = { resolve };
    });
    send(makeEvent(next(), turnId, "approval.resolved", { id: APPROVAL_SAMPLE.id, decision }));

    if (decision === "deny") {
      send(makeEvent(next(), turnId, "tool.end", {
        name: "run_shell",
        error: "用户拒绝了该操作",
      }));
      send(makeEvent(next(), turnId, "assistant.delta", { text: "\n\n该操作已被你拒绝，我先不执行。" }));
      return finishTurn(turnId, sessionId);
    }

    await sleep(300);
    send(makeEvent(next(), turnId, "tool.end", {
      name: "run_shell",
      result: "On branch desktop/w0-w1\nChanges not staged for commit:\n  modified: desktop/src/App.tsx",
    }));

    for (const chunk of FOLLOWUP) {
      if (aborted) break;
      await sleep(60);
      send(makeEvent(next(), turnId, "assistant.delta", { text: chunk }));
    }

    await finishTurn(turnId, sessionId);
  }

  async function finishTurn(turnId, sessionId) {
    send(makeEvent(++seq, turnId, "assistant.done", {}));
    send(makeEvent(++seq, turnId, "usage", { inputTokens: 128, outputTokens: 256, totalTokens: 384 }));
    send(makeEvent(++seq, turnId, "turn.end", { sessionId }));
    streaming = false;
    console.log(`[mock-ws] 回合 ${turnId} 结束（seq=${seq}${aborted ? "，被中止" : ""}）`);
  }

  ws.on("close", () => {
    if (waitApproval) {
      const w = waitApproval;
      waitApproval = null;
      w.resolve("deny");
    }
  });
});
