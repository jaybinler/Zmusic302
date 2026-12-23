import { useEffect, useState } from "react";
import { api, messages, size, when } from "./api";
import { Button, Panel, notify } from "./ui";

type Row = Record<string, string | number>;
type History = { id: number; kind: string; status: string; started: number }[];
type Filters = Record<string, string>;
const kinds: Filters = {
  probe: "对照调查",
  tags: "读取标签",
  full: "全量扫描",
  incremental: "增量扫描",
  companions: "伴随文件",
  search: "搜索回查",
};
const label = (v: string) => messages[v] || v;
function TaskSelect({
  history,
  id,
  select,
  empty,
}: {
  history: History;
  id: number;
  select: (n: number) => void;
  empty?: string;
}) {
  return (
    <select
      aria-label="任务范围"
      value={id}
      onChange={(e) => select(+e.target.value)}
    >
      {empty && <option value={0}>{empty}</option>}
      {history.map((t) => (
        <option value={t.id} key={t.id}>
          #{t.id} · {kinds[t.kind]} · {when(t.started)} · {t.status}
        </option>
      ))}
    </select>
  );
}
/** 导出完整筛选结果，仅生成本地文件。 */
export function Download({ query }: { query: Record<string, unknown> }) {
  async function save(ext: string) {
    const rows = await api<Row[]>("library", { ...query, action: "export" });
    if (!rows.length) {
      notify("无可导出记录");
      return;
    }
    const keys = Array.from(new Set(rows.flatMap((r) => Object.keys(r))));
    const encode = (s: unknown) =>
      '"' + String(s ?? "").replaceAll('"', '""') + '"';
    const text =
      ext === "json"
        ? JSON.stringify(rows, null, 2)
        : "\uFEFF" +
          [keys, ...rows.map((r) => keys.map((k) => r[k]))]
            .map((row) => row.map(encode).join(","))
            .join("\r\n");
    const href = URL.createObjectURL(
      new Blob([text], {
        type: ext === "json" ? "application/json" : "text/csv;charset=utf-8",
      }),
    );
    const a = document.createElement("a");
    a.download = "zmusic-" + query.name + "-" + Date.now() + "." + ext;
    a.href = href;
    a.click();
    setTimeout(() => URL.revokeObjectURL(href), 2000);
  }
  return (
    <>
      {["csv", "json"].map((x) => (
        <Button key={x} variant="outline" job={() => save(x)}>
          导出 {x.toUpperCase()}
        </Button>
      ))}
    </>
  );
}
function Pages({
  page,
  total,
  change,
  limit = 40,
}: {
  page: number;
  total: number;
  change: (n: number) => void;
  limit?: number;
}) {
  return (
    <div className="lib-bar">
      <Button
        variant="outline"
        disabled={!page}
        onClick={() => change(page - 1)}
      >
        上一页
      </Button>
      第 {page + 1} 页 · 共 {total} 条
      <Button
        variant="outline"
        disabled={(page + 1) * limit >= total}
        onClick={() => change(page + 1)}
      >
        下一页
      </Button>
    </div>
  );
}
type Issue = {
  retry_kind: string;
  retry_sidecars: boolean;
  total: number;
  count: number;
  rows: Row[];
  options: Record<string, unknown>;
  token: string;
  stats: Record<string, Record<string, number>>;
  hosts: {
    host: string;
    approved: boolean;
    tracks: number;
    failures: number;
    last: number;
  }[];
  recovery: {
    id: number;
    bytes: number;
    done: number;
    recovered: number;
    status: string;
  }[];
  summary?: [string, string, number][];
};
const headings: Filters = {
  stage: "阶段",
  reason: "原因",
  fmt: "格式",
  host: "域名",
};
/** 分区内按多个条件查看失败事件，重试前锁定命中的曲目集合。 */
export function Audit({
  scope,
  history,
  disabled,
  retry,
  initial,
}: {
  scope: string;
  history: History;
  disabled: boolean;
  retry: (id: number, filters: Filters) => Promise<void>;
  initial: number;
}) {
  const [tid, T] = useState(initial || history[0]?.id || 0),
    [filters, F] = useState<Filters>({}),
    [page, P] = useState(0),
    [stages, S] = useState(false),
    [data, D] = useState<Issue>(),
    [error, E] = useState(""),
    [tick, R] = useState(0);
  useEffect(() => {
    let live = true;
    D(undefined);
    E("");
    if (tid)
      api<Issue>("library", {
        action: stages ? "stages" : "issues",
        scope,
        tid,
        ...filters,
        page,
      })
        .then((d) => {
          if (live) D(d);
        })
        .catch((e) => {
          if (live) E(String(e));
        });
    return () => {
      live = false;
    };
  }, [scope, tid, filters, page, stages, tick]);
  function filter(key: string, value: string) {
    F({ ...filters, [key]: value });
    P(0);
  }
  const pendingHost = data?.hosts?.some(
    (h) => !h.approved && data.stats.host[h.host],
  );
  return (
    <Panel title="按任务排查">
      <div className="lib-bar">
        <TaskSelect
          history={history}
          id={tid}
          select={(n) => {
            T(n);
            P(0);
            F({});
          }}
        />
        <Button
          variant="outline"
          onClick={() => {
            D(undefined);
            S(!stages);
            P(0);
            F({});
          }}
        >
          {stages ? "返回失败记录" : "全部阶段"}
        </Button>
        <Button variant="outline" onClick={() => R(tick + 1)}>
          刷新明细
        </Button>
      </div>
      {!tid && "暂无历史任务"}
      {error}
      {data && (
        <>
          {stages ? (
            <details>
              <summary>阶段汇总</summary>
              {data.summary?.map(([s, v, n]) => (
                <p key={s + v}>
                  {s} · {v} · {n} 次
                </p>
              ))}
            </details>
          ) : (
            <>
              <p>
                原曲来源{" "}
                {data.options.local === undefined
                  ? "未知"
                  : data.options.local
                    ? "NAS"
                    : "115"}{" "}
                · 伴随文件{" "}
                {data.options.sidecars === undefined
                  ? "未知"
                  : data.options.sidecars
                    ? "开启"
                    : "关闭"}{" "}
                · 范围 {String(data.options.range || "未知")} · 上级任务{" "}
                {String(data.options.parent || "无记录")}
              </p>
              <details>
                <summary>运行参数（未保存的参数未知）</summary>
                <pre>{JSON.stringify(data.options, null, 2)}</pre>
              </details>
              {data.hosts.map((h) => (
                <div className="lib-task" key={h.host}>
                  <strong>{h.host}</strong> · {h.tracks} 首 · {h.failures} 次 ·{" "}
                  {when(h.last)}　
                  {h.approved ? (
                    "已批准"
                  ) : (
                    <a href="#hosts">前往 CDN 域名核验</a>
                  )}{" "}
                  <Button
                    variant="outline"
                    onClick={() => {
                      F({ host: h.host });
                      P(0);
                    }}
                  >
                    仅看此域名
                  </Button>
                </div>
              ))}
              <div className="lib-bar">
                {Object.entries(headings).map(([k, v]) => (
                  <select
                    key={k}
                    aria-label={v}
                    value={filters[k] || ""}
                    onChange={(e) => filter(k, e.target.value)}
                  >
                    <option value="">全部{v}</option>
                    {Object.entries(data.stats[k]).map(([val, n]) => (
                      <option key={val} value={val}>
                        {label(val)} · {n}
                      </option>
                    ))}
                  </select>
                ))}
                <Button
                  variant="ghost"
                  onClick={() => {
                    F({});
                    P(0);
                  }}
                >
                  清除筛选
                </Button>
              </div>
              <div className="lib-bar">
                <strong>
                  {data.total} 次失败 · {data.count} 首
                </strong>
                {!data.count && (
                  <span role="status">
                    没有匹配的失败曲目，请检查任务和筛选条件。
                  </span>
                )}
                {pendingHost && (
                  <span role="status">
                    匹配结果包含未批准的 CDN
                    主机，请先核验并保存授权，或调整筛选条件。
                  </span>
                )}
                <Button
                  disabled={disabled || !data.count || pendingHost}
                  job={async () => {
                    if (
                      confirm(
                        "重新授权并重试 " +
                          data.count +
                          " 首。执行" +
                          kinds[data.retry_kind] +
                          "，" +
                          (["tags", "probe"].includes(data.retry_kind)
                            ? "读取原曲"
                            : "不读取原曲") +
                          "，" +
                          (data.retry_sidecars
                            ? "读取伴随文件"
                            : "不读取伴随文件") +
                          "。继续？",
                      )
                    )
                      await retry(tid, { ...filters, token: data.token });
                  }}
                >
                  重试全部匹配曲目
                </Button>
                <span>筛选后的失败记录</span>
                <Download query={{ scope, tid, ...filters, name: "issues" }} />
                <span>本任务全部曲目（忽略筛选）</span>
                <Download query={{ scope, tid, name: "task" }} />
              </div>
              {data.recovery.map((t) => (
                <p key={t.id}>
                  重试 #{t.id} · {t.status} · 恢复 {t.recovered} / 已处理{" "}
                  {t.done} · {size(t.bytes)}
                </p>
              ))}
            </>
          )}
          <div className="lib-scroll">
            <table>
              <thead>
                <tr>
                  {[
                    "曲目 ID",
                    "阶段",
                    "状态",
                    "原因",
                    "格式",
                    "域名",
                    "时间",
                  ].map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.rows.map((r, i) => (
                  <tr key={i}>
                    <td>{r.sid}</td>
                    <td>{r.stage}</td>
                    <td>{r.status}</td>
                    <td>{label(String(r.reason)) || "—"}</td>
                    <td>{r.fmt}</td>
                    <td>{r.host || "—"}</td>
                    <td>{r.stamp ? when(+r.stamp) : "未知"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pages page={page} total={data.total} change={P} />
        </>
      )}
    </Panel>
  );
}
type Diff = { total: number; stats: Record<string, number>; rows: Row[] };
/** 原始值与标准化值并列显示，保留冲突判定的上下文。 */
export function Differences({
  scope,
  history,
  fields,
}: {
  scope: string;
  history: History;
  fields: Filters;
}) {
  const [source, A] = useState("原曲"),
    [target, B] = useState("getSong"),
    [missing, M] = useState(""),
    [reason, C] = useState(""),
    [tid, T] = useState(0),
    [page, P] = useState(0),
    [data, D] = useState<Diff>();
  const query = { scope, source, target, missing, reason, tid };
  useEffect(() => {
    let active = true;
    D(undefined);
    api<Diff>("library", { ...query, action: "differences", page })
      .then((d) => {
        if (active) D(d);
      })
      .catch((e) => {
        if (active) notify(String(e));
      });
    return () => {
      active = false;
    };
  }, [scope, source, target, missing, reason, tid, page]);
  return (
    <Panel title="字段冲突复核">
      <div className="lib-bar">
        <TaskSelect
          history={history}
          id={tid}
          select={(n) => {
            T(n);
            P(0);
          }}
          empty="当前分区全库"
        />
        {[
          [source, A, ["原曲", "search3", "网关搜索", "网关详情"]],
          [target, B, ["getSong", "search3"]],
        ].map(([value, set, list], i) => (
          <select
            aria-label={i ? "目标来源" : "比较来源"}
            key={i}
            value={value as string}
            onChange={(e) => {
              (set as typeof A)(e.target.value);
              P(0);
            }}
          >
            {(list as string[]).map((k) => (
              <option key={k}>{k}</option>
            ))}
          </select>
        ))}
        <select
          aria-label="复核字段"
          value={missing}
          onChange={(e) => {
            M(e.target.value);
            P(0);
          }}
        >
          <option value="">全部可比较字段</option>
          {Object.entries(fields)
            .filter(([k]) => !["albumId", "coverArt", "lyrics"].includes(k))
            .map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
        </select>
        <select
          aria-label="差异类型"
          value={reason}
          onChange={(e) => {
            C(e.target.value);
            P(0);
          }}
        >
          <option value="">全部类别</option>
          {[
            "完全一致",
            "双方缺失",
            "候选侧缺失",
            "编码还原一致",
            "待核实候选",
            "标准化后一致",
            "可接受差异",
            "可补全",
            "疑似错误",
            "版本冲突",
            "需要人工复核",
            "未验证",
          ].map((k) => (
            <option key={k} value={k}>
              {k} · {data?.stats[k] || 0}
            </option>
          ))}
        </select>
        <Download query={{ ...query, name: "differences" }} />
      </div>
      <p>比较值仅用于复核。时长按秒比较，采用 1 秒容差。不会写回曲目。</p>
      {data && (
        <>
          <div className="lib-scroll">
            <table>
              <thead>
                <tr>
                  {[
                    "曲目 ID",
                    "字段",
                    source,
                    target,
                    "比较值",
                    "类型",
                    "依据",
                  ].map((x, i) => (
                    <th key={i}>{x}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.rows.map((r, i) => (
                  <tr key={i}>
                    <td>{r.sid}</td>
                    <td>{fields[r.field]}</td>
                    <td>{r.left ?? "—"}</td>
                    <td>{r.right ?? "—"}</td>
                    <td>
                      {r.a} / {r.b}
                    </td>
                    <td>{r.label}</td>
                    <td>{r.rule}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pages page={page} change={P} total={data.total} />
        </>
      )}
    </Panel>
  );
}
/** 预览历史快照占用，执行必须再次确认并由服务端验证范围。 */
export function Cleanup({
  scope,
  history,
  disabled,
  refresh,
}: {
  scope: string;
  history: History;
  disabled: boolean;
  refresh: () => Promise<void>;
}) {
  const [tid, T] = useState(0),
    [only, Only] = useState(false),
    [date, V] = useState(""),
    [info, D] = useState<{
      ids: number[];
      duplicates: number;
      protected: { id: number; reason: string }[];
      bytes: number;
      token: string;
    }>();
  const query = {
    scope,
    tid,
    duplicates_only: only,
    before: date
      ? Math.floor(new Date(date + "T00:00:00").getTime() / 1000)
      : 0,
  };
  return (
    <Panel title="历史快照清理">
      <p>
        按任务或本地日期筛选。保护待续扫任务、运行中任务及仍被重试记录引用的任务。清理将删除选中任务的全部历史快照，保留当前资料和人工决定。
      </p>
      <div className="lib-bar">
        <TaskSelect
          history={history}
          select={(n) => {
            T(n);
            Only(false);
            D(undefined);
          }}
          id={tid}
          empty="按日期选择"
        />
        <label>
          <input
            type="checkbox"
            checked={only}
            disabled={!!tid}
            onChange={(e) => {
              Only(e.target.checked);
              D(undefined);
            }}
          />
          仅清理完全重复的旧任务（按日期，保留最新一份）
        </label>
        <input
          aria-label="清理此日期前"
          type="date"
          value={date}
          onChange={(e) => {
            V(e.target.value);
            D(undefined);
          }}
        />
        <Button
          disabled={disabled || (!tid && !date)}
          job={async () =>
            D(await api("library", { ...query, action: "estimate" }))
          }
        >
          预览清理
        </Button>
      </div>
      {info && (
        <>
          <p>
            任务 {info.ids.map((n) => "#" + n).join("、") || "无"} · 重复快照{" "}
            {info.duplicates} 条 · 预计可移除数据 {size(info.bytes)}
            ，实际文件大小以压缩后为准。
          </p>
          {!!info.protected.length && (
            <details>
              <summary>受保护任务 · {info.protected.length}</summary>
              {info.protected.map((r) => (
                <p key={r.id}>
                  #{r.id} · {r.reason}
                </p>
              ))}
            </details>
          )}
          <Button
            variant="danger"
            disabled={!info.ids.length || disabled}
            job={async () => {
              if (
                !confirm(
                  "确认备份后移除以上 " +
                    info.ids.length +
                    " 个任务及全部关联明细？",
                )
              )
                return;
              const r = await api("library", {
                ...query,
                action: "cleanup",
                token: info.token,
              });
              notify("清理完成，备份 " + r.backup);
              D(undefined);
              await refresh();
            }}
          >
            备份并清理
          </Button>
        </>
      )}
    </Panel>
  );
}
