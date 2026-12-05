import { useEffect, useState } from "react";
import { api, ApiError } from "./api";
import { useAction, useData } from "./hooks";
import { Icon } from "./icons";
import { SortList } from "./SortList";
import { Subtitles } from "./Subtitles";
import {
  categoryNames,
  isReview,
  isTerminal,
  taskNames,
  taskNeedsReview,
  taskSubtitleNames,
  taskSubtitleStatus,
} from "./types";
import type { ArchivePlan, Move, SegmentGroup, Settings, Task } from "./types";
import {
  Button,
  Dialog,
  Empty,
  ErrorMessage,
  filename,
  formatBytes,
  formatTime,
  Message,
} from "./ui";

function Progress({ task }: { task: Task }) {
  return task.progress != null && Number.isFinite(task.progress) ? (
    <div className="task-progress">
      <progress
        max={100}
        value={Math.max(0, Math.min(100, task.progress))}
        aria-label={`${task.title}的下载进度`}
      />
      <span>{Math.round(task.progress)}%</span>
    </div>
  ) : null;
}
function FileMoves({ items }: { items: Move[] }) {
  return (
    <ul className="move-list">
      {items.map((move, index) => (
        <li key={`${move.source}-${index}`}>
          <span className="path">{move.source}</span>
          <Icon name="arrowDown" size={15} />
          <span className="path">{move.target}</span>
        </li>
      ))}
    </ul>
  );
}

function ReviewFiles({ task, reload }: { task: Task; reload: () => void }) {
  const plan = task.plan as ArchivePlan;
  const [selected, setSelected] = useState<string[]>(
    plan.candidates
      ?.filter((file) => file.selected !== false)
      .map((file) => file.path) || [],
  );
  const [overrides, setOverrides] = useState<
    Record<string, { season?: number; episode?: number; part?: number | null }>
  >({});
  const [bindings, setBindings] = useState<Record<string, string | null>>({});
  const [orders, setOrders] = useState<Record<string, string[]>>({});
  const [suffix, setSuffix] = useState(task.work?.suffix || "");
  const [flatAction, setFlatAction] = useState("keep");
  const [replace, setReplace] = useState(false);
  const action = useAction();
  const candidateSignature = JSON.stringify(
    plan.candidates?.map((file) => [file.path, file.selected]),
  );
  useEffect(() => {
    setSelected((prior) => {
      const available = plan.candidates?.map((file) => file.path) || [];
      const retained = prior.filter((path) => available.includes(path));
      return retained.length
        ? retained
        : plan.candidates
            ?.filter((file) => file.selected !== false)
            .map((file) => file.path) || [];
    });
  }, [candidateSignature]);
  const planGroups = plan.segment_groups || [];
  function effectiveSlot(path: string) {
    const file = plan.candidates?.find((item) => item.path === path);
    const season =
      path in overrides && "season" in (overrides[path] || {})
        ? (overrides[path]?.season ?? null)
        : (file?.season ?? null);
    const episode =
      path in overrides && "episode" in (overrides[path] || {})
        ? (overrides[path]?.episode ?? null)
        : (file?.episode ?? null);
    return { season, episode };
  }
  const slotToPlanGroup = new Map<string, SegmentGroup>();
  for (const group of planGroups) {
    const baseCandidate = plan.candidates?.find((file) =>
      group.video_paths.includes(file.path),
    );
    const baseSeason = group.season ?? baseCandidate?.season ?? null;
    const baseEpisode = group.episode ?? baseCandidate?.episode ?? null;
    const key =
      task.category === "tv" ? `s${baseSeason}e${baseEpisode}` : "work";
    if (!slotToPlanGroup.has(key)) slotToPlanGroup.set(key, group);
  }
  const groupedPaths = new Map<
    string,
    { id: string; season: number | null; episode: number | null; paths: string[] }
  >();
  for (const path of selected) {
    const { season, episode } =
      task.category === "tv"
        ? effectiveSlot(path)
        : { season: null, episode: null };
    const slotKey = task.category === "tv" ? `s${season}e${episode}` : "work";
    const matchedPlan = slotToPlanGroup.get(slotKey);
    const id = matchedPlan?.id || slotKey;
    const entry = groupedPaths.get(id) || {
      id,
      season,
      episode,
      paths: [],
    };
    entry.paths.push(path);
    groupedPaths.set(id, entry);
  }
  const groups: SegmentGroup[] = [];
  for (const entry of groupedPaths.values()) {
    if (entry.paths.length <= 1) continue;
    const matchedPlan = planGroups.find((item) => item.id === entry.id);
    const baseOrder = orders[entry.id] || matchedPlan?.video_paths || [];
    const ordered = [
      ...baseOrder.filter((path) => entry.paths.includes(path)),
      ...entry.paths.filter((path) => !baseOrder.includes(path)),
    ];
    groups.push({
      id: entry.id,
      video_paths: ordered,
      season: entry.season,
      episode: entry.episode,
    });
  }
  const activeGroupMembers = new Set(groups.flatMap((group) => group.video_paths));
  function body(replacing = false) {
    const segmentOrders = Object.fromEntries(
      groups.map((group) => [group.id, group.video_paths]),
    );
    const cleanedBindings = Object.fromEntries(
      Object.entries(bindings).filter(
        ([, target]) => target === null || selected.includes(target),
      ),
    );
    return {
      video_paths: selected,
      video_overrides: overrides,
      subtitle_bindings: cleanedBindings,
      segment_orders: segmentOrders,
      suffix: suffix.trim() || null,
      ...(plan.flat_candidates?.length ? { flat_action: flatAction } : {}),
      replace: replacing,
    };
  }
  function submit(replacing = false) {
    void action.run(
      () =>
        api(`/tasks/${encodeURIComponent(task.id)}/review`, {
          method: "POST",
          body: body(replacing),
        }),
      () => {
        setReplace(false);
        reload();
      },
    );
  }
  function field(
    path: string,
    key: "season" | "episode" | "part",
    label: string,
    current?: number | null,
  ) {
    const hasOverride = path in overrides && key in (overrides[path] || {});
    const inputValue = hasOverride
      ? (overrides[path]?.[key] ?? "")
      : (current ?? "");
    return (
      <label>
        {label}
        <input
          type="number"
          min={key === "season" ? 0 : 1}
          max={key === "part" ? 99 : 999}
          value={inputValue}
          onChange={(event) =>
            setOverrides((prior) => ({
              ...prior,
              [path]: {
                ...prior[path],
                [key]: event.target.value
                  ? Number(event.target.value)
                  : key === "part"
                    ? null
                    : undefined,
              },
            }))
          }
        />
      </label>
    );
  }
  return (
    <section className="task-section review-section" aria-label="处理归档文件">
      <div className="task-section-heading">
        <h3>核对要整理的文件</h3>
        <span className="state-label state-needs_review">需要处理</span>
      </div>
      <p className="muted">
        选择正片，调整集号或分段顺序。未选的文件留在临时目录。
      </p>
      {plan.candidates?.map((file) => (
        <div className="review-file" key={file.path}>
          <label className="check-label">
            <input
              type="checkbox"
              checked={selected.includes(file.path)}
              onChange={(event) => {
                const checked = event.target.checked;
                setSelected((prior) =>
                  checked
                    ? [...prior, file.path]
                    : prior.filter((path) => path !== file.path),
                );
                if (!checked) {
                  setBindings((prior) => {
                    const next = { ...prior };
                    for (const [subPath, videoPath] of Object.entries(next)) {
                      if (videoPath === file.path) delete next[subPath];
                    }
                    return next;
                  });
                }
              }}
            />
            <div>
              <strong>{filename(file.path)}</strong>
              <small>{file.reason || formatBytes(file.size)}</small>
            </div>
          </label>
          {selected.includes(file.path) && (
            <div className="file-overrides">
              {task.category === "tv" && (
                <>
                  {field(file.path, "season", "季", file.season)}
                  {field(file.path, "episode", "集", file.episode)}
                </>
              )}
              {!activeGroupMembers.has(file.path) &&
                field(file.path, "part", "分段", file.part)}
            </div>
          )}
        </div>
      ))}
      {groups.map((group, index) => (
        <div className="review-group" key={group.id}>
          <h4>
            {group.season != null && group.episode != null
              ? `第 ${group.season} 季第 ${group.episode} 集的分段`
              : `视频分段 ${index + 1}`}
          </h4>
          <p className="muted">按下面的顺序整理，字幕会跟随各自视频。</p>
          <SortList
            label={`分段顺序${index + 1}`}
            items={group.video_paths}
            onChange={(next) =>
              setOrders((prior) => ({ ...prior, [group.id]: next }))
            }
          />
        </div>
      ))}
      {plan.subtitle_candidates?.map((subtitle) => (
        <label className="subtitle-binding" key={subtitle.path}>
          字幕 {filename(subtitle.path)}
          {subtitle.reason && <small>{subtitle.reason}</small>}
          <select
            value={
              subtitle.path in bindings
                ? bindings[subtitle.path] || "#retain"
                : ""
            }
            onChange={(event) => {
              const value = event.target.value;
              setBindings((prior) => {
                const next = { ...prior };
                if (!value) delete next[subtitle.path];
                else next[subtitle.path] = value === "#retain" ? null : value;
                return next;
              });
            }}
          >
            <option value="">自动匹配</option>
            <option value="#retain">留在临时目录</option>
            {subtitle.video_paths
              .filter((path) => selected.includes(path))
              .map((path) => (
                <option key={path} value={path}>
                  {filename(path)}
                </option>
              ))}
          </select>
        </label>
      ))}
      {Boolean(plan.flat_candidates?.length) && (
        <div className="collection-preview">
          <h4>分类目录中的旧文件</h4>
          <ul className="compact-files">
            {plan.flat_candidates?.map((item) => (
              <li key={item.path} className="path">
                {item.path}
              </li>
            ))}
          </ul>
          <label>
            如何处理
            <select
              value={flatAction}
              onChange={(event) => setFlatAction(event.target.value)}
            >
              <option value="keep">保留旧文件，只整理新下载</option>
              <option
                value="collect"
                disabled={plan.flat_can_collect === false}
              >
                把清单中的旧文件一起收拢
              </option>
            </select>
          </label>
          {plan.flat_can_collect === false && (
            <p className="muted">
              旧文件或配套字幕尚不可安全收拢，可先保留旧文件。
            </p>
          )}
        </div>
      )}
      {Boolean(plan.conflicts?.length) && (
        <div className="conflict-files">
          <h4>同名文件已存在</h4>
          {plan.conflicts?.map((conflict) => (
            <p className="path" key={conflict.target}>
              {conflict.target}
            </p>
          ))}
          <p className="muted">修改后缀另存，或在下方选择备份并替换。</p>
        </div>
      )}
      <label className="review-suffix">
        区分后缀
        <input
          value={suffix}
          maxLength={32}
          placeholder="例如：加长版"
          onChange={(event) => setSuffix(event.target.value)}
        />
      </label>
      <ErrorMessage error={action.error} />
      <div className="review-actions">
        <Button
          kind="primary"
          busy={action.busy}
          disabled={Boolean(plan.candidates?.length) && !selected.length}
          onClick={() => submit()}
        >
          按选择整理
        </Button>
        {plan.replaceable && (
          <Button kind="quiet" onClick={() => setReplace(true)}>
            备份并替换旧文件
          </Button>
        )}
      </div>
      {replace && (
        <Dialog
          title="备份并替换旧文件"
          close={() => setReplace(false)}
          footer={
            <>
              <Button onClick={() => setReplace(false)}>取消</Button>
              <Button
                kind="danger"
                busy={action.busy}
                onClick={() => submit(true)}
              >
                备份并替换
              </Button>
            </>
          }
        >
          <p>以下旧文件会先移入这笔任务的备份目录，再保存新视频及其字幕。</p>
          <ul className="compact-files">
            {plan.conflicts?.map((conflict) => (
              <li key={conflict.target} className="path">
                {conflict.target}
              </li>
            ))}
          </ul>
          {plan.moves && (
            <details>
              <summary>查看新文件的位置</summary>
              <FileMoves items={plan.moves} />
            </details>
          )}
          <ErrorMessage error={action.error} />
        </Dialog>
      )}
    </section>
  );
}

function TaskTools({ task, reload }: { task: Task; reload: () => void }) {
  const [cleanup, setCleanup] = useState<{
    paths: string[];
    retained?: { path: string; reason: string }[];
  } | null>(null);
  const [reordering, setReordering] = useState(false);
  const [groupId, setGroupId] = useState(
    task.archived_segment_groups?.[0]?.id || "",
  );
  const group =
    task.archived_segment_groups?.find((item) => item.id === groupId) ||
    task.archived_segment_groups?.[0];
  const [order, setOrder] = useState<string[] | null>(null);
  const [confirmReorder, setConfirmReorder] = useState(false);
  const [confirmUnknownSkip, setConfirmUnknownSkip] = useState(false);
  const action = useAction();
  const paths = order || group?.paths || [];
  const modified = paths.some((path, index) => path !== group?.paths[index]);
  const hasAttemptedOps = Boolean(
    task.operations?.some(
      (op) =>
        (op.attempts || 0) > 0 ||
        ["intent", "done", "blocked"].includes(op.state || ""),
    ),
  );
  const isStalled =
    task.state === "failed" && task.error?.code === "DOWNLOAD_STALLED";
  const canSkip =
    task.state !== "completed" &&
    task.state !== "skipped" &&
    (task.remote_state !== "running" || isStalled) &&
    !hasAttemptedOps;
  const isConnectionChangedError =
    action.error instanceof ApiError &&
    ["CONNECTION_CHANGED", "cloud_connection_changed"].includes(
      action.error.code,
    );
  const canCleanup =
    ["failed", "skipped", "completed"].includes(task.state) &&
    !task.active &&
    !(task.pending_action === "cleanup" && task.cleanup_status !== "failed");
  function cleanupPreview() {
    action.setError(null);
    void action.run(
      () =>
        api<{ paths: string[]; retained?: { path: string; reason: string }[] }>(
          `/tasks/${encodeURIComponent(task.id)}/cleanup`,
          { method: "POST", body: { action: "preview" } },
        ),
      setCleanup,
    );
  }
  function skipTask(confirmUnknown = false) {
    void action.run(
      () =>
        api(`/tasks/${encodeURIComponent(task.id)}/skip`, {
          method: "POST",
          body: confirmUnknown ? { confirm_unknown: true } : {},
        }),
      () => {
        setConfirmUnknownSkip(false);
        reload();
      },
    );
  }
  function clean() {
    if (!cleanup) return;
    void action.run(
      () =>
        api(`/tasks/${encodeURIComponent(task.id)}/cleanup`, {
          method: "POST",
          body: { action: "confirm", paths: cleanup.paths },
        }),
      () => {
        setCleanup(null);
        reload();
      },
    );
  }
  function reorder() {
    void action.run(
      () =>
        api(`/tasks/${encodeURIComponent(task.id)}/reorder`, {
          method: "POST",
          body: { group_id: group?.id, paths },
        }),
      () => {
        setReordering(false);
        setConfirmReorder(false);
        setOrder(null);
        reload();
      },
    );
  }
  return (
    <>
      <div className="task-tools">
        <details>
          <summary>更多操作</summary>
          <div>
            {canSkip && (
              <Button
                kind="quiet"
                disabled={action.busy}
                onClick={() => {
                  action.setError(null);
                  if (task.state === "submission_unknown" || isStalled) {
                    setConfirmUnknownSkip(true);
                  } else {
                    skipTask(false);
                  }
                }}
              >
                保留文件，结束整理
              </Button>
            )}
            {canCleanup && (
              <Button
                kind="quiet"
                disabled={action.busy}
                onClick={cleanupPreview}
              >
                清理任务残留
              </Button>
            )}
            {task.state === "completed" &&
              Boolean(task.archived_segment_groups?.length) && (
                <Button
                  kind="quiet"
                  disabled={action.busy}
                  onClick={() => {
                    action.setError(null);
                    setReordering(true);
                  }}
                >
                  调整已归档分段
                </Button>
              )}
            {(task.can_hide ?? isTerminal(task.state)) && (
              <Button
                kind="quiet"
                disabled={action.busy}
                onClick={() =>
                  void action.run(
                    () =>
                      api(`/tasks/${encodeURIComponent(task.id)}/hide`, {
                        method: "POST",
                      }),
                    () => {
                      window.location.hash = "tasks";
                    },
                  )
                }
              >
                隐藏这条记录
              </Button>
            )}
          </div>
        </details>
      </div>
      {!cleanup && !reordering && !confirmUnknownSkip && (
        <>
          <ErrorMessage error={action.error} />
          {isConnectionChangedError && (
            <Button
              icon="refresh"
              kind="quiet"
              busy={action.busy}
              onClick={() =>
                void action.run(
                  () =>
                    api(`/tasks/${encodeURIComponent(task.id)}/rebind`, {
                      method: "POST",
                    }),
                  reload,
                )
              }
            >
              核对并更新挂载绑定
            </Button>
          )}
        </>
      )}
      {cleanup && (
        <Dialog
          title="清理任务残留"
          close={() => {
            setCleanup(null);
            action.setError(null);
          }}
          footer={
            <>
              <Button
                onClick={() => {
                  setCleanup(null);
                  action.setError(null);
                }}
              >
                取消
              </Button>
              <Button
                kind="danger"
                busy={action.busy}
                disabled={!cleanup.paths.length}
                onClick={clean}
              >
                清理这 {cleanup.paths.length} 项
              </Button>
            </>
          }
        >
          <p>只删除清单中的临时文件。</p>
          {cleanup.paths.length ? (
            <ul className="compact-files">
              {cleanup.paths.map((path) => (
                <li key={path} className="path">
                  {path}
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">没有可清理的任务残留。</p>
          )}
          {cleanup.retained?.length ? (
            <details>
              <summary>仍保留的文件</summary>
              {cleanup.retained.map((item) => (
                <p className="path" key={item.path}>
                  {item.path}
                  <small>{item.reason}</small>
                </p>
              ))}
            </details>
          ) : null}
          <ErrorMessage error={action.error} />
        </Dialog>
      )}
      {reordering && group && (
        <Dialog
          title="调整已归档分段"
          close={() => {
            setReordering(false);
            setConfirmReorder(false);
            action.setError(null);
          }}
          footer={
            <>
              <Button
                onClick={() => {
                  setReordering(false);
                  setConfirmReorder(false);
                  action.setError(null);
                }}
              >
                取消
              </Button>
              <Button
                kind={confirmReorder ? "primary" : "normal"}
                busy={action.busy}
                disabled={!modified}
                onClick={() =>
                  confirmReorder ? reorder() : setConfirmReorder(true)
                }
              >
                {confirmReorder ? "按这个顺序调整" : "查看调整结果"}
              </Button>
            </>
          }
        >
          <p>调整视频分段的顺序，字幕一起跟随。</p>
          {task.archived_segment_groups &&
            task.archived_segment_groups.length > 1 && (
              <label>
                分段组
                <select
                  value={group.id}
                  onChange={(event) => {
                    setGroupId(event.target.value);
                    setOrder(null);
                    setConfirmReorder(false);
                  }}
                >
                  {task.archived_segment_groups.map((item, index) => (
                    <option key={item.id} value={item.id}>
                      第 {index + 1} 组
                    </option>
                  ))}
                </select>
              </label>
            )}
          <SortList
            label="已归档分段顺序"
            items={paths}
            disabled={action.busy}
            onChange={(next) => {
              setOrder(next);
              setConfirmReorder(false);
            }}
          />
          {confirmReorder && (
            <div className="reorder-confirm">
              <h4>新的文件对应关系</h4>
              <FileMoves
                items={paths
                  .map((path, index) => ({
                    source: path,
                    target: group.paths[index],
                    kind: "video",
                  }))
                  .filter((move) => move.source !== move.target)}
              />
              <p className="muted">
                如果已在媒体库引用旧路径，调整完成后需要同步引用。
              </p>
            </div>
          )}
          <ErrorMessage error={action.error} />
        </Dialog>
      )}
      {confirmUnknownSkip && (
        <Dialog
          title={isStalled ? "确认结束停滞下载" : "确认结束未知下载"}
          close={() => {
            setConfirmUnknownSkip(false);
            action.setError(null);
          }}
          footer={
            <>
              <Button
                onClick={() => {
                  setConfirmUnknownSkip(false);
                  action.setError(null);
                }}
              >
                取消
              </Button>
              <Button
                kind="danger"
                busy={action.busy}
                onClick={() => skipTask(true)}
              >
                {isStalled ? "确认已取消并结束" : "确认未在下载并结束"}
              </Button>
            </>
          }
        >
          <p>
            {isStalled
              ? "该下载长时间没有进展。请先在 OpenList/PikPak 确认已取消该离线任务，避免后台继续占用空间。"
              : "未能在 OpenList 中核对到这笔离线下载。请先在 OpenList/PikPak 确认该磁力未在下载或已停止。"}
          </p>
          <p className="muted">
            结束本次任务后会保留临时目录中的文件，同时解除该磁力链接的占用限制。
          </p>
          <ErrorMessage error={action.error} />
        </Dialog>
      )}
    </>
  );
}

function TaskDetail({ id, settings }: { id: string; settings: Settings }) {
  const data = useData<Task>(`/tasks/${encodeURIComponent(id)}`, {
    interval: 2500,
  });
  const task = data.value;
  const action = useAction();
  const rebindAction = useAction();
  const files = task?.files || [];
  const showRebind = Boolean(
    task &&
      (task.can_rebind ||
        ["CONNECTION_CHANGED", "cloud_connection_changed"].includes(
          task.error?.code || "",
        )),
  );
  return (
    <>
      <header className="page-heading">
        <a className="back-link" href="#tasks">
          <Icon name="back" size={17} />
          返回任务
        </a>
        <h1>{task?.title || "任务详情"}</h1>
        {task && (
          <p>
            {categoryNames[task.category]}{" "}
            <span className="heading-time">
              {formatTime(task.created_at, settings.timezone)}
            </span>
          </p>
        )}
      </header>
      <ErrorMessage error={data.error} />
      {task ? (
        <div className="task-detail">
          <section className="task-summary">
            <div className="task-summary-heading">
              <span className={`state-label state-${task.state}`}>
                {taskNames[task.state] || task.state}
              </span>
              <Progress task={task} />
              {(task.can_retry ??
                (isReview(task.state) && task.state !== "needs_review")) && (
                <Button
                  icon="refresh"
                  busy={action.busy}
                  onClick={() =>
                    void action.run(
                      () =>
                        api(`/tasks/${encodeURIComponent(id)}/retry`, {
                          method: "POST",
                        }),
                      data.reload,
                    )
                  }
                >
                  继续处理
                </Button>
              )}
              {showRebind && (
                <Button
                  kind="quiet"
                  icon="refresh"
                  busy={rebindAction.busy}
                  onClick={() =>
                    void rebindAction.run(
                      () =>
                        api(`/tasks/${encodeURIComponent(id)}/rebind`, {
                          method: "POST",
                        }),
                      data.reload,
                    )
                  }
                >
                  核对并更新挂载绑定
                </Button>
              )}
            </div>
            {task.message && (
              <Message tone={taskNeedsReview(task) ? "warning" : "info"}>
                {task.message}
              </Message>
            )}
            <ErrorMessage error={action.error || rebindAction.error} />
            {task.task_dir && !files.length && (
              <p className="task-location">
                <Icon name="folder" size={18} />
                <span className="path">{task.task_dir}</span>
              </p>
            )}
          </section>
          {task.state === "needs_review" && task.plan && (
            <ReviewFiles
              key={`${task.id}:${task.plan.revision || ""}`}
              task={task}
              reload={data.reload}
            />
          )}
          {files.length > 0 && (
            <section className="task-section">
              <h3>已归档文件</h3>
              <ul className="archived-files">
                {files.map((file, index) => (
                  <li key={`${file.target}-${index}`}>
                    <Icon
                      name={file.kind === "subtitle" ? "subtitle" : "film"}
                      size={20}
                    />
                    <div>
                      <strong>{filename(file.target)}</strong>
                      <p className="path">{file.target}</p>
                    </div>
                    {settings.openlist_url && (
                      <a
                        className="button button-quiet"
                        href={`${settings.openlist_url.replace(/\/$/, "")}${file.target.split("/").slice(0, -1).map(encodeURIComponent).join("/")}`}
                        target="_blank"
                        rel="noreferrer"
                      >
                        打开目录
                      </a>
                    )}
                  </li>
                ))}
              </ul>
            </section>
          )}
          {task.state === "completed" && (
            <Subtitles
              task={task}
              settings={settings}
              onTaskUpdated={data.reload}
            />
          )}
          {Boolean(task.plan?.warnings?.length) && (
            <div className="task-warnings">
              {task.plan?.warnings?.map((warning) => (
                <Message tone="warning" key={warning}>
                  {warning}
                </Message>
              ))}
            </div>
          )}
          <TaskTools task={task} reload={data.reload} />
          <details className="task-records">
            <summary>查看整理与操作记录</summary>
            {task.events?.length ? (
              <ol className="event-list">
                {task.events.map((event, index) => (
                  <li key={`${event.at}-${index}`}>
                    <time>{formatTime(event.at, settings.timezone)}</time>
                    <p>{event.message || event.code}</p>
                  </li>
                ))}
              </ol>
            ) : (
              <p className="muted">暂无额外记录。</p>
            )}
            {!files.length && task.plan?.moves?.length ? (
              <>
                <h4>计划存放位置</h4>
                <FileMoves items={task.plan.moves} />
              </>
            ) : null}
            {task.retained?.length || task.plan?.retained?.length ? (
              <>
                <h4>保留项</h4>
                <ul className="compact-files">
                  {(task.retained || task.plan?.retained || []).map((item) => (
                    <li key={item.path}>
                      <span className="path">{item.path}</span>
                      <small>{item.reason}</small>
                    </li>
                  ))}
                </ul>
              </>
            ) : null}
            {Boolean(task.deleted?.length) && (
              <>
                <h4>已清理</h4>
                <ul className="compact-files">
                  {task.deleted?.map((path) => (
                    <li className="path" key={path}>
                      {path}
                    </li>
                  ))}
                </ul>
              </>
            )}
            {Boolean(task.operations?.length) && (
              <details>
                <summary>文件操作日志</summary>
                <ul className="compact-files">
                  {task.operations?.map((operation, index) => (
                    <li key={index}>
                      <small>
                        {operation.action} {operation.state || operation.status}
                      </small>
                      <span className="path">{operation.source}</span>
                      {operation.target && (
                        <span className="path">{operation.target}</span>
                      )}
                    </li>
                  ))}
                </ul>
              </details>
            )}
          </details>
        </div>
      ) : (
        !data.error && (
          <div className="loading">
            <span className="spinner" />
            正在读取任务…
          </div>
        )
      )}
    </>
  );
}

export function Tasks({
  id,
  settings,
  active,
}: {
  id?: string;
  settings: Settings;
  active: boolean;
}) {
  const [filter, setFilter] = useState("active");
  const [hidden, setHidden] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const data = useData<{ items: Task[] }>(
    `/tasks${hidden ? "?include_hidden=true" : ""}`,
    { active: active && !id, interval: 3000 },
  );
  if (id) return <TaskDetail key={id} id={id} settings={settings} />;
  const all = data.value?.items || [];
  const filtered = all.filter(
    (task) =>
      (filter === "all" ||
        (filter === "active" &&
          !isTerminal(task.state) &&
          !taskNeedsReview(task)) ||
        (filter === "review" && taskNeedsReview(task)) ||
        (filter === "completed" &&
          ["completed", "skipped"].includes(task.state) &&
          task.cleanup_status !== "failed")) &&
      (!query || task.title.toLowerCase().includes(query.toLowerCase())),
  );
  const items = filtered.slice(page * 30, (page + 1) * 30);
  return (
    <>
      <header className="page-heading">
        <h1>任务</h1>
        <p>查看下载进度，整理完成后直接看到文件位置。</p>
      </header>
      <div className="tasks-toolbar">
        <div className="task-filters">
          {[
            {
              id: "active",
              label: "进行中",
              count: all.filter(
                (task) => !isTerminal(task.state) && !taskNeedsReview(task),
              ).length,
            },
            {
              id: "review",
              label: "需要处理",
              count: all.filter((task) => taskNeedsReview(task)).length,
            },
            { id: "completed", label: "已完成" },
            { id: "all", label: "全部" },
          ].map((item) => (
            <button
              type="button"
              key={item.id}
              className={filter === item.id ? "selected" : ""}
              onClick={() => {
                setFilter(item.id);
                setPage(0);
              }}
            >
              {item.label}
              {item.count ? <span>{item.count}</span> : null}
            </button>
          ))}
        </div>
        <label className="task-search">
          <span className="sr-only">搜索任务</span>
          <Icon name="search" size={17} />
          <input
            type="search"
            value={query}
            placeholder="搜索任务"
            onChange={(event) => {
              setQuery(event.target.value);
              setPage(0);
            }}
          />
        </label>
      </div>
      <ErrorMessage error={data.error} />
      {items.length ? (
        <ul className="task-list">
          {items.map((task) => {
            const subtitleStatus = taskSubtitleStatus(task);
            return (
              <li key={task.id}>
                <a href={`#tasks/${encodeURIComponent(task.id)}`}>
                  <div
                    className={`task-file-icon ${task.state === "completed" ? "finished" : ""}`}
                  >
                    <Icon
                      name={task.state === "completed" ? "check" : "film"}
                      size={22}
                    />
                  </div>
                  <div className="task-list-copy">
                    <h3>{task.title}</h3>
                    <p>
                      {categoryNames[task.category]}
                      <span>
                        {formatTime(task.updated_at, settings.timezone)}
                      </span>
                    </p>
                    {task.message && <small>{task.message}</small>}
                  </div>
                  <div className="task-list-state">
                    <div className="task-state-labels">
                      <span className={`state-label state-${task.state}`}>
                        {taskNames[task.state] || task.state}
                      </span>
                      {subtitleStatus && (
                        <span className={`state-label state-${subtitleStatus}`}>
                          {taskSubtitleNames[subtitleStatus] || subtitleStatus}
                        </span>
                      )}
                    </div>
                    <Progress task={task} />
                  </div>
                  <Icon name="chevron" size={16} />
                </a>
              </li>
            );
          })}
        </ul>
      ) : data.value ? (
        <Empty
          icon="tasks"
          title={
            filter === "review"
              ? "目前没有需要处理的任务"
              : filter === "completed"
                ? "还没有已完成的任务"
                : "这里会显示你的下载"
          }
        >
          {filter === "review"
            ? "正常下载会自动整理，遇到文件对应不明时再来处理。"
            : "从资源或追更中收下一条磁力，下载与整理进度会显示在这里。"}
        </Empty>
      ) : (
        <div className="loading">
          <span className="spinner" />
          正在读取任务…
        </div>
      )}
      {filtered.length > 30 && (
        <div className="pager">
          <Button
            disabled={!page}
            onClick={() => setPage((prior) => prior - 1)}
          >
            上一页
          </Button>
          <span>第 {page + 1} 页</span>
          <Button
            disabled={(page + 1) * 30 >= filtered.length}
            onClick={() => setPage((prior) => prior + 1)}
          >
            下一页
          </Button>
        </div>
      )}
      <label className="check-label hidden-toggle">
        <input
          type="checkbox"
          checked={hidden}
          onChange={(event) => setHidden(event.target.checked)}
        />
        显示已隐藏的记录
      </label>
    </>
  );
}
