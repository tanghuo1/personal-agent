import { describe, expect, it } from "vitest";
import {
  HISTORY_LIMIT,
  appendHistory,
  idleNavigation,
  recallDown,
  recallUp,
} from "./inputHistory";

describe("appendHistory", () => {
  it("ignores empty or whitespace-only text and trims entries", () => {
    const entries = appendHistory([], "");
    expect(entries).toEqual([]);
    expect(appendHistory(entries, "   ")).toEqual([]);
    expect(appendHistory(entries, "  你好  ")).toEqual(["你好"]);
  });

  it("dedupes only adjacent duplicates", () => {
    let entries = appendHistory([], "a");
    entries = appendHistory(entries, "a");
    expect(entries).toEqual(["a"]);
    entries = appendHistory(entries, "b");
    entries = appendHistory(entries, "a");
    expect(entries).toEqual(["a", "b", "a"]);
  });

  it("caps the buffer, dropping the oldest entries", () => {
    let entries: string[] = [];
    for (let i = 0; i < HISTORY_LIMIT + 5; i += 1) entries = appendHistory(entries, `m${i}`);
    expect(entries).toHaveLength(HISTORY_LIMIT);
    expect(entries[0]).toBe("m5");
    expect(entries[entries.length - 1]).toBe(`m${HISTORY_LIMIT + 4}`);
  });
});

describe("history navigation", () => {
  const entries = ["first", "second", "third"];

  it("does nothing with no history", () => {
    const nav = idleNavigation([]);
    expect(recallUp(nav, "draft")).toEqual({ navigation: nav, text: "draft" });
    expect(recallDown(nav, "draft")).toEqual({ navigation: nav, text: "draft" });
  });

  it("first ArrowUp saves the draft and recalls the newest entry", () => {
    const result = recallUp(idleNavigation(entries), "unsent draft");
    expect(result.text).toBe("third");
    expect(result.navigation.index).toBe(2);
    expect(result.navigation.draft).toBe("unsent draft");
  });

  it("walks older on repeated ArrowUp and stops at the oldest", () => {
    let state = idleNavigation(entries);
    let text = "draft";
    const seen: string[] = [];
    for (let i = 0; i < 5; i += 1) {
      const result = recallUp(state, text);
      state = result.navigation;
      text = result.text;
      seen.push(text);
    }
    expect(seen).toEqual(["third", "second", "first", "first", "first"]);
    expect(state.index).toBe(0);
    expect(state.draft).toBe("draft");
  });

  it("restores the saved draft when ArrowDown moves past the newest entry", () => {
    const up = recallUp(idleNavigation(entries), "unsent draft");
    const restored = recallDown(up.navigation, up.text);
    expect(restored.text).toBe("unsent draft");
    expect(restored.navigation.index).toBe(entries.length);
  });

  it("walks newer before restoring the draft", () => {
    let state = idleNavigation(entries);
    let text = "draft";
    for (let i = 0; i < 3; i += 1) {
      const result = recallUp(state, text);
      state = result.navigation;
      text = result.text;
    }
    expect(text).toBe("first");

    const newer = recallDown(state, text);
    expect(newer.text).toBe("second");
    const newest = recallDown(newer.navigation, newer.text);
    expect(newest.text).toBe("third");
    const draft = recallDown(newest.navigation, newest.text);
    expect(draft.text).toBe("draft");
  });

  it("keeps edits to a recalled entry as the navigation draft", () => {
    const up = recallUp(idleNavigation(entries), "unsent draft");
    // 用户修改了最新一条，再按 ArrowDown 越过末尾时应恢复修改后的文本。
    const restored = recallDown(up.navigation, "third edited");
    expect(restored.text).toBe("third edited");
    expect(restored.navigation.draft).toBe("third edited");

    // 修改后继续 ArrowUp，再按 ArrowDown 回到末尾同样恢复修改。
    const upFromEdit = recallUp(up.navigation, "third edited");
    expect(upFromEdit.text).toBe("second");
    const down = recallDown(upFromEdit.navigation, upFromEdit.text);
    expect(down.text).toBe("third");
    const back = recallDown(down.navigation, down.text);
    expect(back.text).toBe("third edited");
  });
});
