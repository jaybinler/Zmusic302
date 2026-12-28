import { useEffect, useState } from "react";
import { api } from "./api";
import { Button } from "./ui";
import { download } from "./validation";
import type { Coverage } from "./completeness";
type Counts = Record<string, number>;
type Platform = {
  calls?: number;
  hits?: number;
  coverHits?: number;
  misses?: number;
  failed?: number;
  cooling?: number;
  candidates?: number;
  cacheRate: number | null;
  errorRate: number | null;
};
export type Metrics = {
  policy: { name: string; levels: Record<string, string> };
  performance: {
    platforms: Record<string, Platform>;
    measured: number;
    unmeasured: number;
  };
  contributions: Counts;
  outstanding: Counts;
  queueFields: Record<string, Counts>;
  activity: Counts;
  routes: Counts;
  sources: Counts;
  diagnostics: { sourceCalls: Counts; sourceErrors: Record<string, Counts> };
  completeness?: Coverage;
};
type Stats = Metrics & {
  batch: number;
  fields: Record<string, Counts>;
  outcomes: Counts;
};
const percent = (value?: number | null) => (value == null ? "—" : value + "%");
const total = (counts: Counts) =>
  Object.values(counts).reduce((a, b) => a + b, 0);
function indicators(value: Metrics) {
  const n = value.performance.measured + value.performance.unmeasured;
  const requests = value.activity["请求次数"] || 0;
  const known = !value.activity["旧版未记录"];
  return {
    有效曲目: n,
    实际请求: known ? requests : null,
    每百首请求: known && n ? Math.round((1000 * requests) / n) / 10 : null,
    "MusicBrainz 请求": known ? value.diagnostics.sourceCalls.mb || 0 : null,
    写入字段: total(value.contributions),
    当前待复核: value.routes["待复核"] || 0,
    当前等待重试: value.routes["等待重试"] || 0,
  };
}

/** 按本库已结束批次比较原始写入和调用，导出仅使用服务端统计接口。 */
export function BatchAnalysis({
  scope,
  batch,
  jobs,
  data,
  labels,
  name,
}: {
  scope: string;
  batch: number;
  jobs: number[];
  data: Metrics;
  labels: Record<string, string>;
  name: (key: string) => string;
}) {
  const [baseline, select] = useState(0),
    [prior, setPrior] = useState<Stats>(),
    [error, fail] = useState(""),
    [busy, setBusy] = useState(false);
  const perf = data.performance;
  const ids = new Set([
    ...Object.keys(data.diagnostics.sourceCalls),
    ...Object.keys(data.diagnostics.sourceErrors),
    ...Object.keys(perf.platforms),
    ...Object.keys(data.contributions),
    ...Object.keys(data.sources),
  ]);
  const title = (key: string) =>
    key
      .split("+")
      .map((k) => labels[k] || k)
      .join("、");
  const render = (counts: Counts) =>
    Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([k, n]) => title(k) + " " + n + " 首")
      .join("　") || "无";
  const current = indicators(data);
  useEffect(() => {
    if (!baseline) return;
    const c = new AbortController();
    api<Stats>(
      "batch",
      { scope, batch: baseline, action: "statistics" },
      c.signal,
    )
      .then((result) => {
        if (!c.signal.aborted) setPrior(result);
      })
      .catch((e) => {
        if (!c.signal.aborted) fail(String(e));
      });
    return () => c.abort();
  }, [baseline, scope]);
  const save = async () => {
    setBusy(true);
    fail("");
    try {
      const stats = await api<Stats>("batch", {
        scope,
        batch,
        action: "statistics",
      });
      download(
        prior ? { ...stats, baseline: prior } : stats,
        "fill-summary-" + batch,
      );
    } catch (e) {
      fail(String(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <details>
        <summary>缺失组合与待办分布</summary>
        <p>
          当前仅缺一项（含跳过项）　{render(data.completeness?.single || {})}
        </p>
        <p>
          当前缺少多项（含跳过项）　
          {render(
            Object.fromEntries(
              Object.entries(data.completeness?.combinations || {}).filter(
                ([k]) => k.includes("+"),
              ),
            ),
          )}
        </p>
        <p>本批未写入的目标组合（排除跳过项）　{render(data.outstanding)}</p>
        {Object.entries(data.queueFields).map(([queue, fields]) => (
          <p key={queue}>
            {queue}　{render(fields)}
          </p>
        ))}
        <small>
          每首只计一个组合。待办按字段分别计数，同一首可能涉及多个字段。
        </small>
      </details>
      <details>
        <summary>来源调用、缓存和采纳贡献</summary>
        <p>
          本批记录 {perf.measured} 首，旧版缺少详细计数 {perf.unmeasured}{" "}
          首。横线表示没有测量数据或分母为零。
        </p>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                {[
                  "来源",
                  "调用",
                  "候选条数",
                  "候选曲数",
                  "写入字段",
                  "命中",
                  "命中率",
                  "封面复用",
                  "失败",
                  "错误率",
                  "冷却拦截",
                ].map((h) => (
                  <th key={h}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {[...ids].map((k) => {
                const p = perf.platforms[k];
                return (
                  <tr key={k}>
                    <td>{k === "library" ? "本地继承" : name(k)}</td>
                    <td>
                      {data.diagnostics.sourceCalls[k] ??
                        (data.activity["旧版未记录"] ? "—" : 0)}
                    </td>
                    <td>{p ? p.candidates || 0 : "—"}</td>
                    <td>{data.sources[k] || 0}</td>
                    <td>{data.contributions[k] || 0}</td>
                    <td>{p ? p.hits || 0 : "—"}</td>
                    <td>{percent(p?.cacheRate)}</td>
                    <td>{p ? p.coverHits || 0 : "—"}</td>
                    <td>{p ? p.failed || 0 : "—"}</td>
                    <td>{percent(p?.errorRate)}</td>
                    <td>{p ? p.cooling || 0 : "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <small>
          候选条数按归并后、存档截断前统计，含重评复用。命中率按缓存命中与实际调用合计计算，错误率只统计实际调用失败。冷却拦截不计入请求。封面复用单列国内平台详情中省去的重复下载。
        </small>
      </details>
      <label>
        对比基准批次{" "}
        <select
          value={baseline}
          disabled={busy}
          onChange={(e) => {
            setPrior(undefined);
            fail("");
            select(Number(e.target.value));
          }}
        >
          <option value={0}>不对比</option>
          {jobs.map((id) => (
            <option key={id} value={id}>
              #{id}
            </option>
          ))}
        </select>
      </label>
      {prior && (
        <>
          <p>
            按各批次独立统计。选曲、字段及来源不同会影响结果，待办为当前状态。
          </p>
          {Object.entries(data.policy.levels).some(
            ([key, value]) => prior.policy.levels[key] !== value,
          ) && (
            <p>两批字段策略不同，核心完整率和待办数量可能受规则变化影响。</p>
          )}
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>指标</th>
                  <th>基准 #{prior.batch}</th>
                  <th>本批 #{batch}</th>
                  <th>变化</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(indicators(prior)).map(([k, a]) => {
                  const b = current[k as keyof typeof current];
                  const diff =
                    a == null || b == null
                      ? null
                      : Math.round((b - a) * 10) / 10;
                  return (
                    <tr key={k}>
                      <td>{k}</td>
                      <td>{a ?? "—"}</td>
                      <td>{b ?? "—"}</td>
                      <td>
                        {diff == null ? "—" : (diff > 0 ? "+" : "") + diff}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      {error && <p role="alert">{error}</p>}
      <Button
        variant="outline"
        disabled={busy || (!!baseline && !prior)}
        onClick={save}
      >
        {busy ? "正在导出…" : "导出脱敏统计 JSON"}
        {prior ? "（含对比基准）" : ""}
      </Button>
    </>
  );
}
