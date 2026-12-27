// 三栏桌面布局：会话侧栏 / 转录区 / 编辑器。中文文案。
// 展示组件、语音/通知/规则/会话操作 hooks 分别拆到 AppParts、AppSessionItem、
// AppDictation、AppNotifications、AppRuleProposals、AppSessionOps、AppHeader、
// AppSidebar、AppTranscript、AppComposer；此处保留默认导出 App。

import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  hasLiveTurn,
  initialState,
  isArchived,
  reducer,
  sessionTitle,
  type SessionState,
} from "./state";
import { newRequestId, type PermissionMode } from "./protocol";
import { setRedactionSecrets } from "./markdown";
import {
  catalogFromFetch,
  initialCatalog,
  withSelectedModel,
  type ModelCatalog,
} from "./models";
import { configFromSummary, isPermissionMode } from "./sessionConfig";
import {
  appendHistory,
  idleNavigation,
  recallDown,
  recallUp,
  type HistoryNavigation,
} from "./inputHistory";
import OpsDrawer from "./OpsDrawer";
import { notificationJumpParkedId, useParkedListNavigation } from "./parkedList";
import { fetchSessionEvents, useWsClient } from "./ws";
import { fetchCommands, runCommand, type CommandInfo } from "./ops";
import { newSessionId } from "./AppParts";
import { useDictation } from "./AppDictation";
import { useNotificationCenter } from "./AppNotifications";
import { useRuleProposals } from "./AppRuleProposals";
import { useSessionOps } from "./AppSessionOps";
import { useApprovalQueue } from "./AppApprovals";
import { useRetryFailedTurn } from "./AppRetry";
import { AppHeader } from "./AppHeader";
import { AppSidebar } from "./AppSidebar";
import { AppTranscript } from "./AppTranscript";
import { AppComposer } from "./AppComposer";

export default function App() {
  const [state, dispatch] = useReducer(reducer, undefined, initialState);

  // WS 需要“当前活动会话”，用 ref 避开闭包陈旧值。
  const sessionsRef = useRef<SessionState[]>(state.sessions);
  sessionsRef.current = state.sessions;
  const activeIdRef = useRef<string | null>(state.activeId);
  activeIdRef.current = state.activeId;
  const getActiveId = useCallback(() => activeIdRef.current, []);
  const findSession = useCallback((id: string) => sessionsRef.current.find((s) => s.info.id === id), []);
  const ws = useWsClient(dispatch, getActiveId, findSession);

  // 令牌绝不进入渲染内容：登记后由 markdown 出口统一抹掉。
  useEffect(() => {
    setRedactionSecrets([ws.conn.token]);
  }, [ws.conn.token]);

  const [draft, setDraft] = useState("");
  /** 斜杠命令补全：从 GET /api/commands 拉取，本地过滤。 */
  const [commands, setCommands] = useState<CommandInfo[]>([]);
  const [commandIndex, setCommandIndex] = useState(0);
  const [completionDismissed, setCompletionDismissed] = useState(false);
  const commandSeqRef = useRef(0);
  /** 中文输入法正在组合（Safari/旧 Chromium 的 isComposing 不可靠，需自记状态）。 */
  const composingRef = useRef(false);

  const [catalog, setCatalog] = useState<ModelCatalog>(initialCatalog);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [model, setModel] = useState<string>(() => catalog.models[0]?.id ?? "");
  const [permission, setPermission] = useState<PermissionMode>("ask");
  const [planMode, setPlanMode] = useState(false);
  const [configWarning, setConfigWarning] = useState<string | null>(null);
  /** 侧栏搜索、归档可见性与操作错误（非阻塞横幅）。 */
  const [search, setSearch] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [opError, setOpError] = useState<string | null>(null);
  /** “重试上一条”被副作用保护拦下时的非阻塞提示。 */
  const [retryNotice, setRetryNotice] = useState<string | null>(null);
  /** 运维抽屉：关闭即卸载，任务轮询随组件清理停止。 */
  const [opsOpen, setOpsOpen] = useState(false);
  /** C1/C2：运维抽屉初始页签与「查看」直达定位（拆在 parkedList.ts）。 */
  const { opsInitialTab, setOpsInitialTab, parkedFocus, openParkedList } =
    useParkedListNavigation(setOpsOpen);

  const selectSession = (id: string) => {
    setRetryNotice(null);
    dispatch({ type: "switch", sessionId: id });
  };
  const {
    notifications,
    unreadCount,
    notificationsOpen,
    setNotificationsOpen,
    focusedNotificationId,
    focusNotification,
    openNotification,
    handleNotificationAction,
    markAllRead,
  } = useNotificationCenter({
    conn: ws.conn,
    ready: ws.ready,
    notificationEventVersion: ws.notificationEventVersion,
    reloadSessions: ws.reloadSessions,
    sessionsRef,
    selectSession,
    openParkedList,
  });
  const {
    ruleProposals,
    ruleProposalNotice,
    ruleProposalBusyId,
    handleSaveRuleProposal,
    handleDismissRuleProposal,
  } = useRuleProposals({
    conn: ws.conn,
    ready: ws.ready,
    notificationEventVersion: ws.notificationEventVersion,
  });

  // Ctrl/Cmd+K 打开运维面板；Esc 关闭。输入框内仍生效，但只在组合键时拦截。
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (!opsOpen) setOpsInitialTab("tasks");
        setOpsOpen((open) => !open);
        return;
      }
      if (event.key === "Escape" && opsOpen) {
        setOpsOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [opsOpen]);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  /** 已发送提示的历史；只存内存，刷新即清空。 */
  const promptHistoryRef = useRef<HistoryNavigation>(idleNavigation([]));
  /** F8：懒加载更早消息时记录滚动位置，载入后保持视口不跳。 */
  const prependAnchorRef = useRef<{ scrollHeight: number; scrollTop: number } | null>(null);
  const loadingEarlierRef = useRef(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const [earlierError, setEarlierError] = useState<string | null>(null);

  const active = state.sessions.find((s) => s.info.id === state.activeId) ?? null;
  const { queuedApprovalsRef, approvalNotice, setApprovalNotice, setApprovalQueueVersion } = useApprovalQueue({
    ws, dispatch, state,
  });
  const { retryFailedTurn } = useRetryFailedTurn({
    ws, active, planMode, permission, model, dispatch, state, setRetryNotice,
  });
  const loadEarlierHistory = useCallback(
    async (session: SessionState) => {
      if (loadingEarlierRef.current) return;
      const beforeSeq = session.historyTruncatedBefore;
      if (beforeSeq == null || beforeSeq <= 1) return;
      loadingEarlierRef.current = true;
      setLoadingEarlier(true);
      setEarlierError(null);
      const el = transcriptRef.current;
      const anchor = el ? { scrollHeight: el.scrollHeight, scrollTop: el.scrollTop } : null;
      const result = await fetchSessionEvents(ws.conn, session.info.id, {
        beforeSeq,
        limit: 50,
      });
      loadingEarlierRef.current = false;
      setLoadingEarlier(false);
      if (result.error) {
        setEarlierError(result.error);
        return;
      }
      if (anchor) prependAnchorRef.current = anchor;
      const nextTruncated =
        result.hasMore && result.oldestSeq != null ? result.oldestSeq : undefined;
      dispatch({
        type: "prepend-events",
        sessionId: session.info.id,
        events: result.events,
        nextTruncatedBefore: nextTruncated,
      });
    },
    [ws.conn],
  );
  const handleTranscriptScroll = () => {
    const el = transcriptRef.current;
    if (!el || !active) return;
    if (el.scrollTop > 8) return;
    if (active.historyTruncatedBefore == null) return;
    if (loadingEarlierRef.current) return;
    void loadEarlierHistory(active);
  };
  const canStop = hasLiveTurn(active);
  /** 侧栏/顶部并行任务计数：只算 /api/sessions 明确报告 active 的会话。 */
  const activeCount = useMemo(
    () => state.sessions.filter((session) => session.info.active).length,
    [state.sessions],
  );

  /** 侧栏：归档默认隐藏、搜索按标题/id、按 updatedAt 倒序。 */
  const visibleSessions = useMemo(() => {
    const query = search.trim().toLowerCase();
    return state.sessions
      .filter((s) => showArchived || !isArchived(s))
      .filter((s) => {
        if (!query) return true;
        return `${sessionTitle(s)} ${s.info.id}`.toLowerCase().includes(query);
      })
      .slice()
      .sort(
        (a, b) =>
          (b.info.updatedAt ?? b.info.createdAt ?? 0) - (a.info.updatedAt ?? a.info.createdAt ?? 0),
      );
  }, [state.sessions, search, showArchived]);

  const loadModels = useCallback(async () => {
    setModelsLoading(true);
    const result = await ws.fetchModels();
    if (result.aborted) return; // 已被更新的一次请求取代
    setCatalog(catalogFromFetch(result.models, result.error));
    setModelsLoading(false);
  }, [ws.fetchModels]);

  // 斜杠命令元信息只读一次；失败时保留空列表，不影响普通输入。
  useEffect(() => {
    if (!ws.conn.configured) return;
    const controller = new AbortController();
    void fetchCommands(ws.conn, controller.signal).then((result) => {
      if (result.data) setCommands(result.data);
    });
    return () => controller.abort();
  }, [ws.conn.configured, ws.conn.wsUrl, ws.conn.token]);

  // 输入以 / 开头且尚未输入空格时，展示命令补全候选。
  const commandQuery =
    draft.startsWith("/") && !/\s/.test(draft) ? draft.slice(1).toLowerCase() : null;
  const filteredCommands = useMemo(() => {
    if (commandQuery === null) return [];
    return commands.filter((command) => command.name.toLowerCase().includes(commandQuery));
  }, [commands, commandQuery]);
  const showCommandMenu =
    commandQuery !== null && !completionDismissed && filteredCommands.length > 0;
  const activeCommandIndex =
    filteredCommands.length > 0 ? Math.min(commandIndex, filteredCommands.length - 1) : 0;

  // welcome / 重连后刷新模型目录（daemon 可能换了网关或模型集）。
  const prevReady = useRef(false);
  useEffect(() => {
    if (ws.ready && !prevReady.current) void loadModels();
    prevReady.current = ws.ready;
  }, [ws.ready, loadModels]);

  // 切换会话时用摘要初始化控件；当前会话的 session.updated（以及其它摘要更新）
  // 到达时同步 model / permissionMode / mode，避免 /plan、/apply、/model 被下一条
  // 消息里的旧控件值冲掉。
  useEffect(() => {
    const s = sessionsRef.current.find((x) => x.info.id === activeIdRef.current);
    if (!s) return;
    const next = configFromSummary(s.info, {
      model,
      permission,
      mode: planMode ? "plan" : "normal",
    });
    setModel(next.model);
    setPermission(next.permission);
    setPlanMode(next.mode === "plan");
    setConfigWarning(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.activeId, active?.info.model, active?.info.permissionMode, active?.info.mode]);



  const { patchConfig, renameSession, archiveSession, deleteSession, toggleArchived } = useSessionOps({
    ws,
    dispatch,
    active,
    state,
    showArchived,
    setShowArchived,
    setOpError,
    setConfigWarning,
  });

  const modelOptions = useMemo(() => withSelectedModel(catalog.models, model), [catalog.models, model]);

  // 自动滚动到底部；懒加载更早消息时改为保持当前视口位置。
  useEffect(() => {
    const el = transcriptRef.current;
    if (!el) return;
    const anchor = prependAnchorRef.current;
    if (anchor) {
      prependAnchorRef.current = null;
      el.scrollTop = el.scrollHeight - anchor.scrollHeight + anchor.scrollTop;
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [active, active?.blocks]);

  // 断线重连后要复活的会话：非草稿且本地状态不是 idle（生成中/已认领回合/待审批）。
  // 只订阅 active 会话会让其它会话永远停在断线前的「生成中」。
  const resumeIds = useMemo(
    () =>
      state.sessions
        .filter(
          (s) =>
            !s.local &&
            (s.isStreaming || Boolean(s.activeRequestId) || s.pendingApprovals.length > 0),
        )
        .map((s) => s.info.id)
        .sort()
        .join("|"),
    [state.sessions],
  );

  // 活动会话一变就订阅（幂等，只发一帧）。本地草稿等首次 prompt 后再订阅：
  // sendPrompt 会登记订阅，事件不丢，也不为草稿 id 提前建订阅。
  // 重连后除活动会话外，所有非 idle 会话也补一次 subscribe，靠 snapshot 对账。
  useEffect(() => {
    if (!ws.ready) return;
    if (state.activeId && !active?.local) ws.subscribe(state.activeId);
    for (const id of resumeIds.split("|")) {
      if (id) ws.subscribe(id);
    }
  }, [state.activeId, ws.ready, resumeIds, ws.subscribe]);

  // 并行任务进度来自 /api/sessions 的 active 字段；WS 只在 turn.end 等时刻
  // 刷新列表，长回合期间靠低频轮询让侧栏徽标/顶部计数保持新鲜。
  useEffect(() => {
    if (!ws.ready) return;
    const timer = window.setInterval(() => {
      void ws.reloadSessions();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [ws.ready, ws.reloadSessions]);



  /** R21：操作记录页「跳到会话」→ 关闭抽屉并切到对应会话。 */
  const openSessionFromOps = (target: string) => {
    setOpsOpen(false);
    if (sessionsRef.current.some((session) => session.info.id === target)) {
      selectSession(target);
    } else {
      void ws.reloadSessions(true).then(() => selectSession(target));
    }
  };

  // F1：点击 Windows 系统通知 → 主进程负责聚焦窗口，这里跳到对应会话；
  // C2：带 notificationId 时同时打开通知中心并定位到这条通知（如延迟发信）。
  useEffect(() => {
    const bridge = window.personalAgent;
    if (typeof bridge?.onNotificationJump !== "function") return;
    const unsubscribe = bridge.onNotificationJump((payload) => {
      const notificationId =
        payload && typeof payload.notificationId === "string"
          ? payload.notificationId.trim()
          : "";
      const target =
        payload && typeof payload.sessionId === "string" ? payload.sessionId.trim() : "";
      const jumpParkedId = notificationJumpParkedId(payload);
      if (jumpParkedId) {
        openParkedList(jumpParkedId);
        return;
      }
      if (notificationId) focusNotification(notificationId);
      else setNotificationsOpen(false);
      if (!target) return;
      setRetryNotice(null);
      if (sessionsRef.current.some((session) => session.info.id === target)) {
        dispatch({ type: "switch", sessionId: target });
      } else {
        void ws.reloadSessions(true).then(() =>
          dispatch({ type: "switch", sessionId: target }),
        );
      }
    });
    return typeof unsubscribe === "function" ? unsubscribe : undefined;
  }, [ws.reloadSessions, focusNotification, openParkedList]);


  /** 执行斜杠命令：不发送 prompt 帧，改走 POST /api/command。 */
  const executeCommand = (raw: string) => {
    const text = raw.trim();
    if (!text || !ws.conn.configured) return;
    setRetryNotice(null);
    const sessionId = state.activeId ?? newSessionId();
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    commandSeqRef.current += 1;
    const id = `command-${commandSeqRef.current}`;
    dispatch({ type: "local-command", sessionId, id, command: text });
    setRetryNotice(null);
    setDraft("");
    setCompletionDismissed(false);
    setCommandIndex(0);
    promptHistoryRef.current = idleNavigation(
      appendHistory(promptHistoryRef.current.entries, text),
    );
    void runCommand(ws.conn, text, sessionId).then((result) => {
      const failed = Boolean(result.error);
      dispatch({
        type: "command-result",
        sessionId,
        id,
        text: failed ? result.error ?? "命令执行失败" : result.data ?? "",
        error: failed,
      });
      // B1：/session new、/session switch 的结果带目标会话 id，据此切到目标会话。
      if (!failed && result.sessionId && result.sessionId !== sessionId) {
        dispatch({ type: "open-session", sessionId: result.sessionId });
      }
    });
  };

  /** F13：撤销某个会话最近一轮的文件改动。
   *  先调用 /undo 拿清单并让用户确认，确认后再调用 /undo confirm 真正恢复。 */
  const undoSessionFiles = (sessionId: string) => {
    if (!ws.conn.configured) return;
    const recordCommand = (command: string, text: string, error = false) => {
      commandSeqRef.current += 1;
      const id = `command-${commandSeqRef.current}`;
      dispatch({ type: "local-command", sessionId, id, command });
      dispatch({ type: "command-result", sessionId, id, text, error });
    };
    void runCommand(ws.conn, "/undo", sessionId).then((preview) => {
      if (preview.error) {
        recordCommand("/undo", preview.error, true);
        return;
      }
      const listing = preview.data ?? "";
      const confirmed =
        typeof window !== "undefined" && typeof window.confirm === "function"
          ? window.confirm(`${listing}\n\n确认撤销以上文件改动？`)
          : false;
      if (!confirmed) {
        recordCommand("/undo", `${listing}\n（已取消，未修改文件）`);
        return;
      }
      return runCommand(ws.conn, "/undo confirm", sessionId).then((result) => {
        recordCommand(
          "/undo confirm",
          result.error ? result.error : result.data ?? "",
          Boolean(result.error),
        );
      });
    });
  };

  const send = () => {
    const text = draft.trim();
    if (!text) return;
    if (text.startsWith("/")) {
      executeCommand(text);
      return;
    }
    if (!ws.ready) return;
    setRetryNotice(null);
    const sessionId = state.activeId ?? newSessionId();
    const requestId = newRequestId();
    // 新建会话先本地插入；首次 prompt 到达 daemon 时才在服务端落库。
    if (!state.sessions.some((s) => s.info.id === sessionId)) {
      dispatch({ type: "new-session", sessionId });
    }
    const mode = planMode ? "plan" : "normal";
    dispatch({
      type: "local-user",
      sessionId,
      text,
      requestId,
      mode,
      permission,
      model,
    });
    // sendPrompt 内部登记订阅（daemon 在 prompt 路径自动订阅），无需额外帧。
    const sent = ws.sendPrompt(
      requestId,
      sessionId,
      text,
      mode,
      permission,
      model,
    );
    if (!sent) {
      // socket 在 ready 检查与 send 之间断掉：不能把这条消息留在「已发送」。
      dispatch({
        type: "receipt",
        msg: {
          type: "receipt",
          requestId,
          status: "rejected",
          sessionId,
          message: "连接已断，消息未发送；重连后再试。",
        },
      });
    }
    promptHistoryRef.current = idleNavigation(appendHistory(promptHistoryRef.current.entries, text));
    setDraft("");
  };

  const stop = () => {
    if (!active?.activeRequestId) return;
    if (active.abortSentFor === active.activeRequestId) return;
    const requestId = active.activeRequestId;
    ws.sendAbort(requestId, active.info.id);
    dispatch({ type: "abort-intent", sessionId: active.info.id });
  };

  const {
    dictationState,
    setDictationState,
    dictationError,
    setDictationError,
    recordSeconds,
    toggleDictation,
  } = useDictation({ conn: ws.conn, textareaRef, draft, setDraft });


  const newSession = () => {
    dispatch({ type: "new-session", sessionId: newSessionId() });
  };

  /** R14 收件箱「让 agent 起草回复」：新建会话并把带 untrusted 包裹的邮件作为首条消息发送。 */
  const startDraftReply = (prompt: string) => {
    const text = prompt.trim();
    if (!text) return;
    if (!ws.ready) {
      setRetryNotice("连接未就绪，起草回复未发送；请重新连接后再试。");
      return;
    }
    setOpsOpen(false);
    setRetryNotice(null);
    const sessionId = newSessionId();
    const requestId = newRequestId();
    dispatch({ type: "new-session", sessionId });
    const mode = planMode ? "plan" : "normal";
    dispatch({
      type: "local-user",
      sessionId,
      text,
      requestId,
      mode,
      permission,
      model,
    });
    const sent = ws.sendPrompt(requestId, sessionId, text, mode, permission, model);
    if (!sent) {
      dispatch({
        type: "receipt",
        msg: {
          type: "receipt",
          requestId,
          status: "rejected",
          sessionId,
          message: "连接已断，消息未发送；重连后再试。",
        },
      });
    }
  };

  const changeModel = (id: string) => {
    setModel(id);
    patchConfig({ model: id });
  };

  const changePermission = (value: string) => {
    if (!isPermissionMode(value)) return;
    setPermission(value);
    patchConfig({ permissionMode: value });
  };

  const changePlan = (checked: boolean) => {
    setPlanMode(checked);
    patchConfig({ mode: checked ? "plan" : "normal" });
  };

  /** 替换文本后把光标放回起点，方便连续按 ArrowUp/ArrowDown 浏览。 */
  const moveCaret = (position: "start" | "end") => {
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (!el) return;
      const offset = position === "start" ? 0 : el.value.length;
      el.setSelectionRange(offset, offset);
    });
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    const composing = e.nativeEvent.isComposing || composingRef.current;
    if (showCommandMenu && !composing) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setCommandIndex((activeCommandIndex + 1) % filteredCommands.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setCommandIndex(
          (activeCommandIndex - 1 + filteredCommands.length) % filteredCommands.length,
        );
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        setDraft(`/${filteredCommands[activeCommandIndex].name}`);
        setCompletionDismissed(true);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setCompletionDismissed(true);
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      // 输入法组合期间的 Enter 是在选候选词，不能当发送；Safari/旧 Chromium
      // 的 isComposing 不可靠，composingRef 由 onCompositionStart/End 兜底。
      if (composing) return;
      e.preventDefault();
      if (showCommandMenu) {
        executeCommand(`/${filteredCommands[activeCommandIndex].name}`);
        return;
      }
      send();
      return;
    }
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    // 带修饰键、输入法组合中、有选区或光标不在开头时都不拦截方向键。
    if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.nativeEvent.isComposing || composingRef.current) return;
    const el = e.currentTarget;
    if (el.selectionStart !== 0 || el.selectionEnd !== 0) return;

    const nav = promptHistoryRef.current;
    if (e.key === "ArrowUp" && nav.entries.length === 0) return;
    if (e.key === "ArrowDown" && nav.index >= nav.entries.length) return;

    const result = e.key === "ArrowUp" ? recallUp(nav, draft) : recallDown(nav, draft);
    promptHistoryRef.current = result.navigation;
    e.preventDefault();
    setDraft(result.text);
    // 越过末尾恢复草稿时把光标放到末尾，其余情况回到起点以支持连续浏览。
    moveCaret(result.navigation.index >= result.navigation.entries.length ? "end" : "start");
  };

  if (!ws.conn.configured) {
    return (
      <div className="app unconfigured">
        <div className="unconfigured-panel" role="alert">
          <h1>未配置连接</h1>
          <p>请从桌面壳启动，或用 <code>window.__PA_CONNECTION__</code> 注入连接信息。</p>
          <p className="unconfigured-hint">
            出于令牌安全，生产构建不会从页面存储读取 daemon 令牌。
          </p>
        </div>
      </div>
    );
  }


  return (
    <div className="app">
      <AppHeader
        state={state}
        conn={ws.conn}
        opsOpen={opsOpen}
        onOpenOps={() => {
          setOpsInitialTab("tasks");
          setOpsOpen(true);
        }}
        activeCount={activeCount}
        unreadCount={unreadCount}
        notificationsOpen={notificationsOpen}
        setNotificationsOpen={setNotificationsOpen}
        focusedNotificationId={focusedNotificationId}
        notifications={notifications}
        openNotification={openNotification}
        handleNotificationAction={handleNotificationAction}
        markAllRead={markAllRead}
      />
      <AppSidebar
        newSession={newSession}
        search={search}
        setSearch={setSearch}
        showArchived={showArchived}
        toggleArchived={toggleArchived}
        visibleSessions={visibleSessions}
        sessions={state.sessions}
        activeId={state.activeId}
        selectSession={selectSession}
        renameSession={renameSession}
        archiveSession={archiveSession}
        deleteSession={deleteSession}
        undoSessionFiles={undoSessionFiles}
        opError={opError}
        sessionsError={state.sessionsError}
        setOpError={setOpError}
      />
      <main className="main">
        <AppTranscript
          transcriptRef={transcriptRef}
          handleTranscriptScroll={handleTranscriptScroll}
          active={active}
          loadingEarlier={loadingEarlier}
          loadEarlierHistory={loadEarlierHistory}
          earlierError={earlierError}
          retryFailedTurn={retryFailedTurn}
          ws={ws}
          dispatch={dispatch}
          state={state}
          retryNotice={retryNotice}
          setRetryNotice={setRetryNotice}
          approvalNotice={approvalNotice}
          setApprovalNotice={setApprovalNotice}
          dictationError={dictationError}
          setDictationError={setDictationError}
          setDictationState={setDictationState}
          ruleProposals={ruleProposals}
          ruleProposalNotice={ruleProposalNotice}
          ruleProposalBusyId={ruleProposalBusyId}
          handleSaveRuleProposal={handleSaveRuleProposal}
          handleDismissRuleProposal={handleDismissRuleProposal}
          queuedApprovalsRef={queuedApprovalsRef}
          setApprovalQueueVersion={setApprovalQueueVersion}
        />
        <AppComposer
          dictationState={dictationState}
          recordSeconds={recordSeconds}
          toggleDictation={toggleDictation}
          ws={ws}
          draft={draft}
          setDraft={setDraft}
          setCommandIndex={setCommandIndex}
          setCompletionDismissed={setCompletionDismissed}
          showCommandMenu={showCommandMenu}
          filteredCommands={filteredCommands}
          activeCommandIndex={activeCommandIndex}
          textareaRef={textareaRef}
          onKeyDown={onKeyDown}
          composingRef={composingRef}
          model={model}
          modelOptions={modelOptions}
          catalog={catalog}
          modelsLoading={modelsLoading}
          loadModels={loadModels}
          changeModel={changeModel}
          permission={permission}
          changePermission={changePermission}
          planMode={planMode}
          changePlan={changePlan}
          canStop={canStop}
          stop={stop}
          send={send}
          configWarning={configWarning}
        />
      </main>

      {opsOpen && (
        <OpsDrawer
          conn={ws.conn}
          onClose={() => setOpsOpen(false)}
          context={state.context}
          sessionId={state.activeId}
          onDraftReply={startDraftReply}
          onSelectSession={openSessionFromOps}
          initialTab={opsInitialTab} parkedFocus={parkedFocus}
        />
      )}
    </div>
  );
}

