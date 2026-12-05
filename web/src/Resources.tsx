import { useState } from "react";
import type { FormEvent } from "react";
import { api } from "./api";
import { sourceKey } from "./Download";
import { useAction } from "./hooks";
import { Icon } from "./icons";
import { categoryNames, providerNames } from "./types";
import type {
  Category,
  ParsedMagnet,
  SearchItem,
  SearchResult,
  Settings,
  Source,
} from "./types";
import { Button, Empty, ErrorMessage, formatBytes, Message } from "./ui";

export function ResourceRow({
  item,
  choose,
  quick,
  quickBusy = false,
  ordered,
}: {
  item: SearchItem;
  choose: () => void;
  quick?: () => void;
  quickBusy?: boolean;
  ordered?: string;
}) {
  return (
    <li className="resource-row">
      <div className="resource-icon">
        <Icon name="film" size={23} />
      </div>
      <div className="resource-copy">
        <h3>{item.title}</h3>
        <div className="resource-meta">
          <span>
            {(item.sources || [item.provider_id])
              .map((id) => providerNames[id] || id)
              .join(" / ")}
          </span>
          <span>{formatBytes(item.size_bytes)}</span>
          <span className={item.seeders === 0 ? "muted" : "seeders"}>
            {item.seeders == null
              ? "做种未知"
              : `${item.seeders.toLocaleString("zh-CN")} 做种`}
          </span>
          <span title="来源站点的下载次数">
            {item.downloads == null
              ? "下载量未提供"
              : `下载 ${item.downloads.toLocaleString("zh-CN")}`}
          </span>
        </div>
        {Boolean(item.labels?.length) && (
          <div className="result-tags">
            {item.labels?.map((label) => (
              <span key={label}>{label}</span>
            ))}
          </div>
        )}
        {item.needs_review && (
          <small className="attention-text">作品对应需要核对</small>
        )}
      </div>
      <div className="resource-actions">
        {ordered ? (
          <a
            className="button button-quiet"
            href={`#tasks/${encodeURIComponent(ordered)}`}
          >
            查看任务
          </a>
        ) : (
          <>
            <Button
              icon="download"
              disabled={item.magnet_state === "unavailable" || quickBusy}
              onClick={choose}
            >
              下载
            </Button>
            {quick && (
              <Button
                kind="quiet"
                className="quick-button"
                aria-busy={quickBusy || undefined}
                aria-disabled={quickBusy || undefined}
                disabled={
                  item.magnet_state === "unavailable" || item.seeders === 0
                }
                onClick={() => {
                  if (!quickBusy) quick();
                }}
              >
                {quickBusy && <span className="spinner" aria-hidden="true" />}
                直接下载
              </Button>
            )}
          </>
        )}
      </div>
    </li>
  );
}

export function Resources({
  settings,
  choose,
  quickBusyKeys,
}: {
  settings: Settings;
  choose: (source: Source, quick?: boolean) => void;
  quickBusyKeys?: ReadonlySet<string>;
}) {
  const [text, setText] = useState("");
  const [category, setCategory] = useState("");
  const [sort, setSort] = useState("relevance");
  const [showZero, setShowZero] = useState(false);
  const [showInvalid, setShowInvalid] = useState(false);
  const [result, setResult] = useState<SearchResult | null>(null);
  const [magnets, setMagnets] = useState<ParsedMagnet[] | null>(null);
  const [applied, setApplied] = useState<Record<string, unknown>>({});
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const action = useAction();

  function search(
    cursor: string | null = null,
    request?: Record<string, unknown>,
    previous?: (string | null)[],
  ) {
    const body = request || {
      query: text.trim(),
      category: category || undefined,
      sort,
      show_zero: showZero,
      show_invalid: showInvalid,
      limit: 30,
    };
    setMagnets(null);
    void action.run(
      () =>
        api<SearchResult>("/search", {
          method: "POST",
          body: { ...body, cursor: cursor || undefined },
        }),
      (next) => {
        setResult(next);
        setApplied(body);
        setCursors(previous || [null]);
      },
    );
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!text.trim()) return;
    if (/magnet:\?/i.test(text)) {
      setResult(null);
      void action.run(
        () =>
          api<{ items: ParsedMagnet[] }>("/magnets/parse", {
            method: "POST",
            body: { text },
          }),
        ({ items }) => {
          setMagnets(items);
          const valid = items.filter(
            (item) => item.valid && !item.duplicate && item.magnet,
          );
          if (valid.length === 1 && items.length === 1)
            choose({
              magnet: valid[0].magnet,
              title: valid[0].work?.title || "磁力资源",
              work: valid[0].work,
            });
        },
      );
    } else search();
  }
  function select(item: SearchItem, quick = false) {
    const appliedCategory = applied.category as Category | undefined;
    choose(
      {
        candidate_id: item.id,
        title: item.title,
        ...(!quick && appliedCategory ? { category: appliedCategory } : {}),
      },
      quick,
    );
  }
  function updateFilters(next: {
    category?: string;
    sort?: string;
    showZero?: boolean;
    showInvalid?: boolean;
  }) {
    const nextCategory = next.category ?? category;
    const nextSort = next.sort ?? sort;
    const nextShowZero = next.showZero ?? showZero;
    const nextShowInvalid = next.showInvalid ?? showInvalid;
    if (next.category !== undefined) setCategory(next.category);
    if (next.sort !== undefined) setSort(next.sort);
    if (next.showZero !== undefined) setShowZero(next.showZero);
    if (next.showInvalid !== undefined) setShowInvalid(next.showInvalid);
    const activeQuery = String(applied.query || text.trim());
    if (result && activeQuery && !/magnet:\?/i.test(activeQuery)) {
      search(
        null,
        {
          query: activeQuery,
          category: nextCategory || undefined,
          sort: nextSort,
          show_zero: nextShowZero,
          show_invalid: nextShowInvalid,
          limit: 30,
        },
        [null],
      );
    }
  }
  return (
    <>
      <header className="page-heading">
        <h1>找资源</h1>
        <p>搜索作品，或粘贴磁力链接，存进自己的云盘。</p>
      </header>
      <form className="resource-input" onSubmit={submit}>
        <label className="sr-only" htmlFor="resource-query">
          片名、演员、番号或磁力链接
        </label>
        <Icon name={/magnet:\?/i.test(text) ? "link" : "search"} size={23} />
        <textarea
          id="resource-query"
          rows={text.includes("\n") ? Math.min(5, text.split("\n").length) : 1}
          placeholder="片名、演员、番号，或 magnet:? 链接"
          value={text}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
          spellCheck={false}
        />
        <Button type="submit" kind="primary" busy={action.busy}>
          {/magnet:\?/i.test(text) ? "识别磁力" : "搜索"}
        </Button>
      </form>
      <div className="resource-toolbar">
        <div className="toolbar-fields">
          <label>
            分类
            <select
              value={category}
              onChange={(event) =>
                updateFilters({ category: event.target.value })
              }
            >
              <option value="">全部</option>
              {Object.entries(categoryNames).map(([value, name]) => (
                <option key={value} value={value}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label>
            排序
            <select
              value={sort}
              onChange={(event) => updateFilters({ sort: event.target.value })}
            >
              <option value="relevance">相关度</option>
              <option value="seeders">做种数</option>
              <option value="resolution">清晰度</option>
            </select>
          </label>
          <details className="filter-menu">
            <summary>更多筛选</summary>
            <div>
              <label className="check-label">
                <input
                  type="checkbox"
                  checked={showZero}
                  onChange={(event) =>
                    updateFilters({ showZero: event.target.checked })
                  }
                />
                显示零做种
              </label>
              <label className="check-label">
                <input
                  type="checkbox"
                  checked={showInvalid}
                  onChange={(event) =>
                    updateFilters({ showInvalid: event.target.checked })
                  }
                />
                显示无效资源
              </label>
            </div>
          </details>
        </div>
        <span className="muted">
          {settings.providers
            .map((provider) => providerNames[provider] || provider)
            .join(" / ") || "可以直接粘贴磁力"}
        </span>
      </div>
      <ErrorMessage error={action.error} />
      {result && (
        <section className="results" aria-label="搜索结果">
          <div className="list-heading">
            <h2>
              搜索结果<span>{result.items.length} 条</span>
            </h2>
            <div className="provider-status">
              {result.providers?.map((provider) => (
                <span
                  key={provider.id}
                  className={
                    ["ok", "cached"].includes(provider.status)
                      ? ""
                      : "attention-text"
                  }
                  title={provider.message}
                >
                  {providerNames[provider.id] || provider.name || provider.id}
                  {provider.status === "ok"
                    ? ""
                    : provider.status === "cached"
                      ? " 缓存"
                      : `：${provider.message || "暂不可用"}`}
                </span>
              ))}
            </div>
          </div>
          {result.items.length ? (
            <ul className="resource-list">
              {result.items.map((item) => (
                <ResourceRow
                  key={item.id}
                  item={item}
                  choose={() => select(item)}
                  quickBusy={quickBusyKeys?.has(
                    sourceKey({ candidate_id: item.id }),
                  )}
                  quick={
                    settings.quick_order_enabled
                      ? () => select(item, true)
                      : undefined
                  }
                />
              ))}
            </ul>
          ) : (
            <Empty icon="search" title="没有找到合适的资源">
              换个片名或番号试试，也可以调整筛选，或直接粘贴磁力。
            </Empty>
          )}
          {(cursors.length > 1 || result.next_cursor) && (
            <div className="pager">
              <Button
                disabled={cursors.length <= 1 || action.busy}
                onClick={() => {
                  const previous = cursors.slice(0, -1);
                  search(previous.at(-1) || null, applied, previous);
                }}
              >
                上一页
              </Button>
              <span>第 {cursors.length} 页</span>
              <Button
                disabled={!result.next_cursor || action.busy}
                onClick={() =>
                  search(result.next_cursor || null, applied, [
                    ...cursors,
                    result.next_cursor || null,
                  ])
                }
              >
                下一页
              </Button>
            </div>
          )}
        </section>
      )}
      {magnets && (
        <section className="results" aria-label="磁力识别结果">
          <div className="list-heading">
            <h2>
              磁力链接
              <span>
                {magnets.filter((item) => item.valid && !item.duplicate).length}{" "}
                条可用
              </span>
            </h2>
            <span className="muted">逐条选择要下载的作品</span>
          </div>
          <ul className="magnet-list">
            {magnets.map((item, index) => (
              <li key={`${item.magnet}-${index}`}>
                <Icon name={item.valid ? "link" : "warning"} />
                <div>
                  <h3>
                    {item.work?.title ||
                      `第 ${item.line || item.number || index + 1} 行`}
                  </h3>
                  <p className="muted">
                    {item.duplicate
                      ? "重复链接，已保留一条"
                      : item.valid
                        ? categoryNames[
                            item.work?.category ||
                              (category as Category) ||
                              "movie"
                          ]
                        : (typeof item.error === "string"
                            ? item.error
                            : item.error?.message) || "磁力链接格式不正确"}
                  </p>
                </div>
                {item.valid && !item.duplicate && (
                  <Button
                    icon="download"
                    onClick={() =>
                      choose({
                        magnet: item.magnet,
                        work: item.work,
                        title: item.work?.title || "磁力资源",
                      })
                    }
                  >
                    下载
                  </Button>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {!result && !magnets && !action.busy && !action.error && (
        <div className="resource-welcome">
          <div className="welcome-shelves" aria-hidden="true">
            <span>
              <Icon name="film" size={28} />
            </span>
            <span>
              <Icon name="subtitle" size={28} />
            </span>
            <span>
              <Icon name="folder" size={28} />
            </span>
          </div>
          <h2>从一部作品开始</h2>
          <p>
            输入片名、演员或番号比较版本。
            <br />
            已经有磁力？粘贴进来就能整理。
          </p>
          <div className="welcome-tip">
            <Icon name="cloud" size={18} />
            <span>文件下载到云盘，完成后自动归档</span>
          </div>
        </div>
      )}
      {action.busy && !result && !magnets && (
        <div className="loading large">
          <span className="spinner" />
          正在查找资源…
        </div>
      )}
      {magnets?.some((item) => !item.valid) && (
        <Message tone="warning">
          有效链接仍然可以下载，请修改标记的行后重新识别。
        </Message>
      )}
    </>
  );
}
