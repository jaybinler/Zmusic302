import { useEffect, useState } from "react";
import { api } from "./api";
import { Panel, Button, notify } from "./ui";
import { Download } from "./audit";

type Row = {
  sid: string;
  title?: string;
  artist?: string;
  album?: string;
  field?: string;
  left?: string;
  right?: string;
  candidate?: string;
  effective?: string;
  key?: string;
  confidence?: string;
  decision?: string;
  detail?: string;
  rule?: string;
  label?: string;
  reason?: string;
  evidence?: string;
  delta?: string;
  fmt?: string;
  format?: string;
  probe?: string;
  protected?: boolean;
  change?: string;
  previous?: string;
  previousRule?: string;
};
type Result = {
  baseline: string;
  changes: Record<string, number>;
  durations: Record<string, number>;
  totals: Record<string, number>;
  songs: Record<string, number>;
  stats: Record<string, number>;
  categories: Record<string, { fields: number; tracks: number }>;
  rows: Row[];
  total: number;
  token: string;
  version: string;
  active: boolean;
  run?: number;
  changed: boolean;
};
const sections = [
  "修正候选",
  "规则对比",
  "可批量确认",
  "已确认候选",
  "需取样",
  "编码还原",
  "格式一致",
  "时长容差",
  "待复核",
  "全部字段",
  "搜索未命中",
  "搜索异常",
  "搜索回查结果",
  "搜索轨号待核实",
  "原曲未验证",
  "无标签",
  "时长未验证",
  "补全需求",
  "原始缺失",
  "内部可靠候选",
  "待核实",
  "仍需在线补全",
  "在线已补全",
  "未完全验证",
];

/** 离线比较仅加载当前分区，变更需携带服务端预览版本。 */
export function Corrections({
  openOnline,
  scope,
  fields,
  busy,
  sample,
}: {
  openOnline: (sid: string) => void;
  sample: (songs: string[]) => void;
  scope: string;
  fields: Record<string, string>;
  busy: boolean;
}) {
  const [selected, setSelected] = useState<string[]>([]);
  const [stage, S] = useState("修正候选"),
    [page, P] = useState(0),
    [missing, F] = useState("");
  const [tick, R] = useState(0),
    [data, D] = useState<Result>(),
    [error, E] = useState("");
  useEffect(() => {
    let live = true;
    D(undefined);
    setSelected([]);
    E("");
    if (scope)
      api<Result>("library", {
        action: "corrections",
        scope,
        stage,
        page,
        missing,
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
  }, [scope, stage, page, missing, tick, busy]);
  function select(value: string) {
    S(value);
    F("");
    P(0);
  }
  if (!scope) return <Panel title="标签修正">请先选择有曲目的账号分区。</Panel>;
  if (!data)
    return (
      <Panel title="离线重解析">
        {error || "正在核对当前分区的本地证据…"}
        {error && <Button onClick={() => R(tick + 1)}>重试</Button>}
      </Panel>
    );
  const { token, totals: t, categories: c } = data;
  const bulk = stage === "可批量确认" || stage === "已确认候选";
  const sampling = [
    "时长未验证",
    "原曲未验证",
    "需取样",
    "搜索未命中",
  ].includes(stage);
  const keys = Array.from(
    new Set(data.rows.map((r) => (bulk ? r.key! : r.sid))),
  );
  const chosen = Array.from(
    new Set(
      data.rows
        .filter((r) => selected.includes(bulk ? r.key! : r.sid))
        .map((r) => r.sid),
    ),
  );
  const operation = stage === "可批量确认" ? "确认" : "撤销";
  async function change(action: string, name = "", reason = "") {
    await api("library", {
      action,
      scope,
      token,
      name,
      reason,
      keys: action === "review_batch" ? selected : [],
    });
    R((x) => x + 1);
    notify("已更新修正记录，原始数据保持不变");
  }
  const display = (s?: string) =>
    s === undefined || s === null ? "未验证" : s || "缺失";
  return (
    <>
      <Panel title={"离线重解析 · " + (t.样本 || 0) + " 首"}>
        <p>
          仅读取本地资料库，不请求上游或读取原曲。规则 {data.version} ·
          原曲已验证 {t.原曲已验证 || 0} 首 · 修正候选 {c.修正候选.fields}{" "}
          项，涉及 {t.涉及曲目 || 0} 首。
        </p>
        <p>
          {data.changed
            ? "规则或证据已变化，请先核对差异，再执行离线重解析。"
            : data.active
              ? "当前使用批次 #" + data.run + " 的派生值。"
              : "当前为预览。"}{" "}
          仅高可信度或人工确认的修正生成派生值。撤销保留人工决定和历史记录。
        </p>
        <div className="lib-bar">
          <Button
            disabled={
              busy || data.active || (!data.changed && !c.修正候选.fields)
            }
            job={async () => {
              if (
                confirm(
                  "记录当前分区的 " +
                    c.修正候选.fields +
                    " 个候选？不会改写原曲、极音乐或任务快照。",
                )
              )
                await change("reparse");
            }}
          >
            执行离线重解析
          </Button>
          <Button
            variant="outline"
            disabled={busy || !data.run}
            job={async () => {
              if (confirm("撤销当前批次的派生值？人工决定会保留。"))
                await change("undo_corrections");
            }}
          >
            撤销本批次
          </Button>
          <Button variant="ghost" onClick={() => R(tick + 1)}>
            重新预览
          </Button>
          <Download query={{ scope, name: "quality" }} />
        </div>
        <small>
          导出范围为当前分区完整质量报告，不受下方明细筛选影响。
          {busy ? "扫描期间只可查看，结束后可执行修正。" : ""}
        </small>
      </Panel>
      <Panel
        title={
          "原始冲突 " +
          (t.原始冲突 || 0) +
          " 项 · " +
          (data.songs.原始冲突 || 0) +
          " 首"
        }
      >
        <div className="lib-bar">
          {["编码还原", "格式一致", "时长容差", "待复核"].map((k) => (
            <Button
              key={k}
              variant={stage === k ? "primary" : "outline"}
              onClick={() => select(k)}
            >
              {k} {t[k] || 0} 项 · {data.songs[k] || 0} 首
            </Button>
          ))}
        </div>
        <p>
          沿用 v0.3.3
          有效值口径。不同类别可能涉及同一首歌。时长差为原曲减详情，单位为秒。
        </p>
        <p>
          {["相同", "原曲长 1 秒内", "原曲短 1 秒内", "超过 1 秒"]
            .map((k) => k + " " + (t[k] || 0) + " 首")
            .join(" · ")}
        </p>
        <details>
          <summary>全部字段分类 · {c.全部字段?.fields || 0} 项</summary>
          <p>
            原值完全一致 / 双方有效　{t.有效一致 || 0} / {t.双方有效 || 0} ·{" "}
            {t.双方有效
              ? (((t.有效一致 || 0) / t.双方有效) * 100).toFixed(2) + "%"
              : "—"}
          </p>
          <p>
            {Object.entries(data.stats)
              .map(([k, n]) => k + " " + n)
              .join(" · ")}
          </p>
        </details>
      </Panel>
      <Panel title="规则对比与批量复核">
        <p>
          {data.baseline} → {data.version}　
          {Object.entries(data.changes)
            .map(([k, n]) => k + " " + n)
            .join(" · ")}{" "}
          · 待核实 {c.需取样?.fields || 0} 项
        </p>
        <div className="lib-bar">
          {["规则对比", "可批量确认", "已确认候选", "时长未验证"].map((k) => (
            <Button
              key={k}
              variant={stage === k ? "primary" : "outline"}
              onClick={() => select(k)}
            >
              {k} {c[k]?.fields || 0} 项 · {c[k]?.tracks || 0} 首
            </Button>
          ))}
        </div>
        <p>
          仅纳入原曲有效且详情缺失的字段。异常、已拒绝（{t.已拒绝补全 || 0}{" "}
          项）、未验证及已有详情的字段不参与批量确认。
          {!data.active && "请先执行离线重解析。"}
        </p>
      </Panel>
      <Panel title="补全需求">
        <div className="lib-bar">
          {[
            "原始缺失",
            "内部可靠候选",
            "待核实",
            "仍需在线补全",
            "未完全验证",
          ].map((k) => (
            <Button
              key={k}
              variant={stage === k ? "primary" : "outline"}
              onClick={() => select(k)}
            >
              {k} {c[k]?.fields || 0} 项 · {c[k]?.tracks || 0} 首
            </Button>
          ))}
        </div>
        <p>
          按详情字段、直连封面与去重歌词统计。未完全验证单列。原始调查报告保留源值口径，本页另计人工确认的{" "}
          {t.已确认补全 || 0} 个补全候选。当前生效派生值 {t.生效派生值 || 0}{" "}
          个。已拒绝 {t.已拒绝补全 || 0} 项，待确认 {c.可批量确认?.fields || 0}{" "}
          项。
        </p>
      </Panel>
      <Panel title="待处理明细">
        <div className="lib-bar">
          <select
            aria-label="复核范围"
            value={stage}
            onChange={(e) => select(e.target.value)}
          >
            {sections.map((k) => (
              <option key={k} value={k}>
                {k} · {c[k]?.fields || 0} 项 / {c[k]?.tracks || 0} 首
              </option>
            ))}
          </select>
          <select
            aria-label="标签修正字段"
            value={missing}
            onChange={(e) => {
              F(e.target.value);
              P(0);
            }}
          >
            <option value="">
              {stage === "时长未验证"
                ? "全部格式与原因"
                : stage === "规则对比"
                  ? "全部变化"
                  : "全部字段"}
            </option>
            {stage === "时长未验证" || stage === "规则对比"
              ? Object.entries(
                  stage === "时长未验证" ? data.durations : data.changes,
                ).map(([k, n]) => (
                  <option value={k} key={k}>
                    {k} · {n}
                  </option>
                ))
              : Object.entries(fields).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
          </select>
        </div>
        <p>
          可复用封面 {t.可复用封面} 首 / {t.候选专辑}{" "}
          张专辑。需取样的曲目可在「扫描任务」按 ID 调查，并勾选 ID3 来源核查。
        </p>
        {stage === "时长未验证" && (
          <p>
            {Object.entries(data.durations)
              .map(([k, n]) => k + " " + n + " 首")
              .join("　")}
          </p>
        )}
        {(bulk || sampling) && !!keys.length && (
          <div className="lib-bar">
            <Button
              variant="outline"
              onClick={() =>
                setSelected(selected.length === keys.length ? [] : keys)
              }
            >
              {selected.length === keys.length ? "清空本页" : "全选本页"}
            </Button>
            {bulk ? (
              <Button
                disabled={!data.active || busy || !selected.length}
                job={async () => {
                  if (
                    confirm(
                      operation +
                        "所选 " +
                        selected.length +
                        " 项，涉及 " +
                        chosen.length +
                        " 首？仅更改本分区派生值。",
                    )
                  )
                    await change("review_batch", "", operation);
                }}
              >
                {operation}所选 {selected.length} 项 · {chosen.length} 首
              </Button>
            ) : (
              <Button
                disabled={busy || !chosen.length}
                onClick={() => {
                  if (
                    confirm(
                      "用所选 " +
                        chosen.length +
                        " 首替换扫描选曲？进入扫描任务后再手动开始。",
                    )
                  )
                    sample(chosen);
                }}
              >
                选取 {chosen.length} 首到扫描任务
              </Button>
            )}
          </div>
        )}
        {data.total === 0 ? (
          <p>当前条件没有匹配记录。</p>
        ) : (
          <>
            <div className="lib-scroll">
              <table>
                <thead>
                  <tr>
                    {[
                      "曲目 / 歌手 / 专辑",
                      "字段",
                      "原曲",
                      stage === "搜索轨号待核实" ? "搜索" : "详情",
                      "候选与依据",
                      "复核结果",
                    ].map((k) => (
                      <th key={k}>{k}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {data.rows.map((r) => (
                    <tr key={r.sid + "-" + r.field}>
                      <td>
                        {(bulk || sampling) && (
                          <input
                            type="checkbox"
                            aria-label={[
                              "选择",
                              r.title,
                              r.artist,
                              r.sid,
                              r.field,
                            ]
                              .filter(Boolean)
                              .join(" ")}
                            checked={selected.includes(bulk ? r.key! : r.sid)}
                            onChange={(e) => {
                              const id = bulk ? r.key! : r.sid;
                              setSelected(
                                e.target.checked
                                  ? [...selected, id]
                                  : selected.filter((x) => x !== id),
                              );
                            }}
                          />
                        )}
                        <strong>{r.title || "未知曲名"}</strong>
                        <small>
                          {[r.artist || "未知歌手", r.album]
                            .filter(Boolean)
                            .join(" · ")}
                        </small>
                        <small>{r.sid}</small>
                        {[
                          "补全需求",
                          "仍需在线补全",
                          "在线已补全",
                          "内部可靠候选",
                        ].includes(stage) && (
                          <Button
                            variant="ghost"
                            onClick={() => openOnline(r.sid)}
                          >
                            补全本曲
                          </Button>
                        )}
                      </td>
                      <td>{fields[r.field || ""] || "—"}</td>
                      <td>{"left" in r ? display(r.left) : "—"}</td>
                      <td>
                        {r.detail || ("right" in r ? display(r.right) : "—")}
                      </td>
                      <td>
                        {r.candidate && (
                          <strong>
                            {r.candidate} · {r.confidence}
                          </strong>
                        )}
                        <div>{r.reason || r.rule || "—"}</div>
                        {r.delta !== undefined && (
                          <small>相差 {r.delta} 秒</small>
                        )}
                        {r.evidence && (
                          <small>
                            {r.format} · {r.evidence}
                          </small>
                        )}
                        {r.fmt && (
                          <small>
                            {[r.fmt, r.probe].filter(Boolean).join(" · ")}
                          </small>
                        )}
                        {stage === "规则对比" && (
                          <div>
                            {r.change} · 原候选 {r.previous || "—"} · 新候选{" "}
                            {r.candidate || "—"}
                            {r.previousRule && (
                              <small>原依据 {r.previousRule}</small>
                            )}
                          </div>
                        )}
                      </td>
                      <td>
                        {r.label || "—"}
                        {r.decision && <small>人工{r.decision}</small>}
                        {r.effective && <small>派生值 {r.effective}</small>}
                        {r.key && data.active && (
                          <div className="lib-bar">
                            {r.candidate &&
                              !r.protected &&
                              r.decision !== "确认" && (
                                <Button
                                  disabled={busy}
                                  job={() =>
                                    change("review_decision", r.key, "确认")
                                  }
                                >
                                  确认
                                </Button>
                              )}
                            {r.decision !== "拒绝" && (
                              <Button
                                variant="outline"
                                disabled={busy}
                                job={() =>
                                  change("review_decision", r.key, "拒绝")
                                }
                              >
                                拒绝
                              </Button>
                            )}
                            {r.decision && (
                              <Button
                                variant="ghost"
                                disabled={busy}
                                job={() => change("review_decision", r.key)}
                              >
                                撤回决定
                              </Button>
                            )}
                          </div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="lib-bar">
              <Button
                variant="outline"
                disabled={!page}
                onClick={() => P(page - 1)}
              >
                上一页
              </Button>
              第 {page + 1} 页 · 共 {data.total} 项
              <Button
                variant="outline"
                disabled={(page + 1) * 40 >= data.total}
                onClick={() => P(page + 1)}
              >
                下一页
              </Button>
            </div>
          </>
        )}
      </Panel>
    </>
  );
}
