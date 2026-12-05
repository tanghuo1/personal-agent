/** 工具结果解析：把工具卡里的 JSON 字符串还原成可渲染结构。 */

export interface SearchHit {
  title: string;
  url: string;
  snippet: string;
  published?: string;
}

export interface ParsedSearch {
  provider: string;
  query: string;
  results: SearchHit[];
}

export interface ParsedDownload {
  filename: string;
  path: string;
  bytes: number;
  sha256: string;
  contentType: string;
  url: string;
  finalUrl: string;
}

function asObject(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : null;
}

/** 解析 web_search 的 result 字符串；非 JSON / 非搜索结构返回 null。 */
export function parseSearchResult(raw: string | undefined): ParsedSearch | null {
  if (!raw) return null;
  let root: unknown;
  try {
    root = JSON.parse(raw);
  } catch {
    return null;
  }
  const body = asObject(root);
  if (!body) return null;
  const data = asObject(body.data) ?? body;
  const rows = Array.isArray(data.results) ? data.results : null;
  if (!rows) return null;
  const results: SearchHit[] = [];
  for (const row of rows) {
    const item = asObject(row);
    if (!item) continue;
    const url = typeof item.url === "string" ? item.url.trim() : "";
    if (!url) continue;
    const title = typeof item.title === "string" && item.title.trim() ? item.title.trim() : url;
    const snippet = typeof item.snippet === "string" ? item.snippet : "";
    results.push({
      title,
      url,
      snippet,
      published: typeof item.published === "string" ? item.published : undefined,
    });
  }
  return {
    provider: typeof data.provider === "string" ? data.provider : "",
    query: typeof data.query === "string" ? data.query : "",
    results,
  };
}

/** 只放行 http/https，避免把工具结果里的任意 scheme 当作可点击链接。 */
function httpUrl(value: unknown): string {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  return /^https?:\/\//i.test(trimmed) ? trimmed : "";
}

/** 解析 download_url 的 result 字符串；非 JSON / 非下载结构返回 null。 */
export function parseDownloadResult(raw: string | undefined): ParsedDownload | null {
  if (!raw) return null;
  let root: unknown;
  try {
    root = JSON.parse(raw);
  } catch {
    return null;
  }
  const body = asObject(root);
  if (!body) return null;
  const data = asObject(body.data) ?? body;
  const filename = typeof data.filename === "string" ? data.filename.trim() : "";
  const bytes = data.bytes;
  if (!filename || typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return null;
  return {
    filename,
    path: typeof data.path === "string" ? data.path : "",
    bytes,
    sha256: typeof data.sha256 === "string" ? data.sha256 : "",
    contentType: typeof data.content_type === "string" ? data.content_type : "",
    url: httpUrl(data.url),
    finalUrl: httpUrl(data.final_url) || httpUrl(data.url),
  };
}
