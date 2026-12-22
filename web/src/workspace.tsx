import { useEffect, useState } from "react";
import { api, when } from "./api";
import { Button, Panel, notify } from "./ui";
import { keys } from "./online";

export type Prefs = {
  alias: string;
  auto: boolean;
  fields: string[];
  sources: string[];
};
type Labels = Record<string, string>;
type Row = {
  id: number;
  type: string;
  kind: string;
  started: number;
  ended: number;
  state: string;
  done: number;
  dispatch: string;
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
  current: string[];
  result: string;
  title: string;
  batch: number;
  reason: string;
  errors: string;
};
type Page = {
  parent?: number;
  retries: number[];
  items: Row[];
  total: number;
  task?: { kind: string; status: string; done: number; started: number };
  counts: Record<string, number>;
  links: { id: number; state: string }[];
  dispatch: string;
};
type Action = "jobs" | "scanDetail" | "albumList" | "inbox";
type Props = {
  scope: string;
  action: Action;
  tid: number;
  fields: Labels;
  kinds: Labels;
  open: (action: string, id?: number, value?: string) => void;
  refresh: () => void;
  active: boolean;
  memory: Map<
    string,
    {
      page: number;
      q: string;
      stage: string;
      source: string;
      missing: string;
      scroll: number;
    }
  >;
};

/** 按库查询当前页，离开视图后忽略旧响应并停止轮询。 */
export function BrowserList({
  scope,
  action,
  tid,
  fields,
  kinds,
  open,
  refresh,
  active,
  memory,
}: Props) {
  const [picked, pick] = useState<string[]>([]);
  const memoryKey = scope + ":" + action + ":" + tid;
  const prior = memory.get(memoryKey);
  const [filters, set] = useState(
    prior
      ? {
          page: prior.page,
          q: prior.q,
          stage: prior.stage,
          source: prior.source,
          missing: prior.missing,
        }
      : {
          page: 0,
          q: "",
          stage: "",
          source: "",
          missing: "",
        },
  );
  const remember = () =>
    memory.set(memoryKey, { ...filters, scroll: window.scrollY });
  const [page, show] = useState<Page>(),
    [error, fail] = useState(""),
    [tick, reload] = useState(0);
  const change = (v: Partial<typeof filters>) => {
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
  }, [scope, action, tid, filters, tick, active]);
  const title = {
    jobs: "任务记录",
    scanDetail: "扫描详情 #" + tid,
    albumList: "专辑",
    inbox: "补全待处理",
  }[action];
  const labels = (v: string[]) =>
    v ? v.map((k) => fields[k] || k).join("、") || "无" : "未记录";
  return (
    <Panel title={title}>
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
            <select
              aria-label="待处理原因"
              value={filters.stage}
              onChange={(e) => change({ stage: e.target.value })}
            >
              <option value="">全部原因</option>
              {["没有匹配候选", "已补", "仅生成候选"].map((v) => (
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
            <Button variant="outline" onClick={() => open("失败排查", tid)}>
              失败排查
            </Button>
            <Button variant="outline" onClick={() => open("调查报告", tid)}>
              调查报告
            </Button>
            <Button variant="outline" onClick={() => open("扫描任务")}>
              扫描控制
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
                {when(page.task.started)} · {kinds[page.task.kind]} ·{" "}
                {page.task.status} · 已处理 {page.task.done} 首　{page.dispatch}
              </p>
              <div className="lib-bar">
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
                {page.links.map((b) => (
                  <Button key={b.id} onClick={() => open("batch", b.id)}>
                    补全 #{b.id} · {b.state}
                  </Button>
                ))}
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
              <div className="lib-bar">
                {["", ...Object.keys(page.counts)].map((k) => (
                  <Button
                    key={k}
                    variant={filters.stage === k ? "primary" : "outline"}
                    onClick={() => change({ stage: k })}
                  >
                    {k ? k + " " + page.counts[k] : "全部"}
                  </Button>
                ))}
              </div>
            </>
          )}
          {!page.total && (
            <p className="muted">
              {action === "inbox" ? "暂无待处理歌曲" : "暂无符合条件的记录"}
            </p>
          )}
          {page.items.map((r) =>
            action === "scanDetail" ? (
              <details key={r.sid} className="lib-task">
                <summary>
                  {r.result === "缺失" && (
                    <input
                      type="checkbox"
                      aria-label={"选择 " + r.sid}
                      checked={picked.includes(r.sid)}
                      disabled={picked.length >= 100 && !picked.includes(r.sid)}
                      onChange={(e) =>
                        pick(
                          e.target.checked
                            ? [...picked, r.sid]
                            : picked.filter((s) => s !== r.sid),
                        )
                      }
                    />
                  )}
                  {r.summary.title || r.sid}　{r.summary.artist}　
                  {r.summary.album} ·{" "}
                  {r.result || (r.state === "待处理" ? r.state : "历史未记录")}{" "}
                  {r.state === "跳过" && " · 未变化"}{" "}
                  {r.gaps?.length ? " · 缺" + labels(r.gaps) : ""}
                </summary>
                <p>
                  扫描时缺失　{labels(r.gaps)}　当前缺失　{labels(r.current)}
                </p>
                {!!r.unknown?.length && <p>未核实　{labels(r.unknown)}</p>}
                {!!r.locked?.length && <p>已锁定　{labels(r.locked)}</p>}
                {r.destinations.map((b) => (
                  <Button
                    key={b.id}
                    variant="outline"
                    onClick={() => open("batch", b.id)}
                  >
                    补全 #{b.id} · {b.state} {b.reason}
                  </Button>
                ))}
                {r.errors !== "{}" && <p>{r.errors}</p>}
                <Button
                  variant="outline"
                  onClick={() => open("song", 0, r.sid)}
                >
                  查看当前资料
                </Button>
              </details>
            ) : (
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
                {action === "jobs" ? (
                  <>
                    <strong>
                      {kinds[r.kind] || r.kind} #{r.id}
                    </strong>
                    <span>
                      {when(r.started)} ·{" "}
                      {r.ended ? when(r.ended) : "结束时间未知"} · 已处理{" "}
                      {r.done} 首
                    </span>
                    <b>
                      {r.state} {r.dispatch}
                    </b>
                  </>
                ) : action === "inbox" ? (
                  <>
                    <strong>{r.title || r.sid}</strong>
                    <span>{r.reason}</span>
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
                      {r.key === "unknown" ? "未归类" : r.album || "未命名专辑"}
                    </strong>
                    <span>
                      {r.artist}　{r.year}
                    </span>
                    <b>
                      {r.songs} 首 · 缺失 {r.gaps}
                    </b>
                  </>
                )}
              </button>
            ),
          )}
          {page.total > 50 && (
            <div className="lib-bar">
              <Button
                disabled={!filters.page}
                onClick={() => change({ page: filters.page - 1 })}
              >
                上一页
              </Button>
              第 {filters.page + 1} 页 · 共 {page.total} 条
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
                checked={p.auto}
                onChange={(e) => set({ ...p, auto: e.target.checked })}
              />{" "}
              扫描后自动补全
            </label>
          </div>
          <p>
            开启后会向已启用的平台发送歌曲匹配信息。仅将高可信的缺失字段写入本地资料库，保留原文件。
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
          <Button
            disabled={!p.fields.length}
            job={async () => {
              await api("library", {
                action: "preferences",
                scope,
                name: p.alias,
                auto_fill: p.auto,
                fields: p.fields,
              });
              await refresh();
              notify("资料库设置已保存");
            }}
          >
            保存本库设置
          </Button>
        </>
      )}
      <p>在线来源、备份与恢复影响所有资料库，备份包含封面和歌词。</p>
      <div className="lib-bar">
        <Button variant="outline" onClick={() => open("在线补全")}>
          在线来源
        </Button>
        <Button variant="outline" onClick={() => open("扫描任务")}>
          高级扫描
        </Button>
        <Button variant="outline" onClick={() => open("资料库维护")}>
          资料库维护
        </Button>
      </div>
    </Panel>
  );
}
