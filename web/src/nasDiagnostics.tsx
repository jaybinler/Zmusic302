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
export type NasResult = {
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

/** 仅展示诊断结果，检查和兼容性测试由顶部操作栏发起。 */
export function NasDiagnostics({ result }: { result: NasResult }) {
  return (
    <div className="nas-check">
      <p>
        运行 UID {result.uid ?? "—"} / GID {result.gid ?? "—"} · 首份备份{" "}
        {result.backup} {result.latest && " · " + result.latest}
      </p>
      <dl>
        {result.rows.map((item) => (
          <div key={item.label}>
            <dt>
              {item.label} · {item.name}
            </dt>
            <dd>{detail(item)}</dd>
          </div>
        ))}
      </dl>
      {result.checks.map((c) => (
        <p key={c.label}>
          {c.label} · {c.ok ? "临时测试通过" : c.error} {c.steps?.join(" · ")}
        </p>
      ))}
    </div>
  );
}
