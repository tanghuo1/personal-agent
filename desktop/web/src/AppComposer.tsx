// 底部输入区：语音输入、斜杠命令补全、模型/权限/计划模式与发送/停止（从 App.tsx 拆出）。

import type { Dispatch, RefObject, SetStateAction } from "react";
import type { ModelInfo, PermissionMode } from "./protocol";
import { modelLabel, type ModelCatalog } from "./models";
import type { CommandInfo } from "./ops";
import type { WsClient } from "./ws";
import { PERMISSION_LABELS, Spinner, formatRecordTime, type DictationState } from "./AppParts";

export function AppComposer({
  dictationState,
  recordSeconds,
  toggleDictation,
  ws,
  draft,
  setDraft,
  setCommandIndex,
  setCompletionDismissed,
  showCommandMenu,
  filteredCommands,
  activeCommandIndex,
  textareaRef,
  onKeyDown,
  composingRef,
  model,
  modelOptions,
  catalog,
  modelsLoading,
  loadModels,
  changeModel,
  permission,
  changePermission,
  planMode,
  changePlan,
  canStop,
  stop,
  send,
  configWarning,
}: {
  dictationState: DictationState;
  recordSeconds: number;
  toggleDictation: () => void;
  ws: WsClient;
  draft: string;
  setDraft: Dispatch<SetStateAction<string>>;
  setCommandIndex: Dispatch<SetStateAction<number>>;
  setCompletionDismissed: Dispatch<SetStateAction<boolean>>;
  showCommandMenu: boolean;
  filteredCommands: CommandInfo[];
  activeCommandIndex: number;
  textareaRef: RefObject<HTMLTextAreaElement>;
  onKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  composingRef: { current: boolean };
  model: string;
  modelOptions: ModelInfo[];
  catalog: ModelCatalog;
  modelsLoading: boolean;
  loadModels: () => Promise<void>;
  changeModel: (id: string) => void;
  permission: PermissionMode;
  changePermission: (value: string) => void;
  planMode: boolean;
  changePlan: (checked: boolean) => void;
  canStop: boolean;
  stop: () => void;
  send: () => void;
  configWarning: string | null;
}) {
  return (
        <footer className="composer">
          <div className="composer-input">
            <button
              type="button"
              className="mic-btn"
              data-state={dictationState}
              onClick={toggleDictation}
              disabled={!ws.ready || dictationState === "transcribing"}
              aria-label={
                dictationState === "recording"
                  ? "停止录音"
                  : dictationState === "transcribing"
                    ? "正在转写"
                    : dictationState === "error"
                      ? "语音输入（点击重试）"
                      : "开始语音输入"
              }
              title={
                dictationState === "recording"
                  ? "停止录音"
                  : dictationState === "transcribing"
                    ? "正在转写…"
                    : dictationState === "error"
                      ? "语音输入（点击重试）"
                      : "语音输入"
              }
            >
              {dictationState === "recording" ? (
                <>
                  <span className="mic-dot" aria-hidden="true">
                    ●
                  </span>
                  <span className="mic-time">{formatRecordTime(recordSeconds)}</span>
                </>
              ) : dictationState === "transcribing" ? (
                <>
                  <Spinner size={12} />
                  <span className="mic-label">转写中</span>
                </>
              ) : (
                <span aria-hidden="true">🎤</span>
              )}
            </button>
            {showCommandMenu && (
              <div className="command-menu" role="listbox" aria-label="斜杠命令补全">
                {filteredCommands.map((command, index) => (
                  <div
                    key={command.name}
                    role="option"
                    aria-selected={index === activeCommandIndex}
                    className={`command-option${index === activeCommandIndex ? " active" : ""}`}
                    onMouseDown={(event) => {
                      event.preventDefault();
                      setDraft(`/${command.name}`);
                      setCompletionDismissed(true);
                    }}
                  >
                    <span className="command-name">/{command.name}</span>
                    <span className="command-desc">{command.description}</span>
                  </div>
                ))}
              </div>
            )}
            <textarea
              ref={textareaRef}
              value={draft}
              placeholder="输入消息，Enter 发送，Shift+Enter 换行；/ 执行命令"
              onChange={(e) => {
                setDraft(e.target.value);
                setCommandIndex(0);
                setCompletionDismissed(false);
              }}
              onKeyDown={onKeyDown}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onBlur={() => {
                // 兜底：某些浏览器在失焦时只结束组合、不触发 compositionend。
                composingRef.current = false;
              }}
              disabled={!ws.ready}
            />
          </div>
          <div className="controls">
            <select
              value={model}
              onChange={(e) => changeModel(e.target.value)}
              title={catalog.warning ?? "模型"}
              disabled={!ws.ready || modelsLoading}
            >
              {modelOptions.map((m) => (
                <option key={m.id} value={m.id}>
                  {modelLabel(m)}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="reload-models"
              onClick={() => void loadModels()}
              disabled={!ws.ready || modelsLoading}
              title="刷新模型列表"
            >
              {modelsLoading ? "…" : "↻"}
            </button>
            <select value={permission} onChange={(e) => changePermission(e.target.value)} title="权限模式">
              {(Object.keys(PERMISSION_LABELS) as PermissionMode[]).map((v) => (
                <option key={v} value={v}>
                  权限：{PERMISSION_LABELS[v]}
                </option>
              ))}
            </select>
            <label className="plan-toggle">
              <input type="checkbox" checked={planMode} onChange={(e) => changePlan(e.target.checked)} />
              计划模式
            </label>
            <span className="spacer" />
            {canStop ? (
              <button className="stop" onClick={stop}>
                停止
              </button>
            ) : (
              <button className="send" onClick={send} disabled={!ws.ready || draft.trim().length === 0}>
                发送
              </button>
            )}
          </div>
          <div className="permission-note" role="note">
            auto 下读过外部内容后，任何写、执行、外发、建定时仍需确认
          </div>
          {(catalog.warning || configWarning) && (
            <div className="composer-warnings">
              {catalog.warning && (
                <span className="models-warning" title={catalog.warning}>
                  {catalog.warning}
                </span>
              )}
              {configWarning && (
                <span className="config-warning" title={configWarning}>
                  {configWarning}
                </span>
              )}
            </div>
          )}
          <div className="hint">
            {!ws.ready
              ? `正在连接 ${ws.conn.wsUrl} …`
              : `已就绪 · 权限：${PERMISSION_LABELS[permission]} · ${model}`}
          </div>
        </footer>
  );
}
