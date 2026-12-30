import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { Button } from "./ui";
import { summary, type Row, type Page } from "./writeSelection";

const kinds = {
  write: "正式写入",
  sync: "同步至 115",
  restore: "恢复原件",
  clean: "清理备份",
};
const targets = { nas: "NAS", cloud: "115", both: "NAS 和 115" };
const states = {
  running: "执行中",
  paused: "已暂停",
  cancelled: "已取消",
  done: "已结束",
};
export type Kind = keyof typeof kinds;
type Target = keyof typeof targets;
type Plan = {
  kind: Kind;
  target: Target;
  skipped: number;
  ticket: string;
  count: number;
  tracks: number[];
};
type Job = {
  kind: Kind;
  target: Target;
  skipped: number;
  id: number;
  state: keyof typeof states;
  counts: Record<string, number>;
  error?: string;
  failedTracks: number[];
  rows: { track: number; title: string; detail: string; state: string }[];
};

/** 独立轮询当前分区的任务，忽略旧请求的迟到响应。 */
export function useWriteJob(scope: string, visible: boolean) {
  const [job, setJob] = useState<Job>();
  const [error, setError] = useState("");
  const version = useRef(0);
  const active =
    job?.state === "running" ||
    job?.state === "paused" ||
    !!job?.counts?.working;
  async function request(action: string, data: object = {}) {
    const id = ++version.current;
    try {
      const result = await api<Job>("writeback/queue", {
        scope,
        action,
        ...data,
      });
      if (version.current === id) {
        setJob(result);
        setError(result.error || "");
      }
    } catch (e) {
      if (version.current === id) setError(String(e));
      throw e;
    }
  }
  useEffect(() => {
    if (!visible || !scope) return;
    let stopped = false;
    let timer: number;
    async function load() {
      try {
        await request("status");
      } catch {
        /* request 已记录错误 */
      }
      if (!stopped) timer = window.setTimeout(load, active ? 2200 : 15000);
    }
    void load();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      version.current++;
    };
  }, [scope, active, visible]);
  return { job, error, active, request };
}

/** 展示跨刷新任务状态，失败记录默认折叠。 */
export function WriteProgress({
  queue,
  filter,
}: {
  queue: ReturnType<typeof useWriteJob>;
  filter: () => void;
}) {
  const { job, request, error } = queue;
  if (!job?.id) return error ? <p role="alert">{error}</p> : null;
  const c = job.counts,
    completed = (c.done || 0) + (c.failed || 0) + job.skipped,
    remaining = (c.pending || 0) + (c.working || 0),
    total = completed + remaining + (c.cancelled || 0);
  const control = (action: string) => request(action, { job: job.id });
  return (
    <section className="wr-progress">
      <div className="wr-line">
        <strong>
          任务 #{job.id} · {kinds[job.kind]} · {targets[job.target]}
        </strong>
        <span>{states[job.state]}</span>
        <div className="wr-line wr-push">
          {job.state === "running" && (
            <Button variant="outline" job={() => control("pause")}>
              暂停
            </Button>
          )}
          {job.state === "paused" && (
            <Button job={() => control("resume")}>继续</Button>
          )}
          {["running", "paused"].includes(job.state) && (
            <Button variant="outline" job={() => control("cancel")}>
              取消任务
            </Button>
          )}
          {!!c.failed && (
            <Button variant="outline" onClick={filter}>
              筛选失败项
            </Button>
          )}
          {job.state === "done" && job.kind !== "clean" && !!c.failed && (
            <Button variant="outline" job={() => control("retry")}>
              重试失败项
            </Button>
          )}
        </div>
      </div>
      <progress aria-label="任务进度" value={completed} max={total || 1} />
      <div className="wr-line wr-counts">
        <strong>{Math.floor((completed * 100) / (total || 1))}%</strong>
        <span>完成 {c.done || 0}</span>
        <span>失败 {c.failed || 0}</span>
        <span>跳过 {job.skipped}</span>
        <span>剩余 {remaining}</span>
        {!!c.cancelled && <span>已取消 {c.cancelled}</span>}
      </div>
      {job.rows
        .filter((r) => r.state === "working")
        .map((r) => (
          <p key={r.track}>
            正在处理 {r.title}，暂停或取消将在本曲结束后生效。
          </p>
        ))}
      {!!c.failed && (
        <details>
          <summary>失败记录（{c.failed}）</summary>
          {job.rows
            .filter((r) => r.state === "failed")
            .map((r) => (
              <p key={r.track}>
                {r.title} · {r.detail}
              </p>
            ))}
          {c.failed > 50 && (
            <small>此处最多显示 50 条，筛选可查看全部失败曲目。</small>
          )}
        </details>
      )}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}

/** 提交只使用当前范围的服务器票据；切换操作端必须重新预览。 */
export function WriteConfirm({
  scope,
  page,
  rows,
  whole,
  kind,
  close,
  submit,
}: {
  scope: string;
  page: Page;
  rows: Row[];
  whole: boolean;
  kind: Kind;
  close: () => void;
  submit: (ticket: string, confirm: string) => Promise<void>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [target, setTarget] = useState<Target>("nas");
  const [plan, setPlan] = useState<Plan>();
  const [confirm, setConfirm] = useState("");
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState("");
  const choose = kind === "restore" || kind === "clean";
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useEffect(() => {
    let current = true;
    setPlan(undefined);
    setConfirm("");
    setError("");
    const job = window.setTimeout(async () => {
      try {
        const result = await api<Plan>("writeback/queue", {
          scope,
          session: page.session,
          action: "preview",
          kind,
          target,
          whole,
          tracks: whole ? [] : rows.map((r) => r.id),
        });
        if (!current) return;
        const allowed = new Set(rows.map((r) => r.id));
        if (
          !result.count ||
          result.count !== result.tracks.length ||
          result.count + result.skipped !== rows.length ||
          new Set(result.tracks).size !== result.count ||
          result.tracks.some((id) => !allowed.has(id)) ||
          result.kind !== kind ||
          result.target !==
            (choose
              ? target
              : kind === "sync"
                ? "cloud"
                : page.cloudSync
                  ? "both"
                  : "nas")
        )
          throw new Error("操作范围或同步设置变化，请重新扫描");
        setPlan(result);
      } catch (e) {
        if (current) setError(String(e));
      }
    }, 120);
    return () => {
      current = false;
      window.clearTimeout(job);
    };
  }, [target]);
  const eligible = new Set(plan?.tracks);
  const affected = rows.filter((r) => eligible.has(r.id));
  return (
    <dialog
      ref={dialog}
      className="wr-modal"
      aria-labelledby="wr-confirm"
      onCancel={(e) => {
        e.preventDefault();
        if (!waiting) close();
      }}
    >
      <h2 id="wr-confirm">{kinds[kind]}</h2>
      {choose && (
        <label>
          操作端{" "}
          <select
            aria-label="操作端"
            value={target}
            disabled={waiting}
            onChange={(e) => {
              setPlan(undefined);
              setTarget(e.target.value as Target);
            }}
          >
            {Object.entries(targets).map(([v, label]) => (
              <option
                key={v}
                value={v}
                disabled={v !== "nas" && !page.cloudSync}
              >
                {label}
              </option>
            ))}
          </select>
        </label>
      )}
      {error ? (
        <p role="alert">{error}</p>
      ) : !plan ? (
        <p>正在核对选择范围…</p>
      ) : (
        <>
          <p>{summary(rows)}</p>
          <strong>
            将处理 {plan.count} 首 · 跳过 {plan.skipped} 首 ·{" "}
            {targets[plan.target]}
          </strong>
          <details>
            <summary>查看执行范围</summary>
            <ol>
              {rows.map((r) => (
                <li key={r.id}>
                  {eligible.has(r.id) ? "处理" : "跳过"} · {r.path || r.title}
                </li>
              ))}
            </ol>
          </details>
          <p>
            {kind === "clean"
              ? "删除后无法恢复所选端的首份版本。"
              : kind === "restore"
                ? "用所选端已登记的首份备份替换当前版本。"
                : kind === "sync"
                  ? "将已整理的 NAS 文件同步至 115 正式目录。"
                  : "按确认的资料修改原文件，仅处理高可信变更。"}{" "}
            执行前逐曲复核，确认有效期 5 分钟。
          </p>
          {kind === "clean" && (
            <label>
              请输入「清理备份」
              <input
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
              />
            </label>
          )}
        </>
      )}
      <div className="wr-line wr-end">
        <Button variant="outline" disabled={waiting} onClick={close}>
          取消
        </Button>
        <Button
          variant={kind === "clean" ? "danger" : "primary"}
          disabled={
            waiting ||
            !!error ||
            !plan ||
            !affected.length ||
            (kind === "clean" && confirm !== "清理备份")
          }
          job={async () => {
            setWaiting(true);
            try {
              await submit(plan!.ticket, confirm);
            } catch (e) {
              setError(String(e));
              setWaiting(false);
            }
          }}
        >
          {
            {
              write: "确认写入",
              sync: "确认同步",
              restore: "确认恢复",
              clean: "确认清理备份",
            }[kind]
          }
        </Button>
      </div>
    </dialog>
  );
}
