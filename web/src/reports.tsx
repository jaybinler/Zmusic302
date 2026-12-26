import { displayNote } from "./api";
import { Download } from "./audit";
import { useRef, useState } from "react";
import { api, when, size, messages } from "./api";
import { Panel, Button, notify } from "./ui";

type Counts = Record<string, number>;
type Info = Record<string, string>;
type Row = {
  sid: string;
  title: string;
  stamp: number | Counts;
  state: string;
  cells: Info;
  validity: Info;
  errors: Info;
  resources: Info;
  pair: string;
  candidate: boolean;
  conflict: boolean;
};
type Data = {
  total: number;
  excluded: Counts;
  eligible: Counts;
  stats: Record<string, Record<string, Counts>>;
  pairs: Record<string, Counts>;
  assets: Record<string, Counts>;
  tracks: number;
  candidates: number;
  lyrics: number;
  conflicts: number;
  layers: Counts;
  details: Row[];
  count: number;
};
const labels = (o: Counts) =>
  Object.entries(o)
    .filter(([, v]) => v)
    .map(([k, v]) => k + " " + v)
    .join("　") || "—";
const ratio = (n: number, d: number) =>
  d ? (((n || 0) * 100) / d).toFixed(2) + "%" : "未验证";
const explain = (x: string) => messages[x] || displayNote(x);
/** 按固定范围计算统计，按字段展开配对证据。 */
export function Reports({
  initial = 0,
  scope,
  ids,
  history,
  fields,
  sources,
}: {
  scope: string;
  initial?: number;
  ids: string[];
  history: { id: number; started: number; kind: string; status: string }[];
  fields: Info;
  sources: string[];
}) {
  const [mode, M] = useState(initial ? String(initial) : "all"),
    [common, C] = useState<string[]>([]),
    [data, D] = useState<Data>(),
    [field, F] = useState(""),
    [page, P] = useState(0);
  const [filter, setFilter] = useState("");
  const request = useRef(0);
  function clearReport() {
    request.current++;
    D(undefined);
    setFilter("");
    F("");
    P(0);
  }
  async function generate(
    name = "",
    offset = 0,
    source = name === field ? filter : "",
  ) {
    const id = ++request.current;
    const result = await api<Data>("library", {
      action: "report",
      scope,
      ids: mode === "selected" ? ids : [],
      tid: Number(mode) || 0,
      latest: mode === "latest",
      sources: common,
      source,
      name,
      page: offset,
    });
    if (id !== request.current) return;
    setFilter(source);
    D(result);
    F(name);
    P(offset);
  }
  return (
    <>
      <Panel
        title="调查范围"
        action={
          <Button
            disabled={mode === "selected" && !ids.length}
            job={() => generate()}
          >
            生成报告
          </Button>
        }
      >
        <div className="lib-bar">
          {data && (
            <details className="investigation-export">
              <summary>导出报告</summary>
              <Download
                query={{
                  scope,
                  name: "report",
                  ids: mode === "selected" ? ids : [],
                  tid: Number(mode) || 0,
                  latest: mode === "latest",
                  sources: common,
                }}
              />
            </details>
          )}
          <select
            aria-label="报告范围"
            value={mode}
            onChange={(e) => {
              M(e.target.value);
              clearReport();
            }}
          >
            <option value="all">当前分区全库</option>
            <option value="latest">最近一次对照调查</option>
            <option value="selected">当前选中 {ids.length} 首</option>
            {history.map((t) => (
              <option key={t.id} value={t.id}>
                #{t.id}　{when(t.started)}
                {"　"}
                {
                  (
                    {
                      probe: "调查",
                      tags: "标签",
                      full: "全量",
                      incremental: "增量",
                      companions: "伴随文件",
                      search: "搜索回查",
                    } as Info
                  )[t.kind]
                }{" "}
                {"　"}
                {t.status}
              </option>
            ))}
          </select>
        </div>
        <details>
          <summary>
            限定共同来源{common.length ? "　" + common.join("、") : ""}
          </summary>
          <p className="muted">
            仅比较所选来源均已验证的字段。封面与歌词仍按整个范围统计。
          </p>
          <div className="lib-bar">
            {sources.map((s) => (
              <label key={s}>
                <input
                  type="checkbox"
                  checked={common.includes(s)}
                  onChange={() => {
                    clearReport();
                    C(
                      common.includes(s)
                        ? common.filter((x) => x !== s)
                        : [...common, s],
                    );
                  }}
                />{" "}
                {s}
              </label>
            ))}
          </div>
        </details>
      </Panel>
      {data && (
        <>
          <Panel title={"入选 " + data.total + " 首"}>
            <p>
              原曲可补全 <strong>{data.tracks}</strong> 首　{data.candidates}{" "}
              个字段　原始冲突 {data.conflicts} 个字段　已找到歌词 {data.lyrics}{" "}
              首
            </p>
            <details>
              <summary>统计范围与排除原因</summary>
              <p>
                原始冲突　{labels(data.layers)}　排除原因　
                {labels(data.excluded)}
              </p>
              <p>
                可补全仅统计 getSong
                已确认缺失且原曲有效的字段，未核实的乱码候选单独隔离。
              </p>
            </details>
          </Panel>
          {field && (
            <Panel
              title={fields[field] + "　逐曲证据"}
              action={
                <Button variant="outline" onClick={() => F("")}>
                  收起
                </Button>
              }
            >
              <div className="lib-bar">
                <select
                  aria-label="证据筛选"
                  value={filter}
                  onChange={(e) =>
                    generate(field, 0, e.target.value).catch((e) =>
                      notify(String(e)),
                    )
                  }
                >
                  {["", "可补全", "冲突", "接口差异", "未验证", "异常"].map(
                    (f) => (
                      <option key={f} value={f}>
                        {f || "全部"}
                      </option>
                    ),
                  )}
                </select>
                共 {data.count} 首
              </div>
              <div className="lib-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>曲目</th>
                      <th>接口比较</th>
                      {sources.map((s) => (
                        <th key={s}>{s}</th>
                      ))}
                      <th>资源与异常</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.details.map((r) => (
                      <tr key={r.sid}>
                        <td>
                          {r.title || r.sid}
                          <small>
                            {" "}
                            {r.sid}　{r.state}
                          </small>
                        </td>
                        <td>
                          {r.pair}{" "}
                          {r.candidate
                            ? "　可补全"
                            : r.conflict
                              ? "　原曲冲突"
                              : ""}
                        </td>
                        {sources.map((s) => (
                          <td key={s}>
                            {r.cells[s] ?? "—"}{" "}
                            {r.validity[s] &&
                              r.validity[s] !== "有效" &&
                              r.validity[s]}
                            <small>
                              {typeof r.stamp === "number"
                                ? when(r.stamp)
                                : r.stamp?.[s]
                                  ? when(r.stamp[s])
                                  : ""}
                            </small>
                          </td>
                        ))}
                        <td>
                          {Object.entries({ ...r.resources, ...r.errors }).map(
                            ([k, v]) => (
                              <small key={k}>
                                {k}　{explain(v)}
                              </small>
                            ),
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
                  job={() => generate(field, page - 1)}
                >
                  上一页
                </Button>
                {page + 1} / {Math.max(1, Math.ceil(data.count / 40))}
                <Button
                  variant="outline"
                  disabled={(page + 1) * 40 >= data.count}
                  job={() => generate(field, page + 1)}
                >
                  下一页
                </Button>
              </div>
            </Panel>
          )}
          <Panel title="字段完整度">
            <p className="muted">
              点击字段查看配对明细。零值与无效值单列，因此完整率与缺失率之和可能不足
              100%。
            </p>
            <div className="lib-scroll">
              <table>
                <thead>
                  <tr>
                    {[
                      "字段",
                      "来源",
                      "已验证",
                      "缺失",
                      "缺失率",
                      "完整率",
                      "零值",
                      "无效",
                      "首次差异",
                    ].map((k) => (
                      <th key={k}>{k}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(fields).map(([key, label]) =>
                    Object.entries(
                      data.stats[key] || { 未验证: {} as Counts },
                    ).map(([src, n], i) => (
                      <tr key={key + src}>
                        <td>
                          {!i && (
                            <Button
                              variant="ghost"
                              job={async () => {
                                await generate(key);
                                document
                                  .querySelector(".library")
                                  ?.scrollIntoView();
                              }}
                            >
                              {label}
                            </Button>
                          )}
                        </td>
                        <td>{src}</td>
                        <td>{n.已验证 || 0}</td>
                        <td>{n.已验证 ? n.缺失 || 0 : "—"}</td>
                        <td>{ratio(n.缺失, n.已验证)}</td>
                        <td>{ratio(n.有效, n.已验证)}</td>
                        <td>{n.零值 || 0}</td>
                        <td>{n.无效 || 0}</td>
                        <td>{n.首次差异 || 0}</td>
                      </tr>
                    )),
                  )}
                </tbody>
              </table>
            </div>
          </Panel>
          <section>
            <details>
              <summary>搜索与详情配对</summary>
              {Object.entries(fields).map(([key, label]) => (
                <div key={key} className="lib-task">
                  {label}　纳入 {data.eligible[key] || 0} 首　排除{" "}
                  {data.total - (data.eligible[key] || 0)}{" "}
                  首（未验证、不适用或不在共同样本内）{"　"}
                  {labels(data.pairs[key] || {})}
                </div>
              ))}
            </details>
            <details>
              <summary>封面与歌词</summary>
              <small>
                歌词覆盖率按已确认有歌词和已查来源确认无歌词的曲目计算。未完全验证的曲目单列。
              </small>
              {Object.entries(data.assets).map(([k, v]) => {
                const matched =
                  (v.纯文本 || 0) + (v.同步歌词 || 0) + (v.有歌词 || 0);
                const denominator =
                  matched + (v.无资源 || 0) + (v.已查来源无歌词 || 0);
                const lyric =
                  k.includes("Lyrics") ||
                  ["内嵌歌词", "LRC", "歌词去重"].includes(k);
                return (
                  <p key={k}>
                    {k}　{labels(v)}{" "}
                    {lyric && (
                      <strong>　覆盖率 {ratio(matched, denominator)}</strong>
                    )}
                  </p>
                );
              })}
              {!Object.keys(data.assets).length && "暂无资源核验记录"}
            </details>
          </section>
        </>
      )}
    </>
  );
}

type Album = {
  id: number;
  sid: string;
  summary: Info;
  choices: Record<string, Info>;
};
const describe = (v: Info) =>
  [
    v.album,
    v.albumArtist || v.artist,
    v.year,
    v.discNumber && "碟 " + v.discNumber,
    v.albumId && "ID " + v.albumId,
    v.title,
  ]
    .filter(Boolean)
    .join("　");
/** 只对显式确认的单曲改变资料库内的专辑归属。 */
export function Albums({
  scope,
  changed,
}: {
  scope: string;
  changed: () => void;
}) {
  const [result, R] = useState<{ total: number; items: Album[] }>(),
    [page, P] = useState(0);
  async function load(n = 0) {
    R(await api("library", { action: "albums", scope, page: n }));
    P(n);
  }
  async function decide(tid: number, name: string, accept: boolean) {
    await api("library", { action: "decide", scope, tid, name, accept });
    changed();
    notify("已保存归属决定");
    await load(page);
  }
  return (
    <Panel
      title="专辑归属待确认"
      action={<Button job={() => load()}>查找同名候选</Button>}
    >
      <p>
        仅列出缺少可靠专辑 ID
        的曲目。核对歌手、年份、版本和碟号后再确认，决定只影响当前曲目。
      </p>
      {result && (
        <>
          <p>共 {result.total} 首</p>
          {result.items.map((t) => (
            <div className="lib-task" key={t.id}>
              <strong>
                {t.sid}　{describe(t.summary)}
              </strong>
              {Object.entries(t.choices).map(([key, v]) => (
                <div className="lib-bar" key={key}>
                  候选 {v.sid}　{describe(v)}
                  <small>
                    {["albumArtist", "artist", "year", "discNumber"]
                      .filter(
                        (k) => v[k] && t.summary[k] && v[k] !== t.summary[k],
                      )
                      .map(
                        (k) =>
                          (
                            ({
                              albumArtist: "专辑艺术家",
                              artist: "歌手",
                              year: "年份",
                              discNumber: "碟号",
                            }) as Info
                          )[k] + "不同",
                      )
                      .join("　")}
                  </small>
                  <Button job={() => decide(t.id, key, true)}>确认归属</Button>
                  <Button
                    variant="outline"
                    job={() => decide(t.id, key, false)}
                  >
                    拒绝
                  </Button>
                </div>
              ))}
            </div>
          ))}
          <div className="lib-bar">
            <Button disabled={!page} job={() => load(page - 1)}>
              上一页
            </Button>
            <Button
              disabled={(page + 1) * 20 >= result.total}
              job={() => load(page + 1)}
            >
              下一页
            </Button>
          </div>
        </>
      )}
    </Panel>
  );
}
/** 按任务和格式展示已执行的读取结果。 */
export function Progress({
  rows,
}: {
  rows: {
    fmt: string;
    state: string;
    n: number;
    audio: number;
    extra: number;
  }[];
}) {
  if (!rows.length) return null;
  return (
    <details>
      <summary>任务明细　{rows.reduce((a, b) => a + b.n, 0)} 首</summary>
      {Array.from(new Set(["全部", ...rows.map((r) => r.fmt)])).map((f) => {
        const group = rows.filter((r) => f === "全部" || r.fmt === f);
        const n = (s: string) =>
          group.filter((r) => r.state === s).reduce((v, r) => v + r.n, 0);
        const tried = n("成功") + n("无标签") + n("仅时长成功") + n("失败");
        return (
          <p key={f}>
            {f}　尝试 {tried}　成功 {n("成功")}（{ratio(n("成功"), tried)}）
            {"　"}
            无标签 {n("无标签")}　仅时长成功 {n("仅时长成功")}　失败 {n("失败")}
            　跳过 {n("跳过")}　待处理 {n("待处理")}　原曲{" "}
            {size(group.reduce((v, r) => v + r.audio, 0))}　伴随{" "}
            {size(group.reduce((v, r) => v + r.extra, 0))}
          </p>
        );
      })}
    </details>
  );
}
