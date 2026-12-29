import { useRef, useState, useEffect } from "react";
import { api } from "./api";
import { Button } from "./ui";

type Change = {
  field: string;
  old: string;
  target: string;
  reason: string;
  review: boolean;
  source: string;
};
type Row = {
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
};
type Page = {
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

/** 分页读取当前分区，仅把已预览的高可信曲目交给副本写入器。 */
export function Writeback({ scope, saved }: { scope: string; saved: string }) {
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
      choose("");
      record({});
      setRecords([]);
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
  async function copy(rows: Row[]) {
    stop.current = false;
    setError("");
    setBusy("生成并校验中");
    try {
      for (const row of rows) {
        if (stop.current) break;
        const result = await api<{ folder: string }>("writeback", {
          action: "copy",
          scope,
          session: session?.session,
          track: row.id,
          token: row.token,
        });
        save((prev) => ({ ...prev, [row.id]: result.folder }));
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
  return (
    <section className="validation-forecast writeback">
      <h3>原文件整理 · 副本试写</h3>
      <p>
        自动复用已启用的 NAS 和 115 挂载目录，按路径与文件大小匹配。扫描不请求
        115，不重命名或覆盖原件。
      </p>
      <div className="lib-bar">
        <Button disabled={!!busy} onClick={() => void scan()}>
          {session ? "重新扫描" : "开始只读预览"}
        </Button>
        {!busy && session?.more && (
          <Button variant="outline" onClick={() => void scan(true)}>
            继续扫描
          </Button>
        )}
        {busy && (
          <>
            <span role="status">{busy}</span>
            {busy !== "正在向极音乐核对单曲" && (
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
                #{r.id}　{r.title} · {done[r.id] ? "已校验" : r.status} ·{" "}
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
