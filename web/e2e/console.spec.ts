import { test, expect } from "@playwright/test";
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomBytes } from "node:crypto";
import { createServer } from "node:net";
import { createServer as createHttpServer } from "node:http";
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
  const musicPort = await port();
  const upstream = createHttpServer((req, res) => {
    const song = {
      id: "fixture",
      title: "测试单曲",
      artist: "测试歌手",
      size: 456789,
      path: "/unmapped/song.mp3",
    };
    const requestUrl = new URL(req.url || "/", "http://localhost");
    const result = requestUrl.pathname.includes("search3")
      ? { searchResult3: { song: [song] } }
      : { song };
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({ "subsonic-response": { status: "ok", ...result } }),
    );
  });
  upstream.listen(musicPort, "127.0.0.1");
  await once(upstream, "listening");
  writeFileSync(
    config,
    readFileSync("../config.example.yaml", "utf8")
      .replace("nas.example.invalid:8025", "127.0.0.1:" + musicPort)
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
    await page.getByRole("link", { name: "音乐资料库" }).click();
    await expect(page.getByText(/暂无曲目。/)).toBeVisible();
    await page.getByRole("button", { name: "扫描曲库" }).click();
    await expect(page.getByRole("button", { name: "全量扫描" })).toBeDisabled();
    await page.getByLabel("极音乐账号").fill("test");
    await page.getByLabel("极音乐密码（仅本次任务）").fill("fake");
    await page.getByLabel("单曲 ID").fill("fixture");
    await page.getByRole("button", { name: "按 ID 调查单曲" }).click();
    await expect(page.getByText(/对照调查 · 部分失败/)).toBeVisible({
      timeout: 10000,
    });
    await page.getByRole("button", { name: "曲目", exact: true }).click();
    await page.getByRole("button", { name: "测试单曲" }).click();
    await expect(page.getByText("现场核验")).toBeVisible();
    await page.getByRole("button", { name: "标记缺失" }).click();
    await expect(page.getByText("已记录现场结果")).toBeVisible();
    await page.getByRole("button", { name: "调查报告" }).click();
    await page.getByRole("button", { name: "生成报告" }).click();
    await expect(
      page.getByText("100.00%", { exact: true }).first(),
    ).toBeVisible();
    await page.getByLabel("报告范围").selectOption("latest");
    await page.getByRole("button", { name: "生成报告" }).click();
    await expect(page.getByText("入选 1 首")).toBeVisible();
    await page.getByRole("button", { name: "曲名", exact: true }).click();
    await expect(page.getByText("曲名 · 逐曲证据")).toBeVisible();
    for (const [tab, text] of [
      ["质量总览", /当前分区 · 1 首/],
      ["专辑曲序", "曲序可信度检查"],
      ["冲突复核", "字段冲突复核"],
      ["失败排查", "全部阶段"],
      ["全部阶段", "返回失败记录"],
    ] as const) {
      await page.getByRole("button", { name: tab, exact: true }).click();
      await expect(page.getByText(text).first()).toBeVisible();
    }
    await page.getByRole("button", { name: "专辑复核" }).click();
    await page.getByRole("button", { name: "查找同名候选" }).click();
    await expect(page.getByText("共 0 首")).toBeVisible();
    await page.getByRole("button", { name: "资料库维护" }).click();
    await page.getByRole("button", { name: "立即备份" }).click();
    await expect(page.getByText(/library-.*bak/)).toBeVisible();
    await page.getByRole("link", { name: "运行概览" }).click();
    await page.screenshot({
      path: info.outputPath("dashboard.png"),
      fullPage: true,
    });
    await expect(page.getByText("最近直链请求")).toBeVisible();
    await expect(page.getByText("客户端播放上报")).toBeVisible();
    await expect(page.getByText("等待首条播放请求")).toBeVisible();
    await page.route("**/api/logs?kind=*", async (route) => {
      const media = route.request().url().endsWith("media");
      const ts = Math.floor(Date.now() / 1000);
      await route.fulfill({
        json: [
          {
            seq: media ? 1 : 2,
            ts,
            media: media ? 1 : 0,
            song: "demo-hash",
            title: media ? "演示曲目" : null,
            route: media ? "stream" : "scrobble",
            status: media ? 302 : 200,
            code: "ok",
            trace: {
              method: "GET",
              report: media ? undefined : "playing",
              end: ts * 1000,
              stages: {},
            },
          },
        ],
      });
    });
    await page.getByLabel("统计范围").selectOption("72");
    await expect(page.getByText("关联取链曲名 · 演示曲目")).toBeVisible();
    await expect(page.getByText(/正在播放上报/)).toBeVisible();
    await page.unroute("**/api/logs?kind=*");
    await expect(page.getByText("每 3 小时 · 近 72 小时")).toBeVisible();
    await expect(page.locator(".elapsed")).toContainText("分钟");
    const calls: string[] = [];
    await page.route("**/api/probe", async (route) => {
      const action = route.request().postDataJSON().action;
      calls.push(action);
      await route.fulfill(
        action === "drive"
          ? { status: 503, json: { error: "session_expired" } }
          : { json: { steps: [] } },
      );
    });
    await page.getByRole("button", { name: "全部检测" }).click();
    await expect.poll(() => calls.length).toBe(3);
    expect(calls.sort()).toEqual(["drive", "music", "tgtodrive"]);
    await page.unroute("**/api/probe");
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
    await request.get("http://127.0.0.1:" + player + "/rest/stream?id=demo");
    await page.getByRole("combobox").selectOption("media");
    await page.getByRole("button", { name: "单曲诊断 ↗" }).first().click();
    await expect(page.getByText(/只有匿名标识/)).toBeVisible();
    await expect(page.getByText("按 ID 对照测速")).toBeVisible();
    await page.route("**/api/probe", async (route) => {
      expect(route.request().postDataJSON().action).toBe("benchmark");
      await route.fulfill({
        json: {
          title: "测试测速",
          size: 100,
          host: "example.org",
          steps: [],
          samples: [
            { hit: 0, stages: { find: 40 }, ms: 120 },
            { hit: 1, stages: {}, ms: 75 },
          ],
        },
      });
    });
    await page.getByLabel("歌名或歌曲 ID").fill("demo");
    await page.getByText("按 ID 对照测速").click();
    await expect(page.getByRole("cell", { name: "75 ms" })).toBeVisible();
    await page.unroute("**/api/probe");
    await page.getByText("返回原筛选").click();
    await expect(page.getByRole("combobox")).toHaveValue("media");
    await page.getByText("目录映射", { exact: true }).click();
    await page
      .getByLabel("极音乐返回的完整文件路径")
      .fill("/zspace/extdev/EXAMPLE_DISK/音乐/演示.mp3");
    await page.getByText("预览转换").click();
    await expect(
      page.getByText("/音乐/演示.mp3", { exact: true }),
    ).toBeVisible();
    await page.getByLabel("名称", { exact: true }).fill("测试映射");
    await page.route(
      "**/api/config",
      async (route) =>
        route.fulfill({ status: 409, json: { error: "backup_readonly" } }),
      { times: 1 },
    );
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText(/无法写入 .*backups/)).toBeVisible();
    await expect(page.getByLabel("名称", { exact: true })).toHaveValue(
      "测试映射",
    );
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    expect(readFileSync(config, "utf8")).toContain("测试映射");
    await page.setViewportSize({ width: 900, height: 480 });
    await page.evaluate(() => (document.documentElement.style.zoom = "125%"));
    await page
      .getByRole("button", { name: "保存配置", exact: true })
      .scrollIntoViewIfNeeded();
    await expect(
      page.getByRole("button", { name: "保存配置", exact: true }),
    ).toBeInViewport();
    await page.evaluate(() => (document.documentElement.style.zoom = "100%"));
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
    await page.getByLabel("打开菜单").click();
    await page.locator("nav").getByText("服务连接", { exact: true }).click();
    await page.getByLabel("自动检测三项服务").check();
    await page.getByLabel(/间隔（5/).fill("60");
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    expect(readFileSync(config, "utf8")).toContain("check_minutes: 60");
    await page.getByLabel("切换主题").click();
    await page.getByLabel("退出登录").click();
    await expect(page.getByText("登录管理后台")).toBeVisible();
    await page.getByLabel("管理密码").fill(password);
    await page.getByRole("button", { name: "登录" }).click();
    await expect(page.getByLabel("退出登录")).toBeVisible();
    expect(errors).toEqual([]);
  } finally {
    upstream.close();
    await page.close();
    if (server.exitCode === null) {
      const stopped = once(server, "exit");
      server.kill();
      await stopped;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});
