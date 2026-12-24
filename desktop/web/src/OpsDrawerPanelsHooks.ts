// 运维抽屉基础页签（任务/定时任务/操作记录/今日/收件箱/邮箱/手机端/日历/监控）的状态与数据加载（从 OpsDrawer.tsx 拆出）。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  TASKS_POLL_MS, actionMatchesFilter, approveParked, clearActions, deleteSchedule, editParked, fetchActions, fetchCalendar, fetchInbox, fetchMailMessage, fetchMailPresets, fetchMobilePair, fetchParked, fetchRuns, fetchSchedules, fetchTasks, fetchToday, fetchWatches, groupActionsByDay, rejectParked, saveMailAccount, testMailAccount, withdrawQueuedMail,
  type ActionFilter, type ActionItem, type ActionsPayload, type CalendarPayload, type InboxPayload, type MailAccountDraft, type MailMessage, type MailPresetsPayload, type MobilePairPayload, type ParkedAction, type ParkedEditRequest, type ParkedPayload, type RunsPayload, type ScheduleItem, type SchedulesPayload, type TasksPayload, type TodayPayload, type WatchesPayload,
} from "./ops";
import { buildWeek, type OpsTab } from "./OpsDrawerParts";
import type { ConnectionInfo } from "./protocol";
import { buildQrSvgModel } from "./mobileQr";

export function useTasksTab({ conn, sessionId, tab }: { conn: ConnectionInfo, sessionId?: string | null, tab: OpsTab }) {
  const [tasks, setTasks] = useState<TasksPayload | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunsPayload | null>(null);
  const [runsError, setRunsError] = useState<string | null>(null);
  /** 「最近运行」里哪些 run 的工具序列已展开（+N → 收起）。 */
  const [expandedRunTools, setExpandedRunTools] = useState<Set<string>>(new Set());

  // 任务页签：打开即拉取，之后每 2 秒轮询；离开页签/关闭抽屉时中止在途请求。
  useEffect(() => {
    if (tab !== "tasks") return;
    const controller = new AbortController();
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      const [taskResult, runResult] = await Promise.all([
        fetchTasks(conn, controller.signal),
        sessionId
          ? fetchRuns(conn, sessionId, controller.signal)
          : Promise.resolve(null),
      ]);
      inFlight = false;
      if (controller.signal.aborted) return;
      if (taskResult.data) {
        setTasks(taskResult.data);
        setTasksError(null);
      } else if (taskResult.error) {
        setTasksError(taskResult.error);
      }
      if (runResult) {
        if (runResult.data) {
          setRuns(runResult.data);
          setRunsError(null);
        } else if (runResult.error) {
          setRunsError(runResult.error);
        }
      } else {
        setRuns(null);
        setRunsError(null);
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), TASKS_POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [tab, conn, sessionId]);

  const toggleRunTools = (id: string) => {
    setExpandedRunTools((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return { tasks, setTasks, tasksError, setTasksError, runs, setRuns, runsError, setRunsError, expandedRunTools, setExpandedRunTools, toggleRunTools };
}

export function useSchedulesTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [schedules, setSchedules] = useState<SchedulesPayload | null>(null);
  const [schedulesError, setSchedulesError] = useState<string | null>(null);
  const [schedulesLoading, setSchedulesLoading] = useState(false);
  const [scheduleDeleting, setScheduleDeleting] = useState<string | null>(null);
  const schedulesAbortRef = useRef<AbortController | null>(null);

  const loadSchedules = useCallback(async () => {
    schedulesAbortRef.current?.abort();
    const controller = new AbortController();
    schedulesAbortRef.current = controller;
    setSchedulesLoading(true);
    const result = await fetchSchedules(conn, controller.signal);
    if (controller.signal.aborted) return;
    setSchedulesLoading(false);
    if (result.data) {
      setSchedules(result.data);
      setSchedulesError(null);
    } else if (result.error) {
      setSchedulesError(result.error);
    }
  }, [conn]);

  // 定时任务页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab === "schedules") {
      void loadSchedules();
    } else {
      schedulesAbortRef.current?.abort();
    }
  }, [tab, loadSchedules]);

  const handleDeleteSchedule = async (item: ScheduleItem) => {
    if (scheduleDeleting) return;
    const label = item.name.trim() || item.prompt.trim() || item.id;
    if (!window.confirm(`删除定时任务「${label}」？此操作不可撤销。`)) return;
    setScheduleDeleting(item.id);
    setSchedulesError(null);
    const result = await deleteSchedule(conn, item.id);
    setScheduleDeleting(null);
    if (result.error) {
      setSchedulesError(result.error);
      return;
    }
    await loadSchedules();
  };

  useEffect(() => () => {
    schedulesAbortRef.current?.abort();
  }, []);

  return { schedules, setSchedules, schedulesError, setSchedulesError, schedulesLoading, setSchedulesLoading, scheduleDeleting, setScheduleDeleting, schedulesAbortRef, loadSchedules, handleDeleteSchedule };
}

export function useActionsTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  // R21 操作记录：按天分组 + 能力类型筛选 + 跳到会话 + 清空。
  const [actions, setActions] = useState<ActionsPayload | null>(null);
  const [actionsError, setActionsError] = useState<string | null>(null);
  const [actionsLoading, setActionsLoading] = useState(false);
  const [actionsClearing, setActionsClearing] = useState(false);
  const [actionWithdrawing, setActionWithdrawing] = useState<string | null>(null);
  const [actionFilter, setActionFilter] = useState<ActionFilter>("all");
  const actionsAbortRef = useRef<AbortController | null>(null);

  const loadActions = useCallback(async () => {
    actionsAbortRef.current?.abort();
    const controller = new AbortController();
    actionsAbortRef.current = controller;
    setActionsLoading(true);
    const result = await fetchActions(conn, {}, controller.signal);
    if (controller.signal.aborted) return;
    setActionsLoading(false);
    if (result.data) {
      setActions(result.data);
      setActionsError(null);
    } else if (result.error) {
      setActionsError(result.error);
    }
  }, [conn]);

  // 操作记录页签：切入时拉取；离开时中止。
  useEffect(() => {
    if (tab === "actions") {
      void loadActions();
    } else {
      actionsAbortRef.current?.abort();
    }
  }, [tab, loadActions]);

  const handleWithdrawAction = useCallback(
    async (item: ActionItem) => {
      if (!item.queueId || actionWithdrawing) return;
      setActionWithdrawing(item.queueId);
      setActionsError(null);
      const result = await withdrawQueuedMail(conn, item.queueId);
      setActionWithdrawing(null);
      if (result.error) {
        setActionsError(result.error);
      }
      await loadActions();
    },
    [actionWithdrawing, conn, loadActions],
  );

  const handleClearActions = useCallback(async () => {
    if (actionsClearing) return;
    if (!window.confirm("确定清空全部操作记录？此操作不可撤销。")) return;
    setActionsClearing(true);
    const result = await clearActions(conn);
    setActionsClearing(false);
    if (result.error) {
      setActionsError(result.error);
      return;
    }
    setActionsError(null);
    await loadActions();
  }, [actionsClearing, conn, loadActions]);

  const visibleActionGroups = useMemo(() => {
    if (!actions) return [];
    const filtered = actions.actions.filter((item) => actionMatchesFilter(item, actionFilter));
    return groupActionsByDay(filtered);
  }, [actions, actionFilter]);

  useEffect(() => () => {
    actionsAbortRef.current?.abort();
  }, []);

  return { actions, setActions, actionsError, setActionsError, actionsLoading, setActionsLoading, actionsClearing, setActionsClearing, actionWithdrawing, setActionWithdrawing, actionFilter, setActionFilter, actionsAbortRef, loadActions, handleWithdrawAction, handleClearActions, visibleActionGroups };
}

/** C1 待批准列表：进入页签时拉取；批准/拒绝后刷新。 */
export function useParkedTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [parked, setParked] = useState<ParkedPayload | null>(null);
  const [parkedError, setParkedError] = useState<string | null>(null);
  const [parkedLoading, setParkedLoading] = useState(false);
  const [parkedBusyId, setParkedBusyId] = useState<string | null>(null);
  const [parkedNotice, setParkedNotice] = useState<string | null>(null);
  const parkedAbortRef = useRef<AbortController | null>(null);

  const loadParked = useCallback(async () => {
    parkedAbortRef.current?.abort();
    const controller = new AbortController();
    parkedAbortRef.current = controller;
    setParkedLoading(true);
    const result = await fetchParked(conn, controller.signal);
    if (controller.signal.aborted) return;
    setParkedLoading(false);
    if (result.data) {
      setParked(result.data);
      setParkedError(null);
    } else if (result.error) {
      setParkedError(result.error);
    }
  }, [conn]);

  useEffect(() => {
    if (tab === "parked") void loadParked();
    else parkedAbortRef.current?.abort();
  }, [tab, loadParked]);

  const handleApproveParked = useCallback(async (item: ParkedAction) => {
    if (parkedBusyId) return;
    setParkedBusyId(item.id);
    setParkedError(null);
    setParkedNotice(null);
    const result = await approveParked(conn, item.id);
    setParkedBusyId(null);
    if (result.error) {
      setParkedError(result.error);
      await loadParked();
      return;
    }
    setParkedNotice(result.data?.ok === false ? "已批准，但执行失败，请查看结果" : "已批准并执行");
    await loadParked();
  }, [conn, parkedBusyId, loadParked]);

  const handleRejectParked = useCallback(async (item: ParkedAction) => {
    if (parkedBusyId) return;
    setParkedBusyId(item.id);
    setParkedError(null);
    setParkedNotice(null);
    const result = await rejectParked(conn, item.id);
    setParkedBusyId(null);
    if (result.error) {
      setParkedError(result.error);
      await loadParked();
      return;
    }
    setParkedNotice("已拒绝，不会执行");
    await loadParked();
  }, [conn, parkedBusyId, loadParked]);

  useEffect(() => () => {
    parkedAbortRef.current?.abort();
  }, []);

  const handleEditParked = useCallback(async (item: ParkedAction, edit: ParkedEditRequest): Promise<boolean> => {
    if (parkedBusyId) return false;
    setParkedBusyId(item.id);
    setParkedError(null);
    setParkedNotice(null);
    const result = await editParked(conn, item.id, edit);
    setParkedBusyId(null);
    if (result.error) {
      setParkedError(result.error);
      await loadParked();
      return false;
    }
    setParkedNotice("已保存修改，仍需点击批准才会执行");
    await loadParked();
    return true;
  }, [conn, parkedBusyId, loadParked]);

  return { parked, setParked, parkedError, setParkedError, parkedLoading, setParkedLoading, parkedBusyId, setParkedBusyId, parkedNotice, setParkedNotice, parkedAbortRef, loadParked, handleApproveParked, handleRejectParked, handleEditParked };
}

export function useTodayTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [today, setToday] = useState<TodayPayload | null>(null);
  const [todayError, setTodayError] = useState<string | null>(null);
  const [todayLoading, setTodayLoading] = useState(false);
  const todayAbortRef = useRef<AbortController | null>(null);

  const loadToday = useCallback(async () => {
    todayAbortRef.current?.abort();
    const controller = new AbortController();
    todayAbortRef.current = controller;
    setTodayLoading(true);
    const result = await fetchToday(conn, controller.signal);
    if (controller.signal.aborted) return;
    setTodayLoading(false);
    if (result.data) {
      setToday(result.data);
      setTodayError(null);
    } else if (result.error) {
      setTodayError(result.error);
    }
  }, [conn]);

  useEffect(() => {
    if (tab === "today") void loadToday();
    else todayAbortRef.current?.abort();
  }, [tab, loadToday]);

  useEffect(() => () => {
    todayAbortRef.current?.abort();
  }, []);

  return { today, setToday, todayError, setTodayError, todayLoading, setTodayLoading, todayAbortRef, loadToday };
}

export function useInboxTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [inbox, setInbox] = useState<InboxPayload | null>(null);
  const [inboxError, setInboxError] = useState<string | null>(null);
  const [inboxLoading, setInboxLoading] = useState(false);
  const inboxAbortRef = useRef<AbortController | null>(null);
  const [mailMessage, setMailMessage] = useState<MailMessage | null>(null);
  const [mailError, setMailError] = useState<string | null>(null);
  const [mailLoadingUid, setMailLoadingUid] = useState<number | null>(null);
  const mailAbortRef = useRef<AbortController | null>(null);

  const loadInbox = useCallback(async () => {
    inboxAbortRef.current?.abort();
    const controller = new AbortController();
    inboxAbortRef.current = controller;
    setInboxLoading(true);
    const result = await fetchInbox(conn, { folder: "INBOX", limit: 20 }, controller.signal);
    if (controller.signal.aborted) return;
    setInboxLoading(false);
    if (result.data) {
      setInbox(result.data);
      setInboxError(null);
    } else if (result.error) {
      setInboxError(result.error);
    }
  }, [conn]);

  const loadMail = useCallback(
    async (uid: number, folder: string, account: string) => {
      mailAbortRef.current?.abort();
      const controller = new AbortController();
      mailAbortRef.current = controller;
      setMailLoadingUid(uid);
      setMailError(null);
      const result = await fetchMailMessage(
        conn,
        uid,
        { folder, account },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      setMailLoadingUid(null);
      if (result.data) {
        setMailMessage(result.data);
        setMailError(null);
      } else if (result.error) {
        setMailError(result.error);
      }
    },
    [conn],
  );

  useEffect(() => {
    if (tab === "inbox") void loadInbox();
    else {
      inboxAbortRef.current?.abort();
      mailAbortRef.current?.abort();
      setMailLoadingUid(null);
    }
  }, [tab, loadInbox]);

  useEffect(() => () => {
    inboxAbortRef.current?.abort();
    mailAbortRef.current?.abort();
  }, []);

  return { inbox, setInbox, inboxError, setInboxError, inboxLoading, setInboxLoading, inboxAbortRef, mailMessage, setMailMessage, mailError, setMailError, mailLoadingUid, setMailLoadingUid, mailAbortRef, loadInbox, loadMail };
}

export function useMailTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  // R15 邮箱配置向导：服务商预设 + 添加邮箱表单（授权码只提交给后端存 keyring）。
  const [mailPresets, setMailPresets] = useState<MailPresetsPayload | null>(null);
  const [mailPresetsError, setMailPresetsError] = useState<string | null>(null);
  const [mailPresetsLoading, setMailPresetsLoading] = useState(false);
  const [mailName, setMailName] = useState("");
  const [mailProvider, setMailProvider] = useState("");
  const [mailUser, setMailUser] = useState("");
  const [mailPass, setMailPass] = useState("");
  const [mailImapHost, setMailImapHost] = useState("");
  const [mailImapPort, setMailImapPort] = useState("993");
  const [mailSmtpHost, setMailSmtpHost] = useState("");
  const [mailSmtpPort, setMailSmtpPort] = useState("465");
  const [mailSsl, setMailSsl] = useState(true);
  const [mailTesting, setMailTesting] = useState(false);
  const [mailSaving, setMailSaving] = useState(false);
  const [mailNotice, setMailNotice] = useState<string | null>(null);
  const [mailFormError, setMailFormError] = useState<string | null>(null);

  // 邮箱向导：切入页签时拉取一次服务商预设。
  useEffect(() => {
    if (tab !== "mail" || mailPresets) return;
    let cancelled = false;
    setMailPresetsLoading(true);
    void fetchMailPresets(conn).then((result) => {
      if (cancelled) return;
      setMailPresetsLoading(false);
      if (result.data) {
        setMailPresets(result.data);
        setMailPresetsError(null);
      } else if (result.error) {
        setMailPresetsError(result.error);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [tab, mailPresets, conn]);

  const handleMailProviderChange = (value: string) => {
    setMailProvider(value);
    setMailFormError(null);
    setMailNotice(null);
    const preset = mailPresets?.[value];
    if (preset) {
      setMailImapHost(preset.imap_host);
      setMailImapPort(String(preset.imap_port));
      setMailSmtpHost(preset.smtp_host);
      setMailSmtpPort(String(preset.smtp_port));
    } else if (value === "other") {
      setMailImapHost("");
      setMailSmtpHost("");
      setMailImapPort("993");
      setMailSmtpPort("465");
    }
  };

  const buildMailDraft = (): MailAccountDraft => ({
    name: mailName.trim() || mailUser.trim(),
    provider: mailProvider,
    user: mailUser.trim(),
    pass: mailPass,
    imap_host: mailImapHost.trim(),
    imap_port: Number.parseInt(mailImapPort, 10) || 0,
    smtp_host: mailSmtpHost.trim(),
    smtp_port: Number.parseInt(mailSmtpPort, 10) || 0,
    ssl: mailSsl,
  });

  const handleTestMail = async () => {
    setMailTesting(true);
    setMailFormError(null);
    setMailNotice(null);
    const result = await testMailAccount(conn, buildMailDraft());
    setMailTesting(false);
    if (result.data) {
      setMailNotice(result.data.message);
    } else if (result.error) {
      setMailFormError(result.error);
    }
  };

  const handleSaveMail = async () => {
    setMailSaving(true);
    setMailFormError(null);
    setMailNotice(null);
    const result = await saveMailAccount(conn, buildMailDraft());
    setMailSaving(false);
    if (result.data) {
      setMailNotice(result.data.message);
      setMailPass("");
    } else if (result.error) {
      setMailFormError(result.error);
    }
  };

  return { mailPresets, setMailPresets, mailPresetsError, setMailPresetsError, mailPresetsLoading, setMailPresetsLoading, mailName, setMailName, mailProvider, setMailProvider, mailUser, setMailUser, mailPass, setMailPass, mailImapHost, setMailImapHost, mailImapPort, setMailImapPort, mailSmtpHost, setMailSmtpHost, mailSmtpPort, setMailSmtpPort, mailSsl, setMailSsl, mailTesting, setMailTesting, mailSaving, setMailSaving, mailNotice, setMailNotice, mailFormError, setMailFormError, handleMailProviderChange, buildMailDraft, handleTestMail, handleSaveMail };
}

export function useMobileTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  // R16 手机端配对：配对 URL + 本地生成的 SVG 二维码（不依赖 canvas）。
  const [mobilePair, setMobilePair] = useState<MobilePairPayload | null>(null);
  const [mobileError, setMobileError] = useState<string | null>(null);
  const [mobileLoading, setMobileLoading] = useState(false);
  const mobileAbortRef = useRef<AbortController | null>(null);
  const mobileQr = useMemo(
    () => (mobilePair ? buildQrSvgModel(mobilePair.url) : null),
    [mobilePair],
  );

  const loadMobilePair = useCallback(async () => {
    mobileAbortRef.current?.abort();
    const controller = new AbortController();
    mobileAbortRef.current = controller;
    setMobileLoading(true);
    setMobileError(null);
    const result = await fetchMobilePair(conn, controller.signal);
    if (controller.signal.aborted) return;
    setMobileLoading(false);
    if (result.data) {
      setMobilePair(result.data);
      setMobileError(null);
    } else if (result.error) {
      setMobilePair(null);
      setMobileError(result.error);
    }
  }, [conn]);

  // 手机端页签：切入时拉取配对信息；离开时中止在途请求。
  useEffect(() => {
    if (tab === "mobile") {
      void loadMobilePair();
    } else {
      mobileAbortRef.current?.abort();
    }
  }, [tab, loadMobilePair]);

  useEffect(() => () => {
    mobileAbortRef.current?.abort();
  }, []);

  return { mobilePair, setMobilePair, mobileError, setMobileError, mobileLoading, setMobileLoading, mobileAbortRef, mobileQr, loadMobilePair };
}

export function useCalendarTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [calendar, setCalendar] = useState<CalendarPayload | null>(null);
  const [calendarError, setCalendarError] = useState<string | null>(null);
  const [calendarLoading, setCalendarLoading] = useState(false);
  const calendarAbortRef = useRef<AbortController | null>(null);
  const [calendarWeekOffset, setCalendarWeekOffset] = useState(0);

  const calendarWeek = useMemo(() => buildWeek(calendarWeekOffset), [calendarWeekOffset]);

  const loadCalendar = useCallback(async () => {
    calendarAbortRef.current?.abort();
    const controller = new AbortController();
    calendarAbortRef.current = controller;
    setCalendarLoading(true);
    const result = await fetchCalendar(
      conn,
      calendarWeek.mondayKey,
      calendarWeek.sundayKey,
      controller.signal,
    );
    if (controller.signal.aborted) return;
    setCalendarLoading(false);
    if (result.data) {
      setCalendar(result.data);
      setCalendarError(null);
    } else if (result.error) {
      setCalendarError(result.error);
    }
  }, [conn, calendarWeek.mondayKey, calendarWeek.sundayKey]);

  useEffect(() => {
    if (tab === "calendar") void loadCalendar();
    else calendarAbortRef.current?.abort();
  }, [tab, loadCalendar]);

  useEffect(() => () => {
    calendarAbortRef.current?.abort();
  }, []);

  return { calendar, setCalendar, calendarError, setCalendarError, calendarLoading, setCalendarLoading, calendarAbortRef, calendarWeekOffset, setCalendarWeekOffset, calendarWeek, loadCalendar };
}

export function useWatchesTab({ conn, tab }: { conn: ConnectionInfo, tab: OpsTab }) {
  const [watches, setWatches] = useState<WatchesPayload | null>(null);
  const [watchesError, setWatchesError] = useState<string | null>(null);
  const [watchesLoading, setWatchesLoading] = useState(false);
  const watchesAbortRef = useRef<AbortController | null>(null);

  const loadWatches = useCallback(async () => {
    watchesAbortRef.current?.abort();
    const controller = new AbortController();
    watchesAbortRef.current = controller;
    setWatchesLoading(true);
    const result = await fetchWatches(conn, controller.signal);
    if (controller.signal.aborted) return;
    setWatchesLoading(false);
    if (result.data) {
      setWatches(result.data);
      setWatchesError(null);
    } else if (result.error) {
      setWatchesError(result.error);
    }
  }, [conn]);

  useEffect(() => {
    if (tab === "watches") void loadWatches();
    else watchesAbortRef.current?.abort();
  }, [tab, loadWatches]);

  useEffect(() => () => {
    watchesAbortRef.current?.abort();
  }, []);

  return { watches, setWatches, watchesError, setWatchesError, watchesLoading, setWatchesLoading, watchesAbortRef, loadWatches };
}
