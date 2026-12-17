import { test, expect } from "@playwright/test";
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomBytes } from "node:crypto";
import { createServer } from "node:net";
import { once } from "node:events";

async function port() {
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  if (!address || typeof address === "string") throw Error();
  server.close();
  return address.port;
}
test("初始化、双端口隔离、配置、移动端与会话", async ({
  page,
  request,
}, info) => {
  const dir = mkdtempSync(join(tmpdir(), "zmusic-ui-"));
  const config = join(dir, "config.yaml");
  const player = await port(),
    admin = await port();
  writeFileSync(
    config,
    readFileSync("../config.example.yaml", "utf8")
      .replace("18025", String(player))
      .replace("18026", String(admin)),
  );
  const server = spawn(
    process.env.TEST_PYTHON || "python",
    ["-m", "zmusic", config],
    { cwd: "..", env: { ...process.env, ZMUSIC_DATA: dir }, stdio: "inherit" },
  );
  const url = "http://127.0.0.1:" + admin;
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  try {
    await expect
      .poll(
        async () =>
          request
            .get(url + "/api/session")
            .then((r) => r.status())
            .catch(() => 0),
        { timeout: 15000 },
      )
      .toBe(200);
    expect((await request.get(url + "/api/config")).status()).toBe(401);
    expect(
      (
        await request.get("http://127.0.0.1:" + player + "/api/config")
      ).status(),
    ).toBe(404);
    await page.goto(url);
    await page.screenshot({ path: info.outputPath("setup.png") });
    const password = randomBytes(18).toString("hex");
    await page
      .getByLabel("初始化码")
      .fill(readFileSync(join(dir, "bootstrap.txt"), "utf8"));
    await page.getByLabel("管理密码").fill(password);
    await page.getByText("创建并进入").click();
    await expect(page.getByRole("heading", { name: "运行概览" })).toBeVisible();
    await page.screenshot({
      path: info.outputPath("dashboard.png"),
      fullPage: true,
    });
    const probe = await request.get(
      "http://127.0.0.1:" +
        player +
        "/rest/unsupportedCall.view?t=private_test",
      { headers: { "User-Agent": "Android test", Range: "bytes=0-" } },
    );
    expect(probe.status()).toBe(404);
    await page.getByText("运行日志", { exact: true }).click();
    await page.getByRole("combobox").selectOption("switch");
    await expect(page.locator("tbody")).toContainText("unsupportedCall.view");
    await page.locator("summary").filter({ hasText: "android" }).click();
    await expect(page.getByText(/^到达 /)).toBeVisible();
    await expect(page.locator("body")).not.toContainText("private_test");
    await page.screenshot({
      path: info.outputPath("trace.png"),
      fullPage: true,
    });
    await page.getByText("目录映射", { exact: true }).click();
    await page
      .getByLabel("极音乐返回的完整文件路径")
      .fill("/zspace/extdev/EXAMPLE_DISK/音乐/演示.mp3");
    await page.getByText("预览转换").click();
    await expect(
      page.getByText("/音乐/演示.mp3", { exact: true }),
    ).toBeVisible();
    await page.getByLabel("名称", { exact: true }).fill("测试映射");
    await page.getByText("保存配置").click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    expect(readFileSync(config, "utf8")).toContain("测试映射");
    await page.setViewportSize({ width: 390, height: 844 });
    for (const label of [
      "运行概览",
      "文件缓存",
      "服务连接",
      "CDN 域名",
      "运行日志",
      "单曲诊断",
      "系统设置",
    ]) {
      await page.getByLabel("打开菜单").click();
      await page.locator("nav").getByText(label, { exact: true }).click();
      await expect(
        page.getByRole("heading", { name: label, exact: true }),
      ).toBeVisible();
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBeLessThanOrEqual(390);
      if (label === "运行概览")
        await page.screenshot({
          path: info.outputPath("mobile.png"),
          fullPage: true,
        });
    }
    await page.getByLabel("切换主题").click();
    await page.getByLabel("退出登录").click();
    await expect(page.getByText("登录管理后台")).toBeVisible();
    await page.getByLabel("管理密码").fill(password);
    await page.getByRole("button", { name: "登录" }).click();
    await expect(page.getByLabel("退出登录")).toBeVisible();
    expect(errors).toEqual([]);
  } finally {
    await page.close();
    if (server.exitCode === null) {
      const stopped = once(server, "exit");
      server.kill();
      await stopped;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});
