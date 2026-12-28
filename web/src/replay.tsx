import { Completeness, type Coverage } from "./completeness";
import { BatchAnalysis, type Metrics } from "./batch-analysis";
import { displayNote } from "./api";
import { useEffect, useState, useRef } from "react";
import { api } from "./api";
import { Button } from "./ui";
import { keys } from "./online";

import { Series, type Totals } from "./series";
type Counts = Record<string, number>;
type Summary = {
  manual?: boolean;
  fields: Record<string, Counts>;
  outcomes: Counts;
  reasons: Counts;
};
type Report = Summary &
  Metrics & {
    completeness?: Coverage;
    diagnostics: {
      legacy: number;
      scheduled: number;
      fieldReasons: Record<string, Counts>;
      sourceErrors: Record<string, Counts>;
      sourceCalls: Counts;
    };
    activity: Counts;
    routes: Counts;
    effective: Summary;
    sources: Counts;
    evidence: Counts;
    samples: {
      title: string;
      values: { field: string; source: string; value: string }[];
    }[];
  };
/** 仅影响自动补缺的证据要求，始终保留版本与锁定检查。 */
export function Mode({
  value,
  set,
}: {
  value: string;
  set: (mode: string) => void;
}) {
  return (
    <label>
      补全策略{" "}
      <select value={value} onChange={(e) => set(e.target.value)}>
        <option value="strict">严格　跨平台核对碟轨</option>
        <option value="smart">智能　按字段判断</option>
        <option value="relaxed">宽松　可缺时长证据</option>
      </select>
    </label>
  );
}
const errors: CountsLabel = {
  source_rate: "请求限流",
  source_unavailable: "服务暂不可用",
  source_cooling: "暂时退避",
  source_restricted: "访问受限",
  timeout: "超时",
  upstream_error: "上游异常",
  worker_failed: "子进程异常",
  invalid_cover: "封面无效",
  cover_limit: "封面超限",
  lyric_mismatch: "歌词不匹配",
  source_disabled: "来源停用",
  not_found: "无详情",
  other: "其他异常",
  selection_changed: "记录已变化",
  source_credentials: "授权异常",
};
type CountsLabel = Record<string, string>;
function Diagnosis({
  scope,
  jobs,
  batch,
  data,
  labels,
  name,
}: {
  scope: string;
  jobs: number[];
  batch: number;
  data: Report;
  labels: Labels;
  name: (s: string) => string;
}) {
  const { effective, activity, routes, sources, evidence } = data;
  const entries = Object.values(effective.fields);
  const rate = (a: number, b: number) =>
    b ? ((100 * a) / b).toFixed(1) + "%" : "暂无数据";
  const d = data.diagnostics;
  const detail = (values: Counts) =>
    Object.entries(values)
      .sort((a, b) => b[1] - a[1])
      .map(([k, n]) => (errors[k] || displayNote(k)) + " " + n + " 首")
      .join("　");
  return (
    <>
      <h4>本批曲目当前资料（含跳过项）</h4>
      <p>
        批次字段策略　{data.policy.name}　完整率按该批次的规则和当前曲库计算。
      </p>
      <Completeness data={data.completeness} labels={labels} />
      <h4>有效目标　排除跳过项</h4>
      <p>
        至少写入一项{" "}
        {rate(
          (effective.outcomes["全部补全"] || 0) +
            (effective.outcomes["部分补全"] || 0),
          Object.values(effective.outcomes).reduce((a, b) => a + b, 0),
        )}{" "}
        {"　"}字段写入率{" "}
        {rate(
          entries.reduce((n, v) => n + (v["采纳"] || 0), 0),
          entries.reduce((n, v) => n + v["目标"], 0),
        )}
      </p>
      <p>
        {Object.entries(activity)
          .map(([k, n]) => k + " " + n + (k === "请求次数" ? " 次" : " 首"))
          .join("　")}
      </p>
      <p>
        当前状态{"　"}
        {Object.entries(routes)
          .map(([k, n]) => k + " " + n)
          .join("　")}
      </p>
      <p>
        有候选的歌曲{"　"}
        {Object.entries(sources)
          .map(([k, n]) => name(k) + " " + n)
          .join("　") || "无"}
      </p>
      <p>
        存有候选值的歌曲（不含未缓存正文）{"　"}
        {Object.entries(evidence)
          .map(([k, n]) => labels[k] + " " + n)
          .join("　") || "无"}
      </p>
      {!!d.scheduled && (
        <p>
          已安排自动重试 {d.scheduled} 首。批次完成 5
          分钟后且冷却结束时仅向相关来源再查一次，结果单独记录。
        </p>
      )}
      <details>
        <summary>字段未写入原因与来源异常</summary>
        {!!d.legacy && (
          <p>
            旧记录 {d.legacy}{" "}
            首，仅提取已保存的平台错误，缺失的逐字段原因无法还原。
          </p>
        )}
        {Object.entries(d.fieldReasons).map(([k, v]) => (
          <p key={k}>
            <strong>{labels[k]}</strong>　{detail(v)}
          </p>
        ))}
        {Array.from(
          new Set([
            ...Object.keys(d.sourceCalls),
            ...Object.keys(d.sourceErrors),
          ]),
        ).map((k) => (
          <p key={k}>
            <strong>{name(k)}</strong>　{d.sourceCalls[k] ?? 0} 次已记录调用
            {"　"}
            {detail(d.sourceErrors[k] || {}) || "无已记录异常"}
          </p>
        ))}
        {!d.legacy &&
          !Object.keys(d.fieldReasons).length &&
          !Object.keys(d.sourceErrors).length && (
            <p>无未写入原因或来源异常记录</p>
          )}
      </details>
      <BatchAnalysis
        scope={scope}
        batch={batch}
        jobs={jobs}
        data={data}
        labels={labels}
        name={name}
      />
      {!!data.samples.length && (
        <details>
          <summary>抽查已写入记录　前 30 首</summary>
          {data.samples.map((s, i) => (
            <p key={i}>
              {s.title}
              {"　"}
              {s.values
                .map(
                  (v) =>
                    labels[v.field] +
                    " " +
                    v.value +
                    "（" +
                    name(v.source) +
                    "）",
                )
                .join("、")}
            </p>
          ))}
        </details>
      )}
    </>
  );
}
type Preview = Summary & {
  policy: { name: string };
  ignoredOnly?: number;
  optionalOnly?: number;
  before: Counts;
  forecast: Counts;
  pending: number;
  lookups: number;
  token: string;
  skipped: Counts;
  samples: {
    title: string;
    sid: string;
    values: { field: string; source: string; value: string }[];
  }[];
};
type Labels = Record<string, string>;

function Numbers({
  data,
  labels,
  forecast = false,
}: {
  data: Summary;
  labels: Labels;
  forecast?: boolean;
}) {
  return (
    <>
      <div className="lib-bar">
        {["全部补全", "部分补全", "未补全"].map((k) => (
          <strong key={k}>
            {k} {data.outcomes[k] || 0} 首
          </strong>
        ))}
      </div>
      <div className="lib-scroll">
        <table>
          <thead>
            <tr>
              <th>字段</th>
              <th>目标</th>
              <th>
                {forecast
                  ? "离线可采纳"
                  : data.manual
                    ? "人工采纳"
                    : "自动写入"}
              </th>
              {forecast ? (
                <>
                  <th>仍有疑问</th>
                  <th>无可用值</th>
                </>
              ) : (
                <th>{data.manual ? "未采纳" : "未自动写入"}</th>
              )}
            </tr>
          </thead>
          <tbody>
            {Object.entries(data.fields).map(([k, v]) => (
              <tr key={k}>
                <td>{labels[k]}</td>
                <td>{v["目标"]}</td>
                <td>{v["采纳"] || 0}</td>
                {forecast ? (
                  <>
                    <td>{v["复核"] || 0}</td>
                    <td>{v["无值"] || 0}</td>
                  </>
                ) : (
                  <td>{v["目标"] - (v["采纳"] || 0)}</td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {Object.keys(data.reasons).length > 0 && (
        <details>
          <summary>原因分布　每首可能有多个原因</summary>
          {Object.entries(data.reasons)
            .sort((a, b) => b[1] - a[1])
            .map(([reason, n]) => (
              <p key={reason}>
                {displayNote(reason)}　{n} 首
              </p>
            ))}
        </details>
      )}
    </>
  );
}

/** 对已有批次预览或提交重评。只有显式开启补取后，执行阶段才会访问平台。 */
export function Replay({
  jobs,
  scope,
  batch,
  count,
  fields,
  name,
  onStart,
  ids,
  clear,
}: {
  jobs: number[];
  scope: string;
  batch: number;
  count: number;
  fields: Labels;
  name: (id: string) => string;
  onStart: (id: number) => void;
  ids: string[];
  clear: () => void;
}) {
  const [series, totals] = useState<Totals>(),
    [joint, link] = useState(false),
    [album, allow] = useState(false),
    [report, setReport] = useState<Report>(),
    [preview, setPreview] = useState<Preview>(),
    [mode, setMode] = useState("smart"),
    [search, setSearch] = useState(false),
    [resources, setResources] = useState(false),
    [targets, setTargets] = useState<string[]>([...keys]),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const fingerprint = JSON.stringify([
    batch,
    scope,
    count,
    joint,
    album,
    ids,
    targets,
    resources,
    mode,
    search,
  ]);
  useEffect(() => {
    seq.current++;
    setPreview(undefined);
  }, [fingerprint]);
  useEffect(() => {
    let live = true;
    api<Totals>("batch", { scope, batch, action: "series" })
      .then((r) => {
        if (live) totals(r);
      })
      .catch((e) => {
        if (live) setError(String(e));
      });
    api<Report>("batch", { scope, batch, action: "report" })
      .then((r) => {
        if (live) setReport(r);
      })
      .catch((e) => {
        if (live) setError(String(e));
      });
    return () => {
      live = false;
    };
  }, [batch, scope, count]);
  const linked = joint && !ids.length;
  const total = series
    ? Object.values(series.routes).reduce((a, b) => a + b, 0)
    : 0;
  const args = {
    scope,
    batch,
    ids,
    joint: linked,
    album_search: search && album && mode !== "strict",
    fields: targets,
    resources,
    mode,
    search,
  };
  const apply = async () => {
    if (
      !preview ||
      !confirm(
        "将对 " +
          preview.pending +
          " 首曲目执行高置信度补缺。" +
          (search
            ? "未解决项将向已启用的原来源发送曲名和歌手。" +
              (args.album_search ? "同时发送专辑名。" : "")
            : resources
              ? "最多为 " + preview.lookups + " 首按标识补取详情。"
              : "全程离线。") +
          "修改单独记录，可按新批次回退。",
      )
    )
      return;
    setBusy(true);
    try {
      const r = await api("batch", {
        action: "rescore_start",
        ...args,
        token: preview.token,
      });
      onStart(r.batch);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="lib-task">
      {error && <p role="alert">{error}</p>}
      {report && (
        <details>
          <summary>
            查看本批次写入统计　全部补全 {report.outcomes["全部补全"] || 0}
            {"　"}
            部分补全 {report.outcomes["部分补全"] || 0}　未补全{" "}
            {report.outcomes["未补全"] || 0}
          </summary>
          <p>
            按本批次目标字段和{report.manual ? "人工采纳" : "自动写入"}
            记录统计，不含后续人工操作或回退。没有目标字段的记录不计入。
          </p>
          <Diagnosis
            scope={scope}
            jobs={jobs}
            batch={batch}
            data={report}
            labels={fields}
            name={name}
          />
          <Numbers data={report} labels={fields} />
        </details>
      )}
      {series && (
        <Series {...{ data: series, batch, scope, fields, name, onStart }} />
      )}
      {(count > 0 || total > 0) && (
        <>
          <h3>重评已有候选</h3>
          <p>
            保留联网选项关闭即可离线重新分类。只处理未决记录，可靠候选会写入新批次。按当前资料库的字段策略重新分类，可回退子批次恢复原待办。
          </p>
          {series && series.batches.length > 1 && (
            <label>
              <input
                type="checkbox"
                checked={linked}
                disabled={busy || !!ids.length}
                onChange={(e) => link(e.target.checked)}
              />{" "}
              联合重评关联批次（去重后 {total} 首，勾选曲目时仅处理本批）
            </label>
          )}
          <p>
            来源批次 #{batch}
            {"　"}
            {ids.length
              ? "已勾选 " + ids.length
              : "全部未决 " + (linked ? total : count)}{" "}
            首。仅处理仍缺失且未受保护的字段。下方列表筛选不改变范围，可勾选曲目缩小范围。
          </p>
          <div className="lib-bar">
            <Mode value={mode} set={setMode} />
            <label>
              <input
                type="checkbox"
                checked={search}
                disabled={busy}
                onChange={(e) => setSearch(e.target.checked)}
              />{" "}
              允许联网补查未解决项（发送曲名和歌手，临时失败最多自动重试一轮）
            </label>
          </div>
          <div className="lib-bar">
            {search && mode !== "strict" && (
              <label>
                <input
                  type="checkbox"
                  checked={album}
                  disabled={busy}
                  onChange={(e) => allow(e.target.checked)}
                />{" "}
                允许向已启用的网易云和 QQ 音乐发送专辑名核对曲目
              </label>
            )}
            {keys.map((k) => (
              <label key={k}>
                <input
                  type="checkbox"
                  aria-label={"重评" + fields[k]}
                  disabled={busy}
                  checked={targets.includes(k)}
                  onChange={() =>
                    setTargets(
                      targets.includes(k)
                        ? targets.filter((x) => x !== k)
                        : [...targets, k],
                    )
                  }
                />{" "}
                {fields[k]}
              </label>
            ))}
          </div>
          <div className="lib-bar">
            <label>
              <input
                type="checkbox"
                disabled={
                  busy ||
                  (!targets.includes("coverArt") && !targets.includes("lyrics"))
                }
                checked={resources}
                onChange={(e) => setResources(e.target.checked)}
              />{" "}
              允许按已有标识补取封面和歌词
            </label>
            {ids.length > 0 && (
              <Button disabled={busy} variant="ghost" onClick={clear}>
                清空重评勾选
              </Button>
            )}
            <Button
              disabled={busy || !targets.length || !(linked ? total : count)}
              job={async () => {
                const id = ++seq.current;
                setBusy(true);
                setPreview(undefined);
                try {
                  const p = await api<Preview>("batch", {
                    action: "rescore_preview",
                    ...args,
                  });
                  if (id === seq.current) setPreview(p);
                } finally {
                  setBusy(false);
                }
              }}
            >
              离线预览重评
            </Button>
          </div>
          {preview && (
            <div>
              <strong>
                可处理 {preview.pending} 首{"　"}
                {search ? "预计联网补查" : "预计按标识补取"} {preview.lookups}{" "}
                首
              </strong>
              {Object.entries(preview.skipped).map(([k, n]) => (
                <p key={k}>
                  跳过 {n} 首　{k}
                </p>
              ))}
              <p>
                以下预估仅使用已存候选。旧版未缓存待复核封面和国内来源歌词正文。
                {!search && !resources
                  ? "执行时不联网。"
                  : search
                    ? "执行时仅对未解决项重新搜索。"
                    : "按标识补取仅在执行时进行，每首最多选一个已启用的国内来源，不重新搜索。"}
              </p>
              <p>
                当前策略　{preview.policy.name}
                <br />
                重评前　
                {Object.entries(preview.before || {})
                  .map(([k, n]) => k + " " + n + " 首")
                  .join("　")}
                <br />
                预计离线结果{"　"}
                {Object.entries(preview.forecast)
                  .map(([k, n]) => k + " " + n + " 首")
                  .join("　")}
              </p>
              {!!preview.ignoredOnly && (
                <p>
                  其中 {preview.ignoredOnly} 首仅余忽略字段，结束待办且不写入。
                </p>
              )}
              {!!preview.optionalOnly && (
                <p>
                  其中 {preview.optionalOnly}{" "}
                  首只剩可选字段，按成功结束。未写入的字段不算作已采纳。
                </p>
              )}
              <Numbers data={preview} labels={fields} forecast />
              {!!preview.samples.length && (
                <details>
                  <summary>核对拟写入值与来源　最多展示前 30 首</summary>
                  {preview.samples.map((s) => (
                    <div key={s.sid} className="lib-task">
                      <strong>
                        {s.title}　{s.sid}
                      </strong>
                      {s.values.map((v) => (
                        <p key={v.field}>
                          {fields[v.field]}　{v.value}　{name(v.source)}
                        </p>
                      ))}
                    </div>
                  ))}
                </details>
              )}
              <Button disabled={busy || !preview.pending} job={apply}>
                {search
                  ? "重评并联网补查"
                  : resources
                    ? "重评并按需补取"
                    : "离线重评并自动采纳"}
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
