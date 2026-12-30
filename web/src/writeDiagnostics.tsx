import { api } from "./api";
import { NasDiagnostics, type NasResult } from "./nasDiagnostics";
import { Button } from "./ui";
import type { Row } from "./writeSelection";
import type { Diagnostic } from "./writeToolbar";

const labels = {
  inspect: "NAS 权限",
  probe: "兼容性测试",
  diagnose: "核对文件",
  check: "双端预检",
};
export type Report = {
  action: Diagnostic;
  lines: { title: string; detail: string; nas?: NasResult; failed?: boolean }[];
};

/** 按选中顺序逐曲读取。仅用户显式调用 probe 时创建临时测试文件。 */
export async function diagnoseRows(
  action: Diagnostic,
  rows: Row[],
  scope: string,
  session: string,
  saved: string,
  progress: (s: string) => void,
  stopped: () => boolean,
) {
  const report: Report = { action, lines: [] };
  const dirs = new Set<string>();
  for (const [index, r] of rows.entries()) {
    if (stopped()) break;
    const title = "#" + r.id + " " + r.title;
    progress(
      labels[action] +
        " · " +
        (index + 1) +
        " / " +
        rows.length +
        " · " +
        r.title,
    );
    try {
      const body = { scope, session, track: r.id };
      if (action === "diagnose") {
        const info = await api<{
          reason: string;
          origin?: string;
          relative?: string;
          expected?: number;
          actual?: number;
        }>("writeback/diagnose", { ...body, saved });
        report.lines.push({
          title,
          detail: [
            info.reason,
            info.origin,
            info.relative,
            info.expected != null
              ? "极音乐 " +
                info.expected +
                " 字节 · 本地 " +
                (info.actual ?? "未找到")
              : "",
          ]
            .filter(Boolean)
            .join(" · "),
        });
      } else if (!r.path) {
        report.lines.push({
          title,
          failed: true,
          detail: "未匹配本地路径，已跳过",
        });
      } else if (action === "check") {
        const result = await api<{
          message: string;
          remote: string;
          backup: string;
        }>("writeback/original", { ...body, action, token: r.token || "" });
        report.lines.push({
          title,
          detail:
            result.message +
            " · " +
            result.remote +
            " · 备份 music_bak/" +
            result.backup,
        });
      } else {
        const dir = r.path.split("/").slice(0, -1).join("/");
        if (action === "probe" && dirs.has(dir)) continue;
        const nas = await api<NasResult>("writeback/original", {
          ...body,
          action,
        });
        dirs.add(dir);
        const bad =
          nas.checks.some((x) => !x.ok) ||
          nas.rows.some(
            (x) =>
              x.problem ||
              (!x.missing && x.read === false) ||
              (["专辑目录", "音频", "备份目录", "备份上级目录"].includes(
                x.label,
              ) &&
                (!x.write || x.readonly || x.search === false)),
          );
        report.lines.push({
          title,
          nas,
          failed: bad,
          detail: bad ? "请核对目录与文件权限" : "已读取权限",
        });
      }
    } catch (e) {
      report.lines.push({ title, failed: true, detail: String(e) });
    }
  }
  return report;
}

/** 诊断集中展示，临时写入测试独立于只读的权限核对。 */
export function WriteDiagnostics({
  report,
  probe,
  close,
  locked,
}: {
  report: Report;
  probe: () => void;
  close: () => void;
  locked: boolean;
}) {
  return (
    <section className="wr-report">
      <div className="wr-line">
        <strong>
          {labels[report.action]} · {report.lines.length} 项
        </strong>
        <Button disabled={locked} variant="ghost" onClick={close}>
          收起诊断
        </Button>
      </div>
      {report.action === "inspect" && (
        <div className="wr-line">
          <small>
            兼容性测试会在专辑和备份目录创建、替换并删除临时文件，可能进入 NAS
            回收站。
          </small>
          <Button variant="outline" disabled={locked} onClick={probe}>
            兼容性测试
          </Button>
        </div>
      )}
      <div className="wr-results">
        {report.lines.map((line) => (
          <details key={line.title} open={report.lines.length === 1}>
            <summary>
              {line.title} ·{" "}
              <span className={line.failed ? "wr-alert" : ""}>
                {line.detail}
              </span>
            </summary>
            {line.nas && <NasDiagnostics result={line.nas} />}
          </details>
        ))}
      </div>
    </section>
  );
}
