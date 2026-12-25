// A4：冲突数为 0 时不显示冲突一节；有冲突时显示 90 天窗口说明。
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { ApprovalPreviewView } from "./AppParts";
import { parseApprovalPreview } from "./protocol";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement | null = null;
let root: Root | null = null;

const renderPreview = async (raw: Record<string, unknown>): Promise<HTMLDivElement> => {
  const preview = parseApprovalPreview(raw);
  expect(preview).toBeTruthy();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(<ApprovalPreviewView preview={preview!} />);
  });
  return container;
};

afterEach(() => {
  act(() => root?.unmount());
  container?.remove();
  root = null;
  container = null;
});

describe("A4 conflict notice visibility", () => {
  it("hides the conflict section when count is zero", async () => {
    const view = await renderPreview({
      kind: "calendar_add",
      title: "项目评审",
      start: "2026-12-24T10:00",
      end: "2026-12-24T11:00",
      allDay: false,
      location: "",
      note: "",
      rrule: "FREQ=WEEKLY",
      conflicts: { count: 0, events: [], note: "按未来 90 天计算" },
      persist: false,
    });
    const text = view.textContent ?? "";
    expect(text).not.toContain("个日程时间重叠");
    expect(text).not.toContain("按未来 90 天计算");
    expect(view.querySelector(".approval-preview-conflicts")).toBeNull();
  });

  it("parses and renders the 90 day note when conflicts exist", async () => {
    const conflicts = {
      count: 1,
      note: "按未来 90 天计算",
      events: [
        {
          title: "外部邀请 ***",
          start: "2026-12-24T10:30:00",
          end: "2026-12-24T11:30:00",
          allDay: false,
          source: "local",
        },
      ],
    };
    const parsed = parseApprovalPreview({
      kind: "calendar_add",
      title: "项目评审",
      start: "2026-12-24T10:00",
      end: "2026-12-24T11:00",
      conflicts,
    });
    expect(parsed?.conflicts?.note).toBe("按未来 90 天计算");
    const view = await renderPreview({
      kind: "calendar_add",
      title: "项目评审",
      start: "2026-12-24T10:00",
      end: "2026-12-24T11:00",
      allDay: false,
      location: "",
      note: "",
      rrule: "FREQ=WEEKLY",
      conflicts,
      persist: false,
    });
    const text = view.textContent ?? "";
    expect(text).toContain("与 1 个日程时间重叠");
    expect(text).toContain("按未来 90 天计算");
    expect(text).toContain("外部邀请 ***");
  });
});

describe("A2 conflict truncation notice", () => {
  it("shows the partial note when truncated even with zero conflicts", async () => {
    const view = await renderPreview({
      kind: "calendar_add",
      title: "每秒重复",
      start: "2026-12-25T10:00",
      end: "2026-12-25T10:01",
      allDay: false,
      rrule: "FREQ=SECONDLY",
      conflicts: {
        count: 0,
        events: [],
        truncated: true,
        note: "重复规则过于频繁或无法展开，只检查了部分时间",
      },
      persist: false,
    });
    const text = view.textContent ?? "";
    expect(text).toContain("重复规则过于频繁或无法展开，只检查了部分时间");
    expect(text).not.toContain("个日程时间重叠");
  });

  it("keeps count=0 hidden when not truncated", async () => {
    const view = await renderPreview({
      kind: "calendar_add",
      title: "普通日程",
      start: "2026-12-25T10:00",
      end: "2026-12-25T11:00",
      allDay: false,
      rrule: "",
      conflicts: { count: 0, events: [], note: "按未来 90 天计算" },
      persist: false,
    });
    expect(view.querySelector(".approval-preview-conflicts")).toBeNull();
  });
});
