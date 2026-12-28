import { useState } from "react";
import { api } from "./api";
import { Button } from "./ui";
import { download } from "./validation";

type Counts = Record<string, number>;
type Report = {
  version: string;
  stats: Counts;
  plans: Counts;
  fields: Record<string, { missing: number; covered: number }>;
  causes: Counts;
  fingerprint: {
    samples: number;
    bytes: number | null;
    seconds: number | null;
  };
  writes: number;
};

function ratio(n: number, d: number) {
  return d ? ((100 * n) / d).toFixed(1) + "%" : "—";
}

/** 仅按需请求当前分区的只读统计，不触发在线补全或音频采集。 */
export function Forecast({
  scope,
  fields,
}: {
  scope: string;
  fields: Record<string, string>;
}) {
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [stamp, setStamp] = useState("");
  async function run() {
    setBusy(true);
    setError("");
    try {
      const result = await api<Report>("validation", {
        action: "forecast",
        scope,
      });
      setReport(result);
      setStamp(new Date().toLocaleString("zh-CN"));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }
  const s = report?.stats || {};
  const fp = report?.fingerprint;
  const full = s.full || 0,
    partial = s.partial || 0;
  return (
    <section className="validation-forecast">
      <div className="validation-bar">
        <h2>缺项覆盖评估</h2>
        {report && (
          <Button
            disabled={busy}
            variant="outline"
            onClick={() =>
              download(report, "library-forecast-" + report.version)
            }
          >
            导出汇总
          </Button>
        )}
        <Button disabled={busy} job={run}>
          {busy ? "评估中…" : report ? "重新评估" : "开始评估"}
        </Button>
      </div>
      {!report && !busy && !error && (
        <p>
          使用当前资料库的本地候选和验证记录估算缺项覆盖率。评估不联网，也不写入曲库。
        </p>
      )}
      <div role="status" className="muted">
        {busy
          ? "正在核对缺项并计算可靠候选，请稍候…"
          : error
            ? "评估失败" + (report ? "，仍显示上次结果" : "") + "　" + error
            : report
              ? "评估完成　" + stamp + "　实际写入 " + report.writes + " 项"
              : ""}
      </div>
      {report && fp && (
        <>
          <div className="validation-stats">
            <div>
              可评估歌曲<strong>{s.eligible || 0}</strong>
            </div>
            <div>
              全部覆盖<strong>{full}</strong>
            </div>
            <div>
              部分覆盖<strong>{partial}</strong>
            </div>
            <div>
              暂无候选<strong>{s.none || 0}</strong>
            </div>
          </div>
          <div className="validation-bar">
            <h3>字段覆盖</h3>
            <span className="muted">
              预计覆盖 {s.covered || 0} / {s.missing || 0} 项
            </span>
          </div>
          {s.eligible ? (
            <table>
              <thead>
                <tr>
                  <th>字段</th>
                  <th>缺失</th>
                  <th>可覆盖</th>
                  <th>剩余</th>
                  <th>覆盖率</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(report.fields).map(([k, v]) => (
                  <tr key={k}>
                    <td>{fields[k] || k}</td>
                    <td>{v.missing}</td>
                    <td>{v.covered}</td>
                    <td>{v.missing - v.covered}</td>
                    <td>
                      <meter
                        aria-label={(fields[k] || k) + "覆盖率"}
                        min={0}
                        max={v.missing}
                        value={v.covered}
                      />
                      {ratio(v.covered, v.missing)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p>当前资料库没有可评估的缺项。</p>
          )}
          {Object.keys(report.causes).length > 0 && (
            <details>
              <summary>未覆盖原因</summary>
              {Object.entries(report.causes)
                .sort((a, b) => b[1] - a[1])
                .map(([k, v]) => (
                  <div key={k}>
                    {k}　{v} 项
                  </div>
                ))}
            </details>
          )}
          <details>
            <summary>联网与指纹成本</summary>
            <p>
              建议联网处理 {s.network || 0} 首，其中新增指纹{" "}
              {report.plans["建议新增指纹"] || 0} 首。
            </p>
            <div className="trial-actions">
              {Object.entries(report.plans).map(([k, v]) => (
                <div key={k}>
                  {k}　{v} 首
                </div>
              ))}
            </div>
            <p>
              每首仅列首选下一步。
              {!report.plans["建议新增指纹"]
                ? "本轮未建议新增指纹。"
                : fp.bytes === null || fp.seconds === null
                  ? "缺少有效历史采集记录，暂无法估算指纹流量与耗时。"
                  : "按 " +
                    fp.samples +
                    " 首实测均值，新增指纹预计读取 " +
                    (fp.bytes / 1048576).toFixed(1) +
                    " MiB，串行耗时约 " +
                    (fp.seconds / 60).toFixed(1) +
                    " 分钟。"}{" "}
              不含其他检索、下载、重试和排队。
            </p>
          </details>
          <details>
            <summary>证据来源与排除情况</summary>
            <p>
              当前资料库 {s.total} 首，待补全 {s.pending} 首。
            </p>
            <p>
              有批次候选 {s.batchSongs || 0} 首　复用验证记录{" "}
              {s.trialSongs || 0} 首　专辑快照 {s.albumGroups || 0}{" "}
              组。来源可能重叠。
            </p>
            <p>
              仅缺可选字段跳过 {s.optionalOnly || 0} 首　排除受保护或已有值{" "}
              {s.excludedFields || 0} 项，其中整首跳过 {s.protected || 0}{" "}
              首　身份重复跳过 {s.duplicate || 0} 首{"　"}
              人工判错跳过 {s.rejected || 0} 首。
            </p>
            <p>
              未完全验证 {s.unknownFields || 0}{" "}
              项不计入缺项。资料版本变化导致旧批次候选失效 {s.stale || 0} 首。
            </p>
          </details>
        </>
      )}
    </section>
  );
}
