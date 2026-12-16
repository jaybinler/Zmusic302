import { useEffect, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Clock3,
  Database,
  Headphones,
  Radio,
  RefreshCw,
} from "lucide-react";
import { api, headers, when, messages, type Entry, type Stats } from "./api";
import { Panel, Button, notify } from "./ui";

/** 从 SSE 接收变更序号，鉴权令牌不出现在查询参数里。 */
export function useChanges() {
  const [tick, set] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const listen = async () => {
      while (!controller.signal.aborted) {
        try {
          const r = await fetch("/api/events", {
            headers: headers(),
            signal: controller.signal,
          });
          if (r.status === 401) {
            window.dispatchEvent(new Event("expired"));
            return;
          }
          if (!r.ok || !r.body) throw Error();
          const reader = r.body
            .pipeThrough(new TextDecoderStream())
            .getReader();
          let pending = "";
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            pending += value;
            const lines = pending.split("\n");
            pending = lines.pop() || "";
            if (lines.some((l) => l.startsWith("data:"))) set((x) => x + 1);
          }
        } catch {
          if (controller.signal.aborted) return;
        }
        await new Promise((done) => setTimeout(done, 5000));
      }
    };
    void listen();
    return () => controller.abort();
  }, []);
  return tick;
}

function Table({ rows }: { rows: Entry[] }) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            {[
              "时间",
              "请求 / 曲目",
              "状态",
              "结果",
              "缓存",
              "耗时",
              "请求编号",
            ].map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((e) => (
            <tr key={e.seq}>
              <td>{when(e.ts)}</td>
              <td>
                {e.title || e.song || e.route}
                <small>{e.media ? e.route : ""}</small>
              </td>
              <td>
                <b className={e.status >= 400 ? "bad" : "good"}>{e.status}</b>
              </td>
              <td title={e.code}>{messages[e.code] || e.code}</td>
              <td>{e.hit == null ? "—" : e.hit ? "命中" : "未命中"}</td>
              <td>{e.ms} ms</td>
              <td>
                <code>{e.rid}</code>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && (
        <div className="empty">
          <Headphones />
          暂无匹配的请求
        </div>
      )}
    </div>
  );
}

/** 多条件筛选，支持暂停实时更新以便翻页排查。 */
export function Logs({ tick }: { tick: number }) {
  const [kind, K] = useState(""),
    [query, Q] = useState(""),
    [status, S] = useState(""),
    [since, T] = useState(""),
    [offset, O] = useState(0),
    [rows, R] = useState<Entry[]>([]),
    [pause, P] = useState(false);
  const params = new URLSearchParams({
    kind,
    query,
    status: status || "0",
    since: since ? String(Math.floor(Date.parse(since) / 1000)) : "0",
    offset: String(offset),
  });
  useEffect(() => {
    let active = true;
    const timer = setTimeout(
      () =>
        api<Entry[]>("logs?" + params)
          .then((d) => {
            if (active) R(d);
          })
          .catch((e) => notify(e.message)),
      200,
    );
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [params.toString(), pause ? 0 : tick]);
  return (
    <Panel
      title="请求记录"
      action={
        <Button variant="outline" onClick={() => P(!pause)}>
          <Radio />
          {pause ? "恢复更新" : "暂停更新"}
        </Button>
      }
    >
      <div className="fields" onChange={() => O(0)}>
        <label>
          分类
          <select value={kind} onChange={(e) => K(e.target.value)}>
            {Object.entries({
              "": "全部请求",
              media: "播放与下载",
              redirect: "302 跳转",
              error: "所有异常",
              cdn: "CDN 拦截",
              auth: "授权异常",
              cache: "缓存未命中 / 异常",
            }).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          请求编号、曲目或错误码
          <input value={query} onChange={(e) => Q(e.target.value)} />
        </label>
        <label>
          状态码
          <input
            type="number"
            value={status}
            onChange={(e) => S(e.target.value)}
          />
        </label>
        <label>
          起始时间
          <input
            type="datetime-local"
            value={since}
            onChange={(e) => T(e.target.value)}
          />
        </label>
      </div>
      <Table rows={rows} />
      <Pages offset={offset} set={O} more={rows.length === 50} />
    </Panel>
  );
}
/** 每页显示 50 条。 */
export function Pages({
  offset,
  set,
  more,
}: {
  offset: number;
  set: (v: number) => void;
  more: boolean;
}) {
  return (
    <div className="actions">
      <Button
        variant="outline"
        disabled={!offset}
        onClick={() => set(offset - 50)}
      >
        上一页
      </Button>
      第 {offset / 50 + 1} 页
      <Button
        variant="outline"
        disabled={!more}
        onClick={() => set(offset + 50)}
      >
        下一页
      </Button>
    </div>
  );
}

function Trend({ stats }: { stats: Stats }) {
  const last = Math.floor(stats.now / 3600);
  const buckets = Array.from({ length: 24 }, (_, i) =>
    stats.hourly.find((h) => h.hour === last - 23 + i),
  );
  const peak = Math.max(1, ...buckets.map((h) => h?.total || 0));
  return (
    <Panel
      title="播放请求趋势"
      action={<span className="muted">每小时 · 最近 24 个整点</span>}
    >
      <div className="legend">
        <b />
        成功跳转
        <i />
        异常
      </div>
      <div className="bars">
        {buckets.map((h, i) => {
          let t = new Date((last - 23 + i) * 3600000).getHours() + "时";
          return (
            <div
              key={i}
              title={t + " · " + (h?.ok || 0) + " / " + (h?.total || 0)}
            >
              <div style={{ height: ((h?.total || 0) / peak) * 100 + "%" }}>
                <i
                  style={{ height: h ? (h.ok / h.total) * 100 + "%" : "0%" }}
                />
              </div>
              {i % 4 === 0 && <small>{t}</small>}
            </div>
          );
        })}
        {!buckets.some(Boolean) && <p>等待首条播放请求</p>}
      </div>
    </Panel>
  );
}
/** 手动连接检查，避免后台自动频繁请求 115。 */
export function Checks({
  stats,
  refresh,
}: {
  stats: Stats;
  refresh: () => void;
}) {
  return (
    <Panel title="服务检测" action={<Activity />}>
      {Object.entries({
        music: "极音乐",
        tgtodrive: "TgtoDrive",
        drive: "115 网盘",
      }).map(([action, label]) => {
        const c = stats.checks[action];
        return (
          <div key={action} className="check">
            <div>
              <strong>{label}</strong>
              <small
                title={c ? when(c.ts) : ""}
                className={c?.code === "ok" ? "success" : ""}
              >
                {c
                  ? (c.code === "ok"
                      ? "检测通过"
                      : messages[c.code] || c.code) +
                    " · " +
                    when(c.ts).split(" ").pop()
                  : "尚未检测"}
              </small>
            </div>
            <Button
              variant="outline"
              job={async () => {
                try {
                  await api("probe", { action });
                } finally {
                  refresh();
                }
              }}
            >
              <RefreshCw />
              检测
            </Button>
          </div>
        );
      })}
    </Panel>
  );
}
/** 按媒体请求计算 24 小时指标，不推算播放完成率。 */
export function Dashboard({
  stats,
  tick,
  refresh,
}: {
  stats: Stats;
  tick: number;
  refresh: () => void;
}) {
  const [rows, R] = useState<Entry[]>([]);
  useEffect(() => {
    api<Entry[]>("logs?kind=media")
      .then((v) => R(v.slice(0, 6)))
      .catch((e) => notify(e.message));
  }, [tick]);
  const sum = (k: keyof Stats["hourly"][number]) =>
    stats.hourly.reduce((n, h) => n + (h[k] || 0), 0);
  const rate = (a: number, b: number) =>
    b ? ((a / b) * 100).toFixed(1) + "%" : "—";
  const metrics = [
    ["302 跳转", sum("ok"), ArrowUpRight],
    ["解析成功率", rate(sum("ok"), sum("total")), Activity],
    [
      "平均耗时",
      sum("total") ? Math.round(sum("duration") / sum("total")) + " ms" : "—",
      Clock3,
    ],
    ["缓存命中率", rate(sum("hits"), sum("attempts")), Database],
  ] as const;
  return (
    <>
      <section className="metrics">
        {metrics.map(([title, value, Icon]) => (
          <div key={title}>
            <Icon />
            <span>{title}</span>
            <strong>{value}</strong>
          </div>
        ))}
      </section>
      <div className="overview">
        <Trend stats={stats} />
        <Checks stats={stats} refresh={refresh} />
      </div>
      <Panel title="最近播放请求" action={<a href="#logs">全部记录 ↗</a>}>
        <Table rows={rows} />
      </Panel>
    </>
  );
}
