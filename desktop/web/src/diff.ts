// edit_file 参数的本地行级 diff：只根据审批/工具参数里的 old/new 生成预览，
// 不是后端产出的补丁，也不代表应用后的真实结果。

export type DiffRowKind = "context" | "add" | "remove";

export interface DiffRow {
  kind: DiffRowKind;
  text: string;
}

/** LCS 动态规划表的上限；超过时退化为“整段删除 + 整段新增”，保证不卡死。 */
const MAX_LCS_CELLS = 4_000_000;

/** 按 \n 切行；结尾换行不产生多余的空白行，空串没有任何行。 */
function splitLines(text: string): string[] {
  if (text === "") return [];
  const lines = text.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  return lines;
}

/** 对中间段做确定性 LCS；相同长度时先输出删除再输出新增。 */
function diffMiddle(oldLines: string[], newLines: string[]): DiffRow[] {
  if (oldLines.length === 0) return newLines.map((text) => ({ kind: "add" as const, text }));
  if (newLines.length === 0) return oldLines.map((text) => ({ kind: "remove" as const, text }));
  if (oldLines.length * newLines.length > MAX_LCS_CELLS) {
    const rows: DiffRow[] = [];
    for (const text of oldLines) rows.push({ kind: "remove", text });
    for (const text of newLines) rows.push({ kind: "add", text });
    return rows;
  }

  const width = newLines.length + 1;
  const dp = new Uint32Array((oldLines.length + 1) * width);
  for (let i = oldLines.length - 1; i >= 0; i--) {
    for (let j = newLines.length - 1; j >= 0; j--) {
      dp[i * width + j] =
        oldLines[i] === newLines[j]
          ? dp[(i + 1) * width + j + 1] + 1
          : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
    }
  }

  const rows: DiffRow[] = [];
  let i = 0;
  let j = 0;
  while (i < oldLines.length && j < newLines.length) {
    if (oldLines[i] === newLines[j]) {
      rows.push({ kind: "context", text: oldLines[i] });
      i++;
      j++;
    } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) {
      rows.push({ kind: "remove", text: oldLines[i] });
      i++;
    } else {
      rows.push({ kind: "add", text: newLines[j] });
      j++;
    }
  }
  while (i < oldLines.length) rows.push({ kind: "remove", text: oldLines[i++] });
  while (j < newLines.length) rows.push({ kind: "add", text: newLines[j++] });
  return rows;
}

/** old/new 文本 → 逐行 diff 行；公共前后缀作为 context 保留。 */
export function diffLines(oldText: string, newText: string): DiffRow[] {
  const oldLines = splitLines(oldText);
  const newLines = splitLines(newText);

  let start = 0;
  while (start < oldLines.length && start < newLines.length && oldLines[start] === newLines[start]) {
    start++;
  }
  let oldEnd = oldLines.length;
  let newEnd = newLines.length;
  while (oldEnd > start && newEnd > start && oldLines[oldEnd - 1] === newLines[newEnd - 1]) {
    oldEnd--;
    newEnd--;
  }

  const rows: DiffRow[] = [];
  for (let i = 0; i < start; i++) rows.push({ kind: "context", text: oldLines[i] });
  for (const row of diffMiddle(oldLines.slice(start, oldEnd), newLines.slice(start, newEnd))) rows.push(row);
  for (let i = oldEnd; i < oldLines.length; i++) rows.push({ kind: "context", text: oldLines[i] });
  return rows;
}

/** 仅当参数里同时存在字符串 old/new 时返回预览行，否则返回 null。 */
export function editFileDiff(params: Record<string, unknown>): DiffRow[] | null {
  const { old: oldText, new: newText } = params;
  if (typeof oldText !== "string" || typeof newText !== "string") return null;
  return diffLines(oldText, newText);
}
