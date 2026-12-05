import { expect, test } from "@playwright/test";
import type { ProxyState } from "../src/types";

test("新版代理状态可读取，秘密输入保持空白且不修改实际代理", async ({
  page,
}, info) => {
  test.skip(
    process.env.PIKTIDY_PROXY_READONLY !== "1",
    "Run after the updated isolated service has started.",
  );
  const writes: string[] = [];
  const failures: string[] = [];
  page.on("pageerror", (error) => failures.push(error.message));
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    if (request.method() === "GET") return route.continue();
    writes.push(`${request.method()} ${new URL(request.url()).pathname}`);
    return route.fulfill({
      status: 403,
      json: {
        code: "READONLY_INTEGRATION",
        message: "只读联调不修改实际配置。",
      },
    });
  });
  const reading = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/proxy",
  );
  await page.goto("http://127.0.0.1:8090/#settings/sources");
  const response = await reading;
  expect(response.status()).toBe(200);
  const value = (await response.json()) as ProxyState;
  expect(["off", "direct", "node", "subscription"]).toContain(value.mode);
  expect(Array.isArray(value.nodes)).toBe(true);
  for (const node of value.nodes) {
    expect(
      Object.keys(node).every((key) =>
        ["id", "name", "type", "latency_ms"].includes(key),
      ),
    ).toBe(true);
  }
  const panel = page.getByRole("region", { name: "搜索代理", exact: true });
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("OpenList 和 MetaTube 服务直接连接。");
  await expect(page.locator(".source-settings")).toContainText(
    "访问各发行来源的代理需在 MetaTube 服务中配置。",
  );
  await expect(panel.locator(".proxy-form input")).toHaveValue("");
  const selectedMode =
    value.mode === "off" ? value.saved_mode || "direct" : value.mode;
  const labels = {
    direct: "代理地址",
    node: "单条节点",
    subscription: "机场订阅",
  };
  if (selectedMode !== "off") {
    await expect(
      panel.getByRole("tab", { name: labels[selectedMode], exact: true }),
    ).toHaveAttribute("aria-selected", "true");
  }
  if (value.configured)
    await expect(panel.locator(".proxy-form input")).toHaveAttribute(
      "placeholder",
      "已保存，留空继续使用",
    );
  if ((page.viewportSize()?.width || 1440) < 600) {
    await panel
      .getByRole("heading", { name: "搜索代理", exact: true })
      .evaluate((element) =>
        element.scrollIntoView({ block: "start", behavior: "instant" }),
      );
    await page.screenshot({ path: info.outputPath("proxy-live.png") });
  } else await panel.screenshot({ path: info.outputPath("proxy-live.png") });
  expect(writes).toEqual([]);
  expect(failures).toEqual([]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
});
