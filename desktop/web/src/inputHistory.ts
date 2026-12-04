// 输入框提示历史：会话内内存缓冲，ArrowUp/ArrowDown 浏览。
// 纯函数便于单测；记录的是成功发送且 trim 后非空的文本。

/** 历史条数上限，超出丢弃最旧的。 */
export const HISTORY_LIMIT = 50;

/** 追加一条历史；空文本忽略，与最后一条相同则不重复记录，超出上限截断。 */
export function appendHistory(
  entries: readonly string[],
  text: string,
  limit = HISTORY_LIMIT,
): string[] {
  const trimmed = text.trim();
  if (!trimmed) return entries.slice();
  const next = entries[entries.length - 1] === trimmed ? entries.slice() : [...entries, trimmed];
  return next.length > limit ? next.slice(next.length - limit) : next;
}

/**
 * 浏览状态。index === entries.length 表示未在浏览（正在编辑草稿）；
 * draft 是开始浏览前保存的草稿，也用于承载用户对历史条目的临时修改。
 */
export interface HistoryNavigation {
  entries: readonly string[];
  index: number;
  draft: string;
}

export interface RecallResult {
  navigation: HistoryNavigation;
  text: string;
}

/** 未浏览状态：index 指向末尾（草稿位）。 */
export function idleNavigation(entries: readonly string[]): HistoryNavigation {
  return { entries, index: entries.length, draft: "" };
}

/** ArrowUp：向更旧一条移动；首次触发时保存当前草稿。 */
export function recallUp(navigation: HistoryNavigation, currentText: string): RecallResult {
  const { entries } = navigation;
  if (entries.length === 0) return { navigation, text: currentText };

  // 草稿位：保存当前内容，跳到最新一条。
  if (navigation.index >= entries.length) {
    const index = entries.length - 1;
    return { navigation: { ...navigation, index, draft: currentText }, text: entries[index] };
  }

  // 已到最旧一条，保持不动。
  if (navigation.index === 0) return { navigation, text: currentText };

  // 用户改过当前历史条目：把修改后的文本作为草稿保存，再往更旧走。
  const draft =
    currentText === entries[navigation.index] ? navigation.draft : currentText;
  const index = navigation.index - 1;
  return { navigation: { ...navigation, index, draft }, text: entries[index] };
}

/** ArrowDown：向更新一条移动；越过最新一条时恢复（可能被编辑过的）草稿。 */
export function recallDown(navigation: HistoryNavigation, currentText: string): RecallResult {
  const { entries } = navigation;
  if (navigation.index >= entries.length) return { navigation, text: currentText };

  const draft =
    currentText === entries[navigation.index] ? navigation.draft : currentText;
  const index = navigation.index + 1;
  const text = index >= entries.length ? draft : entries[index];
  return { navigation: { ...navigation, index, draft }, text };
}
