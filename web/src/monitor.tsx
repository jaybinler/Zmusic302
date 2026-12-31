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
import {
  api,
  headers,
  when,
  messages,
  size,
  type Entry,
  type Stats,
} from "./api";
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

const phases: Record<string, string> = {
  queue: "排队",
  lookup: "极音乐与映射",
  auth: "授权",
  find: "文件定位",
  sign: "签发",
  cdn: "CDN 校验",
  join: "合并等待",
  signQueue: "取链排队",
};
const authModes = {
  password: "密码",
  encoded: "编码密码",
  token: "令牌",
  missing: "凭据缺失或不完整",
  invalid: "格式异常或不支持",
};
const coverReasons = {
  blocked: "响应类型或响应头不允许",
  limit: "超过 8 MB",
  empty: "空响应",
  unknown: "无法识别图片文件头",
};
function clock(ms: number) {
  return when(Math.floor(ms / 1000)) + "." + String(ms % 1000).padStart(3, "0");
}
function Trace({ entry: e }: { entry: Entry }) {
  const t = e.trace;
  if (!t) return <span className="muted">旧版记录</span>;
  return (
    <details className="trace">
      <summary>
        {t.client}　{t.ranged ? "Range" : "普通"}
        {t.joined && "　并发合并"}
        {t.duplicateRange && "　同曲重复"}
      </summary>
      <small>到达 {clock(t.start)}</small>
      <small>完成 {clock(t.end)}</small>
      {e.song && <small>曲目标识 {e.song}</small>}
      {t.artKey && <small>封面标识 {t.artKey}</small>}
      {t.artFallback && (
        <small>
          本地封面检查　{messages[t.artFallback] || t.artFallback}
          {t.upstreamStatus != null && "，已尝试上游封面"}
        </small>
      )}
      {t.active != null && (
        <small>
          处理中 {t.active}　排队 {t.queued || 0}
        </small>
      )}
      {t.providerStatus?.auth != null && (
        <small>授权服务 HTTP {t.providerStatus.auth}</small>
      )}
      {t.providerStatus?.find != null && (
        <small>115 文件定位 HTTP {t.providerStatus.find}</small>
      )}
      {t.providerStatus?.sign != null && (
        <small>
          115 签发 HTTP {t.signRetry && `${t.signRetry}，重试后 `}
          {t.providerStatus.sign}
        </small>
      )}
      {t.signWait != null && <small>建议等待 {t.signWait} 秒再播放</small>}
      {t.cover && (
        <>
          <small>
            封面声明{" "}
            {t.cover.declared === "other" ? "其他或缺失" : t.cover.declared}
          </small>
          {t.cover.actual && (
            <small>
              文件头 {t.cover.actual === "unknown" ? "未识别" : t.cover.actual}
            </small>
          )}
          {t.cover.bytes != null && (
            <small>响应大小 {t.cover.bytes} 字节</small>
          )}
          {t.cover.reason && <small>{coverReasons[t.cover.reason]}</small>}
        </>
      )}
      {Object.entries(t.stages).map(([k, v]) => (
        <small key={k}>
          {phases[k] || k}　{v} ms
        </small>
      ))}
    </details>
  );
}

function Artwork({ art }: { art: string }) {
  const [src, set] = useState<string>();
  useEffect(() => {
    let active = true;
    api<{ src: string | null }>("art/" + encodeURIComponent(art))
      .then((d) => {
        if (active && d.src) set(d.src);
      })
      .catch(() => {
        if (active) set(undefined);
      });
    return () => {
      active = false;
    };
  }, [art]);
  return src ? <img className="albumart" src={src} alt="极音乐封面" /> : null;
}
function Track({ entry: e, overview }: { entry: Entry; overview: boolean }) {
  const track = e.trace?.track;
  const name = e.title || track?.filename || e.song;
  return (
    <>
      {track?.art && <Artwork key={track.art} art={track.art} />}
      {name || (e.route === "unknown" ? "接口名不可用" : e.route)}
      {name && (
        <small>
          {e.title ? "极音乐曲名" : track?.filename ? "文件名" : "匿名标识"}
        </small>
      )}
      {track && (
        <small>
          {[track.artist, track.album, size(track.size)]
            .filter(Boolean)
            .join("　")}
        </small>
      )}
      {e.related ? (
        <small>
          同曲{e.media ? "上报" : "取链"}　{when(e.related.ts)}
          {!e.media && e.related.title && (
            <small>关联取链曲名　{e.related.title}</small>
          )}
        </small>
      ) : (
        overview &&
        e.media === 1 &&
        e.status === 302 && <small>未匹配上报，可能预加载</small>
      )}
    </>
  );
}
function Table({
  rows,
  diagnostic = false,
  openDiagnostic,
}: {
  rows: Entry[];
  diagnostic?: boolean;
  openDiagnostic?: (s: string) => void;
}) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            {[
              "完成时间",
              "请求 / 曲目",
              "状态",
              "结果",
              "缓存",
              "耗时",
              ...(diagnostic ? ["客户端 / 详情"] : []),
              "请求编号",
            ].map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((e) => (
            <tr key={e.seq}>
              <td>{e.trace ? clock(e.trace.end) : when(e.ts)}</td>
              <td>
                <Track entry={e} overview={!diagnostic} />
                {diagnostic &&
                  openDiagnostic &&
                  (e.media === 1 || (e.song && e.status >= 400)) && (
                    <button
                      className="jump"
                      onClick={() => openDiagnostic(e.title || "")}
                    >
                      单曲诊断 ↗
                    </button>
                  )}
                <small>
                  {e.trace?.method} {e.song || e.title ? e.route : ""}{" "}
                  {e.trace?.report &&
                    {
                      playing: "正在播放上报",
                      submit: "提交记录",
                      unspecified: "未指定类型",
                    }[e.trace.report]}
                </small>
              </td>
              <td>
                <b className={e.status >= 400 ? "bad" : "good"}>{e.status}</b>
              </td>
              <td title={e.code}>
                {e.media && e.code === "missing_auth"
                  ? "播放或下载请求缺少必要鉴权参数"
                  : messages[e.code] || e.code}
                {e.trace?.busyReason && (
                  <small>
                    {
                      {
                        full: "队列已满",
                        timeout: "排队超时",
                        duplicates: "同曲重复请求过多",
                        signing: "取链排队超时",
                      }[e.trace.busyReason]
                    }
                  </small>
                )}
                {e.trace?.authMode && (
                  <small>鉴权方式　{authModes[e.trace.authMode]}</small>
                )}
                {e.trace?.upstreamStatus != null && e.status >= 400 && (
                  <small>上游 HTTP {e.trace.upstreamStatus}</small>
                )}
                {e.code === "song_missing" && (
                  <small className="wrap">
                    刷新媒体库后重新搜索，并替换旧队列里的失效曲目。
                  </small>
                )}
                {e.code !== "ok" && messages[e.code] && <small>{e.code}</small>}
              </td>
              <td>{e.hit == null ? "—" : e.hit ? "命中" : "未命中"}</td>
              <td>{e.ms} ms</td>
              {diagnostic && (
                <td>
                  <Trace entry={e} />
                </td>
              )}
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
export function Logs({
  tick,
  stats,
  openDiagnostic,
}: {
  tick: number;
  stats: Stats;
  openDiagnostic: (s: string) => void;
}) {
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
    <>
      <Panel title="近 24 小时诊断">
        <div className="comparison">
          {[1, 0].map((hit) => {
            const item = stats.comparison.find((x) => x.hit === hit);
            return (
              <div key={hit}>
                {hit ? "文件缓存命中" : "文件缓存未命中"}　{item?.samples ?? 0}{" "}
                次 302<strong>{item ? item.average + " ms" : "—"}</strong>
              </div>
            );
          })}
        </div>
        <details className="routes">
          <summary>未知接口统计　最多显示前 10 项</summary>
          {!stats.unknown.length && <p>没有未知接口请求</p>}
          {stats.unknown.map((item) => (
            <div className="check" key={item.route}>
              <div>
                {item.route === "unknown" ? "历史或已脱敏接口" : item.route}
                <small>最近 {when(item.last)}</small>
              </div>
              <Button
                variant="outline"
                onClick={() => {
                  O(0);
                  Q(item.route);
                  K("unknown");
                  S("");
                  T("");
                }}
              >
                {item.requests} 次　查看
              </Button>
            </div>
          ))}
        </details>
      </Panel>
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
                switch: "锁屏切歌排查",
                unknown: "未知接口",
                reports: "播放上报　scrobble",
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
            请求编号、接口、曲目、封面标识或错误码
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
        {kind === "switch" && (
          <p>
            按完成时间倒序排列。展开客户端列可查看到达时间。预加载也会请求直链，无法据此确认播放。
          </p>
        )}
        <Table rows={rows} diagnostic openDiagnostic={openDiagnostic} />
        <Pages offset={offset} set={O} more={rows.length === 50} />
      </Panel>
    </>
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
  const first = Math.floor((stats.now - stats.hours * 3600) / 3600);
  const width = stats.hours === 72 ? 3 : 1;
  const buckets = Array.from(
    { length: Math.floor((last - first) / width) + 1 },
    (_, i) => {
      const hour = first + i * width;
      const data = stats.hourly.filter(
        (h) => h.hour >= hour && h.hour < hour + width,
      );
      const ok = data.reduce((n, h) => n + h.ok, 0);
      const total = data.reduce((n, h) => n + h.total, 0);
      const d = new Date(hour * 3600000);
      return {
        hour,
        ok,
        total,
        label: d.getMonth() + 1 + "/" + d.getDate() + " " + d.getHours() + "时",
      };
    },
  );
  const peak = Math.max(
    4,
    Math.ceil(Math.max(...buckets.map((b) => b.total)) / 4) * 4,
  );
  const [selected, pick] = useState<number>();
  const active =
    buckets.find((b) => b.hour === selected) ||
    [...buckets].reverse().find((b) => b.total);
  const describe = (b: (typeof buckets)[number]) =>
    b.label + " 起　成功 " + b.ok + "　异常 " + (b.total - b.ok);
  return (
    <Panel
      title="播放请求趋势"
      action={
        <span className="muted">
          每 {width} 小时　近 {stats.hours} 小时
        </span>
      }
    >
      <div className="legend">
        <b />
        成功跳转
        <i />
        异常
      </div>
      <div className="bars">
        {[0, 1, 2, 3, 4].map((i) => (
          <span className="axis" style={{ bottom: i * 25 + "%" }} key={i}>
            {(peak * i) / 4}
          </span>
        ))}
        {buckets.map((h, i) => (
          <div
            key={h.hour}
            tabIndex={0}
            role="button"
            aria-label={describe(h)}
            title={describe(h)}
            onFocus={() => pick(h.hour)}
            onMouseEnter={() => pick(h.hour)}
            onClick={() => pick(h.hour)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") pick(h.hour);
            }}
          >
            <div style={{ height: (h.total / peak) * 100 + "%" }}>
              <i
                style={{
                  height: h.total ? (h.ok / h.total) * 100 + "%" : "0%",
                }}
              />
            </div>
            {i % Math.ceil(buckets.length / 4) === 0 && (
              <small>{h.label.split(" ")[stats.hours === 72 ? 0 : 1]}</small>
            )}
          </div>
        ))}
      </div>
      <small>{active ? describe(active) : "等待首条播放请求"}</small>
    </Panel>
  );
}
const services = { music: "极音乐", tgtodrive: "TgtoDrive", drive: "115 网盘" };
const guidance: Record<string, string> = {
  session_expired: "请在 TgtoDrive 重新登录 115 后复检",
  token_unavailable: "检查只读令牌挂载和运行用户的读取权限",
  invalid_token_file: "请更换有效的 TgtoDrive 令牌",
  authorization_unavailable: "检查 TgtoDrive 服务状态与令牌授权",
  list_failed: "检查 115 目录访问权限后复检",
  timeout: "检查网络和上游服务后重试",
  network_error: "检查 DNS 与服务连接后重试",
};
/** 各服务独立反馈，单项失败不影响其他结果。 */
export function Checks({
  stats,
  refresh,
}: {
  stats: Stats;
  refresh: () => void;
}) {
  const [pending, set] = useState<string[]>([]);
  const busy = (action: string) =>
    pending.includes(action) || stats.checking.includes(action);
  async function run(action: string) {
    set((p) => [...p, action]);
    try {
      await api("probe", { action });
    } catch (e) {
      notify(String(e));
    } finally {
      set((p) => p.filter((a) => a !== action));
      refresh();
    }
  }
  return (
    <Panel
      title="服务检测"
      action={
        <Button
          variant="outline"
          disabled={Object.keys(services).some(busy)}
          job={() => Promise.all(Object.keys(services).map(run))}
        >
          全部检测
        </Button>
      }
    >
      {Object.entries(services).map(([action, label]) => {
        const c = stats.checks[action];
        return (
          <div className="check" key={action}>
            <div>
              <strong>{label}</strong>
              <small className={c?.code === "ok" ? "success" : ""}>
                {busy(action)
                  ? "检测中…"
                  : c
                    ? (c.code === "ok"
                        ? "检测通过"
                        : messages[c.code] || c.code) +
                      "　" +
                      c.ms +
                      " ms　" +
                      when(c.ts)
                    : "尚未检测"}
              </small>
            </div>
            <Button
              variant="outline"
              disabled={busy(action)}
              job={() => run(action)}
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
/** 仅展示当前未恢复的异常，按原因合并。 */
export function Alerts({ stats }: { stats: Stats }) {
  const codes = [
    ...new Set(
      [
        ...Object.values(stats.checks).map((c) => c.code),
        ...Object.values(stats.playbackAlerts),
      ].filter((c) => c !== "ok"),
    ),
  ];
  return codes.length ? (
    <section role="alert">
      {codes.map((code) => (
        <div key={code}>
          {Object.entries(services)
            .filter(
              ([k]) =>
                stats.checks[k]?.code === code ||
                stats.playbackAlerts[k] === code,
            )
            .map(([, v]) => v)
            .join("、")}{" "}
          {"　"}
          {messages[code] || code}。{guidance[code] || "检查服务配置后复检"}{" "}
          <a href="#connections">服务连接 ↗</a>
        </div>
      ))}
    </section>
  ) : null;
}
/** 只在最近 50 条各类事件中找相同匿名曲目标识的邻近记录。 */
function associate(rows: Entry[], others: Entry[]) {
  return rows.slice(0, 6).map((e) => {
    const related = others
      .filter(
        (o) =>
          e.song &&
          e.song === o.song &&
          Math.abs(e.ts - o.ts) <= 900 &&
          o.status < 400,
      )
      .sort((a, b) => Math.abs(e.ts - a.ts) - Math.abs(e.ts - b.ts))[0];
    return { ...e, related };
  });
}
/** 统计窗口由后端统一裁剪，取链与上报分开显示。 */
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
  const [reports, setReports] = useState<Entry[]>([]);
  useEffect(() => {
    let active = true;
    Promise.all(
      ["media", "reports"].map((kind) => api<Entry[]>("logs?kind=" + kind)),
    )
      .then(([media, played]) => {
        if (active) {
          R(associate(media, played));
          setReports(associate(played, media));
        }
      })
      .catch((e) => notify(e.message));
    return () => {
      active = false;
    };
  }, [tick, stats.hours]);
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
      <Panel title="最近直链请求" action={<a href="#logs">全部记录 ↗</a>}>
        <p>
          近 {stats.hours} 小时　处理并发峰值{" "}
          {Math.max(0, ...stats.hourly.map((h) => h.peak || 0))}　排队峰值{" "}
          {Math.max(0, ...stats.hourly.map((h) => h.queuePeak || 0))}　繁忙拒绝{" "}
          {sum("busy")} 次　重复 Range {sum("duplicates")} 次　合并取链{" "}
          {sum("joined")} 次
        </p>
        <p>
          仅关联最近 50 条记录中相隔不超过 15
          分钟的同曲上报。请求和上报均无法确认实际播放。
        </p>
        <Table rows={rows} />
      </Panel>
      <Panel title="客户端播放上报">
        <Table rows={reports} />
      </Panel>
    </>
  );
}
