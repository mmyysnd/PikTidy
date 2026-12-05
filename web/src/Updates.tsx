import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";
import { api, ApiError } from "./api";
import { sourceKey } from "./Download";
import { useAction, useData } from "./hooks";
import { Icon } from "./icons";
import { ResourceRow } from "./Resources";
import { metaTubeProviders, providerNames, taskNames } from "./types";
import type {
  CheckSummary,
  Health,
  SearchItem,
  Settings,
  Source,
  Subscription,
  SubscriptionCheckResult,
  Update,
} from "./types";
import { Button, Dialog, Empty, ErrorMessage, formatTime, Message } from "./ui";

type SubscriptionPage = {
  items: Subscription[];
  health: Health[];
  automatic?: boolean;
};
type BatchSearchState = {
  active: boolean;
  scopeLabel?: string;
  current: number;
  total: number;
  currentTitle: string;
  searched: number;
  withResults: number;
  newlyFound: number;
  failed: number;
  skipped: number;
  stopped?: boolean;
  error?: string;
};
const filterLabels: Record<string, string> = {
  pending: "待选择",
  ready: "有资源可选",
  waiting_candidates: "暂未找到",
  queued: "已下单",
  archived: "已归档",
  owned: "已拥有",
  ignored: "已忽略",
  "": "全部历史",
};
const exclusionNames: Record<string, string> = {
  trailer: "预告",
  collection: "合集",
  vr: "VR",
  remaster: "重制",
};
const updateNames: Record<string, string> = {
  waiting_candidates: "暂未找到",
  ready: "有资源可选",
  queued: "已开始下载",
  archived: "已归档",
  ignored: "已忽略",
  owned: "已拥有",
};

function describeUpdateStatus(
  item: Update,
  isSearching: boolean,
): { label: string; className: string; detail: string } {
  if (isSearching) {
    return {
      label: "正在找资源",
      className: "state-searching",
      detail: "正在找磁力…",
    };
  }
  if (item.state !== "waiting_candidates") {
    const label = updateNames[item.state] || item.state;
    return { label, className: `state-${item.state}`, detail: label };
  }
  const failedProviders = (item.search_providers || []).filter(
    (provider) => !["ok", "cached"].includes(provider.status),
  );
  const failedNames = failedProviders
    .map((provider) => provider.name || providerNames[provider.id] || provider.id)
    .filter(Boolean);
  if (item.search_code === "SEARCH_SOURCE_REQUIRED") {
    return {
      label: "未启搜索源",
      className: "state-failed",
      detail: "未启用磁力搜索源",
    };
  }
  if (item.search_code === "EPISODE_UNNUMBERED") {
    return {
      label: "需填搜索词",
      className: "state-partial",
      detail: "缺少集号，需手动填词",
    };
  }
  if (item.search_code === "PROVIDERS_FAILED") {
    const onlyRateLimited = failedProviders.length
      ? failedProviders.every((provider) => provider.status === "rate_limited")
      : Boolean(item.search_message?.includes("限流")) &&
        !item.search_message?.includes("不可用") &&
        !item.search_message?.includes("超时");
    const label = onlyRateLimited ? "来源限流" : "来源受阻";
    return {
      label,
      className: "state-failed",
      detail: failedNames.length ? `${label}（${failedNames.join("、")}）` : label,
    };
  }
  const hasSearched =
    item.last_search_at != null ||
    Boolean(item.search_message) ||
    Boolean(item.search_providers?.length);
  if (hasSearched) {
    return {
      label: "暂未找到",
      className: "state-not_found",
      detail: failedNames.length
        ? `暂未找到（${failedNames.join("、")} 异常）`
        : "暂未找到资源",
    };
  }
  return {
    label: "等待搜索",
    className: "state-idle",
    detail: "等待自动搜索",
  };
}

function ruleName(rule: Subscription) {
  return rule.title || rule.source_title || rule.source_id;
}

function ruleStatus(rule: Subscription, health?: Health) {
  if (rule.checking) return "正在检查";
  if (rule.paused) return "已暂停";
  if (health?.status === "blocked") return "来源受阻";
  if (rule.last_check?.status === "failed") return "检查失败";
  if (rule.last_check?.status === "ok" || rule.last_success_at) return "已检查";
  return "还未检查";
}

function CheckResults({ result }: { result: CheckSummary }) {
  const tone = result.failed
    ? result.checked
      ? "warning"
      : "error"
    : result.checked
      ? "success"
      : "info";
  const title = result.failed
    ? result.checked
      ? `检查完成：${result.checked} 条成功，${result.failed} 条失败`
      : `本次检查未成功：${result.failed} 条订阅读取失败`
    : result.checked
      ? `已检查 ${result.checked} 条订阅，新增 ${result.added} 条发行`
      : "没有需要检查的订阅";
  return (
    <section className="check-results" aria-label="本次检查结果">
      <Message tone={tone}>
        <strong>{title}</strong>
        {result.added > 0 && <p>新增发行已安排寻找磁力。</p>}
        {result.skipped > 0 && (
          <p>{result.skipped} 条订阅已暂停或正在检查，已跳过。</p>
        )}
        {!result.items.length && <p>先添加订阅，再检查发行。</p>}
      </Message>
      {Boolean(result.items.length) && (
        <ul className="check-result-list">
          {result.items.map((item) => (
            <li
              key={item.subscription_id}
              className={`check-result-${item.status}`}
            >
              <div className="check-result-heading">
                <strong>{item.title}</strong>
                <span>{providerNames[item.provider] || item.provider}</span>
                <span className="check-result-state">
                  {item.status === "ok"
                    ? "检查成功"
                    : item.status === "failed"
                      ? "检查失败"
                      : item.status === "paused"
                        ? "已暂停，跳过"
                        : "正在检查，跳过"}
                </span>
              </div>
              <p>
                {item.status === "ok"
                  ? `读取 ${item.seen ?? 0} 条发行，新增 ${item.added ?? 0} 条。`
                  : item.message ||
                    (item.status === "paused"
                      ? "恢复订阅后会继续自动检查。"
                      : "当前检查完成后会更新结果。")}
              </p>
              {item.status === "ok" && Boolean(item.message) && (
                <p className="muted">{item.message}</p>
              )}
              {item.status === "ok" && Boolean(item.filtered) && (
                <p>按订阅的起始日期和类型偏好过滤了 {item.filtered} 条。</p>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function SubscriptionEditor({
  initial,
  kind = "actor",
  timezone = "Asia/Shanghai",
  saved,
  close,
}: {
  initial?: Subscription;
  kind?: "actor" | "series";
  timezone?: string;
  saved: (value?: Subscription) => void;
  close: () => void;
}) {
function splitTerms(value: string) {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const part of value.split(/[\r\n,，;；、]+/)) {
    const item = part.trim();
    if (!item) continue;
    const key = item.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      out.push(item);
    }
  }
  return out;
}

  const sourceInputId = useId();
  const [type, setType] = useState(initial?.kind || kind);
  const [provider, setProvider] = useState<Subscription["provider"]>(
    initial?.provider || (kind === "actor" ? "r18dev" : "tvmaze"),
  );
  const [source, setSource] = useState(
    (initial?.source_ids?.length
      ? initial.source_ids.join(", ")
      : initial?.source_id) || "",
  );
  const [aliases, setAliases] = useState(
    (initial?.search_aliases?.length
      ? initial.search_aliases.join(", ")
      : "") || "",
  );
  const [mtProviders, setMtProviders] = useState<string[]>(
    initial?.metatube_providers?.length
      ? initial.metatube_providers
      : ["FANZA", "AVBASE"],
  );
  const [title, setTitle] = useState(initial?.title || "");
  const [date, setDate] = useState(
    (initial ? initial.start_date || "" : undefined) ??
      new Date().toLocaleDateString("en-CA", {
        timeZone: timezone || "Asia/Shanghai",
      }),
  );
  const [seasonText, setSeasonText] = useState(
    String(initial?.start_season ?? 1),
  );
  const [episodeText, setEpisodeText] = useState(
    String(initial?.start_episode ?? 1),
  );
  const [specials, setSpecials] = useState(initial?.include_specials || false);
  const [exclude, setExclude] = useState(
    initial?.exclude || Object.keys(exclusionNames),
  );
  const [intervalText, setIntervalText] = useState(
    String(initial?.interval_minutes || 360),
  );
  const action = useAction();
  function parseIntRange(
    raw: string,
    min: number,
    max: number,
    label: string,
  ): number | null {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) {
      action.setError(new Error(`${label}请填写 ${min} 到 ${max} 的整数。`));
      return null;
    }
    const num = Number(trimmed);
    if (!Number.isInteger(num) || num < min || num > max) {
      action.setError(new Error(`${label}请填写 ${min} 到 ${max} 的整数。`));
      return null;
    }
    return num;
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    const interval = parseIntRange(intervalText, 30, 10080, "检查间隔");
    if (interval === null) return;
    let season = 1;
    let episode = 1;
    if (type === "series") {
      if (provider !== "bangumi") {
        const parsedSeason = parseIntRange(seasonText, 0, 999, "起始季");
        if (parsedSeason === null) return;
        season = parsedSeason;
      }
      const parsedEpisode = parseIntRange(episodeText, 1, 999, "起始集");
      if (parsedEpisode === null) return;
      episode = parsedEpisode;
    }
    const rawIds = splitTerms(source);
    if (!rawIds.length) {
      action.setError(
        new Error(
          type === "actor"
            ? "请填写至少一个演员姓名。"
            : "请填写至少一个剧集 ID 或详情链接。",
        ),
      );
      return;
    }
    const ids =
      type === "series"
        ? Array.from(
            new Set(
              rawIds.map(
                (part) => /\/(?:shows|subject)\/(\d+)/.exec(part)?.[1] || part,
              ),
            ),
          )
        : rawIds;
    const searchAliases = type === "series" ? splitTerms(aliases) : [];
    const body = {
      kind: type,
      provider,
      source_id: ids.join(", "),
      source_ids: ids,
      search_aliases: searchAliases,
      ...(provider === "metatube" ? { metatube_providers: mtProviders } : {}),
      title: title.trim(),
      interval_minutes: interval,
      exclude,
      ...(type === "actor"
        ? {
            start_date: date || null,
            start_season: null,
            start_episode: null,
            include_specials: false,
          }
        : {
            start_date: null,
            start_season: provider === "bangumi" ? 1 : season,
            start_episode: episode,
            include_specials: specials,
          }),
    };
    void action.run(
      () =>
        api<Subscription>(
          initial
            ? `/subscriptions/${encodeURIComponent(initial.id)}`
            : "/subscriptions",
          { method: initial ? "PATCH" : "POST", body },
        ),
      (result) => {
        saved(result);
        close();
      },
    );
  }
  return (
    <Dialog title={initial ? "编辑订阅" : "添加订阅"} close={close}>
      <form className="subscription-form" onSubmit={submit} noValidate>
        <div className="segmented">
          <button
            type="button"
            className={type === "actor" ? "selected" : ""}
            onClick={() => {
              setType("actor");
              setProvider("r18dev");
              setSource("");
              setAliases("");
            }}
          >
            演员新作
          </button>
          <button
            type="button"
            className={type === "series" ? "selected" : ""}
            onClick={() => {
              setType("series");
              setProvider("tvmaze");
              setSource("");
              setAliases("");
            }}
          >
            剧集更新
          </button>
        </div>
        <div className="form-grid">
          <label className="full">
            来源
            <select
              value={provider}
              onChange={(event) => {
                setProvider(event.target.value as Subscription["provider"]);
              }}
            >
              {type === "actor" ? (
                <>
                  <option value="r18dev">R18.dev 周更片库</option>
                  <option value="metatube">MetaTube</option>
                </>
              ) : (
                <>
                  <option value="tvmaze">TVmaze</option>
                  <option value="bangumi">Bangumi 动漫</option>
                </>
              )}
            </select>
          </label>
          <p className="field-note full subscription-source-note">
            这条订阅从 {providerNames[provider]}{" "}
            读取发行，再通过已启用的磁力来源寻找资源。
          </p>
          <div className="full">
            <label htmlFor={sourceInputId}>
              {type === "actor" ? "演员姓名" : "剧集 ID 或详情链接"}
            </label>
            <textarea
              id={sourceInputId}
              required
              rows={2}
              value={source}
              maxLength={600}
              placeholder={
                type === "actor"
                  ? "输入演员姓名（可写日文名、中文名或英文名，多个用逗号/换行分隔）"
                  : provider === "tvmaze"
                    ? "TVmaze ID 或 tvmaze.com/shows/...（多个用逗号/换行分隔）"
                    : "Bangumi ID 或 bgm.tv/subject/...（多个用逗号/换行分隔）"
              }
              onChange={(event) => setSource(event.target.value)}
            />
          </div>
          {provider === "r18dev" && (
            <p className="field-note full">
              可填写多个姓名或 R18.dev 演员 ID（逗号、顿号或换行分隔），只要其中至少一项收录就会合并片库；首次使用会自动同步片库。
            </p>
          )}
          {provider === "metatube" && (
            <>
              <p className="field-note full">
                可填写多个姓名或艺名（逗号、顿号或换行分隔）；使用自己部署的 MetaTube 服务多源检索演员新作。
                <a href="#settings/sources" onClick={close}>
                  配置 MetaTube
                </a>
              </p>
              <div className="full metatube-sources">
                <h4>
                  MetaTube 子来源<span className="optional">可多选</span>
                </h4>
                <div className="check-wrap metatube-check-grid">
                  {metaTubeProviders.map((item) => (
                    <label
                      className="check-label"
                      key={item.id}
                      title={item.hint}
                    >
                      <input
                        type="checkbox"
                        checked={mtProviders.includes(item.id)}
                        onChange={(event) =>
                          setMtProviders((prior) =>
                            event.target.checked
                              ? [...prior, item.id]
                              : prior.filter((name) => name !== item.id),
                          )
                        }
                      />
                      <div>
                        {item.label}
                        <small>{item.cost}</small>
                      </div>
                    </label>
                  ))}
                </div>
                <p className="field-note">
                  AVBASE 自带演员与发售日、开销最低；MGS / SOD / JavBus 等列表不带主演字段，需逐部拉详情核对，请按需勾选（同番号会自动合并去重）。
                </p>
              </div>
            </>
          )}
          {provider === "tvmaze" && (
            <p className="field-note full">
              可填写多个 TVmaze 编号或链接（逗号、顿号或换行分隔），同时追踪关联剧集；下方起始季/集会对所有已填剧集统一生效。
            </p>
          )}
          {provider === "bangumi" && (
            <p className="field-note full">
              可填写多个 Bangumi 条目编号或链接（逗号、顿号或换行分隔），同时追踪多季；每个条目内正片按第 1 季收集，下方起始集会对所有已填条目统一生效（各季起始集不同时建议分开订阅）。
            </p>
          )}
          {type === "series" && (
            <>
              <label className="full">
                搜索别名<span className="optional">可选</span>
                <input
                  value={aliases}
                  maxLength={400}
                  placeholder="可选：填写中/日/英剧集译名（多个用逗号分隔）"
                  onChange={(event) => setAliases(event.target.value)}
                />
              </label>
              <p className="field-note full">
                用于在搜索磁力和结果匹配时补充剧集译名对照（不会用来替代上方剧集编号去查发行来源）。
              </p>
            </>
          )}
          {type === "actor" ? (
            <label className="full">
              从哪天开始
              <input
                type="date"
                value={date}
                onChange={(event) => setDate(event.target.value)}
              />
            </label>
          ) : (
            <>
              <label>
                起始季
                <input
                  type="number"
                  min={0}
                  max={999}
                  disabled={provider === "bangumi"}
                  value={provider === "bangumi" ? "1" : seasonText}
                  onChange={(event) => setSeasonText(event.target.value)}
                />
              </label>
              <label>
                起始集
                <input
                  type="number"
                  min={1}
                  max={999}
                  value={episodeText}
                  onChange={(event) => setEpisodeText(event.target.value)}
                />
              </label>
              <label className="check-label full">
                <input
                  type="checkbox"
                  checked={specials}
                  onChange={(event) => setSpecials(event.target.checked)}
                />
                包含番外与特典
              </label>
            </>
          )}
        </div>
        <details className="advanced" open={Boolean(initial)}>
          <summary>订阅偏好</summary>
          <div className="advanced-content form-grid">
            <label className="full">
              显示名称<span className="optional">可选</span>
              <input
                value={title}
                onChange={(event) => setTitle(event.target.value)}
                placeholder="使用来源名称"
              />
            </label>
            <label className="full">
              检查间隔（分钟）
              <input
                type="number"
                min={30}
                max={10080}
                value={intervalText}
                onChange={(event) => setIntervalText(event.target.value)}
              />
            </label>
            <div className="full">
              <h4>排除这些类型</h4>
              <div className="check-wrap">
                {Object.entries(exclusionNames).map(([value, name]) => (
                  <label className="check-label" key={value}>
                    <input
                      type="checkbox"
                      checked={exclude.includes(value)}
                      onChange={(event) =>
                        setExclude((prior) =>
                          event.target.checked
                            ? [...prior, value]
                            : prior.filter((item) => item !== value),
                        )
                      }
                    />
                    {name}
                  </label>
                ))}
              </div>
            </div>
          </div>
        </details>
        <ErrorMessage error={action.error} />
        <div className="form-actions">
          <Button kind="primary" type="submit" busy={action.busy}>
            保存订阅
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

function UpdateEntry({
  item,
  open,
  toggle,
  choose,
  quick,
  quickBusyKeys,
  batchBusy,
  changed,
  subscriptions,
}: {
  item: Update;
  open: boolean;
  toggle: () => void;
  choose: (source: Source, quick?: boolean) => void;
  quick: boolean;
  quickBusyKeys?: ReadonlySet<string>;
  batchBusy?: boolean;
  changed: () => void;
  subscriptions: Subscription[];
}) {
  const [editing, setEditing] = useState(false);
  const [searchingLocal, setSearchingLocal] = useState(false);
  const [query, setQuery] = useState(
    item.search_query || item.work.code || item.work.title,
  );
  const action = useAction();
  const isSearching = Boolean(item.searching || searchingLocal);
  const statusInfo = describeUpdateStatus(item, isSearching);
  const origins = item.source_subscriptions?.length
    ? item.source_subscriptions.map((origin) => {
        const current = subscriptions.find(
          (rule) => rule.id === origin.subscription_id,
        );
        const sameSource =
          current?.provider === origin.provider &&
          current?.source_id === origin.source_id;
        return {
          id: `${origin.subscription_id}:${origin.provider}:${origin.source_id}`,
          title: current && sameSource ? ruleName(current) : origin.title,
          provider: origin.provider,
          removed: Boolean(origin.removed || !current),
          detached: Boolean(origin.detached && current),
        };
      })
    : item.subscription_ids.map((id) => {
        const rule = subscriptions.find((value) => value.id === id);
        return {
          id,
          title: rule ? ruleName(rule) : "已删除的订阅",
          provider: rule?.provider,
          removed: !rule,
          detached: false,
        };
      });
  const orders =
    item.orders ||
    (item.task_id
      ? [
          {
            task_id: item.task_id,
            task_state: item.task_state || "queued",
            candidate_id: undefined,
          },
        ]
      : []);
  const effectiveOrders = orders.filter(
    (value) => !["failed", "skipped", "missing"].includes(value.task_state),
  );
  const failedOrderCount = orders.length - effectiveOrders.length;
  const groups = new Map<
    string,
    { candidate: SearchItem; ids: Set<string>; ordered?: string }
  >();
  function matchedOrder(candidate: SearchItem) {
    const hash = candidate.infohash?.toLowerCase();
    const usable = [...orders]
      .filter(
        (value) => !["failed", "skipped", "missing"].includes(value.task_state),
      )
      .reverse();
    return (
      usable.find((value) => value.candidate_id === candidate.id) ||
      (hash
        ? usable.find(
            (value) =>
              value.infohash?.toLowerCase() === hash &&
              (!value.provider_id || value.provider_id === candidate.provider_id),
          ) || usable.find((value) => value.infohash?.toLowerCase() === hash)
        : undefined)
    );
  }
  function rank(candidate: SearchItem) {
    return (
      (matchedOrder(candidate) ? 100 : 0) +
      (candidate.magnet_state === "ready" ? 20 : 0) +
      (!candidate.needs_review ? 10 : 0) +
      (candidate.downloads != null ? 2 : 0) +
      (candidate.seeders != null ? 1 : 0)
    );
  }
  for (const candidate of item.candidates) {
    const key = candidate.infohash
      ? `${candidate.provider_id}:${candidate.infohash.toLowerCase()}`
      : `id:${candidate.id}`;
    const prior = groups.get(key);
    const order = matchedOrder(candidate);
    if (!prior) {
      groups.set(key, {
        candidate,
        ids: new Set([candidate.id]),
        ordered: order?.task_id,
      });
    } else {
      prior.ids.add(candidate.id);
      if (rank(candidate) > rank(prior.candidate)) prior.candidate = candidate;
      prior.ordered ||= order?.task_id;
    }
  }
  const resources = [...groups.values()];
  const available = resources.filter((resource) => !resource.ordered);
  const displayedOrders = new Set(
    resources.flatMap((resource) =>
      resource.ordered ? [resource.ordered] : [],
    ),
  );
  const searchMessage =
    resources.length &&
    [
      "暂时没有找到资源，稍后会继续查找。",
      "暂时没有找到资源，稍后会继续查找",
    ].includes(item.search_message || "")
      ? "未找到新的版本，以下已有资源仍保留。"
      : item.search_message;
  function search(custom?: string) {
    setSearchingLocal(true);
    void action
      .run(
        () =>
          api(`/updates/${encodeURIComponent(item.id)}/search`, {
            method: "POST",
            body: custom === undefined ? {} : { query: custom },
          }),
        () => {
          setEditing(false);
          changed();
        },
      )
      .finally(() => setSearchingLocal(false));
  }
  function mark(state: string) {
    void action.run(
      () =>
        api(`/updates/${encodeURIComponent(item.id)}/ignore`, {
          method: "POST",
          body: { state },
        }),
      changed,
    );
  }
  return (
    <article className={`update-entry ${open ? "expanded" : ""}`}>
      <div className="update-summary">
        <button
          type="button"
          className="update-title"
          onClick={toggle}
          aria-expanded={open}
        >
          <Icon name="chevron" className={open ? "rotated" : ""} size={17} />
          <div>
            <h3>{item.title}</h3>
            <p>
              {item.work.code && (
                <span className="release-id">{item.work.code}</span>
              )}
              {item.work.season != null && item.work.episode != null && (
                <span className="release-id">
                  S{String(item.work.season).padStart(2, "0")}E
                  {String(item.work.episode).padStart(2, "0")}
                </span>
              )}
              <span>{item.release_date || "发行日期未知"}</span>
              {origins.map((origin) => (
                <span key={origin.id} className="update-origin">
                  {origin.provider
                    ? `${providerNames[origin.provider]} · `
                    : ""}
                  {origin.title}
                  {origin.removed
                    ? "（订阅已删除）"
                    : origin.detached
                      ? "（不再属于该订阅）"
                      : ""}
                </span>
              ))}
              {!origins.length && (
                <span className="update-origin">历史记录 · 发行来源未保存</span>
              )}
              <span>
                {effectiveOrders.length
                  ? `已下单 ${effectiveOrders.length} 个版本${available.length ? `，${available.length} 个版本可选` : ""}`
                  : isSearching
                    ? "正在找磁力…"
                    : resources.length
                      ? `${available.length} 个版本可选${failedOrderCount ? `（另有 ${failedOrderCount} 次失败/结束记录）` : ""}`
                      : `${statusInfo.detail}${failedOrderCount ? `（曾失败/结束 ${failedOrderCount} 次）` : ""}`}
              </span>
            </p>
          </div>
        </button>
        <span className={`state-label ${statusInfo.className}`}>
          {statusInfo.label}
        </span>
        <Button kind="quiet" disabled={action.busy} onClick={toggle}>
          {open ? "收起" : available.length ? "选择版本" : "查看"}
        </Button>
      </div>
      {open && (
        <div className="update-content">
          {searchMessage && <Message tone="warning">{searchMessage}</Message>}
          {resources.length ? (
            <ul className="resource-list">
              {resources.map(({ candidate, ordered }) => (
                <ResourceRow
                  key={candidate.id}
                  item={{ ...candidate, sources: [candidate.provider_id] }}
                  ordered={ordered}
                  quickBusy={quickBusyKeys?.has(
                    sourceKey({
                      candidate_id: candidate.id,
                      update_id: item.id,
                    }),
                  )}
                  choose={() =>
                    choose({
                      candidate_id: candidate.id,
                      update_id: item.id,
                      work: item.work,
                      title: candidate.title,
                    })
                  }
                  quick={
                    quick
                      ? () =>
                          choose(
                            {
                              candidate_id: candidate.id,
                              update_id: item.id,
                              work: item.work,
                              title: candidate.title,
                            },
                            true,
                          )
                      : undefined
                  }
                />
              ))}
            </ul>
          ) : (
            <p className="muted">
              {isSearching
                ? "后台正在找资源，找到后会显示在这里。"
                : item.search_code === "PROVIDERS_FAILED"
                  ? "本次磁力搜索来源均未正常返回，可稍后点击“重新找资源”。"
                  : item.state === "waiting_candidates" &&
                      item.last_search_at == null &&
                      !item.search_message &&
                      !item.search_providers?.length
                    ? "已加入自动搜索队列，稍后会自动查找磁力，也可以现在手动搜索。"
                    : "还没找到合适的磁力，可以换个搜索词试试。"}
            </p>
          )}
          {orders
            .filter((order) => !displayedOrders.has(order.task_id))
            .map((order) => (
              <a
                key={order.task_id}
                className="history-task"
                href={`#tasks/${encodeURIComponent(order.task_id)}`}
              >
                <Icon name="tasks" size={17} />
                {taskNames[order.task_state] || order.task_state}
                <span>查看任务</span>
              </a>
            ))}
          <div className="update-options">
            <Button
              icon="refresh"
              busy={action.busy}
              disabled={item.searching || batchBusy}
              onClick={() => search()}
            >
              重新找资源
            </Button>
            <Button
              kind="quiet"
              onClick={() => {
                if (!editing) {
                  setQuery(
                    item.search_query || item.work.code || item.work.title,
                  );
                }
                setEditing((prior) => !prior);
              }}
            >
              换个搜索词
            </Button>
            <details className="entry-menu">
              <summary>其他操作</summary>
              <div>
                {["ignored", "owned"].includes(item.state) ? (
                  <Button kind="quiet" onClick={() => mark("ready")}>
                    放回待处理
                  </Button>
                ) : (
                  <>
                    <Button kind="quiet" onClick={() => mark("owned")}>
                      标为已拥有
                    </Button>
                    <Button kind="quiet" onClick={() => mark("ignored")}>
                      忽略这条更新
                    </Button>
                  </>
                )}
              </div>
            </details>
          </div>
          {editing && (
            <form
              className="inline-search"
              onSubmit={(event) => {
                event.preventDefault();
                if (action.busy || item.searching || batchBusy) return;
                if (query.trim()) search(query.trim());
              }}
            >
              <label>
                这条更新的搜索词
                <input
                  required
                  value={query}
                  maxLength={150}
                  disabled={action.busy || item.searching || batchBusy}
                  onChange={(event) => setQuery(event.target.value)}
                />
              </label>
              <Button
                kind="primary"
                type="submit"
                busy={action.busy}
                disabled={item.searching || batchBusy}
              >
                保存并搜索
              </Button>
              {item.search_query && (
                <Button
                  kind="quiet"
                  disabled={action.busy || item.searching || batchBusy}
                  onClick={() => search("")}
                >
                  恢复默认
                </Button>
              )}
            </form>
          )}
          {item.search_query && (
            <p className="muted">自定义搜索词：{item.search_query}</p>
          )}
          <ErrorMessage error={action.error} />
        </div>
      )}
    </article>
  );
}

export function Updates({
  settings,
  choose,
  quickBusyKeys,
  active,
}: {
  settings: Settings;
  choose: (source: Source, quick?: boolean) => void;
  quickBusyKeys?: ReadonlySet<string>;
  active: boolean;
}) {
  const subscriptions = useData<SubscriptionPage>("/subscriptions", {
    active,
    interval: 5000,
  });
  const [selected, setSelected] = useState("");
  const [filter, setFilter] = useState("pending");
  const [expanded, setExpanded] = useState("");
  const [editor, setEditor] = useState<{
    initial?: Subscription;
    kind?: "actor" | "series";
  } | null>(null);
  const [feedback, setFeedback] = useState("");
  const [checkResult, setCheckResult] = useState<{
    scope: string;
    summary: CheckSummary;
  } | null>(null);
  const [batchSearch, setBatchSearch] = useState<BatchSearchState | null>(null);
  const [batchCurrentId, setBatchCurrentId] = useState("");
  const [removing, setRemoving] = useState<Subscription | null>(null);
  const checkAction = useAction();
  const ruleAction = useAction();
  const deleteAction = useAction();
  const batchAbortRef = useRef<AbortController | null>(null);
  const batchRunningRef = useRef(false);
  useEffect(() => () => batchAbortRef.current?.abort(), []);
  const params = new URLSearchParams();
  if (selected) params.set("subscription_id", selected);
  if (filter) params.set("state", filter);
  const updates = useData<{ items: Update[]; total: number }>(
    `/updates?${params}`,
    { active, interval: 5000 },
  );
  const selectedRule = subscriptions.value?.items.find(
    (item) => item.id === selected,
  );
  const reload = () => {
    subscriptions.reload();
    updates.reload();
  };
  const selectedHealth = subscriptions.value?.health.find(
    (health) => health.provider === selectedRule?.provider,
  );
  const automaticRules =
    subscriptions.value?.items.filter((rule) => !rule.paused) || [];
  const blockedRules = automaticRules.filter((rule) =>
    subscriptions.value?.health.some(
      (health) =>
        health.provider === rule.provider && health.status === "blocked",
    ),
  );
  function selectRule(id: string) {
    setSelected(id);
    setBatchSearch((prior) => (prior?.active ? prior : null));
    setFeedback("");
    checkAction.setError(null);
    ruleAction.setError(null);
  }
  const visibleUpdates = updates.value?.items || [];
  const searchableItems = visibleUpdates.filter((item) =>
    ["waiting_candidates", "ready", "queued"].includes(item.state),
  );
  function stopSearchAll() {
    batchAbortRef.current?.abort();
  }
  async function searchAll() {
    if (batchRunningRef.current || !searchableItems.length) return;
    setFeedback("");
    setCheckResult(null);
    checkAction.setError(null);
    ruleAction.setError(null);
    const scopeLabel = `${selectedRule ? ruleName(selectedRule) : "全部更新"} · ${filterLabels[filter] || filter}`;
    if (!settings.providers?.length) {
      setBatchSearch({
        active: false,
        scopeLabel,
        current: 0,
        total: 0,
        currentTitle: "",
        searched: 0,
        withResults: 0,
        newlyFound: 0,
        failed: 0,
        skipped: 0,
        error: "请先在来源设置中启用至少一个磁力搜索来源。",
      });
      return;
    }
    const targets = [
      ...searchableItems.filter((item) => item.state === "waiting_candidates"),
      ...searchableItems.filter((item) => item.state !== "waiting_candidates"),
    ];
    const controller = new AbortController();
    batchAbortRef.current = controller;
    batchRunningRef.current = true;
    let searched = 0;
    let withResults = 0;
    let newlyFound = 0;
    let failed = 0;
    let skipped = 0;
    let consecutiveFailed = 0;
    let stopped = false;
    let errorMessage = "";
    try {
      for (let index = 0; index < targets.length; index += 1) {
        if (controller.signal.aborted) {
          stopped = true;
          break;
        }
        const target = targets[index];
        const title = target.work.code || target.title;
        setBatchCurrentId(target.id);
        setBatchSearch({
          active: true,
          scopeLabel,
          current: index + 1,
          total: targets.length,
          currentTitle: title,
          searched,
          withResults,
          newlyFound,
          failed,
          skipped,
        });
        const beforeKeys = new Set(
          target.candidates.map((candidate) => candidate.infohash || candidate.id),
        );
        try {
          const updated = await api<Update>(
            `/updates/${encodeURIComponent(target.id)}/search`,
            { method: "POST", body: {}, signal: controller.signal },
          );
          updates.setValue((prior) =>
            prior
              ? {
                  ...prior,
                  items: prior.items.map((row) =>
                    row.id === updated.id ? updated : row,
                  ),
                }
              : prior,
          );
          if (updated.search_code === "SEARCH_SOURCE_REQUIRED") {
            errorMessage =
              updated.search_message || "请在设置中启用至少一个资源搜索来源。";
            break;
          }
          if (updated.search_code === "EPISODE_UNNUMBERED") {
            skipped += 1;
            continue;
          }
          if (updated.search_code === "PROVIDERS_FAILED") {
            failed += 1;
            consecutiveFailed += 1;
            if (consecutiveFailed >= 3) {
              errorMessage = updated.search_message
                ? `搜索来源连续失败（${updated.search_message}），已暂停继续搜索。`
                : "搜索来源连续失败，已暂停继续搜索。";
              break;
            }
            continue;
          }
          consecutiveFailed = 0;
          searched += 1;
          if (updated.candidates.length > 0) withResults += 1;
          newlyFound += updated.candidates.filter(
            (candidate) => !beforeKeys.has(candidate.infohash || candidate.id),
          ).length;
        } catch (error) {
          if (error instanceof DOMException && error.name === "AbortError") {
            stopped = true;
            break;
          }
          if (error instanceof ApiError && error.status === 404) {
            skipped += 1;
            continue;
          }
          failed += 1;
          consecutiveFailed += 1;
          if (consecutiveFailed >= 3) {
            errorMessage =
              error instanceof Error
                ? `${error.message}，已暂停继续搜索。`
                : "搜索来源连续失败，已暂停继续搜索。";
            break;
          }
        }
      }
    } finally {
      batchRunningRef.current = false;
      batchAbortRef.current = null;
      setBatchCurrentId("");
      setBatchSearch({
        active: false,
        scopeLabel,
        current: searched + failed + skipped,
        total: targets.length,
        currentTitle: "",
        searched,
        withResults,
        newlyFound,
        failed,
        skipped,
        stopped,
        error: errorMessage || undefined,
      });
      reload();
    }
  }
  function check() {
    setFeedback("");
    setCheckResult(null);
    setBatchSearch((prior) => (prior?.active ? prior : null));
    const targetSubscriptionId = selectedRule?.id || "";
    const targetRule = selectedRule;
    void checkAction.run(
      async () => {
        if (!targetRule)
          return api<CheckSummary>("/subscriptions/check-all", {
            method: "POST",
            body: {},
          });
        const item: SubscriptionCheckResult = {
          subscription_id: targetRule.id,
          title: ruleName(targetRule),
          provider: targetRule.provider,
          status: "ok",
        };
        if (targetRule.checking) {
          item.status = "checking";
          return { checked: 0, failed: 0, skipped: 1, added: 0, items: [item] };
        }
        try {
          const response = await api<{
            seen?: number;
            matched?: number;
            filtered?: number;
            added?: number;
            checking?: boolean;
            subscription?: Subscription;
          }>(`/subscriptions/${encodeURIComponent(targetRule.id)}/check`, {
            method: "POST",
          });
          if (response.checking)
            return {
              checked: 0,
              failed: 0,
              skipped: 1,
              added: 0,
              items: [{ ...item, status: "checking" as const }],
            };
          const lastCheck = response.subscription?.last_check;
          return {
            checked: 1,
            failed: 0,
            skipped: 0,
            added: response.added || 0,
            items: [
              {
                ...item,
                seen: response.seen,
                matched: response.matched,
                filtered: response.filtered ?? lastCheck?.filtered,
                added: response.added,
                message: lastCheck?.message,
                checked_at: lastCheck?.at,
              },
            ],
          };
        } catch (error) {
          item.status = "failed";
          item.message =
            error instanceof Error ? error.message : "检查未完成，请重试。";
          if (error instanceof ApiError) item.code = error.code;
          return { checked: 0, failed: 1, skipped: 0, added: 0, items: [item] };
        }
      },
      (result) => {
        setCheckResult({ scope: targetSubscriptionId, summary: result });
        reload();
      },
    );
  }
  function pause(rule: Subscription) {
    void ruleAction.run(
      () =>
        api(`/subscriptions/${encodeURIComponent(rule.id)}`, {
          method: "PATCH",
          body: { paused: !rule.paused },
        }),
      reload,
    );
  }
  function remove(rule: Subscription) {
    void deleteAction.run(
      () =>
        api(`/subscriptions/${encodeURIComponent(rule.id)}`, {
          method: "DELETE",
        }),
      () => {
        if (selected === rule.id) setSelected("");
        setRemoving(null);
        setCheckResult(null);
        setFeedback("订阅已删除，仅属于该订阅的追更条目已移除；已拥有与下载任务仍保留。");
        reload();
      },
    );
  }
  return (
    <>
      <header className="page-heading heading-actions">
        <div>
          <h1>追更</h1>
          <p>订阅演员和剧集，挑选想收下的新版本。</p>
        </div>
        <Button
          kind="primary"
          icon="plus"
          onClick={() => setEditor({ kind: "actor" })}
        >
          添加订阅
        </Button>
      </header>
      <div className="follow-layout">
        <aside className="subscription-sidebar">
          <button
            type="button"
            className={`subscription-all ${selected ? "" : "selected"}`}
            onClick={() => selectRule("")}
          >
            <Icon name="follow" size={18} />
            全部更新
          </button>
          <div className="side-list-title">我的订阅</div>
          <ErrorMessage error={subscriptions.error} />
          {subscriptions.value?.items.length ? (
            <ul className="subscription-list">
              {subscriptions.value.items.map((rule) => (
                <li
                  key={rule.id}
                  className={selected === rule.id ? "selected" : ""}
                >
                  <button
                    type="button"
                    className="subscription-select"
                    onClick={() => selectRule(rule.id)}
                  >
                    <span
                      className={`subscription-dot ${rule.paused ? "paused" : rule.last_check?.status === "failed" || subscriptions.value?.health.some((health) => health.provider === rule.provider && health.status === "blocked") ? "failed" : !rule.last_check && !rule.last_success_at ? "unchecked" : ""}`}
                    />
                    <div>
                      <strong>{ruleName(rule)}</strong>
                      <small>
                        {providerNames[rule.provider]}
                        <span className="subscription-recent-state">
                          {ruleStatus(
                            rule,
                            subscriptions.value?.health.find(
                              (health) => health.provider === rule.provider,
                            ),
                          )}
                        </span>
                      </small>
                    </div>
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            subscriptions.value && (
              <p className="muted small-note">
                添加一位演员或一部剧集，后续发行会自动出现在这里。
              </p>
            )
          )}
        </aside>
        <section className="follow-main">
          <div className="follow-heading">
            <div>
              <h2>
                {selectedRule
                  ? selectedRule.title ||
                    selectedRule.source_title ||
                    selectedRule.source_id
                  : "全部更新"}
              </h2>
              {selectedRule && (
                <p className="muted">
                  发行来源：{providerNames[selectedRule.provider]}
                  {selectedRule.provider === "metatube" &&
                  selectedRule.metatube_providers?.length
                    ? `（${selectedRule.metatube_providers.join(" / ")}）`
                    : ""}{" "}
                  · {selectedRule.source_id}
                </p>
              )}
              {!selectedRule && subscriptions.value && (
                <p className="muted">
                  {subscriptions.value.items.length} 条订阅，
                  {subscriptions.value.automatic === false
                    ? "后台自动检查未启用，可以手动检查。"
                    : `${automaticRules.length - blockedRules.length} 条已启用自动检查。${blockedRules.length ? `${blockedRules.length} 条来源受阻，自动检查已暂缓。` : ""}`}
                  点击订阅可查看来源与检查记录。
                </p>
              )}
            </div>
            <Button
              icon="refresh"
              busy={checkAction.busy}
              disabled={!subscriptions.value?.items.length}
              onClick={check}
            >
              检查更新
            </Button>
          </div>
          {selectedRule && (
            <section className="selected-subscription" aria-label="当前订阅">
              <div className="subscription-actions">
                <Button
                  disabled={ruleAction.busy || deleteAction.busy}
                  onClick={() => setEditor({ initial: selectedRule })}
                >
                  编辑订阅
                </Button>
                <Button
                  busy={ruleAction.busy}
                  disabled={ruleAction.busy || deleteAction.busy}
                  onClick={() => pause(selectedRule)}
                >
                  {selectedRule.paused ? "恢复订阅" : "暂停订阅"}
                </Button>
                <Button
                  kind="quiet"
                  disabled={ruleAction.busy || deleteAction.busy}
                  onClick={() => {
                    deleteAction.setError(null);
                    setRemoving(selectedRule);
                  }}
                >
                  删除订阅
                </Button>
              </div>
              <div
                className={`subscription-check-detail ${selectedRule.last_check?.status === "failed" ? "failed" : ""}`}
              >
                <strong>
                  {selectedRule.checking
                    ? "正在从来源读取发行…"
                    : selectedRule.paused
                      ? "自动检查已暂停，仍可手动检查"
                      : ruleStatus(selectedRule, selectedHealth)}
                </strong>
                {selectedRule.last_check ? (
                  <>
                    <p>
                      {formatTime(
                        selectedRule.last_check.at,
                        settings.timezone,
                      )}{" "}
                      ·{" "}
                      {
                        providerNames[
                          selectedRule.last_check.provider ||
                            selectedRule.provider
                        ]
                      }
                    </p>
                    {selectedRule.last_check.status === "ok" &&
                      Boolean(selectedRule.last_check.filtered) && (
                        <p>
                          按起始日期和类型偏好过滤了{" "}
                          {selectedRule.last_check.filtered} 条。
                        </p>
                      )}
                    <p>
                      {selectedRule.last_check.status === "ok"
                        ? `读取 ${selectedRule.last_check.seen ?? 0} 条发行，新增 ${selectedRule.last_check.added ?? 0} 条。`
                        : selectedRule.last_check.message ||
                          "来源查询失败，请重新检查。"}
                    </p>
                    {selectedRule.last_check.status === "ok" &&
                      Boolean(selectedRule.last_check.message) && (
                        <p className="muted">
                          {selectedRule.last_check.message}
                        </p>
                      )}
                  </>
                ) : selectedRule.last_success_at ? (
                  <p>
                    上次成功检查{" "}
                    {formatTime(
                      selectedRule.last_success_at,
                      settings.timezone,
                    )}
                  </p>
                ) : (
                  <p>
                    尚无检查记录，点击“检查更新”即可从{" "}
                    {providerNames[selectedRule.provider]} 读取发行。
                  </p>
                )}
                {!selectedRule.paused &&
                subscriptions.value?.automatic !== false &&
                selectedHealth?.status === "blocked" ? (
                  <p className="muted">
                    来源受阻，自动检查已暂缓。处理来源问题后点击“检查更新”重试。
                  </p>
                ) : !selectedRule.paused &&
                  subscriptions.value?.automatic !== false &&
                  selectedRule.next_refresh_at ? (
                  <p className="muted">
                    下次自动检查{" "}
                    {formatTime(
                      selectedRule.next_refresh_at,
                      settings.timezone,
                    )}
                  </p>
                ) : null}
                {selectedRule.more_pending && (
                  <p>还有发行记录待读取，下一轮会继续。</p>
                )}
                {selectedHealth?.snapshot_date && (
                  <p className="muted">
                    R18.dev 片库 {selectedHealth.snapshot_date}
                  </p>
                )}
                {selectedHealth?.catalog_syncing && (
                  <p>正在同步 R18.dev 片库，完成后继续检查这条订阅。</p>
                )}
                {selectedHealth?.catalog_message && (
                  <p>{selectedHealth.catalog_message}</p>
                )}
                {selectedHealth &&
                  !selectedRule.last_check &&
                  selectedHealth.message &&
                  !["ok", "ready"].includes(selectedHealth.status) && (
                    <p className="muted">
                      来源最近状态：{selectedHealth.message}
                    </p>
                  )}
              </div>
            </section>
          )}
          <div className="updates-toolbar">
            <label>
              显示
              <select
                value={filter}
                onChange={(event) => {
                  setFilter(event.target.value);
                  setBatchSearch((prior) => (prior?.active ? prior : null));
                }}
              >
                <option value="pending">待选择</option>
                <option value="ready">有资源可选</option>
                <option value="waiting_candidates">暂未找到</option>
                <option value="queued">已下单</option>
                <option value="archived">已归档</option>
                <option value="owned">已拥有</option>
                <option value="ignored">已忽略</option>
                <option value="">全部历史</option>
              </select>
            </label>
            <div className="updates-toolbar-actions">
              <span className="muted">
                {updates.value
                  ? `${updates.value.total ?? updates.value.items.length} 条`
                  : ""}
              </span>
              {batchSearch?.active ? (
                <Button kind="quiet" icon="close" onClick={stopSearchAll}>
                  停止搜索
                </Button>
              ) : (
                <Button
                  icon="search"
                  disabled={checkAction.busy || !searchableItems.length}
                  onClick={() => void searchAll()}
                >
                  全部重新搜索
                </Button>
              )}
            </div>
          </div>
          {batchSearch && (
            <Message
              tone={
                batchSearch.active
                  ? "info"
                  : batchSearch.error
                    ? batchSearch.searched > 0
                      ? "warning"
                      : "error"
                    : batchSearch.failed
                      ? "warning"
                      : batchSearch.stopped
                        ? "info"
                        : "success"
              }
            >
              {batchSearch.active ? (
                <>
                  <strong>
                    正在重新搜索 {batchSearch.current} / {batchSearch.total}：
                    {batchSearch.currentTitle}
                  </strong>
                  <p>
                    {batchSearch.scopeLabel
                      ? `范围：${batchSearch.scopeLabel}；`
                      : ""}
                    已完成 {batchSearch.searched} 条，新发现{" "}
                    {batchSearch.newlyFound} 个资源版本。
                  </p>
                </>
              ) : batchSearch.error ? (
                <>
                  <strong>{batchSearch.error}</strong>
                  {(batchSearch.searched > 0 || batchSearch.failed > 0) && (
                    <p>
                      已处理 {batchSearch.searched + batchSearch.failed} 条，有可用资源{" "}
                      {batchSearch.withResults} 条，新发现{" "}
                      {batchSearch.newlyFound} 个版本。
                    </p>
                  )}
                </>
              ) : (
                <>
                  <strong>
                    {batchSearch.stopped
                      ? `已停止：已完成 ${batchSearch.searched} / ${batchSearch.total} 条重新搜索`
                      : `已重新搜索 ${batchSearch.searched} 条更新`}
                  </strong>
                  <p>
                    当前有可用资源 {batchSearch.withResults} 条
                    {batchSearch.newlyFound > 0
                      ? `，新发现 ${batchSearch.newlyFound} 个版本`
                      : ""}
                    {batchSearch.skipped > 0
                      ? `，${batchSearch.skipped} 条待补充搜索词已跳过`
                      : ""}
                    {batchSearch.failed > 0
                      ? `，${batchSearch.failed} 条搜索失败`
                      : ""}
                    。
                  </p>
                </>
              )}
            </Message>
          )}
          {feedback && <Message tone="success">{feedback}</Message>}
          {checkResult && checkResult.scope === selected && (
            <CheckResults result={checkResult.summary} />
          )}
          <ErrorMessage
            error={checkAction.error || ruleAction.error || updates.error}
          />
          {updates.value?.items.length ? (
            <div className="update-list">
              {updates.value.items.map((item) => (
                <UpdateEntry
                  key={item.id}
                  item={
                    item.id === batchCurrentId
                      ? { ...item, searching: true }
                      : item
                  }
                  open={expanded === item.id}
                  toggle={() =>
                    setExpanded((prior) => (prior === item.id ? "" : item.id))
                  }
                  choose={choose}
                  quick={settings.quick_order_enabled}
                  quickBusyKeys={quickBusyKeys}
                  batchBusy={Boolean(batchSearch?.active)}
                  changed={reload}
                  subscriptions={subscriptions.value?.items || []}
                />
              ))}
            </div>
          ) : updates.value ? (
            <Empty
              icon="follow"
              title={
                !subscriptions.value?.items.length && !filter
                  ? "开始追踪你喜欢的作品"
                  : filter === "pending"
                    ? subscriptions.value?.items.length
                      ? "暂时没有待选的新版本"
                      : "开始追踪你喜欢的作品"
                    : "没有这个状态的更新记录"
              }
            >
              {!subscriptions.value?.items.length && filter === "pending"
                ? "添加订阅，PikTidy 会留意新发行并找好资源，等你选择。"
                : filter === "pending"
                  ? "查到发行后会自动寻找磁力，已有下载可以在历史中查看。"
                  : "可以切换“显示”筛选条件或查看全部历史。"}
            </Empty>
          ) : (
            <div className="loading">
              <span className="spinner" />
              正在读取更新…
            </div>
          )}
        </section>
      </div>
      {editor && (
        <SubscriptionEditor
          key={editor.initial?.id || "new"}
          timezone={settings.timezone}
          {...editor}
          close={() => setEditor(null)}
          saved={(updated) => {
            setCheckResult(null);
            if (editor.initial) {
              if (updated?.paused) {
                setFeedback(
                  "订阅已保存（当前已暂停，点击“检查更新”后会按新条件刷新条目）。",
                );
              } else if (subscriptions.value?.automatic === false) {
                setFeedback(
                  "订阅已保存，点击“检查更新”后会按新条件刷新条目。",
                );
              } else {
                setFeedback(
                  "订阅已保存，后台将按新设置刷新条目，也可以立即点击“检查更新”。",
                );
              }
            } else {
              setFeedback("订阅已保存。");
            }
            reload();
          }}
        />
      )}
      {removing && (
        <Dialog
          title="删除订阅"
          close={() => {
            if (!deleteAction.busy) {
              deleteAction.setError(null);
              setRemoving(null);
            }
          }}
        >
          <div className="delete-subscription">
            <p>
              删除“{ruleName(removing)}”的 {providerNames[removing.provider]}{" "}
              订阅？
            </p>
            <p className="muted">
              停止检查并移除仅属于这条订阅的追更条目；下载任务与已拥有记录仍保留，重新添加对应订阅后会恢复。
            </p>
            <ErrorMessage error={deleteAction.error} />
            <div className="form-actions">
              <Button
                onClick={() => {
                  deleteAction.setError(null);
                  setRemoving(null);
                }}
                disabled={deleteAction.busy}
              >
                取消
              </Button>
              <Button
                kind="danger"
                busy={deleteAction.busy}
                onClick={() => remove(removing)}
              >
                删除订阅
              </Button>
            </div>
          </div>
        </Dialog>
      )}
    </>
  );
}
