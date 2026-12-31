import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import { api } from "./api";
import { Button } from "./ui";
import { DriveTrial } from "./driveTrial";
import { WriteTable, WritePager } from "./writeTable";
import { WriteToolbar, type Diagnostic } from "./writeToolbar";
import { selectRows, type Page, type Row } from "./writeSelection";
import { WriteConfirm, useWriteJob, type Kind } from "./writeQueue";
import {
  diagnoseRows,
  WriteDiagnostics,
  type Report,
} from "./writeDiagnostics";
import "./writeback.css";

function folder(r: Row) {
  return r.path?.split("/").slice(0, -1).join("/") || "/";
}

/** 扫描会话内共享一份选中集合；修改筛选不扩大已经确认的范围。 */
export function Writeback({
  scope,
  saved,
  active,
  openJob,
}: {
  openJob: (id: number) => void;
  scope: string;
  saved: string;
  active: boolean;
}) {
  const [session, setSession] = useState<Page>();
  const [records, setRecords] = useState<Row[]>([]);
  const [checked, setChecked] = useState(new Set<number>());
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [stale, setStale] = useState(false);
  const [query, search] = useState("");
  const [state, filter] = useState("");
  const [reason, setReason] = useState("");
  const [group, setGroup] = useState("");
  const [value, setValue] = useState("");
  const [page, setPage] = useState(0);
  const [limit, setLimit] = useState(50);
  const [report, show] = useState<Report>();
  const [action, start] = useState<Kind>();
  const queue = useWriteJob(scope, active);
  const [receipt, setReceipt] = useState<number>();
  useEffect(() => {
    if (!receipt) return;
    const timer = window.setTimeout(() => setReceipt(undefined), 5000);
    return () => window.clearTimeout(timer);
  }, [receipt]);
  const stop = useRef(false);
  const top = useRef<HTMLDivElement>(null);
  const table = useRef<HTMLDivElement>(null);
  const tools = useRef<HTMLDivElement>(null);
  useEffect(
    () => () => {
      stop.current = true;
    },
    [],
  );
  const locked = !!busy || queue.active || !!action;
  function reset() {
    search("");
    filter("");
    setReason("");
    setGroup("");
    setValue("");
    setPage(0);
  }
  function select(rows: Row[], add: boolean) {
    show(undefined);
    setChecked((prev) => selectRows(prev, rows, add));
  }
  function clear() {
    show(undefined);
    setChecked(new Set());
  }
  async function scan(resume = false) {
    stop.current = false;
    setError("");
    setBusy("扫描中");
    clear();
    let cursor = resume ? records.at(-1)?.id : 0,
      key = resume ? session?.session : "";
    if (!resume) {
      reset();
      setSession(undefined);
      setRecords([]);
      setStale(false);
    }
    try {
      do {
        const data: Page = await api<Page>("writeback", {
          action: key ? "page" : "scan",
          scope,
          session: key,
          after: cursor,
        });
        setSession(data);
        setRecords((prev) => prev.concat(data.rows));
        key = data.session;
        cursor = data.rows.at(-1)?.id;
        if (!data.more) break;
        if (!cursor) throw new Error("扫描游标缺失，请重新扫描");
      } while (!stop.current);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy("");
    }
  }
  const selected = useMemo(
    () => records.filter((r) => checked.has(r.id)),
    [records, checked],
  );
  const key = (r: Row) =>
    group === "artist"
      ? r.artist
      : group === "album"
        ? r.album
        : r.path
          ? folder(r)
          : "";
  const groups = useMemo(
    () =>
      group ? Array.from(new Set(records.map(key).filter(Boolean))).sort() : [],
    [group, records],
  );
  const reasons = useMemo(() => {
    const counts = new Map<string, number>();
    for (const row of records)
      if (row.reason) counts.set(row.reason, (counts.get(row.reason) || 0) + 1);
    return counts;
  }, [records]);
  const visible = useMemo(() => {
    const text = query.trim().toLowerCase();
    return records.filter(
      (r) =>
        (!state || r.status === state) &&
        (!value || key(r) === value) &&
        (!reason || r.reason === reason) &&
        (!text ||
          [r.title, r.artist, r.album].some((part) =>
            part?.toLowerCase().includes(text),
          )),
    );
  }, [records, query, state, group, value, reason]);
  const current = Math.min(
    page,
    Math.max(0, Math.ceil(visible.length / limit) - 1),
  );
  const slice = visible.slice(current * limit, (current + 1) * limit);
  const hidden = checked.size - visible.filter((r) => checked.has(r.id)).length;
  function go(index: number) {
    setPage(index);
    if (
      table.current &&
      tools.current &&
      table.current.getBoundingClientRect().top < tools.current.offsetHeight
    ) {
      window.scrollBy({
        top:
          table.current.getBoundingClientRect().top -
          tools.current.offsetHeight -
          6,
      });
    }
  }
  async function inspect(kind: Diagnostic) {
    if (!session || locked) return;
    stop.current = false;
    setError("");
    show(undefined);
    try {
      show(
        await diagnoseRows(
          kind,
          selected,
          scope,
          session.session,
          saved,
          setBusy,
          () => stop.current,
        ),
      );
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy("");
      top.current?.scrollIntoView({ block: "start" });
    }
  }
  async function submit(ticket: string, confirm: string) {
    const created = await queue.request("start", { ticket, confirm });
    setReceipt(created.id);
    start(undefined);
    clear();
    setStale(true);
    top.current?.scrollIntoView({ block: "start" });
  }
  return (
    <section className="writeback" aria-label="原文件整理">
      <div ref={top} className="wr-line wr-heading">
        <h2>原文件整理</h2>
        {session && (
          <div className="wr-line wr-health">
            <span data-ok={session.writeMounted}>
              NAS{" "}
              {session.writeMounted
                ? "读写挂载"
                : session.mounted
                  ? "只读"
                  : "未挂载"}
            </span>
            <span data-ok={session.cloudSync}>
              115 同步{session.cloudSync ? "已开启" : "已关闭"}
            </span>
            <span data-ok={session.backupReady}>
              备份目录
              {session.backupReady
                ? "可写"
                : session.writable
                  ? "需核对权限"
                  : "未就绪"}
            </span>
          </div>
        )}
      </div>
      <div ref={tools} className="wr-sticky">
        <WriteToolbar
          page={session}
          rows={selected}
          count={records.length}
          hidden={hidden}
          busy={busy}
          active={queue.active || !!action}
          stale={stale}
          saved={saved}
          scan={scan}
          stop={() => {
            stop.current = true;
          }}
          inspect={inspect}
          start={start}
          clear={clear}
        />
      </div>
      {error && <p role="alert">{error}</p>}
      {session && !session.writable && (
        <p>当前仅预览。请检查 NAS 原件写入挂载与独立备份目录。</p>
      )}

      {action && session && (
        <WriteConfirm
          scope={scope}
          page={session}
          rows={selected}
          whole={selected.length === records.length && !session.more}
          kind={action}
          close={() => start(undefined)}
          submit={submit}
        />
      )}
      {report && (
        <WriteDiagnostics
          report={report}
          probe={() => inspect("probe")}
          close={() => show(undefined)}
          locked={locked || stale}
        />
      )}
      {queue.error && <p role="alert">{queue.error}</p>}
      {((queue.active && queue.job) || receipt) && (
        <div className="wr-line wr-notice" role="status">
          {queue.active && queue.job ? (
            <>
              任务 #{queue.job.id} ·{" "}
              {queue.job.state === "paused" ? "已暂停" : "正在处理"} · 共{" "}
              {Object.values(queue.job.counts).reduce((a, b) => a + b, 0)} 首
            </>
          ) : (
            <>已创建任务 #{receipt}</>
          )}
          <Button
            variant="ghost"
            onClick={() =>
              openJob(queue.active && queue.job ? queue.job.id : receipt!)
            }
          >
            查看任务
          </Button>
        </div>
      )}
      <div className="wr-info">
        {session && (
          <details>
            <summary>
              匹配诊断（{records.filter((r) => r.reason).length}）
            </summary>
            <p>
              发现 {session.indexed} 个文件，已检查 {records.length} 首，匹配{" "}
              {records.filter((r) => r.path).length} 首，略过 {session.skipped}{" "}
              个异常文件或目录。
            </p>
            {session.sources.map((s) => (
              <p key={s.prefix}>
                {s.name} · {s.prefix}
              </p>
            ))}
            <div className="wr-line">
              {Array.from(reasons, ([why, n]) => (
                <Button
                  variant="outline"
                  key={why}
                  onClick={() => {
                    reset();
                    setReason(why);
                  }}
                >
                  {why} · {n} 首
                </Button>
              ))}
            </div>
          </details>
        )}
        <details>
          <summary>高级诊断</summary>
          {!saved && <p>核对文件需要在系统设置中保存当前分区的极音乐账号。</p>}
          <p>
            目录挂载状态不能保证每首歌曲可写。选择歌曲后可检查实际权限，正式操作会逐曲复核。仅同步至
            115 时不会修改 NAS 原件。
          </p>
          <DriveTrial />
        </details>
      </div>
      {session && (
        <div ref={table}>
          <div className="wr-line wr-filter">
            <label>
              <Search aria-hidden="true" />
              <input
                aria-label="搜索歌曲、歌手、专辑"
                type="search"
                placeholder="搜索歌曲、歌手、专辑"
                value={query}
                onChange={(e) => {
                  search(e.target.value);
                  setPage(0);
                }}
              />
            </label>
            <select
              aria-label="整理状态"
              value={state}
              onChange={(e) => {
                filter(e.target.value);
                setPage(0);
              }}
            >
              <option value="">全部状态</option>
              {Array.from(new Set(records.map((r) => r.status)), (s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
            <select
              aria-label="分组方式"
              value={group}
              onChange={(e) => {
                setGroup(e.target.value);
                setValue("");
                setPage(0);
              }}
            >
              <option value="">全部分组</option>
              <option value="artist">按歌手</option>
              <option value="album">按专辑</option>
              <option value="folder">按目录</option>
            </select>
            {group && (
              <select
                aria-label="选择分组"
                value={value}
                onChange={(e) => {
                  setValue(e.target.value);
                  setPage(0);
                }}
              >
                <option value="">全部</option>
                {groups.map((g) => (
                  <option key={g}>{g}</option>
                ))}
              </select>
            )}
          </div>
          <div className="wr-line wr-select">
            <Button
              variant="ghost"
              disabled={locked || !slice.length}
              onClick={() => select(slice, true)}
            >
              全选本页
            </Button>
            <Button
              variant="ghost"
              disabled={locked || !visible.length || session.more}
              onClick={() => select(visible, true)}
            >
              全选筛选结果
            </Button>
            {(reason || query || group || state) && (
              <Button variant="ghost" onClick={reset}>
                清除筛选
              </Button>
            )}
            <small>
              {reason && reason + " · "}共 {visible.length} 首
            </small>
          </div>
          {slice.length ? (
            <WriteTable
              key={session.session}
              rows={slice}
              checked={checked}
              select={select}
              locked={locked}
            />
          ) : (
            <p className="wr-empty">
              {busy ? "正在读取曲目…" : "没有符合条件的歌曲"}
            </p>
          )}
          <WritePager
            count={visible.length}
            page={current}
            limit={limit}
            go={go}
            resize={(n) => {
              setLimit(n);
              setPage(0);
            }}
          />
        </div>
      )}
    </section>
  );
}
