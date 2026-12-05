import { describe, expect, it } from "vitest";
import { parseSearchResult } from "./toolResult";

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
