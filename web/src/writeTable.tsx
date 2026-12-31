import { Fragment, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  ChevronLeft,
} from "lucide-react";
import { Button } from "./ui";
import { capacity, names, type Row } from "./writeSelection";

function Details({ row: r }: { row: Row }) {
  return (
    <div className="wr-detail">
      {r.path && (
        <p>
          {r.origin && r.origin + " · "}
          {r.path}
        </p>
      )}
      {r.reason && (
        <p>
          {r.reason}。
          {r.path
            ? "请在顶部检测 NAS 权限。"
            : "可在顶部核对文件，检查映射和文件大小。"}
        </p>
      )}
      {r.originalStatus && (
        <p>
          {r.originalStatus} · NAS {r.nasCleared ? "备份已清理" : "备份已登记"}{" "}
          · 115 {r.cloudBackup ? "备份已登记" : "未登记备份"}
        </p>
      )}
      {r.changes.map((c) => (
        <div className="wr-change" key={c.field}>
          <strong>{names[c.field] ?? c.field}</strong>
          <span>
            {c.old || "空"} → {c.target || "空"}
          </span>
          <small>
            {r.skippedYear && c.field === "year"
              ? "跳过年份"
              : c.review
                ? "待复核"
                : "建议"}{" "}
            · {c.source} · {c.reason}
          </small>
        </div>
      ))}
      {r.names?.map((n, i) => (
        <div className="wr-change" key={i}>
          <strong>名称建议</strong>
          <span>
            {n.old} → {n.target}
          </span>
          <small>仅预览 · {n.reason}</small>
        </div>
      ))}
    </div>
  );
}

function tone(r: Row) {
  if (
    r.reason ||
    r.status === "待复核" ||
    r.originalStatus?.match(/失败|复核|重试/)
  )
    return "warn";
  if (r.token) return "ready";
  if (r.originalStatus) return "saved";
  return "";
}

/** 分离选择框和详情展开按钮，详情不触发文件操作。 */
export function WriteTable({
  rows,
  checked,
  select,
  locked,
}: {
  rows: Row[];
  checked: Set<number>;
  select: (rows: Row[], add: boolean) => void;
  locked: boolean;
}) {
  const [open, setOpen] = useState(new Set<number>());
  const all = rows.length > 0 && rows.every((r) => checked.has(r.id));
  return (
    <table className="wr-table" aria-label="原文件列表">
      <thead>
        <tr>
          <th>
            <input
              type="checkbox"
              aria-label="选择本页"
              checked={all}
              ref={(el) => {
                if (el)
                  el.indeterminate =
                    !all && rows.some((r) => checked.has(r.id));
              }}
              disabled={locked || !rows.length}
              onChange={(e) => select(rows, e.target.checked)}
            />
          </th>
          <th>歌曲名称</th>
          <th>歌手</th>
          <th>专辑</th>
          <th>大小</th>
          <th>状态</th>
          <th>变更</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => {
          const expanded = open.has(r.id),
            total = r.changes.length + (r.names?.length || 0);
          const Icon = expanded ? ChevronDown : ChevronRight;
          return (
            <Fragment key={r.id}>
              <tr
                className={
                  "wr-song" + (checked.has(r.id) ? " is-selected" : "")
                }
              >
                <td>
                  <input
                    type="checkbox"
                    aria-label={"选择歌曲 " + r.title}
                    checked={checked.has(r.id)}
                    disabled={locked}
                    onChange={(e) => select([r], e.target.checked)}
                  />
                </td>
                <td>
                  <button
                    className="wr-title"
                    title={r.title}
                    aria-expanded={expanded}
                    onClick={() => {
                      const next = new Set(open);
                      if (expanded) next.delete(r.id);
                      else next.add(r.id);
                      setOpen(next);
                    }}
                  >
                    <Icon aria-hidden="true" />
                    <span>{r.title}</span>
                  </button>
                  <small className="wr-meta">
                    {[r.artist, r.album].filter(Boolean).join(" · ")}
                  </small>
                </td>
                <td title={r.artist}>{r.artist || "—"}</td>
                <td title={r.album}>{r.album || "—"}</td>
                <td>{capacity(r.size)}</td>
                <td>
                  <span className={"wr-tone " + tone(r)}>{r.status}</span>
                  {r.skippedYear && <small>保留原年份</small>}
                </td>
                <td>{total ? total + " 项" : "—"}</td>
              </tr>
              {expanded && (
                <tr>
                  <td className="wr-expanded" colSpan={7}>
                    <Details row={r} />
                  </td>
                </tr>
              )}
            </Fragment>
          );
        })}
      </tbody>
    </table>
  );
}

/** 页数由筛选结果计算，跳页始终限制在有效范围。 */
export function WritePager({
  count,
  limit,
  page,
  go,
  resize,
}: {
  count: number;
  limit: number;
  page: number;
  go: (p: number) => void;
  resize: (n: number) => void;
}) {
  const pages = Math.max(1, Math.ceil(count / limit));
  return (
    <div className="wr-line wr-pager">
      <span>共 {count} 首</span>
      <select
        aria-label="每页数量"
        value={limit}
        onChange={(e) => resize(+e.target.value)}
      >
        {[20, 50, 100, 200].map((n) => (
          <option key={n} value={n}>
            每页 {n} 首
          </option>
        ))}
      </select>
      <div className="wr-line">
        <Button
          variant="ghost"
          aria-label="首页"
          disabled={!page}
          onClick={() => go(0)}
        >
          <ChevronsLeft />
        </Button>
        <Button
          variant="ghost"
          aria-label="上一页"
          disabled={!page}
          onClick={() => go(page - 1)}
        >
          <ChevronLeft />
        </Button>
        <form
          key={page}
          onSubmit={(e) => {
            e.preventDefault();
            const el = e.currentTarget.elements.namedItem(
              "page",
            ) as HTMLInputElement;
            go(Number(el.value) - 1);
          }}
        >
          <input
            name="page"
            type="number"
            aria-label="跳至页码"
            min={1}
            max={pages}
            required
            defaultValue={page + 1}
            onBlur={(e) => {
              if (e.target.validity.valid) go(Number(e.target.value) - 1);
              else e.target.value = String(page + 1);
            }}
          />{" "}
          / {pages}
        </form>
        <Button
          variant="ghost"
          aria-label="下一页"
          disabled={page + 1 >= pages}
          onClick={() => go(page + 1)}
        >
          <ChevronRight />
        </Button>
        <Button
          variant="ghost"
          aria-label="末页"
          disabled={page + 1 >= pages}
          onClick={() => go(pages - 1)}
        >
          <ChevronsRight />
        </Button>
      </div>
    </div>
  );
}
