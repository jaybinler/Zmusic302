import { useEffect, useState } from "react";
import { ArrowLeft } from "lucide-react";
import { api, displayNote } from "./api";
import { Button } from "./ui";

type Values = Record<string, string>;
type Item = {
  track: number;
  local: Values;
  status: string;
  targets: string[];
  stages: { values: Values; sources: Values; reasons: Values }[];
  verdict: string;
  ranking: { source: string; values: Values }[];
  diagnostic: {
    labelReview?: string;
    resourcePending?: string[];
    resourceSource?: string;
  };
};
type Result = {
  state: string;
  trial: number;
  items: Item[];
  report: { stats: Record<string, number> };
};
function peerCount(result: Result) {
  return result.report.stats.peerStored ?? result.report.stats.peerCount ?? 0;
}
type Receipt = {
  state: "busy" | "done" | "error";
  text: string;
  retry?: boolean;
};

function candidateChanges(before: Result, after: Result) {
  const values = (result: Result) =>
    new Map(
      result.items.flatMap((item) =>
        Object.entries(item.stages[3].values).map(
          ([field, value]) => [item.track + "/" + field, value] as const,
        ),
      ),
    );
  const old = values(before);
  const current = values(after);
  const keys = new Set([...old.keys(), ...current.keys()]);
  const count = [...keys].filter(
    (key) => old.get(key) !== current.get(key),
  ).length;
  return count
    ? "与上次显示相比，候选字段变化 " + count + " 项"
    : "候选字段未变化";
}
/** 将用户选择的本地报告保存为 JSON，及时释放临时链接。 */
export function download(data: unknown, name: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(
    new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }),
  );
  link.download = name + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
type AnalysisFile = {
  environment: {
    appVersion: string;
    algorithmVersion: string;
    exportedAt: string;
  };
  task: { id: number };
};

function covered(item: Item) {
  return item.targets.filter((k) => k in item.stages[3].values).length;
}
function coverage(item: Item) {
  const n = covered(item);
  return !n ? "暂无候选" : n === item.targets.length ? "全部覆盖" : "部分覆盖";
}

function fieldValue(key: string, value: string | undefined) {
  if (!value) return "缺失";
  return ["coverArt", "lyrics"].includes(key) ? "有资源" : value;
}

/** 只呈现核对所需的字段，完整评分、算法对比和采集诊断通过 JSON 导出。 */
export function Validation({
  scope,
  batch,
  trial,
  fields,
  back,
  openBatch,
}: {
  scope: string;
  batch: number;
  trial: number;
  fields: Values;
  back: () => void;
  openBatch: (id: number) => void;
}) {
  const [view, V] = useState<Result>();
  const [filter, F] = useState("全部");
  const [selected, S] = useState<number[]>([]);
  const [progress, P] = useState("");
  const [receipt, setReceipt] = useState<Receipt>();
  const [retry, reload] = useState(0);
  const [selecting, setSelecting] = useState(false);
  const [opt, O] = useState({
    albums: false,
    ids: false,
    fingerprint: false,
    seconds: 120,
    mib: 32,
  });
  const running = view?.state === "运行中";
  const busy = receipt?.state === "busy";
  const call = (action: string, extra = {}) =>
    api("validation", { scope, batch, trial, action, ...extra });
  const label = (k: string) => fields[k] || k;

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function load(action: "view" | "progress") {
      try {
        const data = await api(
          "validation",
          { action, scope, batch, trial },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        if (action === "view") {
          V(data);
          S(data.items.map((item: Item) => item.track));
          P("");
        } else if (data.state === "运行中") {
          P(data.done + " / " + data.total + " 首");
        } else {
          await load("view");
          return;
        }
        if (data.state === "运行中")
          timer = window.setTimeout(() => load("progress"), 1800);
      } catch (e) {
        if (!controller.signal.aborted)
          setReceipt({
            state: "error",
            text: "读取任务失败，" + String(e),
            retry: true,
          });
      }
    }
    V(undefined);
    setReceipt(undefined);
    void load("view");
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [scope, batch, trial, retry]);

  async function control(action: string, options = {}) {
    setReceipt({ state: "busy", text: "正在更新任务…" });
    try {
      await call(action, options);
      reload((n) => n + 1);
    } catch (e) {
      setReceipt({ state: "error", text: String(e) });
    }
  }

  async function update(action: string, options = {}, song?: Item) {
    if (!view || busy) return;
    const offline = action === "view";
    setReceipt({
      state: "busy",
      text: offline ? "正在离线回放…" : "正在更新验证结果…",
    });
    try {
      const next: Result = await call(action, options);
      V(next);
      const changes = candidateChanges(view, next);
      let text = "离线回放完成，" + changes;
      if (action === "judge") text = "已保存人工核对结果";
      if (action === "peers") {
        const count = peerCount(next) - peerCount(view);
        text =
          (count < 0 ? "可用快照减少 " : "新增同专快照 ") +
          Math.abs(count) +
          " 首，" +
          changes;
      }
      if (action === "directories") {
        const count =
          (next.report.stats.directoryCount || 0) -
          (view.report.stats.directoryCount || 0);
        text =
          ("lookup" in options && options.lookup
            ? "新增完整路径解析 " + count + " 首"
            : "已核对本地目录") +
          "，" +
          changes;
      }
      if (song) {
        const values = next.items.find((i) => i.track === song.track)?.stages[3]
          .values;
        const n =
          song.diagnostic.resourcePending?.filter((k) => values?.[k]).length ||
          0;
        text = "补取完成，通过校验 " + n + " 项";
      }
      setReceipt({ state: "done", text });
    } catch (e) {
      const message = offline
        ? "离线回放失败，仍显示上次结果。"
        : action === "resources"
          ? "补取失败，"
          : "操作失败，";
      setReceipt({ state: "error", text: message + String(e) });
    }
  }
  function supplement(action: "peers" | "directories", lookup = false) {
    const question =
      action === "peers"
        ? "将当前资料库的同专辑快照补充到验证任务？不会联网。"
        : lookup
          ? "使用当前账号向极音乐查询缺失的目录信息？仅保存解析结果和匿名目录标识，不读取音频。"
          : "使用本地目录索引补充验证证据？不会联网。";
    if (confirm(question)) return update(action, { consent: true, lookup });
  }

  const fetchResource = (item: Item) => {
    const { resourceSource: source, resourcePending: pending } =
      item.diagnostic;
    if (
      source &&
      pending?.length &&
      confirm(
        "授权向 " +
          source +
          " 发送《" +
          item.local.title +
          "》的平台标识，查询" +
          pending.map(label).join("、") +
          "？仅保存校验摘要。",
      )
    )
      return update(
        "resources",
        { track: item.track, consent: true, resource_source: source },
        item,
      );
  };

  const items = view?.items || [];
  const full = items.filter((i) => coverage(i) === "全部覆盖").length;
  const none = items.filter((i) => !covered(i)).length;
  const filtered = items.filter(
    (i) =>
      filter === "全部" ||
      filter === coverage(i) ||
      filter === i.verdict ||
      (filter === "资源待补取" && i.diagnostic.resourcePending?.length),
  );
  return (
    <section className="trial">
      <div className="validation-bar">
        <Button variant="ghost" onClick={back}>
          <ArrowLeft />
          验证任务
        </Button>
        <Button variant="ghost" onClick={() => openBatch(batch)}>
          补全 #{batch}
        </Button>
      </div>
      <div className="validation-bar">
        <h2>
          验证 #{trial}{" "}
          {view && (
            <small>
              {view.state}　{progress || items.length + " 首"}
            </small>
          )}
        </h2>
        {view && (
          <>
            {!running && (
              <Button
                disabled={busy}
                variant="outline"
                job={() => update("view")}
              >
                离线回放
              </Button>
            )}
            <details className="trial-export" key={view.trial}>
              <summary>导出 JSON</summary>
              <Button
                variant="outline"
                disabled={busy}
                job={async () => {
                  if (
                    !confirm(
                      "分析包包含曲名、标签、候选资料和人工核对记录。请仅与可信接收方共享。确认导出？",
                    )
                  )
                    return;
                  const file: AnalysisFile = await call("analysis", {
                    consent: true,
                  });
                  const { appVersion, algorithmVersion, exportedAt } =
                    file.environment;
                  const date = exportedAt.slice(0, 10).replaceAll("-", "");
                  download(
                    file,
                    `zmusic-validation-v${appVersion}-algo${algorithmVersion}-task${file.task.id}-${date}`,
                  );
                }}
              >
                算法分析包
              </Button>
              <Button
                variant="ghost"
                disabled={busy}
                job={async () =>
                  download(await call("report"), "validation-" + view.trial)
                }
              >
                脱敏汇总
              </Button>
            </details>
            {running && (
              <Button
                variant="outline"
                disabled={busy}
                job={() => control("cancel")}
              >
                取消验证
              </Button>
            )}
            {["退避", "已取消", "中断", "授权失效"].includes(view.state) && (
              <Button
                disabled={busy}
                job={async () => {
                  if (confirm("按原样本和授权范围恢复联网验证？"))
                    await control("resume");
                }}
              >
                继续验证
              </Button>
            )}
          </>
        )}
      </div>
      {receipt && (
        <div
          className={"trial-receipt " + receipt.state}
          role={receipt.state === "error" ? "alert" : "status"}
        >
          {receipt.text}
          {receipt.retry && (
            <Button variant="outline" onClick={() => reload((n) => n + 1)}>
              重试
            </Button>
          )}
        </div>
      )}
      {!view && !receipt && <p role="status">正在载入样本…</p>}
      {view && (
        <>
          <div className="validation-stats">
            <div>
              可靠候选字段
              <strong>
                {items.reduce((a, i) => a + covered(i), 0)} /{" "}
                {items.reduce((a, i) => a + i.targets.length, 0)}
              </strong>
            </div>
            <div>
              全部覆盖<strong>{full}</strong>
            </div>
            <div>
              部分覆盖<strong>{items.length - full - none}</strong>
            </div>
            <div>
              暂无候选<strong>{none}</strong>
            </div>
          </div>
          {view.state === "已固定" && (
            <details
              className="trial-options"
              onToggle={(e) => setSelecting(e.currentTarget.open)}
            >
              <summary>联网验证</summary>
              <p>
                已选 {selected.length} / {items.length}{" "}
                首。指纹识别需要已保存的极音乐账号和已启用的 AcoustID。
              </p>
              <div className="trial-actions">
                {(["albums", "ids", "fingerprint"] as const).map((key, i) => (
                  <label key={key}>
                    <input
                      type="checkbox"
                      checked={opt[key]}
                      onChange={(e) => O({ ...opt, [key]: e.target.checked })}
                    />
                    {["检索专辑", "查询已有标识", "计算并查询指纹"][i]}
                  </label>
                ))}
                {opt.fingerprint && (
                  <>
                    <label>
                      读取秒数
                      <input
                        type="number"
                        min={15}
                        max={120}
                        value={opt.seconds}
                        onChange={(e) =>
                          O({ ...opt, seconds: Number(e.target.value) })
                        }
                      />
                    </label>
                    <label>
                      读取上限（MiB）
                      <input
                        type="number"
                        min={1}
                        max={32}
                        value={opt.mib}
                        onChange={(e) =>
                          O({ ...opt, mib: Number(e.target.value) })
                        }
                      />
                    </label>
                  </>
                )}
                <Button
                  variant="outline"
                  onClick={() =>
                    S(selected.length ? [] : view.items.map((i) => i.track))
                  }
                >
                  {selected.length ? "清空选择" : "全选"}
                </Button>
                <Button
                  disabled={
                    busy ||
                    !selected.length ||
                    !(opt.ids || opt.albums || opt.fingerprint)
                  }
                  job={async () => {
                    if (
                      confirm(
                        "授权验证选中的 " +
                          selected.length +
                          " 首？将按勾选项向已启用来源发送专辑名、标识或指纹。指纹验证只分段读取 115 文件。",
                      )
                    ) {
                      await control("start", {
                        ...opt,
                        selected,
                        consent: true,
                      });
                    }
                  }}
                >
                  授权并开始验证
                </Button>
              </div>
            </details>
          )}
          {view.state === "完成" && (
            <details className="trial-options">
              <summary>补充证据</summary>
              <div className="trial-actions">
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => supplement("peers")}
                >
                  补充同专快照
                </Button>
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => supplement("directories")}
                >
                  核对本地目录
                </Button>
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => supplement("directories", true)}
                >
                  补充目录证据
                </Button>
              </div>
            </details>
          )}
          <div className="validation-bar">
            <h3>
              样本歌曲 <small>{filtered.length} 首</small>
            </h3>
            <select
              aria-label="验证结果筛选"
              value={filter}
              onChange={(e) => F(e.target.value)}
            >
              {[
                "全部",
                "全部覆盖",
                "部分覆盖",
                "暂无候选",
                "未核对",
                "正确",
                "错误",
                "资源待补取",
              ].map((f) => (
                <option key={f}>{f}</option>
              ))}
            </select>
          </div>
          {!filtered.length && (
            <p>
              当前筛选没有匹配歌曲。
              <Button variant="ghost" onClick={() => F("全部")}>
                显示全部
              </Button>
            </p>
          )}
          {filtered.map((i) => {
            const { values, reasons, sources } = i.stages[3];
            const rejected = !covered(i) && i.ranking[0];
            const fieldsToCheck = [
              ...new Set([
                "artist",
                "album",
                "year",
                "discNumber",
                "track",
                ...i.targets,
              ]),
            ].filter((k) => i.targets.includes(k) || i.local[k]);
            return (
              <div className="trial-item" key={i.track}>
                {view.state === "已固定" && selecting && (
                  <input
                    type="checkbox"
                    aria-label={"选择 " + i.local.title}
                    checked={selected.includes(i.track)}
                    onChange={(e) =>
                      S(
                        e.target.checked
                          ? [...selected, i.track]
                          : selected.filter((t) => t !== i.track),
                      )
                    }
                  />
                )}
                <details>
                  <summary>
                    <span>
                      <strong>{i.local.title || "未知曲名"}</strong>
                      <small>{i.local.artist || "未知歌手"}</small>
                    </span>
                    <span>{coverage(i)}</span>
                    <span className={i.verdict === "错误" ? "danger" : "muted"}>
                      {i.status === "未选中" ? "未选中" : i.verdict}
                    </span>
                  </summary>
                  {i.diagnostic.labelReview && (
                    <p>{displayNote(i.diagnostic.labelReview)}</p>
                  )}
                  <table className="trial-fields">
                    <thead>
                      <tr>
                        <th>字段</th>
                        <th>原始资料</th>
                        <th>匹配结果</th>
                      </tr>
                    </thead>
                    <tbody>
                      {fieldsToCheck.map((k) => (
                        <tr key={k}>
                          <td>{label(k)}</td>
                          <td>{fieldValue(k, i.local[k])}</td>
                          <td>
                            {values[k] ? (
                              <>
                                {fieldValue(k, values[k])}
                                <small>{displayNote(sources[k])}</small>
                              </>
                            ) : i.targets.includes(k) ? (
                              displayNote(reasons[k]) || "无候选"
                            ) : (
                              "—"
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {rejected && i.status !== "未选中" && (
                    <p className="muted">
                      未采纳的首选结果（{displayNote(rejected.source)}）
                      {Object.entries(rejected.values)
                        .map(([k, v]) => label(k) + " " + v)
                        .join("、")}
                    </p>
                  )}
                  {view.state === "完成" && i.status !== "未选中" && (
                    <div className="trial-actions">
                      {!!i.diagnostic.resourcePending?.length &&
                        i.diagnostic.resourceSource && (
                          <Button
                            variant="outline"
                            disabled={busy}
                            onClick={() => fetchResource(i)}
                          >
                            授权补取
                            {i.diagnostic.resourcePending.map(label).join("、")}
                            　{i.diagnostic.resourceSource}
                          </Button>
                        )}
                      {(covered(i) > 0 ||
                        i.ranking.length > 0 ||
                        i.verdict !== "未核对") && (
                        <>
                          <span>人工核对</span>
                          {["正确", "错误", "未核对"].map((verdict) => (
                            <Button
                              key={verdict}
                              variant={
                                verdict === i.verdict ? "primary" : "outline"
                              }
                              disabled={busy || i.verdict === verdict}
                              job={() =>
                                update("judge", { track: i.track, verdict })
                              }
                            >
                              {verdict}
                            </Button>
                          ))}
                        </>
                      )}
                    </div>
                  )}
                </details>
              </div>
            );
          })}
        </>
      )}
    </section>
  );
}
