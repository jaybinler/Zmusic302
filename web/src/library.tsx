import { useState, useEffect, useRef } from "react";
import { BrowserList, Preferences, type Prefs } from "./workspace";
import { Reports, Albums } from "./reports";
import { api, requestId, when, messages } from "./api";
import { Panel, Button, notify } from "./ui";
import { useMusicAccount } from "./account";
import type { Snapshot } from "./api";
import { RefreshCw, DatabaseBackup, ScanSearch } from "lucide-react";

import { Audit, Cleanup, Differences } from "./audit";
import { Batch } from "./batch";
import { Online } from "./online";
import { Corrections } from "./corrections";
import { Insights } from "./insights";
const fields: Record<string, string> = {
  title: "曲名",
  artist: "歌手",
  album: "专辑",
  albumId: "专辑 ID",
  coverArt: "封面",
  duration: "时长（秒）",
  albumArtist: "专辑艺术家",
  discNumber: "碟号",
  track: "轨号",
  year: "年份",
  lyrics: "歌词",
};
const kinds: Record<string, string> = {
  full: "全量扫描",
  incremental: "增量扫描",
  tags: "读取标签",
  companions: "伴随扫描",
  search: "搜索回查",
  probe: "对照调查",
};
const sources = [
  "原曲",
  "极音乐界面",
  "search3",
  "getSong",
  "网关搜索",
  "网关详情",
  "音流",
];
type Track = {
  fill?: string;
  gaps: string[];
  unknowns: string[];
  id: number;
  sid: string;
  summary: Record<string, string>;
  review: number;
  updated: number;
};
type Task = {
  id: number;
  kind: string;
  status: string;
  started: number;
  done: number;
  bytes: number;
  error: string;
  progress: {
    fmt: string;
    state: string;
    n: number;
    audio: number;
    extra: number;
  }[];
};
type Overview = {
  preferences: Prefs;
  aliases: Record<string, string>;
  bound: string;
  metrics: number[];
  lastEffectiveScan: number | null;
  recent?: {
    id: number;
    status: string;
    started: number;
    done: number;
    recorded: number;
    failed: number;
    gaps: number;
    fill?: string;
    dispatch: string;
    batch: number;
  };
  history: Task[];
  scopes: string[];
  scope: string;
  stats: number[];
  total: number;
  rows: Track[];
  tasks: Task[];
  active: boolean;
  paused: boolean;
  bytes: number;
  version: number;
  backups: string[];
  dropped: number;
};
type Evidence = {
  comparison: {
    field: string;
    cells: Record<string, string>;
    first: string[];
  }[];
  values: Record<string, Record<string, string>>;
  updated: Record<string, number>;
  previous: Record<string, Record<string, string>>;
  attempts: {
    task: number;
    state: string;
    errors: string;
    stamp: number;
    audio: number;
    extra: number;
  }[];
  preview?: string;
};

const call = <T,>(action: string, params = {}) =>
  api<T>("library", { action, ...params });
const explain = (v: string) => messages[v] || v;

/** 人工核验仅记录现场看到的字段，留空表示尚未核验。 */
function EvidenceView({
  initial,
  scope,
  track,
  close,
}: {
  initial: Evidence;
  scope: string;
  track: Track;
  close: () => void;
}) {
  const [d, set] = useState(initial),
    [name, N] = useState("音流"),
    [key, K] = useState("title"),
    [value, V] = useState("");
  async function record(v: string) {
    set(
      await call<Evidence>("observe", {
        scope,
        tid: track.id,
        name,
        values: { ...d.values[name], [key]: v },
      }),
    );
    V("");
    notify("已记录现场结果");
  }
  return (
    <Panel
      title={track.summary.title || track.sid}
      action={
        <Button variant="outline" onClick={close}>
          关闭对照
        </Button>
      }
    >
      <p className="muted">
        —
        表示未验证或不适用。首次差异分别沿搜索和详情两条路径比较。网关结果来自进程内请求或已采集的实际响应。
      </p>
      <div className="lib-scroll">
        <table>
          <thead>
            <tr>
              <th>字段</th>
              {sources.map((s) => (
                <th key={s}>{s}</th>
              ))}
              <th>首次差异</th>
            </tr>
          </thead>
          <tbody>
            {d.comparison.map((r) => (
              <tr key={r.field}>
                <th>{fields[r.field]}</th>
                {sources.map((s) => (
                  <td key={s} title={d.updated[s] ? when(d.updated[s]) : ""}>
                    {r.cells[s] === undefined
                      ? "—"
                      : !r.cells[s]
                        ? "缺失"
                        : r.field === "lyrics"
                          ? "有"
                          : r.cells[s]}
                  </td>
                ))}
                <td>{r.first.join("、") || "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="lib-bar">
        {Object.entries(d.values["资源"] || {}).map(([k, v]) => (
          <small key={k}>
            {k} · {v}
          </small>
        ))}
      </div>
      {Object.entries(d.previous).map(([s, v]) => (
        <details key={s}>
          <summary>
            {s} · 历史成功值 · {when(d.updated[s])}（本次未验证）
          </summary>
          <pre>{JSON.stringify(v, null, 2)}</pre>
        </details>
      ))}
      {["标签证据", "搜索证据"].map(
        (k) =>
          d.values[k] && (
            <details key={k}>
              <summary>{k}</summary>
              {Object.entries(d.values[k]).map(([name, value]) => (
                <p key={name}>
                  {fields[name] || name} · {value}
                </p>
              ))}
            </details>
          ),
      )}
      {d.values["伴随"]?.lyrics && (
        <details>
          <summary>伴随歌词</summary>
          <pre>{d.values["伴随"].lyrics}</pre>
        </details>
      )}
      {d.attempts.map((t) => (
        <p key={t.task}>
          #{t.task} · {t.state} · 原曲 {t.audio} B · 伴随 {t.extra} B　
          {Object.entries(JSON.parse(t.errors) as Record<string, string>)
            .map(([k, v]) => k + " · " + explain(v))
            .join("，")}
        </p>
      ))}
      {d.preview && <img width="160" src={d.preview} alt="内嵌封面" />}
      {d.values["原曲"]?.lyrics && (
        <details>
          <summary>查看内嵌歌词</summary>
          <pre>{d.values["原曲"].lyrics}</pre>
        </details>
      )}
      <h3>现场核验</h3>
      <div className="lib-bar">
        <select
          aria-label="核验来源"
          value={name}
          onChange={(e) => {
            N(e.target.value);
            V("");
          }}
        >
          <option>音流</option>
          <option>极音乐界面</option>
        </select>
        <select
          aria-label="核验字段"
          value={key}
          onChange={(e) => {
            K(e.target.value);
            V("");
          }}
        >
          {Object.entries(fields).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        <input
          aria-label="现场值"
          placeholder="实际显示的内容"
          maxLength={512}
          value={value}
          onChange={(e) => V(e.target.value)}
        />
        <Button disabled={!value.trim()} job={() => record(value)}>
          记录
        </Button>
        <Button variant="outline" job={() => record("")}>
          标记缺失
        </Button>
      </div>
    </Panel>
  );
}

/** 使用已保存账号或本次凭据启动扫描，分区由后端校验。 */
export function Library({
  passive,
  account,
}: {
  passive: boolean;
  account: Snapshot["account"];
}) {
  const music = useMusicAccount(account);
  const [data, D] = useState<Overview>(),
    [error, E] = useState(""),
    [scope, S] = useState(""),
    [q, Q] = useState(""),
    [missing, M] = useState(""),
    [review, R] = useState(false),
    [page, P] = useState(0);
  const [ids, I] = useState<string[]>([]),
    [detail, T] = useState<{ track: Track; d: Evidence }>(),
    [source, Source] = useState(""),
    [local, Local] = useState(false),
    [inspectId3, Inspect] = useState(false),
    [sidecars, Sidecars] = useState(false),
    [tab, B] = useState("曲目");
  const [albumKey, album] = useState(""),
    [gaps, onlyGaps] = useState(false),
    [auto, autoFill] = useState<boolean>(),
    [mode, scanMode] = useState(""),
    [target, focus] = useState(0),
    [reviewSid, reviewSong] = useState(""),
    [fromScan, origin] = useState(0);
  const [range, setRange] = useState({ query: "", field: "", change: "" });
  const memory = useRef(
    new Map<
      string,
      {
        page: number;
        q: string;
        change: string;
        stage: string;
        source: string;
        missing: string;
        score?: number;
        completed?: boolean;
        scroll: number;
      }
    >(),
  );
  const restored = useRef(false);
  useEffect(() => {
    if (!scope || !data || data.scope !== scope) return;
    if (!restored.current) {
      restored.current = true;
      const saved = sessionStorage.getItem("musicTask");
      if (saved) {
        sessionStorage.removeItem("musicTask");
        try {
          const state = JSON.parse(saved);
          if (
            state.scope === scope &&
            ["scan", "jobs", "batch", "inbox"].includes(state.tab) &&
            Number.isSafeInteger(state.id)
          ) {
            if (state.filters) memory.current.set(state.key, state.filters);
            focus(state.id);
            B(state.tab);
          }
        } catch {
          /* 忽略旧格式的浏览器状态。 */
        }
      }
    }
    function persist() {
      if (!["scan", "jobs", "batch", "inbox"].includes(tab)) return;
      const key =
        scope + ":" + (tab === "scan" ? "scanDetail" : tab) + ":" + target;
      sessionStorage.setItem(
        "musicTask",
        JSON.stringify({
          scope,
          tab,
          id: target,
          key,
          filters: memory.current.get(key),
        }),
      );
    }
    window.addEventListener("pagehide", persist);
    return () => window.removeEventListener("pagehide", persist);
  }, [scope, data?.scope, tab, target]);
  const current = useRef(scope);
  current.current = scope;
  function open(view: string, id = 0, value = "") {
    if (current.current !== scope) return;
    focus(id);
    reviewSong("");
    origin(0);
    Init(0);
    if (view === "album") {
      reset();
      Q("");
      M("");
      Source("");
      R(false);
      onlyGaps(false);
      album(value);
      B("曲目");
      return;
    }
    if (view === "song") {
      openOnline(value);
      return;
    }
    if (view === "review") {
      reviewSong(value);
      B("batch");
      return;
    }
    if (view === "fill") {
      const selection = value ? JSON.parse(value) : {};
      setRange({
        change: selection.change || "",
        query: selection.q || "",
        field: selection.missing || "",
      });
      origin(id);
      I(selection.ids || []);
      B("批量补全");
      return;
    }
    if (view === "失败排查" || view === "调查报告") Init(id);
    if (view === "在线补全") selectSong("");
    B(view);
  }
  const [onlineSid, selectSong] = useState("");
  function openOnline(sid: string) {
    if (current.current !== scope) return;
    selectSong(sid);
    B("在线补全");
    document.querySelector(".library")?.scrollIntoView();
  }
  const [sample, setSample] = useState("");
  const [part, Part] = useState("both"),
    [resource, Resource] = useState(""),
    [initial, Init] = useState(0);
  const submitId = useRef("");
  const seq = useRef(0);
  async function refresh(partition = scope) {
    if (scope !== current.current && partition) return;
    const id = ++seq.current;
    try {
      const result = await call<Overview>("list", {
        scope: partition,
        album_key: albumKey,
        gaps_only: gaps,
        q,
        missing,
        source,
        review,
        page,
      });
      if (id === seq.current) {
        const prior = sessionStorage.getItem("musicScope");
        if (
          !partition &&
          prior &&
          result.scopes.includes(prior) &&
          prior !== result.scope
        ) {
          S(prior);
          return;
        }
        D(result);
        if (result.scope) sessionStorage.setItem("musicScope", result.scope);
        E("");
        if (!partition && result.scope) S(result.scope);
      }
    } catch (e) {
      if (id === seq.current) E(String(e));
    }
  }
  useEffect(() => {
    const t = setTimeout(() => void refresh(), 200);
    const poll =
      data?.active ||
      data?.recent?.dispatch?.startsWith("等待") ||
      data?.recent?.fill === "运行中"
        ? setInterval(() => void refresh(), 2500)
        : undefined;
    return () => {
      seq.current++;
      clearTimeout(t);
      clearInterval(poll);
    };
  }, [
    scope,
    q,
    missing,
    source,
    review,
    page,
    data?.active,
    data?.recent?.dispatch,
    data?.recent?.fill,
    albumKey,
    gaps,
    tab,
  ]);
  function reset() {
    T(undefined);

    I([]);
    P(0);
  }
  async function run(
    action: string,
    tid = 0,
    single = false,
    batch = false,
    filters: Record<string, string> = {},
  ) {
    const name = action === "companions" && batch ? resource : "";
    let token = "";
    if (batch) {
      const info = await call<{ count: number; token: string }>("preview", {
        scope,
        album_key: albumKey,
        gaps_only: gaps,
        name,
        q,
        missing,
        source,
        review,
      });
      if (!info.count) {
        notify("没有符合条件的可调查曲目");
        return;
      }
      if (
        !confirm(
          "确认" +
            kinds[action] +
            " " +
            info.count +
            " 首？来源为" +
            (local ? "NAS 只读目录" : "115") +
            "，" +
            (action === "companions" ? "仅扫描" : sidecars ? "包含" : "不含") +
            "伴随文件。每首原曲最多 8 MiB，跳过待确认曲目。",
        )
      )
        return;
      token = info.token;
    }
    const scan = ["full", "incremental"].includes(action);
    if (scan && !submitId.current) submitId.current = requestId();
    const r = await call<{ scope: string; id: number }>(action, {
      request_id: scan ? submitId.current : "",
      album_key: albumKey,
      gaps_only: gaps,
      auto_fill:
        !!(auto ?? data?.preferences.auto) &&
        !!data?.preferences.sources.some((s) => s !== "caa") &&
        ["full", "incremental"].includes(action),
      ...music.auth,
      local,
      sidecars: action !== "search" && sidecars,
      inspect_id3: inspectId3 && ["probe", "tags"].includes(action),
      batch,
      token,
      name,
      part,
      ...filters,
      q,
      missing,
      source,
      review,
      ids: single
        ? [sample.trim()]
        : ["probe", "tags", "companions", "search"].includes(action)
          ? ids
          : [],
      scope,
      tid,
    });
    if (current.current !== scope) return;
    submitId.current = "";
    music.clearPassword();
    autoFill(undefined);
    scanMode("");
    setSample("");
    reset();
    S(r.scope);
    open("scan", r.id);
    await refresh(r.scope);
  }
  async function control(action: string, name = "", tid = 0) {
    if (
      action === "restore" &&
      !confirm(
        "恢复将替换所有资料库，包括封面、歌词和人工决定。系统会先备份当前资料库。继续恢复 " +
          name +
          "？",
      )
    )
      return;
    if (action === "cancel" && !confirm("取消扫描？已处理的资料会保留。"))
      return;
    await call(action, { name, scope, tid });
    if (current.current !== scope) return;
    notify("操作成功");
    if (action === "restore") {
      seq.current++;
      reset();
      Q("");
      Source("");
      M("");
      R(false);
      album("");
      onlyGaps(false);
      autoFill(undefined);
      open("曲目");
      D(undefined);
      memory.current.clear();
      sessionStorage.removeItem("musicTask");
      sessionStorage.removeItem("musicScope");
      S("");
      await refresh("");
    } else await refresh();
  }
  const [reviewCounts, setCounts] = useState<{
    albums: number;
    conflicts: number;
  }>();
  const [countTick, recount] = useState(0);
  const reviewing = ["inbox", "冲突复核", "专辑复核"].includes(tab);
  useEffect(() => {
    setCounts(undefined);
    if (!reviewing || !scope) return;
    let active = true;
    api<{ albums: number; conflicts: number }>("library", {
      action: "inboxCounts",
      scope,
    })
      .then((r) => {
        if (active) setCounts(r);
      })
      .catch((e) => {
        if (active) notify(String(e));
      });
    return () => {
      active = false;
    };
  }, [scope, reviewing, countTick]);
  const creds = music.fields;
  if (!data)
    return (
      <Panel title="加载资料库">
        {error || "正在载入…"}
        <Button variant="outline" job={() => refresh()}>
          重新加载
        </Button>
      </Panel>
    );
  const blocked = data.active
    ? data.paused
      ? "扫描任务已暂停，请先继续或取消该任务。"
      : "已有扫描任务正在运行，请等待结束。"
    : !music.ready
      ? "请填写极音乐账号和密码。"
      : "";
  const disabled = !!blocked;
  const running = data.tasks.find((t) => ["运行中", "暂停"].includes(t.status));
  return (
    <div className="library">
      <div className="lib-bar lib-nav">
        {(["曲目", "jobs", "inbox"] as const).map((key, i) => (
          <Button
            key={key}
            variant={
              tab === key ||
              (key === "inbox" && reviewing) ||
              (key === "jobs" && ["scan", "batch"].includes(tab))
                ? "primary"
                : "outline"
            }
            onClick={() => {
              open(key);
              if (key === "曲目") {
                album("");
                onlyGaps(false);
                reset();
                Q("");
                M("");
                R(false);
                Source("");
              }
            }}
          >
            {["资料库", "任务记录", "待处理"][i]}
            {key === "inbox" && data.metrics[3] ? " · " + data.metrics[3] : ""}
          </Button>
        ))}
        <Button variant="ghost" onClick={() => open("settings")}>
          资料库设置
        </Button>
      </div>
      <div className="lib-bar">
        {data.scopes.length > 0 && (
          <select
            aria-label="账号分区"
            value={scope}
            onChange={(e) => {
              reset();
              selectSong("");
              Init(0);
              memory.current.clear();
              seq.current++;
              submitId.current = "";
              current.current = e.target.value;
              B("曲目");
              focus(0);
              origin(0);
              reviewSong("");
              Q("");
              M("");
              R(false);
              Source("");
              onlyGaps(false);
              album("");
              autoFill(undefined);
              scanMode("");
              open("曲目");
              music.clearPassword();
              S(e.target.value);
              D(undefined);
            }}
          >
            {data.scopes.map((s) => (
              <option key={s} value={s}>
                {data.aliases[s] || "未命名资料库"} · {s.slice(0, 8)}
                {data.bound === s ? " · 已授权" : " · 临时授权"}
              </option>
            ))}
          </select>
        )}
        {!data.bound && <a href="#settings">绑定极音乐账号</a>}
        <Button aria-label="刷新资料库" variant="ghost" job={() => refresh()}>
          <RefreshCw />
        </Button>
        {tab === "曲目" && (
          <Button
            style={{ marginLeft: "auto" }}
            disabled={data.active && !running}
            onClick={() =>
              data.active && running ? open("scan", running.id) : open("start")
            }
          >
            <ScanSearch />
            {data.active
              ? running
                ? "查看进度"
                : "其他资料库扫描中"
              : "扫描乐库"}
          </Button>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      {tab === "曲目" && (
        <>
          <section className="metrics">
            {["歌曲", "专辑", "缺少资料", "待处理"].map((s, i) => (
              <div key={s}>
                <button
                  className="lib-stat"
                  onClick={() => {
                    if (i === 1 || i === 3)
                      open(i === 1 ? "albumList" : "inbox");
                    else {
                      reset();
                      album("");
                      onlyGaps(i === 2);
                      Q("");
                      M("");
                      R(false);
                      Source("");
                    }
                  }}
                >
                  {s}
                  <strong>{data.metrics[i]}</strong>
                </button>
              </div>
            ))}
          </section>
          {data.recent ? (
            <button
              className="lib-entry"
              onClick={() => open("scan", data.recent!.id)}
            >
              <strong>最近扫描 · {when(data.recent.started)}</strong>
              <span>
                {data.recent.status} · 已处理 {data.recent.done} 首 ·{" "}
                {data.recent.recorded
                  ? "缺失 " +
                    data.recent.gaps +
                    " 首 · 失败 " +
                    data.recent.failed +
                    " 首"
                  : "暂无核实结果"}
                　{data.recent.dispatch}{" "}
                {data.recent.fill && " · 补全" + data.recent.fill}
              </span>
              <b>查看详情</b>
            </button>
          ) : (
            <p>尚未扫描</p>
          )}
          <div className="lib-bar">
            <Button variant="outline" onClick={() => open("albumList")}>
              专辑视图
            </Button>
            <Button
              variant="outline"
              disabled={!scope}
              onClick={() => {
                if (!ids.length && !albumKey && data.lastEffectiveScan)
                  open("fill", data.lastEffectiveScan);
                else open("批量补全");
              }}
            >
              {ids.length
                ? "补全所选 " + ids.length
                : albumKey
                  ? "补全整张专辑"
                  : data.recent && !data.lastEffectiveScan
                    ? "手动补全当前库"
                    : "手动补全"}
            </Button>
            <Button variant="ghost" onClick={() => open("质量总览")}>
              质量总览
            </Button>
            <Button variant="ghost" onClick={() => open("标签修正")}>
              标签修正
            </Button>
            {albumKey && (
              <Button
                variant="outline"
                onClick={() => {
                  reset();
                  album("");
                }}
              >
                取消专辑筛选
              </Button>
            )}
            {gaps && (
              <Button
                variant="outline"
                onClick={() => {
                  reset();
                  onlyGaps(false);
                }}
              >
                仅已确认缺失 ×
              </Button>
            )}
          </div>
        </>
      )}
      {tab === "settings" && (
        <Preferences
          key={scope}
          scope={scope}
          prefs={data.preferences}
          fields={fields}
          refresh={() => refresh()}
          open={open}
        />
      )}
      {tab === "start" && (
        <Panel title="扫描乐库">
          {scope && data.bound !== scope && data.bound && (
            <p>当前资料库与已保存账号不同，请临时使用该资料库的账号授权。</p>
          )}
          {creds}
          <div className="lib-bar">
            <select
              aria-label="扫描方式"
              value={mode || (data.recent ? "incremental" : "full")}
              onChange={(e) => scanMode(e.target.value)}
            >
              <option value="full">全量扫描</option>
              <option value="incremental">增量扫描</option>
            </select>
            <label>
              <input
                type="checkbox"
                checked={auto ?? data.preferences.auto}
                onChange={(e) => autoFill(e.target.checked)}
              />{" "}
              扫描后自动补全
            </label>
          </div>
          <p>
            本库默认{data.preferences.auto ? "开启" : "关闭"}
            自动补全。此处的更改仅对本次扫描生效。
          </p>
          {(auto ?? data.preferences.auto) && (
            <p>
              {data.preferences.sources.some((s) => s !== "caa")
                ? "将向 " +
                  data.preferences.sources
                    .map((k) => data.preferences.sourceNames[k] || k)
                    .join("、") +
                  " 发送匹配信息，仅在本地补齐 " +
                  data.preferences.fields.map((k) => fields[k]).join("、") +
                  "。"
                : "尚未启用检索来源，本次仅扫描。"}
              <Button variant="outline" onClick={() => open("在线补全")}>
                设置来源
              </Button>
            </p>
          )}
          <p>
            常规扫描只检查极音乐接口，未经核实的原曲标签、封面和歌词不会自动补全。
          </p>
          <div className="lib-bar">
            <Button
              job={() => run(mode || (data.recent ? "incremental" : "full"))}
              disabled={disabled}
            >
              {(auto ?? data.preferences.auto) &&
              !data.preferences.sources.some((s) => s !== "caa")
                ? "仅扫描"
                : "开始扫描"}
            </Button>
            <Button variant="outline" onClick={() => open("扫描任务")}>
              高级扫描
            </Button>
          </div>
        </Panel>
      )}
      {tab === "jobs" && (
        <div className="lib-bar">
          <Button variant="outline" onClick={() => open("扫描任务")}>
            高级扫描
          </Button>
          <Button variant="ghost" onClick={() => open("调查报告")}>
            跨任务报告
          </Button>
        </div>
      )}
      {reviewing && (
        <div className="lib-bar review-tabs">
          {["inbox", "冲突复核", "专辑复核"].map((k, i) => (
            <Button
              key={k}
              variant={tab === k ? "primary" : "outline"}
              onClick={() => open(k)}
            >
              {["补全复核", "原有冲突", "专辑归属"][i]} ·{" "}
              {[data.metrics[3], reviewCounts?.conflicts, reviewCounts?.albums][
                i
              ] ?? "…"}
            </Button>
          ))}
        </div>
      )}
      {(tab === "jobs" ||
        tab === "scan" ||
        tab === "albumList" ||
        tab === "inbox") && (
        <BrowserList
          enabled={data.preferences.sources}
          sourceNames={data.preferences.sourceNames}
          key={scope + tab + target}
          scope={scope}
          action={tab === "scan" ? "scanDetail" : tab}
          tid={target}
          fields={fields}
          kinds={kinds}
          open={open}
          refresh={() => refresh()}
          active={data.active}
          ready={music.ready}
          authorize={creds}
          control={(action, id) =>
            action === "restart" ? run(action, id) : control(action, "", id)
          }
          memory={memory.current}
        />
      )}
      {tab === "质量总览" && <Insights key={scope} scope={scope} open={B} />}
      {(tab === "批量补全" || tab === "batch") && (
        <Batch
          key={scope + tab + target}
          seed={tab === "batch" ? target : 0}
          scan={fromScan}
          scanChange={fromScan ? range.change : ""}
          scanQuery={fromScan ? range.query : ""}
          scanField={fromScan ? range.field : ""}
          selected={ids}
          album={fromScan ? "" : albumKey}
          reviewSid={reviewSid}
          open={open}
          changed={() => refresh()}
          scope={scope}
          fields={fields}
          settings={() => open("在线补全")}
        />
      )}
      {tab === "在线补全" && (
        <Online key={scope} scope={scope} initial={onlineSid} fields={fields} />
      )}
      {tab === "标签修正" && (
        <Corrections
          openOnline={openOnline}
          sample={(songs) => {
            I(songs);
            B("扫描任务");
          }}
          key={scope}
          scope={scope}
          fields={fields}
          busy={data.active}
        />
      )}
      {tab === "冲突复核" && (
        <Differences
          key={scope}
          scope={scope}
          history={data.history}
          fields={fields}
        />
      )}
      {["失败排查", "调查报告"].includes(tab) && !!initial && (
        <Button variant="outline" onClick={() => open("scan", initial)}>
          返回扫描详情 #{initial}
        </Button>
      )}
      {tab === "batch" && (
        <Button variant="outline" onClick={() => open("jobs")}>
          返回任务记录
        </Button>
      )}
      {tab === "失败排查" && (
        <>
          <Panel title="重试授权">
            <p>
              仅启动重试时需要极音乐凭据。未批准域名需先在 CDN
              域名页面核验并保存。
            </p>
            {creds}
            {blocked && (
              <p role="status">
                {blocked}
                {data.active && (
                  <Button
                    variant="outline"
                    disabled={!running}
                    onClick={() => running && open("scan", running.id)}
                  >
                    查看扫描任务
                  </Button>
                )}
              </p>
            )}
            {data.active && data.paused && (
              <p>
                若已保存 CDN
                授权，先点击「继续」。如提示配置已变更，请重新授权续扫。
              </p>
            )}
          </Panel>
          <Audit
            key={scope}
            initial={initial}
            scope={scope}
            history={data.history}
            disabled={disabled}
            retry={(id, f) => run("retry", id, false, false, f)}
          />
        </>
      )}
      {tab === "曲目" && (
        <>
          {detail && (
            <EvidenceView
              key={detail.track.id}
              initial={detail.d}
              scope={scope}
              track={detail.track}
              close={() => T(undefined)}
            />
          )}
          <Panel title={"曲目列表 · " + data.total}>
            <div className="lib-bar">
              <input
                placeholder="搜索曲名、歌手、专辑"
                value={q}
                maxLength={128}
                onChange={(e) => {
                  Q(e.target.value);
                  P(0);
                }}
              />
              <select
                aria-label="筛选来源"
                value={source}
                onChange={(e) => {
                  Source(e.target.value);
                  P(0);
                }}
              >
                <option value="">汇总资料</option>
                {["原曲", "search3", "getSong", "网关搜索", "网关详情"].map(
                  (s) => (
                    <option key={s}>{s}</option>
                  ),
                )}
              </select>
              <select
                aria-label="缺失字段"
                value={missing}
                onChange={(e) => {
                  M(e.target.value);
                  P(0);
                }}
              >
                <option value="">全部字段</option>
                {Object.entries(fields).map(([k, v]) => (
                  <option key={k} value={k}>
                    缺少{v}
                  </option>
                ))}
              </select>
              <label>
                <input
                  type="checkbox"
                  checked={review}
                  onChange={(e) => {
                    R(e.target.checked);
                    P(0);
                  }}
                />{" "}
                仅待确认
              </label>
              {!!ids.length && (
                <Button variant="outline" onClick={() => B("扫描任务")}>
                  调查所选 · {ids.length}
                </Button>
              )}
            </div>
            {data.rows.length ? (
              <div className="lib-scroll song-table">
                <table>
                  <thead>
                    <tr>
                      <th>选择</th>
                      <th>曲名</th>
                      <th>歌手</th>
                      <th>专辑</th>
                      <th>时长</th>
                      <th>状态</th>
                      <th>更新于</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.rows.map((t) => (
                      <tr key={t.id}>
                        <td>
                          <input
                            aria-label={"选择 " + t.sid}
                            type="checkbox"
                            checked={ids.includes(t.sid)}
                            disabled={ids.length >= 100 && !ids.includes(t.sid)}
                            onChange={(e) =>
                              I(
                                e.target.checked
                                  ? [...ids, t.sid]
                                  : ids.filter((s) => s !== t.sid),
                              )
                            }
                          />
                        </td>
                        <td>
                          <Button
                            variant="ghost"
                            job={async () => {
                              const d = await call<Evidence>("detail", {
                                scope,
                                tid: t.id,
                              });
                              if (current.current !== scope) return;
                              T({ track: t, d });
                              document
                                .querySelector(".library")
                                ?.scrollIntoView();
                            }}
                          >
                            {t.summary.title || t.sid}
                          </Button>
                          <small>{t.sid}</small>
                          <Button
                            variant="ghost"
                            disabled={!!t.review}
                            onClick={() => openOnline(t.sid)}
                          >
                            补全本曲
                          </Button>
                        </td>
                        <td>{t.summary.artist || "—"}</td>
                        <td>{t.summary.album || "—"}</td>
                        <td>
                          {t.summary.duration
                            ? Math.floor(Number(t.summary.duration) / 60) +
                              ":" +
                              String(
                                Math.floor(Number(t.summary.duration) % 60),
                              ).padStart(2, "0")
                            : "—"}
                        </td>
                        <td>
                          {t.review
                            ? "待确认"
                            : t.gaps.length
                              ? t.gaps.map((k) => "缺" + fields[k]).join("、")
                              : t.unknowns.length
                                ? "未核实"
                                : "完整"}
                          {t.fill && <small>补全 · {t.fill}</small>}
                        </td>
                        <td>{when(t.updated)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted">
                {data.stats[0]
                  ? "没有符合条件的曲目"
                  : "暂无曲目。点击扫描乐库，使用极音乐账号启动全量扫描。"}
              </p>
            )}
            <div className="lib-bar">
              <Button
                variant="outline"
                disabled={!page}
                onClick={() => P(page - 1)}
              >
                上一页
              </Button>
              第 {page + 1} 页
              <Button
                variant="outline"
                disabled={(page + 1) * 40 >= data.total}
                onClick={() => P(page + 1)}
              >
                下一页
              </Button>
            </div>
          </Panel>
        </>
      )}
      {tab === "扫描任务" && (
        <>
          <Panel title="启动扫描">
            <p className="muted">
              扫描仅查询极音乐。选中曲目后，可读取 115
              原曲标签或同时调查接口。每首最多读取 8 MiB，手动勾选最多 100
              首。跨页调查使用曲目列表中的筛选条件。
            </p>
            {creds}
            <div className="lib-bar">
              <select
                aria-label="原曲来源"
                value={local ? "local" : "115"}
                onChange={(e) => Local(e.target.value === "local")}
              >
                <option value="115">115 网盘</option>
                <option value="local">NAS 只读目录</option>
              </select>
              <label>
                <input
                  type="checkbox"
                  checked={sidecars}
                  onChange={(e) => Sidecars(e.target.checked)}
                />{" "}
                读取同目录歌词与封面
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={inspectId3}
                  onChange={(e) => Inspect(e.target.checked)}
                />
                核查 ID3 来源（MP3 标签读取与对照调查）
              </label>
            </div>
            <p>
              跨页范围 · {q || "全部曲目"} · {source || "汇总资料"} ·{" "}
              {missing ? "缺少" + fields[missing] : "全部字段"} · {data.total}{" "}
              首（待确认曲目会排除）
            </p>
            <div className="lib-bar">
              {["tags", "probe"].map((k) => (
                <Button
                  key={k}
                  variant="outline"
                  disabled={disabled || !scope || !data.total}
                  job={() => run(k, 0, false, true)}
                >
                  全部匹配 · {kinds[k]}
                </Button>
              ))}
            </div>
            <div className="lib-bar">
              <input
                aria-label="单曲 ID"
                placeholder="极音乐歌曲 ID"
                maxLength={256}
                value={sample}
                onChange={(e) => setSample(e.target.value)}
              />
              <Button
                disabled={disabled || !sample.trim()}
                variant="outline"
                job={() => run("probe", 0, true)}
              >
                按 ID 调查单曲
              </Button>
              <small>使用当前账号，先验证接口与 115 局部读取。</small>
            </div>
            <div className="lib-bar">
              {Object.entries(kinds)
                .filter(([k]) => k !== "companions")
                .map(([k, v], i) => (
                  <Button
                    key={k}
                    variant={i === 0 ? "primary" : "outline"}
                    disabled={disabled || (i >= 2 && !ids.length)}
                    job={() => run(k)}
                  >
                    {v}
                    {i >= 2 ? " · " + ids.length : ""}
                  </Button>
                ))}
              {!!ids.length && (
                <Button variant="ghost" onClick={() => I([])}>
                  清空选择
                </Button>
              )}
            </div>
            <small>
              被动采集{passive ? "已开启" : "已关闭，跟随运行日志歌名开关"} ·
              本次运行丢弃 {data.dropped} 条
            </small>
          </Panel>
          <Panel title="独立伴随文件扫描">
            <p>
              沿用上方账号及原曲来源，只查询曲目信息和同目录文件，原曲正文读取量为零。
            </p>
            <div className="lib-bar">
              <select
                aria-label="伴随类型"
                value={part}
                onChange={(e) => Part(e.target.value)}
              >
                <option value="both">封面和 LRC</option>
                <option value="cover">仅封面</option>
                <option value="lrc">仅 LRC</option>
              </select>
              <Button
                disabled={disabled || !ids.length}
                job={() => run("companions")}
              >
                仅扫所选 · {ids.length}
              </Button>
              <select
                aria-label="伴随范围"
                value={resource}
                onChange={(e) => Resource(e.target.value)}
              >
                <option value="">当前跨页范围</option>
                <option value="cover">范围内缺封面</option>
                <option value="lrc">范围内缺歌词</option>
                <option value="both">缺封面或歌词</option>
              </select>
              <Button
                disabled={disabled || !scope}
                job={() => run("companions", 0, false, true)}
              >
                预览并扫描匹配曲目
              </Button>
            </div>
          </Panel>
        </>
      )}
      {tab === "调查报告" && (
        <Reports
          key={scope}
          scope={scope}
          ids={ids}
          initial={initial}
          history={data.history}
          fields={fields}
          sources={sources}
        />
      )}
      {tab === "专辑复核" && (
        <Albums
          key={scope}
          scope={scope}
          changed={() => recount((n) => n + 1)}
        />
      )}
      {tab === "资料库维护" && (
        <Cleanup
          key={scope}
          scope={scope}
          history={data.history}
          disabled={data.active}
          refresh={() => refresh()}
        />
      )}
      {tab === "资料库维护" && (
        <Panel title="备份与恢复">
          <p>
            数据库版本 {data.version} · /data/library.db ·
            备份包含所有账号分区、封面与歌词，请妥善保管。
          </p>
          <div className="lib-bar">
            <Button disabled={data.active} job={() => control("backup")}>
              <DatabaseBackup />
              立即备份
            </Button>
            <Button
              variant="outline"
              disabled={data.active}
              job={() => control("check")}
            >
              检查完整性
            </Button>
          </div>
          {data.backups.map((n) => (
            <div className="lib-bar" key={n}>
              <code>{n}</code>
              <Button
                variant="outline"
                disabled={data.active}
                job={() => control("restore", n)}
              >
                恢复此备份
              </Button>
            </div>
          ))}
        </Panel>
      )}
    </div>
  );
}
