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
export function Writeback({ scope }: { scope: string }) {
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
  const visible = records.filter((r) => !filter || r.status === filter);
  const slice = visible.slice(page * 20, page * 20 + 20);
  const ready = slice.filter((r) => r.token && !done[r.id]);
  return (
    <section className="validation-forecast writeback">
      <h3>原文件整理 · 副本试写</h3>
      <p>
        扫描仅比对当前分区与只读挂载。未匹配的曲目使用资料库快照。不会访问
        115、重命名或覆盖原件。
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
            <Button
              variant="outline"
              onClick={() => {
                stop.current = true;
              }}
            >
              当前操作后停止
            </Button>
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
            网络下载 0 B
          </p>
          {!session.enabled && (
            <p>
              当前仅预览。试写需分别配置只读原曲目录 ZMUSIC_SOURCE_ROOT
              和可写副本目录 ZMUSIC_COPY_ROOT。
            </p>
          )}
          <div className="lib-bar">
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
              {r.path && <p>{r.path}</p>}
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
