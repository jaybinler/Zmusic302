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
    <details className="lib-task">
      <summary>全曲库离线预评估</summary>
      <p>
        检查当前分区所有待补全歌曲，复用本地批次和验证证据。不联网、不读取音频、不写入曲库。
      </p>
      <div className="trial-actions">
        <Button disabled={busy} job={run}>
          {busy ? "评估中…" : report ? "重新评估" : "开始离线预评估"}
        </Button>
        {report && (
          <Button
            disabled={busy}
            variant="outline"
            onClick={() =>
              download(report, "library-forecast-" + report.version)
            }
          >
            导出预评估汇总
          </Button>
        )}
      </div>
      <div role="status">
        {busy
          ? "正在核对缺项并计算可靠候选，请稍候…"
          : error
            ? "评估失败" + (report ? "，仍显示上次结果" : "") + " · " + error
            : report
              ? "评估完成 · " + stamp + " · 实际写入 " + report.writes + " 项"
              : ""}
      </div>
      {report && fp && (
        <>
          <p>
            当前分区 {s.total} 首 · 待补全 {s.pending} 首 · 纳入评估{" "}
            {s.eligible} 首
          </p>
          <div className="trial-grid">
            <div>
              <strong>全部缺项有候选</strong>
              <br />
              {full} 首 · {ratio(full, s.eligible)}
            </div>
            <div>
              <strong>部分缺项有候选</strong>
              <br />
              {partial} 首 · {ratio(partial, s.eligible)}
            </div>
            <div>
              <strong>暂无可靠候选</strong>
              <br />
              {s.none || 0} 首 · {ratio(s.none || 0, s.eligible)}
            </div>
            <div>
              <strong>候选字段覆盖率</strong>
              <br />
              {s.covered || 0} / {s.missing || 0} 项 ·{" "}
              {ratio(s.covered || 0, s.missing)}
            </div>
          </div>
          <p>
            共 {full + partial}{" "}
            首至少有一项可靠候选。仅统计可评估缺项，候选尚需核对。资料变更后请重新评估。
          </p>
          <details>
            <summary>各字段覆盖与剩余原因</summary>
            {Object.entries(report.fields).map(([k, v]) => (
              <p key={k}>
                {fields[k] || k} · {v.covered} / {v.missing} 项 ·{" "}
                {ratio(v.covered, v.missing)} · 剩余 {v.missing - v.covered} 项
              </p>
            ))}
            {Object.entries(report.causes)
              .sort((a, b) => b[1] - a[1])
              .map(([k, v]) => (
                <div key={k}>
                  {k} · {v} 项
                </div>
              ))}
          </details>
          <p>
            <strong>
              建议联网处理 {s.network || 0} 首，其中新增指纹{" "}
              {report.plans["建议新增指纹"] || 0} 首
            </strong>
          </p>
          <div className="trial-grid">
            {Object.entries(report.plans).map(([k, v]) => (
              <div key={k}>
                {k} · {v} 首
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
          <details>
            <summary>证据来源与排除情况</summary>
            <p>
              有批次候选 {s.batchSongs || 0} 首 · 复用验证记录{" "}
              {s.trialSongs || 0} 首 · 专辑快照 {s.albumGroups || 0}{" "}
              组。来源可能重叠。
            </p>
            <p>
              排除受保护或已有值 {s.excludedFields || 0} 项，其中整首跳过{" "}
              {s.protected || 0} 首 · 身份重复跳过 {s.duplicate || 0} 首 ·
              人工判错跳过 {s.rejected || 0} 首。
            </p>
            <p>
              未完全验证 {s.unknownFields || 0}{" "}
              项不计入缺项。资料版本变化导致旧批次候选失效 {s.stale || 0} 首。
            </p>
          </details>
        </>
      )}
    </details>
  );
}
