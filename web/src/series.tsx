import { useState } from "react";
import { api } from "./api";
import { Button } from "./ui";

type Counts = Record<string, number>;
export type Totals = {
  root: number;
  batches: number[];
  counts: Counts;
  fields: Record<string, Counts>;
  routes: Counts;
  sources: Counts;
  calls: Counts;
};
type Group = {
  token: string;
  album: string;
  release: string;
  source: string;
  tracks: {
    sid: string;
    title: string;
    current: string;
    values: Record<string, string>;
  }[];
};
type Page = { groups: Group[]; total: number; songs: number };
function auto(c: Counts) {
  return (c.online || 0) + (c.local || 0);
}
function ratio(c: Counts) {
  return c.target
    ? auto(c) +
        " / " +
        c.target +
        "（" +
        ((100 * auto(c)) / c.target).toFixed(1) +
        "%）"
    : "暂无目标";
}
function toggle(a: string[], v: string) {
  return a.includes(v) ? a.filter((k) => k !== v) : [...a, v];
}
type Props = {
  scope: string;
  batch: number;
  fields: Record<string, string>;
  name: (id: string) => string;
  onStart: (id: number) => void;
};
function Choice({
  group: g,
  scope,
  batch,
  fields,
  name,
  onStart,
}: Props & { group: Group }) {
  const keys = [...new Set(g.tracks.flatMap((t) => Object.keys(t.values)))];
  const [selected, set] = useState<string[]>([]),
    [ids, pick] = useState<string[]>([]);
  const n = g.tracks.reduce(
    (sum, t) =>
      sum +
      (ids.includes(t.sid) ? selected.filter((k) => k in t.values).length : 0),
    0,
  );
  return (
    <details>
      <summary>
        {g.album} · {name(g.source)} · 发行编号 {g.release} · {g.tracks.length}{" "}
        首
      </summary>
      <div className="lib-bar">
        {keys.map((k) => (
          <label key={k}>
            <input
              type="checkbox"
              checked={selected.includes(k)}
              onChange={() => set(toggle(selected, k))}
            />{" "}
            {fields[k]}
          </label>
        ))}
      </div>
      <label>
        <input
          type="checkbox"
          checked={ids.length === g.tracks.length}
          onChange={(e) =>
            pick(e.target.checked ? g.tracks.map((t) => t.sid) : [])
          }
        />{" "}
        全选曲目
      </label>
      {g.tracks.map((t) => (
        <p key={t.sid}>
          <label>
            <input
              type="checkbox"
              checked={ids.includes(t.sid)}
              onChange={() => pick(toggle(ids, t.sid))}
            />{" "}
            {t.title} · 当前专辑 {t.current || "缺失"}
          </label>
          <br />
          {Object.entries(t.values).map(([k, v]) => (
            <span
              key={k}
              style={{
                opacity: ids.includes(t.sid) && selected.includes(k) ? 1 : 0.65,
              }}
            >
              {fields[k]} 缺失 → {v}　
            </span>
          ))}
        </p>
      ))}
      <Button
        variant="ghost"
        onClick={() => {
          set([]);
          pick([]);
        }}
      >
        保留原值
      </Button>
      <Button
        disabled={!n}
        job={async () => {
          if (confirm("确认人工采纳 " + n + " 项？将生成可单独回退的批次。")) {
            const r = await api("batch", {
              scope,
              batch,
              action: "group_apply",
              token: g.token,
              fields: selected,
              ids,
            });
            onStart(r.batch);
          }
        }}
      >
        确认采纳 {n} 项
      </Button>
    </details>
  );
}
/** 展示固定分母的累计进度，人工复核按需加载。 */
export function Series(props: Props & { data: Totals }) {
  const [custom, choose] = useState<Totals>(),
    [error, fail] = useState(""),
    [loading, busy] = useState(false);
  const { scope, batch, fields, name } = props,
    d = custom || props.data,
    c = d.counts;
  const [result, show] = useState<Page>(),
    [page, at] = useState(0);
  async function load(p: number) {
    const r = await api<Page>("batch", {
      scope,
      batch,
      action: "groups",
      page: p,
    });
    show(r);
    at(p);
  }
  return (
    <>
      <details>
        <summary>
          累计自动补全 · {ratio(c)} · 起始批次 #{d.root}
        </summary>
        <p>
          <label>
            统计起始批次{" "}
            <select
              value={d.root}
              disabled={loading}
              onChange={async (e) => {
                const baseline = Number(e.target.value);
                busy(true);
                fail("");
                try {
                  choose(
                    await api<Totals>("batch", {
                      scope,
                      batch,
                      action: "series",
                      baseline,
                    }),
                  );
                } catch (err) {
                  fail(String(err));
                } finally {
                  busy(false);
                }
              }}
            >
              {d.batches.map((id) => (
                <option key={id} value={id}>
                  #{id}
                </option>
              ))}
            </select>
          </label>
          {error && <span role="alert">{error}</span>}　关联批次{" "}
          {d.batches.map((b) => "#" + b).join("、")} · 原始有效目标{" "}
          {c.songs || 0} 首 · 全部自动补全 {c.complete || 0} 首 · 至少补一项{" "}
          {c.touched || 0} 首
        </p>
        <p>
          仅统计当前生效的写入。在线 {c.online || 0} 项 · 本库复用{" "}
          {c.local || 0} 项 · 人工 {c.manual || 0} 项 · 其他已有{" "}
          {c.external || 0} 项 · 缺失 {c.missing || 0} 项 · 无法核实{" "}
          {c.unknown || 0} 项
        </p>
        {Object.entries(d.fields).map(([k, v]) => (
          <p key={k}>
            {fields[k] || k}　{ratio(v)} · 缺失 {v.missing || 0}
          </p>
        ))}
        <p>
          全部关联批次当前待办　
          {Object.entries(d.routes)
            .map(([k, v]) => k + " " + v + " 首")
            .join(" · ")}
        </p>
        <p>
          生效写入来源　
          {Object.entries(d.sources)
            .map(
              ([k, v]) =>
                (k === "library" ? "本库" : name(k)) + " " + v + " 项",
            )
            .join(" · ")}
        </p>
        <a
          download={"fill-series-" + d.root + ".json"}
          href={
            "data:application/json;charset=utf-8," +
            encodeURIComponent(JSON.stringify(d, null, 2))
          }
        >
          导出累计脱敏统计 JSON
        </a>
      </details>
      {!!Object.keys(d.routes).length && (
        <Button variant="ghost" job={() => load(0)}>
          按专辑集中复核
        </Button>
      )}
      {result && (
        <div>
          <p>
            关联批次可集中确认 {result.total} 组 · 涉及 {result.songs}{" "}
            首。只采纳勾选曲目的勾选字段，其余保持原样。
          </p>
          {result.groups.map((g) => (
            <Choice key={g.token} {...props} group={g} />
          ))}
          {page > 0 && <Button job={() => load(page - 1)}>上一组专辑</Button>}
          {(page + 1) * 10 < result.total && (
            <Button job={() => load(page + 1)}>下一组专辑</Button>
          )}
        </div>
      )}
    </>
  );
}
