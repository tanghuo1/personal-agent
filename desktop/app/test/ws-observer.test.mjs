// ws-observer 的离线协议测试：用 node:net 起一个本地假服务端，不访问外网。
import assert from "node:assert/strict";
import { createServer } from "node:net";
import { createHash } from "node:crypto";
import { test } from "node:test";

import { connectWs, MAX_FRAME_BYTES } from "../ws-observer.mjs";

const GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

/** 按 RFC6455 计算服务端应返回的 Sec-WebSocket-Accept。 */
function acceptKey(key) {
  return createHash("sha1").update(key + GUID).digest("base64");
}

function handshakeResponse(key, accept = acceptKey(key)) {
  return (
    "HTTP/1.1 101 Switching Protocols\r\n" +
    "Upgrade: websocket\r\n" +
    "Connection: Upgrade\r\n" +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
  );
}

/** 服务端→客户端的帧（不掩码）。 */
function serverFrame(opcode, payload, fin = true) {
  const length = payload.length;
  let header;
  if (length < 126) {
    header = Buffer.from([(fin ? 0x80 : 0) | opcode, length]);
  } else if (length < 65536) {
    header = Buffer.alloc(4);
    header[0] = (fin ? 0x80 : 0) | opcode;
    header[1] = 126;
    header.writeUInt16BE(length, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = (fin ? 0x80 : 0) | opcode;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(length), 2);
  }
  return Buffer.concat([header, payload]);
}

/** 只构造 64 位长度头的帧（用于“声明超大负载但一个字节都不发”）。 */
function declaredFrameHeader(opcode, declaredLength) {
  const header = Buffer.alloc(10);
  header[0] = 0x80 | opcode;
  header[1] = 127;
  header.writeBigUInt64BE(BigInt(declaredLength), 2);
  return header;
}

/**
 * 从缓冲区里读一个帧；数据不完整返回 null。
 * 用于读取客户端发来的帧（必须带掩码）。
 */
function readFrame(buffer) {
  if (buffer.length < 2) return null;
  const first = buffer[0];
  const second = buffer[1];
  const fin = (first & 0x80) !== 0;
  const opcode = first & 0x0f;
  const masked = (second & 0x80) !== 0;
  let length = second & 0x7f;
  let offset = 2;
  if (length === 126) {
    if (buffer.length < 4) return null;
    length = buffer.readUInt16BE(2);
    offset = 4;
  } else if (length === 127) {
    if (buffer.length < 10) return null;
    const declared = buffer.readBigUInt64BE(2);
    if (declared > BigInt(Number.MAX_SAFE_INTEGER)) return null;
    length = Number(declared);
    offset = 10;
  }
  let maskKey = null;
  if (masked) {
    if (buffer.length < offset + 4) return null;
    maskKey = buffer.subarray(offset, offset + 4);
    offset += 4;
  }
  if (buffer.length < offset + length) return null;
  let payload = buffer.subarray(offset, offset + length);
  if (maskKey) {
    payload = Buffer.from(payload).map((byte, index) => byte ^ maskKey[index % 4]);
  }
  return { fin, opcode, masked, payload, rest: buffer.subarray(offset + length) };
}

/**
 * 本地假 WebSocket 服务端。
 * - respond(key, head) 可定制握手响应（默认是合法 101）。
 * - onOpen(ctx) 在发出握手响应后调用，ctx.send 可推帧，ctx.nextFrame 读客户端帧。
 */
function createPeer({ respond, onOpen } = {}) {
  const sockets = new Set();
  const server = createServer((socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    // 测试里客户端可能直接断开，避免 error 事件冒泡。
    socket.on("error", () => {});

    let buffer = Buffer.alloc(0);
    let upgraded = false;
    const frames = [];
    let frameWaiter = null;

    const flushFrames = () => {
      for (;;) {
        const frame = readFrame(buffer);
        if (!frame) return;
        buffer = frame.rest;
        const decoded = {
          fin: frame.fin,
          opcode: frame.opcode,
          masked: frame.masked,
          payload: frame.payload,
        };
        if (frameWaiter) {
          const resolve = frameWaiter;
          frameWaiter = null;
          resolve(decoded);
        } else {
          frames.push(decoded);
        }
      }
    };

    const ctx = {
      socket,
      send: (frame) => socket.write(frame),
      nextFrame: () =>
        new Promise((resolve) => {
          if (frames.length) {
            resolve(frames.shift());
          } else {
            frameWaiter = resolve;
          }
        }),
    };

    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      if (!upgraded) {
        const headerEnd = buffer.indexOf("\r\n\r\n");
        if (headerEnd === -1) return;
        const head = buffer.subarray(0, headerEnd).toString("utf8");
        buffer = buffer.subarray(headerEnd + 4);
        const key = /^Sec-WebSocket-Key:\s*(.+)$/im.exec(head)?.[1]?.trim() ?? "";
        upgraded = true;
        socket.write(respond ? respond(key, head) : handshakeResponse(key));
        onOpen?.(ctx);
      }
      flushFrames();
    });
  });

  const ready = new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      server.removeListener("error", reject);
      resolve();
    });
  });

  return {
    ready,
    port: () => server.address().port,
    close: () =>
      new Promise((resolve) => {
        for (const socket of sockets) socket.destroy();
        server.close(() => resolve());
      }),
  };
}

test("握手成功并收到文本消息", { timeout: 5000 }, async (t) => {
  const peer = createPeer({
    onOpen: (ctx) => ctx.send(serverFrame(0x1, Buffer.from('{"type":"snapshot"}'))),
  });
  t.after(peer.close);
  await peer.ready;

  const ws = await connectWs("127.0.0.1", peer.port(), "/ws");
  try {
    const message = await new Promise((resolve) => ws.onMessage(resolve));
    assert.equal(message, '{"type":"snapshot"}');
  } finally {
    ws.close();
  }
});

test("Sec-WebSocket-Accept 不匹配时拒绝连接", { timeout: 5000 }, async (t) => {
  const peer = createPeer({
    respond: (key) => handshakeResponse(key, "invalid-accept-value"),
  });
  t.after(peer.close);
  await peer.ready;

  await assert.rejects(connectWs("127.0.0.1", peer.port(), "/ws"), /Sec-WebSocket-Accept/);
});

test("声明超过上限的帧时断开并触发 onClose", { timeout: 5000 }, async (t) => {
  const peer = createPeer({
    // 只发帧头声明 MAX_FRAME_BYTES + 1，不发送任何负载。
    onOpen: (ctx) => ctx.send(declaredFrameHeader(0x1, MAX_FRAME_BYTES + 1)),
  });
  t.after(peer.close);
  await peer.ready;

  const ws = await connectWs("127.0.0.1", peer.port(), "/ws");
  const closed = await new Promise((resolve) => {
    const timer = setTimeout(() => resolve("timeout"), 3000);
    ws.onClose(() => {
      clearTimeout(timer);
      resolve("closed");
    });
  });
  assert.equal(closed, "closed");
});

test("收到 ping 时回复带掩码的 pong", { timeout: 5000 }, async (t) => {
  const payload = Buffer.from("heartbeat");
  let ctx;
  const peer = createPeer({
    onOpen: (connection) => {
      ctx = connection;
      connection.send(serverFrame(0x9, payload));
    },
  });
  t.after(peer.close);
  await peer.ready;

  const ws = await connectWs("127.0.0.1", peer.port(), "/ws");
  try {
    const frame = await ctx.nextFrame();
    assert.equal(frame.opcode, 0xa);
    assert.equal(frame.masked, true);
    assert.deepEqual(frame.payload, payload);
  } finally {
    ws.close();
  }
});
