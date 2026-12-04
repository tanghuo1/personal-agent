import { describe, expect, it } from "vitest";
import { configFromSummary, isPermissionMode, type SessionControls } from "./sessionConfig";

const current: SessionControls = { model: "m1", permission: "ask", mode: "normal" };

describe("session config", () => {
  it("applies model, permission and plan mode from a session summary", () => {
    expect(
      configFromSummary({ model: "m2", permissionMode: "auto", mode: "plan" }, current),
    ).toEqual({ model: "m2", permission: "auto", mode: "plan" });
  });

  it("keeps current controls for missing or invalid summary fields", () => {
    expect(
      configFromSummary(
        { model: null, permissionMode: "sudo", mode: "yolo" },
        current,
      ),
    ).toEqual(current);
    expect(
      configFromSummary({ model: "  ", permissionMode: undefined, mode: undefined }, current),
    ).toEqual(current);
  });

  it("recognizes only the daemon-supported permission modes", () => {
    expect(isPermissionMode("readonly")).toBe(true);
    expect(isPermissionMode("ask")).toBe(true);
    expect(isPermissionMode("auto")).toBe(true);
    expect(isPermissionMode("sudo")).toBe(false);
    expect(isPermissionMode(null)).toBe(false);
  });
});
