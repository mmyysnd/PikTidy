import type { Page } from "@playwright/test";
import { defaultSettings } from "../src/types";
import type {
  Settings,
  ProxyState,
  SubtitleJob,
  Subscription,
  Task,
  Update,
  Work,
} from "../src/types";

export const resourceItems = [
  {
    id: "candidate-a",
    title: "ABF-306 [1080p]",
    provider_id: "sukebei",
    sources: ["sukebei"],
    size_bytes: 3_500_000_000,
    seeders: 52,
    downloads: 0,
    labels: ["1080p"],
    magnet_state: "ready",
  },
  {
    id: "candidate-b",
    title: "ABF-306 [720p]",
    provider_id: "nyaa",
    sources: ["nyaa"],
    size_bytes: 1_700_000_000,
    seeders: 19,
    downloads: null,
    labels: ["720p"],
    magnet_state: "ready",
  },
] as const;
export const knownWork: Work = {
  category: "av",
  title: "ABF-306",
  code: "ABF-306",
};
export const baseSettings: Settings = {
  ...defaultSettings,
  roots: {
    temp: "/PikPak/Temp",
    movie: "/PikPak/Movies",
    tv: "/PikPak/Series",
    av: "/PikPak/AV",
  },
  openlist_url: "http://cloud.fixture.invalid",
  token_configured: true,
  providers: ["sukebei", "nyaa"],
};

export async function fixture(
  page: Page,
  options: {
    cloud?: boolean;
    failFirstDownload?: boolean;
    subscriptions?: boolean;
    task?: Task;
    duplicate?: boolean;
    quick?: boolean;
    remote?: boolean;
    passwordConfigured?: boolean;
    proxy?: ProxyState;
    failProxyRefresh?: boolean;
    failProxySelect?: boolean;
    failProxyImport?: boolean;
    subscriptionChecks?: Record<
      string,
      { seen?: number; added?: number; code?: string; message?: string }
    >;
  } = {},
) {
  let settings = structuredClone(baseSettings);
  if (options.cloud === false)
    settings = {
      ...settings,
      openlist_url: "",
      token_configured: false,
      roots: { temp: "", movie: "", tv: "", av: "" },
    };
  if (options.quick) settings.quick_order_enabled = true;
  const calls: {
    path: string;
    method: string;
    body: any;
    key: string | null;
    csrf: string | null;
  }[] = [];
  const tasks: Task[] = options.task ? [structuredClone(options.task)] : [];
  const accepted = new Map<string, Task>();
  const jobs: SubtitleJob[] = [];
  const subscriptions: Subscription[] = options.subscriptions
    ? [
        {
          id: "sub-one",
          kind: "actor",
          provider: "r18dev",
          source_id: "示例演员",
          title: "示例演员",
          start_date: "2026-01-01",
          interval_minutes: 360,
        },
      ]
    : [];
  const updates: Update[] = options.subscriptions
    ? [
        {
          id: "update-one",
          state: "ready",
          title: "ABF-306 示例新作",
          release_date: "2026-11-28",
          work: knownWork,
          subscription_ids: ["sub-one"],
          candidates: resourceItems.map((item) => ({
            ...item,
            sources: [...item.sources],
            labels: [...item.labels],
          })),
        },
      ]
    : [];
  let didFail = false;
  let authenticated = true;
  let passwordConfigured = options.passwordConfigured || false;
  let password = "initial-passphrase";
  let proxy: ProxyState = options.proxy
    ? structuredClone(options.proxy)
    : { mode: "off", configured: false, status: "disabled", nodes: [] };
  const proxyInputs = new Map<string, string>();
  settings.proxy_configured = proxy.mode !== "off";
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.slice(4);
    const method = request.method();
    const body = request.postDataJSON() || {};
    calls.push({
      path,
      method,
      body,
      key: request.headers()["idempotency-key"] || null,
      csrf: request.headers()["x-csrf-token"] || null,
    });
    const json = (value: unknown, status = 200) =>
      route.fulfill({ status, json: value });
    if (path === "/login") {
      if (body.password !== password)
        return json({ code: "WRONG_PASSWORD", message: "密码不正确。" }, 401);
      authenticated = true;
    }
    if (path === "/session" || path === "/login")
      return json({
        authenticated: options.remote ? authenticated : true,
        local_mode: !options.remote,
        csrf_token: "fixture-csrf",
        password_configured: passwordConfigured,
      });
    if (path === "/password") {
      if (
        options.remote &&
        passwordConfigured &&
        body.current_password !== password
      )
        return json(
          { code: "WRONG_PASSWORD", message: "当前密码不正确。" },
          401,
        );
      password = body.new_password;
      passwordConfigured = true;
      if (options.remote) authenticated = false;
      return json({ password_configured: true });
    }
    if (path === "/logout") {
      authenticated = false;
      return json({ authenticated: false });
    }
    if (path === "/status") {
      const connected = Boolean(settings.token_configured);
      const activeCount = tasks.filter((task) => task.active).length;
      const reviewCount = tasks.filter(
        (task) => task.state === "needs_review" || task.cleanup_status === "failed",
      ).length;
      return json({
        ready: connected,
        connected,
        active: activeCount,
        needs_attention: reviewCount,
      });
    }
    if (path === "/settings") {
      if (method === "PATCH") {
        const { token, proxy, tmdb_key, metatube_token, ...publicFields } =
          body;
        settings = { ...settings, ...publicFields };
        if (proxy !== undefined) settings.proxy_configured = Boolean(proxy);
        if (tmdb_key !== undefined)
          settings.tmdb_configured = Boolean(tmdb_key);
        if (metatube_token !== undefined)
          settings.metatube_token_configured = Boolean(metatube_token);
      }
      return json(settings);
    }
    if (path === "/proxy") {
      if (method === "POST") {
        if (body.mode === "off") {
          proxy = {
            ...proxy,
            mode: "off",
            status: "disabled",
            saved_mode: proxy.mode !== "off" ? proxy.mode : proxy.saved_mode,
            saved_source_label: proxy.source_label || proxy.saved_source_label,
          };
          settings.proxy_configured = false;
        } else {
          if (options.failProxyImport && body.input === "vless://bad-fixture")
            return json(
              {
                code: "INVALID_NODE",
                message: "节点链接未能识别，请检查完整链接。",
              },
              422,
            );
          if (
            !body.input &&
            !proxyInputs.has(body.mode) &&
            proxy.mode !== body.mode &&
            proxy.saved_mode !== body.mode
          )
            return json(
              {
                code: "PROXY_INPUT_REQUIRED",
                message: "请粘贴代理地址或节点链接。",
              },
              422,
            );
          if (
            !body.input &&
            proxy.mode === "off" &&
            proxy.saved_mode === body.mode
          ) {
            proxy = {
              ...proxy,
              mode: body.mode,
              status: "ready",
              source_label: proxy.saved_source_label || undefined,
            };
            settings.proxy_configured = true;
            return json(proxy);
          }
          if (body.input) proxyInputs.set(body.mode, body.input);
          proxy = {
            mode: body.mode,
            configured: true,
            status: "ready",
            source_label:
              body.mode === "direct"
                ? "本机 HTTP 代理"
                : body.mode === "node"
                  ? "个人节点"
                  : "机场订阅",
            nodes:
              body.mode === "direct"
                ? []
                : body.mode === "node"
                  ? [{ id: "single-node", name: "个人节点", type: "vless" }]
                  : [
                      { id: "hong-kong", name: "香港 01", type: "vmess" },
                      { id: "tokyo", name: "日本 东京", type: "vless" },
                      { id: "singapore", name: "新加坡 02", type: "trojan" },
                    ],
            selected_node_id:
              body.mode === "direct"
                ? null
                : body.mode === "node"
                  ? "single-node"
                  : "hong-kong",
            last_refresh_at:
              body.mode === "subscription" ? "2026-12-03T04:00:00Z" : undefined,
          };
          settings.proxy_configured = true;
        }
      }
      return json(proxy);
    }
    if (path === "/proxy/refresh") {
      if (options.failProxyRefresh && !body.direct)
        return json(
          {
            code: "SUBSCRIPTION_UNAVAILABLE",
            message: "订阅暂时无法获取，请稍后更新。",
          },
          502,
        );
      if (proxy.mode === "off" && proxy.saved_mode === "subscription") {
        proxy.mode = "subscription";
        proxy.status = "ready";
        proxy.source_label = proxy.saved_source_label || "机场订阅";
        settings.proxy_configured = true;
      }
      proxy.nodes = [
        ...proxy.nodes,
        { id: "new-hong-kong", name: "香港 02", type: "ss" },
      ];
      proxy.last_refresh_at = "2026-12-03T04:05:00Z";
      return json(proxy);
    }
    if (path === "/proxy/select") {
      if (options.failProxySelect && body.node_id === "singapore")
        return json(
          {
            code: "NODE_UNAVAILABLE",
            message: "所选节点暂时无法连接，请选择其他节点。",
          },
          502,
        );
      proxy.selected_node_id = body.node_id;
      proxy.test = null;
      return json(proxy);
    }
    if (path === "/proxy/test") {
      proxy.test = { ok: true, latency_ms: 87 };
      const node = proxy.nodes.find(
        (item) => item.id === proxy.selected_node_id,
      );
      if (node) node.latency_ms = 87;
      return json(proxy);
    }
    if (path === "/cloud/connect") {
      settings = {
        ...settings,
        openlist_url: body.openlist_url,
        token_configured: true,
        roots: body.roots,
      };
      return json({
        settings,
        inspection: {
          account: { username: "个人云盘", base_path: "/" },
          version: "v4.1",
        },
      });
    }
    if (path === "/cloud/test")
      return json({
        account: { username: "个人云盘", base_path: "/" },
        version: "v4.1",
      });
    if (path === "/cloud/browse") {
      const path = body.path || "/";
      const items =
        path === "/"
          ? [{ name: "PikPak", path: "/PikPak" }]
          : path === "/PikPak"
            ? ["Temp", "Movies", "Series", "AV"].map((name) => ({
                name,
                path: `/PikPak/${name}`,
              }))
            : [];
      return json({
        path,
        parent:
          path === "/" ? null : path.split("/").slice(0, -1).join("/") || "/",
        items,
        account: { username: "个人云盘", base_path: "/" },
      });
    }
    if (path === "/naming/preview")
      return json({
        work_dir: "/命名示例/作品",
        file_dir: "/命名示例/作品",
        file_path: `/命名示例/${body.work.title}${body.work.tags?.length ? ` - [${body.work.tags.join("][")}]` : ""}.mp4`,
      });
    if (path === "/magnets/parse") {
      const seen = new Set<string>();
      return json({
        items: body.text
          .split(/\r?\n/)
          .filter((line: string) => line.trim())
          .map((line: string, index: number) => {
            if (!line.startsWith("magnet:?"))
              return { valid: false, line: index + 1, error: "请使用磁力链接" };
            const values = new URLSearchParams(line.slice(8));
            const hash = values.get("xt") || "";
            const duplicate = seen.has(hash);
            seen.add(hash);
            return {
              valid: true,
              duplicate,
              line: index + 1,
              magnet: line,
              work: {
                category: "movie",
                title: values.get("dn") || "示例电影",
              },
            };
          }),
      });
    }
    if (path === "/search")
      return json({
        items: resourceItems,
        providers: [
          { id: "sukebei", status: "ok" },
          { id: "nyaa", status: "ok" },
        ],
        next_cursor: body.cursor ? null : "page-two",
      });
    if (path === "/downloads/prepare") {
      const work = { ...knownWork, ...body.work };
      const root =
        settings.roots[work.category as keyof Settings["roots"]] || "/待设置";
      const dir =
        body.target_mode === "flat"
          ? root
          : body.target_dir || `${root}/${work.code || work.title}`;
      const tag = work.tags?.length ? ` - [${work.tags.join("][")}]` : "";
      return json({
        work,
        target: {
          work_dir: dir,
          file_dir: dir,
          file_path: `${dir}/${work.code || work.title}${tag}${work.suffix ? ` - ${work.suffix}` : ""}.mp4`,
        },
        duplicates: options.duplicate
          ? [
              {
                kind: "file",
                message: "已有这部作品的另一版本",
                path: `${root}/ABF-306/ABF-306.mp4`,
              },
            ]
          : [],
        can_download: Boolean(
          settings.openlist_url &&
            settings.token_configured &&
            settings.roots.temp &&
            settings.roots[work.category as keyof Settings["roots"]],
        ),
        warnings: [],
      });
    }
    if (path === "/downloads") {
      if (options.duplicate && body.quick && !body.allow_duplicate) {
        const work = { ...knownWork, ...body.work };
        const root = settings.roots[work.category as keyof Settings["roots"]];
        return json(
          {
            code: "DUPLICATE_FOUND",
            message: "已有这部作品的另一版本，请选择是否下载新版本。",
            details: {
              work,
              target: {
                work_dir: `${root}/${work.code || work.title}`,
                file_dir: `${root}/${work.code || work.title}`,
              },
              duplicates: [
                {
                  kind: "file",
                  message: "已有这部作品的另一版本",
                  path: `${root}/ABF-306/ABF-306.mp4`,
                },
              ],
              can_download: true,
              warnings: [],
            },
          },
          409,
        );
      }
      const key = request.headers()["idempotency-key"] || "missing";
      let task = accepted.get(key);
      if (!task) {
        task = {
          id: `task-${tasks.length + 1}`,
          title: body.work?.title || "ABF-306",
          category: body.work?.category || "av",
          work: body.work || knownWork,
          active: true,
          state: "downloading",
          progress: 36,
          created_at: "2026-12-02T12:00:00Z",
          updated_at: "2026-12-02T12:01:00Z",
          task_dir: `/PikPak/Temp/task-${tasks.length + 1}`,
          events: [{ at: "2026-12-02T12:00:00Z", message: "下载已受理" }],
        };
        accepted.set(key, task);
        tasks.unshift(task);
        if (body.update_id) {
          const update = updates.find((item) => item.id === body.update_id);
          if (update) {
            update.state = "queued";
            update.orders = [
              ...(update.orders || []),
              {
                task_id: task.id,
                task_state: task.state,
                candidate_id: body.candidate_id,
              },
            ];
            update.task_id = task.id;
          }
        }
      }
      if (options.failFirstDownload && !didFail) {
        didFail = true;
        return route.abort("failed");
      }
      return json(task);
    }
    if (path === "/tasks") return json({ items: tasks });
    if (path === "/subscriptions") {
      if (method === "POST")
        subscriptions.push({ id: `sub-${subscriptions.length + 1}`, ...body });
      return json(
        method === "POST"
          ? subscriptions.at(-1)
          : {
              items: subscriptions,
              automatic: true,
              health: [
                {
                  provider: "r18dev",
                  status: "ready",
                  snapshot_date: "2026-12-01",
                },
                ...subscriptions
                  .filter((rule) => rule.last_check?.status === "failed")
                  .map((rule) => ({
                    provider: rule.provider,
                    status:
                      rule.last_check?.code === "blocked"
                        ? "blocked"
                        : "failed",
                    message: rule.last_check?.message,
                  })),
              ],
            },
      );
    }
    if (path === "/subscriptions/check-all") {
      const summary = {
        checked: 0,
        failed: 0,
        skipped: 0,
        added: 0,
        items: [] as any[],
      };
      for (const rule of subscriptions) {
        const outcome = options.subscriptionChecks?.[rule.id] || {
          seen: 1,
          added: 0,
        };
        const status = rule.paused
          ? "paused"
          : rule.checking
            ? "checking"
            : outcome.code
              ? "failed"
              : "ok";
        summary.items.push({
          subscription_id: rule.id,
          title: rule.title || rule.source_title || rule.source_id,
          provider: rule.provider,
          status,
          ...outcome,
        });
        if (status === "paused" || status === "checking") summary.skipped++;
        else {
          if (status === "failed") summary.failed++;
          else {
            summary.checked++;
            summary.added += outcome.added || 0;
          }
          rule.last_check = {
            status,
            provider: rule.provider,
            source_id: rule.source_id,
            ...outcome,
            at: 1796270400,
          };
          rule.last_success_at =
            status === "ok" ? 1796270400 : rule.last_success_at;
          rule.next_refresh_at = 1796274000;
        }
      }
      return json(summary);
    }
    if (path.startsWith("/subscriptions/")) {
      const id = path.split("/")[2];
      const index = subscriptions.findIndex((item) => item.id === id);
      if (method === "DELETE") {
        for (let idx = updates.length - 1; idx >= 0; idx -= 1) {
          const item = updates[idx];
          if (!item.subscription_ids.includes(id)) continue;
          item.subscription_ids = item.subscription_ids.filter(
            (value) => value !== id,
          );
          if (!item.subscription_ids.length) {
            updates.splice(idx, 1);
          } else {
            item.source_subscriptions = item.source_subscriptions?.map(
              (origin) =>
                origin.subscription_id === id
                  ? { ...origin, removed: true }
                  : origin,
            );
          }
        }
        subscriptions.splice(index, 1);
        return route.fulfill({ status: 204 });
      }
      if (method === "PATCH") {
        subscriptions[index] = { ...subscriptions[index], ...body };
        return json(subscriptions[index]);
      }
      if (path.endsWith("/check")) {
        const rule = subscriptions[index];
        const outcome = options.subscriptionChecks?.[id] || {
          seen: 1,
          added: 0,
        };
        rule.last_check = {
          status: outcome.code ? "failed" : "ok",
          provider: rule.provider,
          source_id: rule.source_id,
          ...outcome,
          at: 1796270400,
        };
        rule.next_refresh_at = 1796274000;
        if (outcome.code)
          return json({ code: outcome.code, message: outcome.message }, 502);
        rule.last_success_at = 1796270400;
        return json({ subscription: rule, ...outcome });
      }
    }
    if (path === "/updates") {
      const params = new URL(request.url()).searchParams;
      const state = params.get("state");
      const sub = params.get("subscription_id");
      const items = updates.filter(
        (item) =>
          (!state ||
            (state === "pending" &&
              ["ready", "waiting_candidates"].includes(item.state)) ||
            item.state === state) &&
          (!sub || item.subscription_ids.includes(sub)),
      );
      return json({ items, total: items.length });
    }
    if (path.startsWith("/updates/")) {
      const update = updates.find((item) => item.id === path.split("/")[2])!;
      if (path.endsWith("/search")) {
        update.search_query = body.query || "";
      } else if (path.endsWith("/ignore"))
        update.state = body.state || "ignored";
      return json(update);
    }
    const match = /^\/tasks\/([^/]+)(.*)$/.exec(path);
    if (match) {
      const task = tasks.find((item) => item.id === match[1]);
      if (!task)
        return json({ code: "TASK_MISSING", message: "任务不存在。" }, 404);
      const action = match[2];
      if (!action) return json(task);
      if (action === "/retry") {
        task.state = "downloading";
        return json(task);
      }
      if (action === "/rebind") {
        if (
          ["CONNECTION_CHANGED", "cloud_connection_changed"].includes(
            task.error?.code || "",
          )
        ) {
          task.error = undefined;
          task.message = "已确认当前 OpenList 挂载，点击继续处理可恢复任务。";
        }
        task.can_rebind = false;
        return json(task);
      }
      if (action === "/skip") {
        task.state = "skipped";
        task.active = false;
        return json(task);
      }
      if (action === "/hide") {
        task.hidden = true;
        return json(task);
      }
      if (action === "/cleanup") {
        if (body.action === "preview")
          return json({
            paths: ["/PikPak/Temp/old-task/readme.txt"],
            retained: [],
          });
        task.deleted = body.paths;
        return json(task);
      }
      if (action === "/review") {
        task.state = "completed";
        task.active = false;
        task.files = (task.plan?.moves || []).filter(
          (move) =>
            move.kind === "subtitle" || body.video_paths.includes(move.source),
        );
        task.archived_segment_groups = [
          {
            id: "group-one",
            paths: task.files
              .filter((file) => file.kind === "video")
              .map((file) => file.target),
          },
        ];
        return json(task);
      }
      if (action === "/reorder") {
        task.archived_segment_groups![0].paths = body.paths;
        return json(task);
      }
      if (action === "/subtitles")
        return json({
          language:
            new URL(request.url()).searchParams.get("language") || "zh-CN",
          items: jobs,
        });
      if (action === "/subtitles/search") {
        const path =
          body.video_path ||
          task.files?.find((file) => file.kind === "video")?.target ||
          "/PikPak/AV/ABF-306/ABF-306 - [1080p].mp4";
        let job = jobs.find(
          (item) =>
            item.video_path === path &&
            item.language === (body.language || "zh-CN"),
        );
        if (!job) {
          job = {
            id: `subtitle-${jobs.length + 1}`,
            video_path: path,
            language: body.language || "zh-CN",
            state: "ready",
            candidates: [],
          };
          jobs.push(job);
        }
        if (!body.local_only)
          job.candidates = [
            {
              id: "sub-candidate",
              title: "ABF-306 原始字幕标题 [1080p]",
              source_note: "站点原始说明",
              downloads: 1200,
              likes: 12,
              dislikes: 0,
              match: "完全匹配",
              target: path.replace(/\.[^.]+$/, ".zh-CN.srt"),
            },
          ];
        return json({ language: job.language, items: jobs });
      }
      const subtitleMatch =
        /^\/subtitles\/([^/]+)\/(apply|check|download|reset)$/.exec(action);
      if (subtitleMatch) {
        const job = jobs.find((item) => item.id === subtitleMatch[1])!;
        if (subtitleMatch[2] === "download")
          return route.fulfill({
            body: "1\n00:00:00,000 --> 00:00:01,000\n示例字幕\n",
            headers: {
              "Content-Type": "application/octet-stream",
              "Content-Disposition":
                "attachment; filename*=UTF-8''ABF-306%20-%20%5B1080p%5D.zh-CN.srt",
            },
          });
        if (subtitleMatch[2] === "reset") {
          job.state = job.candidates?.length ? "ready" : "idle";
          job.can_reset = false;
          job.message = "已重置上次上传记录，可以重新选择字幕或上传本机字幕";
          return json(job);
        }
        job.state = "saved";
        job.target = job.video_path.replace(
          /\.[^.]+$/,
          `.${job.language}.srt`,
        );
        return json(job);
      }
    }
    return json(
      { code: "FIXTURE_MISSING_ROUTE", message: `未定义测试路径 ${path}` },
      404,
    );
  });
  return {
    calls,
    tasks,
    jobs,
    subscriptions,
    updates,
    accepted,
    get proxy() {
      return proxy;
    },
    get settings() {
      return settings;
    },
  };
}
