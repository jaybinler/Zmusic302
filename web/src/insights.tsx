import { useState, useEffect } from "react";
import { api, when } from "./api";
import { Button, Panel } from "./ui";

import { keys } from "./online";

type Coverage = {
  total: number;
  before: Record<string, number>;
  after: Record<string, number>;
  unknown: Record<string, number>;
};

function CoverageTable({
  scope,
  fields,
}: {
  scope: string;
  fields: Record<string, string>;
}) {
  const [expanded, expand] = useState(false);
  const [data, setData] = useState<Coverage>();
  const [error, fail] = useState("");
  const [retry, reload] = useState(0);
  useEffect(() => {
    if (!expanded || data) return;
    const controller = new AbortController();
    fail("");
    api<Coverage>("library", { action: "coverage", scope }, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setData(result);
      })
      .catch((e) => {
        if (!controller.signal.aborted) fail(String(e));
      });
    return () => controller.abort();
  }, [expanded, scope, data, retry]);
  return (
    <details onToggle={(e) => expand(e.currentTarget.open)}>
      <summary>缺失统计与覆盖率</summary>
      {error ? (
        <p role="alert">
          {error}{" "}
          <Button variant="outline" onClick={() => reload((n) => n + 1)}>
            重试
          </Button>
        </p>
      ) : !data ? (
        <p role="status">正在统计…</p>
      ) : (
        <>
          <p className="muted">
            共 {data.total} 首，覆盖率按各字段已验证的曲目计算。
          </p>
          <div className="lib-scroll survey-coverage">
            <table>
              <thead>
                <tr>
                  <th>字段</th>
                  <th>原始缺失</th>
                  <th>剩余缺失</th>
                  <th>补全前覆盖率</th>
                  <th>当前覆盖率</th>
                  <th>未完全验证</th>
                </tr>
              </thead>
              <tbody>
                {keys.map((k) => {
                  const unknown = data.unknown[k] || 0;
                  const n = data.total - unknown;
                  const before = data.before[k] || 0;
                  const after = data.after[k] || 0;
                  const rate = (missing: number) =>
                    n ? (((n - missing) * 100) / n).toFixed(1) + "%" : "未验证";
                  return (
                    <tr key={k}>
                      <td>{fields[k]}</td>
                      <td>
                        {before}
                        <small>{rate(before)}</small>
                      </td>
                      <td>
                        {after}
                        <small>{rate(after)}</small>
                      </td>
                      <td>{rate(before)}</td>
                      <td>{rate(after)}</td>
                      <td>{unknown}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </details>
  );
}

type Summary = {
  totals: Record<string, number>;
  trend: [number, number, string, number, number, number, number][];
  lyrics: { sid: string; statuses: string[]; flags: string[] }[];
  rows: {
    sid: string;
    count: number;
    samples: [string, string][];
    name: string;
    album: string;
    disc: string;
    refs: string[];
    flags: string[];
    title: string;
    prefix: string;
  }[];
  total: number;
};
/** 区分实时分区数据与历史任务采样，分页面加载图片。 */
export function Insights({
  scope,
  mode,
  fields,
}: {
  scope: string;
  mode: "insights" | "sequences" | "covers";
  fields: Record<string, string>;
}) {
  const [reference, setReference] = useState<Record<string, string>>({}),
    [page, P] = useState(0),
    [data, D] = useState<Summary>(),
    [error, fail] = useState(""),
    [retry, reload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    fail("");
    api<Summary>("library", { action: mode, scope, page }, controller.signal)
      .then((d) => {
        if (!controller.signal.aborted) D(d);
      })
      .catch((e) => {
        if (!controller.signal.aborted) fail(String(e));
      });
    return () => controller.abort();
  }, [scope, mode, page, retry]);
  const t = data?.totals || {};
  const ratio = (v: number, n: number) =>
    n ? (((v || 0) * 100) / n).toFixed(2) + "%" : "未验证";
  const count = mode === "insights" ? t.曲目 : data?.total,
    limit = mode === "covers" ? 8 : 40;
  const pagination =
    !!count && count > limit ? (
      <div className="lib-bar">
        <Button disabled={!page} variant="outline" onClick={() => P(page - 1)}>
          上一页
        </Button>
        第 {page + 1} 页　{count || 0} 首
        <Button
          disabled={!count || (page + 1) * limit >= count}
          variant="outline"
          onClick={() => P(page + 1)}
        >
          下一页
        </Button>
      </div>
    ) : null;
  return (
    <>
      {error ? (
        <p role="alert">
          {error}{" "}
          <Button variant="outline" onClick={() => reload((n) => n + 1)}>
            重试
          </Button>
        </p>
      ) : !data ? (
        <p role="status">正在汇总…</p>
      ) : mode === "insights" ? (
        <Panel
          title={"当前分区　" + (t.曲目 || 0) + " 首"}
          action={<small>已排除待确认曲目</small>}
        >
          <div className="validation-stats">
            {["封面", "歌词"].map((k) => {
              const n = t[k + "已验证"] || 0,
                v = t[k === "歌词" ? "有歌词" : "封面可用"] || 0;
              return (
                <div key={k}>
                  {k === "封面" ? "直连封面可用率" : "歌词覆盖率"}
                  <strong>{ratio(v, n)}</strong>
                  <small>
                    {v} / {n} 首　未验证 {(t.曲目 || 0) - n} 首
                  </small>
                </div>
              );
            })}
            <div>
              原曲已验证<strong>{t.原曲已验证 || 0}</strong>
              <small>共 {t.曲目 || 0} 首</small>
            </div>
            <div>
              原曲可补全<strong>{t.可补全曲目 || 0}</strong>
              <small>{t.可补全字段 || 0} 个字段</small>
            </div>
          </div>
          <CoverageTable scope={scope} fields={fields} />
          <details>
            <summary>近期详情字段缺失趋势</summary>
            {!data.trend.length ? (
              <p>暂无已验证的详情样本</p>
            ) : (
              <div className="lib-scroll">
                <table>
                  <thead>
                    <tr>
                      {[
                        "任务",
                        "时间",
                        "详情样本",
                        "缺歌手",
                        "缺专辑",
                        "缺封面",
                      ].map((k) => (
                        <th key={k}>{k}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {data.trend.map(([id, ts, , n, ...values]) => (
                      <tr key={id}>
                        <td>#{id}</td>
                        <td>{when(ts)}</td>
                        <td>{n}</td>
                        {values.map((v, i) => (
                          <td key={i}>
                            <meter min={0} max={n} value={v} /> {v}
                            {"　"}
                            {ratio(v, n)}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </details>
          <details>
            <summary>歌词来源对照</summary>
            <div className="lib-scroll">
              <table>
                <thead>
                  <tr>
                    <th>来源</th>
                    {["同步歌词", "纯文本", "无资源", "未验证"].map((v) => (
                      <th key={v}>{v}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {[
                    "直连 getLyrics",
                    "直连 getLyricsBySongId",
                    "内嵌歌词",
                    "LRC",
                  ].map((name) => (
                    <tr key={name}>
                      <td>{name}</td>
                      {["同步歌词", "纯文本", "无资源", "未验证"].map((v) => (
                        <td key={v}>{t[name + " \u00b7 " + v] || 0}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p>
              {[
                "仅 ID 接口命中",
                "仅传统接口命中",
                "可升级同步",
                "正文不同",
                "时间轴不同",
                "未留指纹",
              ]
                .map((k) => k + " " + (t[k] || 0))
                .join("　")}
            </p>
            <p>
              比较直连接口、内嵌与伴随来源。旧版未留指纹的曲目无法追溯正文或时间轴差异。
            </p>
            <div className="lib-scroll">
              <table>
                <thead>
                  <tr>
                    {[
                      "曲目 ID",
                      "传统接口",
                      "ID 接口",
                      "内嵌",
                      "LRC",
                      "差异",
                    ].map((k) => (
                      <th key={k}>{k}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {data.lyrics.map((r) => (
                    <tr key={r.sid}>
                      <td>{r.sid}</td>
                      {r.statuses.map((v, i) => (
                        <td key={i}>{v}</td>
                      ))}
                      <td>{r.flags.join("　")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {pagination}
          </details>
        </Panel>
      ) : mode === "sequences" ? (
        <Panel title="曲序可信度检查">
          <p>正式轨号仅供本页核对，不保存。</p>
          <div className="lib-scroll">
            <table>
              <thead>
                <tr>
                  {[
                    "专辑",
                    "碟号",
                    "曲目",
                    "文件序号",
                    "原曲",
                    "搜索",
                    "详情",
                    "正式轨号（手工核对）",
                    "提示",
                  ].map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.rows.map((r) => (
                  <tr key={r.sid}>
                    <td>{r.album}</td>
                    <td>{r.disc || "—"}</td>
                    <td>{r.title || r.sid}</td>
                    <td>{r.prefix || "—"}</td>
                    {r.refs.map((v, i) => (
                      <td key={i}>{v || "—"}</td>
                    ))}
                    <td>
                      <input
                        type="number"
                        min="1"
                        max="999"
                        aria-label={"正式轨号 " + r.sid}
                        style={{ width: "5em" }}
                        value={reference[r.sid] || ""}
                        onChange={(e) =>
                          setReference({
                            ...reference,
                            [r.sid]: e.target.value,
                          })
                        }
                      />
                      {reference[r.sid] &&
                        (Number(reference[r.sid]) ===
                        Number(r.refs[1]?.split("/")[0])
                          ? "与搜索相符"
                          : "需复核")}
                    </td>
                    <td>{r.flags.join("　")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      ) : (
        <Panel
          title={
            "可复用候选　" +
            data.total +
            " 首 / " +
            (data as Summary & { albums: number }).albums +
            " 张专辑"
          }
        >
          <p>
            仅展示当前分区可靠关联的可用图片。请核对版本、合辑和多碟归属。每首最多预览三张。
          </p>
          {data.rows.map((r) => (
            <div key={r.sid} className="lib-task">
              <strong>
                {r.name}　{r.sid}　{r.count > 1 ? "多图待复核" : "候选"}
              </strong>
              <div className="lib-bar">
                {r.samples.map(([id, image], i) => (
                  <figure key={i}>
                    <img width={120} alt="来源封面" src={image} />
                    <figcaption>{id}</figcaption>
                  </figure>
                ))}
              </div>
            </div>
          ))}
        </Panel>
      )}
      {mode !== "insights" && pagination}
    </>
  );
}
