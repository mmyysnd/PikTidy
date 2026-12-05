import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { fixture } from "./fixture";

async function fits(page: Page) {
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
}

test("#16 下载抽屉勾选另存与自动字幕不重发 prepare 且不卸载复选框", async ({
  page,
}) => {
  const state = await fixture(page, { duplicate: true });
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await page
    .locator(".resource-list li")
    .first()
    .getByRole("button", { name: "下载", exact: true })
    .click();

  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  const dupBox = dialog.getByLabel("保留已有版本，另存这一版");
  const subBox = dialog.getByLabel("归档后自动补字幕");
  await expect(dupBox).toBeVisible();
  const prepareBefore = state.calls.filter(
    (item) => item.path === "/downloads/prepare",
  ).length;
  expect(prepareBefore).toBe(1);

  await dupBox.check();
  await subBox.check();
  await expect(dupBox).toBeChecked();
  await expect(subBox).toBeChecked();

  // Wait past the 300ms debounce to verify no extra prepare call fires
  await page.waitForTimeout(450);
  const prepareAfter = state.calls.filter(
    (item) => item.path === "/downloads/prepare",
  ).length;
  expect(prepareAfter).toBe(1);
  await fits(page);
});

test("#18 找资源切换分类、排序与过滤开关后立即重新请求搜索", async ({
  page,
}) => {
  const state = await fixture(page);
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await expect(page.locator(".resource-list li")).toHaveCount(2);

  await page.getByLabel("排序").selectOption("seeders");
  await expect
    .poll(() =>
      state.calls.filter(
        (item) => item.path === "/search" && item.body?.sort === "seeders",
      ).length,
    )
    .toBe(1);

  await page.getByLabel("分类").selectOption("av");
  await expect
    .poll(() =>
      state.calls.filter(
        (item) => item.path === "/search" && item.body?.category === "av",
      ).length,
    )
    .toBe(1);

  await page.getByText("更多筛选", { exact: true }).click();
  await page.getByLabel("显示零做种").check();
  await expect
    .poll(() =>
      state.calls.filter(
        (item) => item.path === "/search" && item.body?.show_zero === true,
      ).length,
    )
    .toBe(1);
  await fits(page);
});

test("#19 待确认页面取消勾选视频时清理陈旧字幕绑定并动态更新分段", async ({
  page,
}) => {
  const state = await fixture(page, {
    task: {
      id: "review-dynamic",
      state: "needs_review",
      category: "tv",
      work: { category: "tv", title: "Example Show", year: 2024 },
      title: "Example Show",
      created_at: "2026-12-01T10:00:00Z",
      plan: {
        revision: 1,
        candidates: [
          {
            path: "/PikPak/Temp/r/ep1-a.mkv",
            size: 1_200_000_000,
            season: 1,
            episode: 1,
            part: 1,
            selected: true,
          },
          {
            path: "/PikPak/Temp/r/ep1-b.mkv",
            size: 1_100_000_000,
            season: 1,
            episode: 1,
            part: 2,
            selected: true,
          },
        ],
        segment_groups: [
          {
            id: "group-s1e1",
            season: 1,
            episode: 1,
            video_paths: [
              "/PikPak/Temp/r/ep1-a.mkv",
              "/PikPak/Temp/r/ep1-b.mkv",
            ],
          },
        ],
        subtitle_candidates: [
          {
            path: "/PikPak/Temp/r/sub.srt",
            reason: "需要指定对应视频",
            video_paths: [
              "/PikPak/Temp/r/ep1-a.mkv",
              "/PikPak/Temp/r/ep1-b.mkv",
            ],
          },
        ],
        moves: [
          {
            source: "/PikPak/Temp/r/ep1-a.mkv",
            target: "/PikPak/Series/Example Show/S01E01.mkv",
            kind: "video",
          },
        ],
      },
    },
  });

  await page.goto("/#tasks/review-dynamic");
  await expect(page.getByText("第 1 季第 1 集的分段")).toBeVisible();

  // Bind subtitle to ep1-b.mkv, then uncheck ep1-b.mkv
  const subSelect = page.getByLabel(/字幕 sub\.srt/);
  await subSelect.selectOption("/PikPak/Temp/r/ep1-b.mkv");
  await page.getByRole("checkbox", { name: /ep1-b\.mkv/ }).uncheck();

  // With only 1 video left, segment group disappears and subtitle binding is reset
  await expect(page.getByText("第 1 季第 1 集的分段")).toBeHidden();
  await expect(subSelect).toHaveValue("");

  await page.getByRole("button", { name: "按选择整理" }).click();
  const reviewCall = state.calls.find(
    (item) => item.path === "/tasks/review-dynamic/review",
  );
  expect(reviewCall?.body.video_paths).toEqual(["/PikPak/Temp/r/ep1-a.mkv"]);
  expect(reviewCall?.body.subtitle_bindings).toEqual({});
  await fits(page);
});

test("#1 #7 #14 任务支持重新绑定挂载、确认结束停滞任务和重置卡死字幕上传", async ({
  page,
}) => {
  // 1) Stalled + rebindable task: rebind & confirmed skip
  const state1 = await fixture(page, {
    task: {
      id: "task-stalled",
      state: "failed",
      remote_state: "running",
      can_rebind: true,
      error: {
        code: "DOWNLOAD_STALLED",
        message: "原远端任务可能仍在运行，确认停止后可在更多操作中结束整理。",
      },
      work: { category: "movie", title: "Stalled Film", year: 2024 },
      title: "Stalled Film",
      message: "下载长时间没有进展。",
      created_at: "2026-12-01T10:00:00Z",
    },
  });
  await page.goto("/#tasks/task-stalled");
  await page.getByRole("button", { name: "核对并更新挂载绑定" }).click();
  expect(
    state1.calls.some((item) => item.path === "/tasks/task-stalled/rebind"),
  ).toBe(true);

  await page.getByText("更多操作").click();
  await page.getByRole("button", { name: "保留文件，结束整理" }).click();
  const confirmDialog = page.getByRole("dialog");
  await expect(confirmDialog.getByText(/长时间没有进展/)).toBeVisible();
  await confirmDialog
    .getByRole("button", { name: "确认已取消并结束" })
    .click();
  const skipCall = state1.calls.find(
    (item) => item.path === "/tasks/task-stalled/skip",
  );
  expect(skipCall?.body).toEqual({ confirm_unknown: true });

  // 2) Completed task with upload_unknown subtitle job: can reset & download
  const state2 = await fixture(page, {
    task: {
      id: "task-sub-stuck",
      state: "completed",
      work: { category: "av", title: "ABF-306", code: "ABF-306" },
      title: "ABF-306",
      created_at: "2026-12-01T10:00:00Z",
      files: [
        {
          source: "/PikPak/Temp/a/ABF-306.mp4",
          target: "/PikPak/AV/ABF-306/ABF-306.mp4",
          kind: "video",
        },
      ],
    },
  });
  state2.jobs.push({
    id: "job-stuck",
    video_path: "/PikPak/AV/ABF-306/ABF-306.mp4",
    language: "zh-CN",
    state: "upload_unknown",
    can_download: true,
    can_reset: true,
    message: "网盘未找到上次上传的字幕。",
    candidates: [],
  });
  await page.goto("/#tasks/task-sub-stuck");
  await expect(page.getByRole("button", { name: "下载到本机" })).toBeVisible();
  await page.getByRole("button", { name: "重置上次上传" }).click();
  expect(
    state2.calls.some(
      (item) =>
        item.path === "/tasks/task-sub-stuck/subtitles/job-stuck/reset",
    ),
  ).toBe(true);
  await fits(page);
});

test("#6 订阅节点失效后支持直连更新订阅", async ({ page }) => {
  const state = await fixture(page, {
    failProxyRefresh: true,
    proxy: {
      mode: "subscription",
      configured: true,
      status: "ready",
      source_label: "机场订阅",
      nodes: [{ id: "hong-kong", name: "香港 01", type: "vmess" }],
      selected_node_id: "hong-kong",
    },
  });
  await page.goto("/#settings/sources");
  const proxy = page.getByRole("region", { name: "搜索代理", exact: true });
  await proxy.getByRole("button", { name: "更新订阅", exact: true }).click();
  await expect(proxy.getByText(/订阅暂时无法获取/)).toBeVisible();
  await proxy.getByRole("button", { name: /直连更新订阅/ }).click();
  const directCall = state.calls.find(
    (item) => item.path === "/proxy/refresh" && item.body?.direct === true,
  );
  expect(directCall).toBeTruthy();
  await expect(proxy.getByText(/已直连更新订阅/)).toBeVisible();
  await fits(page);
});

test("#21 #22 设置页数字校验自动展开折叠区，密钥退格清空不误删并支持撤销清除", async ({
  page,
}) => {
  const state = await fixture(page);
  await page.goto("/#settings/cloud");

  // #22: Cloud token typing then backspacing should NOT mark token cleared; explicit clear supports undo
  const tokenInput = page.getByLabel("OpenList Token");
  await tokenInput.fill("abc");
  await tokenInput.fill("");
  await expect(
    page.getByRole("button", { name: "清除", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "清除", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "撤销清除", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "撤销清除", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "清除", exact: true }),
  ).toBeVisible();

  // #21: Clearing a number input inside Advanced should NOT snap to 0 and should auto-expand & show error
  await page.goto("/#settings/organize");
  await page.getByText("更多整理规则").click();
  const stalledInput = page.getByLabel("无进度超时（分钟）");
  await stalledInput.fill("");
  await expect(stalledInput).toHaveValue("");
  // Collapse advanced again, then submit -> should auto-expand and display validation error!
  await page.getByText("更多整理规则").click();
  await page.getByRole("button", { name: "保存整理偏好", exact: true }).click();
  await expect(page.getByText(/无进度超时请填写/)).toBeVisible();
  await expect(stalledInput).toBeVisible();
  expect(
    state.calls.filter(
      (item) => item.path === "/settings" && item.method === "PATCH",
    ),
  ).toHaveLength(0);
  await fits(page);
});


test("追更页：批量重搜排除已忽略/已拥有，失败订单不误报已下单，搜索中禁用改词，暂停编辑给提示", async ({
  page,
}) => {
  const state = await fixture(page, { subscriptions: true });
  state.subscriptions[0].paused = true;
  state.subscriptions.push({
    id: "sub-two",
    kind: "actor",
    provider: "metatube",
    source_id: "另一演员",
    title: "另一演员",
    start_date: "2026-01-01",
    interval_minutes: 360,
  });
  state.updates[0].orders = [
    {
      task_id: "task-failed-1",
      task_state: "failed",
      candidate_id: "candidate-a",
    },
  ];
  state.updates[0].source_subscriptions = [
    {
      subscription_id: "sub-one",
      provider: "r18dev",
      source_id: "示例演员",
      title: "示例演员",
      removed: false,
      detached: false,
    },
    {
      subscription_id: "sub-two",
      provider: "metatube",
      source_id: "另一演员",
      title: "另一演员",
      removed: false,
      detached: true,
    },
  ];
  state.updates.push({
    id: "update-ignored",
    state: "ignored",
    title: "IGN-001 已忽略条目",
    release_date: "2026-11-20",
    work: { category: "av", title: "IGN-001", code: "IGN-001" },
    subscription_ids: ["sub-one"],
    candidates: [],
    orders: [],
  });
  state.updates.push({
    id: "update-searching",
    state: "waiting_candidates",
    searching: true,
    title: "SRC-001 正在搜索条目",
    release_date: "2026-11-29",
    work: { category: "av", title: "SRC-001", code: "SRC-001" },
    subscription_ids: ["sub-one"],
    candidates: [],
    orders: [],
  });

  await page.goto("/#updates");

  // #7: Failed order must NOT say "已下单 1 个版本"; detached live subscription says "不再属于该订阅"
  const firstEntry = page.locator(".update-entry").filter({ hasText: "ABF-306" });
  await expect(firstEntry).not.toContainText("已下单 1 个版本");
  await expect(firstEntry).toContainText("2 个版本可选");
  await expect(firstEntry).toContainText("另一演员（不再属于该订阅）");
  await expect(firstEntry).not.toContainText("订阅已删除");

  // #3: When an update is actively searching, "保存并搜索" is disabled
  const searchingEntry = page
    .locator(".update-entry")
    .filter({ hasText: "SRC-001" });
  await searchingEntry.getByRole("button", { name: "查看" }).click();
  await searchingEntry.getByRole("button", { name: "换个搜索词" }).click();
  await expect(
    searchingEntry.getByRole("button", { name: "保存并搜索" }),
  ).toBeDisabled();

  // #6: On "已忽略" filter, "全部重新搜索" is disabled
  await page.locator(".updates-toolbar").getByLabel("显示").selectOption("ignored");
  await expect(
    page.getByRole("button", { name: "全部重新搜索" }),
  ).toBeDisabled();

  // #8: Editing a paused subscription gives explicit feedback about clicking "检查更新"
  await page
    .locator(".subscription-sidebar")
    .getByRole("button", { name: /示例演员/ })
    .click();
  await page
    .getByRole("region", { name: "当前订阅" })
    .getByRole("button", { name: "编辑订阅" })
    .click();
  const dialog = page.getByRole("dialog", { name: "编辑订阅" });
  await dialog.getByRole("button", { name: "保存订阅" }).click();
  await expect(page.getByText(/当前已暂停，点击“检查更新”/)).toBeVisible();
  await fits(page);
});

test("追更卡片标签如实区分正在找资源、等待搜索、暂未找到、来源限流与来源受阻，并支持按有资源/暂未找到筛选", async ({
  page,
}) => {
  const data = await fixture(page, { subscriptions: true });
  data.updates.push(
    {
      id: "upd-searching",
      state: "waiting_candidates",
      searching: true,
      title: "TEST-001 正在搜索中",
      release_date: "2026-12-05",
      work: { category: "av", title: "TEST-001", code: "TEST-001" },
      subscription_ids: ["sub-one"],
      candidates: [],
      orders: [],
    },
    {
      id: "upd-idle",
      state: "waiting_candidates",
      searching: false,
      title: "TEST-002 尚未开始搜索",
      release_date: "2026-12-04",
      work: { category: "av", title: "TEST-002", code: "TEST-002" },
      subscription_ids: ["sub-one"],
      candidates: [],
      orders: [],
    },
    {
      id: "upd-empty",
      state: "waiting_candidates",
      searching: false,
      last_search_at: 1796400000,
      search_message: "暂时没有找到资源，稍后会继续查找。",
      title: "TEST-003 已搜无结果",
      release_date: "2026-12-03",
      work: { category: "av", title: "TEST-003", code: "TEST-003" },
      subscription_ids: ["sub-one"],
      candidates: [],
      orders: [],
    },
    {
      id: "upd-limited",
      state: "waiting_candidates",
      searching: false,
      last_search_at: 1796400000,
      search_code: "PROVIDERS_FAILED",
      search_message: "Sukebei：来源暂时限流，请稍后再试。",
      search_providers: [
        {
          id: "sukebei",
          name: "Sukebei",
          status: "rate_limited",
          message: "来源暂时限流，请稍后再试。",
        },
      ],
      title: "TEST-004 来源限流",
      release_date: "2026-12-02",
      work: { category: "av", title: "TEST-004", code: "TEST-004" },
      subscription_ids: ["sub-one"],
      candidates: [],
      orders: [],
    },
    {
      id: "upd-blocked",
      state: "waiting_candidates",
      searching: false,
      last_search_at: 1796400000,
      search_code: "PROVIDERS_FAILED",
      search_message:
        "Sukebei：来源暂时限流，请稍后再试。；BT4G：来源暂时不可用（HTTP 503）。",
      search_providers: [
        {
          id: "sukebei",
          name: "Sukebei",
          status: "rate_limited",
          message: "来源暂时限流，请稍后再试。",
        },
        {
          id: "bt4g",
          name: "BT4G",
          status: "unavailable",
          message: "来源暂时不可用（HTTP 503）。",
        },
      ],
      title: "TEST-005 多源受阻",
      release_date: "2026-12-01",
      work: { category: "av", title: "TEST-005", code: "TEST-005" },
      subscription_ids: ["sub-one"],
      candidates: [],
      orders: [],
    },
  );

  await page.goto("/#updates");
  const entryBy = (code: string) =>
    page.locator(".update-entry").filter({ hasText: code });

  await expect(entryBy("TEST-001").locator(".state-label")).toHaveText(
    "正在找资源",
  );
  await expect(entryBy("TEST-002").locator(".state-label")).toHaveText(
    "等待搜索",
  );
  await expect(entryBy("TEST-003").locator(".state-label")).toHaveText(
    "暂未找到",
  );
  await expect(entryBy("TEST-004").locator(".state-label")).toHaveText(
    "来源限流",
  );
  await expect(entryBy("TEST-004")).toContainText("来源限流（Sukebei）");
  await expect(entryBy("TEST-005").locator(".state-label")).toHaveText(
    "来源受阻",
  );
  await expect(entryBy("TEST-005")).toContainText("来源受阻（Sukebei、BT4G）");

  // Expanding blocked entry shows named providers and truthful guidance
  await entryBy("TEST-005").getByRole("button", { name: "查看" }).click();
  await expect(entryBy("TEST-005")).toContainText(
    "Sukebei：来源暂时限流，请稍后再试。；BT4G：来源暂时不可用（HTTP 503）。",
  );
  await expect(entryBy("TEST-005")).toContainText(
    "本次磁力搜索来源均未正常返回",
  );

  // Filter dropdown supports direct filtering to "有资源可选" and "暂未找到"
  const select = page.locator(".updates-toolbar").getByLabel("显示");
  await select.selectOption("ready");
  await expect(page.locator(".update-entry")).toHaveCount(1);
  await expect(page.locator(".update-entry").first().locator(".state-label")).toHaveText(
    "有资源可选",
  );
  await select.selectOption("waiting_candidates");
  await expect(page.locator(".update-entry")).toHaveCount(5);
  await fits(page);
});

test("下载抽屉区分不重名共存提示与同名版本警告：不重名无需打勾可直接提交，重名必须确认", async ({
  page,
}) => {
  await fixture(page);
  let mode: "coexist" | "collision" = "coexist";
  await page.route("**/api/downloads/prepare", async (route) => {
    const body = route.request().postDataJSON();
    const work = {
      category: "av",
      title: "DEMO-586",
      code: "DEMO-586",
      tags: mode === "coexist" ? ["UC"] : ["1080p"],
      ...(body.work || {}),
    };
    const tag = work.tags?.length ? ` - [${work.tags.join("][")}]` : "";
    const stem = `DEMO-586${tag}`;
    const isCollision = mode === "collision";
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        work,
        target: {
          work_dir: "/PikPak/AV/DEMO-586",
          file_dir: "/PikPak/AV/DEMO-586",
          file_path: `/PikPak/AV/DEMO-586/${stem}.mkv`,
          stem,
        },
        duplicates: [
          {
            kind: isCollision ? "version" : "work",
            path: "/PikPak/AV/DEMO-586/DEMO-586 - [1080p].mp4",
            message: isCollision ? "已有同名版本" : "已有同作品文件",
          },
        ],
        duplicate_requires_confirm: isCollision,
        can_download: true,
        warnings: [],
      }),
    });
  });

  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("DEMO-586");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await page.getByRole("button", { name: "下载", exact: true }).first().click();

  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    dialog.getByRole("heading", { name: "已有其他版本（不重名，将自动共存）" }),
  ).toBeVisible();
  await expect(dialog).toContainText("DEMO-586 - [UC]");
  await expect(dialog.getByLabel("保留已有版本，另存这一版")).toHaveCount(0);
  await expect(
    dialog.getByRole("button", { name: "下载并整理", exact: true }),
  ).toBeEnabled();

  // Close and reopen in collision mode
  await dialog.getByRole("button", { name: "关闭" }).click();
  mode = "collision";
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  await expect(
    dialog.getByRole("heading", { name: "发现已有版本" }),
  ).toBeVisible();
  await expect(dialog).toContainText("目标文件名与已有文件重名");
  await expect(
    dialog.getByRole("button", { name: "下载并整理", exact: true }),
  ).toBeDisabled();
  await dialog.getByLabel("保留已有版本，另存这一版").check();
  await expect(
    dialog.getByRole("button", { name: "下载并整理", exact: true }),
  ).toBeEnabled();
  await fits(page);
});
