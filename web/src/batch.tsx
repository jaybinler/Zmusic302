import { useState, useEffect, useRef } from "react";
import { Replay, Mode } from "./replay";
import { api, messages, requestId, when } from "./api";
import { Button, Panel, notify } from "./ui";
import { Song, keys, type Source } from "./online";

type Track = {
  sid: string;
  title: string;
  artist: string;
  album: string;
  albumKey: string;
  folder?: string;
  label?: string;
};
const actionable = [
  "待复核",
  "待补查",
  "等待重试",
  "重试已结束",
  "来源不可用",
  "无匹配",
];
type Item = {
  sid: string;
  title: string;
  fields: string[];
  reason: string;
  state: string;
};
type View = {
  retries: number[];
  scans: number[];
  atReview: number;
  jobs: {
    id: number;
    state: string;
    stamp: number;
    ended: number;
    reason: string;
  }[];
  batch: number;
  counts: Record<string, number>;
  items: Item[];
  more: boolean;
  options: {
    dispatch?: boolean;
    parent?: number;
    retryOf?: number;
    automaticRetry?: boolean;
    scan?: number;
    details?: string[];
    search?: string[];
    mode?: string;
    sources: string[];
    auto: boolean;
    delay: number;
  };
};
type Preview = {
  policy: { name: string };
  request_id: string;
  total: number;
  pending: number;
  skipped: Record<string, number>;
  counts: Record<string, number>;
  token: string;
  sources: string[];
};
const initial = { status: "", page: 0, source: "", score: 0, conflict: "" };
const labels: Record<string, string> = {
  pause: "暂停",
  resume: "继续",
  cancel: "取消任务",
  retry: "重试失败项",
  rollback: "回退本批次",
};

/** 在当前账号分区中预览范围、操作持久队列并打开单曲复核。 */
export function Batch({
  scope,
  fields,
  settings,
  seed = 0,
  scan = 0,
  scanQuery = "",
  scanChange = "",
  scanField = "",
  selected = [],
  album = "",
  reviewSid = "",
  open,
  changed,
}: {
  seed?: number;
  scan?: number;
  scanQuery?: string;
  scanChange?: string;
  scanField?: string;
  selected?: string[];
  album?: string;
  reviewSid?: string;
  open: (target: string, id?: number) => void;
  changed: () => void;
  scope: string;
  fields: Record<string, string>;
  settings: () => void;
}) {
  const [tracks, T] = useState<Track[]>([]),
    [sources, S] = useState<Source[]>([]),
    [params, P] = useState({
      fields: [...keys] as string[],
      folder: "",
      album,
      scan,
      scan_query: scanQuery,
      scan_change: scanChange,
      scan_field: scanField,
      selected: !!selected.length,
      ids: selected,
      incremental: true,
      auto: false,
      album_search: false,
      mode: "smart",
      delay: 2,
    }),
    [query, Q] = useState(""),
    [preview, V] = useState<Preview>(),
    [view, D] = useState<View>(),
    [batch, B] = useState(seed),
    [filters, F] = useState<typeof initial>(() => {
      if (!seed) return initial;
      const key = "batchFilters:" + scope + ":" + seed;
      try {
        const stored = sessionStorage.getItem(key);
        sessionStorage.removeItem(key);
        return stored ? JSON.parse(stored) : initial;
      } catch {
        return initial;
      }
    }),
    [picked, pick] = useState<string[]>([]),
    [review, R] = useState<Item | undefined>(
      reviewSid
        ? { sid: reviewSid, title: "", fields: [], reason: "", state: "待复核" }
        : undefined,
    ),
    [error, E] = useState(""),
    [tick, update] = useState(0);
  const serial = useRef(0),
    previewSeq = useRef(0);
  const call = (action: string, extra: object = {}) =>
    api("batch", { action, scope, ...extra });
  useEffect(() => {
    if (!scope) return;
    let active = true;
    Promise.all([
      seed ? Promise.resolve([]) : call("options"),
      api("online", { action: "overview" }),
    ])
      .then(([t, s]) => {
        if (active) {
          T(t);
          S(s.sources);
        }
      })
      .catch((e) => {
        if (active) E(String(e));
      });
    return () => {
      active = false;
    };
  }, [scope]);
  useEffect(() => {
    if (!scope || !seed) return;
    const persist = () =>
      sessionStorage.setItem(
        "batchFilters:" + scope + ":" + seed,
        JSON.stringify(filters),
      );
    window.addEventListener("pagehide", persist);
    let timer: number;
    const id = ++serial.current;
    async function refresh() {
      try {
        const v: View = await call("view", { batch, ...filters });
        if (id !== serial.current) return;
        D(v);
        E("");
        if (v.jobs.some((j) => j.id === batch && j.state === "运行中"))
          timer = window.setTimeout(refresh, 2000);
      } catch (e) {
        if (id === serial.current) E(String(e));
      }
    }
    refresh();
    return () => {
      window.removeEventListener("pagehide", persist);
      serial.current++;
      clearTimeout(timer);
    };
  }, [scope, batch, filters, tick]);
  if (!scope) return <Panel title="批量补全">请先选择有曲目的账号分区。</Panel>;
  const folders = new Map<string, string>(),
    albums = new Map<string, string>();
  const subset = tracks.filter((t) => {
    if (t.folder) folders.set(t.folder, t.label + "　" + t.folder.slice(0, 6));
    if (t.albumKey) albums.set(t.albumKey, t.album + "　" + t.artist);
    return (
      (!params.folder || params.folder === t.folder) &&
      (!params.album || params.album === t.albumKey) &&
      [t.title, t.artist, t.sid]
        .join(" ")
        .toLowerCase()
        .includes(query.toLowerCase())
    );
  });
  const checked = (list: string[], value: string) =>
    list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
  const change = (v: Partial<typeof params>) => {
    previewSeq.current++;
    V(undefined);
    P({ ...params, ...v, selected: params.selected || !!v.ids?.length });
  };
  const name = (id: string) => sources.find((s) => s.id === id)?.name || id;
  const select = (id: number) => {
    R(undefined);
    pick([]);
    B(id);
    F(initial);
    update((x) => x + 1);
  };
  const job = view?.jobs.find((j) => j.id === view.batch);
  const counts = view?.counts || {},
    total = Object.values(counts).reduce((a, b) => a + b, 0);
  const done = total - (counts["待执行"] || 0) - (counts["已取消"] || 0);
  const pending = job && ["暂停", "中断"].includes(job.state);
  const closed = job && ["完成", "已取消"].includes(job.state);
  async function control(action: string, sid = "") {
    if (!job) return;
    let token = "";
    if (action === "rollback") {
      const plan = await call("rollbackPreview", { batch: job.id });
      const reasons = Object.entries(plan.reasons)
        .map(([k, n]) => k + " " + n + " 项")
        .join("，");
      if (
        !confirm(
          "批次 #" +
            job.id +
            " 写入 " +
            plan.total +
            " 项，可回退 " +
            plan.allowed +
            " 项。" +
            reasons +
            "\n确认回退并结束该批次？",
        )
      )
        return;
      token = plan.token;
    }
    if (action === "cancel" && !confirm("取消剩余任务？已写入的字段会保留。"))
      return;
    const res = await call(action, { batch: job.id, sid, linked: true, token });
    if (action === "retry") {
      open("batch", res.batch);
      return;
    }
    if (action === "rollback")
      notify("已回退 " + res.changed + " 项，保护 " + res.protected + " 项");
    select(job.id);
    change({});
  }
  const filter = (v: Partial<typeof filters>) => {
    pick([]);
    R(undefined);
    F({ ...filters, page: 0, ...v });
  };
  return (
    <>
      {error && <p role="alert">{error}</p>}
      {!seed && (
        <Panel
          title="手动补全"
          action={
            <Button variant="outline" onClick={settings}>
              来源设置
            </Button>
          }
        >
          {!!params.scan && (
            <p>
              限定扫描 #{params.scan} 的缺失项 {params.scan_query}{" "}
              {params.scan_change} {fields[params.scan_field]}{" "}
              <Button variant="outline" onClick={() => change({ scan: 0 })}>
                切换到当前库
              </Button>
            </p>
          )}
          {params.selected && !params.ids.length && (
            <p>
              尚未选择歌曲。
              <Button
                variant="outline"
                onClick={() => {
                  previewSeq.current++;
                  P({ ...params, selected: false });
                  V(undefined);
                }}
              >
                使用当前筛选范围
              </Button>
            </p>
          )}
          <p>
            已启用{"　"}
            {sources
              .filter((s) => s.enabled)
              .map((s) => s.name)
              .join("、") || "请先启用检索来源"}
          </p>
          <div className="lib-bar">
            <select
              aria-label="批量目录"
              value={params.folder}
              onChange={(e) => change({ folder: e.target.value, ids: [] })}
            >
              <option value="">全部目录</option>
              {[...folders].map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <select
              aria-label="批量专辑"
              value={params.album}
              onChange={(e) => change({ album: e.target.value, ids: [] })}
            >
              <option value="">全部专辑</option>
              {[...albums].map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <label>
              每曲间隔（秒）{" "}
              <input
                type="number"
                min="1"
                max="60"
                value={params.delay}
                onChange={(e) => change({ delay: Number(e.target.value) })}
              />
            </label>
          </div>
          <details>
            <summary>
              指定曲目{"　"}
              {params.ids.length
                ? "已选 " + params.ids.length + " 首"
                : params.selected
                  ? "请勾选歌曲"
                  : "处理所选范围内全部曲目"}
            </summary>
            <p>
              目录按末级名称和标识区分。缺少目录记录的旧曲目需在扫描或浏览读取路径后才能按目录选择。
            </p>
            <div className="lib-bar">
              <input
                aria-label="筛选可勾选曲目"
                placeholder="筛选列表，不改变已选范围"
                value={query}
                onChange={(e) => Q(e.target.value)}
              />
              <Button variant="ghost" onClick={() => change({ ids: [] })}>
                清除勾选
              </Button>
            </div>
            <div className="lib-scroll">
              {subset.map((t) => (
                <div key={t.sid} className="lib-bar">
                  <label>
                    <input
                      type="checkbox"
                      checked={params.ids.includes(t.sid)}
                      onChange={() =>
                        change({ ids: checked(params.ids, t.sid) })
                      }
                    />{" "}
                    {t.title}　{t.artist}　{t.album}　{t.sid}
                  </label>
                </div>
              ))}
            </div>
          </details>
          <div className="lib-bar">
            <strong>缺失字段</strong>
            {keys.map((k) => (
              <label key={k}>
                <input
                  type="checkbox"
                  checked={params.fields.includes(k)}
                  onChange={() => change({ fields: checked(params.fields, k) })}
                />{" "}
                {fields[k]}
                {k === "discNumber" ? "（设为可选时，单独勾选可主动查询）" : ""}
              </label>
            ))}
          </div>
          <div className="lib-bar">
            <label>
              <input
                type="checkbox"
                checked={params.incremental}
                onChange={(e) => change({ incremental: e.target.checked })}
              />{" "}
              跳过未变化的记录
            </label>
            <label>
              <input
                type="checkbox"
                disabled={!params.auto || params.mode === "strict"}
                checked={params.album_search}
                onChange={(e) => change({ album_search: e.target.checked })}
              />{" "}
              智能自动补全时允许发送专辑名核对曲目
            </label>
            <Mode value={params.mode} set={(mode) => change({ mode })} />
            <label>
              <input
                type="checkbox"
                checked={params.auto}
                onChange={(e) => change({ auto: e.target.checked })}
              />{" "}
              高置信度自动补缺
            </label>
            <Button
              disabled={
                (params.selected && !params.ids.length) ||
                !params.fields.length ||
                params.delay < 1 ||
                params.delay > 60
              }
              job={async () => {
                const id = ++previewSeq.current;
                const v = await call("preview", params);
                if (id === previewSeq.current)
                  V({ ...v, request_id: requestId() });
              }}
            >
              预览任务
            </Button>
          </div>
          {preview && (
            <div className="lib-task">
              <strong>
                {preview.policy.name}　范围 {preview.total} 首　待查询{" "}
                {preview.pending} 首　跳过 {preview.total - preview.pending} 首
              </strong>
              <p>
                {Object.entries(preview.counts)
                  .map(([k, v]) => fields[k] + " " + v)
                  .join("　")}
              </p>
              <p>
                {Object.entries(preview.skipped)
                  .map(([k, n]) => k + " " + n + " 首")
                  .join("　")}
              </p>
              <p>
                {preview.sources.map(name).join("、")}
                {"　"}
                {params.auto
                  ? "仅自动写入高置信度缺失字段"
                  : "只生成候选，复核后再保存"}
              </p>
              <Button
                disabled={!preview.pending}
                job={async () => {
                  if (
                    !confirm(
                      "确认向已启用来源查询 " + preview.pending + " 首曲目？",
                    )
                  )
                    return;
                  const res = await call("start", {
                    ...params,
                    token: preview.token,
                    request_id: preview.request_id,
                  });
                  V(undefined);
                  open("batch", res.batch);
                }}
              >
                开始批量补全
              </Button>
            </div>
          )}
        </Panel>
      )}
      {!!seed && (
        <Panel
          title={"补全 #" + batch}
          action={
            <Button variant="ghost" onClick={() => update((x) => x + 1)}>
              刷新任务
            </Button>
          }
        >
          {!job || !view ? (
            <p>{view ? "暂无批量任务" : "正在载入…"}</p>
          ) : (
            <>
              <div className="lib-bar">
                <span>
                  {when(job.stamp)} {job.ended && "至 " + when(job.ended)}
                  {"　"}
                  {view.options.retryOf
                    ? "失败重试"
                    : view.options.parent
                      ? "候选重评"
                      : view.options.dispatch
                        ? "扫描后自动补全"
                        : "手动补全"}
                </span>
                {view.scans.map((id) => (
                  <Button
                    key={id}
                    variant="outline"
                    onClick={() => open("scan", id)}
                  >
                    来源扫描 #{id}
                  </Button>
                ))}
                <Button variant="outline" onClick={() => open("inbox", job.id)}>
                  去复核 {counts["待复核"] || 0} 首
                </Button>
                {closed && (
                  <Button
                    variant="ghost"
                    onClick={() => open("validation", job.id)}
                  >
                    查看验证
                  </Button>
                )}
                <span>当时未决 {view.atReview} 首</span>
                {view.options.scan && !view.scans.length && (
                  <span>扫描快照已清理</span>
                )}
                {view.options.retryOf && (
                  <Button
                    variant="outline"
                    onClick={() => open("batch", view.options.retryOf)}
                  >
                    原任务 #{view.options.retryOf}
                  </Button>
                )}
                {view.retries.map((id) => (
                  <Button
                    key={id}
                    variant="outline"
                    onClick={() => open("batch", id)}
                  >
                    重试 #{id}
                  </Button>
                ))}
                {Object.keys(labels)
                  .filter(
                    (a) =>
                      (
                        ({
                          pause: job.state === "运行中",
                          cancel: pending || job.state === "运行中",
                          resume: pending,
                          retry: closed && counts["失败"],
                          rollback: closed && view.options.auto,
                        }) as Record<string, unknown>
                      )[a],
                  )
                  .map((a) => (
                    <Button
                      variant={a === "rollback" ? "danger" : "outline"}
                      key={a}
                      job={() => control(a)}
                    >
                      {labels[a]}
                    </Button>
                  ))}
              </div>
              <p>
                {view.options.parent
                  ? (view.options.automaticRetry
                      ? "自动重试自 #"
                      : "重评自 #") +
                    view.options.parent +
                    (view.options.search?.length
                      ? "　联网补查"
                      : view.options.details?.length
                        ? "　按需补取"
                        : "　全程离线")
                  : view.options.auto
                    ? "高置信度自动补缺"
                    : "仅生成候选"}{" "}
                {"　"}
                {view.options.mode === "smart"
                  ? "智能"
                  : view.options.mode === "relaxed"
                    ? "宽松"
                    : "严格"}{" "}
                {"　"}
                {(view.options.automaticRetry
                  ? view.options.search || []
                  : view.options.sources
                )
                  .map(name)
                  .join("、")}
                {view.options.delay > 0 &&
                  "　每曲间隔 " + view.options.delay + " 秒"}
              </p>
              <strong>
                {job.state}　已处理 {done} / {total} 首{"　"}
                {messages[job.reason] || job.reason}
              </strong>
              {closed && (
                <Replay
                  key={job.id}
                  jobs={view.jobs
                    .filter(
                      (j) =>
                        j.id !== job.id &&
                        ["完成", "已取消", "已回退"].includes(j.state),
                    )
                    .map((j) => j.id)}
                  scope={scope}
                  batch={job.id}
                  count={actionable.reduce((n, k) => n + (counts[k] || 0), 0)}
                  fields={fields}
                  name={name}
                  onStart={(id) => open("batch", id)}
                  ids={picked}
                  clear={() => pick([])}
                />
              )}
              <progress
                style={{ width: "100%", accentColor: "var(--accent)" }}
                value={done}
                max={total || 1}
              />
              <div className="lib-bar">
                <Button
                  variant={filters.status ? "ghost" : "primary"}
                  onClick={() => filter({ status: "" })}
                >
                  全部 {total}
                </Button>
                {Object.entries(counts).map(([k, v]) => (
                  <Button
                    key={k}
                    variant={filters.status === k ? "primary" : "outline"}
                    onClick={() => filter({ status: k })}
                  >
                    {k} {v}
                  </Button>
                ))}
              </div>
              <div className="lib-bar">
                <select
                  aria-label="候选平台"
                  value={filters.source}
                  onChange={(e) => filter({ source: e.target.value })}
                >
                  <option value="">全部候选平台</option>
                  {view.options.sources.map((id) => (
                    <option value={id} key={id}>
                      {name(id)}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="最低匹配分"
                  value={filters.score}
                  onChange={(e) => filter({ score: Number(e.target.value) })}
                >
                  {[0, 60, 80, 95, 100].map((n) => (
                    <option key={n} value={n}>
                      {n ? n + " 分及以上" : "全部分数"}
                    </option>
                  ))}
                </select>
                <input
                  aria-label="冲突原因"
                  placeholder="冲突原因，如专辑不一致"
                  value={filters.conflict}
                  maxLength={32}
                  onChange={(e) => filter({ conflict: e.target.value })}
                />
              </div>
              <div className="lib-scroll">
                <table>
                  <thead>
                    <tr>
                      {["曲目", "状态", "目标字段", "说明", "操作"].map((t) => (
                        <th key={t}>{t}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {view.items.map((i) => (
                      <tr key={i.sid}>
                        <td>
                          {closed && actionable.includes(i.state) && (
                            <input
                              type="checkbox"
                              aria-label={"选择重评 " + i.title}
                              checked={picked.includes(i.sid)}
                              onChange={() => pick(checked(picked, i.sid))}
                            />
                          )}{" "}
                          {i.title}
                          <small>{i.sid}</small>
                        </td>
                        <td>{i.state}</td>
                        <td>{i.fields.map((k) => fields[k]).join("、")}</td>
                        <td>{messages[i.reason] || i.reason}</td>
                        <td>
                          {i.state === "失败" && closed ? (
                            <Button
                              variant="outline"
                              job={() => control("retry", i.sid)}
                            >
                              单独重试
                            </Button>
                          ) : (
                            <Button variant="ghost" onClick={() => R(i)}>
                              {actionable.includes(i.state)
                                ? "复核候选"
                                : "核对单曲"}
                            </Button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="lib-bar">
                <Button
                  variant="ghost"
                  disabled={!filters.page}
                  onClick={() => filter({ page: filters.page - 1 })}
                >
                  上一页
                </Button>
                第 {filters.page + 1} 页
                <Button
                  variant="ghost"
                  disabled={!view.more}
                  onClick={() => filter({ page: filters.page + 1 })}
                >
                  下一页
                </Button>
              </div>
            </>
          )}
        </Panel>
      )}
      {review && job && (
        <Song
          key={job.id + ":" + review.sid}
          scope={scope}
          sid={review.sid}
          sources={sources}
          fields={fields}
          batch={
            [...actionable, "已复核"].includes(review.state)
              ? job.id
              : undefined
          }
          refresh={async () => {
            change({});
            changed();
            update((x) => x + 1);
          }}
          complete={
            actionable.includes(review.state)
              ? async (token) => {
                  pick([]);
                  await call("reviewed", {
                    batch: job.id,
                    sid: review.sid,
                    token,
                  });
                  R(undefined);
                  changed();
                  update((x) => x + 1);
                }
              : undefined
          }
        />
      )}
    </>
  );
}
