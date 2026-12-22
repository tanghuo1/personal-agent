// 运维抽屉日志/诊断/设置页签的状态与操作（从 OpsDrawer.tsx 拆出）。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  DEFAULT_BRIEFING_TIME, clearBrowserProfile, diagnosticsOverallStatus, fetchBriefingPreset, fetchBrowserProfile, fetchDiagnostics, fetchLogs, fetchMemory, fetchUsage, filterLogEntries, parseLogLines, saveBriefingPreset, savePreferences,
  type BriefingPreset, type BrowserProfileStatus, type DiagnosticStatus, type DiagnosticsPayload, type LogLevelFilter, type LogName, type LogsPayload, type UsagePayload,
} from "./ops";
import { type OpsTab } from "./OpsDrawerParts";
import type { ConnectionInfo } from "./protocol";
import { loadNotificationPrefs, saveNotificationPrefs, type SystemNotificationPrefs } from "./notificationSettings";

export function useLogsTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [logName, setLogName] = useState<LogName>("agent");
  const [logLevel, setLogLevel] = useState<LogLevelFilter>("all");
  const [logs, setLogs] = useState<LogsPayload | null>(null);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const logAbortRef = useRef<AbortController | null>(null);

  const logEntries = useMemo(() => (logs ? parseLogLines(logs.lines) : []), [logs]);
  const visibleLogEntries = useMemo(() => filterLogEntries(logEntries, logLevel), [logEntries, logLevel]);

  const loadLogs = useCallback(
    async (name: LogName) => {
      logAbortRef.current?.abort();
      const controller = new AbortController();
      logAbortRef.current = controller;
      setLogsLoading(true);
      const result = await fetchLogs(conn, name, controller.signal);
      if (controller.signal.aborted) return;
      setLogsLoading(false);
      if (result.data) {
        setLogs(result.data);
        setLogsError(null);
      } else if (result.error) {
        setLogsError(result.error);
      }
    },
    [conn],
  );

  // 日志页签：切换类型或切入页签时拉取；离开页签中止在途请求。
  useEffect(() => {
    if (tab === "logs") void loadLogs(logName);
    else logAbortRef.current?.abort();
  }, [tab, logName, loadLogs]);

  const changeLogName = (name: LogName) => {
    setLogs(null);
    setLogsError(null);
    setLogName(name);
  };

  useEffect(() => () => {
    logAbortRef.current?.abort();
  }, []);

  return { logName, setLogName, logLevel, setLogLevel, logs, setLogs, logsError, setLogsError, logsLoading, setLogsLoading, logAbortRef, logEntries, visibleLogEntries, loadLogs, changeLogName };
}

export function useDiagnosticsTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [diagnostics, setDiagnostics] = useState<DiagnosticsPayload | null>(null);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false);
  const diagnosticsAbortRef = useRef<AbortController | null>(null);

  const diagnosticsStatus: DiagnosticStatus | null = diagnostics
    ? diagnosticsOverallStatus(diagnostics)
    : null;

  const loadDiagnostics = useCallback(async () => {
    diagnosticsAbortRef.current?.abort();
    const controller = new AbortController();
    diagnosticsAbortRef.current = controller;
    setDiagnosticsLoading(true);
    const result = await fetchDiagnostics(conn, controller.signal);
    if (controller.signal.aborted) return;
    setDiagnosticsLoading(false);
    if (result.data) {
      setDiagnostics(result.data);
      setDiagnosticsError(null);
    } else if (result.error) {
      setDiagnosticsError(result.error);
    }
  }, [conn]);

  // 诊断页签与设置页签（安全体检）共用：切入时拉取一次，只在用户点「刷新」时重取；离开时中止。
  useEffect(() => {
    if (tab === "diagnostics" || tab === "settings") void loadDiagnostics();
    else diagnosticsAbortRef.current?.abort();
  }, [tab, loadDiagnostics]);

  useEffect(() => () => {
    diagnosticsAbortRef.current?.abort();
  }, []);

  return { diagnostics, setDiagnostics, diagnosticsError, setDiagnosticsError, diagnosticsLoading, setDiagnosticsLoading, diagnosticsAbortRef, diagnosticsStatus, loadDiagnostics };
}

export function useSettingsTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  // F1：系统通知开关（默认开）与免打扰时段（默认 23:00–08:00）。
  const [notifPrefs, setNotifPrefs] = useState<SystemNotificationPrefs>(() =>
    loadNotificationPrefs(),
  );
  const [notifSaved, setNotifSaved] = useState(false);
  const updateNotifPrefs = (patch: Partial<SystemNotificationPrefs>) => {
    const saved = saveNotificationPrefs({ ...notifPrefs, ...patch });
    setNotifPrefs(saved);
    setNotifSaved(true);
  };
  // F2：每日早报开关与时间（默认 08:00），由 daemon 管理预设定时任务。
  const [briefingPreset, setBriefingPreset] = useState<BriefingPreset>({
    enabled: false,
    time: DEFAULT_BRIEFING_TIME,
    scheduleId: null,
  });
  const [briefingError, setBriefingError] = useState<string | null>(null);
  const [briefingSaved, setBriefingSaved] = useState(false);
  const briefingAbortRef = useRef<AbortController | null>(null);
  // F10：用量面板（今日/本月/上限/按模型拆分）。
  const [usage, setUsage] = useState<UsagePayload | null>(null);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const usageAbortRef = useRef<AbortController | null>(null);
  // F6：浏览器持久 profile 状态与一键清除。
  const [browserProfile, setBrowserProfile] = useState<BrowserProfileStatus | null>(null);
  const [browserProfileError, setBrowserProfileError] = useState<string | null>(null);
  const [browserProfileCleared, setBrowserProfileCleared] = useState(false);
  const browserProfileAbortRef = useRef<AbortController | null>(null);
  // B3：发信撤回窗口（秒），通过 /api/preferences 保存为 mailSendDelaySeconds。
  const [mailDelayInput, setMailDelayInput] = useState("");
  const [mailDelaySaving, setMailDelaySaving] = useState(false);
  const [mailDelaySaved, setMailDelaySaved] = useState(false);
  const [mailDelayError, setMailDelayError] = useState<string | null>(null);
  const mailDelayAbortRef = useRef<AbortController | null>(null);
  // C1：离线待批开关（默认开），通过 /api/preferences 保存为 parkUnconfirmedActions。
  const [parkUnconfirmed, setParkUnconfirmed] = useState(true);
  const [parkUnconfirmedSaving, setParkUnconfirmedSaving] = useState(false);
  const [parkUnconfirmedSaved, setParkUnconfirmedSaved] = useState(false);
  const [parkUnconfirmedError, setParkUnconfirmedError] = useState<string | null>(null);
  const parkUnconfirmedAbortRef = useRef<AbortController | null>(null);

  const loadParkUnconfirmed = useCallback(async () => {
    parkUnconfirmedAbortRef.current?.abort();
    const controller = new AbortController();
    parkUnconfirmedAbortRef.current = controller;
    const result = await fetchMemory(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      const value = result.data.preferences.parkUnconfirmedActions;
      setParkUnconfirmed(typeof value === "boolean" ? value : true);
      setParkUnconfirmedError(null);
      setParkUnconfirmedSaved(false);
    } else if (result.error) {
      setParkUnconfirmedError(result.error);
    }
  }, [conn]);

  const handleToggleParkUnconfirmed = useCallback(async (next: boolean) => {
    if (parkUnconfirmedSaving) return;
    setParkUnconfirmedSaving(true);
    setParkUnconfirmedSaved(false);
    setParkUnconfirmedError(null);
    const result = await savePreferences(conn, { parkUnconfirmedActions: next });
    setParkUnconfirmedSaving(false);
    if (result.data) {
      const stored = result.data.parkUnconfirmedActions;
      setParkUnconfirmed(typeof stored === "boolean" ? stored : next);
      setParkUnconfirmedSaved(true);
    } else if (result.error) {
      setParkUnconfirmedError(result.error);
    }
  }, [conn, parkUnconfirmedSaving]);

  const loadMailDelay = useCallback(async () => {
    mailDelayAbortRef.current?.abort();
    const controller = new AbortController();
    mailDelayAbortRef.current = controller;
    const result = await fetchMemory(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      const value = result.data.preferences.mailSendDelaySeconds;
      setMailDelayInput(
        typeof value === "number" && Number.isFinite(value) ? String(value) : "",
      );
      setMailDelayError(null);
      setMailDelaySaved(false);
    } else if (result.error) {
      setMailDelayError(result.error);
    }
  }, [conn]);

  const handleSaveMailDelay = useCallback(async () => {
    if (mailDelaySaving) return;
    const raw = mailDelayInput.trim();
    const parsed = Number(raw);
    if (!raw || !Number.isFinite(parsed) || parsed < 0) {
      setMailDelayError("发信撤回窗口必须是不小于 0 的数字");
      setMailDelaySaved(false);
      return;
    }
    if (parsed > 600) {
      setMailDelayError("发信撤回窗口不能超过 600 秒");
      setMailDelaySaved(false);
      return;
    }
    setMailDelaySaving(true);
    setMailDelaySaved(false);
    setMailDelayError(null);
    const result = await savePreferences(conn, { mailSendDelaySeconds: parsed });
    setMailDelaySaving(false);
    if (result.data) {
      const stored = result.data.mailSendDelaySeconds;
      if (typeof stored === "number" && Number.isFinite(stored)) {
        setMailDelayInput(String(stored));
      }
      setMailDelaySaved(true);
    } else if (result.error) {
      setMailDelayError(result.error);
    }
  }, [conn, mailDelayInput, mailDelaySaving]);

  // B4：恢复默认——清除 mailSendDelaySeconds 偏好，回退到环境变量 MAIL_SEND_DELAY_SECONDS。
  const handleResetMailDelay = useCallback(async () => {
    if (mailDelaySaving) return;
    setMailDelaySaving(true);
    setMailDelaySaved(false);
    setMailDelayError(null);
    const result = await savePreferences(conn, { mailSendDelaySeconds: null });
    setMailDelaySaving(false);
    if (result.data) {
      setMailDelayInput("");
      setMailDelaySaved(true);
    } else if (result.error) {
      setMailDelayError(result.error);
    }
  }, [conn, mailDelaySaving]);

  const loadBriefingPreset = useCallback(async () => {
    briefingAbortRef.current?.abort();
    const controller = new AbortController();
    briefingAbortRef.current = controller;
    const result = await fetchBriefingPreset(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      setBriefingPreset(result.data);
      setBriefingError(null);
    } else if (result.error) {
      setBriefingError(result.error);
    }
  }, [conn]);

  const loadUsage = useCallback(async () => {
    usageAbortRef.current?.abort();
    const controller = new AbortController();
    usageAbortRef.current = controller;
    setUsageLoading(true);
    const result = await fetchUsage(conn, controller.signal);
    if (controller.signal.aborted) return;
    setUsageLoading(false);
    if (result.data) {
      setUsage(result.data);
      setUsageError(null);
    } else if (result.error) {
      setUsageError(result.error);
    }
  }, [conn]);

  const loadBrowserProfile = useCallback(async () => {
    browserProfileAbortRef.current?.abort();
    const controller = new AbortController();
    browserProfileAbortRef.current = controller;
    const result = await fetchBrowserProfile(conn, controller.signal);
    if (controller.signal.aborted) return;
    if (result.data) {
      setBrowserProfile(result.data);
      setBrowserProfileError(null);
    } else if (result.error) {
      setBrowserProfileError(result.error);
    }
  }, [conn]);

  const handleClearBrowserProfile = useCallback(() => {
    setBrowserProfileError(null);
    setBrowserProfileCleared(false);
    void clearBrowserProfile(conn).then((result) => {
      if (result.data) {
        setBrowserProfile(result.data);
        setBrowserProfileCleared(true);
      } else if (result.error) {
        setBrowserProfileError(result.error);
      }
    });
  }, [conn]);

  // 设置页签：切入时读取每日早报设置、用量与浏览器持久资料；离开时中止。
  // 设置页签：切入时读取每日早报设置、用量、浏览器持久资料与发信撤回窗口；离开时中止。
  useEffect(() => {
    if (tab === "settings") {
      void loadBriefingPreset();
      void loadUsage();
      void loadBrowserProfile();
      void loadMailDelay();
      void loadParkUnconfirmed();
    } else {
      briefingAbortRef.current?.abort();
      usageAbortRef.current?.abort();
      browserProfileAbortRef.current?.abort();
      mailDelayAbortRef.current?.abort();
      parkUnconfirmedAbortRef.current?.abort();
    }
  }, [tab, loadBriefingPreset, loadUsage, loadBrowserProfile, loadMailDelay, loadParkUnconfirmed]);

  const updateBriefingPreset = (patch: Partial<{ enabled: boolean; time: string }>) => {
    const next = {
      enabled: briefingPreset.enabled,
      time: briefingPreset.time,
      ...patch,
    };
    setBriefingPreset((prev) => ({ ...prev, ...patch }));
    setBriefingError(null);
    setBriefingSaved(false);
    void saveBriefingPreset(conn, { enabled: next.enabled, time: next.time }).then(
      (result) => {
        if (result.data) {
          setBriefingPreset(result.data);
          setBriefingSaved(true);
        } else if (result.error) {
          setBriefingError(result.error);
        }
      },
    );
  };

  useEffect(() => () => {
    briefingAbortRef.current?.abort();
    usageAbortRef.current?.abort();
    browserProfileAbortRef.current?.abort();
    mailDelayAbortRef.current?.abort();
    parkUnconfirmedAbortRef.current?.abort();
  }, []);

  return { notifPrefs, setNotifPrefs, notifSaved, setNotifSaved, updateNotifPrefs, briefingPreset, setBriefingPreset, briefingError, setBriefingError, briefingSaved, setBriefingSaved, briefingAbortRef, usage, setUsage, usageError, setUsageError, usageLoading, setUsageLoading, usageAbortRef, browserProfile, setBrowserProfile, browserProfileError, setBrowserProfileError, browserProfileCleared, setBrowserProfileCleared, browserProfileAbortRef, mailDelayInput, setMailDelayInput, mailDelaySaving, mailDelaySaved, mailDelayError, mailDelayAbortRef, loadMailDelay, handleSaveMailDelay, handleResetMailDelay, parkUnconfirmed, setParkUnconfirmed, parkUnconfirmedSaving, parkUnconfirmedSaved, parkUnconfirmedError, parkUnconfirmedAbortRef, loadParkUnconfirmed, handleToggleParkUnconfirmed, loadBriefingPreset, loadUsage, loadBrowserProfile, handleClearBrowserProfile, updateBriefingPreset };
}
