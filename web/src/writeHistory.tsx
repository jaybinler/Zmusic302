import { useEffect, useRef, useState } from "react";
import { api, when } from "./api";
import { Button, Panel } from "./ui";
import { kinds, targets, type Job } from "./writeQueue";

const results: Record<string, string> = {
  pending: "等待执行",
  working: "执行中",
  done: "成功",
  failed: "失败",
  skipped: "跳过",
  cancelled: "已取消",
};
type Item = {
  partial?: number;
  id: number;
  state: string;
  counts: Record<string, number>;
  skipped: number;
  kind: string;
  target: string;
  started: number | null;
  reason?: string;
  retryAt?: number;
  automatic?: boolean;
};
function progress(item: Item) {
  const { counts: c, state, skipped } = item;
  const done = c.done || 0,
    failed = c.failed || 0,
    left = (c.pending || 0) + (c.working || 0);
  const processed = done + failed + skipped,
    total = processed + left + (c.cancelled || 0);
  const status =
    state === "cancelled"
      ? c.working
        ? "取消中"
        : "已取消"
      : state === "paused"
        ? "已暂停"
        : state === "running"
          ? left === c.pending && !done && !failed
            ? "等待执行"
            : "执行中"
          : failed
            ? done
              ? "部分失败"
              : "全部失败"
            : item.partial
              ? "部分字段已写入"
              : "全部成功";
  const color: Record<string, string> = {
    已暂停: "#a47300",
    等待执行: "var(--sub)",
    已取消: "var(--sub)",
    取消中: "var(--sub)",
    执行中: "#3978ce",
    部分失败: "#cc6614",
    部分字段已写入: "#a47300",
    全部失败: "#cd3946",
    全部成功: "var(--accent)",
  };
  return {
    done,
    failed,
    left,
    total,
    processed,
    status,
    color: color[status],
    percent: Math.floor((100 * processed) / (total || 1)),
  };
}
function date(value: number | null) {
  return value ? when(value) : "未知";
}

/** 统一任务列表中的整理记录，使用创建时间排序，缺失的历史时间不推算。 */
export function WriteSummary({ item }: { item: Item }) {
  const p = progress(item);
  return (
    <>
      <strong>
        {kinds[item.kind as Job["kind"]]} #{item.id}
        <small>{targets[item.target as Job["target"]]}</small>
      </strong>
      <span className="wr-summary">
        创建 {date(item.started)}　已处理 {p.processed} / {p.total} 首
        <small>
          成功 {p.done}　失败 {p.failed}　跳过 {item.skipped}　剩余 {p.left}
          {!!item.partial && <> · 保留原年份 {item.partial} 首</>}
        </small>
        {item.reason && (
          <small>
            {item.reason}{" "}
            {item.automatic && item.retryAt
              ? " · 下次探测 " + date(item.retryAt)
              : ""}
          </small>
        )}
        <progress
          aria-label="整理进度"
          style={{ color: p.color, accentColor: p.color }}
          value={p.processed}
          max={p.total || 1}
        />
      </span>
      <b style={{ color: p.color }}>
        {p.status} · {p.percent}%
      </b>
      <small>查看详情</small>
    </>
  );
}

/** 只轮询正在执行的任务，翻页、切换分区及发出控制请求后丢弃过期响应。 */
export function WriteDetail({
  scope,
  id,
  open,
}: {
  scope: string;
  id: number;
  open: (view: string, id?: number) => void;
}) {
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const [job, setJob] = useState<Job>();
  const [page, setPage] = useState(0),
    [result, setResult] = useState("");
  const [error, fail] = useState(""),
    [busy, lock] = useState(false),
    [tick, refresh] = useState(0);
  useEffect(() => {
    if (busy) return;
    let alive = true,
      timer: number;
    async function load() {
      try {
        const data = await api<Job>("writeback/queue", {
          scope,
          action: "detail",
          job: id,
          page,
          result,
        });
        if (!alive) return;
        if (page && !data.rows.length) {
          setPage(0);
          return;
        }
        setJob(data);
        fail(data.error || "");
        if (["running", "paused"].includes(data.state) || data.counts.working)
          timer = window.setTimeout(load, 2200);
      } catch (e) {
        if (alive) fail(String(e));
      }
    }
    void load();
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [scope, id, page, result, busy, tick]);
  async function control(action: string) {
    if (busy) return;
    lock(true);
    try {
      const next = await api<Job>("writeback/queue", {
        scope,
        job: id,
        action,
      });
      if (!mounted.current) return;
      if (action === "retry") open("writeJob", next.id);
      else refresh((n) => n + 1);
    } finally {
      lock(false);
    }
  }
  const p = job && progress(job);
  const reviewing = job?.reviewCount ?? (job?.review ? 1 : 0);
  const finished =
    job && ["done", "cancelled"].includes(job.state) && !job.counts.working;
  const duration =
    job?.started && (!finished || job.ended)
      ? Math.max(0, Math.floor((job.ended || Date.now() / 1000) - job.started))
      : null;
  return (
    <Panel
      title={"整理任务 #" + id}
      action={
        <Button variant="outline" onClick={() => open("jobs")}>
          返回任务记录
        </Button>
      }
    >
      {error && (
        <p role="alert">
          {error}{" "}
          <Button variant="ghost" onClick={() => refresh((n) => n + 1)}>
            刷新任务
          </Button>
        </p>
      )}
      {!job && !error && <p role="status">正在读取任务…</p>}
      {job && p && (
        <div className="writeback">
          <section className="wr-progress">
            <div className="wr-line">
              <strong>
                {kinds[job.kind]} · {targets[job.target]}
              </strong>
              <strong style={{ color: p.color }}>{p.status}</strong>
              {job.parent && (
                <Button
                  variant="ghost"
                  onClick={() => open("writeJob", job.parent)}
                >
                  原任务 #{job.parent}
                </Button>
              )}
              <div className="wr-line wr-push">
                {(job.state === "running" || job.automatic) && (
                  <Button
                    disabled={busy}
                    variant="outline"
                    job={() => control("pause")}
                  >
                    {job.automatic ? "暂停自动恢复" : "暂停"}
                  </Button>
                )}
                {job.state === "paused" && !job.automatic && (
                  <Button disabled={busy} job={() => control("resume")}>
                    {job.retryAt ? "启用自动恢复" : "继续"}
                  </Button>
                )}
                {["running", "paused"].includes(job.state) && (
                  <Button
                    disabled={busy}
                    variant="outline"
                    job={() => control("cancel")}
                  >
                    取消任务
                  </Button>
                )}
                {job.state === "done" && job.kind !== "clean" && !!p.failed && (
                  <Button disabled={busy} job={() => control("retry")}>
                    重试失败项
                  </Button>
                )}
              </div>
            </div>
            {job.reason && (
              <div role="status">
                <strong>{job.reason}</strong>
                <div>
                  {job.automatic && job.retryAt
                    ? "下次只读探测 " + date(job.retryAt) + "，通过后自动继续。"
                    : "自动恢复已暂停。"}
                </div>
              </div>
            )}
            <progress
              aria-label="任务进度"
              style={{ color: p.color, accentColor: p.color }}
              max={p.total || 1}
              value={p.processed}
            />
            <div className="wr-line wr-counts">
              <strong>{p.percent}%</strong>成功 {p.done}　失败 {p.failed}　跳过{" "}
              {job.skipped}　
              {!!job.partial && <>保留原年份 {job.partial} 首　</>}
              {reviewing
                ? "待复核 " +
                  reviewing +
                  "　等待处理 " +
                  Math.max(0, p.left - reviewing)
                : "剩余 " + p.left}
              {!!job.counts.cancelled && "　已取消 " + job.counts.cancelled}
            </div>
            {!!job.parts && (
              <div className="wr-line wr-counts">
                <span>
                  目录批次已处理 {job.finishedParts ?? 0} / {job.parts}
                </span>
                <span title="队列执行时的授权及 115 接口请求，不含上传数据流、分段读取和恢复探测">
                  接口请求 {job.apiRequests ?? 0} 次
                </span>
              </div>
            )}
            <div className="wr-line wr-times">
              <span>创建 {date(job.created)}</span>
              <span>
                开始{" "}
                {job.started ? date(job.started) : job.created ? "—" : "未知"}
              </span>
              <span>结束 {finished ? date(job.ended) : "—"}</span>
              <span>
                耗时{" "}
                {duration === null
                  ? "—"
                  : Math.floor(duration / 60) +
                    " 分 " +
                    (duration % 60) +
                    " 秒"}
              </span>
            </div>
            {!!job.counts.working && (
              <p>
                {job.parts
                  ? "暂停或取消将在当前上传或目录切换完成后生效。"
                  : "暂停或取消将在当前曲目处理完毕后生效。"}
              </p>
            )}
          </section>
          <div className="wr-line">
            <strong>曲目明细</strong>
            <select
              aria-label="执行结果"
              value={result}
              onChange={(e) => {
                setJob(undefined);
                setPage(0);
                setResult(e.target.value);
              }}
            >
              <option value="">全部结果</option>
              {Object.entries(results).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <span>共 {job.total} 条</span>
          </div>
          {!job.created && !!job.skipped && (
            <p>旧任务只保留跳过数量，未记录跳过曲目。</p>
          )}
          {job.rows.map((r) => (
            <div key={r.track} className="wr-history-row">
              <strong>{r.title || "#" + r.track}</strong>
              <b className={r.state === "failed" ? "wr-alert" : ""}>
                {job.review && r.state === "pending" && r.detail
                  ? "待复核"
                  : r.state === "done" && r.detail.includes("部分字段已写入")
                    ? "部分写入"
                    : results[r.state]}
              </b>
              <span>
                {r.detail}
                {r.state === "failed" && r.detail.includes("重新预览") && (
                  <Button variant="ghost" onClick={() => open("整理预览")}>
                    前往原文件整理重新预览
                  </Button>
                )}
              </span>
            </div>
          ))}
          {!job.total && <p>没有符合条件的曲目</p>}
          {job.total > 50 && (
            <div className="wr-line wr-end">
              <Button
                disabled={!page}
                variant="outline"
                onClick={() => {
                  setJob(undefined);
                  setPage(page - 1);
                }}
              >
                上一页
              </Button>
              {page + 1} / {Math.ceil(job.total / 50)}
              <Button
                disabled={(page + 1) * 50 >= job.total}
                variant="outline"
                onClick={() => {
                  setJob(undefined);
                  setPage(page + 1);
                }}
              >
                下一页
              </Button>
            </div>
          )}
        </div>
      )}
    </Panel>
  );
}
