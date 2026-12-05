import { useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { api, ApiError, requestId, setCsrfToken } from "./api";
import {
  DownloadDialog,
  readPendingList,
  removePending,
  sourceKey,
  upsertPending,
} from "./Download";
import type { PendingIntent } from "./Download";
import { useAction, useData } from "./hooks";
import { BrandMark, Icon } from "./icons";
import type { IconName } from "./icons";
import { Resources } from "./Resources";
import { SettingsPage } from "./SettingsPage";
import { Tasks } from "./Tasks";
import { defaultSettings } from "./types";
import type {
  DownloadPayload,
  Prepare,
  Session,
  Settings,
  Source,
  Status,
  Task,
} from "./types";
import { Button, ErrorMessage, Message } from "./ui";
import { Updates } from "./Updates";

const navigation: { id: string; label: string; icon: IconName }[] = [
  { id: "resources", label: "找资源", icon: "search" },
  { id: "updates", label: "追更", icon: "follow" },
  { id: "tasks", label: "任务", icon: "tasks" },
  { id: "settings", label: "设置", icon: "settings" },
];
function route() {
  const [part, id] = window.location.hash.slice(1).split("/");
  return {
    page: navigation.some((item) => item.id === part) ? part : "resources",
    detail: id ? decodeURIComponent(id) : undefined,
  };
}
function mergeSettings(value: Partial<Settings> | null): Settings {
  return {
    ...defaultSettings,
    ...value,
    roots: { ...defaultSettings.roots, ...value?.roots },
    naming: { ...defaultSettings.naming, ...value?.naming },
    thresholds_mib: {
      ...defaultSettings.thresholds_mib,
      ...value?.thresholds_mib,
    },
    version_tag_preferences: {
      ...defaultSettings.version_tag_preferences,
      ...value?.version_tag_preferences,
    },
  };
}

function Login({
  status,
  ready,
}: {
  status: string;
  ready: (value: Session) => void;
}) {
  const [password, setPassword] = useState("");
  const action = useAction();
  function submit(event: FormEvent) {
    event.preventDefault();
    void action.run(
      () => api<Session>("/login", { method: "POST", body: { password } }),
      (session) => {
        setPassword("");
        ready(session);
      },
    );
  }
  return (
    <div className="login-page">
      <div className="login-brand">
        <BrandMark size={52} />
        <strong>PikTidy</strong>
      </div>
      <h1>打开你的云端收藏</h1>
      <p>登录后继续查找、下载和整理。</p>
      {status && <Message>{status}</Message>}
      <form onSubmit={submit}>
        <label>
          访问密码
          <input
            type="password"
            autoComplete="current-password"
            autoFocus
            required
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </label>
        <ErrorMessage error={action.error} />
        <Button kind="primary" type="submit" busy={action.busy}>
          登录
        </Button>
      </form>
    </div>
  );
}

type QuickNotice = {
  id: string;
  identity: string;
  source: Source;
  state: "running" | "success" | "error";
  task?: Task;
  error?: unknown;
  editable?: boolean;
  uncertain?: boolean;
  prepared?: Prepare;
  intent: PendingIntent;
};

const QUICK_NOTICE_TIMEOUT_MS = 4500;

function trimNotices(items: QuickNotice[]) {
  const successCount = items.filter((item) => item.state === "success").length;
  if (successCount <= 5) return items;
  let drop = successCount - 5;
  return items.filter((item) => {
    if (item.state === "success" && drop > 0) {
      drop -= 1;
      return false;
    }
    return true;
  });
}

function quickErrorText(error: unknown) {
  return error instanceof Error ? error.message : "直接下载未能完成，请重试。";
}

export function App() {
  const [current, setCurrent] = useState(route);
  const [session, setSession] = useState<Session | null>(null);
  const [startupError, setStartupError] = useState<unknown>(null);
  const [loginStatus, setLoginStatus] = useState("");
  const [startup, setStartup] = useState(0);
  const [unconfirmed, setUnconfirmed] =
    useState<PendingIntent[]>(readPendingList);
  const unconfirmedRef = useRef(unconfirmed);
  unconfirmedRef.current = unconfirmed;
  const [selection, setSelection] = useState<{
    source: Source;
    quick?: boolean;
    resume?: PendingIntent | null;
    initialPrepare?: Prepare;
    initialError?: unknown;
    key: string;
  } | null>(() => {
    const intent = readPendingList()[0];
    return intent
      ? { source: intent.source, resume: intent, key: intent.key }
      : null;
  });
  const selectionRef = useRef(selection);
  selectionRef.current = selection;
  const settingsData = useData<Settings>("/settings", {
    active: session?.authenticated === true,
  });
  const statusData = useData<Status>("/status", {
    active: session?.authenticated === true,
    interval: 5000,
  });
  const settings = useMemo(
    () => mergeSettings(settingsData.value),
    [settingsData.value],
  );
  const logout = useAction();
  const [quickNotices, setQuickNotices] = useState<QuickNotice[]>([]);
  const [quickBusyKeys, setQuickBusyKeys] = useState<Set<string>>(
    () => new Set(),
  );
  const quickSending = useRef(new Set<string>());
  const quickTasks = useRef(new Map<string, Task>());
  const noticeTimers = useRef(
    new Map<
      string,
      { timer?: number; startedAt?: number; remaining: number }
    >(),
  );
  const noticeHover = useRef(false);
  const feedbackRef = useRef<HTMLDivElement>(null);
  const main = useRef<HTMLElement>(null);
  function openSelection(next: typeof selection) {
    selectionRef.current = next;
    setSelection(next);
  }
  function dismissNotice(id: string) {
    const entry = noticeTimers.current.get(id);
    if (entry?.timer !== undefined) window.clearTimeout(entry.timer);
    noticeTimers.current.delete(id);
    setQuickNotices((prior) => prior.filter((item) => item.id !== id));
  }
  function startNoticeTimers() {
    const now = Date.now();
    for (const [id, entry] of noticeTimers.current.entries()) {
      if (entry.timer === undefined) {
        entry.startedAt = now;
        entry.timer = window.setTimeout(
          () => dismissNotice(id),
          entry.remaining,
        );
      }
    }
  }
  function stopNoticeTimers() {
    const now = Date.now();
    for (const entry of noticeTimers.current.values()) {
      if (entry.timer !== undefined) {
        window.clearTimeout(entry.timer);
        entry.timer = undefined;
      }
      if (entry.startedAt !== undefined) {
        entry.remaining = Math.max(
          1200,
          entry.remaining - (now - entry.startedAt),
        );
        entry.startedAt = undefined;
      }
    }
  }
  function syncNoticePause(nextFocus?: EventTarget | null) {
    const el = feedbackRef.current;
    if (!el) noticeHover.current = false;
    const active = nextFocus === undefined ? document.activeElement : nextFocus;
    const focused = Boolean(
      el && active instanceof Node && el.contains(active),
    );
    const paused = Boolean(el && (noticeHover.current || focused));
    if (paused) stopNoticeTimers();
    else startNoticeTimers();
  }
  useEffect(() => {
    const activeIds = new Set(
      quickNotices
        .filter((item) => item.state === "success")
        .map((item) => item.id),
    );
    for (const [id, entry] of noticeTimers.current.entries()) {
      if (!activeIds.has(id)) {
        if (entry.timer !== undefined) window.clearTimeout(entry.timer);
        noticeTimers.current.delete(id);
      }
    }
    for (const id of activeIds) {
      if (!noticeTimers.current.has(id)) {
        noticeTimers.current.set(id, { remaining: QUICK_NOTICE_TIMEOUT_MS });
      }
    }
    syncNoticePause();
  }, [quickNotices]);
  useEffect(
    () => () => {
      for (const entry of noticeTimers.current.values()) {
        if (entry.timer !== undefined) window.clearTimeout(entry.timer);
      }
      noticeTimers.current.clear();
    },
    [],
  );
  function openNoticeDialog(notice: QuickNotice) {
    dismissNotice(notice.id);
    if (notice.uncertain) {
      openSelection({
        source: notice.source,
        resume: notice.intent,
        key: notice.intent.key,
      });
      return;
    }
    openSelection({
      source: notice.source,
      quick: true,
      initialPrepare: notice.prepared,
      initialError: notice.error,
      key: requestId(),
    });
  }
  useEffect(() => {
    const controller = new AbortController();
    setStartupError(null);
    void api<Session>("/session", { signal: controller.signal })
      .then((value) => {
        if (!controller.signal.aborted) {
          setCsrfToken(value.csrf_token);
          setSession(value);
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted) setStartupError(error);
      });
    return () => controller.abort();
  }, [startup]);
  useEffect(() => {
    const navigate = () => {
      setCurrent(route());
      window.scrollTo(0, 0);
      main.current?.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  useEffect(() => {
    const expire = () => {
      if (session?.local_mode) {
        setSession(null);
        setStartup((prior) => prior + 1);
        return;
      }
      setSession((prior) => ({
        authenticated: false,
        local_mode: prior?.local_mode || false,
        password_configured: prior?.password_configured,
      }));
      setLoginStatus("请重新登录，当前任务会保留。");
    };
    window.addEventListener("piktidy:session-expired", expire);
    return () => window.removeEventListener("piktidy:session-expired", expire);
  }, [session?.local_mode]);
  function ready(value: Session) {
    setCsrfToken(value.csrf_token);
    setSession(value);
    setLoginStatus("");
  }
  function saved(value: Settings) {
    settingsData.setValue(value);
    statusData.reload();
    window.dispatchEvent(new Event("piktidy:data-changed"));
  }
  function signOut() {
    void logout.run(
      () => api("/logout", { method: "POST" }),
      () => {
        setSelection(null);
        setSession({
          authenticated: false,
          local_mode: false,
          password_configured: true,
        });
      },
    );
  }
  async function directDownload(source: Source) {
    const identity = sourceKey(source);
    if (quickSending.current.has(identity)) return;
    const pendingItem = unconfirmedRef.current.find(
      (item) => sourceKey(item.source) === identity,
    );
    if (pendingItem) {
      openSelection({
        source: pendingItem.source,
        resume: pendingItem,
        key: pendingItem.key,
      });
      return;
    }
    const payload: DownloadPayload = {
      ...(source.candidate_id
        ? { candidate_id: source.candidate_id }
        : { magnet: source.magnet }),
      ...(source.update_id ? { update_id: source.update_id } : {}),
      ...(!source.update_id && source.work ? { work: source.work } : {}),
      quick: true,
    };
    const existing = quickTasks.current.get(identity);
    if (existing) {
      quickSending.current.add(identity);
      setQuickBusyKeys(new Set(quickSending.current));
      let reuseLive: Task | null = null;
      try {
        const live = await api<Task>(
          `/tasks/${encodeURIComponent(existing.id)}`,
        );
        if (!["completed", "failed", "skipped"].includes(live.state)) {
          quickTasks.current.set(identity, live);
          reuseLive = live;
        } else {
          quickTasks.current.delete(identity);
        }
      } catch {
        quickTasks.current.delete(identity);
      } finally {
        quickSending.current.delete(identity);
        setQuickBusyKeys(new Set(quickSending.current));
      }
      if (reuseLive) {
        const id = requestId();
        setQuickNotices((prior) =>
          trimNotices([
            ...prior.filter((item) => item.identity !== identity),
            {
              id,
              identity,
              source,
              state: "success",
              task: reuseLive,
              intent: { key: id, payload, source },
            },
          ]),
        );
        return;
      }
    }
    const intent: PendingIntent = { key: requestId(), payload, source };
    quickSending.current.add(identity);
    setQuickBusyKeys(new Set(quickSending.current));
    upsertPending(intent);
    setQuickNotices((prior) => [
      ...prior.filter((item) => item.identity !== identity),
      {
        id: intent.key,
        identity,
        source,
        state: "running",
        intent,
      },
    ]);
    try {
      const task = await api<Task>("/downloads", {
        method: "POST",
        body: payload,
        requestId: intent.key,
      });
      removePending(intent.key);
      quickTasks.current.set(identity, task);
      setQuickNotices((prior) =>
        trimNotices(
          prior.map((item) =>
            item.id === intent.key ? { ...item, state: "success", task } : item,
          ),
        ),
      );
      statusData.reload();
      window.dispatchEvent(new Event("piktidy:data-changed"));
    } catch (failure) {
      const uncertain =
        !(failure instanceof ApiError) ||
        failure.status === 0 ||
        failure.details.uncertain === true ||
        failure.status >= 500;
      const hasOtherInFlight = quickSending.current.size > 1;
      if (uncertain) {
        setUnconfirmed((prior) => {
          const updated = [
            ...prior.filter((item) => item.key !== intent.key),
            intent,
          ];
          unconfirmedRef.current = updated;
          return updated;
        });
        if (!selectionRef.current && !hasOtherInFlight) {
          dismissNotice(intent.key);
          openSelection({ source, resume: intent, key: intent.key });
        } else {
          setQuickNotices((prior) =>
            prior.map((item) =>
              item.id === intent.key
                ? { ...item, state: "error", error: failure, uncertain: true }
                : item,
            ),
          );
        }
        return;
      }
      removePending(intent.key);
      const details = failure.details.details as
        | Record<string, unknown>
        | undefined;
      const prepared =
        details?.prepare ||
        details?.preview ||
        (details?.target ? details : undefined);
      const editable = Boolean(
        prepared ||
          [
            "REVIEW_REQUIRED",
            "ACTOR_REQUIRED",
            "WORK_TITLE_REQUIRED",
            "INVALID_WORK",
            "INVALID_CODE",
            "UPDATE_IDENTITY_CHANGED",
          ].includes(failure.code),
      );
      if (editable && !selectionRef.current && !hasOtherInFlight) {
        dismissNotice(intent.key);
        openSelection({
          source,
          quick: true,
          initialPrepare: prepared as Prepare | undefined,
          initialError: failure,
          key: requestId(),
        });
      } else {
        setQuickNotices((prior) =>
          prior.map((item) =>
            item.id === intent.key
              ? {
                  ...item,
                  state: "error",
                  error: failure,
                  editable,
                  prepared: prepared as Prepare | undefined,
                }
              : item,
          ),
        );
      }
    } finally {
      quickSending.current.delete(identity);
      setQuickBusyKeys(new Set(quickSending.current));
    }
  }
  function choose(source: Source, quick = false) {
    const identity = sourceKey(source);
    if (quickSending.current.has(identity)) return;
    const pendingItem = unconfirmedRef.current.find(
      (item) => sourceKey(item.source) === identity,
    );
    if (pendingItem) {
      openSelection({
        source: pendingItem.source,
        resume: pendingItem,
        key: pendingItem.key,
      });
      return;
    }
    if (quick) {
      void directDownload(source);
      return;
    }
    openSelection({ source, key: requestId() });
  }
  const connected = Boolean(
    statusData.value ? statusData.value.connected : settings.connected,
  );
  const configured = Boolean(
    settings.openlist_url && settings.token_configured,
  );
  return (
    <>
      {session?.authenticated ? (
        <div className="app-shell">
          <a
            className="skip-link"
            href="#main"
            onClick={(event) => {
              event.preventDefault();
              main.current?.focus();
            }}
          >
            跳到内容
          </a>
          <aside className="sidebar">
            <a href="#resources" className="brand">
              <BrandMark />
              <span>
                <strong>PikTidy</strong>
                <small>云端收藏</small>
              </span>
            </a>
            <nav aria-label="主导航">
              {navigation.map((item) => (
                <a
                  key={item.id}
                  href={`#${item.id}`}
                  aria-current={current.page === item.id ? "page" : undefined}
                >
                  <Icon name={item.icon} />
                  <span>{item.label}</span>
                  {item.id === "tasks" &&
                    Number(statusData.value?.needs_attention) > 0 && (
                      <small className="nav-count">
                        {Number(statusData.value?.needs_attention)}
                      </small>
                    )}
                </a>
              ))}
            </nav>
            <div className="sidebar-bottom">
              <a href="#settings/cloud" className="cloud-indicator">
                <span
                  className={`connection-dot ${connected ? "online" : configured ? "configured" : ""}`}
                />
                <span>
                  {connected
                    ? "云盘已连接"
                    : configured
                      ? "云盘已配置"
                      : "连接自己的云盘"}
                </span>
              </a>
              {!session.local_mode && session.password_configured && (
                <Button
                  kind="quiet"
                  icon="logout"
                  busy={logout.busy}
                  onClick={signOut}
                >
                  退出登录
                </Button>
              )}
              <small>在自己的云盘收集与整理</small>
            </div>
          </aside>
          <header className="mobile-header">
            <a href="#resources" className="brand">
              <BrandMark size={32} />
              <strong>PikTidy</strong>
            </a>
            <a href="#settings/cloud" aria-label="云盘设置">
              <span className={`connection-dot ${connected ? "online" : ""}`} />
            </a>
          </header>
          <main className="main" ref={main} id="main" tabIndex={-1}>
            <ErrorMessage error={logout.error} />
            {quickNotices.length > 0 && (
              <div
                ref={feedbackRef}
                className="quick-feedback"
                aria-live="polite"
                onPointerMove={(event) => {
                  if (event.pointerType !== "mouse" || noticeHover.current)
                    return;
                  noticeHover.current = true;
                  syncNoticePause();
                }}
                onPointerLeave={() => {
                  if (!noticeHover.current) return;
                  noticeHover.current = false;
                  syncNoticePause();
                }}
                onFocus={() => syncNoticePause()}
                onBlur={(event) => syncNoticePause(event.relatedTarget)}
              >
                {quickNotices.map((notice) =>
                  notice.state === "running" ? (
                    <Message key={notice.id}>
                      正在按默认配置提交…
                      <span
                        className="quick-source-title"
                        title={notice.source.title}
                      >
                        {notice.source.title}
                      </span>
                    </Message>
                  ) : notice.state === "success" && notice.task ? (
                    <Message key={notice.id} tone="success">
                      {notice.task.reused
                        ? "这条资源已有任务，已找到原任务。"
                        : "已按默认配置加入下载队列。"}
                      <span
                        className="quick-source-title"
                        title={notice.task.title}
                      >
                        {notice.task.title}
                      </span>
                      <div className="quick-notice-actions">
                        <a
                          href={`#tasks/${encodeURIComponent(notice.task.id)}`}
                          onClick={() => dismissNotice(notice.id)}
                        >
                          查看任务
                        </a>
                        <Button
                          kind="quiet"
                          onClick={() => dismissNotice(notice.id)}
                        >
                          关闭提示
                        </Button>
                      </div>
                    </Message>
                  ) : (
                    <Message key={notice.id} tone="error">
                      <span
                        className="quick-source-title"
                        title={notice.source.title}
                      >
                        {notice.source.title}
                      </span>
                      <span>{quickErrorText(notice.error)}</span>
                      <div className="quick-notice-actions">
                        {(notice.editable || notice.uncertain) && (
                          <Button
                            kind="quiet"
                            onClick={() => openNoticeDialog(notice)}
                          >
                            {notice.uncertain
                              ? "确认原下载结果"
                              : "补充信息并下载"}
                          </Button>
                        )}
                        <Button
                          kind="quiet"
                          onClick={() => dismissNotice(notice.id)}
                        >
                          关闭提示
                        </Button>
                      </div>
                    </Message>
                  ),
                )}
              </div>
            )}
            {unconfirmed.length > 0 && !selection && (
              <Message tone="warning">
                {unconfirmed.length > 1
                  ? `有 ${unconfirmed.length} 笔下载还在确认结果。`
                  : "有一笔下载还在确认结果。"}
                <Button
                  kind="quiet"
                  onClick={() =>
                    openSelection({
                      source: unconfirmed[0].source,
                      resume: unconfirmed[0],
                      key: unconfirmed[0].key,
                    })
                  }
                >
                  查看这笔下载
                </Button>
              </Message>
            )}
            <div hidden={current.page !== "resources"}>
              <Resources
                settings={settings}
                choose={choose}
                quickBusyKeys={quickBusyKeys}
              />
            </div>
            <div hidden={current.page !== "updates"}>
              <Updates
                settings={settings}
                active={current.page === "updates"}
                choose={choose}
                quickBusyKeys={quickBusyKeys}
              />
            </div>
            {current.page === "tasks" && (
              <Tasks id={current.detail} settings={settings} active />
            )}
            {current.page === "settings" && settingsData.value && (
              <SettingsPage
                settings={settings}
                section={current.detail}
                saved={saved}
                session={session}
                logout={signOut}
                loggingOut={logout.busy}
                passwordChanged={() => {
                  if (session.local_mode) {
                    setSession({ ...session, password_configured: true });
                    return;
                  }
                  setSession({
                    authenticated: false,
                    local_mode: session.local_mode,
                    password_configured: true,
                  });
                  setLoginStatus("密码已保存，请使用新密码登录。");
                }}
              />
            )}
            {current.page === "settings" &&
              !settingsData.value &&
              (settingsData.error ? (
                <>
                  <ErrorMessage error={settingsData.error} />
                  <Button icon="refresh" onClick={settingsData.reload}>
                    重新读取设置
                  </Button>
                </>
              ) : (
                <div className="loading">
                  <span className="spinner" />
                  正在读取设置…
                </div>
              ))}
          </main>
          {selection && (
            <DownloadDialog
              key={selection.key}
              source={selection.source}
              quick={selection.quick}
              resume={selection.resume}
              initialPrepare={selection.initialPrepare}
              initialError={selection.initialError}
              settings={settings}
              close={() => openSelection(null)}
              onSettings={saved}
              onPending={(next, removedKey) => {
                setUnconfirmed((prior) => {
                  const updated = next
                    ? [...prior.filter((item) => item.key !== next.key), next]
                    : removedKey
                      ? prior.filter((item) => item.key !== removedKey)
                      : prior;
                  unconfirmedRef.current = updated;
                  return updated;
                });
              }}
              accepted={() => {
                statusData.reload();
                window.dispatchEvent(new Event("piktidy:data-changed"));
              }}
            />
          )}
        </div>
      ) : session ? (
        <Login status={loginStatus} ready={ready} />
      ) : startupError ? (
        <div className="startup">
          <BrandMark size={52} />
          <h1>暂时无法连接 PikTidy</h1>
          <ErrorMessage error={startupError} />
          <Button
            kind="primary"
            icon="refresh"
            onClick={() => setStartup((prior) => prior + 1)}
          >
            重新连接
          </Button>
        </div>
      ) : (
        <div className="startup">
          <BrandMark size={52} />
          <div className="loading">
            <span className="spinner" />
            正在打开云端收藏…
          </div>
        </div>
      )}
    </>
  );
}
