import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { fixture } from "./fixture";

async function search(page: Page) {
  await page.goto("/#resources");
  await page.getByLabel("片名、演员、番号或磁力链接").fill("ABF-306");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
}

test("直接下载单击提交，不显示确认抽屉且不另做下载预览", async ({ page }) => {
  const data = await fixture(page, { quick: true });
  await search(page);
  await page
    .getByRole("button", { name: "直接下载", exact: true })
    .first()
    .click();
  await expect(
    page.getByText("已按默认配置加入下载队列。", { exact: false }),
  ).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const requests = data.calls.filter((call) => call.path === "/downloads");
  expect(requests).toHaveLength(1);
  expect(requests[0].body).toEqual({
    candidate_id: "candidate-a",
    quick: true,
  });
  expect(requests[0].key).toBeTruthy();
  expect(
    data.calls.filter((call) => call.path === "/downloads/prepare"),
  ).toHaveLength(0);
  expect(data.tasks).toHaveLength(1);
  await expect(
    page.getByRole("link", { name: "查看任务", exact: true }).first(),
  ).toHaveAttribute("href", "#tasks/task-1");
});

test("追更直接下载只提交资源与发行身份，当前下载默认配置由后端使用", async ({
  page,
}) => {
  const data = await fixture(page, { quick: true, subscriptions: true });
  data.settings.quick_order_subtitle_auto_search = true;
  data.settings.keep_subtitles = true;
  data.updates[0].work.keep_subtitles = false;
  data.updates[0].work.actor_layer = false;
  await page.goto("/#updates");
  await page
    .getByRole("button", { name: "选择版本", exact: true })
    .first()
    .click();
  await page
    .getByRole("button", { name: "直接下载", exact: true })
    .first()
    .click();
  await expect
    .poll(() => data.calls.filter((call) => call.path === "/downloads").length)
    .toBe(1);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const request = data.calls.find((call) => call.path === "/downloads")!;
  expect(request.body).toEqual({
    candidate_id: "candidate-a",
    update_id: "update-one",
    quick: true,
  });
  expect(request.body).not.toHaveProperty("work");
  expect(request.body).not.toHaveProperty("target_dir");
  expect(request.body).not.toHaveProperty("subtitle_auto_search");
  expect(
    data.calls.filter((call) => call.path === "/downloads/prepare"),
  ).toHaveLength(0);
  expect(data.updates[0].orders?.[0].task_id).toBe("task-1");
});

test("直接下载只防当前条目连点，不阻塞其他条目并发提交并各自保留回执", async ({
  page,
}) => {
  const data = await fixture(page, { quick: true });
  let releaseFirst: (() => void) | undefined;
  const firstGate = new Promise<void>((resolve) => {
    releaseFirst = resolve;
  });
  const entered: string[] = [];
  await page.route("**/api/downloads", async (route) => {
    const body = route.request().postDataJSON();
    entered.push(body.candidate_id);
    if (body.candidate_id === "candidate-a") await firstGate;
    await route.fallback();
  });
  await search(page);
  const firstButton = page
    .getByRole("button", { name: "直接下载", exact: true })
    .first();
  const secondButton = page
    .getByRole("button", { name: "直接下载", exact: true })
    .nth(1);
  await firstButton.click();
  await expect.poll(() => entered.length).toBe(1);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(firstButton).toHaveAttribute("aria-busy", "true");
  await expect(firstButton).toHaveAttribute("aria-disabled", "true");
  await expect(firstButton).toBeDisabled();
  await firstButton.click({ force: true });
  await expect(secondButton).toBeEnabled();
  await secondButton.click();
  await expect.poll(() => entered).toEqual(["candidate-a", "candidate-b"]);
  await expect.poll(() => data.tasks.length).toBe(1);
  releaseFirst?.();
  await expect.poll(() => data.tasks.length).toBe(2);
  await firstButton.click();
  expect(data.calls.filter((call) => call.path === "/downloads")).toHaveLength(
    2,
  );
  await expect(page.locator(".quick-feedback .message-success")).toHaveCount(2);
});

test("直接下载回包丢失时保留同一笔请求，恢复不创建第二笔任务", async ({
  page,
}) => {
  const data = await fixture(page, { quick: true, failFirstDownload: true });
  await search(page);
  await page
    .getByRole("button", { name: "直接下载", exact: true })
    .first()
    .click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    dialog.getByText("尚未收到下载结果", { exact: false }),
  ).toBeVisible();
  expect(data.tasks).toHaveLength(1);
  expect(
    data.calls.filter((call) => call.path === "/downloads/prepare"),
  ).toHaveLength(0);
  const first = data.calls.find((call) => call.path === "/downloads")!;
  await page.reload();
  await page
    .getByRole("button", { name: "确认原下载结果", exact: true })
    .click();
  await expect(
    page.getByRole("dialog", { name: "已开始下载", exact: true }),
  ).toBeVisible();
  const requests = data.calls.filter((call) => call.path === "/downloads");
  expect(requests).toHaveLength(2);
  expect(requests[1].key).toBe(first.key);
  expect(requests[1].body).toEqual(first.body);
  expect(data.tasks).toHaveLength(1);
});

test("仅当直接下载实际遇到已有版本时打开可修改的抽屉", async ({ page }) => {
  const data = await fixture(page, { quick: true, duplicate: true });
  await page.route("**/api/downloads", async (route) => {
    const request = route.request();
    if (!request.postDataJSON().quick) return route.fallback();
    await route.fulfill({
      status: 409,
      json: {
        code: "DUPLICATE_FOUND",
        message: "已找到同作品文件，请核对版本后继续下载。",
        details: {
          work: { category: "av", title: "ABF-306", code: "ABF-306" },
          target: {
            work_dir: "/PikPak/AV/ABF-306",
            file_dir: "/PikPak/AV/ABF-306",
          },
          duplicates: [
            {
              kind: "work",
              message: "已有同作品文件",
              path: "/PikPak/AV/ABF-306/ABF-306.mp4",
            },
          ],
          can_download: true,
          warnings: [],
        },
      },
    });
  });
  await search(page);
  await page
    .getByRole("button", { name: "直接下载", exact: true })
    .first()
    .click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    dialog.getByRole("heading", { name: "发现已有版本" }),
  ).toBeVisible();
  expect(data.tasks).toHaveLength(0);
  await dialog.getByLabel("保留已有版本，另存这一版").check();
  await dialog.getByText("位置与命名", { exact: true }).click();
  await dialog.getByLabel("区分后缀", { exact: true }).fill("加长版");
  await dialog.getByRole("button", { name: "下载并整理", exact: true }).click();
  await expect(
    page.getByRole("dialog", { name: "已开始下载", exact: true }),
  ).toBeVisible();
  const manual = data.calls.find((call) => call.path === "/downloads")!;
  expect(manual.body.quick).toBeUndefined();
  expect(manual.body.allow_duplicate).toBe(true);
  expect(manual.body.work.suffix).toBe("加长版");
  expect(data.tasks).toHaveLength(1);
});

test("追更打开下载抽屉时由后端按当前整理偏好预选版本标签", async ({ page }) => {
  const data = await fixture(page, { subscriptions: true });
  data.settings.version_tag_preferences = {
    movie: [],
    tv: [],
    av: ["1080p"],
  };
  data.updates[0].work.tags = [];
  let prepareBody: Record<string, any> | undefined;
  await page.route("**/api/downloads/prepare", async (route) => {
    const body = route.request().postDataJSON();
    prepareBody ??= body;
    await route.fulfill({
      status: 200,
      json: {
        work: {
          ...data.updates[0].work,
          ...body.work,
          tags:
            "tags" in (body.work || {})
              ? body.work.tags
              : data.settings.version_tag_preferences.av,
        },
        target: {
          work_dir: "/PikPak/AV/ABF-306",
          file_dir: "/PikPak/AV/ABF-306",
          file_path: "/PikPak/AV/ABF-306/ABF-306 - [1080p].mp4",
        },
        duplicates: [],
        can_download: true,
        warnings: [],
      },
    });
  });
  await page.goto("/#updates");
  await page
    .getByRole("button", { name: "选择版本", exact: true })
    .first()
    .click();
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await dialog.getByText("位置与命名", { exact: true }).click();
  await expect(dialog.getByLabel("1080p", { exact: true })).toBeChecked();
  expect(prepareBody?.work).not.toHaveProperty("tags");
});

test("追更连续点击直接下载在后台异步提交，单个失败单独提示且互不阻塞", async ({
  page,
}) => {
  const data = await fixture(page, { quick: true, subscriptions: true });
  data.updates.push(
    {
      id: "update-two",
      state: "ready",
      title: "XYZ-200 第二条新作",
      release_date: "2026-11-29",
      work: { category: "av", title: "XYZ-200", code: "XYZ-200" },
      subscription_ids: ["sub-one"],
      candidates: [
        {
          id: "candidate-fail",
          title: "XYZ-200 [1080p] 损坏资源",
          provider_id: "sukebei",
          sources: ["sukebei"],
          size_bytes: 2_100_000_000,
          seeders: 12,
          downloads: 3,
          labels: ["1080p"],
          magnet_state: "ready",
        },
      ],
    },
    {
      id: "update-three",
      state: "ready",
      title: "MNO-300 第三条新作",
      release_date: "2026-11-30",
      work: { category: "av", title: "MNO-300", code: "MNO-300" },
      subscription_ids: ["sub-one"],
      candidates: [
        {
          id: "candidate-ok",
          title: "MNO-300 [1080p]",
          provider_id: "nyaa",
          sources: ["nyaa"],
          size_bytes: 2_600_000_000,
          seeders: 30,
          downloads: 8,
          labels: ["1080p"],
          magnet_state: "ready",
        },
      ],
    },
  );
  let releaseFirst: (() => void) | undefined;
  const firstGate = new Promise<void>((resolve) => {
    releaseFirst = resolve;
  });
  const entered: string[] = [];
  await page.route("**/api/downloads", async (route) => {
    const body = route.request().postDataJSON();
    entered.push(body.candidate_id);
    if (body.candidate_id === "candidate-a") {
      await firstGate;
      return route.fallback();
    }
    if (body.candidate_id === "candidate-fail") {
      return route.fulfill({
        status: 404,
        json: {
          code: "MISSING_CANDIDATE",
          message: "第二条资源的候选已失效，请重新搜索。",
        },
      });
    }
    await route.fallback();
  });

  await page.goto("/#updates");
  await page
    .getByRole("button", { name: "选择版本", exact: true })
    .first()
    .click();
  const firstQuick = page
    .getByRole("button", { name: "直接下载", exact: true })
    .first();
  await firstQuick.click();
  await expect.poll(() => entered).toEqual(["candidate-a"]);
  await expect(firstQuick).toHaveAttribute("aria-busy", "true");
  await expect(firstQuick).toBeDisabled();
  await firstQuick.click({ force: true });
  expect(entered).toEqual(["candidate-a"]);

  const secondEntry = page
    .locator(".update-entry")
    .filter({ hasText: "XYZ-200 第二条新作" });
  await secondEntry
    .getByRole("button", { name: "选择版本", exact: true })
    .click();
  await secondEntry
    .getByRole("button", { name: "直接下载", exact: true })
    .click();

  const thirdEntry = page
    .locator(".update-entry")
    .filter({ hasText: "MNO-300 第三条新作" });
  await thirdEntry
    .getByRole("button", { name: "选择版本", exact: true })
    .click();
  await thirdEntry
    .getByRole("button", { name: "直接下载", exact: true })
    .click();

  await expect
    .poll(() => entered)
    .toEqual(["candidate-a", "candidate-fail", "candidate-ok"]);
  await expect(page.getByRole("dialog")).toHaveCount(0);

  const errorCard = page.locator(".quick-feedback .message-error");
  await expect(errorCard).toHaveCount(1);
  await expect(errorCard).toContainText("XYZ-200 [1080p] 损坏资源");
  await expect(errorCard).toContainText("第二条资源的候选已失效，请重新搜索。");
  await expect(page.locator(".quick-feedback .message-success")).toHaveCount(1);

  releaseFirst?.();
  await expect.poll(() => data.tasks.length).toBe(2);
  await expect(page.locator(".quick-feedback .message-success")).toHaveCount(2);
  await expect(errorCard).toBeVisible();

  await errorCard
    .getByRole("button", { name: "关闭提示", exact: true })
    .click();
  await expect(errorCard).toHaveCount(0);
  await expect(page.locator(".quick-feedback .message-success")).toHaveCount(2);
});

test("追更并发提交遇到需要补充信息的失败时不打断后续操作，可单独点开处理", async ({
  page,
}) => {
  const data = await fixture(page, { quick: true, subscriptions: true });
  let releaseFirst: (() => void) | undefined;
  const firstGate = new Promise<void>((resolve) => {
    releaseFirst = resolve;
  });
  const duplicateDetails = {
    work: { category: "av", title: "ABF-306", code: "ABF-306" },
    target: {
      work_dir: "/PikPak/AV/ABF-306",
      file_dir: "/PikPak/AV/ABF-306",
    },
    duplicates: [
      {
        kind: "work",
        message: "已有同作品文件",
        path: "/PikPak/AV/ABF-306/ABF-306.mp4",
      },
    ],
    can_download: true,
    warnings: [],
  };
  await page.route("**/api/downloads/prepare", async (route) => {
    if (route.request().postDataJSON().candidate_id !== "candidate-b")
      return route.fallback();
    return route.fulfill({ status: 200, json: duplicateDetails });
  });
  await page.route("**/api/downloads", async (route) => {
    const body = route.request().postDataJSON();
    if (!body.quick) return route.fallback();
    if (body.candidate_id === "candidate-a") {
      await firstGate;
      return route.fallback();
    }
    return route.fulfill({
      status: 409,
      json: {
        code: "DUPLICATE_FOUND",
        message: "已找到同作品文件，请核对版本后继续下载。",
        details: duplicateDetails,
      },
    });
  });

  await page.goto("/#updates");
  await page
    .getByRole("button", { name: "选择版本", exact: true })
    .first()
    .click();
  const buttons = page.getByRole("button", { name: "直接下载", exact: true });
  await buttons.first().click();
  await expect(buttons.first()).toHaveAttribute("aria-busy", "true");
  await buttons.nth(1).click();

  const errorCard = page.locator(".quick-feedback .message-error");
  await expect(errorCard).toContainText("ABF-306 [720p]");
  await expect(errorCard).toContainText("已找到同作品文件");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  releaseFirst?.();
  await expect.poll(() => data.tasks.length).toBe(1);
  await errorCard
    .getByRole("button", { name: "补充信息并下载", exact: true })
    .click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(
    dialog.getByRole("heading", { name: "发现已有版本" }),
  ).toBeVisible();
});

test("直接下载成功提示会自动关闭且长标题不出现横向滚动条，失败提示保留", async ({
  page,
}) => {
  await page.clock.install();
  const longTitle =
    "長いタイトルのテスト资源_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA [1080p]";
  await fixture(page, { quick: true });
  await page.route("**/api/downloads", async (route) => {
    const body = route.request().postDataJSON();
    if (body.candidate_id === "candidate-b") {
      return route.fulfill({
        status: 409,
        json: { code: "CANDIDATE_GONE", message: "候选已失效。" },
      });
    }
    return route.fulfill({
      status: 200,
      json: {
        id: "task-long",
        title: longTitle,
        category: "av",
        state: "queued",
        active: true,
      },
    });
  });

  await search(page);
  const buttons = page.getByRole("button", { name: "直接下载", exact: true });
  await buttons.first().click();
  await buttons.nth(1).click();

  const feedback = page.locator(".quick-feedback");
  await expect(feedback.locator(".message-success")).toHaveCount(1);
  await expect(feedback.locator(".message-error")).toHaveCount(1);
  expect(
    await feedback.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBe(true);

  await page.clock.runFor(4600);
  await expect(feedback.locator(".message-success")).toHaveCount(0);
  await expect(feedback.locator(".message-error")).toHaveCount(1);
});
