import { useEffect, useRef, useState } from "react";
import type { ClipboardEvent, FormEvent, KeyboardEvent } from "react";
import { api } from "./api";
import { useAction, useData } from "./hooks";
import { Icon } from "./icons";
import type { ProxyMode, ProxyState } from "./types";
import { Button, ErrorMessage, formatTime, Message } from "./ui";

type SourceMode = Exclude<ProxyMode, "off">;
const modes: { value: SourceMode; label: string; field: string }[] = [
  { value: "direct", label: "代理地址", field: "代理地址" },
  { value: "node", label: "单条节点", field: "节点链接" },
  { value: "subscription", label: "机场订阅", field: "订阅链接" },
];
const hints: Record<SourceMode, string> = {
  direct: "支持 HTTP、HTTPS 和 SOCKS5 代理地址。",
  node: "粘贴 vmess://、vless://、ss://、trojan:// 等节点链接，保存后自动启用。",
  subscription: "粘贴机场提供的订阅链接，获取节点后选择使用。",
};
const placeholders: Record<SourceMode, string> = {
  direct: "http://127.0.0.1:7890 或 socks5://…",
  node: "vmess://…、vless://…",
  subscription: "https://…",
};

function pastedMode(text: string, currentMode: SourceMode): SourceMode | null {
  if (/^(vmess|vless|ss|ssr|trojan|hysteria2?|hy2|tuic):\/\//i.test(text))
    return "node";
  if (/^socks(?:4a?|5h?):\/\//i.test(text)) return "direct";
  try {
    const value = new URL(text);
    if (!["http:", "https:"].includes(value.protocol)) return null;
    if (currentMode === "subscription") return "subscription";
    return value.pathname !== "/" || value.search ? "subscription" : "direct";
  } catch {
    return null;
  }
}

export function ProxyPanel({
  timezone,
  saved,
}: {
  timezone: string;
  saved: (value: ProxyState) => void;
}) {
  const data = useData<ProxyState>("/proxy", { interval: 10000 });
  const [mode, setMode] = useState<SourceMode>("direct");
  const [inputs, setInputs] = useState<Record<SourceMode, string>>({
    direct: "",
    node: "",
    subscription: "",
  });
  const [filter, setFilter] = useState("");
  const [feedback, setFeedback] = useState("");
  const [pending, setPending] = useState("");
  const [lastOperation, setLastOperation] = useState("");
  const initialized = useRef(false);
  const action = useAction();
  const current = data.value;
  const selected = current?.nodes.find(
    (node) => node.id === current.selected_node_id,
  );
  const selectedMode = modes.find((item) => item.value === mode)!;
  const currentMode = modes.find((item) => item.value === current?.mode);
  const alreadySaved =
    current?.configured &&
    (current.mode === mode ||
      (current.mode === "off" && current.saved_mode === mode));
  const restoring = current?.mode === "off" && alreadySaved;

  useEffect(() => {
    if (!initialized.current && current) {
      initialized.current = true;
      if (current.mode !== "off") setMode(current.mode);
      else if (current.saved_mode && current.saved_mode !== "off")
        setMode(current.saved_mode);
    }
  }, [current]);

  function switchMode(next: SourceMode) {
    initialized.current = true;
    setMode(next);
    setFeedback("");
    action.setError(null);
  }
  function tabKey(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next =
      event.key === "ArrowRight"
        ? (index + 1) % modes.length
        : event.key === "ArrowLeft"
          ? (index + modes.length - 1) % modes.length
          : event.key === "Home"
            ? 0
            : event.key === "End"
              ? modes.length - 1
              : null;
    if (next === null) return;
    event.preventDefault();
    switchMode(modes[next].value);
    event.currentTarget.parentElement
      ?.querySelectorAll<HTMLButtonElement>('[role="tab"]')
      [next]?.focus();
  }
  function paste(event: ClipboardEvent<HTMLInputElement>) {
    const text = event.clipboardData.getData("text").trim();
    const detected = pastedMode(text, mode);
    if (!detected || detected === mode) return;
    event.preventDefault();
    switchMode(detected);
    setInputs((previous) => ({ ...previous, [detected]: text }));
  }
  function change(
    operation: string,
    path: string,
    body: Record<string, unknown>,
    message: (value: ProxyState) => string,
    clearInput = false,
  ) {
    if (action.busy) return;
    setPending(operation);
    setLastOperation(operation);
    setFeedback("");
    void action
      .run(
        () => api<ProxyState>(path, { method: "POST", body }),
        (value) => {
          data.setValue(value);
          setFeedback(value.status === "error" ? "" : message(value));
          if (clearInput)
            setInputs((previous) => ({ ...previous, [mode]: "" }));
          saved(value);
        },
      )
      .finally(() => setPending(""));
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    const input = inputs[mode].trim();
    change(
      "save",
      "/proxy",
      {
        mode,
        ...(input ? { input } : {}),
        ...(mode === "subscription" && input ? { refresh: true } : {}),
      },
      (value) => {
        if (value.status === "starting") return "代理已保存，正在连接…";
        if (restoring && !input) return "已继续使用保存的代理。";
        return mode === "subscription"
          ? `订阅已保存，共 ${value.nodes.length} 个节点。`
          : mode === "node"
            ? "节点已导入并启用。"
            : "代理地址已保存。";
      },
      true,
    );
  }
  const nodes = (current?.nodes || []).filter((node) =>
    `${node.name} ${node.type}`
      .toLocaleLowerCase()
      .includes(filter.toLocaleLowerCase().trim()),
  );
  const busy = action.busy;

  return (
    <section className="proxy-panel" aria-label="搜索代理">
      <h3>搜索代理</h3>
      <p className="muted">
        搜索、公开发行、字幕和作品信息使用此代理。OpenList 和 MetaTube
        服务直接连接。
      </p>
      {current ? (
        <div className="proxy-current">
          <span
            className={`connection-dot ${current.status === "ready" ? "online" : ""}`}
          />
          <div>
            <strong>
              {current.mode === "off"
                ? "代理已停用"
                : current.status === "starting"
                  ? "正在连接代理…"
                  : current.status === "error"
                    ? "代理暂不可用"
                    : "代理已启用"}
            </strong>
            <span>
              {current.mode === "off"
                ? "直接连接搜索来源"
                : selected?.name || current.source_label || currentMode?.label}
            </span>
          </div>
          {current.mode !== "off" && (
            <Button
              kind="quiet"
              busy={busy && pending === "off"}
              disabled={busy}
              onClick={() =>
                change(
                  "off",
                  "/proxy",
                  { mode: "off" },
                  () => "代理已停用，搜索来源将直接连接。",
                )
              }
            >
              停用代理
            </Button>
          )}
        </div>
      ) : (
        <div className="loading">
          <span className="spinner" />
          正在读取代理设置…
        </div>
      )}
      <ErrorMessage error={data.error} />
      {Boolean(data.error) && (
        <Button kind="quiet" icon="refresh" onClick={data.reload}>
          重新读取
        </Button>
      )}
      <form onSubmit={submit} className="proxy-form">
        <div className="proxy-tabs" role="tablist" aria-label="代理来源">
          {modes.map((item, index) => (
            <button
              type="button"
              role="tab"
              key={item.value}
              aria-selected={mode === item.value}
              aria-controls={`proxy-source-${item.value}`}
              id={`proxy-tab-${item.value}`}
              tabIndex={mode === item.value ? 0 : -1}
              disabled={busy}
              onClick={() => switchMode(item.value)}
              onKeyDown={(event) => tabKey(event, index)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div
          role="tabpanel"
          id={`proxy-source-${mode}`}
          aria-labelledby={`proxy-tab-${mode}`}
        >
          <label>
            {selectedMode.field}
            <input
              type="password"
              value={inputs[mode]}
              autoComplete="off"
              spellCheck={false}
              disabled={busy}
              placeholder={
                alreadySaved ? "已保存，留空继续使用" : placeholders[mode]
              }
              onPaste={paste}
              onChange={(event) => {
                setInputs((previous) => ({
                  ...previous,
                  [mode]: event.target.value,
                }));
                setFeedback("");
              }}
            />
          </label>
          <p className="field-note">{hints[mode]}</p>
          {restoring && (
            <p className="field-note">
              已保存 {current.saved_source_label || selectedMode.label}
              ，留空即可重新启用。
            </p>
          )}
        </div>
        <div className="proxy-actions">
          <Button
            kind="primary"
            type="submit"
            busy={busy && pending === "save"}
            disabled={busy || (!inputs[mode].trim() && !alreadySaved)}
          >
            {restoring && !inputs[mode].trim()
              ? "继续使用"
              : mode === "node"
                ? "导入并使用"
                : mode === "subscription"
                  ? "保存并获取节点"
                  : "保存代理"}
          </Button>
          {restoring && mode === "subscription" && !inputs[mode].trim() && (
            <Button
              icon="refresh"
              busy={busy && pending === "refresh-direct"}
              disabled={busy}
              onClick={() =>
                change(
                  "refresh-direct",
                  "/proxy/refresh",
                  { direct: true },
                  (value) => `已直连更新订阅，共 ${value.nodes.length} 个节点。`,
                )
              }
            >
              直连更新订阅
            </Button>
          )}
          {current?.mode === mode && current?.configured && (
              <Button
                icon="refresh"
                busy={busy && pending === "test"}
                disabled={busy}
                onClick={() => change("test", "/proxy/test", {}, () => "")}
              >
                测试连接
              </Button>
            )}
        </div>
      </form>
      {current?.mode === "subscription" && mode === "subscription" && (
        <div className="proxy-nodes">
          <div className="proxy-node-heading">
            <div>
              <h4>
                订阅节点 <small>{current.nodes.length} 个</small>
              </h4>
              {current.last_refresh_at && (
                <p className="muted">
                  更新于 {formatTime(current.last_refresh_at, timezone)}
                </p>
              )}
            </div>
            <Button
              icon="refresh"
              busy={busy && pending === "refresh"}
              disabled={busy}
              onClick={() =>
                change(
                  "refresh",
                  "/proxy/refresh",
                  {},
                  (value) => `订阅已更新，共 ${value.nodes.length} 个节点。`,
                )
              }
            >
              更新订阅
            </Button>
          </div>
          <label className="proxy-node-filter">
            <Icon name="search" size={17} />
            <input
              aria-label="筛选节点"
              placeholder="按名称或类型筛选节点"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
          </label>
          {nodes.length ? (
            <ul className="proxy-node-list">
              {nodes.map((node) => {
                const using = node.id === current.selected_node_id;
                return (
                  <li key={node.id}>
                    <button
                      type="button"
                      className={`proxy-node ${using ? "selected" : ""}`}
                      aria-pressed={using}
                      aria-label={`${using ? "当前节点" : "使用节点"}：${node.name}`}
                      disabled={busy}
                      onClick={() => {
                        if (!using)
                          change(
                            "select",
                            "/proxy/select",
                            { node_id: node.id },
                            () => `已切换到 ${node.name}。`,
                          );
                      }}
                    >
                      <span className="proxy-node-mark">
                        {using && <Icon name="check" size={15} />}
                      </span>
                      <span className="proxy-node-copy">
                        <strong>{node.name}</strong>
                        <small>
                          <span>{node.type}</span>
                          {node.latency_ms != null && (
                            <span>{node.latency_ms} ms</span>
                          )}
                        </small>
                      </span>
                      <span className="proxy-node-label">
                        {using ? "正在使用" : "选用"}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="muted proxy-empty">
              {current.nodes.length
                ? "没有匹配的节点，换个筛选词。"
                : "订阅暂未返回节点，可以更新订阅或换一个链接。"}
            </p>
          )}
        </div>
      )}
      {current?.message && current.status === "error" && (
        <Message tone="warning">{current.message}</Message>
      )}
      {Boolean(current?.warnings?.length) && current?.mode !== "off" && (
        <Message tone="warning">{current?.warnings?.join(" ")}</Message>
      )}
      <ErrorMessage error={action.error} />
      {Boolean(action.error) &&
        current?.mode === "subscription" &&
        mode === "subscription" &&
        lastOperation === "refresh" && (
          <div className="proxy-actions">
            <Button
              icon="refresh"
              kind="quiet"
              busy={busy && pending === "refresh-direct"}
              disabled={busy}
              onClick={() =>
                change(
                  "refresh-direct",
                  "/proxy/refresh",
                  { direct: true },
                  (value) => `已直连更新订阅，共 ${value.nodes.length} 个节点。`,
                )
              }
            >
              节点失效？尝试直连更新订阅
            </Button>
          </div>
        )}
      {Boolean(action.error) &&
        current?.status === "ready" &&
        current.mode !== "off" && (
          <p className="field-note">
            当前仍使用{" "}
            {selected?.name || current.source_label || "已保存的代理"}。
          </p>
        )}
      {feedback && <Message tone="success">{feedback}</Message>}
      {current?.test && current.mode !== "off" && (
        <Message tone={current.test.ok ? "success" : "warning"}>
          {current.test.ok
            ? `连接正常${current.test.latency_ms != null ? `，延迟 ${current.test.latency_ms} ms` : ""}。`
            : current.test.message ||
              "代理连接未成功，请换一个节点或检查代理地址。"}
        </Message>
      )}
    </section>
  );
}
