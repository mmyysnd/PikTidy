import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { fixture } from "./fixture";

async function fits(page: Page) {
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
}

test("订阅可直接编辑完整偏好，删除时移除孤立条目并说明任务与已拥有保留", async ({
  page,
}, info) => {
  const data = await fixture(page, { subscriptions: true });
  Object.assign(data.subscriptions[0], {
    title: "收藏演员",
    exclude: ["vr"],
    interval_minutes: 720,
  });
  data.updates[0].source_subscriptions = [
    {
      subscription_id: "sub-one",
      title: "收藏演员",
      provider: "r18dev",
      source_id: "示例演员",
    },
  ];
  await page.goto("/#updates");
  await page
    .locator(".subscription-select")
    .filter({ hasText: "收藏演员" })
    .click();
  const current = page.getByRole("region", { name: "当前订阅" });
  await expect(page.locator(".follow-heading")).toContainText(
    "发行来源：R18.dev · 示例演员",
  );
  await current.getByRole("button", { name: "编辑订阅", exact: true }).click();
  const editor = page.getByRole("dialog", { name: "编辑订阅", exact: true });
  await expect(editor.getByLabel("演员姓名", { exact: true })).toHaveValue(
    "示例演员",
  );
  await expect(
    editor.getByRole("combobox", { name: "来源", exact: true }),
  ).toHaveValue("r18dev");
  await expect(editor.getByLabel("从哪天开始", { exact: true })).toHaveValue(
    "2026-01-01",
  );
  await expect(
    editor.getByLabel("检查间隔（分钟）", { exact: true }),
  ).toHaveValue("720");
  await expect(editor.getByLabel("VR", { exact: true })).toBeChecked();
  await expect(editor.getByLabel("预告", { exact: true })).not.toBeChecked();
  await editor
    .getByRole("combobox", { name: "来源", exact: true })
    .selectOption("metatube");
  await expect(editor.getByLabel("演员姓名", { exact: true })).toHaveValue(
    "示例演员",
  );
  await editor.getByLabel("显示名称", { exact: false }).fill("");
  await editor.getByLabel("从哪天开始", { exact: true }).fill("2026-11-01");
  await editor.getByRole("button", { name: "保存订阅", exact: true }).click();
  await expect(editor).toHaveCount(0);
  expect(
    data.calls.find(
      (call) =>
        call.path === "/subscriptions/sub-one" && call.method === "PATCH",
    )?.body,
  ).toMatchObject({
    title: "",
    provider: "metatube",
    source_id: "示例演员",
    start_date: "2026-11-01",
    interval_minutes: 720,
    exclude: ["vr"],
  });
  await expect(page.locator(".follow-heading")).toContainText(
    "发行来源：MetaTube",
  );
  await current.getByRole("button", { name: "删除订阅", exact: true }).click();
  const confirmation = page.getByRole("dialog", {
    name: "删除订阅",
    exact: true,
  });
  await expect(confirmation).toContainText(
    "停止检查并移除仅属于这条订阅的追更条目；下载任务与已拥有记录仍保留，重新添加对应订阅后会恢复。",
  );
  expect(data.calls.filter((call) => call.method === "DELETE")).toHaveLength(0);
  await confirmation.getByRole("button", { name: "取消", exact: true }).click();
  expect(data.subscriptions).toHaveLength(1);
  await current.getByRole("button", { name: "删除订阅", exact: true }).click();
  await page
    .getByRole("dialog", { name: "删除订阅", exact: true })
    .getByRole("button", { name: "删除订阅", exact: true })
    .click();
  await expect.poll(() => data.subscriptions.length).toBe(0);
  expect(data.updates).toHaveLength(0);
  await expect(
    page.getByRole("heading", { name: "ABF-306 示例新作", exact: true }),
  ).toHaveCount(0);
  await page.screenshot({
    path: info.outputPath("subscription-history.png"),
    fullPage: true,
  });
  await fits(page);
});

test("重新搜索出的同磁力版本凭 infohash 也能识别已有下单并显示查看任务", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true });
  const update = data.updates[0];
  update.state = "archived";
  update.candidates[0] = {
    ...update.candidates[0],
    id: "new-cand-id",
    infohash: "a".repeat(40),
  };
  update.orders = [
    {
      task_id: "restored-task",
      task_state: "completed",
      candidate_id: "old-cand-id-before-delete",
      infohash: "a".repeat(40),
      provider_id: "sukebei",
    },
  ];
  await page.goto("/#updates");
  await page
    .getByRole("combobox", { name: "显示", exact: true })
    .selectOption("archived");
  await page.getByRole("button", { name: "选择版本", exact: true }).click();
  const rows = page.locator(".resource-list > li");
  await expect(rows).toHaveCount(2);
  const matched = rows.filter({ hasText: "1080p" });
  await expect(
    matched.getByRole("link", { name: "查看任务", exact: true }),
  ).toHaveAttribute("href", "#tasks/restored-task");
  await expect(
    matched.getByRole("button", { name: "下载", exact: true }),
  ).toHaveCount(0);
  await expect(
    rows.filter({ hasText: "720p" }).getByRole("button", { name: "下载", exact: true }),
  ).toBeVisible();
  await fits(page);
});

test("添加订阅说明实际发行来源，空显示名称可保存", async ({ page }) => {
  const data = await fixture(page);
  await page.goto("/#updates");
  await page.getByRole("button", { name: "添加订阅", exact: true }).click();
  const editor = page.getByRole("dialog", { name: "添加订阅", exact: true });
  await expect(editor).toContainText("这条订阅从 R18.dev 读取发行");
  await editor.getByLabel("演员姓名", { exact: true }).fill("新演员");
  await editor.getByRole("button", { name: "保存订阅", exact: true }).click();
  await expect(editor).toHaveCount(0);
  expect(data.subscriptions[0].title).toBe("");
  await page.getByRole("button", { name: "新演员", exact: false }).click();
  await expect(page.getByRole("region", { name: "当前订阅" })).toContainText(
    "尚无检查记录",
  );
  await fits(page);
});

test("检查全部逐条显示真实来源、成功新增、失败原因和暂停跳过", async ({
  page,
}, info) => {
  const data = await fixture(page, {
    subscriptions: true,
    subscriptionChecks: {
      "sub-one": { seen: 12, added: 2 },
      "sub-meta": {
        code: "blocked",
        message: "FANZA 拒绝该 MetaTube 实例所在地区的访问。",
      },
    },
  });
  data.subscriptions.push({
    id: "sub-meta",
    kind: "actor",
    provider: "metatube",
    source_id: "另一演员",
    title: "另一演员",
    interval_minutes: 360,
  });
  data.subscriptions.push({
    id: "sub-paused",
    kind: "series",
    provider: "bangumi",
    source_id: "10380",
    title: "暂停动画",
    paused: true,
  });
  await page.goto("/#updates");
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  const results = page.getByRole("region", { name: "本次检查结果" });
  await expect(results).toContainText("检查完成：1 条成功，1 条失败");
  await expect(results).toContainText("1 条订阅已暂停或正在检查，已跳过。");
  await expect(results.locator(".check-result-ok")).toContainText("R18.dev");
  await expect(results.locator(".check-result-ok")).toContainText(
    "读取 12 条发行，新增 2 条。",
  );
  await expect(results.locator(".check-result-failed")).toContainText(
    "MetaTube",
  );
  await expect(results.locator(".check-result-failed")).toContainText(
    "FANZA 拒绝该 MetaTube 实例所在地区的访问。",
  );
  await expect(results.locator(".message-warning")).toBeVisible();
  await expect(results.locator(".message-success")).toHaveCount(0);
  await page.screenshot({
    path: info.outputPath("subscription-check-results.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "另一演员", exact: false }).click();
  const current = page.getByRole("region", { name: "当前订阅" });
  await expect(current).toContainText("来源受阻");
  await expect(current).toContainText(
    "FANZA 拒绝该 MetaTube 实例所在地区的访问。",
  );
  await expect(current).toContainText("来源受阻，自动检查已暂缓。");
  await expect(page.getByRole("region", { name: "本次检查结果" })).toHaveCount(
    0,
  );
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  await expect(
    page
      .getByRole("region", { name: "本次检查结果" })
      .locator(".message-error"),
  ).toBeVisible();
  expect(
    data.calls.filter((call) => call.path === "/subscriptions/check-all"),
  ).toHaveLength(1);
  expect(
    data.calls.filter((call) => call.path === "/subscriptions/sub-meta/check"),
  ).toHaveLength(1);
  await fits(page);
});

test("暂停的订阅不会伪装成零条成功，仍可手动检查", async ({ page }) => {
  const data = await fixture(page, { subscriptions: true });
  data.subscriptions[0].paused = true;
  await page.goto("/#updates");
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  const results = page.getByRole("region", { name: "本次检查结果" });
  await expect(results).toContainText("没有需要检查的订阅");
  await expect(results).toContainText("已暂停，跳过");
  await expect(results.locator(".message-success")).toHaveCount(0);
  await page
    .locator(".subscription-select")
    .filter({ hasText: "示例演员" })
    .click();
  await expect(page.getByRole("region", { name: "当前订阅" })).toContainText(
    "自动检查已暂停，仍可手动检查",
  );
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  await expect(
    page.getByRole("region", { name: "本次检查结果" }),
  ).toContainText("已检查 1 条订阅，新增 0 条发行");
  expect(data.subscriptions[0].paused).toBe(true);
  await page.route("**/api/subscriptions/sub-one/check", (route) =>
    route.fulfill({
      status: 200,
      json: {
        subscription: data.subscriptions[0],
        checking: true,
        seen: 0,
        added: 0,
      },
    }),
  );
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  await expect(
    page.getByRole("region", { name: "本次检查结果" }),
  ).toContainText("正在检查，跳过");
  await expect(
    page
      .getByRole("region", { name: "本次检查结果" })
      .locator(".message-success"),
  ).toHaveCount(0);
  await fits(page);
});

test("旧订阅的历史成功不能掩盖来源受阻，自动检查暂缓且不显示虚假的下次时间", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true });
  Object.assign(data.subscriptions[0], {
    provider: "metatube",
    title: "旧演员订阅",
    last_success_at: 1796200000,
    next_refresh_at: 1796274000,
  });
  delete data.subscriptions[0].last_check;
  await page.route("**/api/subscriptions", (route) =>
    route.fulfill({
      status: 200,
      json: {
        items: data.subscriptions,
        automatic: true,
        health: [
          {
            provider: "metatube",
            status: "blocked",
            message: "FANZA 拒绝该 MetaTube 实例所在地区的访问。",
          },
        ],
      },
    }),
  );
  await page.goto("/#updates");
  const rule = page
    .locator(".subscription-select")
    .filter({ hasText: "旧演员订阅" });
  await expect(rule).toContainText("来源受阻");
  await expect(rule).not.toContainText("已检查");
  await expect(page.locator(".follow-heading")).toContainText(
    "0 条已启用自动检查。",
  );
  await expect(page.locator(".follow-heading")).toContainText(
    "1 条来源受阻，自动检查已暂缓。",
  );
  await rule.click();
  const current = page.getByRole("region", { name: "当前订阅" });
  await expect(
    current.locator(".subscription-check-detail > strong"),
  ).toHaveText("来源受阻");
  await expect(current).toContainText("上次成功检查");
  await expect(current).toContainText("来源受阻，自动检查已暂缓。");
  await expect(current).not.toContainText("下次自动检查");
  expect(
    data.calls.filter(
      (call) =>
        call.path.endsWith("/check") || call.path.endsWith("/check-all"),
    ),
  ).toHaveLength(0);
  await fits(page);
});

test("每条发行显示订阅来源，资源显示下载量并区分零和未知", async ({
  page,
}, info) => {
  const data = await fixture(page, { subscriptions: true });
  data.updates[0].candidates[0].downloads = 1482;
  data.updates[0].candidates.push({
    ...data.updates[0].candidates[0],
    id: "candidate-zero",
    downloads: 0,
    title: "ABF-306 [4K]",
  });
  await page.goto("/#updates");
  await expect(page.locator(".update-origin")).toContainText(
    "R18.dev · 示例演员",
  );
  await page.getByRole("button", { name: "选择版本", exact: true }).click();
  await expect(page.getByText("下载 1,482", { exact: true })).toBeVisible();
  await expect(page.getByText("下载 0", { exact: true })).toBeVisible();
  await expect(page.getByText("下载量未提供", { exact: true })).toBeVisible();
  await page.screenshot({
    path: info.outputPath("subscription-download-counts.png"),
    fullPage: true,
  });
  await fits(page);
});

test("同来源同磁力的历史候选合并呈现，旧别名订单保留且已有资源提示不矛盾", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true, quick: true });
  const update = data.updates[0];
  const ordered = {
    ...update.candidates[0],
    id: "old-candidate-a",
    infohash: "a".repeat(40),
    downloads: 1482,
  };
  update.candidates = [
    ordered,
    { ...ordered, id: "old-candidate-alias", downloads: 1482 },
    {
      ...ordered,
      id: "new-different-version",
      infohash: "b".repeat(40),
      title: "ABF-306 [720p]",
      downloads: 37,
    },
    {
      ...ordered,
      id: "same-hash-other-provider",
      provider_id: "nyaa",
      sources: ["nyaa"],
      downloads: 9,
    },
  ];
  update.orders = [
    {
      task_id: "old-task",
      candidate_id: "old-candidate-alias",
      task_state: "completed",
    },
    {
      task_id: "historical-task",
      candidate_id: "unretained-history-id",
      task_state: "completed",
    },
  ];
  update.search_message = "暂时没有找到资源，稍后会继续查找。";
  update.subscription_ids = [];
  delete update.source_subscriptions;
  await page.goto("/#updates");
  const entry = page.locator(".update-entry");
  await expect(entry.locator(".update-origin")).toHaveText(
    "历史记录 · 发行来源未保存",
  );
  await expect(entry.locator(".update-title")).toContainText("2 个版本可选");
  await entry.getByRole("button", { name: "选择版本", exact: true }).click();
  const rows = entry.locator(".resource-row");
  await expect(rows).toHaveCount(3);
  await expect(entry).toContainText("未找到新的版本，以下已有资源仍保留。");
  await expect(entry).not.toContainText("暂时没有找到资源");
  const existing = rows.filter({
    has: page.getByRole("link", { name: "查看任务", exact: true }),
  });
  await expect(existing).toHaveCount(1);
  await expect(
    existing.getByRole("link", { name: "查看任务", exact: true }),
  ).toHaveAttribute("href", "#tasks/old-task");
  await expect(
    existing.getByRole("button", { name: "直接下载", exact: true }),
  ).toHaveCount(0);
  await expect(
    entry.getByRole("button", { name: "直接下载", exact: true }),
  ).toHaveCount(2);
  await expect(entry.getByText("下载 1,482", { exact: true })).toHaveCount(1);
  await expect(entry.getByText("下载 37", { exact: true })).toBeVisible();
  await expect(rows.filter({ hasText: "下载 9" })).toContainText("Nyaa");
  await expect(entry.locator(".history-task")).toHaveAttribute(
    "href",
    "#tasks/historical-task",
  );
  expect(update.candidates).toHaveLength(4);
  expect(update.orders).toHaveLength(2);
  update.search_message = "Sukebei 暂时限流，请稍后再试。";
  await page.reload();
  await page.getByRole("button", { name: "选择版本", exact: true }).click();
  await expect(page.locator(".update-entry")).toContainText(
    "Sukebei 暂时限流，请稍后再试。",
  );
  expect(
    data.calls.filter(
      (call) => call.path === "/downloads" || call.path.endsWith("/search"),
    ),
  ).toHaveLength(0);
  await fits(page);
});

test("同一订阅改为新演员和来源后，旧发行仍标注保存时的来源和订阅名称", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true });
  data.updates[0].source_subscriptions = [
    {
      subscription_id: "sub-one",
      provider: "r18dev",
      source_id: "原演员",
      title: "原演员收藏",
    },
  ];
  Object.assign(data.subscriptions[0], {
    provider: "metatube",
    source_id: "新演员",
    title: "新演员收藏",
  });
  await page.goto("/#updates");
  const origin = page.locator(".update-origin");
  await expect(origin).toHaveText("R18.dev · 原演员收藏");
  await expect(origin).not.toContainText("MetaTube");
  await expect(origin).not.toContainText("新演员");
  await page
    .locator(".subscription-select")
    .filter({ hasText: "新演员收藏" })
    .click();
  await expect(page.locator(".follow-heading")).toContainText(
    "发行来源：MetaTube · 新演员",
  );
  await expect(origin).toHaveText("R18.dev · 原演员收藏");
  expect(
    data.calls.filter((call) =>
      ["PATCH", "POST", "DELETE"].includes(call.method),
    ),
  ).toHaveLength(0);
  await fits(page);
});

test("全部重新搜索优先重搜未找到资源条目，支持停止和无搜索源提示", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true });
  data.updates.push({
    id: "update-waiting",
    state: "waiting_candidates",
    title: "CAWB-040 示例待搜",
    release_date: "2026-12-01",
    work: {
      category: "av",
      title: "CAWB-040 示例待搜",
      code: "CAWB-040",
    },
    subscription_ids: ["sub-one"],
    candidates: [],
    orders: [],
  });
  await page.route("**/api/updates/*/search", async (route) => {
    const url = new URL(route.request().url());
    const id = url.pathname.split("/")[3];
    const target = data.updates.find((item) => item.id === id);
    data.calls.push({
      path: `/updates/${id}/search`,
      method: "POST",
      body: {},
      key: null,
      csrf: route.request().headers()["x-csrf-token"] || null,
    });
    if (target && id === "update-waiting") {
      target.state = "ready";
      target.candidates = [
        {
          id: "cand-found",
          title: "CAWB-040 [1080p]",
          provider_id: "sukebei",
          sources: ["sukebei"],
          size_bytes: 2_400_000_000,
          seeders: 40,
          downloads: 120,
          labels: ["1080p"],
          magnet_state: "ready",
        },
      ];
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(target),
    });
  });

  await page.goto("/#updates");
  await page.getByRole("button", { name: "全部重新搜索", exact: true }).click();
  await expect(page.getByText("已重新搜索 2 条更新")).toBeVisible();
  await expect(
    page.getByText("当前有可用资源 2 条，新发现 1 个版本。"),
  ).toBeVisible();
  expect(
    data.calls
      .filter((call) => call.path.endsWith("/search"))
      .map((call) => call.path),
  ).toEqual(["/updates/update-waiting/search", "/updates/update-one/search"]);
  await fits(page);

  data.settings.providers = [];
  await page.reload();
  await page.getByRole("button", { name: "全部重新搜索", exact: true }).click();
  await expect(
    page.getByText("请先在来源设置中启用至少一个磁力搜索来源。"),
  ).toBeVisible();
  expect(
    data.calls.filter((call) => call.path.endsWith("/search")),
  ).toHaveLength(2);
  await fits(page);
});

test("演员与剧集订阅可填多个名称或编号，多选 MetaTube 子源，且搜索别名仅对剧集显示", async ({
  page,
}) => {
  const data = await fixture(page);
  await page.goto("/#updates");
  await page.getByRole("button", { name: "添加订阅", exact: true }).click();
  const editor = page.getByRole("dialog", { name: "添加订阅", exact: true });
  await expect(editor.getByLabel(/搜索别名/)).toHaveCount(0);
  await editor.getByLabel("来源").selectOption("metatube");
  await expect(editor.getByLabel("AVBASE", { exact: false })).toBeChecked();
  await expect(editor.getByLabel("FANZA", { exact: false })).toBeChecked();
  await editor.getByLabel("MGS", { exact: false }).check();
  await editor
    .getByLabel("演员姓名", { exact: true })
    .fill("彩月七绪，彩月七緒\nNanao Saigetsu");
  await editor.getByRole("button", { name: "保存订阅", exact: true }).click();
  await expect(editor).toHaveCount(0);

  const created = data.calls.find(
    (call) => call.path === "/subscriptions" && call.method === "POST",
  );
  expect(created?.body).toMatchObject({
    kind: "actor",
    provider: "metatube",
    source_id: "彩月七绪, 彩月七緒, Nanao Saigetsu",
    source_ids: ["彩月七绪", "彩月七緒", "Nanao Saigetsu"],
    search_aliases: [],
    metatube_providers: ["FANZA", "AVBASE", "MGS"],
  });

  await page.getByRole("button", { name: /彩月七绪/ }).click();
  await expect(page.locator(".follow-heading")).toContainText(
    "MetaTube（FANZA / AVBASE / MGS）",
  );
  await page
    .getByRole("region", { name: "当前订阅" })
    .getByRole("button", { name: "编辑订阅", exact: true })
    .click();
  const editDialog = page.getByRole("dialog", { name: "编辑订阅", exact: true });
  await expect(editDialog.getByLabel("演员姓名", { exact: true })).toHaveValue(
    "彩月七绪, 彩月七緒, Nanao Saigetsu",
  );
  await expect(editDialog.getByLabel(/搜索别名/)).toHaveCount(0);
  await expect(editDialog.getByLabel("MGS", { exact: false })).toBeChecked();
  await editDialog.getByRole("button", { name: "剧集更新", exact: true }).click();
  await editDialog.getByLabel("来源").selectOption("bangumi");
  await editDialog
    .getByLabel("剧集 ID 或详情链接", { exact: true })
    .fill("https://bangumi.tv/subject/10380\n20450");
  await editDialog.getByLabel(/搜索别名/).fill("Frieren");
  await editDialog.getByRole("button", { name: "保存订阅", exact: true }).click();
  await expect(editDialog).toHaveCount(0);

  const patched = data.calls.find(
    (call) => call.path === "/subscriptions/sub-1" && call.method === "PATCH",
  );
  expect(patched?.body).toMatchObject({
    kind: "series",
    provider: "bangumi",
    source_id: "10380, 20450",
    source_ids: ["10380", "20450"],
    search_aliases: ["Frieren"],
  });
  await fits(page);
});
