import { useEffect, useState } from "react";
import { api } from "./api";
import { Button } from "./ui";

type Item = { id: number; artist?: string; album?: string; path?: string };
const kinds = {
  write: "正式整理",
  sync: "仅同步 115",
  restore: "恢复首份原件",
  clean: "清理备份",
};
const targets = { nas: "NAS", cloud: "115", both: "NAS 和 115" };
const states = {
  running: "执行中",
  paused: "已暂停",
  cancelled: "已取消",
  done: "已结束",
};
type Plan = {
  kind: keyof typeof kinds;
  target: keyof typeof targets;
  skipped: number;
  ticket: string;
  count: number;
  sample: string[];
};
type Job = Plan & {
  id: number;
  state: keyof typeof states;
  counts: Record<string, number>;
  error?: string;
  rows: { track: number; title: string; detail: string; state: string }[];
};
type Props = {
  scope: string;
  session?: string;
  enabled?: boolean;
  rows: Item[];
  visible: Item[];
  selected: number[];
  busy: boolean;
};

/** 按本次完整扫描选取曲目，确认票据由后端绑定实际曲目列表及操作。 */
export function WriteQueue({
  scope,
  session,
  enabled,
  rows,
  visible,
  selected,
  busy,
}: Props) {
  const [job, setJob] = useState<Job>();
  const [plan, setPlan] = useState<Plan>();
  const [confirm, setConfirm] = useState("");
  const [kind, setKind] = useState("write");
  const [target, setTarget] = useState("nas");
  const [mode, setMode] = useState("checked");
  const [group, setGroup] = useState("");
  const [error, setError] = useState("");
  const active =
    job?.state === "running" ||
    job?.state === "paused" ||
    !!job?.counts?.working;
  const call = (action: string, data: object = {}) =>
    api<Job>("writeback/queue", { action, scope, ...data });
  useEffect(() => {
    let stop = false;
    async function refresh() {
      try {
        const latest = await call("status");
        if (!stop) {
          setJob(latest);
          setError(latest.error || "");
        }
      } catch (e) {
        if (!stop) setError(String(e));
      }
    }
    void refresh();
    const id = window.setInterval(() => {
      if (active) void refresh();
    }, 2200);
    return () => {
      stop = true;
      window.clearInterval(id);
    };
  }, [scope, active]);
  const key = (r: Item) =>
    mode === "artist"
      ? r.artist
      : mode === "album"
        ? r.album
        : r.path?.split("/").slice(0, -1).join("/") || "/";
  const grouped = ["artist", "album", "folder"].includes(mode);
  const groups = grouped
    ? Array.from(new Set(rows.map(key).filter(Boolean))).sort()
    : [];
  const tracks =
    mode === "checked"
      ? selected
      : mode === "filtered"
        ? visible.map((r) => r.id)
        : grouped
          ? rows.filter((r) => group && key(r) === group).map((r) => r.id)
          : [];
  const count = mode === "whole" ? rows.length : tracks.length;
  const control = async (action: string) => {
    setJob(await call(action, { job: job?.id }));
    setPlan(undefined);
  };
  return (
    <div className="write-change">
      <strong>批量整理与备份</strong>
      {error && <p role="alert">{error}</p>}
      {job?.id && (
        <>
          <p role="status">
            任务 #{job.id} · {kinds[job.kind]} · {targets[job.target]} ·{" "}
            {states[job.state]}　完成 {job.counts.done || 0} · 待处理{" "}
            {job.counts.pending || 0} · 失败 {job.counts.failed || 0} · 跳过{" "}
            {job.skipped} · 取消 {job.counts.cancelled || 0}
          </p>
          {job.rows.map((r) => (
            <p key={r.track}>
              #{r.track} {r.title} ·{" "}
              {r.state === "working" ? "正在处理" : r.detail}
            </p>
          ))}
          {(job.counts.failed || 0) > 50 && (
            <small>仅展示前 50 条失败记录</small>
          )}
          <div className="lib-bar">
            {job.state === "running" && (
              <Button variant="outline" job={() => control("pause")}>
                暂停队列
              </Button>
            )}
            {job.state === "paused" && (
              <Button job={() => control("resume")}>继续队列</Button>
            )}
            {["running", "paused"].includes(job.state) && (
              <Button variant="outline" job={() => control("cancel")}>
                取消剩余任务
              </Button>
            )}
            {job.state === "done" &&
              job.kind !== "clean" &&
              !!job.counts.failed && (
                <Button variant="outline" job={() => control("retry")}>
                  仅重试失败项
                </Button>
              )}
          </div>
          {active ? (
            <small>每次处理一首，暂停或取消在当前曲目结束后生效。</small>
          ) : (
            <small>执行后请重新扫描，刷新文件状态。</small>
          )}
        </>
      )}
      {session && !active && !plan && (
        <>
          <div className="lib-bar">
            <select
              aria-label="批量范围"
              value={mode}
              onChange={(e) => {
                setMode(e.target.value);
                setGroup("");
              }}
            >
              <option value="checked">勾选歌曲</option>
              <option value="filtered">当前筛选结果</option>
              <option value="whole">整个分区</option>
              <option value="artist">按歌手</option>
              <option value="album">按专辑</option>
              <option value="folder">按目录</option>
            </select>
            {grouped && (
              <select
                aria-label="选择分组"
                value={group}
                onChange={(e) => setGroup(e.target.value)}
              >
                <option value="">请选择</option>
                {groups.map((g) => (
                  <option key={g} value={g}>
                    {g}
                  </option>
                ))}
              </select>
            )}
            <select
              aria-label="批量操作"
              value={kind}
              onChange={(e) => {
                setKind(e.target.value);
                setTarget("nas");
              }}
            >
              {Object.entries(kinds).map(([v, label]) => (
                <option key={v} value={v} disabled={v === "sync" && !enabled}>
                  {label}
                </option>
              ))}
            </select>
            {["clean", "restore"].includes(kind) && (
              <select
                aria-label="操作端"
                value={target}
                onChange={(e) => setTarget(e.target.value)}
              >
                {Object.entries(targets).map(([v, label]) => (
                  <option key={v} value={v} disabled={v !== "nas" && !enabled}>
                    {label}
                  </option>
                ))}
              </select>
            )}
            <Button
              variant="outline"
              disabled={busy || !count}
              job={async () => {
                setConfirm("");
                setPlan(
                  await call("preview", {
                    session,
                    kind,
                    target,
                    tracks,
                    whole: mode === "whole",
                  }),
                );
              }}
            >
              预览批次（{count} 首）
            </Button>
          </div>
          <small>
            正式整理仅处理高可信变更。恢复和清理仅处理所选端已登记的首份备份。双端按顺序执行，部分失败需复核。
          </small>
        </>
      )}
      {session && plan && (
        <>
          <p>
            {kinds[plan.kind]} · {targets[plan.target]} · 将处理 {plan.count}{" "}
            首，跳过 {plan.skipped} 首。执行时逐曲核验，确认有效期 5 分钟。
          </p>
          <p>
            {plan.sample.join("、")}
            {plan.count > 5 ? " 等" : ""}
          </p>
          {plan.kind === "clean" && (
            <label>
              删除后无法再恢复该首份版本。请输入「清理备份」
              <input
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
              />
            </label>
          )}
          <div className="lib-bar">
            <Button
              variant={plan.kind === "clean" ? "danger" : "primary"}
              disabled={
                busy || (plan.kind === "clean" && confirm !== "清理备份")
              }
              job={async () => {
                setJob(await call("start", { ticket: plan.ticket, confirm }));
                setPlan(undefined);
              }}
            >
              确认{kinds[plan.kind]}
            </Button>
            <Button variant="outline" onClick={() => setPlan(undefined)}>
              放弃本次预览
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
