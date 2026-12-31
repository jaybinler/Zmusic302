import { test, expect } from "@playwright/test";
import { execFileSync, spawn } from "node:child_process";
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
    if (requestUrl.pathname === "/rest/getCoverArt.view") {
      res.writeHead(503);
      res.end("private_upstream");
      return;
    }
    const result = requestUrl.pathname.includes("search3")
      ? {
          searchResult3: {
            song: Number(requestUrl.searchParams.get("songOffset"))
              ? []
              : [song],
          },
        }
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
    [
      "-c",
      `import runpy
from zmusic import providers
async def sample(source, query, timeout):
    if source == "qq":
        import asyncio
        await asyncio.sleep(0.6)
        row = dict(source="qq", id="mock-mid", title="测试单曲", artist="测试歌手")
        if isinstance(query,dict):
            row.update(album="快速搜索专辑",loaded=True,lyrics="匿名歌词样本")
            if not query.get("_skipCover"):
                import io
                from PIL import Image
                image = io.BytesIO()
                Image.new("RGB",(128,128),"red").save(image,format="PNG")
                row.update(providers._image(image.getvalue()))
        return [row]
    assert source == "lrc"
    return [dict(source="lrc", id="mock-1", title="测试单曲", artist="测试歌手", album="模拟专辑", lyrics="歌词预览样本")]
providers.fetch = sample
runpy.run_module("zmusic", run_name="__main__")`,
      config,
    ],
    {
      cwd: "..",
      env: {
        ...process.env,
        ZMUSIC_DATA: dir,
        ZMUSIC_SOURCE_ROOT: "",
      },
      stdio: "inherit",
    },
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
    await page.route("**/api/stats?hours=*", async (route) => {
      const response = await route.fetch();
      await route.fulfill({
        response,
        json: {
          ...(await response.json()),
          hosts: [
            { host: "x.edge.115cdn.net", seen: 1 },
            { host: "fake115cdn.net", seen: 2 },
          ],
        },
      });
    });
    await page.getByRole("link", { name: "CDN 域名" }).click();
    const ruleInput = page.getByLabel("CDN 主机或通配符");
    await ruleInput.fill("*.co.uk");
    await page.getByRole("button", { name: "验证并添加" }).click();
    await expect(page.getByText(/不支持公共后缀/)).toBeVisible();
    await ruleInput.fill("*.Media.Example.org");
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "验证并添加" }).click();
    await expect(
      page.getByText("*.media.example.org", { exact: true }),
    ).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "批准全部 115 CDN 子域名" }).click();
    await expect(page.getByText("*.115cdn.net", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    await expect(page.getByText("覆盖 1 个已发现主机")).toBeVisible();
    await expect(page.getByText("fake115cdn.net")).toBeVisible();
    await expect(page.getByText("x.edge.115cdn.net")).toHaveCount(0);
    // 保存会异步刷新统计。等所有模拟响应完成后，再重载验证真实配置。
    await page.unrouteAll({ behavior: "wait" });
    await page.reload();
    await expect(page.getByText("*.115cdn.net", { exact: true })).toBeVisible();
    await page
      .getByRole("button", { name: "移除", exact: true })
      .last()
      .click();
    await expect(
      page.getByRole("button", { name: "批准全部 115 CDN 子域名" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "移除", exact: true }).click();
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    await page.getByRole("link", { name: "音乐资料库" }).click();
    await expect(page.getByText(/暂无曲目。/)).toBeVisible();
    await expect(page.locator(".lib-nav button")).toHaveCount(5);
    await expect(page.locator(".lib-nav button")).toHaveText([
      "资料库",
      "任务记录",
      "待处理",
      "验证中心",
      "资料库设置",
    ]);
    await page.getByRole("button", { name: "扫描乐库" }).click();
    await page.getByRole("button", { name: "发起调查" }).click();
    await expect(
      page.getByRole("button", { name: "按 ID 调查单曲" }),
    ).toBeDisabled();
    await expect(
      page.getByRole("button", { name: "资料调查" }),
    ).toHaveAttribute("aria-pressed", "true");
    await page.getByLabel("极音乐账号").fill("test");
    await page.getByLabel("极音乐密码（仅本次任务）").fill("fake");
    await page.getByLabel("单曲 ID").fill("fixture");
    await page.getByRole("button", { name: "按 ID 调查单曲" }).click();
    await expect(page.getByText(/对照调查\s+部分失败/)).toBeVisible({
      timeout: 10000,
    });
    await page.getByRole("button", { name: "资料库", exact: true }).click();
    await expect(page.getByText(/核心字段完整率/).first()).toBeVisible();
    await expect(page.getByText(/全部字段完整率/).first()).toBeVisible();
    await page.locator("summary").filter({ hasText: "补全策略" }).click();
    await expect(page.getByLabel("曲名优先级")).toBeDisabled();
    await page.getByLabel("字段优先级方案").selectOption("听歌优先");
    await expect(page.getByLabel("年份优先级")).toHaveValue("可选");
    await page.getByLabel("年份优先级").selectOption("忽略");
    await page.getByRole("button", { name: "保存补全策略" }).click();
    await expect(
      page.locator("summary").filter({ hasText: "自定义模式" }),
    ).toBeVisible();
    await page.locator("summary").filter({ hasText: "补全策略" }).click();
    await page.getByRole("button", { name: "恢复推荐策略" }).click();
    await expect(
      page.locator("summary").filter({ hasText: "推荐模式" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "补全本曲" }).click();
    await expect(page.getByLabel("在线检索词")).toHaveValue(/测试单曲/);
    await expect(page.getByText("逐字段核对")).toBeVisible();
    await page.getByRole("button", { name: "检索候选" }).click();
    await expect(page.getByText("请先启用至少一个检索来源")).toBeVisible();
    const lrc = page.locator(".lib-task").filter({ hasText: "LRCLIB" });
    page.once("dialog", (d) => d.accept());
    await lrc.getByRole("button", { name: "启用", exact: true }).click();
    await expect(lrc.getByRole("button", { name: "停用" })).toBeVisible();
    await page.getByRole("button", { name: "检索候选" }).click();
    await expect(page.getByText("歌词预览样本").first()).toBeVisible();
    await page.getByLabel("采纳专辑", { exact: true }).check();
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "保存所选 1 项" }).click();
    const undoAlbum = page.getByRole("button", {
      name: "撤销专辑",
      exact: true,
    });
    await expect(undoAlbum).toBeVisible();
    await expect(page.getByRole("button", { name: "撤销歌词" })).toHaveCount(0);
    page.once("dialog", (d) => d.accept());
    // 模拟旧统计最后到达，不能把已停用来源恢复为启用。
    let resumeStats!: () => void, statsReady!: () => void;
    const holdStats = new Promise<void>((resolve) => {
      resumeStats = resolve;
    });
    const ready = new Promise<void>((resolve) => {
      statsReady = resolve;
    });
    await page.route("**/api/online", async (route) => {
      if (route.request().postDataJSON().action !== "overview")
        return route.continue();
      const response = await route.fetch();
      statsReady();
      await holdStats;
      await route.fulfill({ response });
    });
    await undoAlbum.click();
    await ready;
    await expect(undoAlbum).toHaveCount(0);
    await lrc.getByRole("button", { name: "停用" }).click();
    await expect(
      lrc.getByRole("button", { name: "启用", exact: true }),
    ).toBeVisible();
    resumeStats();
    await expect(page.getByRole("button", { name: "检索候选" })).toBeEnabled();
    await page.unroute("**/api/online");
    await expect(page.getByText("全曲库离线预评估")).toHaveCount(0);
    await page.getByRole("button", { name: "验证中心" }).click();
    await page.getByRole("button", { name: "开始评估" }).click();
    await expect(page.getByText("字段覆盖", { exact: true })).toBeVisible({
      timeout: 15000,
    });
    const downloaded = page.waitForEvent("download");
    await page.getByRole("button", { name: "导出汇总" }).click();
    expect((await downloaded).suggestedFilename()).toBe(
      "library-forecast-0.4.41.json",
    );
    await page.screenshot({
      path: info.outputPath("forecast.png"),
      fullPage: true,
    });
    await page.getByRole("button", { name: "样本验证" }).click();
    await expect(page.getByText(/暂无可用批次/)).toBeVisible();
    await page.getByRole("button", { name: "资料库", exact: true }).click();
    await page.getByRole("button", { name: "补全本曲" }).click();
    const qq = page.locator(".lib-task").filter({ hasText: "QQ 音乐" });
    page.once("dialog", (d) => d.accept());
    await qq.getByRole("button", { name: "启用", exact: true }).click();
    await expect(qq.getByRole("button", { name: "停用" })).toBeVisible();
    await page.getByLabel("高置信度自动补缺").uncheck();
    await page.getByRole("button", { name: "检索候选" }).click();
    await page
      .getByRole("button", { name: "读取详情、封面和歌词", exact: true })
      .click();
    await expect(page.getByText("匿名歌词样本").first()).toBeVisible();
    const cover = page.getByLabel("采纳封面", { exact: true });
    await cover.check();
    const confirmation = page.waitForEvent("dialog");
    const saving = page.getByRole("button", { name: "保存所选 1 项" }).click();
    const dialog = await confirmation;
    const text = dialog.message();
    await dialog.dismiss();
    await saving;
    expect(text).toContain("同专辑缺少封面");
    expect(text).toContain("已有封面保持不变");
    await cover.uncheck();
    await page.getByLabel("采纳专辑", { exact: true }).check();
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "保存所选 1 项" }).click();
    await expect(undoAlbum).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await undoAlbum.click();
    await expect(undoAlbum).toHaveCount(0);
    const button = (name: string) =>
      page.getByRole("button", { name, exact: true });
    await button("编辑作曲").click();
    await page.getByLabel("修改作曲").fill("作曲测试");
    page.once("dialog", (d) => d.accept());
    await button("保存修改").click();
    await expect(button("撤销作曲")).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await button("撤销作曲").click();
    await expect(button("撤销作曲")).toHaveCount(0);
    await button("编辑年份").click();
    await page.getByLabel("修改年份").fill("2002");
    page.once("dialog", (d) => d.accept());
    await button("保存修改").click();
    await expect(button("撤销年份")).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await button("锁定年份").click();
    await expect(button("解锁年份")).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await button("解锁年份").click();
    page.once("dialog", (d) => d.accept());
    await button("撤销年份").click();
    await expect(button("撤销年份")).toHaveCount(0);
    await button("资料库").click();
    await button("手动补全").click();
    await button("预览任务").click();
    await expect(page.getByText(/范围 1 首\s+待查询 1 首/)).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await button("开始批量补全").click();
    await expect(page.getByText("补全 #1", { exact: true })).toBeVisible();
    expect(
      (await request.get("http://127.0.0.1:" + player + "/healthz")).status(),
    ).toBe(200);
    await expect(button("复核候选")).toBeVisible({ timeout: 8000 });
    await page.getByText(/查看本批次写入统计/).click();
    await page.getByText("来源调用、缓存和采纳贡献").click();
    await expect(page.getByText("候选条数", { exact: true })).toBeVisible();
    const statsFile = page.waitForEvent("download");
    await button("导出脱敏统计 JSON").click();
    const exported = await statsFile;
    expect(exported.suggestedFilename()).toBe("fill-summary-1.json");
    const statsText = readFileSync(await exported.path(), "utf8");
    expect(JSON.parse(statsText).performance.measured).toBe(1);
    expect(statsText).not.toMatch(
      /测试单曲|测试歌手|fixture|歌词预览样本|匿名歌词样本|unmapped/,
    );
    await button("去复核 1 首").click();
    await expect(page.locator(".lib-entry").first()).toBeVisible();
    await page.screenshot({
      path: info.outputPath("inbox.png"),
      fullPage: true,
    });
    await page.locator(".lib-entry").first().click();
    await expect(button("完成本曲复核")).toBeVisible();
    await expect(page.getByLabel("最低评分")).toBeVisible();
    await expect(page.getByText("补全记录已更新", { exact: true })).toHaveCount(
      0,
    );
    await page.screenshot({
      path: info.outputPath("review.png"),
      fullPage: true,
    });
    await button("查看补全任务 #1").click();
    await expect(page.locator(".trial")).toHaveCount(0);
    await button("查看验证").click();
    await expect(page.getByLabel("筛选补全批次")).toHaveValue("1");
    await button("新建验证").click();
    await expect(page.getByLabel("来源批次")).toHaveValue("1");
    await expect(page.getByLabel("样本数量")).toHaveValue("50");
    await button("固定样本").click();
    await button("验证任务").click();
    await expect(page.locator(".validation-history button")).toHaveCount(1);
    await button("资料库").click();
    await button("验证中心").click();
    await button("样本验证").click();
    await expect(page.getByLabel("筛选补全批次")).toHaveValue("0");
    await page.screenshot({
      path: info.outputPath("validation-history.png"),
      fullPage: true,
    });
    await page.getByRole("button", { name: /验证 #1.*补全 #1/ }).click();
    await page.getByText("联网验证", { exact: true }).click();
    await expect(button("离线回放")).toBeVisible();
    await page.locator(".trial-item input").first().uncheck();
    await page.getByLabel("验证结果筛选").selectOption("未核对");
    await button("全库评估").click();
    await expect(page.locator(".trial")).toBeHidden();
    await button("原文件整理").click();
    await page
      .locator(".wr-info summary")
      .filter({ hasText: "高级诊断" })
      .click();
    await page.getByText(/115 云端写入验证/).click();
    const actions115: string[] = [];
    await page.route("**/api/drive-trial", async (route) => {
      const action = route.request().postDataJSON().action;
      actions115.push(action);
      await route.fulfill({
        json:
          action === "check"
            ? { ticket: "once", message: "预检通过" }
            : { renamed: true, restored: true, message: "已验证" },
      });
    });
    await expect(button("验证文件改名")).toBeDisabled();
    await button("115 只读预检").click();
    await expect(button("验证文件夹改名")).toBeDisabled();
    await page.getByLabel(/确认只对上述测试对象/).check();
    await button("验证文件改名").click();
    await expect(page.getByText("已改名并恢复")).toBeVisible();
    await expect(button("验证文件夹改名")).toBeDisabled();
    expect(actions115).toEqual(["check", "file"]);
    await page.unroute("**/api/drive-trial");
    await page.getByText(/115 云端写入验证/).click();
    await page
      .locator(".wr-info summary")
      .filter({ hasText: "高级诊断" })
      .click();
    const wr = page.locator(".writeback");
    await expect(
      wr.getByText(/副本试写|生成单曲副本|检测副本目录/),
    ).toHaveCount(0);
    await button("扫描").click();
    await expect(wr.getByText(/当前仅预览/)).toBeVisible();
    await expect(button("正式写入")).toBeDisabled();
    await page.route("**/api/writeback", async (route) => {
      const body = route.request().postDataJSON();
      expect(body.action).toBe("scan");
      return route.fulfill({
        json: {
          session: "test",
          writable: true,
          writeMounted: true,
          cloudSync: true,
          backupReady: true,
          mounted: true,
          more: false,
          indexed: 50,
          skipped: 0,
          sources: [],
          rows: Array.from({ length: 51 }, (_, i) => ({
            id: 101 + i,
            title:
              i === 0
                ? "牛仔很忙"
                : i === 1
                  ? "爱的天灵灵"
                  : "示例歌曲 " + (i + 1),
            artist: i % 2 ? "王心凌" : "周杰伦",
            album: i % 2 ? "Magic Cyndi" : "我很忙",
            size: i === 2 ? undefined : 8500000,
            path: i === 2 ? undefined : "专辑/" + i + ".mp3",
            reason: i === 2 ? "路径未命中" : undefined,
            status: i === 2 ? "待复核" : i % 3 === 1 ? "已同步" : "待整理",
            originalStatus: i === 0 || i % 3 === 1 ? "双端已同步" : undefined,
            cloudBackup: i === 0,
            token: i % 3 === 0 ? "token" : undefined,
            changes:
              i % 3 === 0
                ? [
                    {
                      field: "genre",
                      source: "人工",
                      old: "",
                      target: "流行",
                      review: false,
                      reason: "确认",
                    },
                  ]
                : [],
          })),
        },
      });
    });
    const inspected: number[] = [];
    await page.route("**/api/writeback/original", async (route) => {
      const body = route.request().postDataJSON();
      expect(["inspect", "check", "probe"]).toContain(body.action);
      inspected.push(body.track);
      return route.fulfill({
        json: {
          message: "原件匹配",
          remote: "/音乐/曲目",
          backup: "专辑/曲目",
          uid: 10001,
          gid: 10001,
          rows: [],
          checks:
            body.action === "probe"
              ? [{ label: "专辑目录", ok: true, steps: ["完成"] }]
              : [],
        },
      });
    });
    await page.route("**/api/writeback/queue", async (route) => {
      const body = route.request().postDataJSON();
      if (body.action === "preview") {
        expect(body.tracks).toEqual([101]);
        return route.fulfill({
          json: {
            tracks: [101],
            ticket: "queue-confirm",
            count: 1,
            skipped: 0,
            kind: body.kind,
            target: body.kind === "write" ? "both" : body.target,
          },
        });
      }
      if (body.action === "start") {
        expect(body.confirm).toBe("清理备份");
        expect(body.ticket).toBe("queue-confirm");
        return route.fulfill({
          json: {
            id: 35,
            kind: "clean",
            target: "cloud",
            state: "done",
            counts: { done: 1 },
            skipped: 0,
            rows: [],
          },
        });
      }
      return route.fulfill({ json: {} });
    });
    await button("重新扫描").click();
    await page.getByLabel("选择歌曲 牛仔很忙").check();
    await expect(wr.getByText(/已选择 1 个文件，共计 8.5 MB/)).toBeVisible();
    await button("下一页").click();
    await button("全选本页").click();
    await expect(wr.getByText(/已选择 2 个文件，共计 17 MB/)).toBeVisible();
    await button("首页").click();
    await page.getByLabel("搜索歌曲、歌手、专辑").fill("牛仔");
    await expect(wr.getByText("含筛选外 1 首")).toBeVisible();
    await button("清空选择").click();
    await button("全选筛选结果").click();
    await button("清除筛选").click();
    const missingSize = wr.getByLabel("选择歌曲 示例歌曲 3", { exact: true });
    await missingSize.check();
    await expect(wr.getByText(/1 个大小未知/)).toBeVisible();
    await missingSize.uncheck();
    await button("检测 NAS 权限").click();
    await expect(wr.getByText(/运行 UID 10001/)).toBeVisible();
    await button("兼容性测试").click();
    await expect(wr.getByText(/临时测试通过/)).toBeVisible();
    await button("双端预检").click();
    await expect(wr.getByText(/原件匹配/)).toBeVisible();
    expect(inspected).toEqual([101, 101, 101]);
    await button("收起诊断").click();
    await button("牛仔很忙").click();
    await expect(wr.locator(".wr-expanded button")).toHaveCount(0);
    await expect(wr.locator(".wr-expanded")).toContainText("流行");
    await button("正式写入").click();
    await expect(button("确认写入")).toBeEnabled();
    await page.getByRole("dialog").getByText("取消", { exact: true }).click();
    const wrDesktop = page.viewportSize()!;
    for (const width of [1280, 360]) {
      await page.setViewportSize({ width, height: 850 });
      await wr.evaluate((el) => el.scrollIntoView({ block: "start" }));
      expect(
        await wr
          .locator(".wr-title")
          .first()
          .evaluate((el) => el.parentElement!.clientWidth),
      ).toBeGreaterThan(105);
      await page.screenshot({
        path: info.outputPath("write-" + width + ".png"),
      });
      expect(
        await wr.evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
      ).toBeTruthy();
    }
    await page.setViewportSize(wrDesktop);
    await button("清理备份").click();
    await page.getByLabel("操作端", { exact: true }).selectOption("cloud");
    await expect(button("确认清理备份")).toBeDisabled();
    await page.getByLabel(/请输入「清理备份」/).fill("清理备份");
    await button("确认清理备份").click();
    await expect(page.getByText(/已创建任务 #35/)).toBeVisible();
    await expect(wr.locator(".wr-progress")).toHaveCount(0);
    await expect(wr.getByRole("button", { name: "查看任务" })).toBeVisible();
    await page.unroute("**/api/writeback/queue");
    await page.unroute("**/api/writeback/original");
    await page.unroute("**/api/writeback");
    await button("样本验证").click();
    await expect(page.locator(".trial-item input").first()).not.toBeChecked();
    await expect(page.getByLabel("验证结果筛选")).toHaveValue("未核对");
    const receipt = page.locator(".trial-receipt");
    let releaseReplay!: () => void;
    const delayedReplay = new Promise<void>((resolve) => {
      releaseReplay = resolve;
    });
    await page.route(
      "**/api/validation",
      async (route) => {
        await delayedReplay;
        await route.fulfill({
          status: 503,
          json: { error: "source_unavailable" },
        });
      },
      { times: 1 },
    );
    await button("离线回放").click();
    await expect(receipt).toContainText("正在离线回放");
    releaseReplay();
    await expect(receipt).toContainText("离线回放失败，仍显示上次结果");
    await expect(page.locator(".validation-stats")).toContainText(
      "可靠候选字段",
    );
    await button("离线回放").click();
    await expect(receipt).toContainText("离线回放完成");
    await expect(receipt).toContainText("候选字段未变化");
    await expect(page.getByLabel("验证结果筛选")).toHaveValue("未核对");
    await expect(page.locator(".trial-item input").first()).not.toBeChecked();
    await expect(page.locator(".trial")).not.toContainText("算法对照");
    await expect(page.locator(".trial")).not.toContainText("采集诊断");
    await page.getByText("联网验证", { exact: true }).click();
    await page.getByLabel("验证结果筛选").selectOption("资源待补取");
    await expect(page.getByText(/当前筛选没有匹配歌曲/)).toBeVisible();
    await button("显示全部").click();
    await page.getByLabel("验证结果筛选").selectOption("错误");
    await expect(page.locator(".trial-item")).toHaveCount(0);
    await page.getByLabel("验证结果筛选").selectOption("全部");
    await page.locator(".trial-item summary").first().click();
    await expect(page.locator(".trial-fields").first()).toContainText(
      "原始资料",
    );
    await page.screenshot({
      path: info.outputPath("validation.png"),
      fullPage: true,
    });
    const desktop = page.viewportSize()!;
    await page.setViewportSize({ width: 360, height: 780 });
    await expect(page.locator(".trial-fields").first()).toBeVisible();
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(360);
    await page.screenshot({
      path: info.outputPath("validation-mobile.png"),
      fullPage: true,
    });
    await page.setViewportSize(desktop);
    const exports = page.locator(".trial-export");
    await exports.locator("summary").click();
    const analysis = exports.getByRole("button", { name: "算法分析包" });
    page.once("dialog", (d) => d.dismiss());
    await analysis.click();
    page.once("dialog", (d) => d.accept());
    const fileReady = page.waitForEvent("download");
    await analysis.click();
    const file = await fileReady;
    expect(file.suggestedFilename()).toMatch(
      /^zmusic-validation-v[\d.]+-algo[\d.]+-task1-\d{8}\.json$/,
    );
    const pack = JSON.parse(readFileSync(await file.path(), "utf8"));
    const verification = execFileSync(
      process.env.TEST_PYTHON || "python",
      ["-m", "zmusic.validation", await file.path(), "--verify"],
      { cwd: "..", encoding: "utf8" },
    );
    expect(JSON.parse(verification).identical).toBe(true);
    expect(pack.schemaVersion).toBe("1.0");
    expect(pack.report.delta418).toBeDefined();
    expect(pack.report.combinations["联合"]).toBeDefined();
    expect(pack.report.fieldReasons).toBeDefined();
    expect(pack.samples.length).toBe(pack.results.length);
    expect(pack.manualReviews[0].verdict).toBe("未核对");
    expect(JSON.stringify(pack)).not.toContain("歌词预览样本");
    const reportReady = page.waitForEvent("download");
    await exports.getByRole("button", { name: "脱敏汇总" }).click();
    const exportedReport = JSON.parse(
      readFileSync(await (await reportReady).path(), "utf8"),
    );
    expect(exportedReport).toEqual(pack.report);
    await exports.locator("summary").click();
    // 使用合成任务检查补取授权，真实平台不会收到请求。
    let attempts = 0;
    let snapshots = 0;
    const directoryRequests: boolean[] = [];
    await page.route("**/api/validation", async (route) => {
      const body = route.request().postDataJSON();
      if (body.action === "judge") {
        expect(body.verdict).toBe("正确");
        const response = await route.fetch({
          postData: { ...body, action: "view" },
        });
        const json = await response.json();
        json.state = "完成";
        expect(body.track).toBe(json.items[0].track);
        json.items[0].verdict = body.verdict;
        await route.fulfill({ response, json });
        return;
      }
      if (body.action === "directories") {
        expect(body.consent).toBe(true);
        directoryRequests.push(body.lookup);
        const response = await route.fetch({
          postData: { ...body, action: "view" },
        });
        const json = await response.json();
        json.state = "完成";
        json.report.stats.directoryCount = body.lookup ? 1 : 0;
        await route.fulfill({ response, json });
        return;
      }
      if (body.action === "peers") {
        expect(body.consent).toBe(true);
        snapshots++;
        const response = await route.fetch({
          postData: { ...body, action: "view" },
        });
        const json = await response.json();
        json.state = "完成";
        json.report.stats.peerStored = 2;
        await route.fulfill({ response, json });
        return;
      }
      if (body.action === "resources") {
        attempts++;
        expect(body.consent).toBe(true);
        expect(body.resource_source).toBe("qq");
        expect(body.track).toBeTruthy();
        await route.fulfill({
          status: 503,
          json: { error: "source_unavailable" },
        });
        return;
      }
      const response = await route.fetch();
      const json = await response.json();
      if (body.action === "view") {
        json.state = "完成";
        json.items[0].ranking = [
          { source: "qq", values: { album: "测试专辑" } },
        ];
        json.items[0].diagnostic.resourcePending = ["lyrics"];
        json.items[0].diagnostic.resourceSource = "qq";
      }
      await route.fulfill({ response, json });
    });
    await button("离线回放").click();
    const authorize = page.getByRole("button", { name: /授权补取.*qq/ });
    page.once("dialog", (d) => d.dismiss());
    await authorize.click();
    await expect(authorize).toBeEnabled();
    expect(attempts).toBe(0);
    page.once("dialog", (d) => d.accept());
    await authorize.click();
    await expect(receipt).toContainText("补取失败");
    expect(attempts).toBe(1);
    await expect(page.locator(".trial-item").first()).toContainText("测试专辑");
    await button("正确").click();
    await expect(receipt).toContainText("已保存人工核对结果");
    await expect(button("正确")).toBeDisabled();
    page.once("dialog", (d) => d.dismiss());
    await page.getByText("补充证据", { exact: true }).click();
    await button("补充同专快照").click();
    expect(snapshots).toBe(0);
    page.once("dialog", (d) => d.accept());
    await button("补充同专快照").click();
    await expect(receipt).toContainText("新增同专快照 2 首");
    expect(snapshots).toBe(1);
    page.once("dialog", (d) => d.dismiss());
    await button("补充目录证据").click();
    await expect(button("核对本地目录")).toBeEnabled();
    expect(directoryRequests).toEqual([]);
    page.once("dialog", (d) => d.accept());
    await button("核对本地目录").click();
    await expect(receipt).toContainText("已核对本地目录");
    page.once("dialog", (d) => d.accept());
    await button("补充目录证据").click();
    await expect(receipt).toContainText("新增完整路径解析 1 首");
    expect(directoryRequests).toEqual([false, true]);
    await page.unroute("**/api/validation");
    await button("补全 #1").click();
    await page.getByText(/查看本批次写入统计/).click();
    expect(JSON.parse(statsText).diagnostics).toHaveProperty("fieldReasons");
    await page.getByText(/累计自动补全/).click();
    const series = await page
      .getByText("导出累计脱敏统计 JSON")
      .getAttribute("href");
    expect(decodeURIComponent(series || "")).not.toContain("测试单曲");
    expect(decodeURIComponent(series || "")).toContain("byBatch");
    await page.getByText("字段未写入原因与来源异常").click();
    await expect(page.getByText(/次已记录调用/).first()).toBeVisible();
    await expect(page.getByText(/有效目标\s+排除跳过项/)).toBeVisible();
    await button("离线预览重评").click();
    await expect(
      page.getByText(/可处理 1 首\s+预计按标识补取 0 首/),
    ).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await page.screenshot({
      path: info.outputPath("diagnosis.png"),
      fullPage: true,
    });
    await button("离线重评并自动采纳").click();
    await expect(page.getByText(/重评自 #1/)).toBeVisible();
    await page.getByText(/查看本批次写入统计/).click();
    await page.getByLabel("对比基准批次").selectOption("1");
    await expect(page.getByText("基准 #1", { exact: true })).toBeVisible();
    const comparison = page.waitForEvent("download");
    await button("导出脱敏统计 JSON（含对比基准）").click();
    const compared = readFileSync(await (await comparison).path(), "utf8");
    expect(JSON.parse(compared).baseline.batch).toBe(1);
    expect(JSON.parse(compared).activity["请求次数"]).toBe(0);
    expect(compared).not.toMatch(/测试单曲|测试歌手|fixture|匿名歌词样本/);
    await button("复核候选").click();
    await button("读取详情、封面和歌词").click();
    await expect(page.getByText("匿名歌词样本").first()).toBeVisible();
    page.once("dialog", (d) => d.accept());
    await button("完成本曲复核").click();
    await expect(button("已复核 1")).toBeVisible();
    await button("资料库设置").click();
    const toggleOverlay = page.getByLabel("启用本库接管");
    await expect(toggleOverlay).toBeChecked();
    await toggleOverlay.uncheck();
    await button("保存接管设置").click();
    await expect(button("保存接管设置")).toBeDisabled();
    await toggleOverlay.check();
    await button("保存接管设置").click();
    await expect(button("刷新接管统计")).toBeEnabled();
    await button("在线来源").click();
    const ac = page.locator(".trial").filter({ hasText: "AcoustID" });
    await ac.locator(":scope > summary").click();
    await expect(ac.getByText(/AcoustID\s+已停用/)).toBeVisible();
    await expect(ac.getByText("尚未配置")).toBeVisible();
    await expect(
      ac.getByRole("link", { name: "获取应用密钥" }),
    ).toHaveAttribute("href", "https://acoustid.org/new-application");
    await expect(
      ac.getByRole("link", { name: "获取用户密钥" }),
    ).toHaveAttribute("href", "https://acoustid.org/api-key");
    await expect(button("生成短码")).toHaveCount(0);
    await ac.screenshot({ path: info.outputPath("acoustid.png") });
    const appKey = ac.getByLabel("AcoustID 应用密钥", { exact: true });
    const userKey = ac.getByLabel("AcoustID 用户密钥", { exact: true });
    let links = 0;
    let checks = 0,
      manualAttempts = 0;
    await page.route("**/api/validation", async (route) => {
      const body = route.request().postDataJSON();
      const ready = {
        state: "ready",
        enabled: false,
        version: "test-1",
        tool: true,
      };
      if (body.action === "save_check") {
        expect(body.app_key).toBe("fixture-app");
        expect(body.user_key).toBe("fixture-user");
        if (!manualAttempts++)
          return route.fulfill({
            status: 403,
            json: { error: "acoustid_app_invalid" },
          });
        return route.fulfill({ json: { ...ready, approval: "approved" } });
      }
      if (body.action === "enable")
        return route.fulfill({
          json: { ...ready, enabled: true, approval: "approved" },
        });
      if (body.action === "disconnect")
        return route.fulfill({
          json: { ...ready, state: "empty", version: "" },
        });
      if (body.action === "link") {
        expect(body.user_key).toBeUndefined();
        return route.fulfill({
          json: {
            ...ready,
            approval: "pending",
            code: "TEST-1234",
            expires: new Date(
              Date.now() + (++links === 1 ? 120000 : 1400),
            ).toISOString(),
          },
        });
      }
      if (body.action === "check") {
        checks++;
        return route.fulfill({ json: { ...ready, approval: "approved" } });
      }
      return route.fallback();
    });
    await appKey.fill("fixture-app");
    await userKey.fill("fixture-user");
    await button("显示应用密钥").click();
    await expect(appKey).toHaveAttribute("type", "text");
    await button("隐藏应用密钥").click();
    await button("保存并检测授权").click();
    await expect(ac.getByRole("alert")).toContainText("应用密钥无效");
    await ac.screenshot({ path: info.outputPath("acoustid-error.png") });
    await button("保存并检测授权").click();
    await expect(ac.getByRole("status")).toContainText("已授权，尚未启用");
    await expect(appKey).toHaveValue("");
    await expect(userKey).toHaveValue("");
    await button("启用 AcoustID").click();
    await expect(ac.getByRole("status")).toContainText("已授权并启用");
    page.once("dialog", (d) => d.accept());
    await button("断开关联").click();
    await expect(ac.getByRole("status")).toContainText("尚未配置");
    await button("短码授权").click();
    await expect(userKey).toHaveCount(0);
    await expect(button("保存并检测授权")).toHaveCount(0);
    await appKey.fill("fixture-app");
    await button("生成短码").click();
    await expect(ac.getByText("TEST-1234")).toBeVisible();
    await expect(ac.getByText(/剩余 .* 分 .* 秒/)).toBeVisible();
    await ac.screenshot({ path: info.outputPath("acoustid-link.png") });
    await button("手动填写（推荐）").click();
    const originalSize = page.viewportSize()!;
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(userKey).toBeVisible();
    await ac.screenshot({ path: info.outputPath("acoustid-mobile.png") });
    expect(
      await ac.evaluate((e) => e.scrollWidth - e.clientWidth),
    ).toBeLessThanOrEqual(1);
    await page.waitForTimeout(5200);
    expect(checks).toBe(0);
    await button("短码授权").click();
    await expect(ac.getByRole("status")).toContainText("已授权，尚未启用", {
      timeout: 9000,
    });
    expect(checks).toBe(1);
    await appKey.fill("fixture-app");
    page.once("dialog", (d) => d.accept());
    await button("生成短码").click();
    await expect(ac.getByRole("alert")).toContainText("短码已过期");
    await expect(ac.getByText("TEST-1234")).toHaveCount(0);
    expect(checks).toBe(1);
    await page.setViewportSize(originalSize);
    await page.unroute("**/api/validation");
    await ac.locator(":scope > summary").click();
    await page
      .locator("details")
      .filter({ hasText: "在线平台设置" })
      .locator("summary")
      .first()
      .click();
    await qq.getByRole("button", { name: "停用" }).click();
    await expect(
      qq.getByRole("button", { name: "启用", exact: true }),
    ).toBeVisible();
    await expect(
      lrc.getByRole("button", { name: "启用", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "资料库", exact: true }).click();
    await page.getByRole("button", { name: "测试单曲" }).click();
    await expect(page.getByText("现场核验")).toBeVisible();
    await page.getByRole("button", { name: "标记缺失" }).click();
    await expect(page.getByText("已记录现场结果")).toBeVisible();
    let cooling = false;
    const oldWrite = {
      type: "writeJob",
      id: 35,
      kind: "write",
      state: "done",
      counts: { failed: 5 },
      skipped: 0,
      target: "both",
      started: null,
    };
    await page.route("**/api/library", async (route) => {
      const data = route.request().postDataJSON();
      if (data.action !== "jobs" || data.source !== "write")
        return route.fallback();
      return route.fulfill({ json: { items: [oldWrite], total: 1 } });
    });
    await page.route("**/api/writeback/queue", async (route) => {
      const data = route.request().postDataJSON();
      if (data.action !== "detail") return route.fallback();
      expect(data.job).toBe(35);
      return route.fulfill({
        json: {
          ...oldWrite,
          ...(cooling
            ? {
                state: "paused",
                automatic: true,
                review: true,
                parts: 3,
                finishedParts: 1,
                apiRequests: 89,
                retryAt: Date.now() / 1000 + 600,
                reason: "中断复核 · 115 目录查询 · HTTP 405",
                counts: { done: 3, pending: 47 },
              }
            : {}),
          total: data.result === "done" ? 0 : 5,
          rows:
            data.result === "done"
              ? []
              : Array.from({ length: 5 }, (_, i) => ({
                  track: i,
                  title: "测试曲 " + i,
                  detail: "专辑目录不可写",
                  state: "failed",
                })),
        },
      });
    });
    await button("任务记录").click();
    await page.getByLabel("任务类型", { exact: true }).selectOption("write");
    const history = page
      .locator(".lib-entry")
      .filter({ hasText: "正式写入 #35" });
    await expect(history).toContainText("全部失败");
    await expect(page.getByText("已记录现场结果")).toBeHidden({
      timeout: 10000,
    });
    await expect(history.locator("progress")).toHaveCSS(
      "color",
      "rgb(205, 57, 70)",
    );
    await page.screenshot({ path: info.outputPath("history-list.png") });
    await history.click();
    await expect(button("重试失败项")).toBeVisible();
    await expect(page.locator(".wr-history-row")).toHaveCount(5);
    await page.screenshot({ path: info.outputPath("history-detail.png") });
    const regular = page.viewportSize()!;
    await page.setViewportSize({ width: 360, height: 820 });
    await expect
      .poll(() =>
        page
          .locator(".wr-progress")
          .evaluate((el) => el.scrollWidth - el.clientWidth),
      )
      .toBeLessThanOrEqual(1);
    await page.screenshot({ path: info.outputPath("history-mobile.png") });
    await page.setViewportSize(regular);
    cooling = true;
    await page.getByLabel("执行结果", { exact: true }).selectOption("done");
    await expect(
      page.getByText("中断复核 · 115 目录查询 · HTTP 405"),
    ).toBeVisible();
    await expect(page.getByText(/下次只读探测/)).toBeVisible();
    await expect(button("暂停自动恢复")).toBeVisible();
    await expect(page.getByText("目录批次已处理 1 / 3")).toBeVisible();
    await expect(page.getByText("接口请求 89 次")).toBeVisible();
    await expect(page.locator(".wr-counts").first()).toContainText(
      "待复核 1　等待处理 46",
    );
    await expect(button("继续")).toBeHidden();
    await expect(page.getByText("没有符合条件的曲目")).toBeVisible();
    await button("返回任务记录").click();
    await expect(page.getByLabel("任务类型", { exact: true })).toHaveValue(
      "write",
    );
    await page.getByLabel("任务类型", { exact: true }).selectOption("");
    await page
      .locator(".lib-entry")
      .filter({ hasText: "对照调查" })
      .first()
      .click();
    await button("调查报告").click();
    await expect(button("资料调查")).toHaveAttribute("aria-pressed", "true");
    const scanId = await page.getByLabel("报告范围").inputValue();
    expect(Number(scanId)).toBeGreaterThan(0);
    await expect(button("返回扫描详情 #" + scanId)).toBeVisible();
    await page.getByRole("button", { name: "生成报告" }).click();
    await expect(
      page.getByText("100.00%", { exact: true }).first(),
    ).toBeVisible();
    await page.getByText("导出报告", { exact: true }).click();
    const reportFile = page.waitForEvent("download");
    await page
      .locator(".investigation-export")
      .getByRole("button", { name: "导出 JSON" })
      .click();
    const reportRows = JSON.parse(
      readFileSync(await (await reportFile).path(), "utf8"),
    );
    expect(reportRows.length).toBeGreaterThan(0);
    await page.getByLabel("报告范围").selectOption("latest");
    await page.getByRole("button", { name: "生成报告" }).click();
    await expect(page.getByText("入选 1 首")).toBeVisible();
    await page.getByRole("button", { name: "曲名", exact: true }).click();
    await expect(page.getByText("曲名 逐曲证据")).toBeVisible();
    await button("样本验证").click();
    await button("资料调查").click();
    await expect(page.getByLabel("报告范围")).toHaveValue("latest");
    await button("返回扫描详情 #" + scanId).click();
    await expect(button("调查报告")).toBeVisible();
    await button("资料库").click();
    await expect(button("质量总览")).toHaveCount(0);
    await expect(button("标签修正")).toHaveCount(0);
    await page.getByLabel("选择 fixture", { exact: true }).check();
    await page.getByRole("button", { name: /调查所选/ }).click();
    await expect(page.getByLabel("调查范围")).toHaveValue("selected");
    await page.getByLabel("调查方式").selectOption("search");
    await expect(page.getByLabel("原曲来源")).toHaveCount(0);
    await page.getByLabel("调查范围").selectOption("batch");
    await page.getByLabel("调查方式").selectOption("companions");
    await page.getByLabel("伴随类型").selectOption("lrc");
    await page.getByLabel("伴随范围").selectOption("lrc");
    await expect(page.getByText(/仅检查同目录文件/)).toBeVisible();
    await page.getByLabel("极音乐账号").fill("test");
    await page.getByLabel("极音乐密码（仅本次任务）").fill("fake");
    const preview = page.waitForRequest(
      (r) =>
        r.url().endsWith("/api/library") &&
        r.postDataJSON().action === "preview",
    );
    page.once("dialog", (d) => d.dismiss());
    await button("预览调查范围").click();
    expect((await preview).postDataJSON().name).toBe("lrc");
    await expect(button("预览调查范围")).toBeEnabled();
    await button("全库评估").click();
    await button("资料调查").click();
    await expect(page.getByLabel("极音乐密码（仅本次任务）")).toHaveValue("");
    await expect(page.getByLabel("伴随类型")).toHaveValue("lrc");
    await button("资料库").click();
    await button("验证中心").click();
    await button("资料调查").click();
    await expect(page.getByText(/当前分区\s+1 首/)).toBeVisible();
    await page.getByText("缺失统计与覆盖率", { exact: true }).click();
    await expect(page.getByText("当前覆盖率", { exact: true })).toBeVisible();
    await expect(
      page.getByText("已记录现场结果", { exact: true }),
    ).toBeHidden();
    await page.screenshot({
      path: info.outputPath("investigation.png"),
      fullPage: true,
    });
    await page.setViewportSize({ width: 360, height: 780 });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(360);
    expect(
      await page
        .locator(".survey-coverage")
        .evaluate((el) => el.scrollWidth <= el.clientWidth),
    ).toBeTruthy();
    await page.screenshot({
      path: info.outputPath("investigation-mobile.png"),
      fullPage: true,
    });
    await page.setViewportSize(desktop);
    for (const [tab, text] of [
      ["封面复用", /可复用候选/],
      ["专辑曲序", "曲序可信度检查"],
      ["标签修正", /离线重解析\s+1 首/],
      ["冲突复核", "字段冲突复核"],
      ["失败排查", "全部阶段"],
      ["全部阶段", "返回失败记录"],
    ] as const) {
      if (tab === "冲突复核")
        await page
          .getByRole("button", { name: /^待处理/ })
          .first()
          .click();
      if (tab === "失败排查") {
        await button("任务记录").click();
        await page
          .locator(".lib-entry")
          .filter({ hasText: "对照调查" })
          .first()
          .click();
      }
      if (tab === "冲突复核")
        await page.getByRole("button", { name: /^原有冲突/ }).click();
      else if (["封面复用", "专辑曲序", "标签修正"].includes(tab))
        await page.getByLabel("调查项目").selectOption({ label: tab });
      else await page.getByRole("button", { name: tab, exact: true }).click();
      await expect(page.getByText(text).first()).toBeVisible();
      if (tab === "标签修正") {
        await page.getByLabel("复核范围").selectOption("全部字段");
        const song = page
          .locator(".lib-scroll tbody tr")
          .first()
          .locator("td")
          .first();
        await expect(song).toContainText("测试单曲");
        await expect(song).toContainText("测试歌手");
        await expect(song).toContainText("fixture");
        await page.getByLabel("复核范围").selectOption("时长未验证");
        await expect(page.getByLabel("标签修正字段")).toContainText(
          "全部格式与原因",
        );
        await page.getByLabel("复核范围").selectOption("规则对比");
        await expect(page.getByLabel("标签修正字段")).toContainText("全部变化");
      }
      if (tab === "失败排查") {
        await expect(page.getByText("请填写极音乐账号和密码。")).toBeVisible();
        await expect(
          page.getByRole("button", { name: "重试全部匹配曲目" }),
        ).toBeDisabled();
        await page.route("**/api/library", async (route) => {
          const action = route.request().postDataJSON().action;
          if (action === "scanDetail") {
            const response = await route.fetch(),
              data = await response.json();
            return route.fulfill({
              response,
              json: { ...data, task: { ...data.task, status: "暂停" } },
            });
          }
          if (action !== "list") return route.continue();
          const response = await route.fetch();
          await route.fulfill({
            response,
            json: {
              ...(await response.json()),
              active: true,
              paused: true,
              tasks: [{ id: 1, status: "暂停", kind: "probe", progress: [] }],
            },
          });
        });
        await page.getByLabel("刷新资料库").click();
        await expect(page.getByText(/扫描任务已暂停/)).toBeVisible();
        await page.getByRole("button", { name: "查看扫描任务" }).click();
        await expect(
          page.getByRole("button", { name: "继续", exact: true }),
        ).toBeVisible();
        await page.unrouteAll({ behavior: "wait" });
        await page.getByLabel("刷新资料库").click();
        await page
          .getByRole("button", { name: "失败排查", exact: true })
          .click();
      }
    }
    await page
      .getByRole("button", { name: /^待处理/ })
      .first()
      .click();
    await page.getByRole("button", { name: /^专辑归属/ }).click();
    await page.getByRole("button", { name: "查找同名候选" }).click();
    await expect(page.getByText("共 0 首")).toBeVisible();
    await button("资料库设置").click();
    await page.getByRole("button", { name: "资料库维护" }).click();
    await page.getByRole("button", { name: "立即备份" }).click();
    await expect(page.getByText(/library-.*bak/)).toBeVisible();
    await expect(page.getByText(/数据库版本 16/)).toBeVisible();
    await button("检查完整性").click();
    await page.screenshot({
      path: info.outputPath("maintenance.png"),
      fullPage: true,
    });
    await page.getByRole("link", { name: "系统设置" }).click();
    const syncSwitch = page.getByLabel("启用 115 正式同步");
    await expect(syncSwitch).not.toBeChecked();
    await syncSwitch.check();
    await button("保存配置").click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    await page.reload();
    await expect(syncSwitch).toBeChecked();
    await syncSwitch.uncheck();
    await expect(page.getByLabel("播放并发数")).toHaveValue("4");
    await expect(page.getByLabel("播放排队上限")).toHaveValue("8");
    await expect(page.getByLabel("播放排队超时（毫秒）")).toHaveValue("3000");
    await page.getByLabel("播放排队超时（毫秒）").fill("3500");
    await page.getByRole("button", { name: "保存配置", exact: true }).click();
    await expect(page.getByText("保存成功", { exact: true })).toBeVisible();
    expect(readFileSync(config, "utf8")).toContain("queue_timeout_ms: 3500");
    await page.getByLabel("极音乐用户名").fill("test");
    await page.getByLabel("极音乐密码", { exact: true }).fill("fake");
    await page.getByRole("button", { name: "测试连接", exact: true }).click();
    await expect(page.getByText("极音乐连接测试通过")).toBeVisible();
    await page.getByText(/记住登录凭据/).click();
    await page.getByRole("button", { name: "加密保存账号" }).click();
    await expect(page.getByText(/已加密保存。留空/)).toBeVisible();
    await expect(page.getByLabel("极音乐密码", { exact: true })).toHaveValue(
      "",
    );
    await page.reload();
    await page.getByRole("link", { name: "音乐资料库" }).click();
    await button("任务记录").click();
    await button("发起调查").click();
    await expect(page.getByText("使用 NAS 已保存的极音乐账号")).toBeVisible();
    await page.getByText("临时使用其他账号").click();
    await expect(page.getByLabel("极音乐账号")).toHaveValue("");
    await page.getByText("改用已保存账号").click();
    await page.getByLabel("单曲 ID").fill("fixture");
    const scan = page.waitForRequest(
      (r) =>
        r.url().endsWith("/api/library") && r.postDataJSON().action === "probe",
    );
    await page.getByRole("button", { name: "按 ID 调查单曲" }).click();
    const sent = (await scan).postDataJSON();
    expect(sent.saved).toHaveLength(64);
    expect(sent).not.toHaveProperty("password");
    expect(sent).not.toHaveProperty("user");
    await expect(page.getByText(/对照调查\s+部分失败/)).toHaveCount(1, {
      timeout: 12000,
    });
    await button("资料库设置").click();
    await button("在线来源").click();
    page.once("dialog", (d) => d.accept());
    await lrc.getByRole("button", { name: "启用", exact: true }).click();
    await expect(lrc.getByRole("button", { name: "停用" })).toBeVisible();
    await button("资料库设置").click();
    await page.getByLabel("扫描后自动补全").check();
    await page.getByLabel("资料库别名").fill("家庭音乐");
    await button("保存本库设置").click();
    await expect(page.getByLabel("账号分区")).toContainText("家庭音乐");
    await page.screenshot({
      path: info.outputPath("preferences.png"),
      fullPage: true,
    });
    await button("资料库").click();
    await button("扫描乐库").click();
    await expect(page.getByLabel("扫描方式")).toHaveValue("full");
    await expect(page.getByLabel("扫描后自动补全")).toBeChecked();
    await page.getByLabel("扫描后自动补全").uncheck();
    await button("开始扫描").click();
    await expect(page.getByText(/全量扫描\s+完成\s+已处理 1 首/)).toBeVisible({
      timeout: 10000,
    });
    await expect(page.getByText("资料库设置已保存")).toHaveCount(0);
    await expect(page.locator(".fill-status")).toContainText("未开启");
    await page.screenshot({
      path: info.outputPath("scan.png"),
      fullPage: true,
    });
    await page
      .locator(".scan-table")
      .getByRole("button", { name: "测试单曲", exact: true })
      .click();
    await expect(page.locator(".field-diff")).toContainText("当前来源");
    expect(
      await page.locator(".field-diff").evaluate((el) => el.clientWidth),
    ).toBeGreaterThan(600);
    await page.locator(".field-diff").scrollIntoViewIfNeeded();
    await page.screenshot({
      path: info.outputPath("compare.png"),
      fullPage: true,
    });
    await page.getByPlaceholder("搜索歌曲", { exact: true }).fill("测试");
    await expect(page.locator(".scan-table")).toContainText("测试单曲");
    await page.reload();
    await expect(
      page.getByPlaceholder("搜索歌曲", { exact: true }),
    ).toHaveValue("测试");
    await button("返回任务记录").click();
    await page.getByLabel("任务类型").selectOption("scan");
    await expect(page.locator(".lib-entry").first()).toContainText("全量扫描");
    await page.screenshot({
      path: info.outputPath("jobs.png"),
      fullPage: true,
    });
    await page.locator(".lib-entry").first().click();
    await button("返回任务记录").click();
    await expect(page.getByLabel("任务类型")).toHaveValue("scan");
    await button("资料库").click();
    await expect(page.getByText(/最近扫描/)).toBeVisible();
    await expect(page.getByText("资料库设置已保存")).toHaveCount(0);
    await page.screenshot({
      path: info.outputPath("library.png"),
      fullPage: true,
    });
    // 两个模拟分区使用同一歌曲 ID，延迟的旧库响应不能覆盖新库。
    const partition = page.getByLabel("账号分区");
    const original = await partition.inputValue();
    const other = "b".repeat(64);
    let hold = false,
      release!: () => void,
      readyA!: () => void;
    const delayed = new Promise<void>((resolve) => {
      release = resolve;
    });
    const intercepted = new Promise<void>((resolve) => {
      readyA = resolve;
    });
    await page.route("**/api/library", async (route) => {
      const body = route.request().postDataJSON();
      if (body.action !== "list") return route.continue();
      const res = await route.fetch({ postData: { ...body, scope: original } });
      const model = await res.json();
      model.scopes = [original, other];
      if (body.scope === other) {
        model.scope = other;
        model.rows[0].summary.title = "另一个库的歌曲";
      } else if (hold) {
        readyA();
        await delayed;
      }
      await route.fulfill({ response: res, json: model });
    });
    await page.getByLabel("刷新资料库").click();
    await expect(partition.locator("option")).toHaveCount(2);
    hold = true;
    await page.getByLabel("刷新资料库").click();
    await intercepted;
    try {
      await partition.selectOption(other);
      await expect(button("另一个库的歌曲")).toBeVisible();
    } finally {
      hold = false;
      release();
    }
    await page.unrouteAll({ behavior: "wait" });
    await expect(partition).toHaveValue(other);
    await partition.selectOption(original);
    await expect(button("测试单曲")).toBeVisible();
    await button("专辑视图").click();
    await page.getByText("未归类", { exact: true }).click();
    await expect(button("取消专辑筛选")).toBeVisible();
    await page.getByRole("link", { name: "单曲诊断" }).click();
    await page.getByLabel("歌名或歌曲 ID").fill("fixture");
    await button("按 ID 查看播放器返回").click();
    await expect(
      page.getByText("播放器最终返回", { exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "搜索歌曲" }).click();
    await expect(page.getByText("测试单曲")).toBeVisible();
    await page.getByRole("link", { name: "系统设置" }).click();
    page.once("dialog", (d) => d.accept());
    await page.getByRole("button", { name: "清除凭据" }).click();
    await expect(page.getByText(/尚未保存。请填写/)).toBeVisible();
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
    await expect(page.getByText("关联取链曲名 演示曲目")).toBeVisible();
    await expect(page.getByText(/正在播放上报/)).toBeVisible();
    await page.unroute("**/api/logs?kind=*");
    await expect(page.getByText("每 3 小时 近 72 小时")).toBeVisible();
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
    const signingLogs = "**/api/logs?kind=&query=*";
    await page.route(signingLogs, async (route) => {
      const end = Date.now();
      await route.fulfill({
        json: ["sign_rejected", "sign_cooling", "ok"].map((code, i) => ({
          seq: i + 1,
          rid: "sample" + i,
          ts: Math.floor(end / 1000),
          media: 1,
          route: "stream",
          status: i === 2 ? 302 : 503,
          code,
          ms: 17,
          trace: {
            start: end - 17,
            end,
            stages: {},
            method: "GET",
            ranged: true,
            client: "okhttp",
            providerStatus: i === 1 ? undefined : { sign: i === 2 ? 200 : 405 },
            signRetry: i === 2 ? 405 : undefined,
            signWait: i === 2 ? undefined : 4,
          },
        })),
      });
    });
    await page.getByText("运行日志", { exact: true }).click();
    await expect(page.getByText("115 拒绝签发直链（HTTP 405）")).toBeVisible();
    await expect(page.getByText("115 签发暂停，等待恢复")).toBeVisible();
    const signs = page.locator("summary").filter({ hasText: "okhttp" });
    await signs.nth(1).click();
    await expect(page.getByText("建议等待 4 秒再播放").nth(1)).toBeVisible();
    await signs.nth(2).click();
    await expect(page.getByText(/115 签发 HTTP 405，重试后 200/)).toBeVisible();
    await page.unroute(signingLogs);
    await page.getByRole("combobox").selectOption("switch");
    await expect(page.locator("tbody")).toContainText("unsupportedCall.view");
    await page.locator("summary").filter({ hasText: "android" }).click();
    await expect(page.getByText(/^到达 /)).toBeVisible();
    await expect(page.locator("body")).not.toContainText("private_test");
    await page.screenshot({
      path: info.outputPath("trace.png"),
      fullPage: true,
    });
    await request.get(
      "http://127.0.0.1:" +
        player +
        "/rest/getCoverArt.view?id=demo&p=private_pass",
    );
    await expect(page.locator("tbody")).toContainText("上游 HTTP 503");
    await expect(page.locator("tbody")).toContainText("鉴权方式 密码");
    await expect(page.locator("body")).not.toContainText("private_pass");
    await request.get("http://127.0.0.1:" + player + "/rest/stream?id=demo");
    await page.getByRole("combobox").selectOption("media");
    await expect(page.locator("tbody")).toContainText(
      "播放或下载请求缺少必要鉴权参数",
    );
    await page.getByRole("button", { name: "单曲诊断 ↗" }).first().click();
    await expect(page.getByText(/日志仅含匿名标识/)).toBeVisible();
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
      "音乐资料库",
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
        page.getByRole("heading", { name: label, level: 1, exact: true }),
      ).toBeVisible();
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBeLessThanOrEqual(390);
      if (label === "音乐资料库") {
        await expect(button("扫描乐库")).toBeVisible();
        await page.screenshot({
          path: info.outputPath("mobile-library.png"),
          fullPage: true,
        });
        await button("扫描乐库").click();
        await expect(page.getByLabel("扫描方式")).toHaveValue("incremental");
        await page.getByLabel("极音乐账号").fill("test");
        await page.getByLabel("极音乐密码（仅本次任务）").fill("fake");
        await button("开始扫描").click();
        await expect(
          page.getByText(/增量扫描\s+完成\s+已处理 1 首/),
        ).toBeVisible({ timeout: 10000 });
        await expect(page.locator(".fill-status")).toContainText("自动批次", {
          timeout: 15000,
        });
        await expect(page.locator(".fill-status")).toContainText(
          "整批已处理 1 / 1 首",
          { timeout: 15000 },
        );
        await expect(button("查看补全详情")).toBeVisible();
        await page.getByLabel("增量变化").selectOption("未变化");
        await expect(page.locator(".scan-table")).toContainText("未变化");
        await page.screenshot({
          path: info.outputPath("incremental.png"),
          fullPage: true,
        });
        await page
          .locator(".scan-table")
          .getByRole("button", { name: "测试单曲", exact: true })
          .click();
        await expect(page.locator(".field-diff")).toContainText("当前来源");
        expect(
          await page.locator(".field-diff").evaluate((el) => el.clientWidth),
        ).toBeGreaterThan(250);
        expect(
          await page
            .locator(".scan-table")
            .evaluate((el) => el.scrollWidth - el.clientWidth),
        ).toBeLessThanOrEqual(1);
        expect(
          await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        await page
          .getByRole("button", { name: /^待处理/ })
          .first()
          .click();
        await page.getByLabel("复核状态").selectOption("待补查");
        await page.getByLabel("待处理字段").selectOption("lyrics");
        await page.locator(".review-list .lib-entry").first().click();
        await expect(button("忽略歌词")).toBeVisible();
        await expect(button("重新检索")).toBeVisible();
        expect(
          await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(
          await page
            .locator(".review-fields")
            .evaluate((el) => el.scrollWidth - el.clientWidth),
        ).toBeLessThanOrEqual(1);
        await page.screenshot({
          path: info.outputPath("mobile-review.png"),
          fullPage: true,
        });
        page.once("dialog", (d) => d.accept());
        await button("忽略歌词").click();
        await expect(button("忽略歌词")).toHaveCount(0);
        await button("返回待处理").click();
        await expect(page.getByLabel("待处理字段")).toHaveValue("lyrics");
      }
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
