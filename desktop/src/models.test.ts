import { describe, expect, it } from "vitest";
import {
  catalogFromFetch,
  fallbackModels,
  mergeModels,
  modelLabel,
  withSelectedModel,
} from "./models";

describe("model catalog", () => {
  it("merges remote entries, dedupes ids and drops malformed rows", () => {
    const models = mergeModels([
      {
        id: "a/model",
        displayName: "A Model",
        contextWindow: 1000,
        maxOutputTokens: 100,
        reasoning: true,
        toolCall: false,
      },
      { id: "a/model", displayName: "重复条目" },
      { id: "b/model" },
      null,
      { displayName: "没有 id" },
      { id: "   " },
    ]);

    expect(models.map((m) => m.id)).toEqual(["a/model", "b/model"]);
    expect(models[0]).toMatchObject({
      displayName: "A Model",
      contextWindow: 1000,
      maxOutputTokens: 100,
      reasoning: true,
      toolCall: false,
    });
    // 缺 displayName 时回退成 id。
    expect(models[1].displayName).toBe("b/model");
  });

  it("falls back to the built-in list on fetch errors and keeps a warning", () => {
    const catalog = catalogFromFetch([], "HTTP 502");
    expect(catalog.source).toBe("fallback");
    expect(catalog.models.map((m) => m.id)).toEqual(fallbackModels().map((m) => m.id));
    expect(catalog.warning).toContain("HTTP 502");
  });

  it("falls back when the daemon returns an empty list", () => {
    const catalog = catalogFromFetch([{ displayName: "无 id" }]);
    expect(catalog.source).toBe("fallback");
    expect(catalog.warning).toBeTruthy();
  });

  it("uses remote display names and ids in the option label", () => {
    const catalog = catalogFromFetch([{ id: "pdd/x", displayName: "PDD X" }]);
    expect(catalog.source).toBe("daemon");
    expect(catalog.warning).toBeUndefined();
    expect(modelLabel(catalog.models[0])).toBe("PDD X · pdd/x");
  });

  it("keeps a selected model selectable when it is missing from the catalog", () => {
    const options = withSelectedModel([{ id: "a/model", displayName: "A" }], "old/model");
    expect(options.map((m) => m.id)).toEqual(["old/model", "a/model"]);
  });
});
