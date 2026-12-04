import assert from "node:assert/strict";
import { test } from "node:test";
import { classifyNavigation, NavigationKind } from "../navigation-policy.mjs";

const DAEMON_URL = "http://127.0.0.1:45123/";
const ERROR_PAGE_URL = "file:///D:/repo/desktop/app/error.html";

function classify(url, options = {}) {
  return classifyNavigation(url, {
    daemonUrl: DAEMON_URL,
    errorPageUrl: ERROR_PAGE_URL,
    ...options,
  });
}

function kindOf(url, options) {
  return classify(url, options).kind;
}

test("当前守护进程 origin 视为内部导航", () => {
  for (const url of [
    "http://127.0.0.1:45123/",
    "http://127.0.0.1:45123/index.html",
    "http://127.0.0.1:45123/chat?session=1#message-2",
    "http://127.0.0.1:45123/#/settings",
  ]) {
    assert.equal(kindOf(url), NavigationKind.INTERNAL, url);
  }
});

test("外部 https 判定为可外部打开", () => {
  const verdict = classify("https://example.com/docs?q=1#intro");
  assert.equal(verdict.kind, NavigationKind.EXTERNAL_ALLOWED);
  assert.equal(verdict.url, "https://example.com/docs?q=1#intro");
});

test("外部 http 一律阻止（不会交给系统浏览器）", () => {
  assert.equal(kindOf("http://example.com/"), NavigationKind.EXTERNAL_BLOCKED);
  assert.equal(kindOf("http://127.0.0.1:45124/"), NavigationKind.EXTERNAL_BLOCKED);
  assert.equal(kindOf("http://localhost:45123/"), NavigationKind.EXTERNAL_BLOCKED);
});

test("origin 仿冒地址被阻止", () => {
  for (const url of [
    "http://127.0.0.1.evil:45123/",
    "http://127.0.0.1.evil/",
    "http://127.0.0.1@evil.com/",
    "http://user@127.0.0.1.evil:45123/",
  ]) {
    assert.equal(kindOf(url), NavigationKind.EXTERNAL_BLOCKED, url);
  }
  // 仿冒域名的 https 地址永远不是内部导航（只可能作为外部链接打开）。
  assert.notEqual(
    kindOf("https://127.0.0.1.evil:45123/"),
    NavigationKind.INTERNAL,
  );
});

test("file: / data: / javascript: 等协议被阻止", () => {
  for (const url of [
    "file:///C:/Windows/System32/drivers/etc/hosts",
    "file:///D:/repo/desktop/app/other.html",
    "data:text/html,<h1>x</h1>",
    "javascript:alert(1)",
    "mailto:someone@example.com",
    "ftp://example.com/file",
    "about:blank",
  ]) {
    assert.equal(kindOf(url), NavigationKind.EXTERNAL_BLOCKED, url);
  }
});

test("壳自身 error.html 放行，查询串与 #retry 不影响", () => {
  for (const url of [
    ERROR_PAGE_URL,
    "file:///D:/repo/desktop/app/error.html?reason=boom&mode=error",
    "file:///D:/repo/desktop/app/error.html?reason=boom#retry",
  ]) {
    assert.equal(kindOf(url), NavigationKind.INTERNAL, url);
  }
});

test("未提供 errorPageUrl 时不放行任何 file: URL", () => {
  assert.equal(kindOf(ERROR_PAGE_URL, { errorPageUrl: "" }), NavigationKind.EXTERNAL_BLOCKED);
});

test("未连接守护进程时没有内部 origin", () => {
  assert.equal(kindOf(DAEMON_URL, { daemonUrl: "" }), NavigationKind.EXTERNAL_BLOCKED);
});

test("无法解析的地址按阻止处理", () => {
  for (const url of ["", "   ", "not a url", "//example.com/x", undefined, null]) {
    assert.equal(kindOf(url), NavigationKind.EXTERNAL_BLOCKED, String(url));
  }
});

test("返回值始终带有 url 与 reason，便于写日志", () => {
  for (const url of [
    "http://127.0.0.1:45123/",
    "https://example.com/",
    "http://example.com/",
    "javascript:alert(1)",
  ]) {
    const verdict = classify(url);
    assert.equal(typeof verdict.url, "string");
    assert.equal(typeof verdict.reason, "string");
    assert.ok(verdict.reason.length > 0);
  }
});
