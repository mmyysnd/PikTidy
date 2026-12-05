import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "./api";
import { CloudForm } from "./Cloud";
import { useAction } from "./hooks";
import { Icon } from "./icons";
import { ProxyPanel } from "./ProxyPanel";
import { categoryNames, languages } from "./types";
import type { Category, Session, Settings, Target, Work } from "./types";
import { Button, ErrorMessage, Message } from "./ui";
import { VersionTags } from "./VersionTags";

const sections = {
  cloud: "云盘与目录",
  organize: "整理偏好",
  sources: "资源与发行来源",
  access: "访问设置",
};
type Section = keyof typeof sections;
const blockNames: Record<string, string> = {
  title: "作品名称",
  year: "年份",
  code: "番号",
  actor: "演员",
};

function OrganizeSettings({
  initial,
  saved,
}: {
  initial: Settings;
  saved: (value: Settings) => void;
}) {
  const [category, setCategory] = useState<Category>("movie");
  const [naming, setNaming] = useState(initial.naming);
  const [thresholds, setThresholds] = useState<Record<Category, string>>({
    movie: String(initial.thresholds_mib.movie),
    tv: String(initial.thresholds_mib.tv),
    av: String(initial.thresholds_mib.av),
  });
  const [keep, setKeep] = useState(initial.keep_subtitles);
  const [language, setLanguage] = useState(initial.subtitle_language);
  const [actorLayer, setActorLayer] = useState(initial.actor_layer);
  const [aliases, setAliases] = useState(
    Object.entries(initial.actor_aliases || {})
      .map(([alias, name]) => `${alias}=${name}`)
      .join("\n"),
  );
  const [autoCollect, setAutoCollect] = useState(initial.auto_collect_flat);
  const [autoSubtitles, setAutoSubtitles] = useState(
    initial.subtitle_auto_search,
  );
  const [quick, setQuick] = useState(initial.quick_order_enabled);
  const [quickSubtitles, setQuickSubtitles] = useState(
    initial.quick_order_subtitle_auto_search,
  );
  const [tags, setTags] = useState(initial.version_tag_preferences);
  const [stalled, setStalled] = useState(String(initial.stalled_minutes));
  const [zone, setZone] = useState(initial.timezone);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [example, setExample] = useState<Target | null>(null);
  const [feedback, setFeedback] = useState("");
  const action = useAction();
  const sample: Work = {
    category,
    title:
      category === "movie"
        ? "流浪地球"
        : category === "tv"
          ? "示例剧集"
          : "示例作品",
    year: 2026,
    season: 1,
    episode: 2,
    code: "ABF-306",
    actor: "示例演员",
    actor_layer: actorLayer,
    tags: tags[category] || [],
  };
  const signature = JSON.stringify({ work: sample, naming });
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void api<Target | { target: Target }>("/naming/preview", {
        method: "POST",
        body: JSON.parse(signature),
        signal: controller.signal,
      })
        .then((result) => {
          if (!controller.signal.aborted)
            setExample("target" in result ? result.target : result);
        })
        .catch(() => {
          if (!controller.signal.aborted) setExample(null);
        });
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [signature]);
  function submit(event: FormEvent) {
    event.preventDefault();
    const parsedThresholds: Record<Category, number> = {
      movie: 100,
      tv: 30,
      av: 30,
    };
    for (const key of ["movie", "tv", "av"] as Category[]) {
      const raw = thresholds[key].trim();
      const num = Number(raw);
      if (!/^\d+$/.test(raw) || num < 1 || num > 65536) {
        setAdvancedOpen(true);
        action.setError(
          new Error(`${categoryNames[key]}最小视频体积请填写 1 到 65536 的整数。`),
        );
        return;
      }
      parsedThresholds[key] = num;
    }
    const rawStalled = stalled.trim();
    const parsedStalled = Number(rawStalled);
    if (!/^\d+$/.test(rawStalled) || parsedStalled < 1 || parsedStalled > 10080) {
      setAdvancedOpen(true);
      action.setError(new Error("无进度超时请填写 1 到 10080 的整数分钟。"));
      return;
    }
    if (!zone.trim()) {
      setAdvancedOpen(true);
      action.setError(new Error("请填写有效时区，例如 Asia/Shanghai。"));
      return;
    }
    const actorAliases: Record<string, string> = {};
    for (const line of aliases.split(/\r?\n/).filter((value) => value.trim())) {
      const equal = line.indexOf("=");
      if (equal <= 0 || !line.slice(equal + 1).trim()) {
        setAdvancedOpen(true);
        action.setError(new Error("演员别名每行填写“别名=标准名”。"));
        return;
      }
      actorAliases[line.slice(0, equal).trim()] = line.slice(equal + 1).trim();
    }
    void action.run(
      () =>
        api<Settings>("/settings", {
          method: "PATCH",
          body: {
            naming,
            thresholds_mib: parsedThresholds,
            keep_subtitles: keep,
            subtitle_language: language,
            subtitle_auto_search: autoSubtitles,
            actor_layer: actorLayer,
            actor_aliases: actorAliases,
            auto_collect_flat: autoCollect,
            quick_order_enabled: quick,
            quick_order_subtitle_auto_search: quickSubtitles,
            version_tag_preferences: tags,
            stalled_minutes: parsedStalled,
            timezone: zone.trim(),
          },
        }),
      (value) => {
        saved(value);
        setFeedback("整理偏好已保存，新的下载会使用这些设置。");
      },
    );
  }
  function order(index: number, direction: number) {
    const blocks = [...naming[category]];
    [blocks[index], blocks[index + direction]] = [
      blocks[index + direction],
      blocks[index],
    ];
    setNaming((prior) => ({ ...prior, [category]: blocks }));
  }
  const blocks =
    category === "av" ? ["code", "title", "actor"] : ["title", "year"];
  return (
    <form onSubmit={submit} className="settings-form" noValidate>
      <div className="form-section first">
        <h3>文件夹和文件名</h3>
        <p className="muted">按分类选择名称中要写的信息，调整排列顺序。</p>
        <div className="segmented category-segments">
          {Object.entries(categoryNames).map(([value, name]) => (
            <button
              key={value}
              type="button"
              className={category === value ? "selected" : ""}
              onClick={() => setCategory(value as Category)}
            >
              {name}
            </button>
          ))}
        </div>
        <div className="check-wrap">
          {blocks.map((block) => (
            <label className="check-label" key={block}>
              <input
                type="checkbox"
                checked={naming[category].includes(block)}
                disabled={
                  (category !== "av" && block === "title") ||
                  (category === "av" &&
                    ["code", "title"].includes(block) &&
                    !naming[category].some(
                      (item) =>
                        ["code", "title"].includes(item) && item !== block,
                    ))
                }
                onChange={(event) =>
                  setNaming((prior) => ({
                    ...prior,
                    [category]: event.target.checked
                      ? [...prior[category], block]
                      : prior[category].filter((item) => item !== block),
                  }))
                }
              />
              {blockNames[block]}
            </label>
          ))}
        </div>
        <ol className="naming-order">
          {naming[category].map((block, index) => (
            <li key={block}>
              <span>{blockNames[block]}</span>
              <Button
                kind="quiet"
                icon="arrowUp"
                aria-label={`上移${blockNames[block]}`}
                disabled={!index}
                onClick={() => order(index, -1)}
              />
              <Button
                kind="quiet"
                icon="arrowDown"
                aria-label={`下移${blockNames[block]}`}
                disabled={index === naming[category].length - 1}
                onClick={() => order(index, 1)}
              />
            </li>
          ))}
        </ol>
        <div className="naming-example">
          <Icon name="folder" size={20} />
          <div>
            <small>命名示例</small>
            <p className="path">
              {example?.file_path || example?.file_dir || "正在生成示例…"}
            </p>
          </div>
        </div>
      </div>
      <div className="form-section">
        <h3>版本与字幕</h3>
        <p className="muted">{categoryNames[category]}的版本标签偏好</p>
        <VersionTags
          value={tags[category] || []}
          onChange={(value) =>
            setTags((prior) => ({ ...prior, [category]: value }))
          }
        />
        <div className="settings-checks">
          <label className="check-label">
            <input
              type="checkbox"
              checked={keep}
              onChange={(event) => setKeep(event.target.checked)}
            />
            默认保留资源自带字幕
          </label>
          <label>
            补字幕的默认语言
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
          <label className="check-label">
            <input
              type="checkbox"
              checked={autoSubtitles}
              onChange={(event) => setAutoSubtitles(event.target.checked)}
            />
            下载后默认自动查找并保存字幕
          </label>
          <label className="check-label">
            <input
              type="checkbox"
              checked={quick}
              onChange={(event) => setQuick(event.target.checked)}
            />
            显示“直接下载”快捷操作
          </label>
          <p className="muted indented">
            按默认项收下所选版本，遇到信息不足或冲突时仍能在当前下载中处理。
          </p>
          <label className="check-label">
            <input
              type="checkbox"
              checked={quickSubtitles}
              onChange={(event) => setQuickSubtitles(event.target.checked)}
            />
            直接下载后自动补字幕
          </label>
        </div>
      </div>
      <details
        className="advanced settings-advanced"
        open={advancedOpen}
        onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
      >
        <summary>更多整理规则</summary>
        <div className="advanced-content">
          <div className="form-grid">
            {Object.entries(categoryNames).map(([value, name]) => (
              <label key={value}>
                {name}最小视频体积（MiB）
                <input
                  type="number"
                  min={1}
                  max={65536}
                  value={thresholds[value as Category]}
                  onChange={(event) =>
                    setThresholds((prior) => ({
                      ...prior,
                      [value]: event.target.value,
                    }))
                  }
                />
              </label>
            ))}
            <label>
              无进度超时（分钟）
              <input
                type="number"
                min={1}
                max={10080}
                value={stalled}
                onChange={(event) => setStalled(event.target.value)}
              />
            </label>
            <label>
              显示时区
              <input
                value={zone}
                onChange={(event) => setZone(event.target.value)}
              />
            </label>
          </div>
          <label className="check-label">
            <input
              type="checkbox"
              checked={actorLayer}
              onChange={(event) => setActorLayer(event.target.checked)}
            />
            演员作品默认按演员分文件夹
          </label>
          <label>
            演员别名
            <textarea
              rows={4}
              value={aliases}
              placeholder="每行一条：别名=标准名"
              onChange={(event) => setAliases(event.target.value)}
            />
          </label>
          <label className="check-label">
            <input
              type="checkbox"
              checked={autoCollect}
              onChange={(event) => setAutoCollect(event.target.checked)}
            />
            自动收拢身份明确的旧视频与字幕
          </label>
          <p className="muted">
            默认保留旧文件在原处。启用后，只把明确匹配且没有冲突的文件收拢到作品文件夹。
          </p>
        </div>
      </details>
      <ErrorMessage error={action.error} />
      {feedback && <Message tone="success">{feedback}</Message>}
      <div className="form-actions">
        <Button kind="primary" type="submit" busy={action.busy}>
          保存整理偏好
        </Button>
      </div>
    </form>
  );
}

function SourceSettings({
  initial,
  saved,
}: {
  initial: Settings;
  saved: (value: Settings) => void;
}) {
  const [providers, setProviders] = useState(initial.providers);
  const [address, setAddress] = useState(initial.metatube_url || "");
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [clearedSecrets, setClearedSecrets] = useState<Record<string, boolean>>(
    {},
  );
  const [feedback, setFeedback] = useState("");
  const action = useAction();
  const metatubeUrlChanged =
    address.trim() !== (initial.metatube_url || "").trim();
  const metatubeTokenWillClear = Boolean(
    initial.metatube_token_configured &&
      metatubeUrlChanged &&
      !secrets.metatube_token &&
      !clearedSecrets.metatube_token,
  );
  function field(
    key: string,
    label: string,
    configured: boolean,
    placeholder: string,
  ) {
    const isCleared = Boolean(clearedSecrets[key]);
    const willAutoClear = key === "metatube_token" && metatubeTokenWillClear;
    return (
      <label>
        {label}
        <div className="secret-control">
          <input
            type="password"
            autoComplete="off"
            value={secrets[key] || ""}
            placeholder={
              isCleared
                ? "保存后将清除已保存凭据"
                : willAutoClear
                  ? "地址已更改，如需验证请重新填写 Token"
                  : configured && !secrets[key]
                    ? "已保存，留空保持"
                    : placeholder
            }
            onChange={(event) => {
              const value = event.target.value;
              setSecrets((prior) => {
                const next = { ...prior };
                if (value) next[key] = value;
                else delete next[key];
                return next;
              });
              if (value) {
                setClearedSecrets((prior) => {
                  const next = { ...prior };
                  delete next[key];
                  return next;
                });
              }
            }}
          />
          {configured && (
            <Button
              kind="quiet"
              onClick={() => {
                if (isCleared) {
                  setClearedSecrets((prior) => {
                    const next = { ...prior };
                    delete next[key];
                    return next;
                  });
                } else {
                  setSecrets((prior) => {
                    const next = { ...prior };
                    delete next[key];
                    return next;
                  });
                  setClearedSecrets((prior) => ({ ...prior, [key]: true }));
                }
              }}
            >
              {isCleared ? "撤销清除" : "清除"}
            </Button>
          )}
        </div>
      </label>
    );
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    const secretPayload: Record<string, string> = {};
    for (const [key, value] of Object.entries(secrets)) {
      if (value) secretPayload[key] = value;
    }
    for (const [key, cleared] of Object.entries(clearedSecrets)) {
      if (cleared && !(key in secretPayload)) secretPayload[key] = "";
    }
    const tokenClearedByUrl = metatubeTokenWillClear;
    void action.run(
      () =>
        api<Settings>("/settings", {
          method: "PATCH",
          body: { providers, metatube_url: address.trim(), ...secretPayload },
        }),
      (value) => {
        saved(value);
        setSecrets({});
        setClearedSecrets({});
        setFeedback(
          tokenClearedByUrl
            ? "来源设置已保存。因 MetaTube 地址已变更，原 Token 已自动清空，如需验证请重新填写。"
            : "来源设置已保存。",
        );
      },
    );
  }
  return (
    <div className="source-settings">
      <ProxyPanel
        timezone={initial.timezone}
        saved={(value) =>
          saved({ ...initial, proxy_configured: value.mode !== "off" })
        }
      />
      <form className="settings-form" onSubmit={submit}>
        <div className="form-section first">
          <h3>磁力资源</h3>
          <p className="muted">
            启用需要的来源，搜索时会一起查找。直接粘贴磁力无需搜索来源。
          </p>
          <div className="settings-checks">
            {[
              {
                id: "sukebei",
                name: "Sukebei",
                description: "演员与番号等资源",
              },
              { id: "nyaa", name: "Nyaa", description: "动画与一般资源" },
              {
                id: "bt4g",
                name: "BT4G",
                description: "DHT 全网磁力索引（覆盖中字与旧作，无做种数）",
              },
              {
                id: "btsow",
                name: "BTSOW",
                description: "全网磁力与番号索引（覆盖热作与旧作，支持翻页，无做种数）",
              },
            ].map((provider) => (
              <label className="source-choice" key={provider.id}>
                <input
                  type="checkbox"
                  checked={providers.includes(provider.id)}
                  onChange={(event) =>
                    setProviders((prior) =>
                      event.target.checked
                        ? [...prior, provider.id]
                        : prior.filter((value) => value !== provider.id),
                    )
                  }
                />
                <div>
                  <strong>{provider.name}</strong>
                  <span>{provider.description}</span>
                </div>
              </label>
            ))}
          </div>
        </div>
        <div className="form-section">
          <h3>作品信息</h3>
          <p className="muted">
            可选的 TMDB 用于识别电影和剧集，未配置时也可以手动填写。
          </p>
          {field(
            "tmdb_key",
            "TMDB API Key",
            initial.tmdb_configured,
            "粘贴 API Key",
          )}
        </div>
        <div className="form-section">
          <h3>演员与剧集发行</h3>
          <div className="builtin-sources">
            <span>R18.dev 周更片库</span>
            <span>TVmaze</span>
            <span>Bangumi</span>
          </div>
          <p className="muted">内置来源无需凭据，可在添加订阅时直接使用。</p>
          <label>
            MetaTube 服务地址<span className="optional">可选</span>
            <input
              type="url"
              value={address}
              placeholder="http://127.0.0.1:8081"
              onChange={(event) => setAddress(event.target.value)}
            />
          </label>
          {field(
            "metatube_token",
            "MetaTube Token",
            initial.metatube_token_configured,
            "服务启用 Token 验证时填写",
          )}
          {metatubeTokenWillClear && (
            <p className="attention-text">
              更改 MetaTube 地址会自动清空原 Token，如新地址需要认证请重新填写。
            </p>
          )}
          <p className="muted">
            直接连接 MetaTube 查询多源演员新作（如 AVBASE、FANZA、MGS 等）；访问各发行来源的代理需在
            MetaTube 服务中配置。
          </p>
        </div>
        <ErrorMessage error={action.error} />
        {feedback && <Message tone="success">{feedback}</Message>}
        <div className="form-actions">
          <Button kind="primary" type="submit" busy={action.busy}>
            保存来源设置
          </Button>
        </div>
      </form>
    </div>
  );
}

function AccessSettings({
  session,
  changed,
  logout,
  loggingOut,
}: {
  session: Session;
  changed: () => void;
  logout: () => void;
  loggingOut: boolean;
}) {
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [feedback, setFeedback] = useState("");
  const action = useAction();
  function submit(event: FormEvent) {
    event.preventDefault();
    if (password !== confirm) {
      action.setError(new Error("两次输入的密码不同，请检查。"));
      return;
    }
    void action.run(
      () =>
        api("/password", {
          method: "POST",
          body: {
            current_password: current || undefined,
            new_password: password,
          },
        }),
      () => {
        setCurrent("");
        setPassword("");
        setConfirm("");
        setFeedback("访问密码已保存，本机可以继续直接使用。");
        changed();
      },
    );
  }
  return (
    <form className="settings-form" onSubmit={submit}>
      <div className="form-section first">
        <h3>{session.password_configured ? "修改访问密码" : "设置访问密码"}</h3>
        <p className="muted">
          {session.local_mode
            ? "本机直接使用，无需登录。访问密码用于需要登录的远程访问。"
            : "当前访问需要密码登录。修改密码后，请使用新密码重新登录。"}
        </p>
        <div className="form-grid">
          {session.password_configured && !session.local_mode && (
            <label className="full">
              当前密码
              <input
                type="password"
                autoComplete="current-password"
                required
                value={current}
                onChange={(event) => setCurrent(event.target.value)}
              />
            </label>
          )}
          <label className="full">
            新密码
            <input
              type="password"
              autoComplete="new-password"
              minLength={8}
              maxLength={256}
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </label>
          <label className="full">
            再次输入新密码
            <input
              type="password"
              autoComplete="new-password"
              maxLength={256}
              required
              value={confirm}
              onChange={(event) => setConfirm(event.target.value)}
            />
          </label>
        </div>
      </div>
      <ErrorMessage error={action.error} />
      {feedback && session.local_mode && (
        <Message tone="success">{feedback}</Message>
      )}
      <div className="form-actions">
        {!session.local_mode && (
          <Button kind="quiet" icon="logout" busy={loggingOut} onClick={logout}>
            退出登录
          </Button>
        )}
        <Button kind="primary" type="submit" busy={action.busy}>
          {session.password_configured ? "修改密码" : "设置密码"}
        </Button>
      </div>
    </form>
  );
}

export function SettingsPage({
  settings,
  section = "cloud",
  saved,
  session,
  passwordChanged,
  logout,
  loggingOut,
}: {
  settings: Settings;
  section?: string;
  saved: (value: Settings) => void;
  session: Session;
  passwordChanged: () => void;
  logout: () => void;
  loggingOut: boolean;
}) {
  const current: Section = section in sections ? (section as Section) : "cloud";
  return (
    <>
      <header className="page-heading">
        <h1>设置</h1>
        <p>配置一次，让日常收集和整理更顺手。</p>
      </header>
      <div className="settings-layout">
        <nav className="settings-navigation" aria-label="设置分类">
          {Object.entries(sections).map(([value, name]) => (
            <a
              key={value}
              href={`#settings/${value}`}
              aria-current={current === value ? "page" : undefined}
            >
              {name}
            </a>
          ))}
        </nav>
        <section className="settings-content" key={current}>
          <h2>{sections[current]}</h2>
          {current === "cloud" ? (
            <CloudForm initial={settings} saved={saved} />
          ) : current === "organize" ? (
            <OrganizeSettings initial={settings} saved={saved} />
          ) : current === "sources" ? (
            <SourceSettings initial={settings} saved={saved} />
          ) : (
            <AccessSettings
              session={session}
              changed={passwordChanged}
              logout={logout}
              loggingOut={loggingOut}
            />
          )}
        </section>
      </div>
    </>
  );
}
