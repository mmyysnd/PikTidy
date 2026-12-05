import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { api } from "./api";
import { useAction } from "./hooks";
import { Icon } from "./icons";
import { categoryNames } from "./types";
import type { Browse, Category, Inspection, Settings } from "./types";
import { Button, Dialog, Empty, ErrorMessage, Message } from "./ui";

type Connection = { openlist_url?: string; token?: string };

export function DirectoryBrowser({
  initial = "/",
  connection,
  choose,
  close,
}: {
  initial?: string;
  connection?: Connection;
  choose: (path: string) => void;
  close: () => void;
}) {
  const [path, setPath] = useState(initial || "/");
  const [data, setData] = useState<Browse | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    const controller = new AbortController();
    setData(null);
    setBusy(true);
    setError(null);
    void api<Browse>("/cloud/browse", {
      method: "POST",
      body: { path, ...connection },
      signal: controller.signal,
    })
      .then((next) => {
        if (!controller.signal.aborted) setData(next);
      })
      .catch((failure) => {
        if (!controller.signal.aborted) {
          setData(null);
          setError(failure);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setBusy(false);
      });
    return () => controller.abort();
  }, [path, connection]);
  const actualPath = data?.path || path;
  return (
    <Dialog
      title="选择云盘目录"
      close={close}
      footer={
        <>
          <span className="selected-directory">{actualPath}</span>
          <Button
            kind="primary"
            icon="check"
            disabled={!data || busy}
            onClick={() => choose(actualPath)}
          >
            选择这个目录
          </Button>
        </>
      }
    >
      <div className="browser-heading">
        <Button
          kind="quiet"
          icon="back"
          disabled={busy || !data?.parent}
          onClick={() => {
            if (data?.parent) setPath(data.parent);
          }}
        >
          上一级
        </Button>
        <span>{data?.account?.username || "云盘"}</span>
      </div>
      <p className="path browser-path">{actualPath}</p>
      <ErrorMessage error={error} />
      {busy ? (
        <div className="loading">
          <span className="spinner" />
          正在读取目录…
        </div>
      ) : data?.items?.length ? (
        <ul className="directory-list">
          {data.items.map((item) => (
            <li key={item.path}>
              <button type="button" onClick={() => setPath(item.path)}>
                <Icon name="folder" />
                <span>{item.name}</span>
                <Icon name="chevron" size={16} />
              </button>
            </li>
          ))}
        </ul>
      ) : (
        !error && (
          <Empty title="这里没有子文件夹">
            可以选择当前目录，或返回上一级。
          </Empty>
        )
      )}
    </Dialog>
  );
}

export function CloudForm({
  initial,
  saved,
  preferredCategory,
}: {
  initial: Settings;
  saved: (value: Settings) => void;
  preferredCategory?: Category;
}) {
  const [address, setAddress] = useState(initial.openlist_url || "");
  const [token, setToken] = useState("");
  const [clearToken, setClearToken] = useState(false);
  const [roots, setRoots] = useState(initial.roots);
  const [browse, setBrowse] = useState<keyof Settings["roots"] | null>(null);
  const [inspection, setInspection] = useState<Inspection | null>(null);
  const [feedback, setFeedback] = useState("");
  const [warning, setWarning] = useState("");
  const action = useAction();
  const test = useAction();
  const connection: Connection = {
    openlist_url: address.trim(),
    ...(clearToken ? { token: "" } : token ? { token } : {}),
  };
  const signature = JSON.stringify(connection);
  const [browserConnection, setBrowserConnection] =
    useState<Connection>(connection);
  useEffect(() => {
    setBrowserConnection(JSON.parse(signature) as Connection);
  }, [signature]);

  function submit(event: FormEvent) {
    event.preventDefault();
    setFeedback("");
    setWarning("");
    void action.run(
      () =>
        api<{ settings: Settings; inspection?: Inspection; warning?: string }>(
          "/cloud/connect",
          { method: "POST", body: { ...connection, roots } },
        ),
      (result) => {
        setToken("");
        setClearToken(false);
        setInspection(result.inspection || null);
        setFeedback("云盘与存放目录已保存。");
        setWarning(result.warning || result.inspection?.warning || "");
        saved(result.settings);
      },
    );
  }
  const categories = (
    preferredCategory
      ? [
          preferredCategory,
          ...(["movie", "tv", "av"] as Category[]).filter(
            (item) => item !== preferredCategory,
          ),
        ]
      : ["movie", "tv", "av"]
  ) as Category[];
  return (
    <form className="cloud-form" onSubmit={submit}>
      <div className="section-title">
        <Icon name="cloud" />
        <div>
          <h3>连接自己的云盘</h3>
          <p>使用 OpenList 中的 PikPak 挂载下载和整理。</p>
        </div>
      </div>
      <div className="form-grid">
        <label className="full">
          OpenList 地址
          <input
            type="url"
            required
            value={address}
            autoComplete="url"
            placeholder="http://127.0.0.1:5244"
            onChange={(event) => setAddress(event.target.value)}
          />
        </label>
        <label className="full">
          OpenList Token
          <div className="secret-control">
            <input
              type="password"
              autoComplete="off"
              value={token}
              placeholder={
                clearToken
                  ? "保存后将清除已保存 Token"
                  : initial.token_configured && !token
                    ? "已保存，留空保持"
                    : "粘贴 OpenList Token"
              }
              onChange={(event) => {
                setToken(event.target.value);
                if (event.target.value) setClearToken(false);
              }}
            />
            {initial.token_configured && (
              <Button
                kind="quiet"
                onClick={() => {
                  if (clearToken) {
                    setClearToken(false);
                  } else {
                    setToken("");
                    setClearToken(true);
                  }
                }}
              >
                {clearToken ? "撤销清除" : "清除"}
              </Button>
            )}
          </div>
        </label>
      </div>
      <div className="connection-test">
        <Button
          icon="refresh"
          busy={test.busy}
          disabled={!address.trim()}
          onClick={() =>
            void test.run(
              () =>
                api<Inspection>("/cloud/test", {
                  method: "POST",
                  body: connection,
                }),
              setInspection,
            )
          }
        >
          测试连接
        </Button>
        {inspection?.account && (
          <span className="connection-account">
            {inspection.account.username}{" "}
            <span className="muted">
              账号根目录 {inspection.account.base_path || "/"}
            </span>
          </span>
        )}
      </div>
      <ErrorMessage error={test.error} />
      <div className="form-section">
        <h3>下载后放到哪里</h3>
        <p className="muted">
          选择要使用的分类，不用的可以留空。临时下载目录和成品目录分开。
        </p>
        <div className="form-grid">
          {(["temp", ...categories] as (Category | "temp")[]).map((key) => (
            <label className="full" key={key}>
              {key === "temp" ? "临时下载目录" : `${categoryNames[key]}目录`}
              {key !== "temp" && <span className="optional">可选</span>}
              <div className="directory-field">
                <input
                  aria-label={
                    key === "temp"
                      ? "临时下载目录"
                      : `${categoryNames[key]}目录`
                  }
                  required={key === "temp"}
                  value={roots[key] || ""}
                  placeholder={
                    key === "temp"
                      ? "选择临时下载文件夹"
                      : "选择此分类的存放文件夹"
                  }
                  spellCheck={false}
                  onChange={(event) =>
                    setRoots((prior) => ({
                      ...prior,
                      [key]: event.target.value,
                    }))
                  }
                />
                <Button
                  icon="folder"
                  aria-label={`选择${key === "temp" ? "临时下载" : categoryNames[key]}目录`}
                  disabled={!address.trim()}
                  onClick={() => setBrowse(key)}
                >
                  浏览
                </Button>
              </div>
            </label>
          ))}
        </div>
      </div>
      <ErrorMessage error={action.error} />
      {feedback && <Message tone="success">{feedback}</Message>}
      {warning && <Message tone="warning">{warning}</Message>}
      <div className="form-actions">
        <Button type="submit" kind="primary" icon="check" busy={action.busy}>
          保存云盘与目录
        </Button>
      </div>
      {browse && (
        <DirectoryBrowser
          connection={browserConnection}
          initial={roots[browse] || "/"}
          close={() => setBrowse(null)}
          choose={(path) => {
            setRoots((prior) => ({ ...prior, [browse]: path }));
            setBrowse(null);
          }}
        />
      )}
    </form>
  );
}
