import { displayNote } from "./api";
import { AcoustID } from "./acoustid";
import { useState, useEffect } from "react";
import { api, messages, when } from "./api";
import { Button, Panel, notify } from "./ui";

type Values = Record<string, string>;
export type Source = {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  timeout: number;
};
type Summary = {
  unknown: Record<string, number>;
  total: number;
  priority: number;
  before: Record<string, number>;
  after: Record<string, number>;
  songs: { sid: string; title: string; artist: string; missing: string[] }[];
};
type View = { sources: Source[]; stats: Summary };
type Candidate = {
  genre?: string;
  composer?: string;
  lyricist?: string;
  id: string;
  source: string;
  release?: string;
  loaded?: boolean;
  coverSource?: string;
  coverError?: string;
  lyricError?: string;
  country?: string;
  edition?: string;
  date?: string;
  score: number;
  points: Record<string, number>;
  blocked: Values;
  conflicts: string[];
  lyricType?: string;
  creditMatch?: string;
  peerBasis?: string;
  peerCount?: number;
  releasePeers?: Record<string, number>;
  image?: string;
  title: string;
  artist?: string;
  album?: string;
  duration?: string;
  discNumber?: string;
  track?: string;
  lyrics?: string;
  coverArt?: string;
  year?: string;
  albumArtist?: string;
};
type State = {
  coverSynced?: number;
  coverReverted?: number;
  sid: string;
  version: string;
  local: Values & { missing: string[] };
  detail: Values;
  raw: Values;
  internal: Values;
  origins: Values;
  locked: string[];
  current: Record<string, number>;
  events: {
    id: number;
    field: string;
    stamp: number;
    decision: string;
    value?: string;
    evidence: Partial<Candidate>;
  }[];
};
type Search = {
  state: State;
  token: string;
  rows: Candidate[];
  errors: Values;
  adopted: string[];
};
export const keys = [
  "artist",
  "album",
  "year",
  "albumArtist",
  "discNumber",
  "track",
  "coverArt",
  "lyrics",
] as const;

function value(k: string, v?: string) {
  if (!v) return "—";
  if (k === "coverArt" && v.startsWith("data:image/"))
    return <img width="144" src={v} alt="封面预览" />;
  if (k === "lyrics") return <pre>{v}</pre>;
  return v;
}

function Provider({
  source,
  change,
}: {
  source: Source;
  change: (s: Source) => Promise<void>;
}) {
  const [timeout, T] = useState(source.timeout);
  return (
    <div className="lib-task">
      <strong>{source.name}</strong>　{displayNote(source.description)}
      <div className="lib-bar">
        <span>{source.enabled ? "已启用" : "已停用"}　每秒最多 1 次</span>
        <label>
          超时（秒）{" "}
          <input
            aria-label={source.name + " 超时"}
            type="number"
            min="2"
            max="30"
            value={timeout}
            onChange={(e) => T(Number(e.target.value))}
          />
        </label>
        <Button
          variant="outline"
          disabled={timeout === source.timeout}
          job={() => change({ ...source, timeout })}
        >
          保存超时
        </Button>
        <Button
          variant={source.enabled ? "outline" : "primary"}
          job={async () => {
            if (
              source.enabled ||
              confirm(
                "请确认具备 " +
                  source.name +
                  " 的查询、预览与保存权限。启用后仅在主动检索或测试时联网。",
              )
            )
              await change({ ...source, timeout, enabled: !source.enabled });
          }}
        >
          {source.enabled ? "停用" : "启用"}
        </Button>
        <Button
          variant="ghost"
          disabled={!source.enabled}
          job={async () => {
            const r = await api("online", {
              action: "test",
              source: source.id,
            });
            notify(
              r.count
                ? "连接成功　返回 " + r.count + " 项"
                : "服务可达，测试样本无结果",
            );
          }}
        >
          测试连接
        </Button>
      </div>
    </div>
  );
}

/** 分区汇总与来源管理，选择单曲之前不发出外部请求。 */
export function Online({
  scope,
  initial,
  fields,
  onChange,
}: {
  scope: string;
  initial: string;
  fields: Values;
  onChange: () => Promise<void>;
}) {
  const [data, D] = useState<View>(),
    [settingsOpen, setSettingsOpen] = useState<boolean>(),
    [sid, S] = useState(initial),
    [filter, F] = useState(""),
    [error, E] = useState("");
  async function refresh() {
    const view = await api<View>("online", { action: "overview", scope });
    // 曲目保存后的统计可能晚于来源设置返回，只合并本次负责的统计。
    D((current) => (current ? { ...current, stats: view.stats } : view));
    E("");
  }
  useEffect(() => {
    refresh().catch((e) => E(String(e)));
  }, [scope]);
  if (!data)
    return (
      <Panel title="在线补全">
        {error || "读取本地资料…"}{" "}
        {error && <Button job={refresh}>重试</Button>}
      </Panel>
    );
  const { sources, stats } = data;
  const songs = (stats.songs || []).filter((r) =>
    [r.sid, r.title, r.artist]
      .join(" ")
      .toLowerCase()
      .includes(filter.trim().toLowerCase()),
  );
  return (
    <>
      <Panel title="单曲在线补全">
        <details
          open={settingsOpen ?? !sources.some((s) => s.enabled)}
          onToggle={(e) => setSettingsOpen(e.currentTarget.open)}
        >
          <summary>
            在线平台设置　已启用 {sources.filter((s) => s.enabled).length} /{" "}
            {sources.length}
          </summary>
          <p>
            网易云音乐、QQ
            音乐和酷狗音乐启用后免登录。查询会发送检索词或平台曲目、专辑标识。图片和歌词请按来源许可使用。腾讯云音速达需另配授权文件。
          </p>
          {sources.map((s) => (
            <Provider
              key={s.id + String(s.timeout)}
              source={s}
              change={async (v) => {
                const view = await api<View>("online", {
                  action: "configure",
                  source: v.id,
                  enabled: v.enabled,
                  timeout: v.timeout,
                });
                D((current) =>
                  current
                    ? {
                        ...current,
                        sources: current.sources.map((s) =>
                          s.id === v.id
                            ? (view.sources.find((f) => f.id === v.id) ?? s)
                            : s,
                        ),
                      }
                    : view,
                );
                notify("来源设置已更新");
              }}
            />
          ))}
        </details>
        <AcoustID />
        {stats.songs && (
          <>
            <p>
              优先补全 {stats.priority} 首　全部待在线补全 {stats.songs.length}{" "}
              首　当前分区 {stats.total} 首
            </p>
            <div className="lib-bar">
              <input
                placeholder="筛选曲名、歌手或 ID"
                aria-label="筛选待补曲目"
                value={filter}
                onChange={(e) => F(e.target.value)}
              />
              <select
                value={sid}
                aria-label="选择待补曲目"
                onChange={(e) => S(e.target.value)}
              >
                <option value="">选择单曲</option>
                {sid && !songs.some((s) => s.sid === sid) && (
                  <option value={sid}>当前曲目　{sid}</option>
                )}
                {songs.map((s) => (
                  <option value={s.sid} key={s.sid}>
                    {s.title}　{s.artist}　{s.sid}
                    {"　"}
                    {s.missing.map((k) => fields[k]).join(" / ")}
                  </option>
                ))}
              </select>
            </div>
          </>
        )}
      </Panel>
      {sid && (
        <Song
          key={JSON.stringify([
            scope,
            sid,
            sources.map((s) => [s.id, s.enabled, s.timeout]),
          ])}
          scope={scope}
          sid={sid}
          fields={fields}
          sources={sources}
          refresh={async () => {
            await Promise.all([refresh(), onChange()]);
          }}
        />
      )}
    </>
  );
}

type ReviewState = {
  canReopen: boolean;
  version: string;
  state: string;
  remaining: string[];
  stale: boolean;
  history: { field: string; decision: string; stamp: number }[];
};

/** 单曲与批量复核共用的字段对照、编辑和撤销面板。 */
export function Song({
  batch,
  complete,
  scope,
  sid,
  fields: labels,
  sources,
  refresh,
}: {
  scope: string;
  sid: string;
  fields: Values;
  sources: Source[];
  batch?: number;
  complete?: (version: string) => Promise<void>;
  refresh: () => Promise<void>;
}) {
  const fields: Values = {
    ...labels,
    title: "曲名",
    genre: "流派",
    composer: "作曲",
    lyricist: "作词",
  };
  const editable = batch
    ? keys
    : (["title", ...keys, "genre", "composer", "lyricist"] as const);
  const [review, setReview] = useState<ReviewState>();
  const [showAll, all] = useState(false);
  const [state, D] = useState<State>(),
    [query, Q] = useState(""),
    [auto, A] = useState(!batch),
    [error, E] = useState(""),
    [result, R] = useState<Search>(),
    [index, I] = useState(0),
    [selected, C] = useState<string[]>([]),
    [images, showImages] = useState<Candidate[]>([]),
    [editing, edit] = useState(""),
    [draft, setDraft] = useState(""),
    [busy, B] = useState(false);
  const request = (action: string, extra: object = {}) =>
    api("online", {
      scope,
      sid,
      batch: batch || 0,
      action,
      version: state?.version,
      ...extra,
    });
  const decision = (action: string, chosen: string[] = []) =>
    api<ReviewState>("batch", {
      scope,
      sid,
      batch,
      action,
      token: state?.version,
      fields: chosen,
    });
  function reset() {
    showImages([]);
    R(undefined);
    C([]);
    I(0);
  }
  function remember(r?: Candidate) {
    if (!r?.coverArt?.startsWith("data:image/")) return;
    showImages((old) =>
      [
        r,
        ...old.filter(
          (x) =>
            x.source !== r.source || x.id !== r.id || x.release !== r.release,
        ),
      ].slice(0, 4),
    );
  }
  async function reload() {
    const r: State = await request("detail");
    D(r);
    reset();
    Q([r.local.title, r.local.artist].filter(Boolean).join(" "));
    E("");
    edit("");
    if (batch) {
      const info = await decision("reviewState");
      if (info.version !== r.version) throw new Error("资料已更新，请刷新本曲");
      setReview(info);
      if (info.state === "待复核" && !info.stale)
        R(await request("review", { batch, version: r.version }));
    }
  }
  useEffect(() => {
    reload().catch((e) => E(String(e)));
  }, [sid, batch]);
  if (!state)
    return (
      <Panel title="单曲资料">
        {error || "读取曲目…"}
        <Button job={reload}>重新加载</Button>
      </Panel>
    );
  const { local, detail, internal, raw, origins, current, events } = state;
  const row = result?.rows[index];
  const name = (id?: string) => sources.find((s) => s.id === id)?.name || id;
  async function perform(job: () => Promise<void>) {
    B(true);
    E("");
    try {
      await job();
    } catch (e) {
      if (batch) {
        reset();
        try {
          await reload();
        } catch {
          setReview(undefined);
        }
      }
      E(String(e));
    } finally {
      B(false);
    }
  }
  async function change(action: string, k: string) {
    const title = (
      { edit: "保存修改", lock: "锁定当前值", unlock: "解除锁定" } as Values
    )[action];
    if (!confirm(title + "　" + fields[k] + "？")) return;
    await perform(async () => {
      D(
        await request(action, {
          fields: [k],
          value: action === "edit" ? draft : "",
        }),
      );
      edit("");
      reset();
      if (batch) await reload();
      await refresh();
    });
  }
  async function decide(action: string, list: string[]) {
    const cover = list.includes("coverArt");
    const effect =
      cover && action === "save"
        ? "同时为同专辑缺少封面的歌曲补齐封面，已有封面保持不变。"
        : cover && action === "undo"
          ? "同时撤销由本次确认同步且未再修改的封面。"
          : "仅更新本曲的独立补全记录。";
    if (
      !confirm(
        (action === "save" && row?.conflicts.length
          ? "存在差异（" +
            row.conflicts.map(displayNote).join("、") +
            "）。已核对录音与专辑版本？\n"
          : "") +
          ({ undo: "撤销", reject: "拒绝", save: "确认保存" } as Values)[
            action
          ] +
          "　" +
          list.map((k) => fields[k]).join("、") +
          "？" +
          effect,
      )
    )
      return;
    await perform(async () => {
      edit("");
      const updated: State = await request(action, {
        fields: list,
        index,
        token: result?.token,
      });
      D(updated);
      reset();
      if (batch) await reload();
      notify(
        updated.coverSynced
          ? `封面已保存，已同步至同专辑另外 ${updated.coverSynced} 首歌曲`
          : updated.coverSynced === 0
            ? "封面已保存，本次同步 0 首。仅补齐同专辑中无冲突、未受保护的缺失封面。"
            : updated.coverReverted
              ? `已同时撤销同专辑另外 ${updated.coverReverted} 首歌曲的封面`
              : "补全记录已更新",
      );
      await refresh();
    });
  }
  return (
    <>
      <Panel
        title={local.title || sid}
        action={
          <Button variant="ghost" disabled={busy} job={reload}>
            刷新本曲
          </Button>
        }
      >
        <p>
          {[
            local.artist,
            local.album,
            local.duration && local.duration + " 秒",
            sid,
          ]
            .filter(Boolean)
            .join("　")}
        </p>
        {review && (
          <div className="review-actions">
            <strong>
              补全 #{batch}　{review.state}
            </strong>
            {review.stale && review.state === "待复核" && (
              <p role="status">
                资料已更新，旧候选已失效。请重新检索后选择字段。
              </p>
            )}
            {review.state === "待复核" ? (
              <>
                <p>
                  剩余字段{"　"}
                  {review.remaining.map((k) => fields[k]).join("、") || "无"}
                  。忽略仅对当前资料版本生效，缺失统计保留。
                </p>
                <div className="lib-bar">
                  {review.remaining.map((k) => (
                    <Button
                      key={k}
                      variant="outline"
                      disabled={busy}
                      job={() =>
                        perform(async () => {
                          if (!confirm("忽略本次复核的" + fields[k] + "？"))
                            return;
                          await decision("ignore", [k]);
                          await reload();
                          await refresh();
                        })
                      }
                    >
                      忽略{fields[k]}
                    </Button>
                  ))}
                </div>
              </>
            ) : (
              <Button
                variant="outline"
                disabled={busy || !review.canReopen}
                job={() =>
                  perform(async () => {
                    await decision("reopen");
                    await reload();
                    await refresh();
                  })
                }
              >
                重新打开复核
              </Button>
            )}
            {!!review.history.length && (
              <details>
                <summary>复核记录　{review.history.length}</summary>
                {review.history.map((r, i) => (
                  <p key={i}>
                    {when(r.stamp)}　{fields[r.field]}　{r.decision}
                  </p>
                ))}
              </details>
            )}
            <Button variant="ghost" onClick={() => all(!showAll)}>
              {showAll ? "仅看剩余字段" : "查看全部字段"}
            </Button>
          </div>
        )}
        <div className="lib-bar">
          <span>
            待补字段{"　"}
            {local.missing.map((k) => fields[k]).join("、") || "无明确缺失"}
          </span>
          <input
            aria-label="在线检索词"
            maxLength={256}
            value={query}
            onChange={(e) => Q(e.target.value)}
            disabled={busy}
          />
          <Button
            disabled={busy || !query.trim() || review?.state === "已复核"}
            job={() =>
              perform(async () => {
                reset();
                const r: Search = await request("search", { query, auto });
                D(r.state);
                remember(r.rows[0]);
                R(r);
                if (r.adopted.length) await refresh();
              })
            }
          >
            {batch ? "重新检索" : "检索候选"}
          </Button>
          <label>
            <input
              type="checkbox"
              checked={auto}
              disabled={busy || !!batch}
              onChange={(e) => A(e.target.checked)}
            />{" "}
            高置信度自动补缺
          </label>
        </div>
        {busy && <p role="status">正在处理本曲…</p>}
        {error && <p role="alert">{error}</p>}
        {result && (
          <>
            {Object.entries(result.errors).map(([k, v]) => (
              <p key={k} role="alert">
                {name(k)}　{messages[v] || v}
              </p>
            ))}
            {!!result.adopted.length && (
              <p role="status">
                自动采纳了 {result.adopted.map((k) => fields[k]).join("、")}
                ，可逐项撤销。
              </p>
            )}
            {!row ? (
              result.adopted.length ? null : (
                <p>没有可用候选，请调整检索词或检查来源。</p>
              )
            ) : (
              <>
                <div className="lib-bar">
                  <select
                    aria-label="选择录音版本"
                    value={index}
                    disabled={busy}
                    onChange={(e) => {
                      I(Number(e.target.value));
                      C([]);
                    }}
                  >
                    {result.rows.map((r, i) => (
                      <option key={i} value={i}>
                        {r.score} 分　{name(r.source)}
                        {"　"}
                        {[
                          r.title,
                          r.artist,
                          r.album,
                          r.date,
                          r.edition,
                          r.country,
                          r.duration && r.duration + " 秒",
                          r.release || r.id,
                        ]
                          .filter(Boolean)
                          .join(" / ")}
                      </option>
                    ))}
                  </select>
                </div>
                <p>
                  <strong>
                    {row.title}　{row.artist}
                  </strong>
                  {"　"}
                  {row.album}　{row.duration || "—"} 秒　{row.date}{" "}
                  {row.edition} {row.country}
                </p>
                <p>
                  {name(row.source)}　{row.id}{" "}
                  {row.release && " / " + row.release}
                </p>
                <p>
                  {Object.entries(row.points)
                    .map(([k, n]) => k + " " + n)
                    .join("　")}
                  {"　"}
                  {row.conflicts.length
                    ? "待复核　" + row.conflicts.map(displayNote).join("、")
                    : "请核实所选录音与发行版本"}
                </p>
                {row.loaded !== undefined && (
                  <>
                    <Button
                      variant="outline"
                      disabled={busy}
                      job={() =>
                        perform(async () => {
                          const updated = await request("resources", {
                            token: result.token,
                            index,
                          });
                          C([]);
                          remember(updated.rows[index]);
                          R({ ...result, ...updated });
                        })
                      }
                    >
                      {row.loaded
                        ? "重新读取详情、封面和歌词"
                        : "读取详情、封面和歌词"}
                    </Button>
                    {row.loaded && !row.coverArt && (
                      <p>
                        封面{"　"}
                        {row.coverError
                          ? messages[row.coverError] || row.coverError
                          : "未取得，可重新读取"}
                      </p>
                    )}
                    {row.loaded && !row.lyrics && (
                      <p>
                        歌词{"　"}
                        {row.lyricError
                          ? messages[row.lyricError] || row.lyricError
                          : "未取得"}
                      </p>
                    )}
                  </>
                )}
                {row.source === "mb" && row.release && (
                  <Button
                    variant="outline"
                    disabled={
                      busy || !sources.find((s) => s.id === "caa")?.enabled
                    }
                    job={() =>
                      perform(async () => {
                        const updated = await request("cover", {
                          token: result.token,
                          index,
                        });
                        remember(updated);
                        R({
                          ...result,
                          rows: result.rows.map((r, i) =>
                            i === index
                              ? updated
                              : { ...r, coverArt: undefined, image: undefined },
                          ),
                        });
                      })
                    }
                  >
                    预览本发行版封面
                  </Button>
                )}
              </>
            )}
          </>
        )}
      </Panel>
      {images.length > 0 && (
        <Panel title="封面对比">
          <p>
            保留本次最近读取的四张封面。点击缩略图放大，采纳前需切回对应版本并确认当前封面。
          </p>
          <div className="lib-bar">
            {images.map((r) => (
              <details key={JSON.stringify([r.source, r.id, r.release])}>
                <summary>
                  {value("coverArt", r.coverArt)}
                  <br />
                  {name(r.coverSource || r.source)}　{r.album}　{r.release}
                </summary>
                <img
                  src={r.coverArt}
                  alt="放大封面"
                  style={{ maxWidth: "100%", maxHeight: "65vh" }}
                />
              </details>
            ))}
          </div>
        </Panel>
      )}
      <Panel title="逐字段核对">
        <div className="lib-scroll review-fields">
          <table>
            <thead>
              <tr>
                {[
                  "字段",
                  "极音乐详情",
                  "原曲 / 内部候选",
                  "当前展示",
                  "在线候选",
                  "保存后",
                ].map((k) => (
                  <th key={k}>{k}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {editable
                .filter(
                  (k) =>
                    !review ||
                    showAll ||
                    review.state === "已复核" ||
                    review.remaining.includes(k),
                )
                .map((k) => (
                  <tr key={k}>
                    <td>
                      <label>
                        <input
                          type="checkbox"
                          aria-label={"采纳" + fields[k]}
                          disabled={
                            !keys.some((field) => field === k) ||
                            busy ||
                            state.locked.includes(k) ||
                            (!!batch && !review?.remaining.includes(k)) ||
                            row?.loaded === false ||
                            !row?.[k]
                          }
                          checked={selected.includes(k)}
                          onChange={(e) =>
                            C(
                              e.target.checked
                                ? [...selected, k]
                                : selected.filter((x) => x !== k),
                            )
                          }
                        />{" "}
                        {fields[k]}
                      </label>
                      <div>
                        <Button
                          variant="ghost"
                          disabled={
                            busy || (!!batch && !review?.remaining.includes(k))
                          }
                          job={() =>
                            change(
                              state.locked.includes(k) ? "unlock" : "lock",
                              k,
                            )
                          }
                        >
                          {state.locked.includes(k) ? "解锁" : "锁定"}
                          {fields[k]}
                        </Button>
                        {k !== "coverArt" && !state.locked.includes(k) && (
                          <Button
                            variant="ghost"
                            disabled={
                              busy ||
                              (!!batch && !review?.remaining.includes(k))
                            }
                            onClick={() => {
                              edit(k);
                              setDraft(local[k] || "");
                            }}
                          >
                            编辑{fields[k]}
                          </Button>
                        )}
                      </div>
                      {current[k] && !state.locked.includes(k) && (
                        <Button
                          variant="ghost"
                          disabled={busy}
                          job={() => decide("undo", [k])}
                        >
                          撤销{fields[k]}
                        </Button>
                      )}
                    </td>
                    <td data-label="极音乐详情">{value(k, detail[k])}</td>
                    <td data-label="原曲 / 内部候选">
                      {value(k, raw[k])}
                      {internal[k] && internal[k] !== raw[k] && (
                        <div>内部候选 {value(k, internal[k])}</div>
                      )}
                    </td>
                    <td data-label="当前展示">
                      {value(k, local[k])}
                      <small>{displayNote(origins[k])}</small>
                      {editing === k && (
                        <div>
                          <textarea
                            aria-label={"修改" + fields[k]}
                            rows={k === "lyrics" ? 9 : 2}
                            maxLength={k === "lyrics" ? 32000 : 512}
                            value={draft}
                            onChange={(e) => setDraft(e.target.value)}
                          />
                          <Button
                            disabled={busy || !draft.trim()}
                            job={() => change("edit", k)}
                          >
                            保存修改
                          </Button>
                          <Button
                            disabled={busy}
                            variant="ghost"
                            onClick={() => edit("")}
                          >
                            放弃编辑
                          </Button>
                        </div>
                      )}
                    </td>
                    <td data-label="在线候选">
                      {value(k, row?.[k])}
                      <small>
                        {k === "lyrics"
                          ? displayNote(row?.lyricType)
                          : k === "coverArt" && row?.image
                            ? name(row.coverSource || row.source) +
                              "　" +
                              displayNote(row.image)
                            : ""}
                      </small>
                      {row?.[k] && (
                        <small>
                          {name(row.source)}
                          {"　"}
                          {row[k] === local[k]
                            ? "相同"
                            : local[k]
                              ? "有差异"
                              : "可补缺"}
                        </small>
                      )}
                      <strong>{row?.blocked[k]}</strong>
                    </td>
                    <td data-label="保存后">
                      {selected.includes(k) ? value(k, row?.[k]) : "保留当前值"}
                    </td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
        {row && (
          <div className="lib-bar">
            <Button
              disabled={
                busy || !selected.length || selected.some((k) => row.blocked[k])
              }
              job={() => decide("save", selected)}
            >
              保存所选 {selected.length} 项
            </Button>
            <Button
              variant="outline"
              disabled={busy || !selected.length}
              job={() => decide("reject", selected)}
            >
              拒绝所选
            </Button>
          </div>
        )}
        {complete && review?.state === "待复核" && (
          <Button
            disabled={busy}
            job={async () => {
              if (
                confirm("保留剩余字段的现状并完成本曲复核？缺失统计仍会保留。")
              )
                await complete(state.version);
            }}
          >
            完成本曲复核
          </Button>
        )}
        <details>
          <summary>最近变更　{events.length} 项</summary>
          {events.map((e) => (
            <div className="lib-task" key={e.id}>
              {when(e.stamp)}　{fields[e.field]}　{e.decision}　{e.value}{" "}
              {name(e.evidence.source)} {e.evidence.title} {e.evidence.date}{" "}
              {e.evidence.edition} {e.evidence.id} {e.evidence.release}
              {e.evidence.creditMatch && (
                <small>　署名核对 · {e.evidence.creditMatch}</small>
              )}
              {e.evidence.peerBasis && (
                <small>
                  　{e.evidence.peerBasis} · {e.evidence.peerCount} 首互证
                </small>
              )}
              {e.evidence.releasePeers?.[e.field] && (
                <small>
                  　同发行 · {e.evidence.releasePeers[e.field]} 首互证
                </small>
              )}
            </div>
          ))}
        </details>
      </Panel>
    </>
  );
}
