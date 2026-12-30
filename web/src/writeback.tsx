import { useRef, useState, useEffect } from "react";
import { api, CopyFailure, type TagComparison } from "./api";
import { Button } from "./ui";
import { NasDiagnostics } from "./nasDiagnostics";
import { WriteQueue } from "./writeQueue";
import { DriveTrial } from "./driveTrial";

type Change = {
  field: string;
  old: string;
  target: string;
  reason: string;
  review: boolean;
  source: string;
};
type Row = {
  artist?: string;
  album?: string;
  origin?: string;
  reason?: string;
  id: number;
  title: string;
  path?: string;
  names?: Omit<Change, "field" | "source">[];
  changes: Change[];
  bytes: number;
  status: string;
  token?: string;
  originalStatus?: string;
  nasCleared?: boolean;
};
type OriginalCheck = {
  id: number;
  action: "write" | "restore" | "sync";
  sync?: boolean;
  ticket: string;
  message: string;
  backup: string;
  remote: string;
  sha: string;
  reuse: boolean;
  lyrics: boolean;
};
type Page = {
  writable?: boolean;
  cloudSync?: boolean;
  sources: { name: string; prefix: string }[];
  skipped: number;
  mounted: boolean;
  indexed: number;
  enabled: boolean;
  session: string;
  more: boolean;
  rows: Row[];
};
const names: Record<string, string> = {
  title: "曲名",
  artist: "歌手",
  album: "专辑",
  albumArtist: "专辑艺术家",
  year: "年份",
  track: "音轨",
  discNumber: "碟号",
  genre: "流派",
  composer: "作曲",
  lyricist: "作词",
  coverArt: "封面",
  lyrics: "歌词",
};
const size = (bytes: number) => (bytes / 1048576).toFixed(1) + " MiB";

type Probe = {
  ok: boolean;
  uid: number | null;
  gid: number | null;
  owner?: number;
  group?: number;
  mode?: string;
  free?: number;
  readonly?: boolean;
  mounted?: boolean | null;
  path?: string;
  steps: string[];
  problem?: { stage: string; reason: string; hint: string };
};
function Comparison({ data }: { data: TagComparison }) {
  return (
    <div className="write-change">
      <strong>
        写入前 {data.before} · 写入后 {data.after}
      </strong>
      {data.fields.map((f) => (
        <p key={f.field}>
          {names[f.field] ?? f.field} · {f.planned ? "计划修改" : "未计划修改"}
          {f.conflict ? " · 多值冲突" : ""} · 原值 {f.original} · 预期{" "}
          {f.expected} · 回读 {f.actual}
        </p>
      ))}
      {data.dateBefore && (
        <p>
          原日期帧 {data.dateBefore} → {data.dateAfter}
        </p>
      )}
    </div>
  );
}

function ProbeResult({ result: p }: { result: Probe }) {
  return (
    <div className="write-change" role={p.ok ? "status" : "alert"}>
      <strong>
        {p.ok ? "副本目录检测通过" : "副本目录检测失败"}　{p.path}
      </strong>
      <p>
        运行 UID {p.uid ?? "—"} / GID {p.gid ?? "—"}　目录属主 {p.owner ?? "—"}:
        {p.group ?? "—"}　权限 {p.mode ?? "—"}
      </p>
      <p>
        {p.mounted == null
          ? "挂载状态未知"
          : p.mounted
            ? "独立挂载"
            : "未检测到独立挂载"}{" "}
        · {p.readonly == null ? "卷状态未知" : p.readonly ? "只读卷" : "可写卷"}{" "}
        · 可用空间 {p.free === undefined ? "未知" : size(p.free)}
      </p>
      {p.steps.length > 0 && <small>已通过　{p.steps.join(" · ")}</small>}
      {p.problem && (
        <p>
          <strong>
            {p.problem.stage}失败 · {p.problem.reason}
          </strong>
          <br />
          {p.problem.hint}
        </p>
      )}
    </div>
  );
}

/** 分页读取当前分区，仅把已预览的高可信曲目交给副本写入器。 */
export function Writeback({ scope, saved }: { scope: string; saved: string }) {
  const [check, setCheck] = useState<OriginalCheck>();
  const [checked, setChecked] = useState<number[]>([]);
  const [notice, setNotice] = useState("");
  const [reason, choose] = useState("");
  const [diagnoses, record] = useState<
    Record<
      number,
      {
        reason: string;
        relative?: string;
        origin?: string;
        expected?: number;
        actual?: number;
      }
    >
  >({});
  const [records, setRecords] = useState<Row[]>([]);
  const [session, setSession] = useState<Page>();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [filter, select] = useState("");
  const [page, go] = useState(0);
  const [done, save] = useState<Record<number, string>>({});
  const [probe, setProbe] = useState<Probe>();
  const [errors, setErrors] = useState<
    Record<number, { message: string; comparison?: TagComparison }>
  >({});
  const [batch, setBatch] = useState<{
    total: number;
    ok: number;
    failed: number;
    skipped: number;
    current?: string;
  }>();
  const stop = useRef(false);
  useEffect(
    () => () => {
      stop.current = true;
    },
    [],
  );
  async function scan(resume = false) {
    stop.current = false;
    setError("");
    setBusy("扫描中");
    let cursor = resume ? records.at(-1)?.id : 0,
      key = resume ? session?.session : "";
    if (!resume) {
      setCheck(undefined);
      setErrors({});
      setBatch(undefined);
      setProbe(undefined);
      choose("");
      record({});
      setRecords([]);
      setChecked([]);
      setSession(undefined);
      go(0);
      select("");
      save({});
    }
    try {
      do {
        const report: Page = await api<Page>("writeback", {
          action: key ? "page" : "scan",
          scope,
          session: key,
          after: cursor,
        });
        setSession(report);
        setRecords((prev) => prev.concat(report.rows));
        key = report.session;
        cursor = report.rows.at(-1)?.id;
        if (!report.more) break;
      } while (!stop.current);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy("");
    }
  }
  async function copy(rows: Row[] = []) {
    stop.current = false;
    setError("");
    setProbe(undefined);
    setBusy("检测副本目录中");
    const progress = { total: rows.length, ok: 0, failed: 0, skipped: 0 };
    if (rows.length) setBatch({ ...progress });
    try {
      const check = await api<Probe>("writeback", {
        action: "probe",
        scope,
        required: rows.reduce((sum, r) => sum + r.bytes, 0),
      });
      setProbe(check);
      if (!check.ok || !rows.length) return;
      setBusy("生成并校验中");
      for (const row of rows) {
        if (stop.current) break;
        setBatch({ ...progress, current: "#" + row.id + " " + row.title });
        try {
          const result = await api<{ folder: string }>("writeback", {
            action: "copy",
            scope,
            session: session?.session,
            track: row.id,
            token: row.token,
          });
          save((prev) => ({ ...prev, [row.id]: result.folder }));
          setErrors((prev) => {
            const next = { ...prev };
            delete next[row.id];
            return next;
          });
          progress.ok++;
        } catch (e) {
          progress.failed++;
          setErrors((prev) => ({
            ...prev,
            [row.id]: {
              message: e instanceof Error ? e.message : String(e),
              comparison: e instanceof CopyFailure ? e.comparison : undefined,
            },
          }));
          if (!(e instanceof CopyFailure) || e.stopBatch) {
            setError("本次任务已停止，请检查失败记录并重新检测副本目录。");
            break;
          }
        }
      }
    } catch (e) {
      setError(String(e));
    } finally {
      if (rows.length)
        setBatch({
          ...progress,
          skipped: rows.length - progress.ok - progress.failed,
        });
      setBusy("");
    }
  }
  async function original(
    row: Row,
    action: OriginalCheck["action"],
    ticket = "",
  ) {
    setBusy(
      ticket
        ? action === "sync"
          ? "正在同步 115 并验证播放"
          : action === "write" && session?.cloudSync
            ? "正在写入 NAS 并同步 115"
            : "正在复核并切换 NAS 原件"
        : "正在核对 NAS 和 115",
    );
    setError("");
    setCheck(undefined);
    setNotice("");
    try {
      const result = await api<OriginalCheck>("writeback/original", {
        scope,
        session: session?.session,
        track: row.id,
        token: row.token || "",
        action,
        ticket,
      });
      if (!ticket) setCheck({ ...result, id: row.id, action });
      else {
        setNotice(result.message + " · 首份备份 music_bak/" + result.backup);
        await scan();
      }
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy("");
    }
  }
  async function diagnose(row: Row) {
    setBusy("正在向极音乐核对单曲");
    setError("");
    try {
      const answer = await api<(typeof diagnoses)[number]>(
        "writeback/diagnose",
        { scope, saved, session: session?.session, track: row.id },
      );
      record((prev) => ({ ...prev, [row.id]: answer }));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy("");
    }
  }
  const failures = new Map<string, number>(),
    hits = new Map<string, number>();
  for (const row of records) {
    if (row.reason)
      failures.set(row.reason, (failures.get(row.reason) || 0) + 1);
    if (row.path && row.origin)
      hits.set(row.origin, (hits.get(row.origin) || 0) + 1);
  }
  const visible = records.filter(
    (r) => (!filter || r.status === filter) && (!reason || r.reason === reason),
  );
  const slice = visible.slice(page * 20, page * 20 + 20);
  const ready = slice.filter((r) => r.token && !done[r.id]);
  const failed = records.filter((r) => errors[r.id] && !done[r.id]);
  return (
    <section className="validation-forecast writeback">
      <h3>原文件整理 · 副本试写</h3>
      <DriveTrial />
      <p>
        {session?.writable
          ? session.cloudSync
            ? "115 正式同步已启用。写入后同步音频和同名歌词，恢复仅修改 NAS。已整理的歌曲可单独同步或重试。"
            : "仅写入和恢复 NAS。可在系统设置中开启 115 正式同步。"
          : "NAS 原件写入默认关闭。需配置 ZMUSIC_WRITE_ROOT 和独立备份挂载后重新扫描。"}
      </p>
      {notice && <p role="status">{notice}</p>}
      <p>
        自动复用已启用的 NAS 和 115 挂载目录，按路径与文件大小匹配。扫描不请求
        115，不重命名或覆盖原件。
      </p>
      <div className="lib-bar">
        <Button disabled={!!busy} onClick={() => void scan()}>
          {session ? "重新扫描" : "开始只读预览"}
        </Button>
        <Button variant="outline" disabled={!!busy} onClick={() => void copy()}>
          检测副本目录
        </Button>
        {!busy && session?.more && (
          <Button variant="outline" onClick={() => void scan(true)}>
            继续扫描
          </Button>
        )}
        {busy && (
          <>
            <span role="status">{busy}</span>
            {(batch?.current || busy === "扫描中") && (
              <Button
                variant="outline"
                onClick={() => {
                  stop.current = true;
                }}
              >
                当前操作后停止
              </Button>
            )}
          </>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      <small>
        检测会在副本目录创建、写入、重命名并删除临时测试文件，不修改原曲或目录权限。
      </small>
      {probe && <ProbeResult result={probe} />}
      {batch && (
        <p role="status">
          本次 {batch.total} 首 · 成功 {batch.ok} · 失败 {batch.failed} · 跳过{" "}
          {batch.skipped} · 剩余{" "}
          {batch.total - batch.ok - batch.failed - batch.skipped}　
          {batch.current}
        </p>
      )}
      {!!failed.length && (
        <div className="write-change">
          <strong>本次预览的失败记录（{failed.length} 首）</strong>
          <Button
            disabled={!!busy}
            variant="outline"
            onClick={() => void copy(failed)}
          >
            重试全部失败歌曲
          </Button>
          {failed.map((r) => (
            <div key={r.id}>
              #{r.id}　{r.title} · {errors[r.id].message}{" "}
              <Button
                variant="ghost"
                disabled={!!busy}
                onClick={() => void copy([r])}
              >
                重试 #{r.id}
              </Button>
              {errors[r.id].comparison && (
                <Comparison data={errors[r.id].comparison!} />
              )}
            </div>
          ))}
        </div>
      )}
      <WriteQueue
        key={scope + (session?.session || "")}
        scope={scope}
        session={
          session?.writable && !session.more ? session.session : undefined
        }
        enabled={session?.cloudSync}
        rows={records}
        visible={visible}
        selected={checked}
        busy={!!busy}
      />
      {session && (
        <>
          <p>
            挂载目录发现 {session.indexed} 个文件 · 已检查 {records.length} 首 ·
            匹配 {records.filter((r) => r.path).length} 首 · 可试写{" "}
            {records.filter((r) => r.token).length} 首 · 已生成{" "}
            {Object.keys(done).length} 首
          </p>
          <p>
            预计副本空间 {size(records.reduce((sum, r) => sum + r.bytes, 0))} ·
            跳过异常文件或目录 {session.skipped} 项
          </p>
          <details open={!!failures.size}>
            <summary>
              匹配诊断 · 未匹配 {records.filter((r) => !r.path).length} 首
            </summary>
            {session.sources.map((s) => (
              <p key={s.prefix}>
                {s.name}　<code>{s.prefix}</code>
              </p>
            ))}
            {!session.sources.length && (
              <p>没有启用的来源映射，请检查「目录映射」。</p>
            )}
            {Array.from(hits, ([name, count]) => (
              <p key={name}>
                {name}命中 {count} 首
              </p>
            ))}
            {failures.size > 0 && (
              <>
                <p>
                  点击原因筛选曲目。旧记录只有路径和大小的联合摘要，展开未匹配曲目可单独向极音乐核对。
                </p>
                <div className="lib-bar">
                  {Array.from(failures, ([name, count]) => (
                    <Button
                      key={name}
                      aria-pressed={name === reason}
                      variant={name === reason ? "primary" : "outline"}
                      onClick={() => {
                        choose(name === reason ? "" : name);
                        select("");
                        go(0);
                      }}
                    >
                      {name} · {count} 首
                    </Button>
                  ))}
                </div>
                {!saved && (
                  <p>单曲核对需要在系统设置中保存当前分区的极音乐账号。</p>
                )}
              </>
            )}
          </details>
          {!session.enabled && (
            <p>
              当前仅预览。试写需分别配置只读原曲目录 ZMUSIC_SOURCE_ROOT
              和可写副本目录 ZMUSIC_COPY_ROOT。
            </p>
          )}
          <div className="lib-bar">
            {reason && (
              <Button
                variant="outline"
                onClick={() => {
                  choose("");
                  go(0);
                }}
              >
                清除原因筛选
              </Button>
            )}
            <select
              aria-label="整理状态"
              value={filter}
              onChange={(e) => {
                select(e.target.value);
                go(0);
              }}
            >
              <option value="">全部状态</option>
              {Array.from(new Set(records.map((r) => r.status))).map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
            <Button
              variant="outline"
              disabled={!page}
              onClick={() => go(page - 1)}
            >
              上一页
            </Button>
            <span>
              {page + 1} / {Math.max(1, Math.ceil(visible.length / 20))}
            </span>
            <Button
              variant="outline"
              disabled={(page + 1) * 20 >= visible.length}
              onClick={() => go(page + 1)}
            >
              下一页
            </Button>
            {session.enabled && (
              <Button
                disabled={!!busy || !ready.length}
                onClick={() => void copy(ready)}
              >
                生成本页高可信副本（{ready.length} 首 ·{" "}
                {size(ready.reduce((n, r) => n + r.bytes, 0))}）
              </Button>
            )}
          </div>
          {slice.map((r) => (
            <details key={r.id}>
              <summary>
                {session.writable && r.path && (
                  <input
                    type="checkbox"
                    aria-label={"选择歌曲 " + r.title}
                    checked={checked.includes(r.id)}
                    onClick={(e) => e.stopPropagation()}
                    onChange={(e) =>
                      setChecked(
                        e.target.checked
                          ? [...checked, r.id]
                          : checked.filter((id) => id !== r.id),
                      )
                    }
                  />
                )}
                #{r.id}　{r.title} ·{" "}
                {done[r.id] ? "已校验" : errors[r.id] ? "试写失败" : r.status} ·{" "}
                {r.changes.length} 项标签 · {r.names?.length || 0} 项名称建议
              </summary>
              {r.path && (
                <p>
                  {r.origin} · {r.path}
                </p>
              )}
              {r.reason && (
                <>
                  <p>{r.reason}</p>
                  {saved && session.mounted && (
                    <Button
                      disabled={!!busy}
                      variant="outline"
                      onClick={() => void diagnose(r)}
                    >
                      向极音乐核对单曲路径和大小
                    </Button>
                  )}
                  {diagnoses[r.id] && (
                    <div role="status">
                      <strong>{diagnoses[r.id].reason}</strong>
                      <p>
                        {diagnoses[r.id].origin} {diagnoses[r.id].relative}
                      </p>
                      {diagnoses[r.id].expected !== undefined && (
                        <p>
                          极音乐 {diagnoses[r.id].expected} 字节 · 本地{" "}
                          {diagnoses[r.id].actual === undefined
                            ? "未找到"
                            : diagnoses[r.id].actual + " 字节"}
                        </p>
                      )}
                    </div>
                  )}
                </>
              )}
              {r.names?.map((n, i) => (
                <div className="write-change" key={i}>
                  <strong>
                    名称预览 · {n.review ? "待复核" : "仅建议"} · 不执行重命名
                  </strong>
                  <div>
                    {n.old} → {n.target}
                  </div>
                  <small>{n.reason}</small>
                </div>
              ))}
              {r.changes.map((c) => (
                <div className="write-change" key={c.field}>
                  <strong>
                    {names[c.field]} · {c.source} ·{" "}
                    {c.review ? "待复核" : "建议"}
                  </strong>
                  <div>
                    {c.old || "空"} → {c.target || "空"}
                  </div>
                  <small>{c.reason}</small>
                </div>
              ))}
              {session.writable && r.path && (
                <>
                  <NasDiagnostics
                    key={session.session}
                    scope={scope}
                    session={session.session}
                    track={r.id}
                    busy={busy}
                    setBusy={setBusy}
                  />
                  {r.originalStatus && (
                    <p>
                      {r.nasCleared ? "NAS 首份备份已清理" : "首份备份已登记"} ·{" "}
                      {r.originalStatus}
                    </p>
                  )}
                  <div className="lib-bar">
                    {r.token && (
                      <Button
                        disabled={!!busy}
                        variant="outline"
                        onClick={() => void original(r, "write")}
                      >
                        双端预检 · 写入 NAS
                        {session?.cloudSync ? " 并同步 115" : ""}
                      </Button>
                    )}
                    {r.originalStatus && session?.cloudSync && (
                      <Button
                        disabled={!!busy}
                        variant="outline"
                        onClick={() => void original(r, "sync")}
                      >
                        仅同步 / 重试 115
                      </Button>
                    )}
                    {r.originalStatus && !r.nasCleared && (
                      <Button
                        disabled={!!busy}
                        variant="outline"
                        onClick={() => void original(r, "restore")}
                      >
                        双端预检 · 恢复原件
                      </Button>
                    )}
                  </div>
                  {check?.id === r.id && (
                    <div className="write-change">
                      <strong>
                        {check.message} ·{" "}
                        {check.reuse ? "已核验首份备份" : "将创建首份备份"}
                      </strong>
                      <p>115 {check.remote}</p>
                      <p>
                        备份 music_bak/{check.backup} · 当前
                        {check.lyrics ? "有" : "无"}独立歌词
                      </p>
                      <p style={{ overflowWrap: "anywhere" }}>
                        NAS SHA-1 {check.sha}
                      </p>
                      <p>
                        {check.action === "restore"
                          ? "恢复首次备份的音频及歌词状态，移除整理时新增的 LRC。"
                          : check.action === "sync"
                            ? "使用已核验的 NAS 文件同步至 115，不修改本地文件。"
                            : "将按上方变更写入 NAS 原件，歌词变更会同步写入同名 LRC。"}
                        {check.sync &&
                          " 将修改正式 115 目录，首次替换的原件保留在 /music_bak，切换期间播放可能中断。"}
                        确认有效期 5 分钟。
                      </p>
                      <div className="lib-bar">
                        <Button
                          disabled={!!busy}
                          onClick={() =>
                            void original(r, check.action, check.ticket)
                          }
                        >
                          {check.action === "restore"
                            ? "确认恢复首次原件"
                            : check.action === "sync"
                              ? "确认仅同步 115"
                              : check.sync
                                ? "确认写入 NAS 并同步 115"
                                : "确认写入 NAS 原件"}
                        </Button>
                        <Button
                          disabled={!!busy}
                          variant="outline"
                          onClick={() => setCheck(undefined)}
                        >
                          取消
                        </Button>
                      </div>
                    </div>
                  )}
                </>
              )}
              {done[r.id] ? (
                <p>校验通过，副本目录 {done[r.id]}</p>
              ) : (
                r.token &&
                session.enabled && (
                  <Button
                    variant="outline"
                    disabled={!!busy}
                    onClick={() => void copy([r])}
                  >
                    生成单曲副本 · {size(r.bytes)}
                  </Button>
                )
              )}
            </details>
          ))}
        </>
      )}
    </section>
  );
}
