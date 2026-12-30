import { useState } from "react";
import { api } from "./api";
import { Button } from "./ui";

type Entry = {
  label: string;
  name: string;
  missing?: boolean;
  problem?: string;
  owner?: string;
  mode?: string;
  links?: number;
  read?: boolean;
  write?: boolean;
  search?: boolean;
  fs?: string;
  readonly?: boolean;
  free?: number;
};
type Result = {
  uid: number | null;
  gid: number | null;
  backup: string;
  latest: string | null;
  rows: Entry[];
  checks: { label: string; ok: boolean; steps: string[]; error?: string }[];
};

function detail(item: Entry) {
  if (item.missing) return "不存在";
  if (!item.owner) return item.problem;
  const fields = [
    item.owner,
    "权限 " + item.mode,
    item.read ? "可读" : "不可读",
    item.write ? "可写" : "不可写",
  ];
  if (item.search !== undefined)
    fields.push(item.search ? "可进入" : "不可进入");
  else fields.push("硬链接 " + item.links);
  if (item.fs) fields.push(item.fs);
  if (item.readonly != null) fields.push(item.readonly ? "只读卷" : "读写卷");
  if (item.free != null)
    fields.push("可用 " + (item.free / 1024 ** 3).toFixed(1) + " GiB");
  return fields.join(" · ");
}

/** 读取当前单曲的 NAS 权限。仅在单独点击测试按钮时创建临时文件。 */
export function NasDiagnostics({
  scope,
  session,
  track,
  busy,
  setBusy,
}: {
  scope: string;
  session: string;
  track: number;
  busy: string;
  setBusy: (label: string) => void;
}) {
  const [result, show] = useState<Result>();
  const [error, fail] = useState("");
  async function inspect(action: "inspect" | "probe") {
    setBusy(action === "inspect" ? "正在读取 NAS 权限" : "正在测试临时文件");
    fail("");
    try {
      show(
        await api<Result>("writeback/original", {
          action,
          scope,
          session,
          track,
        }),
      );
    } catch (e) {
      show(undefined);
      fail(String(e));
    } finally {
      setBusy("");
    }
  }
  return (
    <>
      <Button
        variant="outline"
        disabled={!!busy}
        onClick={() => void inspect("inspect")}
      >
        {result ? "刷新 NAS 权限" : "查看 NAS 权限"}
      </Button>
      {error && <p role="alert">{error}</p>}
      {result && (
        <div className="write-change nas-check">
          <strong>
            运行 UID {result.uid ?? "—"} / GID {result.gid ?? "—"}
          </strong>
          <p>
            首份备份 · {result.backup}
            {result.latest && " · 上次任务 " + result.latest}
          </p>
          <dl>
            {result.rows.map((item) => (
              <div key={item.label}>
                <dt>
                  {item.label} · {item.name}
                </dt>
                <dd>
                  {detail(item)}
                  {item.problem && item.owner && (
                    <strong> · {item.problem}</strong>
                  )}
                </dd>
              </div>
            ))}
          </dl>
          <small>
            歌词内容不变时只需可读。兼容性测试会在专辑目录和现有备份目录或其上级创建、替换、删除临时文件，可能进入
            NAS 回收站。不会修改歌曲、备份或权限。
          </small>
          <div className="lib-bar">
            <Button
              variant="outline"
              disabled={!!busy}
              onClick={() => void inspect("probe")}
            >
              运行临时文件兼容性测试
            </Button>
            <Button
              variant="outline"
              disabled={!!busy}
              onClick={() => show(undefined)}
            >
              收起诊断
            </Button>
          </div>
          {result.checks.map((c) => (
            <p key={c.label} role={c.ok ? "status" : "alert"}>
              <strong>
                {c.label} · {c.ok ? "临时测试通过" : c.error}
              </strong>{" "}
              {c.steps.join(" · ")}
            </p>
          ))}
        </div>
      )}
    </>
  );
}
