import { expect, test } from "@playwright/test";
import { fixture, knownWork } from "./fixture";
import type { Task } from "../src/types";

const magnetA =
  "magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=示例电影";
const magnetB =
  "magnet:?xt=urn:btih:2222222222222222222222222222222222222222&dn=另一部电影";
const completedTask: Task = {
  id: "finished",
  title: "ABF-306",
  category: "av",
  state: "completed",
  active: false,
  work: knownWork,
  files: [
    {
      source: "/PikPak/Temp/old.mp4",
      target: "/PikPak/AV/ABF-306/ABF-306 - [1080p].mp4",
      kind: "video",
    },
  ],
  created_at: "2026-12-02T12:00:00Z",
};
const reviewTask: Task = {
  id: "review-one",
  title: "示例剧集",
  category: "tv",
  state: "needs_review",
  work: { category: "tv", title: "示例剧集" },
  message: "请确认分段顺序与字幕对应。",
  plan: {
    candidates: [
      { path: "/PikPak/Temp/a.mp4", selected: true, season: 1, episode: 2 },
      { path: "/PikPak/Temp/b.mp4", selected: true, season: 1, episode: 2 },
      { path: "/PikPak/Temp/trailer.mp4", selected: false },
    ],
    segment_groups: [
      {
        id: "group-one",
        video_paths: ["/PikPak/Temp/a.mp4", "/PikPak/Temp/b.mp4"],
        needs_order: true,
      },
    ],
    subtitle_candidates: [
      {
        path: "/PikPak/Temp/unknown.srt",
        video_paths: ["/PikPak/Temp/a.mp4", "/PikPak/Temp/b.mp4"],
        reason: "字幕对应不明确",
      },
    ],
    moves: [
      {
        source: "/PikPak/Temp/a.mp4",
        target:
          "/PikPak/Series/示例剧集/Season 01/示例剧集 - S01E02 - Part01.mp4",
        kind: "video",
      },
      {
        source: "/PikPak/Temp/b.mp4",
        target:
          "/PikPak/Series/示例剧集/Season 01/示例剧集 - S01E02 - Part02.mp4",
        kind: "video",
      },
    ],
  },
};

async function fits(page: import("@playwright/test").Page) {
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
}

test("搜索选择后自动核对，一次点击创建下载并可查看任务", async ({
  page,
}, info) => {
  const data = await fixture(page);
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await expect(page.getByText("下载 0", { exact: true })).toBeVisible();
  await expect(page.getByText("下载量未提供")).toBeVisible();
  await page.screenshot({
    path: info.outputPath("resources.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  const drawer = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    drawer.getByText("/PikPak/AV/ABF-306", { exact: true }),
  ).toBeVisible();
  await expect(drawer.getByText("正在核对…", { exact: true })).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("download.png") });
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    0,
  );
  await drawer.getByRole("button", { name: "下载并整理", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "已开始下载" })).toBeVisible();
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    1,
  );
  expect(data.calls.find((call) => call.path === "/downloads")?.csrf).toBe(
    "fixture-csrf",
  );
  await page.getByRole("link", { name: "查看任务", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "ABF-306", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("下载中", { exact: true }).first()).toBeVisible();
  await fits(page);
});

test("未配云盘时在同一下载内配置并浏览目录，保存后继续原资源", async ({
  page,
}) => {
  const data = await fixture(page, { cloud: false });
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill(magnetA);
  await page.getByRole("button", { name: "识别磁力" }).click();
  await page.getByRole("button", { name: "配置云盘", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "配置云盘", exact: true });
  await drawer
    .getByLabel("OpenList 地址", { exact: true })
    .fill("http://cloud.fixture.invalid");
  await drawer
    .getByLabel("OpenList Token", { exact: true })
    .fill("synthetic-token");
  await drawer
    .getByRole("button", { name: "选择临时下载目录", exact: true })
    .click();
  const browser = page.getByRole("dialog", {
    name: "选择云盘目录",
    exact: true,
  });
  await browser.getByRole("button", { name: "PikPak", exact: true }).click();
  await browser.getByRole("button", { name: "Temp", exact: true }).click();
  await browser.getByRole("button", { name: "选择这个目录" }).click();
  await drawer
    .getByRole("textbox", { name: "电影目录", exact: true })
    .fill("/PikPak/Movies");
  await drawer.getByRole("button", { name: "保存云盘与目录" }).click();
  const download = page.getByRole("dialog", {
    name: "下载并整理",
    exact: true,
  });
  await expect(download.getByLabel("作品名称", { exact: true })).toHaveValue(
    "示例电影",
  );
  await expect(
    download.getByRole("button", { name: "下载并整理", exact: true }),
  ).toBeEnabled();
  await download
    .getByRole("button", { name: "下载并整理", exact: true })
    .click();
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    1,
  );
  expect(data.settings.roots.temp).toBe("/PikPak/Temp");
  await fits(page);
});

test("批量磁力保留坏行反馈，有效行独立选择而不自动下单", async ({ page }) => {
  const data = await fixture(page);
  await page.goto("/");
  await page
    .getByLabel("片名、演员、番号或磁力链接")
    .fill(`${magnetA}\n错误链接\n${magnetB}\n${magnetA}`);
  await page.getByRole("button", { name: "识别磁力" }).click();
  await expect(page.getByRole("heading", { name: "磁力链接" })).toBeVisible();
  await expect(page.getByText("重复链接，已保留一条")).toBeVisible();
  await expect(page.getByText("请使用磁力链接", { exact: true })).toBeVisible();
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    0,
  );
  await page.getByRole("button", { name: "下载", exact: true }).nth(1).click();
  await expect(page.getByRole("dialog").getByLabel("作品名称")).toHaveValue(
    "另一部电影",
  );
  await fits(page);
});

test("受理响应丢失后刷新，继续同一个请求且只生成一条任务", async ({ page }) => {
  const data = await fixture(page, { failFirstDownload: true });
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "下载并整理", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "确认原下载结果" }),
  ).toBeVisible();
  await page.reload();
  await expect(
    page.getByRole("button", { name: "确认原下载结果" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "确认原下载结果" }).click();
  await expect(page.getByRole("dialog", { name: "已开始下载" })).toBeVisible();
  const calls = data.calls.filter((call) => call.path === "/downloads");
  expect(calls).toHaveLength(2);
  expect(calls[0].key).toBe(calls[1].key);
  expect(calls[0].body).toEqual(calls[1].body);
  expect(data.tasks).toHaveLength(1);
});

test("追更就地查发行、改词、下单并从历史继续选第二版本", async ({
  page,
}, info) => {
  const data = await fixture(page, { subscriptions: true });
  await page.goto("/#updates");
  await page.getByRole("button", { name: "检查更新", exact: true }).click();
  await expect(
    page.getByText("已检查 1 条订阅，新增 0 条发行", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "选择版本", exact: true }).click();
  await page.getByRole("button", { name: "换个搜索词" }).click();
  await page.getByLabel("这条更新的搜索词").fill("ABF-306 1080p");
  await page.getByRole("button", { name: "保存并搜索" }).click();
  await expect.poll(() => data.updates[0].search_query).toBe("ABF-306 1080p");
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    0,
  );
  await page.screenshot({
    path: info.outputPath("updates.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "下载并整理", exact: true })
    .click();
  await page.getByRole("button", { name: "继续找资源" }).click();
  await page
    .getByRole("combobox", { name: "显示", exact: true })
    .selectOption("");
  await expect(
    page.getByText("已下单 1 个版本，1 个版本可选", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "下载", exact: true }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "下载并整理", exact: true })
    .click();
  await expect.poll(() => data.updates[0].orders?.length).toBe(2);
  expect(
    data.calls
      .filter((call) => call.path === "/downloads")
      .every((call) => call.body.update_id === "update-one"),
  ).toBe(true);
  await fits(page);
});

test("任务中选正片、排序、绑定字幕后整理，再调整分段与精确清理", async ({
  page,
}) => {
  const data = await fixture(page, { task: reviewTask });
  await page.goto("/#tasks/review-one");
  const review = page.getByRole("region", { name: "处理归档文件" });
  await review.getByRole("button", { name: "下移a.mp4" }).click();
  await review
    .getByLabel("字幕 unknown.srt", { exact: false })
    .selectOption("/PikPak/Temp/a.mp4");
  await review.getByRole("button", { name: "按选择整理" }).click();
  await expect(page.getByRole("heading", { name: "已归档文件" })).toBeVisible();
  const reviewed = data.calls.find((call) =>
    call.path.endsWith("/review"),
  )?.body;
  expect(reviewed.video_paths).toEqual([
    "/PikPak/Temp/a.mp4",
    "/PikPak/Temp/b.mp4",
  ]);
  expect(reviewed.segment_orders["group-one"]).toEqual([
    "/PikPak/Temp/b.mp4",
    "/PikPak/Temp/a.mp4",
  ]);
  expect(reviewed.subtitle_bindings["/PikPak/Temp/unknown.srt"]).toBe(
    "/PikPak/Temp/a.mp4",
  );
  await page.getByText("更多操作", { exact: true }).click();
  await page.getByRole("button", { name: "调整已归档分段" }).click();
  const dialog = page.getByRole("dialog", { name: "调整已归档分段" });
  await dialog.getByRole("button", { name: /下移.*Part01/ }).click();
  await dialog.getByRole("button", { name: "查看调整结果" }).click();
  expect(
    data.calls.filter((call) => call.path.endsWith("/reorder")),
  ).toHaveLength(0);
  await dialog.getByRole("button", { name: "按这个顺序调整" }).click();
  await expect(dialog).toHaveCount(0);
  await page.getByRole("button", { name: "清理任务残留" }).click();
  const cleanup = page.getByRole("dialog", { name: "清理任务残留" });
  await expect(
    cleanup.getByText("/PikPak/Temp/old-task/readme.txt", { exact: true }),
  ).toBeVisible();
  await cleanup.getByRole("button", { name: "清理这 1 项" }).click();
  expect(
    data.calls.find(
      (call) =>
        call.path.endsWith("/cleanup") && call.body.action === "confirm",
    )?.body.paths,
  ).toEqual(["/PikPak/Temp/old-task/readme.txt"]);
  await fits(page);
});

test("本机字幕可直接上传不先外网搜索，原始字幕候选可下载", async ({ page }) => {
  const data = await fixture(page, { task: completedTask });
  await page.goto("/#tasks/finished");
  await page.getByLabel("从本机上传字幕").setInputFiles({
    name: "local.srt",
    mimeType: "application/octet-stream",
    buffer: Buffer.from("1\n00:00:00,000 --> 00:00:01,000\n示例字幕\n"),
  });
  await expect
    .poll(
      () => data.calls.filter((call) => call.path.endsWith("/apply")).length,
    )
    .toBe(1);
  expect(
    data.calls.find((call) => call.path.endsWith("/subtitles/search"))?.body
      .local_only,
  ).toBe(true);
  expect(
    data.calls.find((call) => call.path.endsWith("/apply"))?.body.local_file
      .name,
  ).toBe("local.srt");
  data.jobs[0].state = "ready";
  await page.getByRole("button", { name: "查找字幕", exact: true }).click();
  await expect(
    page.getByText("ABF-306 原始字幕标题 [1080p]", { exact: true }),
  ).toBeVisible();
  await page.getByRole("radio").check();
  const downloading = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载到本机" }).click();
  expect((await downloading).suggestedFilename()).toBe(
    "ABF-306 - [1080p].zh-CN.srt",
  );
  await fits(page);
});

test("直接下载仅遇到已有版本时打开编辑，确认另存后可以继续下载", async ({
  page,
}) => {
  const data = await fixture(page, { duplicate: true, quick: true });
  await page.goto("/");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await page
    .getByRole("button", { name: "直接下载", exact: true })
    .first()
    .click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    dialog.getByRole("heading", { name: "发现已有版本" }),
  ).toBeVisible();
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    1,
  );
  await dialog.getByLabel("保留已有版本，另存这一版").check();
  await dialog.getByText("位置与命名", { exact: true }).click();
  await dialog.getByLabel("区分后缀", { exact: true }).fill("加长版");
  await expect(
    dialog.getByRole("button", { name: "下载并整理", exact: true }),
  ).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "直接下载", exact: true }).first(),
  ).toBeFocused();
  await fits(page);
});

test("本机设置和再次修改密码后保持直接使用，刷新仍自动打开", async ({
  page,
}) => {
  const data = await fixture(page);
  await page.goto("/#settings/access");
  await expect(
    page.getByText("本机直接使用，无需登录。访问密码用于需要登录的远程访问。"),
  ).toBeVisible();
  await expect(page.getByLabel("当前密码", { exact: true })).toHaveCount(0);
  await page.getByLabel("新密码", { exact: true }).fill("first-passphrase");
  await page
    .getByLabel("再次输入新密码", { exact: true })
    .fill("first-passphrase");
  await page.getByRole("button", { name: "设置密码", exact: true }).click();
  await expect(
    page.getByText("访问密码已保存，本机可以继续直接使用。"),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "修改访问密码", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "退出登录", exact: true }),
  ).toHaveCount(0);
  await page.getByLabel("新密码", { exact: true }).fill("second-passphrase");
  await page
    .getByLabel("再次输入新密码", { exact: true })
    .fill("second-passphrase");
  await page.getByRole("button", { name: "修改密码", exact: true }).click();
  await expect(page.getByLabel("新密码", { exact: true })).toHaveValue("");
  const changes = data.calls.filter((call) => call.path === "/password");
  expect(changes).toHaveLength(2);
  expect(changes.every((call) => !("current_password" in call.body))).toBe(
    true,
  );
  await page.getByRole("link", { name: "找资源", exact: true }).click();
  await page.reload();
  await expect(
    page.getByRole("heading", { name: "找资源", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "打开你的云端收藏", exact: true }),
  ).toHaveCount(0);
  await fits(page);
});

test("远程修改密码可纠正当前密码，成功后重新登录并能主动退出", async ({
  page,
}) => {
  await fixture(page, { remote: true, passwordConfigured: true });
  await page.goto("/#settings/access");
  const access = page.locator(".settings-content");
  await access.getByLabel("当前密码", { exact: true }).fill("wrong-passphrase");
  await access.getByLabel("新密码", { exact: true }).fill("updated-passphrase");
  await access
    .getByLabel("再次输入新密码", { exact: true })
    .fill("updated-passphrase");
  await access.getByRole("button", { name: "修改密码", exact: true }).click();
  await expect(
    access.getByText("当前密码不正确。", { exact: true }),
  ).toBeVisible();
  await expect(
    access.getByRole("heading", { name: "修改访问密码", exact: true }),
  ).toBeVisible();
  await access
    .getByLabel("当前密码", { exact: true })
    .fill("initial-passphrase");
  await access.getByRole("button", { name: "修改密码", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "打开你的云端收藏", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("密码已保存，请使用新密码登录。", { exact: true }),
  ).toBeVisible();
  await page.getByLabel("访问密码", { exact: true }).fill("updated-passphrase");
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(
    access.getByRole("heading", { name: "修改访问密码", exact: true }),
  ).toBeVisible();
  await access.getByRole("button", { name: "退出登录", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "打开你的云端收藏", exact: true }),
  ).toBeVisible();
  await fits(page);
});

test("字幕暂存与未知发布状态可继续保存或确认，不再被误判", async ({ page }) => {
  const data = await fixture(page, { task: completedTask });
  data.jobs.push({
    id: "subtitle-1",
    video_path: completedTask.files![0].target,
    language: "zh-CN",
    state: "staged",
    target: "/PikPak/AV/ABF-306/ABF-306 - [1080p].zh-CN.srt",
    candidates: [],
  });
  await page.goto("/#tasks/finished");
  await expect(page.getByText("已上传待保存", { exact: true })).toBeVisible();
  await page
    .getByRole("button", { name: "继续保存到视频旁", exact: true })
    .click();
  await expect(page.getByText("已保存字幕", { exact: true })).toBeVisible();

  data.jobs[0].state = "publish_unknown";
  await page.reload();
  await expect(page.getByText("正在确认保存", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "确认上次上传", exact: true }).click();
  await expect(page.getByText("已保存字幕", { exact: true })).toBeVisible();
  await fits(page);
});

test("任务列表显示字幕状态标签并适配移动端", async ({ page }) => {
  const data = await fixture(page);
  data.tasks.push(
    {
      id: "active-1",
      title: "Downloading Show",
      category: "movie",
      state: "downloading",
      active: true,
      progress: 45,
      work: { category: "movie", title: "Downloading Show" },
      created_at: "2026-12-03T12:00:00Z",
    },
    {
      id: "done-saved",
      title: "Saved Movie",
      category: "movie",
      state: "completed",
      active: false,
      progress: 100,
      subtitle_status: "saved",
      work: { category: "movie", title: "Saved Movie" },
      files: [
        {
          source: "/PikPak/Temp/s.mp4",
          target: "/PikPak/Movies/Saved.mp4",
          kind: "video",
        },
      ],
      created_at: "2026-12-03T11:00:00Z",
    },
    {
      id: "done-not-found",
      title: "No Match Movie",
      category: "movie",
      state: "completed",
      active: false,
      progress: 100,
      subtitle_status: "not_found",
      work: { category: "movie", title: "No Match Movie" },
      files: [
        {
          source: "/PikPak/Temp/nf.mp4",
          target: "/PikPak/Movies/NoMatch.mp4",
          kind: "video",
        },
      ],
      created_at: "2026-12-03T10:00:00Z",
    },
    {
      id: "done-searching",
      title: "Searching Movie",
      category: "movie",
      state: "completed",
      active: false,
      progress: 100,
      subtitle_status: "searching",
      work: { category: "movie", title: "Searching Movie" },
      files: [
        {
          source: "/PikPak/Temp/sr.mp4",
          target: "/PikPak/Movies/Searching.mp4",
          kind: "video",
        },
      ],
      created_at: "2026-12-03T09:00:00Z",
    },
    {
      id: "done-fallback-sub",
      title: "Existing Archived Sub",
      category: "movie",
      state: "completed",
      active: false,
      progress: 100,
      work: { category: "movie", title: "Existing Archived Sub" },
      files: [
        {
          source: "/PikPak/Temp/e.mp4",
          target: "/PikPak/Movies/Existing.mp4",
          kind: "video",
        },
        {
          source: "/PikPak/Temp/e.srt",
          target: "/PikPak/Movies/Existing.srt",
          kind: "subtitle",
        },
      ],
      created_at: "2026-12-03T08:00:00Z",
    },
    {
      id: "done-fallback-idle",
      title: "Idle Movie",
      category: "movie",
      state: "completed",
      active: false,
      progress: 100,
      work: { category: "movie", title: "Idle Movie" },
      files: [
        {
          source: "/PikPak/Temp/i.mp4",
          target: "/PikPak/Movies/Idle.mp4",
          kind: "video",
        },
      ],
      created_at: "2026-12-03T07:00:00Z",
    },
  );
  await page.goto("/#tasks");
  const activeRow = page.locator(".task-list li", {
    hasText: "Downloading Show",
  });
  await expect(activeRow.locator(".state-label")).toHaveCount(1);
  await expect(activeRow.getByText("下载中", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "已完成", exact: true }).click();
  await expect(
    page
      .locator(".task-list li", { hasText: "Saved Movie" })
      .getByText("已保存字幕", { exact: true }),
  ).toBeVisible();
  await expect(
    page
      .locator(".task-list li", { hasText: "No Match Movie" })
      .getByText("未找到字幕", { exact: true }),
  ).toBeVisible();
  await expect(
    page
      .locator(".task-list li", { hasText: "Searching Movie" })
      .getByText("正在找字幕", { exact: true }),
  ).toBeVisible();
  await expect(
    page
      .locator(".task-list li", { hasText: "Existing Archived Sub" })
      .getByText("已有字幕", { exact: true }),
  ).toBeVisible();
  await expect(
    page
      .locator(".task-list li", { hasText: "Idle Movie" })
      .getByText("未添字幕", { exact: true }),
  ).toBeVisible();
  await fits(page);

  data.jobs.push({
    id: "sub-nf",
    video_path: "/PikPak/Movies/NoMatch.mp4",
    language: "zh-CN",
    state: "ready",
    message: "找到 0 条匹配字幕",
    candidates: [],
  });
  await page.locator(".task-list li", { hasText: "No Match Movie" }).click();
  await expect(
    page.locator(".video-subtitle-heading").getByText("未找到字幕", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    page.locator(".video-subtitle-heading").getByText("请选择字幕"),
  ).toHaveCount(0);

  data.jobs[0].candidates = [
    {
      id: "cand-1",
      title: "匹配中文字幕",
      downloads: 42,
    },
  ];
  await page.reload();
  await expect(
    page.locator(".video-subtitle-heading").getByText("待选字幕", {
      exact: true,
    }),
  ).toBeVisible();
  await fits(page);
});
