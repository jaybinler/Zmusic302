import { useEffect, useState, Fragment, type ReactNode } from "react";
import { WriteSummary } from "./writeHistory";
import { kinds as writeKinds } from "./writeQueue";
import { Download } from "./audit";
import { Progress } from "./reports";
import { api, when, messages, size } from "./api";
import { Button, Panel, notify } from "./ui";
import { keys, Song } from "./online";

import { Mode } from "./replay";
import { PlayerSettings } from "./overlay";
export type Prefs = {
  mode: string;
  sourceNames: Labels;
  alias: string;
  auto: boolean;
  albumSearch: boolean;
  fields: string[];
  sources: string[];
};
type Labels = Record<string, string>;
type Row = {
  id: number;
  change: string;
  origin: string;
  remaining: string[];
  planned: number;
  counts: Record<string, number>;
  type: string;
  kind: string;
  target: string;
  skipped: number;
  started: number;
  ended: number;
  state: string;
  done: number;
  dispatch: string;
  position?: number;
  missingSources?: string[];
  dispatchNote?: string;
  locked: string[];
  unknown: string[];
  destinations: { id: number; state: string; reason: string }[];
  cover?: string;
  album: string;
  artist: string;
  year: string;
  key: string;
  songs: number;
  gaps: string[];
  sid: string;
  summary: Labels;
  currentUnknown: string[];
  current: string[];
  result: string;
  title: string;
  batch: number;
  reason: string;
  errors: string;
};
type Page = {
  batches?: number[];
  parent?: number;
  retries: number[];
  items: Row[];
  total: number;
  changes: Record<string, number>;
  task?: {
    auto: boolean;
    sources: string[];
    scopeName: string;
    error: string;
    planned: number;
    ended: number;
    bytes: number;
    restartable: boolean;
    progress: {
      fmt: string;
      state: string;
      n: number;
      audio: number;
      extra: number;
    }[];
    kind: string;
    status: string;
    done: number;
    started: number;
  };
  counts: Record<string, number>;
  links: { id: number; state: string }[];
  position: number;
  missingSources: string[];
  targetFields: string[];
  skipCounts: Record<string, number>;
  fillProgress: {
    id: number;
    state: string;
    reason: string;
    automatic: boolean;
    counts: Record<string, number>;
    total: number;
    done: number;
  }[];
  dispatch: string;
};
type Action = "jobs" | "scanDetail" | "albumList" | "inbox";
type Props = {
  sourceNames: Labels;
  enabled: string[];
  scope: string;
  action: Action;
  tid: number;
  fields: Labels;
  kinds: Labels;
  open: (action: string, id?: number, value?: string) => void;
  refresh: () => void;
  active: boolean;
  authorize: ReactNode;
  ready: boolean;
  control: (action: string, id: number) => Promise<void>;
  memory: Map<
    string,
    {
      page: number;
      q: string;
      change: string;
      stage: string;
      source: string;
      missing: string;
      scroll: number;
      score?: number;
      completed?: boolean;
      queue?: string;
      required_fields?: string[];
    }
  >;
};

function totals(counts: Record<string, number>) {
  return Object.entries(counts)
    .map(([key, n]) => key + " " + n + " 首")
    .join("　");
}

function FillStatus({
  sourceNames,
  page,
  scope,
  fields,
  open,
  update,
}: Pick<Props, "scope" | "fields" | "open" | "sourceNames"> & {
  page: Page;
  update: () => void;
}) {
  const task = page.task;
  if (!task) return null;
  const eligible = ["full", "incremental"].includes(task.kind) && !page.parent;
  if (!eligible && !page.fillProgress.length) return null;
  const note = page.missingSources.length
    ? "等待恢复来源　" +
      page.missingSources.map((k) => sourceNames[k] || k).join("、")
    : page.position
      ? "排队中，当前队列为" + page.position
      : page.dispatch ||
        (!task.auto
          ? "未开启"
          : ["暂停", "运行中", "中断"].includes(task.status)
            ? "扫描完成后派发"
            : "未派发");
  return (
    <section className="fill-status" aria-label="补全进度">
      {eligible && (
        <div>
          <strong>自动补全　{note}</strong>
          {task.auto && (
            <small>
              {page.targetFields.map((k) => fields[k] || k).join("、")}
              {"　"}
              {task.sources.map((k) => sourceNames[k] || k).join("、")}
            </small>
          )}
          {page.missingSources.length > 0 && (
            <Button variant="outline" onClick={() => open("在线补全")}>
              设置来源
            </Button>
          )}
          {Object.keys(page.skipCounts).length > 0 && (
            <small>{totals(page.skipCounts)}</small>
          )}
        </div>
      )}
      {page.fillProgress.map((b) => (
        <div key={b.id}>
          <div className="lib-bar">
            <strong>
              {b.automatic ? "自动批次" : "关联批次"} #{b.id}　{b.state}
            </strong>
            <span>
              整批已处理 {b.done} / {b.total} 首
            </span>
            <Button variant="outline" onClick={() => open("batch", b.id)}>
              查看补全详情
            </Button>
            {b.automatic &&
              ["运行中", "暂停", "中断"].includes(b.state) &&
              (b.state === "运行中"
                ? ["pause", "cancel"]
                : ["resume", "cancel"]
              ).map((action) => (
                <Button
                  key={action}
                  variant="outline"
                  job={async () => {
                    if (
                      action === "cancel" &&
                      !confirm("取消该补全批次？已提交的结果会保留。")
                    )
                      return;
                    await api("batch", { action, batch: b.id, scope });
                    update();
                  }}
                >
                  {action === "pause"
                    ? "暂停补全"
                    : action === "resume"
                      ? "继续补全"
                      : "取消补全"}
                </Button>
              ))}
          </div>
          <progress
            aria-label={"补全批次 " + b.id}
            max={b.total || 1}
            value={b.done}
          />
          <small>
            {totals(b.counts)}{" "}
            {b.reason === "source_disabled"
              ? "原来源已停用，恢复后可继续。"
              : messages[b.reason] || b.reason}
            {b.reason === "source_disabled" && (
              <Button variant="outline" onClick={() => open("在线补全")}>
                设置来源
              </Button>
            )}
          </small>
        </div>
      ))}
    </section>
  );
}

/** 桌面并排核对待办，窄屏返回时恢复同一列表及滚动位置。 */
export function BrowserList(props: Props) {
  const [choice, choose] = useState<{
    sid: string;
    batch: number;
    scroll: number;
  }>();
  const [revision, bump] = useState(0);
  const { scope, fields, open, sourceNames, enabled } = props;
  if (props.action !== "inbox") return <List {...props} />;
  function back() {
    const offset = choice?.scroll || 0;
    choose(undefined);
    requestAnimationFrame(() => window.scrollTo(0, offset));
  }
  const refresh = async () => {
    bump((n) => n + 1);
    props.refresh();
  };
  return (
    <div className={choice ? "review-desk selected" : "review-desk"}>
      <div className="review-list">
        <List
          {...props}
          revision={revision}
          open={(action, id, sid) => {
            if (action === "review" && sid && id) {
              choose({ sid, batch: id, scroll: window.scrollY });
              requestAnimationFrame(() =>
                document
                  .querySelector(".review-detail")
                  ?.scrollIntoView({ block: "start" }),
              );
            } else {
              choose(undefined);
              open(action, id, sid);
            }
          }}
        />
      </div>
      {choice && (
        <div className="review-detail">
          <div className="lib-bar">
            <Button variant="outline" onClick={back}>
              返回待处理
            </Button>
            <Button
              variant="outline"
              onClick={() => open("batch", choice.batch)}
            >
              查看补全任务 #{choice.batch}
            </Button>
          </div>
          <Song
            key={choice.batch + ":" + choice.sid}
            scope={scope}
            sid={choice.sid}
            batch={choice.batch}
            fields={fields}
            sources={Object.entries(sourceNames).map(([id, name]) => ({
              id,
              name,
              enabled: enabled.includes(id),
              description: "",
              timeout: 10,
            }))}
            refresh={refresh}
            complete={async (token) => {
              await api("batch", {
                scope,
                action: "reviewed",
                sid: choice.sid,
                batch: choice.batch,
                token,
              });
              await refresh();
              back();
            }}
          />
        </div>
      )}
    </div>
  );
}

function List({
  revision,
  sourceNames,
  scope,
  action,
  tid,
  fields,
  kinds,
  open,
  refresh,
  active,
  authorize,
  ready,
  control,
  memory,
}: Props & { revision?: number }) {
  const [expanded, expand] = useState("");
  const [picked, pick] = useState<string[]>([]);
  const memoryKey = scope + ":" + action + ":" + tid;
  const prior = memory.get(memoryKey);
  const [filters, set] = useState(
    prior
      ? {
          score: prior.score || 0,
          completed: !!prior.completed,
          queue: prior.queue || "待复核",
          page: prior.page,
          q: prior.q,
          change: prior.change,
          stage: prior.stage,
          source: prior.source,
          missing: prior.missing,
          required_fields: prior.required_fields || [],
        }
      : {
          score: 0,
          completed: false,
          queue: "待复核",
          page: 0,
          q: "",
          change: "",
          stage: "",
          source: "",
          missing: "",
          required_fields: [] as string[],
        },
  );
  const remember = () =>
    memory.set(memoryKey, { ...filters, scroll: window.scrollY });
  useEffect(() => {
    if (action !== "scanDetail" && action !== "jobs" && action !== "inbox")
      return;
    memory.set(memoryKey, { ...filters, scroll: prior?.scroll || 0 });
    window.addEventListener("pagehide", remember, true);
    return () => window.removeEventListener("pagehide", remember, true);
  }, [memoryKey, filters]);
  const [page, show] = useState<Page>(),
    [error, fail] = useState(""),
    [tick, reload] = useState(0);
  const change = (v: Partial<typeof filters>) => {
    expand("");
    if (v.page === undefined) pick([]);
    show(undefined);
    set({ ...filters, page: 0, ...v });
  };
  useEffect(() => {
    if (!scope) return;
    let alive = true,
      timer: number;
    let restore =
      !!prior && !page && prior.page === filters.page && prior.q === filters.q;
    async function load() {
      try {
        const result = await api<Page>("library", {
          scope,
          action,
          tid,
          ...filters,
        });
        if (!alive) return;
        if (action === "inbox" && filters.page > 0 && !result.items.length) {
          change({ page: filters.page - 1 });
          return;
        }
        show(result);
        if (restore && prior) {
          restore = false;
          requestAnimationFrame(() => {
            if (alive) window.scrollTo(0, prior.scroll);
          });
        }
        fail("");
        if (
          action === "jobs" ||
          (action === "scanDetail" &&
            (active ||
              result.task?.status === "运行中" ||
              result.task?.status === "暂停" ||
              ["等待", "等待来源"].includes(result.dispatch) ||
              result.links.some((l) => l.state === "运行中")))
        )
          timer = window.setTimeout(load, 3000);
      } catch (e) {
        if (alive) fail(String(e));
      }
    }
    timer = window.setTimeout(load, 120);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [scope, action, tid, filters, tick, active, revision]);
  const title = {
    jobs: "任务记录",
    scanDetail: "扫描详情 #" + tid,
    albumList: "专辑",
    inbox: "补全待处理",
  }[action];
  const labels = (v: string[]) =>
    v ? v.map((k) => fields[k] || k).join("、") || "无" : "未记录";
  return (
    <Panel
      title={title}
      action={
        action === "scanDetail" ? (
          <Button variant="outline" onClick={() => open("jobs")}>
            返回任务记录
          </Button>
        ) : undefined
      }
    >
      <div className="lib-bar">
        {action === "jobs" ? (
          <>
            <select
              aria-label="任务类型"
              value={filters.source}
              onChange={(e) => change({ source: e.target.value })}
            >
              <option value="">全部任务</option>
              <option value="scan">扫描与调查</option>
              <option value="batch">补全</option>
              <option value="writeJob">全部原文件任务</option>
              {Object.entries(writeKinds).map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
            <select
              aria-label="任务进度"
              value={filters.stage}
              onChange={(e) => change({ stage: e.target.value })}
            >
              <option value="">全部状态</option>
              <option value="active">进行中</option>
              <option value="closed">已结束</option>
            </select>
          </>
        ) : (
          <input
            placeholder={action === "albumList" ? "搜索专辑、艺人" : "搜索歌曲"}
            maxLength={128}
            value={filters.q}
            onChange={(e) => change({ q: e.target.value })}
          />
        )}
        {action === "inbox" && (
          <>
            <select
              aria-label="来源任务"
              value={tid}
              onChange={(e) => open("inbox", Number(e.target.value))}
            >
              <option value={0}>全部补全任务</option>
              {Array.from(
                new Set([...(page?.batches || []), ...(tid ? [tid] : [])]),
              ).map((id) => (
                <option key={id} value={id}>
                  补全 #{id}
                </option>
              ))}
            </select>
            <select
              aria-label="复核状态"
              value={filters.completed ? "done" : filters.queue}
              onChange={(e) =>
                change({
                  completed: e.target.value === "done",
                  queue: e.target.value === "done" ? "待复核" : e.target.value,
                })
              }
            >
              {[
                "待复核",
                "待补查",
                "等待重试",
                "重试已结束",
                "来源不可用",
                "无匹配",
              ].map((q) => (
                <option key={q} value={q}>
                  {q}
                </option>
              ))}
              <option value="done">已处理</option>
            </select>
            <select
              aria-label="最低评分"
              value={filters.score}
              onChange={(e) => change({ score: Number(e.target.value) })}
            >
              {[0, 60, 70, 80, 90, 95].map((v) => (
                <option key={v} value={v}>
                  {v ? "至少 " + v + " 分" : "全部评分"}
                </option>
              ))}
            </select>
            <select
              aria-label="待处理字段"
              value={filters.missing}
              onChange={(e) => change({ missing: e.target.value })}
            >
              <option value="">全部字段</option>
              {keys.map((k) => (
                <option key={k} value={k}>
                  {fields[k]}
                </option>
              ))}
            </select>
            <details>
              <summary>
                同时缺少
                {filters.required_fields.length
                  ? " · " +
                    filters.required_fields.map((k) => fields[k]).join("、")
                  : ""}
              </summary>
              {keys.map((k) => (
                <label key={k}>
                  <input
                    type="checkbox"
                    checked={filters.required_fields.includes(k)}
                    onChange={(e) =>
                      change({
                        required_fields: e.target.checked
                          ? [...filters.required_fields, k]
                          : filters.required_fields.filter((x) => x !== k),
                      })
                    }
                  />
                  {fields[k]}
                </label>
              ))}
            </details>
            <select
              aria-label="待处理原因"
              value={filters.stage}
              onChange={(e) => change({ stage: e.target.value })}
            >
              <option value="">全部原因</option>
              {[
                "没有匹配候选",
                "已补",
                "仅生成候选",
                "版本冲突",
                "证据不足",
                "无候选",
              ].map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
            <select
              aria-label="候选平台"
              value={filters.source}
              onChange={(e) => change({ source: e.target.value })}
            >
              <option value="">全部平台</option>
              {Object.entries({
                netease: "网易云音乐",
                qq: "QQ 音乐",
                kugou: "酷狗音乐",
                mb: "MusicBrainz",
                lrc: "LRCLIB",
                tencent: "腾讯云音速达",
              }).map(([key, label]) => (
                <option value={key} key={key}>
                  {label}
                </option>
              ))}
            </select>
          </>
        )}
        {action === "inbox" && !!tid && (
          <Button variant="outline" onClick={() => open("inbox")}>
            补全 #{tid} ×
          </Button>
        )}
        {action === "scanDetail" && (
          <>
            <Button
              variant="outline"
              onClick={() => {
                remember();
                open("失败排查", tid);
              }}
            >
              失败排查
            </Button>
            <Button
              variant="outline"
              onClick={() => {
                remember();
                open("调查报告", tid);
              }}
            >
              调查报告
            </Button>
            <select
              aria-label="扫描缺失字段"
              value={filters.missing}
              onChange={(e) => change({ missing: e.target.value })}
            >
              <option value="">全部字段</option>
              {Object.entries(fields).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </>
        )}
      </div>
      {error ? (
        <p role="alert">
          {error}
          <Button job={async () => reload(tick + 1)}>重试</Button>
        </p>
      ) : !scope ? (
        <p>请先扫描乐库。</p>
      ) : !page ? (
        <p>正在载入…</p>
      ) : (
        <>
          {page.task && (
            <>
              <p>
                {when(page.task.started)}　{kinds[page.task.kind]}
                {"　"}
                {page.task.status}　已处理 {page.task.done} 首
              </p>
              <div className="lib-bar">
                {["运行中", "暂停"].includes(page.task.status) && (
                  <>
                    <Button
                      job={async () => {
                        await control(
                          page.task?.status === "暂停" ? "resume" : "pause",
                          tid,
                        );
                        reload(tick + 1);
                      }}
                    >
                      {page.task.status === "暂停" ? "继续" : "暂停"}
                    </Button>
                    <Button
                      variant="outline"
                      job={async () => {
                        await control("cancel", tid);
                        reload(tick + 1);
                      }}
                    >
                      取消扫描
                    </Button>
                  </>
                )}
                {page.parent && (
                  <Button
                    variant="outline"
                    onClick={() => open("scan", page.parent)}
                  >
                    原任务 #{page.parent}
                  </Button>
                )}
                {page.retries.map((id) => (
                  <Button
                    key={id}
                    variant="outline"
                    onClick={() => open("scan", id)}
                  >
                    重试 #{id}
                  </Button>
                ))}
                {page.dispatch.startsWith("等待") && (
                  <Button
                    variant="outline"
                    job={async () => {
                      await api("library", {
                        scope,
                        action: "cancelDispatch",
                        tid,
                      });
                      reload(tick + 1);
                      refresh();
                    }}
                  >
                    取消等待
                  </Button>
                )}

                {!!picked.length && (
                  <Button
                    onClick={() =>
                      open("fill", tid, JSON.stringify({ ids: picked }))
                    }
                  >
                    补全所选 {picked.length} 首
                  </Button>
                )}
                {!!page.counts["缺失"] &&
                  (!filters.stage || filters.stage === "缺失") && (
                    <Button
                      variant="outline"
                      onClick={() =>
                        open(
                          "fill",
                          tid,
                          JSON.stringify({
                            change: filters.change,
                            q: filters.q,
                            missing: filters.missing,
                          }),
                        )
                      }
                    >
                      补全筛选范围内全部缺失项
                    </Button>
                  )}
              </div>
              <FillStatus
                sourceNames={sourceNames}
                page={page}
                scope={scope}
                fields={fields}
                open={(view, id) => {
                  remember();
                  open(view, id);
                }}
                update={() => {
                  reload(tick + 1);
                  refresh();
                }}
              />
              {page.task.error && (
                <p role="status">
                  {messages[page.task.error] || page.task.error}
                </p>
              )}
              {!!page.task.planned ? (
                <div className="task-meter">
                  <progress value={page.task.done} max={page.task.planned} />
                  {page.task.done} / {page.task.planned} 首
                </div>
              ) : page.task.status === "运行中" ? (
                <p>
                  正在枚举并核对歌曲　已发现{" "}
                  {Object.values(page.counts).reduce((a, b) => a + b, 0)} 首
                </p>
              ) : null}
              {page.task.restartable && (
                <div className="lib-task">
                  {authorize}
                  <Button
                    disabled={!ready || active}
                    job={async () => {
                      await control("restart", tid);
                      reload(tick + 1);
                    }}
                  >
                    重新授权续扫
                  </Button>
                </div>
              )}
              <details className="task-more">
                <summary>扫描参数、读取量与导出</summary>
                <p>
                  {page.task.scopeName || "范围未记录"}
                  {"　"}
                  {page.task.auto
                    ? "自动补全　" +
                      page.task.sources
                        .map((k) => sourceNames[k] || k)
                        .join("、")
                    : "未开启自动补全"}{" "}
                  {"　"}读取 {size(page.task.bytes)}
                  {"　"}
                  {elapsed(page.task.started, page.task.ended)}
                </p>
                <Progress rows={page.task.progress} />
                <Download query={{ scope, tid, name: "task" }} />
              </details>
              {!!Object.keys(page.changes).length && (
                <div className="lib-bar">
                  <select
                    aria-label="增量变化"
                    value={filters.change}
                    onChange={(e) => change({ change: e.target.value })}
                  >
                    <option value="">全部变化</option>
                    {Object.entries(page.changes).map(([k, v]) => (
                      <option key={k} value={k}>
                        {k} {v}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div className="lib-bar">
                {["", ...Object.keys(page.counts)].map((k) => (
                  <Button
                    key={k}
                    variant={filters.stage === k ? "primary" : "outline"}
                    onClick={() => change({ stage: k })}
                  >
                    {k
                      ? k + " " + page.counts[k]
                      : "全部 " +
                        Object.values(page.counts).reduce((a, b) => a + b, 0)}
                  </Button>
                ))}
              </div>
            </>
          )}
          {!page.total && (
            <p className="muted">
              {action === "inbox"
                ? filters.completed
                  ? "暂无已处理歌曲"
                  : "暂无待处理歌曲"
                : "暂无符合条件的记录"}
            </p>
          )}
          {action === "scanDetail"
            ? !!page.items.length && (
                <div className="scan-table">
                  <table>
                    <thead>
                      <tr>
                        {[
                          "选择",
                          "歌曲",
                          "歌手",
                          "专辑",
                          "扫描结果",
                          "当前缺失",
                        ].map((k) => (
                          <th key={k}>{k}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {page.items.map((r) => (
                        <Fragment key={r.sid}>
                          <tr>
                            <td>
                              {r.result === "缺失" && (
                                <input
                                  type="checkbox"
                                  aria-label={"选择 " + r.sid}
                                  checked={picked.includes(r.sid)}
                                  disabled={
                                    picked.length >= 100 &&
                                    !picked.includes(r.sid)
                                  }
                                  onChange={(e) =>
                                    pick(
                                      e.target.checked
                                        ? [...picked, r.sid]
                                        : picked.filter((s) => s !== r.sid),
                                    )
                                  }
                                />
                              )}
                            </td>
                            <td>
                              <Button
                                variant="ghost"
                                aria-expanded={expanded === r.sid}
                                onClick={() =>
                                  expand(expanded === r.sid ? "" : r.sid)
                                }
                              >
                                {r.summary.title || r.sid}
                              </Button>
                            </td>
                            <td>{r.summary.artist || "—"}</td>
                            <td>{r.summary.album || "—"}</td>
                            <td>
                              {r.result ||
                                (r.state === "待处理"
                                  ? r.state
                                  : "历史未记录")}{" "}
                              {r.change && "　" + r.change}
                              <small>
                                {r.gaps?.length ? "缺" + labels(r.gaps) : ""}
                              </small>
                            </td>
                            <td>
                              {r.current?.length === 0 && r.gaps?.length
                                ? r.gaps.some((k) =>
                                    r.currentUnknown?.includes(k),
                                  )
                                  ? "未核实"
                                  : "已补齐"
                                : labels(r.current)}
                            </td>
                          </tr>
                          {expanded === r.sid && (
                            <tr className="scan-comparison">
                              <td colSpan={6}>
                                <Comparison
                                  scope={scope}
                                  tid={tid}
                                  row={r}
                                  fields={fields}
                                />
                                {r.dispatchNote && (
                                  <p>自动补全　{r.dispatchNote}</p>
                                )}
                                {r.destinations.map((b) => (
                                  <Button
                                    key={b.id}
                                    variant="outline"
                                    onClick={() => {
                                      remember();
                                      open("batch", b.id);
                                    }}
                                  >
                                    补全 #{b.id}　{b.state} {b.reason}
                                  </Button>
                                ))}
                                {r.current && (
                                  <Button
                                    variant="outline"
                                    onClick={() => {
                                      remember();
                                      open("song", 0, r.sid);
                                    }}
                                  >
                                    查看当前资料
                                  </Button>
                                )}
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      ))}
                    </tbody>
                  </table>
                </div>
              )
            : page.items.map((r) => (
                <button
                  className="lib-entry"
                  onClickCapture={remember}
                  key={r.key || (r.sid ? r.batch + r.sid : r.type + r.id)}
                  onClick={() =>
                    action === "jobs"
                      ? open(r.type, r.id)
                      : action === "inbox"
                        ? open("review", r.batch, r.sid)
                        : open("album", 0, r.key)
                  }
                >
                  {action === "jobs" && r.type === "writeJob" ? (
                    <WriteSummary item={r} />
                  ) : action === "jobs" ? (
                    <>
                      <strong>
                        {kinds[r.kind] || r.kind} #{r.id}
                      </strong>
                      <span>
                        {when(r.started)}　{r.origin}
                        {"　"}
                        {elapsed(r.started, r.ended)}　已处理 {r.done}
                        {r.planned ? " / " + r.planned : ""} 首
                        <small>
                          {Object.entries(r.counts)
                            .map(([k, v]) => k + " " + v)
                            .join("　")}{" "}
                          {messages[r.reason] || r.reason}
                        </small>
                        {!!r.planned &&
                          ["运行中", "暂停", "中断"].includes(r.state) && (
                            <progress value={r.done} max={r.planned} />
                          )}
                      </span>
                      <b>
                        {r.state}{" "}
                        {r.position
                          ? "排队中，当前队列为" + r.position
                          : r.missingSources?.length
                            ? "等待恢复来源"
                            : r.dispatch}
                      </b>
                    </>
                  ) : action === "inbox" ? (
                    <>
                      <strong>
                        {r.title || r.sid}
                        <small>{r.artist || r.sid}</small>
                      </strong>
                      <span>
                        {r.reason}
                        <small>
                          {filters.completed
                            ? "已处理"
                            : "剩余　" + labels(r.remaining)}
                        </small>
                      </span>
                      <b>补全 #{r.batch}</b>
                    </>
                  ) : (
                    <>
                      <strong>
                        {r.cover && (
                          <img
                            width={44}
                            height={44}
                            loading="lazy"
                            alt=""
                            src={r.cover}
                          />
                        )}
                        {r.key === "unknown"
                          ? "未归类"
                          : r.album || "未命名专辑"}
                      </strong>
                      <span>
                        {r.artist}　{r.year}
                      </span>
                      <b>
                        {r.songs} 首　缺失 {r.gaps}
                      </b>
                    </>
                  )}
                </button>
              ))}
          {page.total > 50 && (
            <div className="lib-bar">
              <Button
                disabled={!filters.page}
                onClick={() => change({ page: filters.page - 1 })}
              >
                上一页
              </Button>
              第 {filters.page + 1} 页　共 {page.total} 条
              <Button
                disabled={(filters.page + 1) * 50 >= page.total}
                onClick={() => change({ page: filters.page + 1 })}
              >
                下一页
              </Button>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}

/** 设置只保存本库的自动补全偏好，来源由全局界面管理。 */
export function Preferences({
  scope,
  prefs,
  fields,
  refresh,
  open,
}: {
  scope: string;
  prefs: Prefs;
  fields: Labels;
  refresh: () => Promise<void>;
  open: (tab: string) => void;
}) {
  const [p, set] = useState(prefs);
  return (
    <Panel title="资料库设置">
      {scope && (
        <>
          <div className="lib-bar">
            <input
              aria-label="资料库别名"
              maxLength={64}
              placeholder="资料库别名"
              value={p.alias}
              onChange={(e) => set({ ...p, alias: e.target.value })}
            />
            <label>
              <input
                type="checkbox"
                disabled={p.mode === "strict"}
                checked={p.albumSearch}
                onChange={(e) => set({ ...p, albumSearch: e.target.checked })}
              />{" "}
              智能补全时向已启用的网易云和 QQ 音乐发送专辑名核对曲目
            </label>
            <Mode value={p.mode} set={(mode) => set({ ...p, mode })} />
            <label>
              <input
                type="checkbox"
                checked={p.auto}
                onChange={(e) => set({ ...p, auto: e.target.checked })}
              />{" "}
              扫描后自动补全
            </label>
          </div>
          <p>
            本库默认设置可在发起扫描时临时更改。开启后会向已启用的平台发送歌曲匹配信息。仅将高可信的缺失字段写入本地资料库，保留原文件。
          </p>
          <div className="lib-bar">
            {keys.map((k) => (
              <label key={k}>
                <input
                  type="checkbox"
                  checked={p.fields.includes(k)}
                  onChange={(e) =>
                    set({
                      ...p,
                      fields: e.target.checked
                        ? [...p.fields, k]
                        : p.fields.filter((v) => v !== k),
                    })
                  }
                />{" "}
                {fields[k]}
              </label>
            ))}
          </div>
          <p>
            当前来源{"　"}
            {prefs.sources.map((k) => prefs.sourceNames[k] || k).join("、") ||
              "未启用"}
            {"　"}
            {!prefs.sources.some((s) => s !== "caa") &&
              "请先启用检索来源，否则只能扫描。"}
          </p>
          <Button
            disabled={!p.fields.length}
            job={async () => {
              await api("library", {
                action: "preferences",
                scope,
                name: p.alias,
                auto_fill: p.auto,
                album_search: p.albumSearch,
                mode: p.mode,
                fields: p.fields,
              });
              await refresh();
              notify("资料库设置已保存");
            }}
          >
            保存本库设置
          </Button>
          <PlayerSettings key={scope} scope={scope} />
        </>
      )}
      <p>在线来源、备份与恢复影响所有资料库，备份包含封面和歌词。</p>
      <div className="lib-bar">
        <Button variant="outline" onClick={() => open("在线补全")}>
          在线来源
        </Button>
        <Button variant="outline" onClick={() => open("资料库维护")}>
          资料库维护
        </Button>
      </div>
    </Panel>
  );
}

function elapsed(start: number, end: number) {
  if (!end || !start) return "—";
  const seconds = Math.max(0, end - start);
  return "耗时 " + Math.floor(seconds / 60) + " 分 " + (seconds % 60) + " 秒";
}

type Compared = {
  available: boolean;
  items: {
    field: string;
    before: string;
    now: string;
    source: string;
    locked: boolean;
  }[];
};
function Comparison({
  scope,
  tid,
  row,
  fields,
}: {
  scope: string;
  tid: number;
  row: Row;
  fields: Labels;
}) {
  const [data, show] = useState<Compared>(),
    [error, fail] = useState(""),
    [tick, reload] = useState(0);
  useEffect(() => {
    let active = true;
    api<Compared>("library", {
      action: "compareScan",
      scope,
      tid,
      sid: row.sid,
    })
      .then((result) => {
        if (active) {
          show(result);
          fail("");
        }
      })
      .catch((e) => {
        if (active) fail(String(e));
      });
    return () => {
      active = false;
    };
  }, [scope, tid, row.sid, tick]);
  return (
    <section>
      <strong>扫描时与当前资料　{row.sid}</strong>
      {Object.entries(JSON.parse(row.errors || "{}") as Labels).map(
        ([k, v]) => (
          <p key={k}>
            {k}　{messages[v] || v}
          </p>
        ),
      )}
      {error ? (
        <p role="alert">
          {error}
          <Button onClick={() => reload(tick + 1)}>重试</Button>
        </p>
      ) : !data ? (
        <p>正在读取…</p>
      ) : (
        <>
          {!data.available && <p>当前资料不可用或歌曲身份已变化。</p>}
          <div className="field-diff">
            <b>字段</b>
            <b>扫描时</b>
            <b>当前</b>
            <b>当前来源</b>
            {data.items.map((v) => (
              <Fragment key={v.field}>
                <span>{fields[v.field]}</span>
                <span>{v.before}</span>
                <span className={v.before !== v.now ? "changed" : ""}>
                  {v.now}
                  {v.locked && "　锁定"}
                </span>
                <span>{v.source || "—"}</span>
              </Fragment>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
