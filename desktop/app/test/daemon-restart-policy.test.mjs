import assert from "node:assert/strict";
import { test } from "node:test";
import {
  classifyExit,
  createRestartPolicy,
  DEFAULT_RESTART_DELAYS_MS,
  DEFAULT_RESTART_LIMIT,
  DEFAULT_RESTART_WINDOW_MS,
  DEFAULT_STABLE_HEALTH_MS,
  ExitKind,
} from "../daemon-restart-policy.mjs";

test("退出分类：正常退出码 0 不自动重启", () => {
  const verdict = classifyExit({ code: 0, signal: null });
  assert.equal(verdict.kind, ExitKind.NORMAL);
  assert.equal(verdict.autoRestart, false);
  assert.equal(verdict.silent, false);
  assert.equal(verdict.code, 0);
  assert.equal(verdict.signal, null);
  assert.match(verdict.detail, /码 0/);
});

test("退出分类：非零退出码视为异常并允许重启", () => {
  const verdict = classifyExit({ code: 1, signal: null });
  assert.equal(verdict.kind, ExitKind.UNEXPECTED);
  assert.equal(verdict.autoRestart, true);
  assert.equal(verdict.code, 1);
  assert.match(verdict.reason, /异常退出/);
  assert.match(verdict.detail, /码 1/);
});

test("退出分类：信号退出视为异常并保留信号", () => {
  const verdict = classifyExit({ code: null, signal: "SIGKILL" });
  assert.equal(verdict.kind, ExitKind.UNEXPECTED);
  assert.equal(verdict.autoRestart, true);
  assert.equal(verdict.signal, "SIGKILL");
  assert.match(verdict.detail, /SIGKILL/);
});

test("退出分类：同时提供 code 与 signal 时两者都保留", () => {
  const verdict = classifyExit({ code: 2, signal: "SIGTERM" });
  assert.equal(verdict.code, 2);
  assert.equal(verdict.signal, "SIGTERM");
  assert.match(verdict.detail, /码 2/);
  assert.match(verdict.detail, /SIGTERM/);
});

test("退出分类：未知退出状态按异常处理", () => {
  const verdict = classifyExit({ code: null, signal: null });
  assert.equal(verdict.kind, ExitKind.UNEXPECTED);
  assert.equal(verdict.autoRestart, true);
  assert.match(verdict.detail, /未知/);
});

test("退出分类：stopping / quitting 永不自动重启", () => {
  for (const flags of [{ stopping: true }, { quitting: true }, { stopping: true, quitting: true }]) {
    const verdict = classifyExit({ code: 1, signal: null, ...flags });
    assert.equal(verdict.kind, ExitKind.NORMAL);
    assert.equal(verdict.autoRestart, false);
    assert.equal(verdict.silent, true);
  }
  const signaled = classifyExit({ code: null, signal: "SIGKILL", quitting: true });
  assert.equal(signaled.kind, ExitKind.NORMAL);
  assert.equal(signaled.autoRestart, false);
});

test("退出分类：显式退出码 0 即使带 quitting=false 也正常", () => {
  const verdict = classifyExit({ code: 0, signal: null, stopping: false, quitting: false });
  assert.equal(verdict.kind, ExitKind.NORMAL);
  assert.equal(verdict.autoRestart, false);
});

test("重启策略：默认 3 次 / 5 分钟 / 1s、2s、4s", () => {
  assert.equal(DEFAULT_RESTART_LIMIT, 3);
  assert.equal(DEFAULT_RESTART_WINDOW_MS, 5 * 60 * 1000);
  assert.deepEqual([...DEFAULT_RESTART_DELAYS_MS], [1000, 2000, 4000]);
});

test("重启策略：plan 预览不占用次数，按 1s→2s→4s 递增", () => {
  const policy = createRestartPolicy();
  const now = 1_000_000;

  const first = policy.plan(now);
  assert.equal(first.allowed, true);
  assert.equal(first.attempt, 1);
  assert.equal(first.maxAttempts, 3);
  assert.equal(first.remaining, 2);
  assert.equal(first.delayMs, 1000);

  // 未 consume 前反复预览仍是第 1 次。
  assert.equal(policy.plan(now).attempt, 1);
  assert.equal(policy.count(now), 0);

  assert.equal(policy.consume(now), true);
  const second = policy.plan(now + 1);
  assert.equal(second.attempt, 2);
  assert.equal(second.delayMs, 2000);

  assert.equal(policy.consume(now + 1), true);
  const third = policy.plan(now + 2);
  assert.equal(third.attempt, 3);
  assert.equal(third.delayMs, 4000);
  assert.equal(third.remaining, 0);

  assert.equal(policy.consume(now + 2), true);
  assert.equal(policy.consume(now + 3), false);

  const exhausted = policy.plan(now + 3);
  assert.equal(exhausted.allowed, false);
  assert.equal(exhausted.delayMs, 0);
  assert.equal(exhausted.remaining, 0);
  assert.equal(policy.count(now + 3), 3);
});

test("重启策略：3 次用尽后窗口内不再放行，窗口滑过后恢复", () => {
  const policy = createRestartPolicy({ windowMs: 5000 });
  const now = 10_000;
  for (let i = 0; i < 3; i += 1) assert.equal(policy.consume(now), true);

  assert.equal(policy.plan(now + 5000 - 1).allowed, false);
  assert.equal(policy.plan(now + 5000).allowed, true);
  assert.equal(policy.plan(now + 5000).attempt, 1);
});

test("重启策略：窗口只统计最近 5 分钟内的尝试", () => {
  const policy = createRestartPolicy({ windowMs: 10_000 });
  const now = 20_000;
  assert.equal(policy.consume(now), true);
  assert.equal(policy.consume(now + 1000), true);
  assert.equal(policy.consume(now + 2000), true);
  assert.equal(policy.plan(now + 3000).allowed, false);
  assert.equal(policy.plan(now + 11_000).allowed, true);
});

test("重启策略：稳定健康窗口默认 60 秒", () => {
  assert.equal(DEFAULT_STABLE_HEALTH_MS, 60_000);
});

test("重启策略：reset 只重置连续失败退避，不清空滚动窗口", () => {
  const policy = createRestartPolicy();
  const now = 30_000;
  policy.consume(now);
  assert.equal(policy.plan(now).delayMs, 2000);

  policy.reset();
  const planned = policy.plan(now);
  assert.equal(planned.allowed, true);
  assert.equal(planned.attempt, 2); // 配额仍记着第一次自动重启
  assert.equal(planned.delayMs, 1000); // 退避回到第一次
  assert.equal(policy.count(now), 1);

  policy.consume(now + 1);
  policy.consume(now + 2);
  assert.equal(policy.plan(now + 2).allowed, false);
  policy.reset();
  assert.equal(policy.count(now + 2), 3);
  assert.equal(policy.plan(now + 2).allowed, false);
});

test("重启策略：连续健康满稳定窗口后 markStable 才清空配额", () => {
  const policy = createRestartPolicy();
  const now = 50_000;
  policy.consume(now);
  policy.consume(now + 1);
  policy.consume(now + 2);
  assert.equal(policy.count(now + 2), 3);
  assert.equal(policy.plan(now + 2).allowed, false);

  policy.markStable();
  assert.equal(policy.count(now + 2), 0);
  const planned = policy.plan(now + 2);
  assert.equal(planned.allowed, true);
  assert.equal(planned.attempt, 1);
  assert.equal(planned.delayMs, 1000);
});

test("重启策略：自定义上限与延迟数组按最后一次延迟封顶", () => {
  const policy = createRestartPolicy({ maxAttempts: 2, delaysMs: [250] });
  const now = 40_000;
  assert.equal(policy.plan(now).delayMs, 250);
  policy.consume(now);
  assert.equal(policy.plan(now).delayMs, 250);
  policy.consume(now);
  assert.equal(policy.plan(now).allowed, false);
});

test("重启策略：非法配置直接报错", () => {
  assert.throws(() => createRestartPolicy({ maxAttempts: 0 }), TypeError);
  assert.throws(() => createRestartPolicy({ windowMs: 0 }), TypeError);
  assert.throws(() => createRestartPolicy({ delaysMs: [] }), TypeError);
  assert.throws(() => createRestartPolicy({ delaysMs: [1000, -1] }), TypeError);
});
