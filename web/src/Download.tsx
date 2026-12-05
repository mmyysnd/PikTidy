import { useEffect, useRef, useState } from "react";
import { api, ApiError, requestId } from "./api";
import { CloudForm, DirectoryBrowser } from "./Cloud";
import { Icon } from "./icons";
import { categoryNames } from "./types";
import type {
  Category,
  DownloadPayload,
  Prepare,
  Settings,
  Source,
  Task,
  Work,
} from "./types";
import { Button, Dialog, ErrorMessage, Message } from "./ui";
import { VersionTags } from "./VersionTags";

const PENDING_STORAGE_KEY = "piktidy:pending-download";

export type PendingIntent = {
  key: string;
  payload: DownloadPayload;
  source: Source;
};
export function sourceKey(
  source: Pick<Source, "candidate_id" | "update_id" | "magnet">,
) {
  return JSON.stringify([
    source.candidate_id || null,
    source.update_id || null,
    source.magnet || null,
  ]);
}
export function readPendingList(): PendingIntent[] {
  try {
    const raw = JSON.parse(
      sessionStorage.getItem(PENDING_STORAGE_KEY) || "null",
    ) as PendingIntent | PendingIntent[] | null;
    if (!raw) return [];
    return Array.isArray(raw) ? raw : [raw];
  } catch {
    return [];
  }
}
export function savePendingList(items: PendingIntent[]) {
  try {
    if (!items.length) sessionStorage.removeItem(PENDING_STORAGE_KEY);
    else if (items.length === 1)
      sessionStorage.setItem(PENDING_STORAGE_KEY, JSON.stringify(items[0]));
    else sessionStorage.setItem(PENDING_STORAGE_KEY, JSON.stringify(items));
  } catch {
    /* The server also retains the download intent. */
  }
}
export function upsertPending(intent: PendingIntent) {
  const next = readPendingList().filter((item) => item.key !== intent.key);
  next.push(intent);
  savePendingList(next);
}
export function removePending(key: string) {
  savePendingList(readPendingList().filter((item) => item.key !== key));
}
const NON_CODE_PREFIXES = new Set([
  "CD", "DISC", "DISK", "EP", "PART", "SEASON", "SP", "OVA", "OAD",
  "HD", "FHD", "UHD", "WEB", "AC", "AAC", "DD", "DDP", "DTS", "EAC",
  "HDR", "SDR", "MP", "BT", "AV", "AVC", "HEVC", "FPS", "BIT",
  "DVD", "VCD", "VOL", "CH", "ISO", "WIN", "UTF",
]);
export function guessWork(title: string, categoryHint?: Category): Work {
  const episode = /\bS(\d{1,3})[ ._-]*E(\d{1,3})\b/i.exec(title);
  let code: string | undefined;
  for (const match of title.matchAll(/(?<![A-Z0-9])([A-Z]{2,12}-\d{1,6})(?![A-Z0-9]|\.\d)/gi)) {
    const token = match[1].toUpperCase();
    const [prefix, digits] = token.split("-");
    if (!NON_CODE_PREFIXES.has(prefix) && Number(digits) > 0) {
      code = token;
      break;
    }
  }
  const year = /\b(19\d{2}|20\d{2})\b/.exec(title)?.[1];
  const clean = title
    .replace(/\[[^\]]*\]/g, " ")
    .replace(
      /\b(?:2160p|1080p|720p|576p|480p|x26[45]|H[ .]?26[45]|HEVC|WEB[ ._-]?DL|BluRay|Remux)\b/gi,
      " ",
    )
    .replace(/\bS\d{1,3}[ ._-]*E\d{1,3}\b/gi, " ")
    .replace(/\b(?:19\d{2}|20\d{2})\b/g, " ")
    .replace(/[._]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  const category: Category =
    categoryHint || (episode ? "tv" : code ? "av" : "movie");
  return {
    title: category === "av" && code ? code : clean || title,
    category,
    ...(category === "av" && code ? { code } : {}),
    ...(year && category !== "av" ? { year: Number(year) } : {}),
    ...(episode
      ? { season: Number(episode[1]), episode: Number(episode[2]) }
      : {}),
  };
}
function numberValue(raw: string) {
  return raw ? Number(raw) : undefined;
}
function initialWork(
  source: Source,
  resume?: PendingIntent | null,
  initialPrepare?: Prepare,
): Work {
  if (resume?.payload.work) return resume.payload.work;
  if (initialPrepare?.work) return initialPrepare.work;
  if (source.work) {
    if (!source.update_id) return source.work;
    const identity = { ...source.work };
    delete identity.tags;
    delete identity.keep_subtitles;
    delete identity.actor_layer;
    return identity;
  }
  return guessWork(source.title, source.category);
}

export function DownloadDialog({
  source,
  settings,
  close,
  onSettings,
  accepted,
  quick = false,
  resume,
  initialPrepare,
  initialError,
  onPending,
}: {
  source: Source;
  settings: Settings;
  close: () => void;
  onSettings: (value: Settings) => void;
  accepted: (task: Task) => void;
  quick?: boolean;
  resume?: PendingIntent | null;
  initialPrepare?: Prepare;
  initialError?: unknown;
  onPending: (intent: PendingIntent | null, removedKey?: string) => void;
}) {
  const [work, setWork] = useState<Work>(() =>
    initialWork(source, resume, initialPrepare),
  );
  const [mode, setMode] = useState<"auto" | "directory" | "flat" | "collect">(
    resume?.payload.target_mode || "auto",
  );
  const [targetDir, setTargetDir] = useState(resume?.payload.target_dir || "");
  const [autoSubtitles, setAutoSubtitles] = useState(
    resume?.payload.subtitle_auto_search ??
      (quick ? settings.quick_order_subtitle_auto_search : settings.subtitle_auto_search),
  );
  const [allowDuplicate, setAllowDuplicate] = useState(
    resume?.payload.allow_duplicate || false,
  );
  const [forceDownload, setForceDownload] = useState(
    resume?.payload.force_download || false,
  );
  const [prepared, setPrepared] = useState<Prepare | null>(
    initialPrepare || null,
  );
  const [checking, setChecking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(initialError || null);
  const [unknown, setUnknown] = useState(Boolean(resume));
  const [task, setTask] = useState<Task | null>(null);
  const [cloudEditor, setCloudEditor] = useState(false);
  const [browse, setBrowse] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const touched = useRef(Boolean(resume));
  const adopted = useRef(Boolean(resume));
  const actorLayerTouched = useRef(
    Boolean(resume && typeof work.actor_layer === "boolean"),
  );
  const preserveError = useRef(Boolean(initialError));
  const skipInitialPrepare = useRef(Boolean(initialPrepare && !resume));
  const requestKey = useRef(resume?.key || requestId());
  const intent = useRef<PendingIntent | null>(resume || null);
  const sending = useRef(false);
  const hasExplicitWork = Boolean(
    source.work || resume || initialPrepare || touched.current,
  );
  const preparePayload: DownloadPayload = {
    ...(source.candidate_id
      ? { candidate_id: source.candidate_id }
      : { magnet: source.magnet }),
    ...(source.update_id ? { update_id: source.update_id } : {}),
    ...(hasExplicitWork
      ? { work }
      : source.category
        ? { work: { category: source.category } as Work }
        : {}),
    ...(mode !== "auto" ? { target_mode: mode } : {}),
    ...(targetDir && mode !== "flat" ? { target_dir: targetDir } : {}),
    ...(forceDownload ? { force_download: true } : {}),
  };
  const payload: DownloadPayload = {
    ...preparePayload,
    work,
    allow_duplicate: allowDuplicate,
    subtitle_auto_search: autoSubtitles,
  };
  const prepareSignature = JSON.stringify(preparePayload);
  const signature = JSON.stringify(payload);
  const configured = Boolean(
    settings.openlist_url &&
      settings.token_configured &&
      settings.roots.temp &&
      settings.roots[work.category],
  );
  const locked = busy || unknown;
  const effectiveMode =
    mode === "auto" ? prepared?.target_mode || "directory" : mode;
  const archivedExisting = Boolean(
    prepared?.existing_task_id &&
      prepared.duplicates?.some((item) => item.kind === "archived"),
  );
  const hasDuplicates = Boolean(
    prepared?.duplicates?.length && !prepared?.existing_task_id,
  );
  const duplicateRequiresConfirm = Boolean(
    hasDuplicates && prepared?.duplicate_requires_confirm !== false,
  );
  const hasVersionCollision = Boolean(
    prepared?.duplicates?.some((item) => item.kind === "version"),
  );

  function edit(change: Partial<Work>) {
    if (locked) return;
    touched.current = true;
    preserveError.current = false;
    skipInitialPrepare.current = false;
    if ("actor_layer" in change) {
      actorLayerTouched.current = change.actor_layer !== undefined;
    }
    setWork((prior) => {
      const next = { ...prior, ...change };
      if (
        !source.update_id &&
        ("title" in change || "year" in change || "category" in change)
      ) {
        delete next.metadata_id;
      }
      return next;
    });
    requestKey.current = requestId();
    setPrepared(null);
    setError(null);
  }
  function changePosition(nextMode: typeof mode, path = targetDir) {
    if (locked) return;
    preserveError.current = false;
    skipInitialPrepare.current = false;
    setMode(nextMode);
    setTargetDir(path);
    setPrepared(null);
    requestKey.current = requestId();
  }

  useEffect(() => {
    if (task || unknown || cloudEditor) return;
    if (skipInitialPrepare.current) {
      skipInitialPrepare.current = false;
      return;
    }
    const controller = new AbortController();
    setChecking(true);
    const timer = setTimeout(() => {
      void api<Prepare>("/downloads/prepare", {
        method: "POST",
        body: JSON.parse(prepareSignature),
        signal: controller.signal,
      })
        .then((next) => {
          if (controller.signal.aborted) return;
          setPrepared(next);
          if (!preserveError.current) setError(null);
          if (!adopted.current && !touched.current && next.work) {
            adopted.current = true;
            const adoptedWork = { ...next.work };
            if (!actorLayerTouched.current && !adoptedWork.actor_layer)
              delete adoptedWork.actor_layer;
            setWork(adoptedWork);
          }
        })
        .catch((failure) => {
          if (!controller.signal.aborted) {
            preserveError.current = false;
            setPrepared(null);
            setError(failure);
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) setChecking(false);
        });
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [prepareSignature, task, unknown, cloudEditor, refresh, settings]);

  async function download(retry = false) {
    if (sending.current || task) return;
    sending.current = true;
    preserveError.current = false;
    skipInitialPrepare.current = false;
    setBusy(true);
    setError(null);
    const current =
      retry && intent.current
        ? intent.current
        : {
            key: requestKey.current,
            payload: JSON.parse(signature) as DownloadPayload,
            source,
          };
    intent.current = current;
    upsertPending(current);
    onPending(current);
    try {
      const result = await api<Task>("/downloads", {
        method: "POST",
        body: current.payload,
        requestId: current.key,
      });
      setTask(result);
      setUnknown(false);
      removePending(current.key);
      onPending(null, current.key);
      accepted(result);
    } catch (failure) {
      const uncertain =
        !(failure instanceof ApiError) ||
        failure.status === 0 ||
        failure.details.uncertain === true ||
        failure.status >= 500;
      setUnknown(uncertain);
      if (!uncertain) {
        removePending(current.key);
        onPending(null, current.key);
        requestKey.current = requestId();
      }
      if (failure instanceof ApiError) {
        const details = failure.details.details as
          | Record<string, unknown>
          | undefined;
        const result =
          details?.prepare ||
          details?.preview ||
          (details?.target ? details : null);
        if (result) setPrepared(result as Prepare);
      }
      setError(failure);
    } finally {
      setBusy(false);
      sending.current = false;
    }
  }
  const footer = task ? (
    <>
      <Button onClick={close}>继续找资源</Button>
      <a
        className="button button-primary"
        href={`#tasks/${encodeURIComponent(task.id)}`}
        onClick={close}
      >
        <Icon name="tasks" size={17} />
        查看任务
      </a>
    </>
  ) : unknown ? (
    <>
      <Button onClick={close}>稍后处理</Button>
      <Button
        kind="primary"
        icon="refresh"
        busy={busy}
        onClick={() => void download(true)}
      >
        确认原下载结果
      </Button>
    </>
  ) : cloudEditor ? null : (
    <>
      <span className="footer-hint">
        {checking ? "正在核对存放位置…" : "下载后自动整理到所选目录"}
      </span>
      <Button
        kind="primary"
        icon="download"
        busy={busy}
        disabled={
          checking ||
          !prepared?.can_download ||
          Boolean(prepared.existing_task_id) ||
          !configured ||
          ((duplicateRequiresConfirm || effectiveMode === "collect") &&
            !allowDuplicate)
        }
        onClick={() => void download()}
      >
        下载并整理
      </Button>
    </>
  );
  return (
    <Dialog
      title={task ? "已开始下载" : cloudEditor ? "配置云盘" : "下载并整理"}
      close={close}
      footer={footer}
    >
      {task ? (
        <div className="download-success">
          <div className="success-mark">
            <Icon name="check" size={32} />
          </div>
          <h3>{task.title || work.title}</h3>
          <p>已保存这笔下载，完成后会自动整理。</p>
          {prepared?.target?.file_dir && (
            <p className="path">{prepared.target.file_dir}</p>
          )}
        </div>
      ) : cloudEditor ? (
        <>
          <Button
            kind="quiet"
            icon="back"
            onClick={() => setCloudEditor(false)}
          >
            返回这笔下载
          </Button>
          <CloudForm
            initial={settings}
            preferredCategory={work.category}
            saved={(value) => {
              onSettings(value);
              setCloudEditor(false);
              setRefresh((prior) => prior + 1);
            }}
          />
        </>
      ) : (
        <>
          <div className="source-summary">
            <Icon name="film" size={24} />
            <div>
              <span className="muted">选中的资源</span>
              <p title={source.title}>{source.title}</p>
            </div>
          </div>
          {unknown && (
            <Message tone="warning">
              尚未收到下载结果，这笔下载可能已经受理。点击“确认原下载结果”会继续核对同一笔下载。
            </Message>
          )}
          <div className="form-grid download-fields">
            <label>
              分类
              <select
                value={work.category}
                disabled={locked}
                onChange={(event) => {
                  const nextCategory = event.target.value as Category;
                  actorLayerTouched.current = false;
                  setForceDownload(false);
                  edit({
                    category: nextCategory,
                    season: undefined,
                    episode: undefined,
                    code: nextCategory === "av" ? work.code : undefined,
                    actor: nextCategory === "av" ? work.actor : undefined,
                    year: nextCategory === "av" ? undefined : work.year,
                    actor_layer: undefined,
                    tags: [],
                  });
                  setTargetDir("");
                }}
              >
                {Object.entries(categoryNames).map(([value, name]) => (
                  <option key={value} value={value}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              作品名称
              <input
                required
                maxLength={160}
                value={work.title}
                disabled={locked}
                onChange={(event) => edit({ title: event.target.value })}
              />
            </label>
            {work.category === "av" ? (
              <>
                <label>
                  番号
                  <input
                    value={work.code || ""}
                    disabled={locked}
                    maxLength={48}
                    onChange={(event) => edit({ code: event.target.value })}
                    placeholder="例如 ABF-306"
                  />
                </label>
                <label>
                  演员
                  <input
                    value={work.actor || ""}
                    disabled={locked}
                    maxLength={80}
                    onChange={(event) => edit({ actor: event.target.value })}
                    placeholder="不分层时可留空"
                  />
                </label>
              </>
            ) : (
              <label>
                年份<span className="optional">可选</span>
                <input
                  type="number"
                  min={1800}
                  max={2199}
                  value={work.year ?? ""}
                  disabled={locked}
                  onChange={(event) =>
                    edit({ year: numberValue(event.target.value) })
                  }
                />
              </label>
            )}
            {work.category === "tv" && (
              <>
                <label>
                  季号
                  <input
                    type="number"
                    min={0}
                    max={999}
                    disabled={locked}
                    value={work.season ?? ""}
                    placeholder="合集可留空"
                    onChange={(event) =>
                      edit({ season: numberValue(event.target.value) })
                    }
                  />
                </label>
                <label>
                  集号
                  <input
                    type="number"
                    min={1}
                    max={999}
                    disabled={locked}
                    value={work.episode ?? ""}
                    placeholder="合集可留空"
                    onChange={(event) =>
                      edit({ episode: numberValue(event.target.value) })
                    }
                  />
                </label>
              </>
            )}
          </div>
          <div className="destination">
            <div className="destination-icon">
              <Icon name="folder" size={23} />
            </div>
            <div>
              <strong>保存到</strong>
              <p className="path">
                {prepared?.target?.file_dir ||
                  settings.roots[work.category] ||
                  "还没有设置这类作品的存放目录"}
              </p>
              {checking && <small>正在核对…</small>}
              {prepared?.target?.file_path && (
                <small className="path">
                  {prepared.target.file_path.split("/").at(-1)}
                </small>
              )}
            </div>
          </div>
          {!configured && (
            <Message tone="info">
              先设置云盘与{categoryNames[work.category]}目录，当前资源会保留。
              <Button kind="quiet" onClick={() => setCloudEditor(true)}>
                配置云盘
              </Button>
            </Message>
          )}
          {prepared?.existing_task_id && (
            <Message tone="info">
              这条资源已有任务，可以直接查看进度。
              <a
                href={`#tasks/${encodeURIComponent(prepared.existing_task_id)}`}
                onClick={close}
              >
                查看原任务
              </a>
            </Message>
          )}
          {(archivedExisting || forceDownload) && (
            <label className="check-label">
              <input
                type="checkbox"
                checked={forceDownload}
                disabled={locked}
                onChange={(event) => {
                  preserveError.current = false;
                  skipInitialPrepare.current = false;
                  setForceDownload(event.target.checked);
                  setPrepared(null);
                  requestKey.current = requestId();
                }}
              />
              仍要重新下载（忽略已归档记录）
            </label>
          )}
          {hasDuplicates && (
            <div
              className={`duplicate-notice ${duplicateRequiresConfirm ? "" : "coexist"}`}
            >
              <h3>
                {duplicateRequiresConfirm
                  ? "发现已有版本"
                  : "已有其他版本（不重名，将自动共存）"}
              </h3>
              <ul>
                {prepared?.duplicates.map((item, index) => (
                  <li key={`${item.kind}-${index}`}>
                    {item.message || "已有相同作品"}
                    {item.path && <span className="path">{item.path}</span>}
                    {item.task_id && (
                      <a
                        href={`#tasks/${encodeURIComponent(item.task_id)}`}
                        onClick={close}
                      >
                        查看任务
                      </a>
                    )}
                  </li>
                ))}
              </ul>
              {duplicateRequiresConfirm ? (
                <>
                  <label className="check-label">
                    <input
                      type="checkbox"
                      checked={allowDuplicate}
                      disabled={locked}
                      onChange={(event) => {
                        preserveError.current = false;
                        setAllowDuplicate(event.target.checked);
                        requestKey.current = requestId();
                      }}
                    />
                    {effectiveMode === "collect"
                      ? "收拢列出的旧文件，另存这一版"
                      : "保留已有版本，另存这一版"}
                  </label>
                  <p className={hasVersionCollision ? "attention-text" : "muted"}>
                    {hasVersionCollision
                      ? "目标文件名与已有文件重名，建议在下方修改版本标签或区分后缀，否则归档时会停在待确认。"
                      : effectiveMode === "collect"
                        ? "确认后将把根目录旧文件收拢进作品文件夹，并与新版本共存。"
                        : "当前版本未设置区分标签或后缀，可在下方补充标签/后缀，或勾选后直接另存。"}
                  </p>
                </>
              ) : (
                <p className="coexist-hint">
                  本次将另存为{" "}
                  <code>
                    {prepared?.target?.stem ||
                      prepared?.target?.file_path?.split("/").pop() ||
                      work.code ||
                      work.title}
                  </code>
                  ，与已有版本不重名，下载后会自动归入同一目录，不会覆盖旧文件。
                </p>
              )}
            </div>
          )}
          <details className="advanced">
            <summary>位置与命名</summary>
            <div className="advanced-content">
              <div className="form-grid">
                <label className="full">
                  整理方式
                  <select
                    value={mode}
                    disabled={locked}
                    onChange={(event) =>
                      changePosition(event.target.value as typeof mode, "")
                    }
                  >
                    <option value="auto">按整理偏好自动选择</option>
                    <option value="directory">每部作品一个文件夹</option>
                    <option value="flat">直接存入分类目录</option>
                    <option value="collect">把匹配的旧文件一起收拢</option>
                  </select>
                </label>
                {mode !== "flat" && (
                  <label className="full">
                    作品文件夹
                    <div className="directory-field">
                      <input
                        aria-label="作品文件夹"
                        value={targetDir}
                        disabled={locked}
                        placeholder="自动沿用已有位置，或建立作品文件夹"
                        onChange={(event) =>
                          changePosition(mode, event.target.value)
                        }
                      />
                      <Button
                        icon="folder"
                        disabled={locked || !configured}
                        onClick={() => setBrowse(true)}
                      >
                        选择
                      </Button>
                    </div>
                    {Boolean(prepared?.target_options?.length) && (
                      <div className="target-options">
                        {prepared?.target_options
                          ?.filter((option) => option.kind === "existing")
                          .map((option) => (
                            <Button
                              key={option.path}
                              kind="quiet"
                              disabled={locked}
                              onClick={() => changePosition(mode, option.path)}
                            >
                              {option.recommended ? "建议沿用" : "已有目录"}：
                              {option.path}
                            </Button>
                          ))}
                      </div>
                    )}
                  </label>
                )}
                <label>
                  区分后缀
                  <input
                    maxLength={32}
                    value={work.suffix || ""}
                    disabled={locked}
                    placeholder="例如：加长版"
                    onChange={(event) => edit({ suffix: event.target.value })}
                  />
                </label>
                <label>
                  分段号
                  <input
                    type="number"
                    min={1}
                    max={99}
                    value={work.part ?? ""}
                    disabled={locked}
                    placeholder="按下载文件识别"
                    onChange={(event) =>
                      edit({ part: numberValue(event.target.value) })
                    }
                  />
                </label>
              </div>
              <div className="field-heading">版本标签</div>
              <VersionTags
                value={work.tags}
                disabled={locked}
                onChange={(tags) => edit({ tags })}
              />
              {work.category === "av" && (
                <label className="check-label">
                  <input
                    type="checkbox"
                    checked={work.actor_layer ?? settings.actor_layer}
                    disabled={locked}
                    onChange={(event) =>
                      edit({ actor_layer: event.target.checked })
                    }
                  />
                  按演员分文件夹
                </label>
              )}
              {effectiveMode === "collect" && (
                <div className="collection-preview">
                  <h4>将收拢的旧文件</h4>
                  {prepared?.flat_candidates?.length ? (
                    <ul className="compact-files">
                      {prepared.flat_candidates.map((item) => (
                        <li key={item.path} className="path">
                          {item.path}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="muted">核对后会列出明确匹配的旧文件。</p>
                  )}
                  <label className="check-label">
                    <input
                      type="checkbox"
                      checked={allowDuplicate}
                      disabled={locked}
                      onChange={(event) => {
                        preserveError.current = false;
                        setAllowDuplicate(event.target.checked);
                        requestKey.current = requestId();
                      }}
                    />
                    把清单中的旧文件一起移入作品文件夹
                  </label>
                </div>
              )}
            </div>
          </details>
          <div className="subtitle-options">
            <label className="check-label">
              <input
                type="checkbox"
                checked={work.keep_subtitles ?? settings.keep_subtitles}
                disabled={locked}
                onChange={(event) =>
                  edit({ keep_subtitles: event.target.checked })
                }
              />
              保留资源自带字幕
            </label>
            <label className="check-label">
              <input
                type="checkbox"
                checked={autoSubtitles}
                disabled={locked}
                onChange={(event) => {
                  setAutoSubtitles(event.target.checked);
                  requestKey.current = requestId();
                }}
              />
              归档后自动补字幕
            </label>
            <p className="muted">
              按作品和版本匹配，保存到视频旁；需要选择时会显示在任务中。
            </p>
          </div>
          {prepared?.warnings?.map((warning, index) => (
            <Message key={`${warning}-${index}`} tone="warning">
              {warning}
            </Message>
          ))}
          <ErrorMessage error={error} />
          {error && !unknown && configured && (
            <Button
              icon="refresh"
              kind="quiet"
              onClick={() => setRefresh((prior) => prior + 1)}
            >
              重新连接
            </Button>
          )}
          {browse && (
            <DirectoryBrowser
              initial={targetDir || settings.roots[work.category] || "/"}
              close={() => setBrowse(false)}
              choose={(path) => {
                changePosition(mode, path);
                setBrowse(false);
              }}
            />
          )}
        </>
      )}
    </Dialog>
  );
}
