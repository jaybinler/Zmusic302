import { useEffect, useState, useRef } from "react";
import { api } from "./api";
import { Button } from "./ui";
import { keys } from "./online";

type Counts = Record<string, number>;
type Summary = {
  fields: Record<string, Counts>;
  outcomes: Counts;
  reasons: Counts;
};
type Preview = Summary & {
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
              <th>{forecast ? "离线可采纳" : "自动写入"}</th>
              {forecast ? (
                <>
                  <th>仍需复核</th>
                  <th>无可用值</th>
                </>
              ) : (
                <th>未自动写入</th>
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
          <summary>原因分布 · 每首可能有多个原因</summary>
          {Object.entries(data.reasons)
            .sort((a, b) => b[1] - a[1])
            .map(([reason, n]) => (
              <p key={reason}>
                {reason} · {n} 首
              </p>
            ))}
        </details>
      )}
    </>
  );
}

/** 对已有批次预览或提交重评。只有显式开启补取后，执行阶段才会访问平台。 */
export function Replay({
  scope,
  batch,
  count,
  fields,
  name,
  onStart,
  ids,
  clear,
}: {
  scope: string;
  batch: number;
  count: number;
  fields: Labels;
  name: (id: string) => string;
  onStart: (id: number) => void;
  ids: string[];
  clear: () => void;
}) {
  const [report, setReport] = useState<Summary>(),
    [preview, setPreview] = useState<Preview>(),
    [resources, setResources] = useState(false),
    [targets, setTargets] = useState<string[]>([...keys]),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const fingerprint = JSON.stringify([
    batch,
    scope,
    count,
    ids,
    targets,
    resources,
  ]);
  useEffect(() => {
    seq.current++;
    setPreview(undefined);
  }, [fingerprint]);
  useEffect(() => {
    let live = true;
    api<Summary>("batch", { scope, batch, action: "report" })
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
  const args = { scope, batch, ids, fields: targets, resources };
  const apply = async () => {
    if (
      !preview ||
      !confirm(
        "将对 " +
          preview.pending +
          " 首曲目执行高置信度补缺。" +
          (resources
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
            查看本批次写入统计 · 全部补全 {report.outcomes["全部补全"] || 0} ·
            部分补全 {report.outcomes["部分补全"] || 0} · 未补全{" "}
            {report.outcomes["未补全"] || 0}
          </summary>
          <p>
            按本批次目标字段和自动写入记录统计，不含后续人工操作或回退。没有目标字段的记录不计入。
          </p>
          <Numbers data={report} labels={fields} />
        </details>
      )}
      {count > 0 && (
        <>
          <h3>重评已有候选</h3>
          <p>
            来源批次 #{batch} ·{" "}
            {ids.length ? "已勾选 " + ids.length : "全部待复核 " + count}{" "}
            首。仅处理仍缺失且未受保护的字段。下方列表筛选不改变范围，可勾选曲目缩小范围。
          </p>
          <div className="lib-bar">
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
              disabled={busy || !targets.length}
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
                可处理 {preview.pending} 首 · 预计按标识补取 {preview.lookups}{" "}
                首
              </strong>
              {Object.entries(preview.skipped).map(([k, n]) => (
                <p key={k}>
                  跳过 {n} 首 · {k}
                </p>
              ))}
              <p>
                以下预估仅使用已存候选。旧版未缓存待复核封面和国内来源歌词正文。补取仅在执行时进行，每首最多选一个已启用的国内来源，不重新搜索。
              </p>
              <Numbers data={preview} labels={fields} forecast />
              {!!preview.samples.length && (
                <details>
                  <summary>核对拟写入值与来源 · 最多展示前 30 首</summary>
                  {preview.samples.map((s) => (
                    <div key={s.sid} className="lib-task">
                      <strong>
                        {s.title} · {s.sid}
                      </strong>
                      {s.values.map((v) => (
                        <p key={v.field}>
                          {fields[v.field]} · {v.value} · {name(v.source)}
                        </p>
                      ))}
                    </div>
                  ))}
                </details>
              )}
              <Button disabled={busy || !preview.pending} job={apply}>
                {resources ? "重评并按需补取" : "离线重评并自动采纳"}
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
