// B00 red reproduction: short-lived healthy connections refill the restart budget.
//
// desktop/app/main.mjs calls restartPolicy.reset() as soon as a health check
// succeeds (connectToDaemon). If the daemon crashes again a few seconds later,
// that short health window is enough to erase the rolling 5-minute budget, so a
// crash loop can auto-restart forever instead of stopping after 3 attempts.
//
// This test drives the pure policy exactly like main.mjs does:
//   crash -> plan(at) -> consume(at) -> restart -> health OK -> reset() -> crash
// Expected secure behavior: reset() only after *sustained* health may clear the
// budget; a short-lived healthy connection must leave the rolling window intact.
//
// Current behavior: reset() clears every attempt, attempts run forever, so this
// test fails with the observed (unbounded) plan trace.

import test from "node:test";
import assert from "node:assert/strict";

import {
  createRestartPolicy,
  DEFAULT_RESTART_LIMIT,
  DEFAULT_RESTART_WINDOW_MS,
} from "../../desktop/app/daemon-restart-policy.mjs";

const SECOND_MS = 1000;
// Crash detection + backoff + daemon start + connection + health check.
const RESTART_OVERHEAD_MS = 9 * SECOND_MS;
// Health check passes, then the daemon crashes again 3s later.
const SHORT_HEALTH_MS = 3 * SECOND_MS;
const RESTART_CYCLE_MS = RESTART_OVERHEAD_MS + SHORT_HEALTH_MS;
// 24 * 12s = 288s, comfortably inside one 5-minute window.
const CYCLES = Math.floor(DEFAULT_RESTART_WINDOW_MS / RESTART_CYCLE_MS) - 1;

test("RED: a short-lived healthy connection must not refill the rolling restart budget", () => {
  const policy = createRestartPolicy();
  const t0 = Date.UTC(2026, 0, 1, 0, 0, 0);
  const allowedAt = [];
  const trace = [];

  for (let i = 0; i < CYCLES; i += 1) {
    const crashAt = t0 + i * RESTART_CYCLE_MS;
    const plan = policy.plan(crashAt);
    trace.push(
      `#${i + 1} t=+${((crashAt - t0) / SECOND_MS).toFixed(0)}s ` +
        `allowed=${plan.allowed} attempt=${plan.attempt} count=${policy.count(crashAt)}`,
    );
    if (!plan.allowed) break;
    assert.equal(policy.consume(crashAt), true, "consume must succeed when plan() allowed");
    allowedAt.push(crashAt);
    // Restart succeeds, checkDaemonHealth() passes at crashAt + overhead, and
    // main.mjs calls reset(). The daemon crashes again SHORT_HEALTH_MS later,
    // i.e. at the next iteration's crashAt.
    policy.reset();
  }

  const after = t0 + CYCLES * RESTART_CYCLE_MS;
  const next = policy.plan(after);
  const windowMinutes = DEFAULT_RESTART_WINDOW_MS / 60000;
  const summary = [
    `Expected: at most ${DEFAULT_RESTART_LIMIT} automatic restarts in any rolling ` +
      `${windowMinutes}-minute window; a healthy connection that precedes the next ` +
      `crash by only ${SHORT_HEALTH_MS / SECOND_MS}s must not clear the budget.`,
    `Actual: ${allowedAt.length} automatic restarts were allowed within ` +
      `${((after - t0) / 60000).toFixed(1)} minutes; after the last reset() ` +
      `policy.count()=${policy.count(after)} and next plan.allowed=${next.allowed}.`,
    "Observed plan() sequence:",
    ...trace,
  ].join("\n");

  assert.equal(
    allowedAt.length,
    DEFAULT_RESTART_LIMIT,
    `Restart budget was refilled by short-lived health connections.\n${summary}`,
  );
  assert.equal(
    next.allowed,
    false,
    `The next automatic restart must be denied once the window budget is used.\n${summary}`,
  );
});

// Control: the rolling window itself works; the defect is reset() on short health.
test("control: without reset(), the policy stops after the configured limit", () => {
  const policy = createRestartPolicy();
  const t0 = Date.UTC(2026, 0, 1, 0, 0, 0);

  for (let i = 0; i < DEFAULT_RESTART_LIMIT; i += 1) {
    assert.equal(policy.plan(t0 + i * 1000).allowed, true);
    assert.equal(policy.consume(t0 + i * 1000), true);
  }
  assert.equal(policy.consume(t0 + DEFAULT_RESTART_LIMIT * 1000), false);
  assert.equal(policy.plan(t0 + DEFAULT_RESTART_LIMIT * 1000).allowed, false);
  assert.equal(policy.count(t0 + DEFAULT_RESTART_LIMIT * 1000), DEFAULT_RESTART_LIMIT);
});
