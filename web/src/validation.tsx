import { useEffect, useRef, useState } from "react";
import { api, when } from "./api";
import { Button, notify } from "./ui";

type Values = Record<string, string>;
type Stage = {
  values: Values;
  reasons: Values;
  sources: Values;
  added: string[];
  lost: string[];
  conflicts: string[];
};
type Item = {
  diagnostic: {
    recordings: number;
    releases: number;
    hints: Values;
    tags?: string[];
    alias?: string;
    support?: string[];
    previous: Values;
    delta: { added: string[]; lost: string[]; changed: string[] };
    resourcePending?: string[];
    resourceSource?: string;
    resourceReasons?: Values;
    structure?: string;
    changes?: string[];
    v416?: Values;
    labelReview?: string;
    interaction?: Record<string, Values>;
    v418?: Values;
    changes418?: string[];
    v417?: Values;
    changes417?: string[];
    directory?: Values;
    directoryReason?: string;
    pattern?: string;
    peerReason?: string;
    peerMembers?: Values;
    layoutNote?: string;
    titleNote?: string;
    summaryTrack?: string;
    trackSource?: string;
  };
  track: number;
  local: Values;
  targets: string[];
  status: string;
  reason: string;
  gained: string[];
  stages: Stage[];
  verdict: string;
  ids: Record<string, Values>;
  albums: {
    source?: string;
    status: string;
    exceptions?: Values;
    trackPolicy?: string;
    weakTracks?: number;
    combined?: string;
    combinedAccepted?: boolean;
    offset?: string;
    error?: string;
    score?: number;
  }[];
  ranking: {
    origin: string;
    rank: number;
    source: string;
    score: number;
    albumScore?: number;
    aligned: boolean;
    similarity?: number;
    values: Values;
    conflicts: string[];
    normalized: string[];
    blocked: Values;
    id: string;
    release?: string;
    group?: string;
    isrcs?: string[];
  }[];
};
type Comparison = {
  values: number;
  added: number;
  lost: number;
  changed: number;
};
type Summary = {
  combinations?: Record<string, Comparison>;
  directory418?: Comparison;
  delta418?: Omit<Comparison, "values">;
  algorithm: string;
  tags: Record<string, number>;
  fieldReasons: Record<string, number>;
  resourceReasons?: Record<string, number>;
  peerSummary?: {
    excluded?: Record<string, number>;
    groups: Record<string, number>;
    members: Record<string, number>;
  };
  directoryReasons?: Record<string, number>;
  count: number;
  writes: number;
  stats: Record<string, number>;
  rates: Record<string, [number, number, number | null]>;
  steps: Record<string, number>[];
};
type Result = { state: string; trial: number; items: Item[]; report: Summary };
type Receipt = { state: "busy" | "done" | "error"; text: string };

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
    : "候选字段与上次显示一致";
}
const steps = ["A · 旧版", "B · 专辑", "C · 标识", "D · 指纹与交叉核对"];
const checks = [
  "本版新增或调整",
  "目录贡献",
  "联合减少或改值",
  "疑似原始标签错误",
  "目录一致无新增",
  "目录证据冲突",
  "目录证据不足",
  "目录待核对",
  "发行分组贡献",
  "碟轨映射贡献",
  "曲名异名待核对",
  "同专快照贡献",
  "多发行共有字段",
  "时长补偿佐证",
  "疑似标签错配",
  "同版封面复用",
  "多来源一致候选",
  "多发行字段一致",
  "歌手别名待验证",
  "整专轨号异常",
  "整专时长系统性偏差",
  "有候选但证据不足",
  "资源待补取",
];
function deltaKeys(i: Item) {
  const { added, lost, changed } = i.diagnostic.delta;
  return [...added, ...lost, ...changed];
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
/** 将固定样本、授权采集和纯离线回放分开操作。 */
export function Validation({
  scope,
  batch,
  fields,
}: {
  scope: string;
  batch: number;
  fields: Values;
}) {
  const [list, L] = useState<{ id: number; state: string; stamp: number }[]>(
      [],
    ),
    [view, V] = useState<Result>(),
    [filter, F] = useState("全部"),
    [count, C] = useState(50),
    [selected, S] = useState<number[]>([]),
    [progress, P] = useState(""),
    [receipt, setReceipt] = useState<Receipt>(),
    [opt, O] = useState({
      albums: false,
      ids: false,
      fingerprint: false,
      seconds: 120,
      mib: 32,
    });
  const call = (action: string, extra = {}) =>
    api("validation", {
      scope,
      batch,
      action,
      trial: view?.trial || 0,
      ...extra,
    });
  const request = useRef(0);
  const replaying = receipt?.state === "busy";
  async function load(trial: number) {
    const id = ++request.current;
    setReceipt(undefined);
    const result: Result = await call("view", { trial });
    if (request.current !== id) return;
    V(result);
    S(result.items.map((i) => i.track));
    F("全部");
    P("");
  }
  async function replay(current: Result) {
    const id = ++request.current;
    setReceipt({
      state: "busy",
      text: "正在离线回放验证 #" + current.trial + "，使用已保存的证据…",
    });
    try {
      const result: Result = await call("view", { trial: current.trial });
      if (id !== request.current) return;
      const changes = candidateChanges(current, result);
      V(result);
      setReceipt({
        state: "done",
        text:
          "离线回放完成 · 验证 #" +
          result.trial +
          " · " +
          new Date().toLocaleTimeString("zh-CN", { hour12: false }) +
          " · " +
          result.items.length +
          " 首 · " +
          changes +
          "。本次未联网，未写入歌曲。",
      });
    } catch (error) {
      if (id !== request.current) return;
      setReceipt({
        state: "error",
        text: "离线回放失败，仍显示上次结果。请重试。" + String(error),
      });
    }
  }
  async function refresh() {
    const id = ++request.current;
    setReceipt(undefined);
    const rows = await call("list");
    if (id !== request.current) return;
    L(rows);
    if (rows.length) await load(rows[0].id);
  }
  const running = view?.state === "运行中";
  useEffect(() => {
    if (!running) return;
    let closed = false;
    const timer = setInterval(async () => {
      try {
        const r = await call("progress");
        if (closed) return;
        P(r.done + " / " + r.total + " 首");
        if (r.state !== "运行中") await load(view!.trial);
      } catch (e) {
        clearInterval(timer);
        notify(String(e));
      }
    }, 1800);
    return () => {
      closed = true;
      clearInterval(timer);
    };
  }, [running, view?.trial]);
  const label = (k: string) =>
    fields[k] || ({ duration: "时长", title: "曲名" } as Values)[k] || k;
  const show = (values: Values) =>
    Object.entries(values)
      .map(([k, v]) => label(k) + " " + v)
      .join(" · ");
  const stats = view?.report.stats || {};
  async function fetchResource(i: Item) {
    const source = i.diagnostic.resourceSource;
    const targets = i.diagnostic.resourcePending;
    if (
      !targets ||
      !source ||
      !confirm(
        "授权向 " +
          source +
          " 发送《" +
          i.local.title +
          "》的平台标识，联网读取一次详情并检查" +
          targets.map(label).join("、") +
          "？仅在验证任务保存校验摘要，不写入歌曲。",
      )
    )
      return;
    const id = ++request.current;
    setReceipt({
      state: "busy",
      text: "正在补取《" + i.local.title + "》的资源…",
    });
    try {
      const next: Result = await call("resources", {
        track: i.track,
        consent: true,
        resource_source: source,
      });
      if (id !== request.current) return;
      V(next);
      const result = next.items.find((x) => x.track === i.track);
      const count = targets.filter((k) => result?.stages[3].values[k]).length;
      setReceipt({
        state: "done",
        text:
          "《" +
          i.local.title +
          "》补取完成，" +
          count +
          " / " +
          targets.length +
          " 项通过校验。未写入歌曲。",
      });
      if (filter === "资源待补取") F("全部");
    } catch (e) {
      if (id !== request.current) return;
      setReceipt({
        state: "error",
        text: "补取失败，保留上次结果。" + String(e),
      });
      throw e;
    }
  }
  async function capturePeers(current: Result) {
    if (
      !confirm(
        "读取当前分区同专辑的本地曲目信息并附加到此验证任务？只补充尚未保存的专辑快照，不联网，不改写歌曲。",
      )
    )
      return;
    const id = ++request.current;
    setReceipt({ state: "busy", text: "正在核对同专辑曲目并离线回放…" });
    try {
      const next: Result = await call("peers", { consent: true });
      if (id !== request.current) return;
      V(next);
      const count =
        (next.report.stats.peerStored ?? next.report.stats.peerCount ?? 0) -
        (current.report.stats.peerStored ??
          current.report.stats.peerCount ??
          0);
      setReceipt({
        state: "done",
        text:
          (count < 0 ? "本次复核后可用快照减少 " : "新增同专快照 ") +
          Math.abs(count) +
          " 首 · " +
          candidateChanges(current, next) +
          "。未联网，未写入歌曲。",
      });
    } catch (e) {
      if (id === request.current)
        setReceipt({
          state: "error",
          text: "补充快照失败，保留上次结果。" + String(e),
        });
    }
  }
  async function captureDirectories(current: Result, lookup: boolean) {
    if (
      !confirm(
        lookup
          ? "对缺少完整目录证据的样本，使用当前账号向极音乐查询 getSong 详情？只保存解析结果与匿名目录标识，不下载音频，不访问外部曲库，不改写歌曲。"
          : "使用已有父目录索引核对样本？不联网，不读取音频，仅保存可核对的目录信息。",
      )
    )
      return;
    const id = ++request.current;
    setReceipt({
      state: "busy",
      text: lookup ? "正在核对文件身份与目录层级…" : "正在核对本地目录索引…",
    });
    try {
      const next: Result = await call("directories", { consent: true, lookup });
      if (id !== request.current) return;
      V(next);
      const n =
        (next.report.stats.directoryCount || 0) -
        (current.report.stats.directoryCount || 0);
      setReceipt({
        state: "done",
        text:
          (lookup ? "新增完整路径解析 " + n + " 首" : "已核对本地父目录索引") +
          " · " +
          candidateChanges(current, next) +
          "。详见采集诊断，未写入歌曲。",
      });
    } catch (e) {
      if (id === request.current)
        setReceipt({
          state: "error",
          text: "目录采集失败，保留上次结果。" + String(e),
        });
    }
  }
  const counts = (values: Record<string, number> = {}) =>
    Object.entries(values)
      .map(([key, n]) => key + " " + n)
      .join(" · ") || "暂无记录";
  const filtered = view?.items.filter(
    (i) =>
      filter === "全部" ||
      i.diagnostic.tags?.includes(filter) ||
      (filter === "相对 v0.4.14 变化" && deltaKeys(i).length > 0) ||
      (filter === "碟号待复核" && !!i.diagnostic.hints.discNumber) ||
      (filter === "轨号来源差异" && !!i.diagnostic.summaryTrack) ||
      (filter === "新增可靠候选"
        ? i.gained.length
        : filter === "仍需复核"
          ? Object.keys(i.stages[3].reasons).length
          : filter === "错配"
            ? i.verdict === "错误"
            : i.status === filter),
  );
  return (
    <details
      className="trial"
      onToggle={(e) => {
        if (e.target === e.currentTarget && e.currentTarget.open)
          refresh().catch((e) => notify(String(e)));
      }}
    >
      <summary>音频指纹与专辑验证</summary>
      <p>
        打开验证任务时自动回放。点击「离线回放」可用当前算法重新计算，不会重新读取音频或改写歌曲。
      </p>
      <div className="trial-actions">
        <select
          aria-label="样本数量"
          value={count}
          onChange={(e) => C(Number(e.target.value))}
        >
          {[50, 75, 100].map((n) => (
            <option key={n} value={n}>
              {n} 首
            </option>
          ))}
        </select>
        <Button
          disabled={running || replaying}
          job={async () => {
            await call("create", { count });
            await refresh();
          }}
        >
          固定样本
        </Button>
        {!!list.length && (
          <select
            aria-label="验证任务"
            disabled={replaying}
            value={view?.trial || ""}
            onChange={(e) =>
              load(Number(e.target.value)).catch((e) => notify(String(e)))
            }
          >
            {list.map((r) => (
              <option key={r.id} value={r.id}>
                验证 #{r.id} · {when(r.stamp)}
              </option>
            ))}
          </select>
        )}
        {view && (
          <Button
            variant="outline"
            disabled={running || replaying}
            job={() => replay(view)}
          >
            离线回放
          </Button>
        )}
        {view?.state === "完成" && (
          <Button
            variant="outline"
            disabled={replaying}
            job={() => capturePeers(view)}
          >
            补充同专快照
          </Button>
        )}
        {view?.state === "完成" && (
          <>
            <Button
              variant="outline"
              disabled={replaying}
              job={() => captureDirectories(view, false)}
            >
              核对本地目录
            </Button>
            <Button
              variant="outline"
              disabled={replaying}
              job={() => captureDirectories(view, true)}
            >
              补充目录证据
            </Button>
          </>
        )}
      </div>
      {receipt && (
        <div
          className={"trial-receipt " + receipt.state}
          role={receipt.state === "error" ? "alert" : "status"}
        >
          {receipt.text}
        </div>
      )}
      {view && (
        <>
          <h3>
            验证 #{view.trial} · {view.state} {progress}
          </h3>
          {view.state === "已固定" && (
            <>
              <p>
                已选 {selected.length} / {view.items.length}{" "}
                首。指纹识别需要已保存的极音乐账号和启用的
                AcoustID。按需读取选中歌曲，优先检查标签。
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
                      秒{" "}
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
                      MiB{" "}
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
                    replaying ||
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
                      await call("start", { ...opt, selected, consent: true });
                      await load(view.trial);
                    }
                  }}
                >
                  授权并开始验证
                </Button>
              </div>
            </>
          )}
          {running && (
            <Button
              variant="outline"
              job={async () => {
                await call("cancel");
                await load(view.trial);
              }}
            >
              取消验证
            </Button>
          )}
          {["退避", "已取消", "中断", "授权失效"].includes(view.state) && (
            <Button
              disabled={replaying}
              job={async () => {
                if (confirm("按原样本和授权范围恢复联网验证？")) {
                  await call("resume");
                  await load(view.trial);
                }
              }}
            >
              继续验证
            </Button>
          )}
          <p>
            <strong>相对旧版新增可靠候选 {stats.gained || 0} 项</strong>
            　实际写入 {view.report.writes} 项　仍需复核 {stats.review || 0} 项
          </p>
          <p>
            算法 v{view.report.algorithm} · 跨发行碟号待复核 {stats.hints || 0}{" "}
            项（未计入可靠候选） · 轨号来源差异 {stats.trackDifferences || 0} 首
          </p>
          <details>
            <summary>
              采集诊断 · 已保存同专快照 {stats.peerStored || 0} 首 ·
              完整路径解析 {stats.directoryCount || 0} 首
            </summary>
            <p>专辑分组 · {counts(view.report.peerSummary?.groups)}</p>
            <p>邻曲排除字段 · {counts(view.report.peerSummary?.excluded)}</p>
            <p>同专成员 · {counts(view.report.peerSummary?.members)}</p>
            <p>
              快照结果隔离 {stats.peerConflict || 0} 首 ·
              部分证据不单独用于采纳。
            </p>
            <p>
              歌手目录 {stats.directoryArtist || 0} 首 · 专辑目录{" "}
              {stats.directoryAlbum || 0} 首 · 文件轨号 {stats.fileTrack || 0}{" "}
              首
            </p>
            <p>目录核对 · {counts(view.report.directoryReasons)}</p>
          </details>
          <details>
            <summary>
              与 v0.4.18 算法对照 · 新增 {view.report.delta418?.added || 0} ·
              减少 {view.report.delta418?.lost || 0} · 改值{" "}
              {view.report.delta418?.changed || 0}
            </summary>
            <p>同批证据独立重算，增减和改值均相对原始组。</p>
            {Object.entries(view.report.combinations || {}).map(([name, c]) => (
              <p key={name}>
                {name} · 候选 {c.values} 项 · 新增 {c.added} · 减少 {c.lost} ·
                改值 {c.changed}
              </p>
            ))}
            {view.report.directory418 && (
              <p>
                联合结果对比 v0.4.18 仅目录组（{view.report.directory418.values}{" "}
                项） · 新增 {view.report.directory418.added} · 减少{" "}
                {view.report.directory418.lost} · 改值{" "}
                {view.report.directory418.changed}
              </p>
            )}
            <p>
              与 v0.4.17 算法对照 · 新增 {stats.added417 || 0} · 减少{" "}
              {stats.lost417 || 0} · 改值 {stats.changed417 || 0}
            </p>
            <p>
              目录贡献 {stats.directoryAdded || 0} 项 · 发行分组{" "}
              {stats.grouped || 0} 项 · 碟轨映射 {stats.layout || 0} 项
            </p>
            <p>
              与 v0.4.16 算法对照 · 新增 {stats.versionAdded || 0} · 减少{" "}
              {stats.versionLost || 0} · 改值 {stats.versionChanged || 0}
            </p>
            <p>
              同专快照 {stats.peerCount || 0} 首，贡献 {stats.peerAdded || 0} 项
              · 多发行共有 {stats.commonAdded || 0} 项（其中时长补偿佐证{" "}
              {stats.offsetAdded || 0} 项） · 封面复用 {stats.coverReused || 0}{" "}
              项
            </p>
            <p>
              与 v0.4.14 算法对照 · 新增 {stats.deltaAdded || 0} · 减少{" "}
              {stats.deltaLost || 0} · 改值 {stats.deltaChanged || 0}
            </p>
            <p>
              同一批原始证据重算。D 阶段中指纹新增 {stats.fingerprintAdded || 0}{" "}
              项，交叉核对及授权补取新增 {stats.supplement || 0} 项。已补取{" "}
              {stats.resourceQueries || 0} 首。
            </p>
            <div className="trial-actions">
              {["相对 v0.4.14 变化", ...checks].map((name) => (
                <Button key={name} variant="outline" onClick={() => F(name)}>
                  {name} ·{" "}
                  {name === "相对 v0.4.14 变化"
                    ? view.items.filter((i) => deltaKeys(i).length).length
                    : view.report.tags[name] || 0}{" "}
                  首
                </Button>
              ))}
            </div>
          </details>
          <details>
            <summary>未采纳原因 · 按字段统计</summary>
            <p>
              歌词与封面 ·{" "}
              {Object.entries(view.report.resourceReasons || {})
                .map(([reason, n]) => reason + " " + n + " 项")
                .join(" · ") || "无待复核资源"}
            </p>
            <ul>
              {Object.entries(view.report.fieldReasons)
                .sort((a, b) => b[1] - a[1])
                .map(([reason, count]) => (
                  <li key={reason}>
                    {reason} · {count} 项
                  </li>
                ))}
            </ul>
          </details>
          <div className="trial-grid">
            {view.report.steps.map((s, i) => (
              <div key={i}>
                <strong>{steps[i]}</strong>
                <br />
                {s.values} 项 · 新增 {s.added} · 失去 {s.lost} · 冲突{" "}
                {s.conflicts}
              </div>
            ))}
          </div>
          <p>
            原任务采集统计（不含离线回放） · 缓存 {stats.cache || 0} 首 ·
            已有标识查询 {stats.identifiers || 0} 首 · 生成指纹{" "}
            {stats.generated || 0} 首 ·{" "}
            {((stats.bytes || 0) / 1048576).toFixed(2)} MiB ·{" "}
            {((stats.ms || 0) / 1000).toFixed(1)} 秒
          </p>
          <div className="trial-grid">
            {Object.entries(view.report.rates).map(([name, [a, b, p]]) => (
              <div key={name}>
                {name} {a} / {b} · {p === null ? "未验证" : p + "%"}
              </div>
            ))}
          </div>
          <div className="trial-actions">
            <Button
              variant="outline"
              job={async () =>
                download(await call("report"), "validation-" + view.trial)
              }
            >
              导出脱敏汇总
            </Button>
            <Button
              variant="outline"
              job={async () => {
                if (
                  confirm(
                    "仅限本地使用。回放包含曲名、原始候选和标签，请勿公开。确认导出？",
                  )
                )
                  download(
                    await call("package", { consent: true }),
                    "local-replay-" + view.trial,
                  );
              }}
            >
              授权导出回放包
            </Button>
            <select
              aria-label="验证结果筛选"
              value={filter}
              onChange={(e) => F(e.target.value)}
            >
              {[
                ...new Set([
                  "全部",
                  "新增可靠候选",
                  "仍需复核",
                  "碟号待复核",
                  "轨号来源差异",
                  "相对 v0.4.14 变化",
                  ...checks,
                  "错配",
                  ...view.items.map((i) => i.status),
                ]),
              ].map((f) => (
                <option key={f}>{f}</option>
              ))}
            </select>
          </div>
          {filtered?.length === 0 && (
            <p>
              当前筛选没有匹配歌曲。
              <Button variant="outline" onClick={() => F("全部")}>
                显示全部
              </Button>
            </p>
          )}
          {filtered?.map((i) => (
            <div className="trial-item" key={i.track}>
              {view.state === "已固定" && (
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
                  {i.local.title || "未知曲名"} · {i.reason} · {i.status} · 新增{" "}
                  {i.gained.length} 项 {i.verdict}
                </summary>
                <p>本地 · {show(i.local)}</p>
                {i.diagnostic.tags?.length ? (
                  <p>{i.diagnostic.tags.join(" · ")}</p>
                ) : null}
                {i.diagnostic.structure && <p>{i.diagnostic.structure}</p>}
                {i.diagnostic.resourceReasons && (
                  <p>资源资格 · {show(i.diagnostic.resourceReasons)}</p>
                )}
                {i.diagnostic.peerReason && (
                  <details>
                    <summary>同专快照 · {i.diagnostic.peerReason}</summary>
                    {Object.entries(i.diagnostic.peerMembers || {}).map(
                      ([t, reason]) => (
                        <p key={t}>
                          曲目 #{t} · {reason}
                        </p>
                      ),
                    )}
                  </details>
                )}
                {i.diagnostic.titleNote && <p>{i.diagnostic.titleNote}</p>}
                {i.diagnostic.layoutNote && <p>{i.diagnostic.layoutNote}</p>}
                {i.diagnostic.directoryReason && (
                  <>
                    <p>
                      目录核对 · {i.diagnostic.directoryReason}
                      {i.diagnostic.pattern &&
                        " · 已学习层级 " + i.diagnostic.pattern}
                    </p>
                    {Object.entries(i.diagnostic.directory || {}).map(
                      ([k, value]) => (
                        <p key={k}>
                          {k === "range"
                            ? "收录范围"
                            : k === "indexLabel"
                              ? "父目录"
                              : label(k)}{" "}
                          · 目录 {value} · 本地 {i.local[k] || "—"} · 候选{" "}
                          {i.stages[3].values[k] || "—"}
                        </p>
                      ),
                    )}
                  </>
                )}
                {i.diagnostic.labelReview && (
                  <p role="note">
                    <strong>疑似原始标签错误</strong> ·{" "}
                    {i.diagnostic.labelReview}。下方人工核对仅记录整首判断。
                  </p>
                )}
                {Object.entries(i.diagnostic.interaction || {}).map(
                  ([branch, values]) => (
                    <p key={branch}>
                      {branch}与联合结果有差异 ·{" "}
                      {Object.entries(values)
                        .map(
                          ([field, source]) =>
                            label(field) + "（" + source + "）",
                        )
                        .join("、")}
                    </p>
                  ),
                )}
                {(i.diagnostic.changes418 || []).map((k) => (
                  <p key={"v418" + k}>
                    相对 v0.4.18 · {label(k)}　
                    {i.diagnostic.v418?.[k] || "无候选"} →{" "}
                    {i.stages[3].values[k] || "无候选"} ·{" "}
                    {i.stages[3].sources[k] || i.stages[3].reasons[k]}
                  </p>
                ))}
                {(i.diagnostic.changes417 || []).map((k) => (
                  <p key={"v417" + k}>
                    相对 v0.4.17 · {label(k)}　
                    {i.diagnostic.v417?.[k] || "无候选"} →{" "}
                    {i.stages[3].values[k] || "无候选"} ·{" "}
                    {i.stages[3].sources[k] || i.stages[3].reasons[k]}
                  </p>
                ))}
                {(i.diagnostic.changes || []).map((k) => (
                  <p key={"current" + k}>
                    相对 v0.4.16 · {label(k)}　
                    {i.diagnostic.v416?.[k] || "无候选"} →{" "}
                    {i.stages[3].values[k] || "无候选"} ·{" "}
                    {i.stages[3].sources[k] || i.stages[3].reasons[k]}
                  </p>
                ))}
                {deltaKeys(i).length > 0 && <p>相对 v0.4.14 的变化</p>}
                {deltaKeys(i).map((k) => (
                  <p key={k}>
                    <strong>{label(k)}</strong>　
                    {i.diagnostic.previous[k] || "无候选"} →{" "}
                    {i.stages[3].values[k] || "无候选"} ·{" "}
                    {i.stages[3].sources[k] || i.stages[3].reasons[k]}
                  </p>
                ))}
                {i.diagnostic.alias && <p>{i.diagnostic.alias}</p>}
                {i.diagnostic.support && (
                  <p>
                    同专辑、同年、同轨佐证 · {i.diagnostic.support.join("、")}
                  </p>
                )}
                {view.state === "完成" && i.diagnostic.resourcePending && (
                  <Button
                    variant="outline"
                    disabled={replaying}
                    job={() => fetchResource(i)}
                  >
                    授权补取{i.diagnostic.resourcePending.map(label).join("、")}{" "}
                    · {i.diagnostic.resourceSource}
                  </Button>
                )}
                <p>
                  匹配录音 {i.diagnostic.recordings} 个 · 可比发行{" "}
                  {i.diagnostic.releases} 个
                </p>
                {i.diagnostic.hints.discNumber && (
                  <p>
                    <strong>碟号待复核</strong> · 可比发行均标为第{" "}
                    {i.diagnostic.hints.discNumber} 碟，具体发行未确定。
                  </p>
                )}
                {i.diagnostic.summaryTrack && (
                  <p>
                    轨号来源差异 · 整专摘要 {i.diagnostic.summaryTrack} ·
                    单曲快照 {i.local.track || "缺失"}（
                    {i.diagnostic.trackSource}）
                  </p>
                )}
                {Object.entries(i.ids).map(([s, v]) => (
                  <p key={s}>
                    {s} · {show(v)}
                  </p>
                ))}
                {i.albums.map((a, n) => (
                  <p key={n}>
                    专辑 · {a.source} {a.status} {a.score} {a.error}{" "}
                    {a.exceptions?.[i.track]}
                    {a.weakTracks
                      ? " · 摘要轨号冲突 " + a.weakTracks + " 首 "
                      : ""}
                    {a.trackPolicy}
                    {a.combined && (
                      <>
                        <br />
                        {a.combined} ·{" "}
                        {a.combinedAccepted
                          ? "通过整专校验"
                          : "仅诊断，缺少独立快照"}
                      </>
                    )}
                    {a.offset && (
                      <>
                        <br />
                        {a.offset}
                      </>
                    )}
                  </p>
                ))}
                {i.stages.map((s, n) => (
                  <p key={n}>
                    <strong>{steps[n]}</strong>　
                    {i.targets
                      .map(
                        (k) =>
                          label(k) +
                          " " +
                          (s.values[k]
                            ? s.values[k] + " (" + s.sources[k] + ")"
                            : s.reasons[k]),
                      )
                      .join(" · ")}
                  </p>
                ))}
                {i.ranking.map((r) => (
                  <p key={r.rank}>
                    #{r.rank} {r.origin} · {r.source} · {r.score} 分{" "}
                    {r.albumScore && "· 专辑 " + r.albumScore}{" "}
                    {r.aligned && "曲序一致"}{" "}
                    {r.normalized.length > 0 &&
                      "比较归一 · " + r.normalized.join("、") + " "}
                    {r.similarity && "指纹 " + r.similarity}　{show(r.values)}　
                    {r.conflicts.join("、")} {show(r.blocked)}
                    <br />
                    录音 {r.id} {r.release && "发行 " + r.release}{" "}
                    {r.group && "发行组 " + r.group} {r.isrcs?.join("、")}
                  </p>
                ))}
                {view.state === "完成" &&
                  i.status !== "未选中" &&
                  i.ranking.length > 0 && (
                    <div className="trial-actions">
                      人工核对{" "}
                      {["正确", "错误", "未核对"].map((verdict) => (
                        <Button
                          key={verdict}
                          variant="outline"
                          disabled={replaying || i.verdict === verdict}
                          job={async () =>
                            V(await call("judge", { track: i.track, verdict }))
                          }
                        >
                          {verdict}
                        </Button>
                      ))}
                    </div>
                  )}
              </details>
            </div>
          ))}
        </>
      )}
    </details>
  );
}
