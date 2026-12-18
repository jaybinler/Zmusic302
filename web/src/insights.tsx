import { useState, useEffect } from "react";
import { api, when } from "./api";
import { Button, Panel, notify } from "./ui";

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
  open,
}: {
  scope: string;
  open: (s: string) => void;
}) {
  const [mode, M] = useState("insights"),
    [reference, setReference] = useState<Record<string, string>>({}),
    [page, P] = useState(0),
    [data, D] = useState<Summary>();
  useEffect(() => {
    let live = true;
    D(undefined);
    api<Summary>("library", { action: mode, scope, page })
      .then((d) => {
        if (live) D(d);
      })
      .catch((e) => {
        if (live) notify(String(e));
      });
    return () => {
      live = false;
    };
  }, [scope, mode, page]);
  const t = data?.totals || {};
  const ratio = (v: number, n: number) =>
    n ? (((v || 0) * 100) / n).toFixed(2) + "%" : "未验证";
  const count = mode === "insights" ? t.曲目 : data?.total,
    limit = mode === "covers" ? 8 : 40;
  return (
    <>
      <div className="lib-bar">
        {Object.entries({
          insights: "覆盖率与歌词",
          sequences: "专辑曲序",
          covers: "封面复用候选",
        }).map(([k, v]) => (
          <Button
            variant={k === mode ? "primary" : "outline"}
            key={k}
            onClick={() => {
              P(0);
              D(undefined);
              M(k);
            }}
          >
            {v}
          </Button>
        ))}
      </div>
      {!data ? (
        "正在汇总…"
      ) : mode === "insights" ? (
        <>
          <Panel title={"当前分区 · " + (t.曲目 || 0) + " 首（排除待确认）"}>
            <div className="lib-bar">
              {["封面", "歌词"].map((k) => {
                const n = t[k + "已验证"] || 0,
                  v = t[k === "歌词" ? "有歌词" : "封面可用"] || 0;
                return (
                  <div key={k}>
                    <strong>
                      {k} {ratio(v, n)}
                    </strong>
                    　{v} / {n} · 未验证 {(t.曲目 || 0) - n}
                  </div>
                );
              })}
              <Button variant="outline" onClick={() => open("调查报告")}>
                可补全 {t.可补全字段 || 0} 个字段 · {t.可补全曲目 || 0} 首
              </Button>
            </div>
            <p>
              原曲已验证 {t.原曲已验证 || 0}{" "}
              首。封面以直连接口实测为准。歌词按来源去重。
            </p>
          </Panel>
          <Button variant="outline" onClick={() => open("标签修正")}>
            查看修正前后对比与补全需求
          </Button>
          <Panel title="近期详情字段缺失趋势">
            <p>
              按任务时间展示 getSong 有效样本，样本不同的任务不计算改善幅度。
            </p>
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
                          <meter min={0} max={n} value={v} /> {v} ·{" "}
                          {ratio(v, n)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>
          <Panel title="歌词逐曲配对">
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
                        <td key={v}>{t[name + " · " + v] || 0}</td>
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
                .join(" · ")}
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
                      <td>{r.flags.join(" · ")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>
        </>
      ) : mode === "sequences" ? (
        <Panel title="曲序可信度检查">
          <p>
            按专辑与碟号检查搜索轨号。缺少官方曲序或版本信息时需人工核对，手工输入只在本页核对，不保存或改写轨号。
          </p>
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
                    <td>{r.flags.join(" · ")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      ) : (
        <Panel
          title={
            "可复用候选 · " +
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
                {r.name} · {r.sid} · {r.count > 1 ? "多图待复核" : "候选"}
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
      <div className="lib-bar">
        <Button disabled={!page} variant="outline" onClick={() => P(page - 1)}>
          上一页
        </Button>
        第 {page + 1} 页 · {count || 0} 首
        <Button
          disabled={!count || (page + 1) * limit >= count}
          variant="outline"
          onClick={() => P(page + 1)}
        >
          下一页
        </Button>
      </div>
    </>
  );
}
