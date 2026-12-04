import { describe, expect, it } from "vitest";
import { diffLines, editFileDiff } from "./diff";

describe("diffLines", () => {
  it("replaces a single line with remove-before-add ordering", () => {
    expect(diffLines("a\nb\nc", "a\nB\nc")).toEqual([
      { kind: "context", text: "a" },
      { kind: "remove", text: "b" },
      { kind: "add", text: "B" },
      { kind: "context", text: "c" },
    ]);
  });

  it("marks inserted lines as additions", () => {
    expect(diffLines("a\nc", "a\nb\nc")).toEqual([
      { kind: "context", text: "a" },
      { kind: "add", text: "b" },
      { kind: "context", text: "c" },
    ]);
  });

  it("marks deleted lines as removals", () => {
    expect(diffLines("a\nb\nc", "a\nc")).toEqual([
      { kind: "context", text: "a" },
      { kind: "remove", text: "b" },
      { kind: "context", text: "c" },
    ]);
  });

  it("keeps multiline context around a middle edit", () => {
    expect(diffLines("x\ny\nz\nw", "x\ny\nZ\nw\nv")).toEqual([
      { kind: "context", text: "x" },
      { kind: "context", text: "y" },
      { kind: "remove", text: "z" },
      { kind: "add", text: "Z" },
      { kind: "context", text: "w" },
      { kind: "add", text: "v" },
    ]);
  });

  it("handles empty old and empty new", () => {
    expect(diffLines("", "")).toEqual([]);
    expect(diffLines("", "a\nb")).toEqual([
      { kind: "add", text: "a" },
      { kind: "add", text: "b" },
    ]);
    expect(diffLines("a\nb", "")).toEqual([
      { kind: "remove", text: "a" },
      { kind: "remove", text: "b" },
    ]);
  });

  it("does not turn a trailing newline into a blank row", () => {
    expect(diffLines("a\n", "b\n")).toEqual([
      { kind: "remove", text: "a" },
      { kind: "add", text: "b" },
    ]);
    expect(diffLines("a\n", "a\nb\n")).toEqual([
      { kind: "context", text: "a" },
      { kind: "add", text: "b" },
    ]);
  });

  it("diffs unicode line content by exact text", () => {
    expect(diffLines("你好\n世界", "你好\n世界!")).toEqual([
      { kind: "context", text: "你好" },
      { kind: "remove", text: "世界" },
      { kind: "add", text: "世界!" },
    ]);
  });

  it("is deterministic for repeated calls", () => {
    const first = diffLines("a\nb\nc\nd", "a\nc\nb\nd");
    const second = diffLines("a\nb\nc\nd", "a\nc\nb\nd");
    expect(second).toEqual(first);
  });
});

describe("editFileDiff", () => {
  it("returns rows when old/new are strings", () => {
    expect(editFileDiff({ path: "a.ts", old: "a", new: "b" })).toEqual([
      { kind: "remove", text: "a" },
      { kind: "add", text: "b" },
    ]);
  });

  it("returns null when either side is missing or not a string", () => {
    expect(editFileDiff({})).toBeNull();
    expect(editFileDiff({ old: "a" })).toBeNull();
    expect(editFileDiff({ old: "a", new: 1 })).toBeNull();
  });
});
