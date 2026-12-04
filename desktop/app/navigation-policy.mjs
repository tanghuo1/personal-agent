// 导航策略：纯函数、不依赖 Electron，便于用 node --test 直接覆盖。
//
// 主窗口只允许两处「应用内」导航：
//   1. 当前守护进程的 origin（http://127.0.0.1:<port>）—— 页面、前端路由、hash 均在此列；
//   2. 壳自身的 error.html（file:）—— 错误页的查询串 / #retry 不变。
// 其余目标一律记为外部：
//   - external-allowed：仅 https:，可以交给系统浏览器打开；
//   - external-blocked：http:、file:、data:、javascript: 以及其它任意协议。
//
// origin 比较而非字符串前缀比较：127.0.0.1.evil、localhost、不同端口都会被拒绝。

export const NavigationKind = Object.freeze({
  INTERNAL: "internal",
  EXTERNAL_ALLOWED: "external-allowed",
  EXTERNAL_BLOCKED: "external-blocked",
});

// WHATWG URL 中 IPv6 主机名带方括号。
const LOOPBACK_HOSTNAMES = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

function parseUrl(value) {
  if (typeof value !== "string" || value.trim() === "") return null;
  try {
    return new URL(value);
  } catch {
    return null;
  }
}

function isLoopbackHost(hostname) {
  return LOOPBACK_HOSTNAMES.has(String(hostname).toLowerCase());
}

/**
 * 比较 file: URL 的路径：忽略查询串与 hash，解码百分号转义；Windows 盘符路径
 * 大小写不敏感，统一小写（error.html 的文件名本身固定，不存在误放宽风险）。
 */
function filePathnameKey(url) {
  let pathname = url.pathname;
  try {
    pathname = decodeURIComponent(pathname);
  } catch {
    // 非法转义就按原样比较，至少不会因此放行别的文件。
  }
  if (/^\/[A-Za-z]:[\\/]/.test(pathname)) pathname = pathname.toLowerCase();
  return pathname.replace(/\\/g, "/");
}

function blocked(url, reason) {
  return { kind: NavigationKind.EXTERNAL_BLOCKED, url: url ? url.href : "", reason };
}

function blockedReason(url) {
  switch (url.protocol) {
    case "http:":
      return "外部 HTTP（仅 https 可交给系统浏览器）";
    case "file:":
      return "本地文件";
    case "data:":
      return "data: URL";
    case "javascript:":
      return "javascript: URL";
    default:
      return `不允许的协议 ${url.protocol}`;
  }
}

/**
 * 判定一次导航目标。
 *
 * @param {string} targetUrl 导航/新窗口的目标地址。
 * @param {{ daemonUrl?: string, errorPageUrl?: string }} [options]
 *   daemonUrl   当前守护进程的任一 URL；只有其 origin 被视为内部。
 *   errorPageUrl 壳自身 error.html 的 file: URL；为空则不额外放行 file:。
 * @returns {{ kind: string, url: string, reason: string }}
 *   kind 为 NavigationKind 之一；url 为规范化后的地址（解析失败时为原始输入）。
 */
export function classifyNavigation(targetUrl, options = {}) {
  const raw = typeof targetUrl === "string" ? targetUrl : String(targetUrl ?? "");
  const target = parseUrl(raw);
  if (!target) return blocked(null, `无法解析的 URL：${raw}`);

  const daemon = parseUrl(options.daemonUrl ?? "");
  if (
    daemon &&
    (daemon.protocol === "http:" || daemon.protocol === "https:") &&
    isLoopbackHost(daemon.hostname) &&
    target.origin === daemon.origin
  ) {
    return { kind: NavigationKind.INTERNAL, url: target.href, reason: "本地守护进程页面" };
  }

  if (target.protocol === "file:" && options.errorPageUrl) {
    const errorPage = parseUrl(options.errorPageUrl);
    if (
      errorPage &&
      errorPage.protocol === "file:" &&
      filePathnameKey(target) === filePathnameKey(errorPage)
    ) {
      return { kind: NavigationKind.INTERNAL, url: target.href, reason: "应用内错误页" };
    }
  }

  if (target.protocol === "https:") {
    return { kind: NavigationKind.EXTERNAL_ALLOWED, url: target.href, reason: "外部 HTTPS" };
  }

  return blocked(target, blockedReason(target));
}
