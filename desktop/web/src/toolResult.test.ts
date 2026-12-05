import { describe, expect, it } from "vitest";
import { parseDownloadResult, parseSearchResult } from "./toolResult";

describe("parseSearchResult", () => {
  it("parses nested web_search results", () => {
    const parsed = parseSearchResult(
      JSON.stringify({
        ok: true,
        data: {
          provider: "tavily",
          query: "agent",
          results: [
            { title: "A", url: "https://a.example", snippet: "a", published: "2026-01-01" },
            { title: "", url: "https://b.example", snippet: "" },
          ],
        },
      }),
    );
    expect(parsed?.provider).toBe("tavily");
    expect(parsed?.results).toHaveLength(2);
    expect(parsed?.results[1].title).toBe("https://b.example");
  });

  it("parses direct data shape and drops rows without url", () => {
    const parsed = parseSearchResult(
      JSON.stringify({ results: [{ url: "https://a.example" }, { title: "no-url" }] }),
    );
    expect(parsed?.results).toHaveLength(1);
    expect(parsed?.results[0].url).toBe("https://a.example");
  });

  it("returns null for non-JSON or non-search payloads", () => {
    expect(parseSearchResult(undefined)).toBeNull();
    expect(parseSearchResult("not json")).toBeNull();
    expect(parseSearchResult(JSON.stringify({ ok: false }))).toBeNull();
  });
});

describe("parseDownloadResult", () => {
  it("parses a successful download envelope", () => {
    const parsed = parseDownloadResult(
      JSON.stringify({
        ok: true,
        data: {
          path: "artifacts/sample.bin",
          filename: "sample.bin",
          bytes: 2048,
          sha256: "a".repeat(64),
          content_type: "application/octet-stream",
          url: "https://example.com/sample.bin",
          final_url: "https://cdn.example.com/sample.bin",
        },
      }),
    );
    expect(parsed).toEqual({
      path: "artifacts/sample.bin",
      filename: "sample.bin",
      bytes: 2048,
      sha256: "a".repeat(64),
      contentType: "application/octet-stream",
      url: "https://example.com/sample.bin",
      finalUrl: "https://cdn.example.com/sample.bin",
    });
  });

  it("falls back to the source url and rejects non-http links", () => {
    const plain = parseDownloadResult(
      JSON.stringify({ ok: true, data: { filename: "file.txt", bytes: 1, url: "https://example.com/f" } }),
    );
    expect(plain?.finalUrl).toBe("https://example.com/f");

    const parsed = parseDownloadResult(
      JSON.stringify({
        ok: true,
        data: {
          filename: "file.txt",
          bytes: 1,
          url: "javascript:alert(1)",
        },
      }),
    );
    expect(parsed?.url).toBe("");
    expect(parsed?.finalUrl).toBe("");
    expect(parsed?.path).toBe("");
  });

  it("returns null when required artifact fields are missing", () => {
    expect(parseDownloadResult(undefined)).toBeNull();
    expect(parseDownloadResult("not json")).toBeNull();
    expect(parseDownloadResult(JSON.stringify({ ok: false, data: { filename: "x" } }))).toBeNull();
    expect(
      parseDownloadResult(JSON.stringify({ ok: true, data: { filename: "", bytes: 1 } })),
    ).toBeNull();
  });
});
