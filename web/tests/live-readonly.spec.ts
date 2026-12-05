import { expect, test } from "@playwright/test";

test("独立新版服务的历史与下载位置可读，真实云盘写入被禁止", async ({
  page,
}, info) => {
  test.skip(
    process.env.PIKTIDY_LIVE_READONLY !== "1",
    "Only run against the separately started read-only integration service.",
  );
  const failures: string[] = [];
  page.on("pageerror", (error) => failures.push(error.message));
  const calls: string[] = [];
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    calls.push(`${request.method()} ${path}`);
    if (
      request.method() === "GET" ||
      [
        "/api/downloads/prepare",
        "/api/cloud/browse",
        "/api/naming/preview",
        "/api/magnets/parse",
      ].includes(path)
    )
      return route.continue();
    return route.fulfill({
      status: 403,
      json: {
        code: "READONLY_INTEGRATION",
        message: "只读联调禁止真实云盘写入。",
      },
    });
  });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "找资源", exact: true }),
  ).toBeVisible();
  await page.screenshot({
    path: info.outputPath("live-home.png"),
    fullPage: true,
  });
  await page.getByRole("link", { name: "任务", exact: true }).click();
  await page.getByRole("button", { name: "已完成", exact: true }).click();
  await expect(page.locator(".task-list li").first()).toBeVisible();
  await page.screenshot({
    path: info.outputPath("live-tasks.png"),
    fullPage: true,
  });
  await page.locator(".task-list a").first().click();
  await expect(
    page.getByRole("heading", { name: "已归档文件", exact: true }),
  ).toBeVisible();
  await expect(page.locator(".archived-files .path").first()).toBeVisible();
  await page.screenshot({
    path: info.outputPath("live-task-detail.png"),
    fullPage: true,
  });
  await page.getByRole("link", { name: "追更", exact: true }).click();
  await expect(page.locator(".update-entry").first()).toBeVisible();
  await page.locator(".update-entry .update-title").first().click();
  await expect(
    page.locator(".update-content .resource-row").first(),
  ).toBeVisible();
  await page.screenshot({ path: info.outputPath("live-updates.png") });
  const preparation = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === "/api/downloads/prepare" &&
      response.request().method() === "POST",
  );
  await page.getByRole("button", { name: "下载", exact: true }).first().click();
  const dialog = page.getByRole("dialog", { name: "下载并整理", exact: true });
  await expect(dialog.getByLabel("作品名称", { exact: true })).not.toHaveValue(
    "",
  );
  await expect(dialog.locator(".destination .path").first()).toContainText(
    "/Pik/AV",
  );
  const prepared = await preparation;
  expect(prepared.status()).toBe(200);
  await expect(dialog.getByText("正在核对…", { exact: true })).toHaveCount(0);
  await expect(
    dialog.getByText("正在核对存放位置…", { exact: true }),
  ).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("live-download.png") });
  await dialog.getByRole("button", { name: "关闭", exact: true }).click();
  await page.getByRole("link", { name: "设置", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "云盘与目录", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "选择演员与番号目录", exact: true })
    .click();
  const browser = page.getByRole("dialog", {
    name: "选择云盘目录",
    exact: true,
  });
  await expect(browser.locator(".browser-path")).toContainText("/Pik/AV");
  await page.screenshot({
    path: info.outputPath("live-directory.png"),
    fullPage: true,
  });
  expect(
    calls.filter((call) => /^POST \/api\/downloads$/.test(call)),
  ).toHaveLength(0);
  expect(failures).toEqual([]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
});
