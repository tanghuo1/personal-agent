// App 的展示常量与转录/工具卡片子组件（从 App.tsx 拆出）。

import { memo, useEffect, useMemo, useState } from "react";
import { toolLabel, type AppState, type Block, type ToolCard, type UsageInfo } from "./state";
import type { ApprovalPreview, ApprovalRespondMessage, PermissionMode } from "./protocol";
import { redactSecrets, renderMarkdown } from "./markdown";
import { editFileDiff, type DiffRow } from "./diff";
import { parseDownloadResult, parseSearchResult } from "./toolResult";

export const PERMISSION_LABELS: Record<PermissionMode, string> = {
  readonly: "只读",
  ask: "询问",
  auto: "自动",
};

export const CONN_LABELS: Record<AppState["conn"], string> = {
  connecting: "连接中",
  open: "已连接",
  reconnecting: "重连中",
  closed: "已断开",
  error: "连接错误",
  unconfigured: "未配置连接",
};

export const DECISION_LABELS: Record<string, string> = {
  allow_once: "允许一次",
  allow_always: "始终允许",
  deny: "拒绝",
  parked: "已转为待批准",
};

/** 断线时点下的审批决定：等重连成功后补发。 */
export interface QueuedApprovalResponse {
  sessionId: string;
  decision: ApprovalRespondMessage["decision"];
}

/** 语音输入四态：空闲 / 录音 / 转写 / 错误（错误后点麦克风可重试）。 */
export type DictationState = "idle" | "recording" | "transcribing" | "error";

/** 录音计时显示为 m:ss。 */
export function formatRecordTime(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  return `${Math.floor(safe / 60)}:${String(safe % 60).padStart(2, "0")}`;
}

/** 会话 id 需匹配 daemon 的 ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$。 */
export function newSessionId(): string {
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** 人类可读字节数；下载卡用它把 bytes 显示得更紧凑。 */
function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "-";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value >= 10 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}

/** 哈希只展示前 12 位，完整值放 title。 */
function shortHash(value: string): string {
  return value.length > 16 ? `${value.slice(0, 12)}…` : value;
}

export function formatTime(seconds?: number): string {
  if (!seconds) return "";
  const d = new Date(seconds * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return `${d.getMonth() + 1}/${d.getDate()} ${d.getHours().toString().padStart(2, "0")}:${d
    .getMinutes()
    .toString()
    .padStart(2, "0")}`;
}

/** 单行化并按字符数截断；失败轮摘要与错误原因共用。 */
export function clipOneLine(text: string, limit: number): string {
  const oneLine = text.replace(/\s+/g, " ").trim();
  return oneLine.length > limit ? `${oneLine.slice(0, limit)}…` : oneLine;
}

/** 运行中徽标的紧迫度：>60s 黄，>300s 红。 */
export function activeUrgency(elapsedSec: number): "normal" | "warning" | "danger" {
  if (elapsedSec > 300) return "danger";
  if (elapsedSec > 60) return "warning";
  return "normal";
}

/** 无依赖的转圈指示器（SVG SMIL，不引入 CSS/依赖）。 */
export function Spinner({ size = 12 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 12 12"
      aria-hidden="true"
      focusable="false"
      style={{ flex: "0 0 auto" }}
    >
      <circle
        cx="6"
        cy="6"
        r="4.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeDasharray="7 5"
      />
      <animateTransform
        attributeName="transform"
        type="rotate"
        from="0 6 6"
        to="360 6 6"
        dur="1s"
        repeatCount="indefinite"
      />
    </svg>
  );
}

// ---------------------------------------------------------------------------
// 小组件
// ---------------------------------------------------------------------------

/** 根据 old/new 参数或后端 diff 行渲染的行级预览；文本仍过 redactSecrets。 */
export function DiffPreview({
  rows,
  title = "根据参数中的 old/new 本地生成的预览，不是后端补丁",
}: {
  rows: DiffRow[];
  title?: string;
}) {
  return (
    <div className="diff-preview" title={title}>
      {rows.map((row, i) => (
        <div className="diff-row" data-kind={row.kind} key={i}>
          <span className="diff-sign">{row.kind === "add" ? "+" : row.kind === "remove" ? "-" : " "}</span>
          <span className="diff-text">{redactSecrets(row.text)}</span>
        </div>
      ))}
    </div>
  );
}

const PERSIST_WARNING =
  "这个文件会改变 agent 以后的行为，或在 git、编辑器等操作时执行命令";

function PersistNotice({ persist }: { persist?: boolean }) {
  if (!persist) return null;
  return (
    <div className="approval-preview-persist" role="alert">
      {PERSIST_WARNING}
    </div>
  );
}

function ConflictNotice({ conflicts }: { conflicts?: ApprovalPreview["conflicts"] }) {
  if (!conflicts) return null;
  if (conflicts.count <= 0 || conflicts.events.length === 0) {
    if (conflicts.truncated && conflicts.note) {
      return (
        <div className="approval-preview-conflicts">
          <div className="approval-preview-conflicts-note">{redactSecrets(conflicts.note)}</div>
        </div>
      );
    }
    return null;
  }
  return (
    <div className="approval-preview-conflicts">
      <div className="approval-preview-conflicts-summary">
        与 {conflicts.count} 个日程时间重叠
      </div>
      {conflicts.note ? (
        <div className="approval-preview-conflicts-note">{redactSecrets(conflicts.note)}</div>
      ) : null}
      {conflicts.events.map((item, index) => (
        <div className="approval-preview-conflict" key={`${item.start}-${item.end}-${index}`}>
          {redactSecrets(item.title)}（{redactSecrets(item.start)}
          {item.allDay ? "（全天）" : ""} - {redactSecrets(item.end)}）
        </div>
      ))}
    </div>
  );
}

/** 各工具的规范化审批预览；raw params 只在没有 preview 时兜底。 */
export function ApprovalPreviewView({ preview }: { preview: ApprovalPreview }) {
  if (preview.kind === "write_file") {
    const overwrite = preview.exists || preview.action === "overwrite";
    const lines = preview.lines ?? [];
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">写入文件预览（未写入）</div>
        <div className="approval-preview-path">路径：{redactSecrets(preview.path ?? "")}</div>
        <div className="approval-preview-action">操作：{overwrite ? "覆盖已有文件" : "新建文件"}</div>
        <div className="approval-preview-size">
          大小：{preview.bytes ?? 0} 字节（{formatBytes(preview.bytes ?? 0)}）
        </div>
        <div className="approval-preview-lines-label">
          内容（前 40 行{preview.truncated ? "，已截断" : ""}）：
        </div>
        <pre className="approval-preview-diff">{redactSecrets(lines.join("\n"))}</pre>
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "edit_file") {
    const rows = (preview.diffRows ?? []).map((row) => ({ kind: row.kind, text: row.text }));
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">
          编辑文件预览（未写入）：{redactSecrets(preview.path ?? "")} +{preview.additions ?? 0} -
          {preview.deletions ?? 0}
        </div>
        {rows.length > 0 && <DiffPreview rows={rows} title="后端生成的编辑预览" />}
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "mail_send") {
    const recipients = preview.recipients ?? [];
    const attachments = preview.attachments ?? [];
    const attachmentDetails = preview.attachmentDetails ?? [];
    const hasFullBody = typeof preview.body === "string";
    const htmlLinks = preview.htmlLinks ?? [];
    const hasReply = typeof preview.replyToUid === "number";
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">发送邮件预览（未发送）</div>
        {preview.account !== undefined && (
          <div className="approval-preview-account">账户：{redactSecrets(preview.account)}</div>
        )}
        {hasReply && (
          <div className="approval-preview-reply">
            回复：{redactSecrets(preview.account ?? "")}/uid {preview.replyToUid}
          </div>
        )}
        {preview.replyFrom && (
          <div className="approval-preview-reply-from">
            原信发件人：{redactSecrets(preview.replyFrom)}
          </div>
        )}
        {preview.replySubject && (
          <div className="approval-preview-reply-subject">
            原信主题：{redactSecrets(preview.replySubject)}
          </div>
        )}
        <div className="approval-preview-recipients">
          收件人：
          {recipients.map((item, index) => (
            <span className="approval-preview-recipient" key={`${item.address}-${index}`}>
              {item.resolvedFrom ? `${redactSecrets(item.resolvedFrom)} → ` : ""}
              {redactSecrets(item.address)}
              {item.firstTime ? "（首次发送）" : ""}
              {index < recipients.length - 1 ? "、" : ""}
            </span>
          ))}
        </div>
        <div className="approval-preview-subject">主题：{redactSecrets(preview.subject ?? "")}</div>
        <div className="approval-preview-body-label">
          {hasFullBody
            ? "纯文本正文（全文）："
            : `纯文本正文（前 300 字${preview.bodyTruncated ? "，已截断" : ""}）：`}
        </div>
        <pre className="approval-preview-body">
          {redactSecrets(hasFullBody ? preview.body ?? "" : preview.bodyPreview ?? "")}
        </pre>
        {preview.htmlText !== undefined && (
          <>
            <div className="approval-preview-html-label">
              HTML 正文（转为文字
              {preview.htmlTruncated ? "，前 300 字，已截断" : ""}）：
            </div>
            <pre className="approval-preview-html">{redactSecrets(preview.htmlText)}</pre>
          </>
        )}
        {preview.htmlText !== undefined && (
          <div className="approval-preview-html-links">
            HTML 链接：{htmlLinks.length > 0 ? htmlLinks.map((link) => redactSecrets(link)).join("、") : "无"}
          </div>
        )}
        {preview.htmlHidden !== undefined && (
          <div className="approval-preview-html-hidden">
            HTML 隐藏文字{preview.htmlHiddenTruncated ? "（已截断）" : ""}：
            {preview.htmlHidden ? redactSecrets(preview.htmlHidden) : "无"}
          </div>
        )}
        {preview.htmlResources !== undefined && (
          <div className="approval-preview-html-resources">
            链接与资源地址：
            {preview.htmlResources.length > 0
              ? preview.htmlResources
                  .map((item) => `${redactSecrets(item.kind)}：${redactSecrets(item.url)}`)
                  .join("、")
              : "无"}
          </div>
        )}
        {preview.htmlOnly === true && (
          <div className="approval-preview-html-only">只有 HTML 正文</div>
        )}
        {preview.htmlAnalysisIncomplete === true && (
          <div className="approval-preview-html-incomplete">
            HTML 分析未完成
            {preview.htmlIncompleteReason ? `：${redactSecrets(preview.htmlIncompleteReason)}` : ""}
            ，请勿直接批准
          </div>
        )}
        {typeof preview.htmlMatchesBody === "boolean" && (
          <div className="approval-preview-html-match">
            HTML 与纯文本{preview.htmlMatchesBody ? "一致" : "不一致"}
          </div>
        )}
        {preview.htmlMatchesBody === false && preview.htmlMismatchReason && (
          <div className="approval-preview-html-mismatch-reason">
            不一致原因：{redactSecrets(preview.htmlMismatchReason)}
          </div>
        )}
        <div className="approval-preview-attachments">
          {attachmentDetails.length > 0
            ? `附件：${attachmentDetails
                .map((item) =>
                  item.size != null
                    ? `${redactSecrets(item.name)}（${formatBytes(item.size)}）`
                    : redactSecrets(item.name),
                )
                .join("、")}`
            : `附件：${attachments.length > 0 ? attachments.map((name) => redactSecrets(name)).join("、") : "无"}`}
        </div>
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "calendar_add") {
    const allDay = preview.allDay === true;
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">添加日程预览（未添加）</div>
        <div className="approval-preview-title">标题：{redactSecrets(preview.title ?? "")}</div>
        <div className="approval-preview-start">开始：{redactSecrets(preview.start ?? "")}</div>
        <div className="approval-preview-end">结束：{redactSecrets(preview.end ?? "")}</div>
        <div className="approval-preview-allday">全天：{allDay ? "是" : "否"}</div>
        {preview.location ? (
          <div className="approval-preview-location">地点：{redactSecrets(preview.location)}</div>
        ) : null}
        {preview.note ? (
          <div className="approval-preview-note">备注：{redactSecrets(preview.note)}</div>
        ) : null}
        {preview.rrule ? (
          <div className="approval-preview-rrule">重复规则：{redactSecrets(preview.rrule)}</div>
        ) : null}
        <ConflictNotice conflicts={preview.conflicts} />
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "calendar_accept_invite") {
    const source = preview.source;
    const events = preview.events ?? [];
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">接受日历邀请预览（未写入日历）</div>
        {preview.error ? (
          <div className="approval-preview-error">{preview.error}</div>
        ) : (
          <>
            {source ? (
              <div className="approval-preview-source">
                来源邮件：账户 {redactSecrets(source.account)}，uid {source.uid ?? ""}，发件人{" "}
                {redactSecrets(source.from)}，主题 {redactSecrets(source.subject)}
              </div>
            ) : null}
            {events.map((event, index) => (
              <div className="approval-preview-event" key={`${event.uid}-${index}`}>
                <div className="approval-preview-title">标题：{redactSecrets(event.title)}</div>
                <div className="approval-preview-start">
                  开始：{redactSecrets(event.start)}
                  {event.allDay ? "（全天）" : ""}
                </div>
                <div className="approval-preview-end">结束：{redactSecrets(event.end)}</div>
                {event.location ? (
                  <div className="approval-preview-location">地点：{redactSecrets(event.location)}</div>
                ) : null}
                {event.organizer ? (
                  <div className="approval-preview-organizer">
                    组织者：{redactSecrets(event.organizer)}
                  </div>
                ) : null}
                {event.rrule ? (
                  <div className="approval-preview-rrule">重复规则：{redactSecrets(event.rrule)}</div>
                ) : null}
                {event.note ? (
                  <div className="approval-preview-note">备注：{redactSecrets(event.note)}</div>
                ) : null}
              </div>
            ))}
            <ConflictNotice conflicts={preview.conflicts} />
          </>
        )}
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "run_shell") {
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">命令预览</div>
        <pre className="approval-preview-command">{redactSecrets(preview.command ?? "")}</pre>
        <div className="approval-preview-cwd">工作目录：{redactSecrets(preview.cwd ?? "")}</div>
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "schedule_create") {
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">定时任务预览（未创建）</div>
        <div className="approval-preview-cron">
          执行时间：{redactSecrets(preview.cronDescription ?? preview.cron ?? "")}
        </div>
        {preview.name ? (
          <div className="approval-preview-name">名称：{redactSecrets(preview.name)}</div>
        ) : null}
        <div className="approval-preview-prompt-label">要执行的提示词：</div>
        <pre className="approval-preview-prompt">{redactSecrets(preview.prompt ?? "")}</pre>
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "mail_save_attachment") {
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">保存附件预览（未保存）</div>
        <div className="approval-preview-path">目标路径：{redactSecrets(preview.path ?? "")}</div>
        <div className="approval-preview-rename">
          {preview.renamed
            ? `已改名：${redactSecrets(preview.filename ?? "")} → ${redactSecrets(preview.savedName ?? "")}`
            : `未改名：${redactSecrets(preview.filename ?? "")}`}
        </div>
        <PersistNotice persist={preview.persist} />
      </div>
    );
  }
  if (preview.kind === "browser_act") {
    return (
      <div className="approval-preview" data-kind={preview.kind}>
        <div className="approval-preview-summary">
          浏览器操作审批预览（未执行）：{preview.tool ?? ""}
        </div>
        <div className="approval-preview-url">页面 URL：{redactSecrets(preview.url ?? "")}</div>
        {preview.selector ? (
          <div className="approval-preview-selector">目标选择器：{redactSecrets(preview.selector)}</div>
        ) : null}
        <div className="approval-preview-element">
          目标元素文本：{redactSecrets(preview.elementText ?? "")}
        </div>
        {preview.value !== undefined ? (
          <div className="approval-preview-value">要填的值：{redactSecrets(preview.value)}</div>
        ) : null}
      </div>
    );
  }
  const files = preview.files;
  return (
    <div className="approval-preview" data-kind={preview.kind}>
      <div className="approval-preview-summary">
        补丁预览（未写入）：{preview.fileCount ?? files.length} 个文件，+{preview.additions ?? 0} -
        {preview.deletions ?? 0}
      </div>
      <ul className="approval-preview-files">
        {files.map((file) => (
          <li key={file.path} data-path={file.path}>
            <span className="tool-name">{redactSecrets(file.path)}</span>{" "}
            <span className="counts">
              +{file.additions} -{file.deletions}
            </span>{" "}
            <span className="hash" title={`${file.beforeSha256} → ${file.afterSha256}`}>
              {shortHash(file.beforeSha256)} → {shortHash(file.afterSha256)}
            </span>
          </li>
        ))}
      </ul>
      {preview.diff.length > 0 && (
        <pre className="approval-preview-diff">{redactSecrets(preview.diff)}</pre>
      )}
      {preview.diffTruncated && <div className="approval-preview-truncated">diff 已截断</div>}
    </div>
  );
}

const ERROR_FIELD_LABELS: ReadonlyArray<[string, string]> = [
  ["exit_code", "退出码"],
  ["timed_out", "超时"],
  ["error_code", "错误码"],
  ["retryable", "可重试"],
  ["side_effect_state", "副作用"],
  ["bytes_downloaded", "已下载字节"],
  ["max_bytes", "大小上限"],
  ["cwd", "工作目录"],
];

const SIDE_EFFECT_LABELS: Record<string, string> = {
  none: "无",
  created: "已创建",
  overwritten: "已覆盖",
  unknown: "未知",
};

function formatErrorValue(key: string, value: unknown): string {
  if (key === "timed_out" || key === "retryable") return value === true ? "是" : "否";
  if (key === "side_effect_state" && typeof value === "string") {
    return SIDE_EFFECT_LABELS[value] ?? value;
  }
  if (value === "" || value == null) return "无";
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** 只展示失败证据里的关键字段，不把整个 data 当原始 JSON 倒出来。 */
function errorFieldRows(data: Record<string, unknown> | undefined): Array<{ label: string; value: string }> {
  if (!data) return [];
  return ERROR_FIELD_LABELS.filter(([key]) => data[key] !== undefined).map(([key, label]) => ({
    label,
    value: formatErrorValue(key, data[key]),
  }));
}

function ToolCardView({ tool }: { tool: ToolCard }) {
  const [open, setOpen] = useState(tool.status === "error" || tool.name === "download_url");
  useEffect(() => {
    // download_url 的产物卡默认展开，避免成功后被折叠在头部下面。
    if (tool.name === "download_url" && tool.status === "success") setOpen(true);
  }, [tool.name, tool.status]);
  const icon =
    tool.status === "success" ? "✓" : tool.status === "error" ? "✗" : tool.status === "pending" ? "…" : "▸";
  const statusLabel =
    tool.status === "success" ? "完成" : tool.status === "error" ? "失败" : tool.status === "pending" ? "待执行" : "运行中";
  const paramsText = useMemo(() => {
    const entries = Object.entries(tool.params);
    if (entries.length === 0) return "";
    return entries.map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join("\n");
  }, [tool.params]);
  const diff = useMemo(
    () => (tool.name === "edit_file" ? editFileDiff(tool.params) : null),
    [tool.name, tool.params],
  );
  const search = useMemo(
    () => (tool.name === "web_search" && tool.status === "success" ? parseSearchResult(tool.result) : null),
    [tool.name, tool.status, tool.result],
  );
  const download = useMemo(
    () => (tool.name === "download_url" && tool.status === "success" ? parseDownloadResult(tool.result) : null),
    [tool.name, tool.status, tool.result],
  );
  const errorRows = errorFieldRows(tool.errorData);

  return (
    <div className="tool-card" data-status={tool.status}>
      <div className="head" onClick={() => setOpen(!open)}>
        <span className="icon">{icon}</span>
        <span className="name">{toolLabel(tool.name)}</span>
        <span className="status">{statusLabel}</span>
      </div>
      {open && (
        <div className="body">
          {diff && diff.length > 0 && (
            <>
              <div className="label">修改预览</div>
              <DiffPreview rows={diff} />
            </>
          )}
          {paramsText && (
            <>
              <div className="label">参数</div>
              <pre>{redactSecrets(paramsText)}</pre>
            </>
          )}
          {search && search.results.length > 0 && (
            <>
              <div className="label">搜索结果{search.provider ? `（${search.provider}）` : ""}</div>
              <ol className="search-results">
                {search.results.map((hit) => (
                  <li key={hit.url}>
                    <a href={hit.url} target="_blank" rel="noopener noreferrer">
                      {redactSecrets(hit.title)}
                    </a>
                    {hit.published && <span className="search-published">{hit.published}</span>}
                    {hit.snippet && <div className="search-snippet">{redactSecrets(hit.snippet)}</div>}
                  </li>
                ))}
              </ol>
            </>
          )}
          {search && search.results.length === 0 && (
            <div className="search-empty">搜索没有返回结果；请换关键词，或检查搜索 Key / 配额。</div>
          )}
          {download && (
            <div className="artifact-card">
              <div className="artifact-head">
                <span className="artifact-file" title={redactSecrets(download.path || download.filename)}>
                  {redactSecrets(download.filename)}
                </span>
                <span className="artifact-size">
                  {formatBytes(download.bytes)}（{download.bytes} 字节）
                </span>
              </div>
              <div className="artifact-row">
                <span className="artifact-key">SHA-256</span>
                {download.sha256 ? (
                  <code title={download.sha256}>{shortHash(download.sha256)}</code>
                ) : (
                  <span className="artifact-muted">无</span>
                )}
              </div>
              <div className="artifact-row">
                <span className="artifact-key">来源</span>
                {download.url ? (
                  <a href={download.url} target="_blank" rel="noopener noreferrer">
                    {redactSecrets(download.url)}
                  </a>
                ) : (
                  <span className="artifact-muted">无</span>
                )}
              </div>
              {download.finalUrl && download.finalUrl !== download.url && (
                <div className="artifact-row">
                  <span className="artifact-key">最终地址</span>
                  <a href={download.finalUrl} target="_blank" rel="noopener noreferrer">
                    {redactSecrets(download.finalUrl)}
                  </a>
                </div>
              )}
              {download.path && (
                <div className="artifact-row">
                  <span className="artifact-key">保存位置</span>
                  <code title={redactSecrets(download.path)}>{redactSecrets(download.path)}</code>
                </div>
              )}
              {download.contentType && (
                <div className="artifact-row">
                  <span className="artifact-key">类型</span>
                  <span className="artifact-muted">{download.contentType}</span>
                </div>
              )}
            </div>
          )}
          {tool.result != null && !search && !download && (
            <>
              <div className="label">结果</div>
              <pre>{redactSecrets(tool.result)}</pre>
            </>
          )}
          {tool.error != null && (
            <>
              <div className="label">错误原因</div>
              <pre className="tool-error">{redactSecrets(tool.error)}</pre>
            </>
          )}
          {errorRows.length > 0 && (
            <>
              <div className="label">错误详情</div>
              <dl className="tool-error-data">
                {errorRows.map((row) => (
                  <div className="row" key={row.label}>
                    <dt>{row.label}</dt>
                    <dd>{redactSecrets(row.value)}</dd>
                  </div>
                ))}
              </dl>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/** 把一次 usage 事件渲染成紧凑的一行；缺失字段不编造。 */
function usageText(usage: UsageInfo): string {
  const parts: string[] = [];
  if (usage.totalTokens != null) {
    parts.push(`${usage.totalTokens} tokens`);
    if (usage.inputTokens != null || usage.outputTokens != null) {
      parts.push(`输入 ${usage.inputTokens ?? "?"} / 输出 ${usage.outputTokens ?? "?"}`);
    }
  } else {
    if (usage.inputTokens != null) parts.push(`输入 ${usage.inputTokens} tokens`);
    if (usage.outputTokens != null) parts.push(`输出 ${usage.outputTokens} tokens`);
  }
  if (usage.cacheRead != null) parts.push(`缓存读 ${usage.cacheRead}`);
  if (usage.cacheWrite != null) parts.push(`缓存写 ${usage.cacheWrite}`);
  if (usage.requests != null) parts.push(`请求 ${usage.requests} 次`);
  if (usage.errors != null) parts.push(`错误 ${usage.errors}`);
  if (usage.cost != null) parts.push(`$${usage.cost}`);
  return parts.join(" · ");
}

function sameTool(a: ToolCard, b: ToolCard): boolean {
  return (
    a.key === b.key &&
    a.callId === b.callId &&
    a.name === b.name &&
    a.status === b.status &&
    a.params === b.params &&
    a.result === b.result &&
    a.error === b.error &&
    a.errorData === b.errorData
  );
}

function areBlocksEqual(prev: { block: Block }, next: { block: Block }): boolean {
  const a = prev.block;
  const b = next.block;
  if (a.kind !== b.kind) return false;
  if (a.kind === "user" && b.kind === "user") {
    return a.text === b.text && a.rejected === b.rejected;
  }
  if (a.kind === "command" && b.kind === "command") {
    return (
      a.id === b.id &&
      a.command === b.command &&
      a.text === b.text &&
      a.pending === b.pending &&
      a.error === b.error
    );
  }
  if (a.kind === "user" || b.kind === "user") return false;
  if (a.kind === "command" || b.kind === "command") return false;
  if (a.text !== b.text || a.reasoning !== b.reasoning || a.streaming !== b.streaming) return false;
  if (a.turnError !== b.turnError || a.usage !== b.usage) return false;
  if (a.tools.length !== b.tools.length) return false;
  for (let i = 0; i < a.tools.length; i += 1) {
    if (!sameTool(a.tools[i], b.tools[i])) return false;
  }
  return true;
}

export const BlockView = memo(function BlockView({ block }: { block: Block }) {
  if (block.kind === "user") {
    return (
      <div className={`msg user${block.rejected ? " rejected" : ""}`}>
        {redactSecrets(block.text)}
        {block.rejected && <span className="rejected-label">未发送（被拒）</span>}
      </div>
    );
  }
  if (block.kind === "command") {
    const html = block.text.length > 0 ? renderMarkdown(block.text) : "";
    return (
      <div
        className={`msg assistant command${block.error ? " command-error" : ""}`}
        data-command={block.command}
      >
        <span className="cmd-badge">命令</span>
        <span className="cmd-text">{redactSecrets(block.command)}</span>
        {block.pending ? (
          <div className="cmd-pending">执行中…</div>
        ) : (
          html && <div className="md" dangerouslySetInnerHTML={{ __html: html }} />
        )}
      </div>
    );
  }
  const html = block.text.length > 0 ? renderMarkdown(block.text) : "";
  return (
    <div className="msg assistant">
      {block.reasoning.length > 0 && (
        <details className="reasoning">
          <summary>思考过程</summary>
          <pre>{redactSecrets(block.reasoning)}</pre>
        </details>
      )}
      {block.tools.map((t) => (
        <ToolCardView key={t.key} tool={t} />
      ))}
      {(block.text.length > 0 || block.streaming) && <div className="md" dangerouslySetInnerHTML={{ __html: html }} />}
      {block.streaming && <span className="cursor" aria-hidden="true" />}
      {block.turnError && <div className="turn-error">{redactSecrets(block.turnError)}</div>}
      {block.usage && usageText(block.usage) && <div className="usage">用量：{usageText(block.usage)}</div>}
    </div>
  );
}, areBlocksEqual);

