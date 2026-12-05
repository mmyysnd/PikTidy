import { expect, test } from "@playwright/test";
import type { Locator, Page } from "@playwright/test";
import type { ProxyState } from "../src/types";
import { fixture } from "./fixture";

const subscription: ProxyState = {
  mode: "subscription",
  configured: true,
  source_label: "机场订阅",
  status: "ready",
  selected_node_id: "hong-kong",
  last_refresh_at: "2026-12-03T04:00:00Z",
  nodes: [
    { id: "hong-kong", name: "香港 01", type: "vmess" },
    { id: "tokyo", name: "日本 东京", type: "vless" },
    { id: "singapore", name: "新加坡 02", type: "trojan" },
  ],
};

async function paste(input: Locator, text: string) {
  await input.evaluate((element, value) => {
    const data = new DataTransfer();
    data.setData("text/plain", value);
    element.dispatchEvent(
      new ClipboardEvent("paste", {
        bubbles: true,
        cancelable: true,
        clipboardData: data,
      }),
    );
  }, text);
}
async function fits(page: Page) {
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual((page.viewportSize()?.width || 1440) + 1);
}
async function screenshot(page: Page, panel: Locator, path: string) {
  if ((page.viewportSize()?.width || 1440) < 600) {
    await panel
      .locator("h3, h4")
      .first()
      .evaluate((element) =>
        element.scrollIntoView({ block: "start", behavior: "instant" }),
      );
    await page.screenshot({ path });
  } else {
    await panel.screenshot({ path });
  }
}
function addressInput(proxy: Locator) {
  return proxy
    .locator("input")
    .and(proxy.getByLabel("代理地址", { exact: true }));
}

test("代理独立保存，粘贴单条节点自动识别，不改写其他来源输入", async ({
  page,
}, info) => {
  const data = await fixture(page);
  await page.goto("/#settings/sources");
  const proxy = page.getByRole("region", { name: "搜索代理", exact: true });
  await expect(proxy.getByText("代理已停用", { exact: true })).toBeVisible();
  await expect(proxy).toContainText("OpenList 和 MetaTube 服务直接连接。");
  await expect(page.locator(".source-settings")).toContainText(
    "访问各发行来源的代理需在 MetaTube 服务中配置。",
  );
  await page
    .getByLabel("MetaTube 服务地址", { exact: false })
    .fill("http://metatube.fixture.invalid:8081");
  await addressInput(proxy).fill("http://127.0.0.1:7890");
  await proxy.getByRole("button", { name: "保存代理", exact: true }).click();
  await expect(
    proxy.getByText("代理地址已保存。", { exact: true }),
  ).toBeVisible();
  await expect(addressInput(proxy)).toHaveValue("");
  await expect(addressInput(proxy)).toHaveAttribute(
    "placeholder",
    "已保存，留空继续使用",
  );
  expect(data.proxy.mode).toBe("direct");
  expect(
    data.calls.filter(
      (call) => call.path === "/settings" && call.method === "PATCH",
    ),
  ).toHaveLength(0);
  await expect(
    page.getByLabel("MetaTube 服务地址", { exact: false }),
  ).toHaveValue("http://metatube.fixture.invalid:8081");
  await screenshot(page, proxy, info.outputPath("proxy-direct.png"));
  await paste(
    addressInput(proxy),
    "vless://synthetic-id@node.fixture.invalid:443#个人节点",
  );
  await expect(
    proxy.getByRole("tab", { name: "单条节点", exact: true }),
  ).toHaveAttribute("aria-selected", "true");
  await expect(proxy.getByLabel("节点链接", { exact: true })).toHaveValue(
    "vless://synthetic-id@node.fixture.invalid:443#个人节点",
  );
  expect(data.proxy.mode).toBe("direct");
  await proxy.getByRole("button", { name: "导入并使用", exact: true }).click();
  await expect(
    proxy.getByText("节点已导入并启用。", { exact: true }),
  ).toBeVisible();
  await expect(proxy.getByLabel("节点链接", { exact: true })).toHaveValue("");
  expect(data.proxy.mode).toBe("node");
  expect(data.proxy.selected_node_id).toBe("single-node");
  await page.getByRole("button", { name: "保存来源设置", exact: true }).click();
  await expect(
    page.getByText("来源设置已保存。", { exact: true }),
  ).toBeVisible();
  const sourceSave = data.calls.find(
    (call) => call.path === "/settings" && call.method === "PATCH",
  )!;
  expect(sourceSave.body.metatube_url).toBe(
    "http://metatube.fixture.invalid:8081",
  );
  expect(sourceSave.body.providers).toEqual(["sukebei", "nyaa"]);
  expect(sourceSave.body).not.toHaveProperty("proxy");
  expect(sourceSave.body).not.toHaveProperty("mode");
  expect(data.proxy.mode).toBe("node");
  await fits(page);
});

test("订阅可筛选选用节点、测试和更新，停用刷新后不用重贴便可恢复", async ({
  page,
}, info) => {
  const data = await fixture(page);
  await page.goto("/#settings/sources");
  const proxy = page.getByRole("region", { name: "搜索代理", exact: true });
  await expect(proxy.getByText("代理已停用", { exact: true })).toBeVisible();
  await paste(
    addressInput(proxy),
    "https://subscription.fixture.invalid/api/subscribe?token=synthetic",
  );
  await expect(
    proxy.getByRole("tab", { name: "机场订阅", exact: true }),
  ).toHaveAttribute("aria-selected", "true");
  await proxy
    .getByRole("button", { name: "保存并获取节点", exact: true })
    .click();
  await expect(
    proxy.getByText("订阅已保存，共 3 个节点。", { exact: true }),
  ).toBeVisible();
  await expect(proxy.getByLabel("订阅链接", { exact: true })).toHaveValue("");
  await expect(
    proxy.getByRole("button", { name: "当前节点：香港 01", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await proxy.getByLabel("筛选节点", { exact: true }).fill("东京");
  await expect(proxy.locator(".proxy-node-list li")).toHaveCount(1);
  await proxy
    .getByRole("button", { name: "使用节点：日本 东京", exact: true })
    .click();
  await expect(
    proxy.getByText("已切换到 日本 东京。", { exact: true }),
  ).toBeVisible();
  await proxy.getByRole("button", { name: "测试连接", exact: true }).click();
  await expect(
    proxy.getByText("连接正常，延迟 87 ms。", { exact: true }),
  ).toBeVisible();
  expect(data.proxy.selected_node_id).toBe("tokyo");
  await proxy.getByLabel("筛选节点", { exact: true }).fill("");
  await proxy.getByRole("button", { name: "更新订阅", exact: true }).click();
  await expect(
    proxy.getByText("订阅已更新，共 4 个节点。", { exact: true }),
  ).toBeVisible();
  await expect(proxy.locator(".proxy-node-list li")).toHaveCount(4);
  await expect(
    proxy.getByRole("button", { name: "当前节点：日本 东京", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await screenshot(page, proxy, info.outputPath("proxy-subscription.png"));
  if ((page.viewportSize()?.width || 1440) < 600) {
    await proxy
      .locator(".proxy-node-heading")
      .evaluate((element) =>
        element.scrollIntoView({ block: "start", behavior: "instant" }),
      );
    await page.screenshot({ path: info.outputPath("proxy-nodes.png") });
  }
  await proxy.getByRole("button", { name: "停用代理", exact: true }).click();
  await expect(proxy.getByText("代理已停用", { exact: true })).toBeVisible();
  expect(data.proxy.configured).toBe(true);
  expect(data.proxy.saved_mode).toBe("subscription");
  expect(data.settings.proxy_configured).toBe(false);
  await page.reload();
  await expect(
    proxy.getByRole("tab", { name: "机场订阅", exact: true }),
  ).toHaveAttribute("aria-selected", "true");
  await expect(proxy.getByLabel("订阅链接", { exact: true })).toHaveValue("");
  await proxy.getByRole("button", { name: "继续使用", exact: true }).click();
  await expect(
    proxy.getByText("已继续使用保存的代理。", { exact: true }),
  ).toBeVisible();
  await expect(
    proxy.getByRole("button", { name: "当前节点：日本 东京", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  const restore = data.calls
    .filter((call) => call.path === "/proxy" && call.method === "POST")
    .at(-1)!;
  expect(restore.body).toEqual({ mode: "subscription" });
  expect(data.proxy.selected_node_id).toBe("tokyo");
  expect(data.settings.proxy_configured).toBe(true);
  await fits(page);
});

test("订阅更新、节点切换和错误导入失败后仍保留原可用节点", async ({
  page,
}, info) => {
  const data = await fixture(page, {
    proxy: subscription,
    failProxyRefresh: true,
    failProxySelect: true,
    failProxyImport: true,
  });
  await page.goto("/#settings/sources");
  const proxy = page.getByRole("region", { name: "搜索代理", exact: true });
  await expect(
    proxy.getByRole("button", { name: "当前节点：香港 01", exact: true }),
  ).toBeVisible();
  await proxy.getByRole("button", { name: "更新订阅", exact: true }).click();
  await expect(
    proxy.getByText("订阅暂时无法获取，请稍后更新。", { exact: true }),
  ).toBeVisible();
  await expect(
    proxy.getByText("当前仍使用 香港 01。", { exact: true }),
  ).toBeVisible();
  await expect(proxy.locator(".proxy-node-list li")).toHaveCount(3);
  await proxy
    .getByRole("button", { name: "使用节点：新加坡 02", exact: true })
    .click();
  await expect(
    proxy.getByText("所选节点暂时无法连接，请选择其他节点。", { exact: true }),
  ).toBeVisible();
  await expect(
    proxy.getByRole("button", { name: "当前节点：香港 01", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await screenshot(page, proxy, info.outputPath("proxy-failure.png"));
  await proxy.getByRole("tab", { name: "单条节点", exact: true }).click();
  await proxy
    .getByLabel("节点链接", { exact: true })
    .fill("vless://bad-fixture");
  await proxy.getByRole("button", { name: "导入并使用", exact: true }).click();
  await expect(
    proxy.getByText("节点链接未能识别，请检查完整链接。", { exact: true }),
  ).toBeVisible();
  await expect(
    proxy.getByText("当前仍使用 香港 01。", { exact: true }),
  ).toBeVisible();
  expect(data.proxy.mode).toBe("subscription");
  expect(data.proxy.selected_node_id).toBe("hong-kong");
  expect(data.proxy.nodes).toEqual(subscription.nodes);
  await page.reload();
  await expect(
    proxy.getByRole("button", { name: "当前节点：香港 01", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await expect(proxy.locator(".proxy-node-list li")).toHaveCount(3);
  await fits(page);
});

test("整理命名复选框与每组版本标签保持同行对齐和一致高度", async ({
  page,
}, info) => {
  const data = await fixture(page, { quick: true });
  await page.goto("/#settings/organize");
  const settings = page.locator(".settings-content");
  await settings
    .getByRole("button", { name: "演员与番号", exact: true })
    .click();
  const labels = await settings.locator(".check-wrap > label").all();
  const boxes = await Promise.all(labels.map((label) => label.boundingBox()));
  expect(boxes.every(Boolean)).toBe(true);
  const tops = boxes.map((box) => box!.y);
  const heights = boxes.map((box) => box!.height);
  expect(Math.max(...tops) - Math.min(...tops)).toBeLessThanOrEqual(1);
  expect(Math.max(...heights) - Math.min(...heights)).toBeLessThanOrEqual(1);
  for (const group of await settings.locator(".tag-group").all()) {
    const tags = await group.locator("label").all();
    const tagBoxes = await Promise.all(
      tags.map((label) => label.boundingBox()),
    );
    expect(tagBoxes.every(Boolean)).toBe(true);
    const tagHeights = tagBoxes.map((box) => box!.height);
    expect(Math.min(...tagHeights)).toBeGreaterThanOrEqual(31);
    expect(
      Math.max(...tagHeights) - Math.min(...tagHeights),
    ).toBeLessThanOrEqual(1);
    expect(Math.abs(tagBoxes[0]!.y - tagBoxes[1]!.y)).toBeLessThanOrEqual(1);
  }
  await settings.getByLabel("作品名称", { exact: true }).check();
  await settings.getByLabel("演员", { exact: true }).check();
  await settings.getByText("1080p", { exact: true }).click();
  await expect(settings.getByLabel("1080p", { exact: true })).toBeChecked();
  await settings.getByText("Remux", { exact: true }).click();
  await expect(settings.getByLabel("Remux", { exact: true })).toBeChecked();
  await expect(settings.locator(".naming-example .path")).toContainText(
    "示例作品",
  );
  await settings
    .getByRole("heading", { name: "文件夹和文件名", exact: true })
    .click();
  await screenshot(page, settings, info.outputPath("settings-alignment.png"));
  if ((page.viewportSize()?.width || 1440) < 600) {
    await settings
      .getByRole("heading", { name: "版本与字幕", exact: true })
      .evaluate((element) =>
        element.scrollIntoView({ block: "start", behavior: "instant" }),
      );
    await page.screenshot({ path: info.outputPath("settings-tags.png") });
  }
  await settings
    .getByRole("button", { name: "保存整理偏好", exact: true })
    .click();
  await expect(
    settings.getByText("整理偏好已保存，新的下载会使用这些设置。", {
      exact: true,
    }),
  ).toBeVisible();
  expect(data.settings.naming.av).toEqual(["code", "title", "actor"]);
  expect(data.settings.version_tag_preferences.av).toEqual(["1080p", "Remux"]);
  await fits(page);
});

test("磁力资源设置可勾选并保存 BT4G 和 BTSOW 搜索来源", async ({ page }) => {
  const data = await fixture(page);
  await page.goto("/#settings/sources");
  const bt4g = page.getByLabel("BT4G", { exact: false });
  const btsow = page.getByLabel("BTSOW", { exact: false });
  await expect(bt4g).not.toBeChecked();
  await expect(btsow).not.toBeChecked();
  await bt4g.check();
  await btsow.check();
  await page.getByRole("button", { name: "保存来源设置", exact: true }).click();
  await expect(
    page.getByText("来源设置已保存。", { exact: true }),
  ).toBeVisible();
  const patchCall = data.calls.find(
    (call) => call.path === "/settings" && call.method === "PATCH",
  )!;
  expect(patchCall.body.providers).toEqual(["sukebei", "nyaa", "bt4g", "btsow"]);
  await fits(page);
});
