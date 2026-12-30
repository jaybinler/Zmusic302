import {
  ScanLine,
  ShieldCheck,
  CloudUpload,
  RotateCcw,
  Trash2,
} from "lucide-react";
import { Button } from "./ui";
import { summary, type Page, type Row } from "./writeSelection";
import type { Kind } from "./writeQueue";

export type Diagnostic = "inspect" | "probe" | "diagnose" | "check";
type Props = {
  page?: Page;
  rows: Row[];
  count: number;
  hidden: number;
  busy: string;
  active: boolean;
  stale: boolean;
  saved: string;
  scan: (resume?: boolean) => void;
  stop: () => void;
  inspect: (key: Diagnostic) => void;
  start: (key: Kind) => void;
  clear: () => void;
};

/** 所有操作共用当前选择，状态提示独立于按钮文案。 */
export function WriteToolbar({
  page,
  rows,
  count,
  hidden,
  busy,
  active,
  stale,
  saved,
  scan,
  stop,
  inspect,
  start,
  clear,
}: Props) {
  const locked = !!busy || active;
  const ready = !locked && !stale && page?.writable && !page.more;
  const matched = rows.some((r) => r.path);
  const registered = rows.some((r) => r.path && r.originalStatus);
  const backup = rows.some(
    (r) =>
      r.path &&
      r.originalStatus &&
      (!r.nasCleared || (page?.cloudSync && r.cloudBackup)),
  );
  const writable = rows.filter((r) => r.token).length,
    review = rows.filter((r) => r.status === "待复核").length,
    issues = rows.filter((r) => r.reason).length;
  return (
    <div className="wr-toolbar">
      <div className="wr-line wr-actions">
        <Button
          variant={page ? "outline" : "primary"}
          disabled={locked}
          onClick={() => scan()}
        >
          <ScanLine />
          {page ? "重新扫描" : "扫描"}
        </Button>
        {page?.more && !stale && (
          <Button
            disabled={locked}
            variant="outline"
            onClick={() => scan(true)}
          >
            继续扫描
          </Button>
        )}
        <Button
          variant="outline"
          disabled={!ready || !matched}
          onClick={() => inspect("inspect")}
        >
          检测 NAS 权限
        </Button>
        <Button
          variant="outline"
          title={!saved ? "请先在系统设置中保存极音乐账号" : undefined}
          disabled={locked || stale || !saved || !page?.mounted || !rows.length}
          onClick={() => inspect("diagnose")}
        >
          核对文件
        </Button>
        <Button
          variant="outline"
          disabled={!ready || !matched}
          onClick={() => inspect("check")}
        >
          <ShieldCheck />
          双端预检
        </Button>
        <Button disabled={!ready || !writable} onClick={() => start("write")}>
          正式写入
        </Button>
        <Button
          variant="outline"
          disabled={!ready || !page?.cloudSync || !registered}
          onClick={() => start("sync")}
        >
          <CloudUpload />
          同步至 115
        </Button>
        <Button
          variant="outline"
          disabled={!ready || !backup}
          onClick={() => start("restore")}
        >
          <RotateCcw />
          恢复原件
        </Button>
        <Button
          variant="ghost"
          className="btn ghost wr-delete"
          disabled={!ready || !backup}
          onClick={() => start("clean")}
        >
          <Trash2 />
          清理备份
        </Button>
      </div>
      <div className="wr-line wr-selection" role="status">
        {busy ? (
          <>
            <span>{busy}</span>
            <Button variant="ghost" onClick={stop}>
              停止
            </Button>
          </>
        ) : rows.length ? (
          <>
            <strong>{summary(rows)}</strong>
            <span>
              可整理 {writable} 首 · 待复核 {review} 首
              {issues ? " · 异常 " + issues + " 首" : ""}
            </span>
            {hidden > 0 && (
              <strong className="wr-alert">含筛选外 {hidden} 首</strong>
            )}
            <Button variant="ghost" onClick={clear}>
              清空选择
            </Button>
          </>
        ) : (
          <span>
            {stale
              ? "文件状态可能已变化，请重新扫描。"
              : page
                ? "共 " + count + " 首歌曲，已选择 0 个文件"
                : "扫描只读取文件和资料库，不修改原件。"}
          </span>
        )}
      </div>
    </div>
  );
}
