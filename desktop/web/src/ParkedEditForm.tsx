// C1 待批准「修改」弹窗与修改留痕展示（只出现服务端 editable 列出的字段）。

import { useState } from "react";
import type { ApprovalPreview } from "./protocol";
import type { ParkedAction, ParkedEditRequest } from "./ops";
import { redactSecrets } from "./markdown";

const FIELD_LABELS: Record<string, string> = {
  to: "收件人",
  subject: "主题",
  body: "正文",
  title: "日程标题",
  start: "开始时间",
  end: "结束时间",
  all_day: "全天事件",
  location: "地点",
  note: "备注",
};

function initialText(item: ParkedAction, field: string): string {
  const preview: ApprovalPreview | undefined = item.preview;
  if (!preview) return "";
  if (field === "to") {
    return (preview.recipients ?? []).map((r) => r.address).join(", ");
  }
  if (field === "subject") return preview.subject ?? "";
  if (field === "body") return preview.body ?? preview.bodyPreview ?? "";
  if (field === "title") return preview.title ?? "";
  if (field === "start") return preview.start ?? "";
  if (field === "end") return preview.end ?? "";
  if (field === "location") return preview.location ?? "";
  if (field === "note") return preview.note ?? "";
  return "";
}

export function ParkedEditHistory({ preview }: { preview: ApprovalPreview }) {
  const editCount = preview.editCount ?? 0;
  const fields = preview.editedFields ?? [];
  if (editCount <= 0) return null;
  return (
    <div className="ops-meta parked-edit-history" data-testid="parked-edit-history">
      <div>已修改 {editCount} 次</div>
      {fields.length > 0 && (
        <ul className="parked-edited-fields">
          {fields.map((entry) => (
            <li key={entry.field} data-edited-field={entry.field}>
              {FIELD_LABELS[entry.field] ?? entry.field}：
              {entry.removed ? (
                <>
                  已删除（原值：<span className="parked-edit-before">{redactSecrets(entry.before) || "空"}</span>）
                </>
              ) : (
                <>
                  <span className="parked-edit-before">{redactSecrets(entry.before) || "空"}</span>
                  {" → "}
                  <span className="parked-edit-after">{redactSecrets(entry.after) || "空"}</span>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ParkedEditModal({
  item,
  busy,
  onClose,
  onSubmit,
}: {
  item: ParkedAction;
  busy: boolean;
  onClose: () => void;
  onSubmit: (edit: ParkedEditRequest) => Promise<boolean>;
}) {
  const preview = item.preview;
  const editable = preview?.editable ?? [];
  const [values, setValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const field of editable) initial[field] = initialText(item, field);
    return initial;
  });
  const [allDay, setAllDay] = useState<boolean>(preview?.allDay ?? false);
  const [removeHtml, setRemoveHtml] = useState(false);
  const [removeRrule, setRemoveRrule] = useState(false);
  const [removedAttachments, setRemovedAttachments] = useState<number[]>([]);

  const isMail = item.tool === "mail_send";
  const isCalendar = item.tool === "calendar_add";
  const htmlPresent =
    preview?.htmlPresent === true ||
    preview?.htmlText !== undefined ||
    preview?.htmlResources !== undefined ||
    preview?.htmlLinks !== undefined;
  const rrulePresent = Boolean(preview?.rrule);
  const attachments = preview?.attachmentDetails ?? [];
  // 有 html_body 时改 body 必须同时删 html_body；前端勾选提示联动。
  const bodyChanged =
    editable.includes("body") && values.body !== initialText(item, "body");
  const mustRemoveHtml = isMail && Boolean(htmlPresent) && bodyChanged && !removeHtml;

  const toggleAttachment = (index: number) => {
    setRemovedAttachments((current) =>
      current.includes(index) ? current.filter((i) => i !== index) : [...current, index].sort((a, b) => a - b)
    );
  };

  const handleSubmit = async () => {
    const setValues: Record<string, unknown> = {};
    for (const field of editable) {
      if (field === "all_day") {
        if (allDay !== (preview?.allDay ?? false)) setValues.all_day = allDay;
        continue;
      }
      if (values[field] !== initialText(item, field)) {
        setValues[field] = values[field];
      }
    }
    const removeSpec: Record<string, unknown> = {};
    if (isMail && removeHtml) removeSpec.html_body = true;
    if (isCalendar && removeRrule) removeSpec.rrule = true;
    if (isMail && removedAttachments.length > 0) {
      removeSpec.attachments = removedAttachments;
    }
    const ok = await onSubmit({
      editCount: preview?.editCount ?? 0,
      set: setValues,
      remove: removeSpec,
    });
    if (ok) onClose();
  };

  return (
    <div className="modal-backdrop" data-testid="parked-edit-modal">
      <div className="modal-card parked-edit-card" role="dialog" aria-modal="true" aria-label="修改待批准操作">
        <h3>修改待批准操作</h3>
        {editable.length === 0 ? (
          <div className="ops-empty">该待批准操作没有可修改的字段，只能批准或拒绝。</div>
        ) : (
          <div className="parked-edit-fields">
            {editable.map((field) => (
              <label key={field} className="parked-edit-field" data-field={field}>
                <span>{FIELD_LABELS[field] ?? field}</span>
                {field === "all_day" ? (
                  <input
                    type="checkbox"
                    aria-label={FIELD_LABELS[field]}
                    checked={allDay}
                    onChange={(event) => setAllDay(event.target.checked)}
                  />
                ) : field === "body" ? (
                  <textarea
                    rows={6}
                    aria-label={FIELD_LABELS[field]}
                    value={values[field] ?? ""}
                    onChange={(event) =>
                      setValues((prev) => ({ ...prev, [field]: event.target.value }))
                    }
                  />
                ) : (
                  <input
                    type="text"
                    aria-label={FIELD_LABELS[field]}
                    value={values[field] ?? ""}
                    onChange={(event) =>
                      setValues((prev) => ({ ...prev, [field]: event.target.value }))
                    }
                  />
                )}
              </label>
            ))}
          </div>
        )}

        {isMail && htmlPresent && (
          <label className="parked-edit-remove">
            <input
              type="checkbox"
              checked={removeHtml}
              onChange={(event) => setRemoveHtml(event.target.checked)}
            />
            删除 HTML 正文（html_body）{editable.includes("body") ? "（改纯文本正文时须同时勾选）" : ""}
          </label>
        )}
        {isCalendar && rrulePresent && (
          <label className="parked-edit-remove">
            <input
              type="checkbox"
              checked={removeRrule}
              onChange={(event) => setRemoveRrule(event.target.checked)}
            />
            删除重复规则（rrule：{redactSecrets(preview?.rrule ?? "")}）
          </label>
        )}
        {isMail && attachments.length > 0 && (
          <div className="parked-edit-attachments">
            <div className="ops-meta">删除附件（勾选要删除的项，不能新增）：</div>
            {attachments.map((att, index) => (
              <label key={`${index}-${att.name}`} className="parked-edit-remove">
                <input
                  type="checkbox"
                  aria-label={`删除附件 ${att.name}`}
                  checked={removedAttachments.includes(index)}
                  onChange={() => toggleAttachment(index)}
                />
                {redactSecrets(att.name)}
              </label>
            ))}
          </div>
        )}
        {mustRemoveHtml && (
          <div className="ops-error" role="alert">
            邮件含 HTML 正文，修改纯文本正文必须同时勾选删除 HTML 正文。
          </div>
        )}

        <div className="pref-actions parked-actions">
          <button
            type="button"
            className="ops-btn"
            disabled={busy || editable.length === 0 || mustRemoveHtml}
            onClick={() => void handleSubmit()}
          >
            {busy ? "保存中…" : "保存修改（保存后仍需批准）"}
          </button>
          <button type="button" className="ops-btn" disabled={busy} onClick={onClose}>
            取消
          </button>
        </div>
      </div>
    </div>
  );
}
