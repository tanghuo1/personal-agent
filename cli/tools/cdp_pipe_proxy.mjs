#!/usr/bin/env node
'use strict';

// Authenticated local CDP transport for tools/browser_tool.py.
//
// Chrome is started with `--remote-debugging-pipe`, which exposes the DevTools
// protocol on two inherited file descriptors (fd3 = commands in, fd4 = events
// out). Those descriptors are private to this helper: no TCP listener, no
// DevToolsActivePort file, no WebSocket endpoint.
//
// Wire format (both directions): UTF-8 JSON frames terminated by a NUL byte.
// The parent (Python) writes frames to this process's stdin and reads frames
// from its stdout. This helper relays them verbatim to/from the Chrome child.
//
// Usage: node cdp_pipe_proxy.mjs '<json config>'
//   config = {"chrome": "<executable>", "args": [...], "env": {...}}

import { spawn } from 'node:child_process';

const configRaw = process.argv[2];
if (!configRaw) {
  process.stderr.write('cdp_pipe_proxy: missing JSON config argument\n');
  process.exit(2);
}

let config;
try {
  config = JSON.parse(configRaw);
} catch (error) {
  process.stderr.write(`cdp_pipe_proxy: invalid JSON config: ${error}\n`);
  process.exit(2);
}

const chromePath = config && config.chrome;
const chromeArgs = config && config.args;
if (typeof chromePath !== 'string' || !chromePath || !Array.isArray(chromeArgs)) {
  process.stderr.write('cdp_pipe_proxy: config requires chrome (string) and args (array)\n');
  process.exit(2);
}

const NUL = Buffer.from([0]);
const MAX_BUFFER_BYTES = 64 * 1024 * 1024;

function toBuffer(chunk) {
  return Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), 'utf8');
}

// Chrome's DevTools pipe is fd3 (parent -> Chrome) and fd4 (Chrome -> parent).
// Node's `pipe` stdio entries expose those descriptors as duplex streams.
const chrome = spawn(chromePath, chromeArgs, {
  stdio: ['ignore', 'ignore', 'inherit', 'pipe', 'pipe'],
  env: config.env && typeof config.env === 'object' ? config.env : process.env,
  windowsHide: true,
});

if (chrome.pid) {
  process.stderr.write(`cdp_pipe_proxy: spawned Chrome pid=${chrome.pid}\n`);
}

const commandStream = chrome.stdio[3];
const eventStream = chrome.stdio[4];

let shuttingDown = false;
let chromeExited = false;

function log(line) {
  try {
    process.stderr.write(`cdp_pipe_proxy: ${line}\n`);
  } catch (error) {
    // stderr closed; nothing else to do.
  }
}

function finish(code, reason) {
  if (shuttingDown) return;
  shuttingDown = true;
  if (reason) log(reason);
  try {
    process.stdin.pause();
  } catch (error) {}
  try {
    if (commandStream) commandStream.end();
  } catch (error) {}
  // Chrome normally exits on its own once fd3 closes. Give it a short grace
  // period, then force termination so a stuck renderer cannot orphan Chrome.
  const deadline = Date.now() + 2000;
  const poll = setInterval(() => {
    if (chromeExited || chrome.exitCode !== null || Date.now() >= deadline) {
      clearInterval(poll);
      if (!chromeExited && chrome.exitCode === null) {
        try {
          chrome.kill();
        } catch (error) {}
      }
      setTimeout(() => process.exit(code), 50);
    }
  }, 50);
}

chrome.on('error', (error) => {
  log(`failed to start Chrome: ${error && error.message ? error.message : error}`);
  finish(3, 'chrome spawn failed');
});

chrome.on('exit', (code, signal) => {
  chromeExited = true;
  log(`Chrome exited (code=${code} signal=${signal || 'none'})`);
  process.exit(code === null || code === undefined ? 0 : code);
});

if (commandStream) {
  commandStream.on('error', (error) => {
    finish(4, `command pipe error: ${error && error.message ? error.message : error}`);
  });
} else {
  finish(4, 'Chrome did not expose fd3');
}

if (eventStream) {
  eventStream.on('error', (error) => {
    finish(5, `event pipe error: ${error && error.message ? error.message : error}`);
  });
} else {
  finish(5, 'Chrome did not expose fd4');
}

// Parent -> Chrome.
let inbound = Buffer.alloc(0);
process.stdin.on('data', (chunk) => {
  if (shuttingDown || !commandStream) return;
  inbound = Buffer.concat([inbound, toBuffer(chunk)]);
  if (inbound.length > MAX_BUFFER_BYTES) {
    finish(6, 'inbound frame buffer exceeded limit');
    return;
  }
  let index = inbound.indexOf(0);
  while (index >= 0) {
    const frame = inbound.subarray(0, index);
    inbound = inbound.subarray(index + 1);
    if (frame.length > 0) {
      try {
        commandStream.write(frame);
        commandStream.write(NUL);
      } catch (error) {
        finish(7, `failed writing to Chrome: ${error && error.message ? error.message : error}`);
        return;
      }
    }
    index = inbound.indexOf(0);
  }
});

process.stdin.on('end', () => {
  finish(0, 'parent closed stdin');
});

process.stdin.on('error', () => {
  finish(0, 'parent stdin error');
});

// Chrome -> parent.
let outbound = Buffer.alloc(0);
if (eventStream) {
  eventStream.on('data', (chunk) => {
    outbound = Buffer.concat([outbound, toBuffer(chunk)]);
    if (outbound.length > MAX_BUFFER_BYTES) {
      finish(8, 'outbound frame buffer exceeded limit');
      return;
    }
    let index = outbound.indexOf(0);
    while (index >= 0) {
      const frame = outbound.subarray(0, index);
      outbound = outbound.subarray(index + 1);
      if (frame.length > 0) {
        try {
          process.stdout.write(frame);
          process.stdout.write(NUL);
        } catch (error) {
          finish(9, `failed writing to parent: ${error && error.message ? error.message : error}`);
          return;
        }
      }
      index = outbound.indexOf(0);
    }
  });
}

for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
  process.on(signal, () => {
    finish(0, `received ${signal}`);
  });
}
