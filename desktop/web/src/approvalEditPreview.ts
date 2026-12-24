// C1 待批准「改完再批」：预览里的可改字段与修改留痕解析（从 protocol.ts 拆出，规则 26）。

export interface ApprovalEditedField {
  field: string;
  before: string;
  after: string;
  removed: boolean;
}

export interface ApprovalEditFields {
  editable?: string[];
  editCount?: number;
  editedFields?: ApprovalEditedField[];
}

/** 解析后端预览里的 editable / editCount / editedFields（兼容 snake_case 防御）。 */
export function parseEditPreviewFields(raw: Record<string, unknown>): ApprovalEditFields {
  const editable = Array.isArray(raw.editable)
    ? raw.editable.filter((item): item is string => typeof item === "string" && item.length > 0)
    : undefined;
  const rawCount = raw.editCount ?? raw.edit_count;
  const editCount =
    typeof rawCount === "number" && Number.isFinite(rawCount) && rawCount >= 0
      ? Math.floor(rawCount)
      : undefined;
  let editedFields: ApprovalEditedField[] | undefined;
  const rawEdited = raw.editedFields ?? raw.edited_fields;
  if (Array.isArray(rawEdited)) {
    const list: ApprovalEditedField[] = [];
    for (const entry of rawEdited) {
      if (typeof entry !== "object" || entry === null) continue;
      const item = entry as Record<string, unknown>;
      if (typeof item.field !== "string" || !item.field) continue;
      list.push({
        field: item.field,
        before: typeof item.before === "string" ? item.before : "",
        after: typeof item.after === "string" ? item.after : "",
        removed: item.removed === true,
      });
    }
    editedFields = list;
  }
  return {
    ...(editable !== undefined ? { editable } : {}),
    ...(editCount !== undefined ? { editCount } : {}),
    ...(editedFields !== undefined ? { editedFields } : {}),
  };
}
