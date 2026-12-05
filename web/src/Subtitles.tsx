import { useState } from "react";
import { api, ApiError, downloadFile } from "./api";
import { useAction, useData } from "./hooks";
import { Icon } from "./icons";
import { jobSubtitleState, languages, taskSubtitleNames } from "./types";
import type { Settings, SubtitleJob, SubtitleList, Task } from "./types";
import { Button, ErrorMessage, filename, Message } from "./ui";

const subtitleNames: Record<string, string> = {
  ...taskSubtitleNames,
  staging: "正在准备暂存",
  uploading: "正在上传",
  staged: "已上传待保存",
  publishing: "正在保存到视频旁",
  upload_unknown: "正在确认上传",
  publish_unknown: "正在确认保存",
  uploaded_unverified: "上传待核对",
};
async function encodedFile(file: File) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 4096)
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 4096));
  return { name: file.name, content_b64: btoa(binary) };
}

function isConnectionChanged(error: unknown) {
  return (
    error instanceof ApiError &&
    ["CONNECTION_CHANGED", "cloud_connection_changed"].includes(error.code)
  );
}

function VideoSubtitles({
  taskId,
  path,
  job,
  language,
  reload,
  onRebind,
}: {
  taskId: string;
  path: string;
  job?: SubtitleJob;
  language: string;
  reload: () => void;
  onRebind?: () => void;
}) {
  const [selected, setSelected] = useState("");
  const [feedback, setFeedback] = useState("");
  const action = useAction();
  const candidates = job?.candidates || [];
  const isExisting = job?.state === "saved" || job?.state === "existing";
  const isUncertain = Boolean(
    job &&
      ["upload_unknown", "publish_unknown", "uploaded_unverified"].includes(
        job.state,
      ),
  );
  const isInFlight = Boolean(
    job &&
      ["queued", "searching", "staging", "uploading", "publishing"].includes(
        job.state,
      ),
  );
  const isStaged = job?.state === "staged";
  const targetPath = job?.target;
  async function upload(file?: File) {
    if (!file) return;
    if (!/\.(srt|ass|vtt)$/i.test(file.name) || !file.size) {
      action.setError(new Error("请选择非空的 SRT、ASS 或 VTT 字幕文件。"));
      return;
    }
    if (file.size > 1024 * 1024) {
      action.setError(new Error("字幕文件不能超过 1 MiB。"));
      return;
    }
    await action.run(
      async () => {
        let current = job;
        if (!current || current.state === "idle") {
          const result = await api<SubtitleList>(
            `/tasks/${encodeURIComponent(taskId)}/subtitles/search`,
            {
              method: "POST",
              body: { video_path: path, language, local_only: true },
            },
          );
          current = result.items.find(
            (item) => item.video_path === path && item.language === language,
          );
        }
        if (!current) throw new Error("尚未建立字幕记录，请重试。");
        return api(
          `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(current.id)}/apply`,
          { method: "POST", body: { local_file: await encodedFile(file) } },
        );
      },
      () => {
        setFeedback("本机字幕已提交，正在保存到视频旁。");
        reload();
      },
    );
  }
  function apply() {
    if (!job || !selected) return;
    void action.run(
      () =>
        api(
          `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/apply`,
          { method: "POST", body: { candidate_id: selected } },
        ),
      () => {
        setFeedback("字幕已提交，正在保存到视频旁。");
        reload();
      },
    );
  }
  function applyStaged() {
    if (!job) return;
    void action.run(
      () =>
        api(
          `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/apply`,
          { method: "POST", body: {} },
        ),
      () => {
        setFeedback("字幕已保存。");
        reload();
      },
    );
  }
  function check() {
    if (!job) return;
    void action.run(
      () =>
        api(
          `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/check`,
          { method: "POST" },
        ),
      reload,
    );
  }
  function resetUpload() {
    if (!job) return;
    void action.run(
      () =>
        api(
          `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/reset`,
          { method: "POST" },
        ),
      () => {
        setSelected("");
        setFeedback("已重置未完成的上传记录，可以重新选择或上传本机字幕。");
        reload();
      },
    );
  }
  const canReset = Boolean(job && (job.can_reset || isUncertain));
  const effectiveState = job ? jobSubtitleState(job) : undefined;
  return (
    <div className="video-subtitles">
      <div className="video-subtitle-heading">
        <Icon name="film" size={18} />
        <h4>{filename(path)}</h4>
        {job && effectiveState && (
          <span className={`state-label state-${effectiveState}`}>
            {subtitleNames[effectiveState] || effectiveState}
          </span>
        )}
      </div>
      {job?.message && (
        <Message
          tone={
            [
              "failed",
              "needs_review",
              "upload_unknown",
              "publish_unknown",
              "uploaded_unverified",
            ].includes(job.state)
              ? "warning"
              : "info"
          }
        >
          {job.message}
        </Message>
      )}
      {targetPath && <p className="path subtitle-target">{targetPath}</p>}
      {isUncertain && (
        <div className="subtitle-actions">
          <Button icon="refresh" busy={action.busy} onClick={check}>
            确认上次上传
          </Button>
          {job?.can_download && !candidates.length && (
            <Button
              busy={action.busy}
              disabled={action.busy}
              onClick={() =>
                void action.run(() =>
                  downloadFile(
                    `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/download`,
                    {},
                    `${filename(path).replace(/\.[^.]+$/, "")}.${language}.srt`,
                  ),
                )
              }
            >
              下载到本机
            </Button>
          )}
          {canReset && (
            <Button kind="quiet" busy={action.busy} onClick={resetUpload}>
              重置上次上传
            </Button>
          )}
        </div>
      )}
      {isStaged && (
        <div className="subtitle-actions">
          <Button kind="primary" busy={action.busy} onClick={applyStaged}>
            继续保存到视频旁
          </Button>
          {job?.can_download && (
            <Button
              busy={action.busy}
              disabled={action.busy}
              onClick={() =>
                void action.run(() =>
                  downloadFile(
                    `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job.id)}/download`,
                    {},
                    `${filename(path).replace(/\.[^.]+$/, "")}.${language}.srt`,
                  ),
                )
              }
            >
              下载到本机
            </Button>
          )}
          {canReset && (
            <Button kind="quiet" busy={action.busy} onClick={resetUpload}>
              放弃并重选
            </Button>
          )}
        </div>
      )}
      {candidates.length > 0 && !isExisting && !isStaged && (
        <>
          <fieldset className="subtitle-candidates">
            <legend className="sr-only">为{filename(path)}选择字幕</legend>
            {candidates.map((candidate) => (
              <label
                key={candidate.id}
                className={selected === candidate.id ? "selected" : ""}
              >
                <input
                  type="radio"
                  name={`subtitle-${job?.id}`}
                  value={candidate.id}
                  disabled={action.busy || isUncertain || isInFlight}
                  checked={selected === candidate.id}
                  onChange={() => setSelected(candidate.id)}
                />
                <div>
                  <strong translate="no">{candidate.title}</strong>
                  {candidate.source_note && (
                    <p translate="no">{candidate.source_note}</p>
                  )}
                  <div className="subtitle-meta">
                    <span>
                      下载{" "}
                      {candidate.downloads == null
                        ? "未提供"
                        : candidate.downloads.toLocaleString("zh-CN")}
                    </span>
                    {candidate.likes != null && (
                      <span>赞 {candidate.likes}</span>
                    )}
                    {candidate.dislikes != null && (
                      <span>踩 {candidate.dislikes}</span>
                    )}
                    {candidate.ratings?.includes("like") &&
                      candidate.likes == null && <span>有赞</span>}
                    {candidate.ratings?.includes("dislike") &&
                      candidate.dislikes == null && <span>有踩</span>}
                    {candidate.match && (
                      <span
                        className={
                          candidate.match === "剪辑版本需核对"
                            ? "attention-text"
                            : undefined
                        }
                      >
                        {candidate.match}
                      </span>
                    )}
                  </div>
                </div>
              </label>
            ))}
          </fieldset>
          <div className="subtitle-actions">
            <Button
              kind="primary"
              busy={action.busy}
              disabled={!selected || isUncertain || isInFlight}
              onClick={apply}
            >
              下载并保存字幕
            </Button>
            <Button
              busy={action.busy}
              disabled={!selected || action.busy}
              onClick={() =>
                void action.run(() =>
                  downloadFile(
                    `/tasks/${encodeURIComponent(taskId)}/subtitles/${encodeURIComponent(job!.id)}/download`,
                    { candidate_id: selected },
                    `${filename(path).replace(/\.[^.]+$/, "")}.${language}.srt`,
                  ),
                )
              }
            >
              下载到本机
            </Button>
          </div>
        </>
      )}
      {!isExisting && !isUncertain && !isStaged && (
        <label className="local-subtitle">
          从本机上传字幕
          <input
            type="file"
            accept=".srt,.ass,.vtt"
            disabled={action.busy || isInFlight}
            onChange={(event) => {
              void upload(event.target.files?.[0]);
              event.target.value = "";
            }}
          />
        </label>
      )}
      <ErrorMessage error={action.error} />
      {isConnectionChanged(action.error) && onRebind && (
        <div className="subtitle-actions">
          <Button
            icon="refresh"
            kind="quiet"
            busy={action.busy}
            onClick={onRebind}
          >
            核对并更新挂载绑定
          </Button>
        </div>
      )}
      {feedback && <Message tone="success">{feedback}</Message>}
    </div>
  );
}

export function Subtitles({
  task,
  settings,
  onTaskUpdated,
}: {
  task: Task;
  settings: Settings;
  onTaskUpdated?: () => void;
}) {
  const [language, setLanguage] = useState(
    settings.subtitle_language || "zh-CN",
  );
  const [query, setQuery] = useState("");
  const subtitles = useData<SubtitleList>(
    `/tasks/${encodeURIComponent(task.id)}/subtitles?language=${encodeURIComponent(language)}`,
    { interval: 4000 },
  );
  const action = useAction();
  const videos = (task.files || []).filter((file) => file.kind === "video");
  function rebindTask() {
    void action.run(
      () =>
        api(`/tasks/${encodeURIComponent(task.id)}/rebind`, {
          method: "POST",
        }),
      () => {
        subtitles.reload();
        onTaskUpdated?.();
      },
    );
  }
  function search() {
    void action.run(
      () =>
        api<SubtitleList>(
          `/tasks/${encodeURIComponent(task.id)}/subtitles/search`,
          {
            method: "POST",
            body: { language, query: query.trim() || undefined },
          },
        ),
      (result) => {
        subtitles.setValue(result);
        subtitles.reload();
      },
    );
  }
  return (
    <section className="task-section" aria-label="字幕">
      <div className="task-section-heading">
        <h3>字幕</h3>
        <div className="subtitle-language">
          <label>
            <span className="sr-only">字幕语言</span>
            <select
              value={language}
              onChange={(event) => setLanguage(event.target.value)}
            >
              {Object.entries(languages).map(([value, name]) => (
                <option key={value} value={value}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <Button icon="search" busy={action.busy} onClick={search}>
            查找字幕
          </Button>
        </div>
      </div>
      <p className="muted">
        为这笔下载的视频补字幕，保存时保留视频文件名与版本标签。
      </p>
      <details className="subtitle-query">
        <summary>自定义字幕搜索词</summary>
        <label>
          搜索词
          <input
            value={query}
            maxLength={150}
            placeholder="默认使用作品或番号"
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
      </details>
      <ErrorMessage error={action.error || subtitles.error} />
      {(isConnectionChanged(action.error) ||
        isConnectionChanged(subtitles.error)) && (
        <div className="subtitle-actions">
          <Button
            icon="refresh"
            kind="quiet"
            busy={action.busy}
            onClick={rebindTask}
          >
            核对并更新挂载绑定
          </Button>
        </div>
      )}
      {videos.length ? (
        videos.map((video) => (
          <VideoSubtitles
            key={`${video.target}:${language}`}
            taskId={task.id}
            path={video.target}
            language={language}
            job={subtitles.value?.items.find(
              (item) =>
                item.video_path === video.target && item.language === language,
            )}
            reload={subtitles.reload}
            onRebind={rebindTask}
          />
        ))
      ) : (
        <p className="muted">尚无已归档的视频。</p>
      )}
    </section>
  );
}
