// 极简 RFC6455 WebSocket 客户端（主进程用）：只为通知观察者服务。
//
// 为什么不用全局 WebSocket：Electron 33 自带 Node 20，没有稳定的全局
// WebSocket（Node 22 才默认开启），引 ws 依赖又只为一条连接。这里只实现
// 握手 + 文本帧收发：客户端帧必须掩码、服务端帧不掩码；ping 自动回 pong；
// close 帧直接断开。二进制/分片帧不会出现（daemon 只发 JSON 文本）。
//
// 加固：握手有超时与响应头上限，单帧/重组消息有负载上限。违反上限时不再
// 继续缓冲数据，直接断开并通知 onClose，避免恶意或失控服务端撑爆内存。

import { createHash, randomBytes } from "node:crypto";
import { connect } from "node:net";

const OPCODE_CONTINUATION = 0x0;
const OPCODE_TEXT = 0x1;
const OPCODE_CLOSE = 0x8;
const OPCODE_PING = 0x9;
const OPCODE_PONG = 0xa;
const GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

/** 握手超时（毫秒）：连上但迟迟不返回 101 时主动放弃。 */
export const HANDSHAKE_TIMEOUT_MS = 10_000;
/** 握手响应头大小上限（字节）：超过即视为非法响应。 */
export const MAX_HANDSHAKE_BYTES = 64 * 1024;
/** 单帧负载上限，同时也是分片重组后的整条消息上限（字节）。 */
export const MAX_FRAME_BYTES = 8 * 1024 * 1024;

/** 建立连接并完成 HTTP Upgrade 握手；返回帧收发接口。 */
export function connectWs(host, port, path) {
  return new Promise((resolve, reject) => {
    const socket = connect(port, host);
    const key = randomBytes(16).toString("base64");
    const expectedAccept = createHash("sha1").update(key + GUID).digest("base64");
    let buffer = Buffer.alloc(0);
    let handshakeDone = false;
    // 握手阶段只允许 reject 一次；成功后不再走 fail。
    let settled = false;
    let handler = null;
    let fragments = [];
    let fragmentsBytes = 0;
    // 远端关闭（收到 close 帧、连接断开或协议违规）时回调；主动 close() 不触发。
    let closeHandler = null;
    let closed = false;
    let handshakeTimer = null;
    // 握手后的第一帧可能在同一 chunk 里到达，早于调用方注册 onMessage：
    // 先排队，注册时一次性交付，避免丢掉 welcome / snapshot。
    const pendingMessages = [];

    const clearHandshakeTimer = () => {
      if (handshakeTimer !== null) {
        clearTimeout(handshakeTimer);
        handshakeTimer = null;
      }
    };

    const cleanup = () => {
      clearHandshakeTimer();
      socket.removeAllListeners();
      socket.destroy();
    };

    const notifyClosed = () => {
      if (closed) return;
      closed = true;
      const callback = closeHandler;
      closeHandler = null;
      if (callback) callback();
    };

    const fail = (error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };

    // 握手完成后的协议违规：断开并通知观察者（复用 onClose 重连路径）。
    const abortConnection = () => {
      cleanup();
      notifyClosed();
    };

    const deliver = (payload) => {
      const text = payload.toString("utf8");
      if (handler) {
        handler(text);
      } else {
        pendingMessages.push(text);
      }
    };

    /** 解析服务端帧：FIN+text 交付；ping 回 pong；close 断开。 */
    const consumeFrames = () => {
      while (handshakeDone && buffer.length >= 2) {
        const first = buffer[0];
        const second = buffer[1];
        const fin = (first & 0x80) !== 0;
        const opcode = first & 0x0f;
        const masked = (second & 0x80) !== 0;
        const len = second & 0x7f;
        let offset = 2;
        let payloadLen = len;
        if (len === 126) {
          if (buffer.length < 4) return;
          payloadLen = buffer.readUInt16BE(2);
          offset = 4;
        } else if (len === 127) {
          if (buffer.length < 10) return;
          // 先按 BigInt 比较，避免把超大值转成 Number 后丢精度。
          const declared = buffer.readBigUInt64BE(2);
          if (declared > BigInt(MAX_FRAME_BYTES)) {
            abortConnection();
            return;
          }
          payloadLen = Number(declared);
          offset = 10;
        }
        // 在等待负载之前就检查声明长度，绝不按超大长度继续缓冲。
        if (payloadLen > MAX_FRAME_BYTES) {
          abortConnection();
          return;
        }
        let maskKey = null;
        if (masked) {
          if (buffer.length < offset + 4) return;
          maskKey = buffer.subarray(offset, offset + 4);
          offset += 4;
        }
        if (buffer.length < offset + payloadLen) return;
        let payload = buffer.subarray(offset, offset + payloadLen);
        if (maskKey) {
          payload = Buffer.from(payload).map((byte, index) => byte ^ maskKey[index % 4]);
        }
        buffer = buffer.subarray(offset + payloadLen);

        if (opcode === OPCODE_TEXT || opcode === OPCODE_CONTINUATION) {
          fragmentsBytes += payload.length;
          if (fragmentsBytes > MAX_FRAME_BYTES) {
            abortConnection();
            return;
          }
          fragments.push(payload);
          if (!fin) continue;
          const whole = Buffer.concat(fragments);
          fragments = [];
          fragmentsBytes = 0;
          deliver(whole);
        } else if (opcode === OPCODE_PING) {
          socket.write(encodeFrame(OPCODE_PONG, payload, true));
        } else if (opcode === OPCODE_CLOSE) {
          cleanup();
          notifyClosed();
          return;
        }
      }
    };

    handshakeTimer = setTimeout(() => {
      fail(new Error("WebSocket 握手超时"));
    }, HANDSHAKE_TIMEOUT_MS);

    socket.on("error", (error) => {
      if (handshakeDone) {
        abortConnection();
      } else {
        fail(error);
      }
    });
    socket.on("close", () => {
      if (!handshakeDone) {
        fail(new Error("WebSocket 连接在握手前关闭"));
        return;
      }
      cleanup();
      notifyClosed();
    });
    socket.on("connect", () => {
      socket.write(
        `GET ${path} HTTP/1.1\r\n` +
          `Host: ${host}:${port}\r\n` +
          "Upgrade: websocket\r\n" +
          "Connection: Upgrade\r\n" +
          `Sec-WebSocket-Key: ${key}\r\n` +
          "Sec-WebSocket-Version: 13\r\n\r\n",
      );
    });
    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      if (!handshakeDone) {
        const headerEnd = buffer.indexOf("\r\n\r\n");
        if (headerEnd === -1) {
          // 迟迟等不到完整响应头也不能无限累积。
          if (buffer.length > MAX_HANDSHAKE_BYTES) {
            fail(new Error("WebSocket 握手头超过上限"));
          }
          return;
        }
        if (headerEnd > MAX_HANDSHAKE_BYTES) {
          fail(new Error("WebSocket 握手头超过上限"));
          return;
        }
        const header = buffer.subarray(0, headerEnd).toString("utf8");
        const status = header.split("\r\n", 1)[0];
        const accept = header
          .split("\r\n")
          .find((line) => line.toLowerCase().startsWith("sec-websocket-accept:"));
        if (!/^HTTP\/1\.1 101/.test(status) || !accept) {
          fail(new Error(`WebSocket 握手失败：${status}`));
          return;
        }
        if (accept.slice(accept.indexOf(":") + 1).trim() !== expectedAccept) {
          fail(new Error("WebSocket 握手校验失败（Sec-WebSocket-Accept 不符）"));
          return;
        }
        handshakeDone = true;
        settled = true;
        clearHandshakeTimer();
        buffer = buffer.subarray(headerEnd + 4);
        resolve({
          send: (text) => socket.write(encodeFrame(OPCODE_TEXT, Buffer.from(text, "utf8"), true)),
          onMessage: (callback) => {
            handler = callback;
            while (pendingMessages.length) {
              handler(pendingMessages.shift());
            }
          },
          onClose: (callback) => {
            // 已断开时立即回调 —— 观察者据此重连，不会静默掉线。
            if (closed) {
              callback();
            } else {
              closeHandler = callback;
            }
          },
          close: () => {
            // 主动关闭不触发 onClose：由调用方自己决定下一步。
            closed = true;
            try {
              if (!socket.destroyed) {
                socket.write(encodeFrame(OPCODE_CLOSE, Buffer.alloc(0), true));
              }
            } finally {
              cleanup();
            }
          },
        });
      }
      consumeFrames();
    });
  });
}

/** 拼一个帧；客户端→服务端必须掩码。 */
function encodeFrame(opcode, payload, mask = false) {
  let header;
  if (payload.length < 126) {
    header = Buffer.alloc(2);
    header[1] = payload.length;
  } else if (payload.length < 65536) {
    header = Buffer.alloc(4);
    header[1] = 126;
    header.writeUInt16BE(payload.length, 2);
  } else {
    header = Buffer.alloc(10);
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(payload.length), 2);
  }
  header[0] = 0x80 | opcode;
  if (!mask) return Buffer.concat([header, payload]);

  header[1] |= 0x80;
  const maskKey = randomBytes(4);
  const masked = Buffer.from(payload).map((byte, index) => byte ^ maskKey[index % 4]);
  return Buffer.concat([header, maskKey, masked]);
}
